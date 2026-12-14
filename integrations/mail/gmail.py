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
from contextlib import suppress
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
    MailDraftGoneError,
    MailNotSentError,
    MailRateLimitedError,
    MailUnavailableError,
    PageExpiredError,
)
from core.mail.reply import GONE, UNREADABLE, ReplyDraft, as_message, difference
from core.mail.sender_check import sender_check
from integrations.mail.content import MAX_DEPTH, MAX_PARTS, Leaf, compose, is_attached
from integrations.mail.text import cut, cut_sender, split_addresses

API = "https://gmail.googleapis.com/gmail/v1/users/me"
# A listed message costs one metadata fetch of 20 quota units, and a user may spend 6,000
# units a minute. Pages are kept small so that one page stays far below that.
LIST_PAGE_SIZE = 50
HISTORY_PAGE_SIZE = 25
# Looking for a draft: the most Gmail lists at once, how many such pages are read, and
# how many drafts of one thread are opened. A mailbox or a thread with more is not
# looked through, and that is said.
DRAFT_PAGE_SIZE = 500
MAX_DRAFT_PAGES = 10
MAX_THREAD_DRAFTS = 20
RESULTS_HEADER = "Authentication-Results"
METADATA_HEADERS = ("From", "To", "Cc", "Subject", "Message-ID", RESULTS_HEADER)
# The name Gmail's receiving servers sign what they found out about a sender with. Read
# off the header of delivered mail; Google's help page "Check if your Gmail message is
# authenticated" shows the same one.
RESULTS_WRITTEN_BY = ("mx.google.com",)
# Gmail's own labels for where a message is and whether it was read.
INBOX, SENT, UNREAD = "INBOX", "SENT", "UNREAD"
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
    # Every server on the way may have written one of these. Gmail gives them in the
    # order they stand in the message, its own on top.
    results: list[str] = []
    for header in (resource.get("payload") or {}).get("headers") or []:
        name, value = header.get("name"), header.get("value")
        if isinstance(name, str) and isinstance(value, str):
            # The first of a repeated header counts, as it does for a mail client.
            headers.setdefault(name.lower(), value)
            if name.lower() == RESULTS_HEADER.lower():
                results.append(value)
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
    sender = cut_sender(headers.get("from", ""), MAX_HEADER_CHARS)
    return MessageMeta(
        provider_id=provider_id,
        thread_id=thread_id,
        message_id=cut(headers["message-id"], MAX_HEADER_CHARS)
        if "message-id" in headers
        else None,
        sender=sender,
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
        sender_check=sender_check(results, sender, written_by=RESULTS_WRITTEN_BY),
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

    async def _send(
        self,
        method: str,
        path: str,
        token: str,
        params: Mapping[str, Any] | None,
        body: Mapping[str, Any] | None,
    ) -> httpx.Response:
        try:
            return await self._http.request(
                method,
                f"{API}{path}",
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError:
            raise MailUnavailableError("no answer") from None

    async def _ask(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        """One request. A 401 gets one more try with a new access token, as Google's error
        guide says. Everything else is turned into one of the provider's errors, except
        200 and 404, which the caller reads."""
        response = await self._send(method, path, await self._token(False), params, body)
        if response.status_code == httpx.codes.UNAUTHORIZED:
            # Refused before it did anything, so asking again repeats nothing.
            response = await self._send(method, path, await self._token(True), params, body)
        status = response.status_code
        if status in (httpx.codes.OK, httpx.codes.NOT_FOUND):
            return response
        reason = _reason(response)
        if status == httpx.codes.BAD_REQUEST and params is not None and "pageToken" in params:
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

    async def _get(self, path: str, params: Mapping[str, Any]) -> httpx.Response:
        return await self._ask("GET", path, params=params)

    async def _post(self, path: str, body: Mapping[str, Any]) -> httpx.Response:
        return await self._ask("POST", path, body=body)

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

    # Changing a message. Nothing here deletes or sends: `gmail.modify` would allow both,
    # and this adapter has no method for either.

    async def _modify(
        self, provider_id: str, *, add: Sequence[str] = (), remove: Sequence[str] = ()
    ) -> bool:
        """Add and remove labels of one message. Doing it twice changes nothing more.
        False if the message no longer exists."""
        if _ID.fullmatch(provider_id) is None:
            return False
        response = await self._post(
            f"/messages/{provider_id}/modify",
            {"addLabelIds": list(add), "removeLabelIds": list(remove)},
        )
        return response.status_code == httpx.codes.OK

    async def mark_read(self, provider_id: str) -> bool:
        return await self._modify(provider_id, remove=(UNREAD,))

    async def archive(self, provider_id: str, under: str | None = None) -> bool:
        """Out of the inbox, which is what archiving is in Gmail. The message keeps its
        labels and stays in All Mail, so there is nowhere to file it `under`."""
        return await self._modify(provider_id, remove=(INBOX,))

    async def add_labels(self, provider_id: str, names: Sequence[str]) -> bool:
        """Give a message labels by their names, making the ones that are not there yet.
        Only a label somebody made is ever given this way. Gmail's own are left out, so
        nothing that asks for a label by name can put a message in the bin or in spam."""
        if _ID.fullmatch(provider_id) is None:
            return False
        # Compared without regard to case: a label the owner made as af/finance is that
        # label. Google's reference does not say whether Gmail would keep both.
        known = {
            label.name.casefold(): label.id for label in await self.labels() if not label.system
        }
        ids: list[str] = []
        for name in names:
            label_id = known.get(name.casefold()) or await self._make_label(name)
            ids.append(label_id)
        return await self._modify(provider_id, add=ids)

    async def find_draft(self, reply: ReplyDraft) -> str | None:
        """The ID of the draft in the mailbox that is this reply, if there is one: a
        draft in the thread of the message that is answered, which names that message
        and says the same text.

        The Message-ID a reply carries does not find it. Gmail gives a draft a
        Message-ID of its own, as the first real draft showed (docs/MAIL_TOOLS.md). So
        the drafts are listed, and the ones of the thread are read."""
        if reply.thread_id is None or reply.in_reply_to is None:
            # A reply that joined no thread has nothing it can be found by.
            return None
        page: str | None = None
        opened = 0
        for _ in range(MAX_DRAFT_PAGES):
            params: dict[str, Any] = {"maxResults": DRAFT_PAGE_SIZE}
            if page is not None:
                params["pageToken"] = page
            try:
                response = await self._get("/drafts", params)
            except PageExpiredError:
                raise MailUnavailableError("drafts that could not be listed") from None
            if response.status_code != httpx.codes.OK:
                # Not knowing whether the draft is there is not the same as its not
                # being there: a second one would be made.
                raise MailUnavailableError("drafts that could not be listed")
            body = self._body(response)
            # Gmail leaves `drafts` out when there are none.
            drafts = body.get("drafts", [])
            if not isinstance(drafts, list):
                raise MailUnavailableError("drafts that could not be read")
            for draft in drafts:
                draft_id, thread = _listed(draft)
                if thread != reply.thread_id:
                    continue
                opened += 1
                if opened > MAX_THREAD_DRAFTS:
                    raise MailUnavailableError("more drafts in a thread than are read")
                if await self._is_this_reply(draft_id, reply):
                    return draft_id
            page = _page_token(body)
            if page is None:
                return None
        raise MailUnavailableError("more drafts than are looked through")

    async def _is_this_reply(self, draft_id: str, reply: ReplyDraft) -> bool:
        """Whether a draft of the mailbox is the one this system would write for `reply`:
        plain text and nothing else, in answer to the same message, with the same text.
        `full` hands over a text inside the answer and a file by reference only, so a
        draft of the owner's with files is not downloaded to be told apart."""
        response = await self._get(f"/drafts/{draft_id}", {"format": "full"})
        if response.status_code == httpx.codes.NOT_FOUND:
            # Thrown away or sent since it was listed.
            return False
        message = self._body(response).get("message")
        payload = message.get("payload") if isinstance(message, dict) else None
        if response.status_code != httpx.codes.OK or not isinstance(payload, dict):
            raise MailUnavailableError("a draft that could not be read")
        if payload.get("mimeType") != "text/plain":
            return False
        answered = [
            # A header that was folded over two lines may be handed back with the blank
            # the fold left. An ID holds none, so nothing else is let through by this.
            "".join(value.split()) if isinstance(value := header.get("value"), str) else value
            for header in payload.get("headers") or []
            if isinstance(header, dict) and str(header.get("name")).lower() == "in-reply-to"
        ]
        if answered[:1] != [reply.in_reply_to]:
            return False
        body = payload.get("body")
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, str):
            return False
        try:
            text = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8")
        except ValueError:
            return False
        # A mail server ends a line with two characters and a text with a line end.
        return text.replace("\r\n", "\n").rstrip("\n") == reply.body.rstrip("\n")

    async def create_draft(self, reply: ReplyDraft) -> str | None:
        """Put a reply into the mailbox's drafts, in the thread of the message it answers.
        None if that message, and so its thread, no longer exists."""
        raw = base64.urlsafe_b64encode(as_message(reply)).decode("ascii")
        message: dict[str, Any] = {"raw": raw}
        if reply.thread_id is not None and _ID.fullmatch(reply.thread_id):
            message["threadId"] = reply.thread_id
        response = await self._post("/drafts", {"message": message})
        if response.status_code == httpx.codes.NOT_FOUND and "threadId" in message:
            # The one thing the request names that can be missing.
            return None
        made = self._body(response).get("id") if response.status_code == httpx.codes.OK else None
        if isinstance(made, str) and _ID.fullmatch(made):
            return made
        raise MailUnavailableError("a draft that could not be made")

    async def draft_differs(self, reply: ReplyDraft, draft_id: str) -> str | None:
        """What about the draft is no longer as it was written, or None if the mailbox
        holds it still as written. The whole message is read, as Gmail keeps it,
        because that is what a send hands out: a recipient or a file somebody added
        since would go with it."""
        if _ID.fullmatch(draft_id) is None:
            return GONE
        response = await self._get(f"/drafts/{draft_id}", {"format": "raw"})
        if response.status_code == httpx.codes.NOT_FOUND:
            # Sent or thrown away since.
            return GONE
        message = self._body(response).get("message")
        raw = message.get("raw") if isinstance(message, dict) else None
        if response.status_code != httpx.codes.OK or not isinstance(raw, str):
            raise MailUnavailableError("a draft that could not be read")
        try:
            written = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        except ValueError:
            return UNREADABLE
        return difference(written, reply)

    async def send_draft(self, reply: ReplyDraft, draft_id: str) -> str | None:
        """Have Gmail send the draft, as it is in the mailbox. Gmail takes it out of the
        drafts and files it as sent mail, in the conversation it answers. Returns Gmail's
        ID of the sent message.

        A refusal is certain: Gmail answers one before it does anything. No answer, or
        an error of Gmail's own, leaves open whether the message went out."""
        if _ID.fullmatch(draft_id) is None:
            raise MailDraftGoneError("not a draft's ID")
        body = {"id": draft_id}
        path = "/drafts/send"
        response = await self._send("POST", path, await self._token(False), None, body)
        if response.status_code == httpx.codes.UNAUTHORIZED:
            # Refused before it did anything, so asking again repeats nothing.
            response = await self._send("POST", path, await self._token(True), None, body)
        status = response.status_code
        if status == httpx.codes.NOT_FOUND:
            raise MailDraftGoneError("no such draft")
        if httpx.codes.BAD_REQUEST <= status < httpx.codes.INTERNAL_SERVER_ERROR:
            raise MailNotSentError(_reason(response))
        if status != httpx.codes.OK:
            raise MailUnavailableError(_reason(response))
        try:
            sent = response.json()
        except ValueError:
            sent = None
        # Gmail said yes. What it calls the message is good to have, and no more.
        named = sent.get("id") if isinstance(sent, dict) else None
        return named if isinstance(named, str) and _ID.fullmatch(named) else None

    async def file_sent(self, reply: ReplyDraft, draft_id: str) -> bool:
        # Gmail did both when it sent the draft.
        return True

    async def _make_label(self, name: str) -> str:
        """Make a label and return its ID. If Gmail refuses because the label is there by
        now, made by another call or by the owner, that one is taken."""
        made: object = None
        # Refused, or not understood: whether the label is there now is looked up below.
        with suppress(MailUnavailableError):
            response = await self._post(
                "/labels",
                {"name": name, "labelListVisibility": "labelShow", "messageListVisibility": "show"},
            )
            if response.status_code == httpx.codes.OK:
                made = self._body(response).get("id")
        if isinstance(made, str) and _ID.fullmatch(made):
            return made
        for label in await self.labels():
            if not label.system and label.name.casefold() == name.casefold():
                return label.id
        raise MailUnavailableError("a label that could not be made")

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


def _listed(draft: object) -> tuple[str, str | None]:
    """The ID of a listed draft and the thread it is in. A listing says no more about
    a draft than these."""
    draft_id = draft.get("id") if isinstance(draft, dict) else None
    message = draft.get("message") if isinstance(draft, dict) else None
    thread = message.get("threadId") if isinstance(message, dict) else None
    if not isinstance(draft_id, str) or _ID.fullmatch(draft_id) is None:
        raise MailUnavailableError("a draft without a usable ID")
    return draft_id, thread if isinstance(thread, str) else None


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
