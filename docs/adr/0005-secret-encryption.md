# ADR 0005: Secret encryption

Status: accepted (2026-11-23)

## Context

SPEC 2.9 forbids secrets in plain text in code, logs, prompts or the database. SPEC 3 asks for OAuth refresh tokens encrypted at rest with per-space keys (envelope encryption, key from the secret manager). SPEC 5.3 keeps the iCloud app-specific password in the secret manager only. SPEC 5.1 stores generated files encrypted in space-scoped storage.

## Decision

1. **Key encryption keys (KEK)**: one 256-bit key per space, `AF_KEK_PERSONAL` and `AF_KEK_SYNAPTION`, held in Doppler in deployed environments and in a git-ignored `.env` locally. Each space's worker receives only its own KEK (ADR 0002); the gateway receives neither. The OAuth code exchange runs inside the space's worker, which encrypts and stores the refresh token, so the token never passes through the gateway (ADR 0007).
2. **Data keys (DEK)**: a fresh random 256-bit key per secret record and per file.
3. **Algorithm**: AES-256-GCM via the `cryptography` library (`AESGCM`), 96-bit random nonces. The DEK is wrapped with the KEK, also with AES-256-GCM.
4. **Associated data** binds each ciphertext to its context: `space | table | record_id | key_version`. A ciphertext copied to another row or space fails to decrypt.
5. **Rotation**: KEKs carry a version. A new version is added alongside the old; a re-wrap job rewraps DEKs (data is not re-encrypted); the old version is removed after the job reports zero rows on it. Procedure goes into `docs/RUNBOOK.md`.
6. **iCloud app-specific password** is never stored in the database; it is read from the secret manager by the personal mail MCP server only. Revocation and rotation steps (appleid.apple.com) go into the runbook.
7. **Logging**: structlog processors drop known secret fields and redact values matching token patterns; a test asserts that a log line containing a fake token is redacted.

## Amendments from M5a

M5a implemented this in `integrations/crypto/envelope.py` ([MAILBOXES.md](../MAILBOXES.md)).

1. **The key version binds the wrapped key, not the secret.** Decision 4 lists
   `space | table | record_id | key_version` as the associated data. The secret's ciphertext
   is bound to space, table and record. The wrapped data key is bound to those and the key
   version. If the version were part of the secret's associated data, rotation would have to
   encrypt every secret again, which decision 5 rules out.
2. **How a worker gets its key.** `AF_KEK`, as `<version>:<base64 key>` entries separated by
   commas. The highest version encrypts. `make env` writes `AF_KEK_PERSONAL` and
   `AF_KEK_SYNAPTION`, and Compose passes each to its own worker only.
3. **The PKCE verifier of an authorisation under way is stored the same way**, in
   `mailbox_auth_flows`, for the minutes it is needed.
4. **Re-wrapping exists as a function** (`rewrap_credentials`). The job that runs it and the
   written procedure are M7.

## Alternatives considered

- *pgcrypto in the database*: the key would pass through SQL and could appear in logs or `pg_stat_statements`. Rejected.
- *A cloud KMS*: stronger key custody, but adds a cloud dependency the spec does not include. The KEK source sits behind a small interface so a KMS can replace Doppler later.

## Consequences

- Known limit, stated in SECURITY.md: on a single VPS, root on the host can read both workers' environments, so per-space keys protect against application-level mistakes and database or backup leaks, not against host compromise.
- Losing a KEK makes that space's tokens unrecoverable; recovery is re-authorising the mailboxes, which the runbook covers.

## How it will be verified

- Unit tests: round trip; tampered ciphertext, wrong AAD, wrong space key and wrong version all fail.
- Rotation test: rewrap then decrypt with the new version only.
- Test that no column in the schema stores a token without the encrypted envelope (catalog check on known secret columns).

## Amendment 2026-12-08: who holds the iCloud password

Item 6 names the personal mail MCP server as the only reader of the iCloud app-specific
password. Since M5a-2 the sync of a mailbox runs inside its space's worker, and M5a-3 gave
iCloud a sync. So the worker of the space holds the password: it is given it as
`AF_ICLOUD_APP_PASSWORD`, from `AF_ICLOUD_APP_PASSWORD_<SPACE>` in `.env` or from the secret
manager on a server. It is kept in memory, sent to the mail server over TLS and stored
nowhere, as item 6 says. The gateway and the other space's worker never get it. Whether the
mail MCP server of M5a-4 gets it too is decided there. Apple's page for these passwords is
now `account.apple.com`.

## Amendment 2026-12-08: the mail tools use the worker's access

The question the amendment above left open is answered by ADR 0003's amendment of the same
day: the mail server runs inside the space's worker and uses the access the worker holds.
So item 6 now reads: the iCloud app-specific password is read from the secret manager by
the worker of its space only, which uses it for the sync and for the mail tools. Nothing
else holds it. The same goes for the key that opens a stored Google token (item 1).

