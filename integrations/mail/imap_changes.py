"""Changing one message of a mailbox on an IMAP server (SPEC 5.1, ADR 0006). iCloud Mail is
the first to use it.

The sync and the tools that read never come here: `integrations/mail/imap.py` opens a
folder read-only and sends no command that changes anything. Whatever changes a mailbox
is in this module, so that there is one place to read to know what can happen to a
message.

Three things can:

- A message is marked as read: the flag `\\Seen` is added to it.
- A message is filed: it is moved out of the inbox into the folder that is named like its
  label, `AF/finance` for the label of that name. The folder is made if it is missing.
- A reply is put into the folder for drafts: the one the owner named in the
  configuration, or else the one the server marks as such. It is a new message there,
  marked as a draft. Nothing is sent, and no other folder is appended to.

An IMAP server has folders and no labels, so a label changes nothing here. This system
keeps it, and filing the message is what makes it show in the mailbox.

Nothing here deletes a message. Moving one takes a copy that the server confirms, and only
then is the message in the inbox removed, by its own number (UID EXPUNGE, RFC 4315). The
two commands that would remove every message somebody marked for deletion, EXPUNGE and
CLOSE, are never sent. Neither is one that deletes or renames a folder. A server that
offers neither MOVE (RFC 6851) nor UID EXPUNGE is not asked to move anything.

A draft is found again by the Message-ID it was given: an IMAP server keeps a message as
it was handed over, so a search of the drafts' folder for that header finds it.
"""

import asyncio
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from imapclient.exceptions import IMAPClientAbortError, IMAPClientError

from core.mail.provider import (
    MailNoDraftsFolderError,
    MailNotPossibleError,
    MailUnavailableError,
)
from core.mail.reply import ReplyDraft, as_message
from integrations.mail.imap import (
    INBOX,
    INBOX_KEY,
    SEEN,
    FolderStatus,
    ImapSession,
    id_parts,
    talking,
)

DELETED = "\\Deleted"
DRAFT = "\\Draft"
# What the ID of a draft begins with, where the ID of a message begins with its folder.
DRAFTS_KEY = "drafts"
# RFC 4315, APPENDUID: the UIDVALIDITY of the folder appended to, and the new message.
_APPENDED = re.compile(rb"\[APPENDUID (?P<validity>\d{1,10}) (?P<uid>\d{1,10})\]")
MOVE, UIDPLUS = b"MOVE", b"UIDPLUS"
# Every folder this makes or files into is under this one.
ROOT = "AF"
# A label of this system. Nothing else names a folder: not the bin, and not a folder of
# the owner's.
_LABEL = re.compile(rf"{ROOT}/(?P<category>[a-z][a-z0-9_]{{0,39}})")
# RFC 4315, COPYUID: the UIDVALIDITY of the folder copied into, the message copied, and
# its copy there.
COPYUID = "COPYUID"
_COPIED = re.compile(r"\d{1,10} (?P<source>\d{1,10}) \d{1,10}")


def _confirmed(said: Any, uid: int) -> bool:
    """Whether the server says that this one message was copied, and names its copy."""
    last = said[-1] if isinstance(said, list) and said else None
    text = last.decode("ascii", errors="replace") if isinstance(last, bytes) else ""
    found = _COPIED.fullmatch(text.strip())
    return found is not None and int(found["source"]) == uid


class ChangingSession(ImapSession):
    """A connection that may change one message. It is opened for one change and closed
    after it. It blocks, as the session it builds on does."""

    def _read_statuses(self, client: Any) -> dict[str, FolderStatus] | None:
        # Where the folders stand is for a sync to know. A change does not ask.
        return None

    def _for_writing(self, key: str) -> int:
        """Open a folder so that its messages can be changed. Returns its UIDVALIDITY."""
        name = INBOX if key == INBOX_KEY else self._sent
        with talking("no answer"):
            answer = self._client.select_folder(name, readonly=False)
        # What is remembered about the open folder is about one opened read-only.
        self._open_folder = None
        validity = answer.get(b"UIDVALIDITY")
        if not isinstance(validity, int) or validity < 0:
            raise MailUnavailableError("no UIDVALIDITY")
        return validity

    def _flags(self, uid: int) -> frozenset[str] | None:
        """The flags of a message of the open folder, in lower case, or None if the
        message is not there."""
        with talking("no answer"):
            answer = self._client.fetch([uid], ["FLAGS"])
        item = answer.get(uid)
        if not isinstance(item, dict):
            return None
        flags = item.get(b"FLAGS", ())
        return frozenset(
            flag.decode("ascii", errors="replace").lower()
            for flag in flags
            if isinstance(flag, bytes)
        )

    def there(self, provider_id: str) -> bool:
        """Whether the message is still where its ID says. Asked read-only."""
        named = id_parts(provider_id)
        if named is None:
            return False
        key, validity, uid = named
        with self._busy:
            if key not in self._keys() or self._examine(key) != validity:
                return False
            return self._flags(uid) is not None

    def mark_read(self, provider_id: str) -> bool:
        """Mark a message as read. False if it is no longer there."""
        named = id_parts(provider_id)
        if named is None:
            return False
        key, validity, uid = named
        with self._busy:
            if key not in self._keys() or self._for_writing(key) != validity:
                # A name from before the folder was numbered anew, or of another folder.
                return False
            flags = self._flags(uid)
            if flags is None:
                return False
            if SEEN.lower() not in flags:
                with talking("no answer"):
                    self._client.add_flags([uid], [SEEN], silent=True)
            return True

    def file(self, provider_id: str, label: str | None) -> bool:
        """Move a message out of the inbox into the folder that is named like `label`.
        False if the message is no longer there, or is marked for deletion: whoever
        marked it decides what becomes of it."""
        named = id_parts(provider_id)
        if named is None:
            return False
        key, validity, uid = named
        with self._busy:
            if key not in self._keys():
                return False
            if key != INBOX_KEY:
                # Sent mail is not in the inbox, so there is nothing to take out of it.
                return self._examine(key) == validity and self._flags(uid) is not None
            category = _LABEL.fullmatch(label or "")
            if category is None:
                raise MailNotPossibleError("no label to file under")
            with talking("no answer"):
                offered = self._client.capabilities()
            if MOVE not in offered and UIDPLUS not in offered:
                # Without either, the only way to take a message out of a folder removes
                # every message in it that somebody marked for deletion.
                raise MailNotPossibleError("no safe way to move")
            if self._for_writing(key) != validity:
                return False
            flags = self._flags(uid)
            if flags is None or DELETED.lower() in flags:
                return False
            folder = self._folder(category["category"])
            if MOVE in offered:
                # One command, and the server does both halves or neither.
                with talking("no answer"):
                    self._client.move([uid], folder)
                return True
            if not self._copied(uid, folder):
                # Without the server's word that the copy exists, the message stays.
                raise MailUnavailableError("a copy that was not confirmed")
            with talking("no answer"):
                self._client.add_flags([uid], [DELETED], silent=True)
                # This message and no other: a plain EXPUNGE would take every message
                # that another mail program marked for deletion with it.
                self._client.uid_expunge([uid])
            return True

    def _drafts_folder(self) -> str:
        """The folder the server marks as the one for drafts. Known once logged in."""
        self._opened()
        if self._drafts is None:
            # Not guessed from a name: a reply put into the wrong folder is one its
            # owner never finds. The owner can name the folder in the configuration.
            raise MailNoDraftsFolderError("no folder known to be the one for drafts")
        return self._drafts

    def _find(self, reply: ReplyDraft) -> str | None:
        folder = self._drafts_folder()
        with talking("no answer"):
            answer = self._client.select_folder(folder, readonly=True)
            # What is remembered about the open folder is about the inbox or sent mail.
            self._open_folder = None
            validity = answer.get(b"UIDVALIDITY")
            if not isinstance(validity, int) or validity < 0:
                raise MailUnavailableError("no UIDVALIDITY")
            found = self._client.search(["HEADER", "Message-ID", reply.message_id])
        uids = sorted(uid for uid in found if isinstance(uid, int))
        # The same draft twice, after two calls at the same moment: the older one.
        return f"{DRAFTS_KEY}.{validity}.{uids[0]}" if uids else None

    def find_draft(self, reply: ReplyDraft) -> str | None:
        """The ID of the draft that carries this reply's Message-ID, or None if the
        drafts' folder holds none. Asked read-only."""
        with self._busy:
            return self._find(reply)

    def append_draft(self, reply: ReplyDraft, written_at: datetime) -> str:
        """Put the reply into the drafts' folder, as a message of its own that is marked
        as a draft and as read. Returns its ID."""
        with self._busy:
            folder = self._drafts_folder()
            with talking("no answer"):
                said = self._client.append(
                    folder,
                    as_message(reply, date=written_at),
                    flags=(DRAFT, SEEN),
                    msg_time=written_at,
                )
            named = _APPENDED.search(said) if isinstance(said, bytes) else None
            if named is not None:
                return f"{DRAFTS_KEY}.{int(named['validity'])}.{int(named['uid'])}"
            # A server that does not say where it put the message. It is looked for.
            there = self._find(reply)
            if there is None:
                raise MailUnavailableError("a draft the server did not confirm")
            return there

    def _copied(self, uid: int, folder: str) -> bool:
        """Copy a message of the open folder into another, and say whether the server
        confirmed the copy (RFC 4315)."""
        # The library does not hand back what the server answers to a copy. The
        # connection underneath keeps it, and keeps it until somebody asks. So whatever
        # is there from before is asked for first and thrown away: an old confirmation
        # must never be taken for this one.
        underneath = self._client._imap
        with talking("no answer"):
            underneath.response(COPYUID)
            self._client.copy([uid], folder)
            _, said = underneath.response(COPYUID)
        return _confirmed(said, uid)

    def _folder(self, category: str) -> str:
        """The folder of a category, by the name the server knows it under. It is made if
        the mailbox has none."""
        wanted = f"{ROOT}{self._separator}{category}"
        known = self._folders.get(wanted.casefold())
        if known is not None:
            # In whatever letters its owner or an earlier run wrote it.
            return known
        with talking("no answer"):
            self._client.create_folder(wanted)
            try:
                # So that a mail program which shows only what is subscribed shows it.
                self._client.subscribe_folder(wanted)
            except IMAPClientAbortError:
                raise
            except IMAPClientError:
                # A server that keeps no such list. The folder is there all the same.
                pass
        self._folders[wanted.casefold()] = wanted
        return wanted


class ImapWriter:
    """Implements `MailWriter` and `MailDrafter` over one `ChangingSession`. Close it when
    the change is made."""

    def __init__(
        self, session: ChangingSession, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._session = session
        self._clock = clock

    async def close(self) -> None:
        # Not given up when the caller is: a connection must not stay open because a
        # call was cut off.
        await asyncio.shield(asyncio.to_thread(self._session.close))

    async def mark_read(self, provider_id: str) -> bool:
        return await asyncio.to_thread(self._session.mark_read, provider_id)

    async def add_labels(self, provider_id: str, names: Sequence[str]) -> bool:
        # No labels on an IMAP server. The label is this system's to keep, and all the
        # server is asked is whether the message is there.
        return await asyncio.to_thread(self._session.there, provider_id)

    async def archive(self, provider_id: str, under: str | None = None) -> bool:
        return await asyncio.to_thread(self._session.file, provider_id, under)

    async def find_draft(self, reply: ReplyDraft) -> str | None:
        return await asyncio.to_thread(self._session.find_draft, reply)

    async def create_draft(self, reply: ReplyDraft) -> str | None:
        # Never None: a reply needs no thread here, so a message that left the mailbox
        # since the last sync is still answered.
        return await asyncio.to_thread(self._session.append_draft, reply, self._clock())
