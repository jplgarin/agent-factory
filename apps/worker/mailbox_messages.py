"""What the gateway, the workflows and the activities send each other to authorise a
mailbox (ADR 0007). Plain data: it is stored in a workflow's history. Nothing here carries a
token, a verifier or an address."""

from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.domain.mail import MAILBOX_ID_PATTERN
from core.domain.space import Space

BEGIN_WORKFLOW = "MailboxAuthBegin"
COMPLETE_WORKFLOW = "MailboxAuthComplete"
BEGIN_MAILBOX_AUTH = "af.begin_mailbox_auth"
COMPLETE_MAILBOX_AUTH = "af.complete_mailbox_auth"


class AuthOutcome(StrEnum):
    AUTHORISED = "authorised"
    UNKNOWN_MAILBOX = "unknown_mailbox"
    NOT_A_GOOGLE_MAILBOX = "not_a_google_mailbox"
    # The worker has no encryption key or no Google client for its space.
    NOT_CONFIGURED = "not_configured"
    BAD_REDIRECT = "bad_redirect"
    # No authorisation was begun with this state, or it was used already.
    UNKNOWN_FLOW = "unknown_flow"
    EXPIRED = "expired"
    GOOGLE_REFUSED = "google_refused"
    GOOGLE_UNREACHABLE = "google_unreachable"
    NO_REFRESH_TOKEN = "no_refresh_token"  # noqa: S105 - an outcome, not a secret
    WRONG_SCOPES = "wrong_scopes"
    # Consent was given by another account than the mailbox's own.
    WRONG_ACCOUNT = "wrong_account"


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BeginMailboxAuth(_Message):
    space: Space
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    # Where Google sends the owner's browser back to: a listener on the owner's machine.
    redirect_uri: str = Field(max_length=200)
    requested_by: str = Field(min_length=1, max_length=200)


class MailboxAuthBegun(_Message):
    """`refused` is set, and the rest is not, when the authorisation could not begin."""

    refused: AuthOutcome | None = None
    state: str | None = None
    authorization_url: str | None = None
    expires_at: AwareDatetime | None = None


class CompleteMailboxAuth(_Message):
    space: Space
    state: str = Field(min_length=20, max_length=200)
    # Google's single-use authorisation code. Useless without the verifier, which stays
    # in the space's worker.
    code: str = Field(min_length=1, max_length=2048)
    requested_by: str = Field(min_length=1, max_length=200)


class MailboxAuthResult(_Message):
    outcome: AuthOutcome
    mailbox_id: str | None = None
