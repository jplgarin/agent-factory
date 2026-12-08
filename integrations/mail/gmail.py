"""Gmail through its REST API, as a `MailProvider` (SPEC 1). It serves consumer Gmail and
Google Workspace alike.

Checked against Google's Gmail API reference and guides on 2026-12-07: the sync guide, the
`users.history.list` and `users.messages` references, the quota table and the error guide.
For reading a message and the labels, on 2026-12-08: the `MessagePart` and
`MessagePartBody` resources, the `full` format and `users.labels.list`.
Nothing here logs or raises message content or a token.
"""

import asyncio
import base64
import binascii
import html
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from email.message import Message
from typing import Any

import httpx

from core.mail.models import (
    MAX_CURSOR_CHARS,
    MAX_HEADER_CHARS,
    MAX_LABEL_NAME_CHARS,
    MAX_LABELS,
    MAX_PAGE_CHARS,
    MAX_RECIPIENTS,
    MAX_SNIPPET_CHARS,
    MAX_SUBJECT_CHARS,
    Changes,
    Listing,
    MailLabel,
    MessageContent,
    MessageMeta,
)
from core.mail.provider import (
    CursorExpiredError,
    MailAuthError,
    MailRateLimitedError,
    MailUnavailableError,
    PageExpiredError,
)
from integrations.mail.content import MAX_DEPTH, MAX_PARTS, Leaf, compose, is_attached
from integrations.mail.text import cut, split_addresses

API = "https://gmail.googleapis.com/gmail/v1/users/me"
# A listed message costs one metadata fetch of 20 quota units, and a user may spend 6,000
# units a minute. Pages are kept small so that one page stays far below that.
LIST_PAGE_SIZE = 50
HISTORY_PAGE_SIZE = 25
METADATA_HEADERS = ("From", "To", "Cc", "Subject", "Message-ID")
HISTORY_TYPES = ("messageAdded", "messageDeleted", "labelAdded", "labelRemoved")
RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})
_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
_REASON = re.compile(r"[A-Za-z_]{1,60}")

# Returns an access token. Called with True when the last one was refused, to get a new one.
TokenSource = Callable[[bool], Awaitable[str]]


def _reason(response: httpx.Response) -> str:
    """Google's own word for what went wrong, such as `accessNotConfigured`. A fixed
    vocabulary of Google's, so it is safe to log. Anything else becomes the status code."""
    try:
        error = response.json().get("error", {})
        reason = error.get("errors", [{}])[0].get("reason") or error.get("status")
    except (ValueError, AttributeError, IndexError, TypeError):
        reason = None
    if isinstance(reason, str) and _REASON.fullmatch(reason):
        return reason
    return f"http_{response.status_code}"


def parse_message(resource: Mapping[str, Any]) -> MessageMeta:
    """A `users.messages` resource in `metadata` format as a `MessageMeta`. Everything is
    cut to the lengths the model allows: a header is as long as its sender made it."""
    headers: dict[str, str] = {}
    for header in (resource.get("payload") or {}).get("headers") or []:
        name, value = header.get("name"), header.get("value")
        if isinstance(name, str) and isinstance(value, str):
            # The first of a repeated header counts, as it does for a mail client.
            headers.setdefault(name.lower(), value)
    # Label and thread IDs are Gmail's own. Anything else in their place is left out.
    labels = [
        label
        for label in resource.get("labelIds") or []
        if isinstance(label, str) and _ID.fullmatch(label)
    ]
    provider_id, thread_id = str(resource["id"]), resource.get("threadId")
    if _ID.fullmatch(provider_id) is None:
        raise ValueError("not a message ID")
    if not (isinstance(thread_id, str) and _ID.fullmatch(thread_id)):
        thread_id = None
    recipients = split_addresses(headers.get("to", "")) + split_addresses(headers.get("cc", ""))
    return MessageMeta(
        provider_id=provider_id,
        thread_id=thread_id,
        message_id=cut(headers["message-id"], MAX_HEADER_CHARS)
        if "message-id" in headers
        else None,
        sender=cut(headers.get("from", ""), MAX_HEADER_CHARS),
        recipients=tuple(cut(r, MAX_HEADER_CHARS) for r in recipients[:MAX_RECIPIENTS]),
        subject=cut(headers.get("subject", ""), MAX_SUBJECT_CHARS),
        # Gmail escapes the snippet for HTML.
        snippet=cut(html.unescape(str(resource.get("snippet") or "")), MAX_SNIPPET_CHARS),
        received_at=datetime.fromtimestamp(int(resource["internalDate"]) / 1000, tz=UTC),
        labels=tuple(labels[:MAX_LABELS]),
        in_inbox="INBOX" in labels,
        in_sent="SENT" in labels,
        unread="UNREAD" in labels,
        size_bytes=int(resource.get("sizeEstimate") or 0),
    )


def _number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _inline_data(body: Mapping[str, Any]) -> bytes | None:
    """The bytes of a part that came inside the answer. None where Gmail hands them out
    apart, under an attachment ID: that is not followed, and the result says that text is
    missing."""
    encoded = body.get("data")
    if isinstance(encoded, str):
        try:
            return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        except (binascii.Error, ValueError):
            return None
    return None if body.get("attachmentId") else b""


def _collect(part: Mapping[str, Any], leaves: list[Leaf], depth: int) -> None:
    """Add the parts of a `MessagePart` that are not made of other parts."""
    if len(leaves) >= MAX_PARTS or depth > MAX_DEPTH:
        return
    content_type = str(part.get("mimeType") or "").lower()
    filename = part.get("filename")
    filename = filename if isinstance(filename, str) and filename else None
    # Read by the standard library, which knows how a header's parameters are written.
    carrier = Message()
    for header in part.get("headers") or []:
        name, value = (
            (header.get("name"), header.get("value")) if isinstance(header, dict) else (0, 0)
        )
        if (
            isinstance(name, str)
            and isinstance(value, str)
            and name.lower() in ("content-type", "content-disposition")
            and name not in carrier
        ):
            carrier[name] = value
    attached = is_attached(content_type, carrier.get_content_disposition(), filename)
    children = part.get("parts")
    if isinstance(children, list) and children and not attached:
        for child in children:
            if isinstance(child, dict):
                _collect(child, leaves, depth + 1)
        return
    body = part.get("body")
    body = body if isinstance(body, dict) else {}
    leaves.append(
        Leaf(
            content_type=content_type,
            # A file's content is never asked for.
            data=None if attached else _inline_data(body),
            charset=carrier.get_content_charset(),
            filename=filename,
            size=_number(body.get("size")),
            attached=attached,
        )
    )


def parse_content(payload: Mapping[str, Any]) -> MessageContent:
    """What a message in `full` format says, from its `payload`."""
    leaves: list[Leaf] = []
    _collect(payload, leaves, 0)
    return compose(leaves)


class GmailProvider:
    def __init__(self, http: httpx.AsyncClient, token: TokenSource) -> None:
        self._http = http
        self._token = token

    async def _send(self, path: str, params: Mapping[str, Any], token: str) -> httpx.Response:
        try:
            return await self._http.get(
                f"{API}{path}", params=params, headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError:
            raise MailUnavailableError("no answer") from None

    async def _get(self, path: str, params: Mapping[str, Any]) -> httpx.Response:
        """One GET. A 401 gets one more try with a new access token, as Google's error
        guide says. Everything else is turned into one of the provider's errors, except
        200 and 404, which the caller reads."""
        response = await self._send(path, params, await self._token(False))
        if response.status_code == httpx.codes.UNAUTHORIZED:
            response = await self._send(path, params, await self._token(True))
        status = response.status_code
        if status in (httpx.codes.OK, httpx.codes.NOT_FOUND):
            return response
        reason = _reason(response)
        if status == httpx.codes.BAD_REQUEST and "pageToken" in params:
            # Google does not say whether a page token can stop working, or what it
            # answers when one has. Whatever the cause of a refused request that carried
            # one, the listing can always be started again from its first page.
            raise PageExpiredError(reason)
        if status == httpx.codes.UNAUTHORIZED:
            raise MailAuthError(reason)
        if status == httpx.codes.TOO_MANY_REQUESTS or reason in RATE_LIMIT_REASONS:
            raise MailRateLimitedError(reason)
        # A 403 that is not about rate is about the project or the account: the API is not
        # enabled, or an administrator blocks it. The credential itself is not refused.
        raise MailUnavailableError(reason)

    @staticmethod
    def _body(response: httpx.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError:
            raise MailUnavailableError("not JSON") from None
        if not isinstance(body, dict):
            raise MailUnavailableError("not an object")
        return body

    # Gmail keeps a record of changes: `users.history`. And a message keeps its ID.
    follows_changes = True
    ids_last = True

    async def current_cursor(self) -> str:
        response = await self._get("/profile", {})
        history_id = str(self._body(response).get("historyId") or "")
        if response.status_code != httpx.codes.OK or not 0 < len(history_id) <= MAX_CURSOR_CHARS:
            raise MailUnavailableError("no history ID")
        return history_id

    async def list_recent(self, *, since: datetime, page: str | None) -> Listing:
        params: dict[str, Any] = {
            # Seconds since 1970: a date would be read as midnight in Pacific time.
            "q": f"(in:inbox OR in:sent) after:{int(since.timestamp())}",
            "maxResults": LIST_PAGE_SIZE,
        }
        if page is not None:
            params["pageToken"] = page
        response = await self._get("/messages", params)
        if response.status_code != httpx.codes.OK:
            if page is not None:
                raise PageExpiredError("listing not found")
            raise MailUnavailableError("listing not found")
        body = self._body(response)
        ids = [
            str(m["id"]) for m in body.get("messages") or [] if isinstance(m, dict) and "id" in m
        ]
        return Listing(ids=tuple(ids), next_page=_page_token(body))

    async def fetch(self, provider_id: str) -> MessageMeta | None:
        if _ID.fullmatch(provider_id) is None:
            # Not an ID Gmail gives out. It is not put into a URL.
            return None
        response = await self._get(
            f"/messages/{provider_id}",
            {"format": "metadata", "metadataHeaders": list(METADATA_HEADERS)},
        )
        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        try:
            return parse_message(self._body(response))
        except (KeyError, ValueError, TypeError):
            raise MailUnavailableError("a message that cannot be read") from None

    async def content(self, provider_id: str) -> MessageContent | None:
        """What a message says. `full` gives the text parts and leaves the files out.
        Reading a message this way does not mark it as read."""
        if _ID.fullmatch(provider_id) is None:
            return None
        response = await self._get(f"/messages/{provider_id}", {"format": "full"})
        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        payload = self._body(response).get("payload")
        if not isinstance(payload, dict):
            raise MailUnavailableError("a message that cannot be read")
        # Turning a long HTML message into text takes a while. Not on the event loop.
        return await asyncio.to_thread(parse_content, payload)

    async def labels(self) -> tuple[MailLabel, ...]:
        """The mailbox's labels: the IDs messages carry and the names the owner sees."""
        response = await self._get("/labels", {})
        if response.status_code != httpx.codes.OK:
            raise MailUnavailableError("labels not found")
        found: list[MailLabel] = []
        for label in self._body(response).get("labels") or []:
            label_id, name = (
                (label.get("id"), label.get("name")) if isinstance(label, dict) else (0, 0)
            )
            if isinstance(label_id, str) and _ID.fullmatch(label_id) and isinstance(name, str):
                found.append(
                    MailLabel(
                        id=label_id,
                        name=cut(name, MAX_LABEL_NAME_CHARS),
                        system=label.get("type") == "system",
                    )
                )
        return tuple(found)

    async def changes(self, *, cursor: str, page: str | None) -> Changes:
        params: dict[str, Any] = {
            "startHistoryId": cursor,
            "maxResults": HISTORY_PAGE_SIZE,
            "historyTypes": list(HISTORY_TYPES),
        }
        if page is not None:
            params["pageToken"] = page
        response = await self._get("/history", params)
        if response.status_code == httpx.codes.NOT_FOUND:
            # Google's reference: an outdated or invalid ID gives 404, and the client
            # does a full sync.
            raise CursorExpiredError("history ID no longer valid")
        body = self._body(response)
        changed, removed = dict[str, None](), dict[str, None]()
        for record in body.get("history") or []:
            for kind in ("messagesAdded", "labelsAdded", "labelsRemoved"):
                for provider_id in _ids(record.get(kind)):
                    changed[provider_id] = None
            for provider_id in _ids(record.get("messagesDeleted")):
                removed[provider_id] = None
        next_page = _page_token(body)
        history_id = str(body.get("historyId") or "")
        if len(history_id) > MAX_CURSOR_CHARS:
            raise MailUnavailableError("a history ID that cannot be kept")
        return Changes(
            # Deleted for good wins over whatever happened to it before.
            changed=tuple(pid for pid in changed if pid not in removed),
            removed=tuple(removed),
            next_page=next_page,
            cursor=history_id if next_page is None and history_id else None,
        )


def _page_token(body: Mapping[str, Any]) -> str | None:
    """Where a listing continues. It is stored between runs, so one that could not be
    stored is refused here and not when the state is saved."""
    token = body.get("nextPageToken")
    if token is None:
        return None
    if not isinstance(token, str) or not 0 < len(token) <= MAX_PAGE_CHARS:
        raise MailUnavailableError("a page token that cannot be kept")
    return token


def _ids(entries: Sequence[Any] | None) -> list[str]:
    found: list[str] = []
    for entry in entries or []:
        message = entry.get("message") if isinstance(entry, dict) else None
        if isinstance(message, dict) and "id" in message:
            found.append(str(message["id"]))
    return found
