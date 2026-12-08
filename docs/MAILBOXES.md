# Mailboxes: configuration, stored secrets and authorisation

How the system knows which mailboxes exist, how a secret is kept in the database, and how a
Google mailbox is authorised (SPEC 1 and 5.3, ADR 0005, ADR 0007). This is the first part of
M5a. How a mailbox is then read and kept in sync is in [MAIL_SYNC.md](MAIL_SYNC.md). The mail
tools come after that.

| Part | Where |
| --- | --- |
| The mailbox model | `core/domain/mail.py` |
| Reading a space's mailboxes from the private configuration | `apps/shared/mailboxes.py` |
| Envelope encryption | `integrations/crypto/envelope.py` |
| Stored credentials and authorisations under way | `db/mailbox_credentials.py`, migration `0006` |
| Google's OAuth endpoints | `integrations/google/oauth.py` |
| The authorisation inside the worker | `apps/worker/mailbox_auth.py`, `mailbox_workflows.py` |
| The gateway's two routes | `apps/gateway/api.py` |
| `af mailbox auth` and its listener | `apps/cli/` |

Which kind of Google Cloud project each mailbox needs, and why, is in
[GOOGLE_OAUTH.md](GOOGLE_OAUTH.md).

## Which mailboxes exist

Each space lists its mailboxes in its own folder of the private configuration,
`spaces/<space>/mailboxes.yaml`:

```yaml
mailboxes:
  - id: personal_gmail
    provider: gmail        # gmail or icloud. A Google Workspace mailbox is gmail.
    address: alex.example@example.com
```

- A mailbox belongs to the space whose folder names it. A worker is given only its own
  space's folder, so it cannot even read the other space's addresses. The gateway reads none.
- Everything else names a mailbox by its ID: agent permissions, tool arguments, the audit log
  and the database. The address is in the configuration and nowhere else. A mailbox does
  not print its address, and an error about the file names the field and never the value.
- The file is read each time it is needed, like the profile and the preferences.

## Secrets in the database

A secret is stored as an envelope (ADR 0005):

1. A fresh random 256-bit key encrypts the secret with AES-256-GCM.
2. The space's own key encrypts that key, also with AES-256-GCM.
3. The row keeps the key version, the wrapped key, the nonce and the ciphertext.

Both ciphertexts are bound to where they belong: the space, the table and the record. A row
copied under another mailbox, into another table or into the other space does not decrypt.
Neither does a row with any byte changed.

Each worker gets its own space's key as `AF_KEK`, written as `<version>:<base64 key>`. The
gateway gets no key. `make env` generates `AF_KEK_PERSONAL` and `AF_KEK_SYNAPTION`.

**Keep a copy of the two keys outside the server.** Without a space's key its stored
authorisations cannot be read. Nothing else is lost: each mailbox is authorised again.

To rotate a key, add a new version next to the old one (`2:<key>,1:<key>`), re-wrap the
stored rows with `db.mailbox_credentials.rewrap_credentials`, then remove the old version.
Re-wrapping does not decrypt the secrets. The procedure goes into the RUNBOOK in M7.

## What the database guarantees

| Rule | Enforced by |
| --- | --- |
| Only a space's worker reads or writes its rows. | RLS, forced, on both tables. |
| The gateway's roles reach neither table. | They have no grant on them. |
| A row holds a secret only in the encrypted shape. | Check constraints on the lengths of the wrapped key, the nonce and the ciphertext. |
| A credential is replaced, never deleted or moved to another mailbox. | Column grants: no `DELETE`, no update of `mailbox_id` or `space`. |
| An authorisation under way is used once. | A trigger on `consumed_at`. |
| An authorisation lives for minutes. | Check constraint: at most 15 minutes. The code asks for 10. |
| A redirect goes to the owner's own machine. | Check constraint on `redirect_uri`. |

## Authorising a Google mailbox

```sh
af --space personal mailbox auth personal_gmail
```

```mermaid
sequenceDiagram
    participant C as af (your machine)
    participant G as Gateway
    participant W as Worker of the space
    participant GO as Google
    C->>C: listen on 127.0.0.1, random port
    C->>G: POST /oauth/google/start {mailbox_id, redirect_uri}
    G->>W: begin (a short workflow)
    W->>W: state and verifier, verifier stored encrypted
    W-->>C: consent address
    C->>GO: your browser, consent
    GO-->>C: redirect to 127.0.0.1 with a code
    C->>G: POST /oauth/google/complete {state, code}
    G->>W: complete (a short workflow)
    W->>GO: exchange code and verifier for tokens
    W->>GO: who gave consent?
    W->>W: store the refresh token encrypted
    W-->>C: authorised
```

The worker keeps the token only if all of this holds. Otherwise it withdraws the grant at
Google and stores nothing:

| Check | Outcome if it fails |
| --- | --- |
| The state belongs to an authorisation of this space that was not used yet. | `unknown_flow` |
| It is not older than 10 minutes. | `expired` |
| Google accepts the code with the stored verifier and redirect. | `google_refused` |
| The granted scope is exactly `gmail.modify`. | `wrong_scopes` |
| Google issued a refresh token. | `no_refresh_token` |
| The account that gave consent is the mailbox's own address. | `wrong_account` |

Other outcomes: `unknown_mailbox`, `not_a_google_mailbox`, `not_configured` (the worker has
no key, no Google client, or cannot read its mailboxes file), `bad_redirect`,
`google_unreachable`.

What each party sees:

| Party | Sees | Never sees |
| --- | --- | --- |
| Your machine | The consent address, the single-use code | The verifier, any token |
| The gateway | The code, passing through | The verifier, any token, any address |
| Temporal's history | The state, the consent address, the code | The verifier, any token, any address |
| The space's worker | Everything | |
| The database | Ciphertext | Any secret in the clear, the state itself (a hash of it) |

A test reads the two workflows' histories back from Temporal and checks that the verifier,
the tokens, the client secret and the address are not in them.

Things to know:

- **An authorisation is used up by the first attempt to complete it**, whatever the result.
  After a refusal, run the command again.
- **Withdrawing a grant withdraws it for the whole Google project.** If a new authorisation
  of a mailbox is refused after consent, for example with a scope unticked, the token stored
  before stops working too. Authorise again.
- **The listener binds `127.0.0.1` only** and takes one answer. If the answer does not carry
  the state of this authorisation, its code is sent nowhere.
- Every beginning, refusal and success is in the audit log as `mailbox_auth`, with the
  mailbox ID and the outcome. No token, code or address is logged.

## After the authorisation

The mailbox's sync finds the stored token at its next start, within 5 minutes
([MAIL_SYNC.md](MAIL_SYNC.md#schedules)). `af --space <space> mailboxes` shows which mailboxes
are authorised and how each sync is doing. If Google later refuses the stored token, the
mailbox is shown as needing authorisation, and nothing is tried until you run
`af mailbox auth` again ([MAIL_SYNC.md](MAIL_SYNC.md#when-google-refuses-the-stored-token)).

## What the first real authorisation showed (2026-12-08)

A personal Gmail mailbox was authorised with a project in Personal mode, from a terminal in
WSL on Windows, with the stack running in Docker on the same machine.

- **Google issued a refresh token for `gmail.modify` in Personal mode**, with exactly that
  scope and for the mailbox's own account. This was the open question of
  [GOOGLE_OAUTH.md](GOOGLE_OAUTH.md).
- **The code was exchanged by the worker, in a container**, and not by the process with the
  listener. Both were on one machine, so this does not yet show the same across two
  machines (ADR 0007).
- **The answer reached the listener at the first try**, from the browser of Windows to the
  listener inside WSL at `127.0.0.1`. Whether Google sent it in the query or in the
  fragment was not looked at: the listener takes both.
- WSL has no browser of its own. `af` now says so and does not try to open one
  ([FIRST_RUN.md](FIRST_RUN.md#authorising-from-wsl)).

## Not verified

- **The code exchange from another machine** than the one with the listener, as it will be
  with a server (ADR 0007). Nothing in Google's guide ties the two.
- **How long a Personal mode token really lasts** ([GOOGLE_OAUTH.md](GOOGLE_OAUTH.md#not-verified)).

## Tests

| What | Where |
| --- | --- |
| Envelope encryption: wrong key, space, record, version, any changed byte, rotation | `tests/unit/test_envelope.py` |
| The mailboxes file, and that errors never show an address | `tests/unit/test_mailboxes.py` |
| Google's endpoints, PKCE, loopback redirects only | `tests/unit/test_google_oauth.py` |
| The listener and `af mailbox auth` | `tests/unit/test_loopback.py`, `tests/unit/test_cli_mailbox_auth.py` |
| What the database guarantees | `tests/db/test_mailbox_credentials.py` |
| Every refusal: nothing stored, grant withdrawn | `tests/db/workflows/test_mailbox_auth.py` |
| The whole path through the gateway and Temporal, and what each party sees | `tests/db/workflows/test_mailbox_auth_workflow.py` |
| The gateway's two routes | `tests/db/test_gateway_api.py` |
| The stack: the request reaches the right space's worker | `tests/integration/test_stack.py` |
