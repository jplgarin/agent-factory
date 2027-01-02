"""A Gmail mailbox behind the API methods the sync and the mail tools use, for tests. No
test calls the real API. The JSON has the shape of Google's reference: `users.getProfile`,
`users.messages.list` and `get` (in `metadata` and in `full` format), `users.history.list`,
`users.labels.list`, and for the tools that change a mailbox `users.messages.modify`,
`users.labels.create`, `users.drafts.create`, `users.drafts.list` and `users.drafts.get`,
and for the owner's send `users.drafts.send`.

Where Google's pages say nothing, the fake does what a real mailbox was seen to do. A
draft gets a Message-ID of Gmail's own, whatever the request carried: seen with the
first real draft (docs/MAIL_TOOLS.md)."""

import base64
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage, Message
from email.policy import SMTP
from typing import Any

import httpx

from integrations.mail.gmail import API

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
TOKEN = "ya29.synthetic-gmail-access-token"
ADDRESS = "alex.example@example.com"


def clock() -> Callable[[], datetime]:
    """A clock that reads NOW when it is made and runs on from there, for a sync of this
    fake's mail. By the real clock the messages would grow older with every day that
    passes, until they fell out of the thirty days a mailbox is copied for. It runs and
    does not stand still, because a sync tells what it has seen by when it saw it."""
    made = time.monotonic()
    return lambda: NOW + timedelta(seconds=time.monotonic() - made)


def _error(status: int, reason: str, message: str) -> httpx.Response:
    body = {
        "error": {
            "code": status,
            "message": message,
            "errors": [{"message": message, "domain": "global", "reason": reason}],
        }
    }
    return httpx.Response(status, json=body)


def payload_of(part: Message, part_id: str = "") -> dict[str, Any]:
    """A message, or a part of one, as a `MessagePart` of Google's reference: a part made
    of parts lists them, a part with text carries it as base64url, and a file carries an
    attachment ID in place of its content."""
    payload: dict[str, Any] = {
        "partId": part_id,
        "mimeType": part.get_content_type(),
        "filename": part.get_filename() or "",
        "headers": [{"name": name, "value": str(value)} for name, value in part.items()],
    }
    if part.is_multipart():
        payload["body"] = {"size": 0}
        payload["parts"] = [
            payload_of(child, f"{part_id}.{number}" if part_id else str(number))
            for number, child in enumerate(part.get_payload())
            if isinstance(child, Message)
        ]
        return payload
    content = part.get_payload(decode=True)
    content = content if isinstance(content, bytes) else b""
    if part.get_filename():
        payload["body"] = {"attachmentId": f"ANGjdJ-synthetic-{part_id}", "size": len(content)}
    else:
        payload["body"] = {
            "size": len(content),
            "data": base64.urlsafe_b64encode(content).decode().rstrip("="),
        }
    return payload


SYSTEM_LABELS = ("INBOX", "SENT", "UNREAD", "STARRED", "DRAFT", "SPAM", "TRASH")


@dataclass
class FakeGmail:
    valid_tokens: set[str] = field(default_factory=lambda: {TOKEN})
    # The labels the owner made, by ID.
    labels: dict[str, str] = field(default_factory=dict[str, str])
    # What a message says, for the ones that were delivered with a body.
    bodies: dict[str, Message] = field(default_factory=dict[str, Message])
    # The drafts of the mailbox, by ID: the message of each, as the standard library
    # reads what was sent, and the thread it was put into.
    drafts: dict[str, tuple[EmailMessage, str | None]] = field(
        default_factory=dict[str, tuple[EmailMessage, str | None]]
    )
    # The most drafts one listing hands over. Gmail's own limit is 500.
    draft_page_limit: int = 500
    # Every message that left the mailbox, as it was sent.
    sent: list[EmailMessage] = field(default_factory=list[EmailMessage])
    # Every request that changes something, as (method of the API, what it carried).
    writes: list[tuple[str, dict[str, Any]]] = field(
        default_factory=list[tuple[str, dict[str, Any]]]
    )
    messages: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    history: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    history_id: int = 5000
    # A startHistoryId below this is too old: 404.
    oldest_history: int = 0
    # Requests answered so far, as (method of the API, parameters).
    calls: list[tuple[str, dict[str, list[str]]]] = field(
        default_factory=list[tuple[str, dict[str, list[str]]]]
    )
    # Answers to give instead of the real ones, by API method, used up in order.
    failures: dict[str, list[httpx.Response | Exception]] = field(
        default_factory=dict[str, list[httpx.Response | Exception]]
    )
    # Answers to give to one particular call: (API method, which call of it, from 1).
    planned: dict[tuple[str, int], httpx.Response | Exception] = field(
        default_factory=dict[tuple[str, int], httpx.Response | Exception]
    )

    # What happens in the mailbox

    def _next(self) -> str:
        self.history_id += 7
        return str(self.history_id)

    def _brief(self, message_id: str) -> dict[str, Any]:
        message = self.messages[message_id]
        return {"id": message_id, "threadId": message["threadId"], "labelIds": message["labelIds"]}

    def deliver(
        self,
        message_id: str,
        *,
        labels: tuple[str, ...] = ("INBOX", "UNREAD", "CATEGORY_PERSONAL"),
        days_old: float = 1,
        sender: str = "Sam Sender <sam@example.com>",
        to: str = ADDRESS,
        cc: str | None = None,
        subject: str = "Lunch on Friday?",
        snippet: str = "Are you free on Friday? I&#39;d like to try the new place.",
        extra_headers: tuple[tuple[str, str], ...] = (),
        body: Message | str | None = None,
    ) -> None:
        """`body` is what the message says: a text, or a whole message built with the
        standard library, whose parts become the parts Gmail reports."""
        if isinstance(body, str):
            written = EmailMessage()
            written.set_content(body)
            body = written
        if body is not None:
            self.bodies[message_id] = body
        headers = [("From", sender), ("To", to), ("Subject", subject)]
        headers += [("Message-ID", f"<{message_id}@mail.example>"), ("Date", "ignored")]
        if cc is not None:
            headers.append(("Cc", cc))
        self.messages[message_id] = {
            "id": message_id,
            "threadId": f"thread{message_id}",
            "labelIds": list(labels),
            "snippet": snippet,
            "historyId": "0",
            "internalDate": str(int((NOW - timedelta(days=days_old)).timestamp() * 1000)),
            "sizeEstimate": 4096,
            "payload": {
                "mimeType": "text/plain",
                "headers": [{"name": n, "value": v} for n, v in [*headers, *extra_headers]],
            },
        }
        self.messages[message_id]["historyId"] = self._next()
        self.history.append(
            {"id": str(self.history_id), "messagesAdded": [{"message": self._brief(message_id)}]}
        )

    def relabel(
        self, message_id: str, *, add: tuple[str, ...] = (), remove: tuple[str, ...] = ()
    ) -> None:
        labels: list[str] = self.messages[message_id]["labelIds"]
        for label in remove:
            labels.remove(label)
        labels.extend(add)
        record: dict[str, Any] = {"id": self._next()}
        if add:
            record["labelsAdded"] = [{"message": self._brief(message_id), "labelIds": list(add)}]
        if remove:
            record["labelsRemoved"] = [
                {"message": self._brief(message_id), "labelIds": list(remove)}
            ]
        self.history.append(record)

    def delete(self, message_id: str) -> None:
        brief = self._brief(message_id)
        del self.messages[message_id]
        self.history.append({"id": self._next(), "messagesDeleted": [{"message": brief}]})

    def expire_history(self) -> None:
        self.oldest_history = self.history_id + 1
        self.history_id += 100

    def fail(self, method: str, *answers: httpx.Response | Exception) -> None:
        """Answer the next calls of `method` with these instead."""
        self.failures.setdefault(method, []).extend(answers)

    def fail_call(self, method: str, nth: int, answer: httpx.Response | Exception) -> None:
        """Answer the `nth` call of `method`, counted from 1 over the fake's life, with
        this instead."""
        self.planned[(method, nth)] = answer

    def count(self, method: str) -> int:
        return sum(1 for called, _ in self.calls if called == method)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.answer), timeout=5)

    # The API

    def answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        assert url.startswith(API), url
        path = url.removeprefix(API)
        params = {key: request.url.params.get_list(key) for key in request.url.params}
        if request.method == "POST":
            return self._change(request, path)
        assert request.method == "GET", request.method
        method = (
            "getProfile"
            if path == "/profile"
            else "history.list"
            if path == "/history"
            else "labels.list"
            if path == "/labels"
            else "messages.list"
            if path == "/messages"
            else "drafts.list"
            if path == "/drafts"
            else "drafts.get"
            if path.startswith("/drafts/")
            else "messages.get"
        )
        self.calls.append((method, params))
        failure = self.planned.pop((method, self.count(method)), None)
        if failure is None and self.failures.get(method):
            failure = self.failures[method].pop(0)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if token not in self.valid_tokens:
            return _error(401, "authError", "Invalid Credentials")
        if method == "getProfile":
            return httpx.Response(
                200,
                json={
                    "emailAddress": ADDRESS,
                    "messagesTotal": len(self.messages),
                    "threadsTotal": len(self.messages),
                    "historyId": str(self.history_id),
                },
            )
        if method == "labels.list":
            return self._labels()
        if method == "messages.list":
            return self._list(params)
        if method == "drafts.list":
            return self._drafts(params)
        if method == "drafts.get":
            return self._draft_read(path.removeprefix("/drafts/"), params)
        if method == "history.list":
            return self._history(params)
        return self._get(path.removeprefix("/messages/"), params)

    def _list(self, params: dict[str, list[str]]) -> httpx.Response:
        query = params["q"][0]
        after = re.search(r"after:(\d+)", query)
        assert after is not None, query
        assert "(in:inbox OR in:sent)" in query, query
        found = sorted(
            (
                m
                for m in self.messages.values()
                if {"INBOX", "SENT"} & set(m["labelIds"])
                and int(m["internalDate"]) / 1000 > int(after[1])
            ),
            key=lambda m: int(m["internalDate"]),
            reverse=True,
        )
        size = int(params["maxResults"][0])
        start = int(params.get("pageToken", ["0"])[0])
        body: dict[str, Any] = {"resultSizeEstimate": len(found)}
        page = found[start : start + size]
        if page:
            # The real API leaves `messages` out when there are none.
            body["messages"] = [{"id": m["id"], "threadId": m["threadId"]} for m in page]
        if start + size < len(found):
            body["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=body)

    def _get(self, message_id: str, params: dict[str, list[str]]) -> httpx.Response:
        message = self.messages.get(message_id)
        if message is None:
            return _error(404, "notFound", "Requested entity was not found.")
        if params["format"] == ["full"]:
            return self._full(message)
        assert params["format"] == ["metadata"], params
        wanted = {name.lower() for name in params.get("metadataHeaders", [])}
        resource = dict(message)
        resource["payload"] = {
            "mimeType": message["payload"]["mimeType"],
            "headers": [h for h in message["payload"]["headers"] if h["name"].lower() in wanted],
        }
        return httpx.Response(200, json=resource)

    def _drafts(self, params: dict[str, list[str]]) -> httpx.Response:
        """The drafts of the mailbox, a page at a time. A listing says of each draft its
        ID, and the ID and the thread of its message, and no more (Google's reference)."""
        assert set(params) <= {"maxResults", "pageToken"}, params
        listed = [
            {"id": draft_id, "message": {"id": f"of{draft_id}", "threadId": thread or draft_id}}
            for draft_id, (_, thread) in self.drafts.items()
        ]
        size = min(int(params["maxResults"][0]), self.draft_page_limit)
        start = int(params.get("pageToken", ["0"])[0])
        # The real API leaves `drafts` out when there are none.
        body: dict[str, Any] = {"resultSizeEstimate": len(listed)}
        if listed[start : start + size]:
            body["drafts"] = listed[start : start + size]
        if start + size < len(listed):
            body["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=body)

    def _draft_read(self, draft_id: str, params: dict[str, list[str]]) -> httpx.Response:
        """One draft with its message in `full` format: every header, and the text
        inside the answer. Or in `raw` format: the whole message as Gmail keeps it."""
        assert params in ({"format": ["full"]}, {"format": ["raw"]}), params
        if draft_id not in self.drafts:
            return _error(404, "notFound", "Requested entity was not found.")
        written, _ = self.drafts[draft_id]
        if params["format"] == ["raw"]:
            raw = base64.urlsafe_b64encode(written.as_bytes()).decode("ascii")
            message = self._brief(f"of{draft_id}") | {"raw": raw}
        else:
            message = self._brief(f"of{draft_id}") | {"payload": payload_of(written)}
        return httpx.Response(200, json={"id": draft_id, "message": message})

    def _send_draft(self, body: dict[str, Any]) -> httpx.Response:
        """`users.drafts.send`: the draft goes out as it is in the mailbox, to whoever
        its headers name. It leaves the drafts and becomes a message of sent mail, in the
        thread it was in."""
        assert set(body) == {"id"}, body
        if body["id"] not in self.drafts:
            return _error(404, "notFound", "Requested entity was not found.")
        written, thread = self.drafts.pop(body["id"])
        self.delete(f"of{body['id']}")
        self.sent.append(written)
        sent_id = f"sent{len(self.sent)}"
        self.deliver(
            sent_id,
            labels=("SENT",),
            days_old=0,
            sender=str(written["From"]),
            to=str(written["To"]),
            subject=str(written["Subject"]),
        )
        self.messages[sent_id]["threadId"] = thread or sent_id
        return httpx.Response(200, json=self._brief(sent_id))

    def keep_draft(self, written: EmailMessage, thread: str | None) -> str:
        """Put a draft into the mailbox, as Gmail does for a request or as its owner
        does by writing one. Returns the draft's ID."""
        draft_id = f"r{len(self.drafts) + 1}"
        # Gmail gives a draft a Message-ID of its own, whatever it was handed.
        del written["Message-ID"]
        written["Message-ID"] = f"<CAsynthetic{len(self.drafts) + 1}@mail.gmail.com>"
        self.drafts[draft_id] = (written, thread)
        # A draft is a message of the mailbox too, with the label DRAFT, and the history
        # tells of it like of any other.
        self.deliver(
            f"of{draft_id}",
            labels=("DRAFT",),
            days_old=0,
            sender=str(written["From"]),
            to=str(written["To"]),
            subject=str(written["Subject"]),
        )
        self.messages[f"of{draft_id}"]["threadId"] = thread or draft_id
        return draft_id

    def discard_draft(self, draft_id: str) -> None:
        """What the owner does by throwing a draft away."""
        del self.drafts[draft_id]
        self.delete(f"of{draft_id}")

    def _draft(self, body: dict[str, Any]) -> httpx.Response:
        """A new draft, out of a whole message in base64url (Google's guide to drafts)."""
        assert set(body) == {"message"}, body
        assert set(body["message"]) <= {"raw", "threadId"}, body
        raw = base64.urlsafe_b64decode(body["message"]["raw"])
        thread = body["message"].get("threadId")
        if thread is not None and thread not in {m["threadId"] for m in self.messages.values()}:
            return _error(404, "notFound", "Requested entity was not found.")
        written = message_from_bytes(raw, policy=SMTP)
        assert isinstance(written, EmailMessage)
        draft_id = self.keep_draft(written, thread)
        return httpx.Response(200, json={"id": draft_id, "message": self._brief(f"of{draft_id}")})

    def _change(self, request: httpx.Request, path: str) -> httpx.Response:
        """The requests that change something: a message's labels, a new label, and a new
        draft."""
        modify = re.fullmatch(r"/messages/([^/]+)/modify", path)
        method = (
            "messages.modify"
            if modify
            else "drafts.create"
            if path == "/drafts"
            else "drafts.send"
            if path == "/drafts/send"
            else "labels.create"
        )
        assert modify or path in ("/labels", "/drafts", "/drafts/send"), path
        body = json.loads(request.content)
        self.calls.append((method, {}))
        failure = self.planned.pop((method, self.count(method)), None)
        if failure is None and self.failures.get(method):
            failure = self.failures[method].pop(0)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if token not in self.valid_tokens:
            return _error(401, "authError", "Invalid Credentials")
        self.writes.append((method, body))
        if method == "drafts.create":
            return self._draft(body)
        if method == "drafts.send":
            return self._send_draft(body)
        if modify is None:
            assert set(body) == {"name", "labelListVisibility", "messageListVisibility"}, body
            if body["name"].casefold() in {name.casefold() for name in SYSTEM_LABELS}:
                # Google's guide to labels: a name of Gmail's own cannot be made.
                return _error(400, "invalidArgument", "Invalid label name")
            if body["name"].casefold() in {name.casefold() for name in self.labels.values()}:
                # Google's reference does not say what a name that is taken is answered
                # with. The adapter does not depend on it: after any refusal it looks
                # whether the label is there.
                return _error(409, "aborted", "Label name exists or conflicts")
            label_id = f"Label_{len(self.labels) + 1}"
            self.labels[label_id] = body["name"]
            return httpx.Response(200, json={"id": label_id, "name": body["name"], "type": "user"})
        message = self.messages.get(modify[1])
        if message is None:
            return _error(404, "notFound", "Requested entity was not found.")
        assert set(body) == {"addLabelIds", "removeLabelIds"}, body
        known = {*SYSTEM_LABELS, *self.labels, *message["labelIds"]}
        if not set(body["addLabelIds"]) <= known:
            return _error(400, "invalidArgument", "Invalid label")
        # As in the mailbox: a label that is there is not added twice, and taking away
        # one that is not there changes nothing.
        add = tuple(label for label in body["addLabelIds"] if label not in message["labelIds"])
        remove = tuple(label for label in body["removeLabelIds"] if label in message["labelIds"])
        if add or remove:
            self.relabel(message["id"], add=add, remove=remove)
        return httpx.Response(200, json=self._brief(message["id"]))

    def _full(self, message: dict[str, Any]) -> httpx.Response:
        """The message with its parts. Its own headers come first, as Gmail gives them,
        and then the ones of its content."""
        body = self.bodies.get(message["id"])
        resource = dict(message)
        if body is not None:
            payload = payload_of(body)
            payload["headers"] = [*message["payload"]["headers"], *payload["headers"]]
            resource["payload"] = payload
        return httpx.Response(200, json=resource)

    def _labels(self) -> httpx.Response:
        # The reference: each label has an id, a name, two visibilities and a type.
        system = [{"id": name, "name": name, "type": "system"} for name in SYSTEM_LABELS]
        user = [
            {
                "id": label_id,
                "name": name,
                "type": "user",
                "messageListVisibility": "show",
                "labelListVisibility": "labelShow",
            }
            for label_id, name in self.labels.items()
        ]
        return httpx.Response(200, json={"labels": [*system, *user]})

    def _history(self, params: dict[str, list[str]]) -> httpx.Response:
        start_id = int(params["startHistoryId"][0])
        if start_id < self.oldest_history:
            return _error(404, "notFound", "Requested entity was not found.")
        assert set(params["historyTypes"]) == {
            "messageAdded",
            "messageDeleted",
            "labelAdded",
            "labelRemoved",
        }
        records = [record for record in self.history if int(record["id"]) > start_id]
        size = int(params["maxResults"][0])
        start = int(params.get("pageToken", ["0"])[0])
        body: dict[str, Any] = {"historyId": str(self.history_id)}
        page = records[start : start + size]
        if page:
            body["history"] = page
        if start + size < len(records):
            body["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=body)


def rate_limited(reason: str = "userRateLimitExceeded") -> httpx.Response:
    return _error(403, reason, "User Rate Limit Exceeded")


def too_many_requests() -> httpx.Response:
    return _error(429, "rateLimitExceeded", "Too many requests: User-rate limit exceeded")


def not_enabled() -> httpx.Response:
    return _error(403, "accessNotConfigured", "Gmail API has not been used in project 1 before")


def stale_page() -> httpx.Response:
    """A refused request that carried a page token. Google does not document whether a page
    token can stop working, or what it answers when one has. This is the shape of its other
    400 answers, and nothing in the adapter depends on more than the status."""
    return _error(400, "invalidArgument", "Invalid pageToken")
