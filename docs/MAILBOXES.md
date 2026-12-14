# Mailboxes: configuration, stored secrets and authorisation

How the system knows which mailboxes exist, how a secret is kept in the database, how a
Google mailbox is authorised and how an iCloud mailbox is given its password (SPEC 1 and
5.3, ADR 0005, ADR 0007). How a mailbox is then read and kept in sync is in
[MAIL_SYNC.md](MAIL_SYNC.md), and how an agent reads and files mail in
[MAIL_TOOLS.md](MAIL_TOOLS.md).

| Part | Where |
| --- | --- |
| The mailbox model | `core/domain/mail.py` |
| Reading a space's mailboxes from the private configuration | `apps/shared/mailboxes.py` |
| Envelope encryption | `integrations/crypto/envelope.py` |
| Stored credentials and authorisations under way | `db/mailbox_credentials.py`, migration `0006` |
| Google's OAuth endpoints | `integrations/google/oauth.py` |
| The authorisation inside the worker | `apps/worker/mailbox_auth.py`, `mailbox_workflows.py` |
| The gateway's two routes | `apps/gateway/api.py` |
| `af mailbox auth` and its listener, `af mailbox check` | `apps/cli/` |
| The iCloud password and its check, inside the worker | `apps/worker/mail_sync.py` |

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
    # Optional. Left out, the mailbox is in shadow mode: the mail tools record what they
    # would change and change nothing. This line lets them change the mailbox:
    # shadow: false
    # Optional. Left out, nothing is sent from the mailbox. This line lets the owner have
    # a draft of it sent with `af mail send`. It needs `shadow: false` too:
    # sending: true
  - id: personal_icloud
    provider: icloud
    address: alex.example@example.org
    # All optional, and for an iCloud mailbox only:
    # login: alex.example@example.org   # the name to log in with, if not the part before the @.
    #                                   # A whole address here is also the name for sending.
    # sent_folder: Sent Messages        # the folder of sent mail, if the server marks none
    # drafts_folder: Drafts             # the folder a reply is put into as a draft, likewise
```

- A mailbox belongs to the space whose folder names it. A worker is given only its own
  space's folder, so it cannot even read the other space's addresses. The gateway reads none.
- Everything else names a mailbox by its ID: agent permissions, tool arguments, the audit log
  and the database. The address is in the configuration and nowhere else. A mailbox does
  not print its address, and an error about the file names the field and never the value.
- The file is read each time it is needed, like the profile and the preferences.
- A space can hold **one iCloud mailbox**, because it is given one iCloud password.
- **A mailbox is in shadow mode unless its entry says `shadow: false`**
  ([MAIL_TOOLS.md](MAIL_TOOLS.md#shadow-mode)). Only a plain `true` or `false` is taken: a
  number or a word in quotes is refused, and not read as one or the other. Because the
  file is read each time, the line counts from the next call of a tool, and
  `af mailboxes` shows the mailbox as `LIVE`. What the tools then do to an iCloud mailbox
  is not what they do to a Gmail mailbox: it has folders and no labels.
- **Nothing is sent from a mailbox unless its entry says `sending: true`**
  ([MAIL_SENDING.md](MAIL_SENDING.md)), and nothing while it is in shadow mode. The line
  lets the owner send a draft with a command. It gives no agent anything. `af mailboxes`
  shows such a mailbox as `SENDING ON`.

- **No agent reads a mailbox's new messages unless its entry says `triage: true`**
  ([MAIL_TRIAGE.md](MAIL_TRIAGE.md)). The line has the email agent sort each new message
  of the inbox. It changes nothing in the mailbox and works in shadow mode. `af mailboxes`
  shows such a mailbox with `sorting on`.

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
Re-wrapping does not decrypt the secrets. There is no command for it: replacing a key and
authorising the mailbox again is the procedure in [RUNBOOK.md](RUNBOOK.md#the-mailbox-keys).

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

## Giving an iCloud mailbox its password

iCloud Mail has no consent page. Apple makes an **app-specific password** for one app, which
works for mail only as long as you leave it in place and can be withdrawn without touching
anything else. From Apple's page "Sign in to apps with your Apple Account using
app-specific passwords", read on 2026-12-08: the account must have two-factor
authentication, up to 25 such passwords can be active, and changing the account's main
password withdraws all of them.

1. Sign in at `account.apple.com`. Under Sign-In and Security choose App-Specific
   Passwords, then Generate an app-specific password. Give it a name you will recognise,
   such as `agent-factory`.
2. Put it into `.env` on the machine that runs the stack, as Apple shows it:

   ```
   AF_ICLOUD_APP_PASSWORD_PERSONAL=...
   ```

   Type it there yourself. It belongs in no chat, no repository and no other file. The
   line is already in the file, empty: `make up` adds it to an older `.env`. Fill it in
   and do not add a second one.
3. `make up`, so that the worker is started with it.
4. Have the worker log in once:

   ```sh
   af --space personal mailbox check personal_icloud
   ```

The password is given to that space's worker only. It is **not stored anywhere**: the
worker reads it from its environment, keeps it in memory and sends it to Apple's mail
server over TLS (ADR 0005). The gateway, the database, Temporal and the log never see it.

What the check can say, and what to do:

| It says | Meaning | What to do |
| --- | --- | --- |
| `the mail server accepts the password` | The sync starts within 5 minutes. | |
| `the mail server REFUSES the name or the password` | Apple said no. Nothing is tried again until a check goes through. | Check the password in `.env`, `make up`, check again. If the password is right, set `login:` for the mailbox to its full address. |
| `the worker has no password to try` | `.env` has none for this space, or the space has two iCloud mailboxes. | Fill it in and `make up`. |
| `sent mail: NO FOLDER FOUND` | The server marks no folder as sent mail. The check lists the folders. | Add `sent_folder:` with the right one. |
| `drafts: NO FOLDER FOUND` | The server marks no folder for drafts. Mail is still read and filed. Only `mail.create_draft` has nowhere to put a reply. The check lists the folders. | Add `drafts_folder:` with the right one. If no folder is for drafts, save a draft in the mailbox's own mail program first: that makes one. |
| `the mail server gave no usable answer` | Apple was not reached. The password was not judged. | Try again later. |

Every check, and the first refusal of a password, is in the audit log as `mailbox_auth`,
with the mailbox ID and the outcome. No password and no address is logged.

To withdraw access, remove the password at `account.apple.com`. The next run then ends as
`credential_refused`, and the copy stays as it is.

## After the authorisation

The mailbox's sync finds the stored token at its next start, within 5 minutes
([MAIL_SYNC.md](MAIL_SYNC.md#schedules)). `af --space <space> mailboxes` shows which mailboxes
are authorised and how each sync is doing. If Google later refuses the stored token, the
mailbox is shown as needing authorisation, and nothing is tried until you run
`af mailbox auth` again ([MAIL_SYNC.md](MAIL_SYNC.md#when-google-refuses-the-stored-token)).
The same holds for an iCloud password the mail server refuses, with `af mailbox check`
([MAIL_SYNC.md](MAIL_SYNC.md#when-the-mail-server-refuses-the-password)).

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
- **What Apple answers to a wrong app-specific password**, and whether one is to be typed
  with or without the hyphens Apple shows it with. Apple's page says nothing about the
  second. It is passed on as it is typed. The first real login, on 2026-12-08, was
  accepted at once, so no refusal has been seen
  ([MAIL_SYNC.md](MAIL_SYNC.md#what-the-first-real-icloud-sync-showed-2026-12-08)).

## Tests

| What | Where |
| --- | --- |
| Envelope encryption: wrong key, space, record, version, any changed byte, rotation | `tests/unit/test_envelope.py` |
| The mailboxes file, and that errors never show an address | `tests/unit/test_mailboxes.py` |
| The iCloud password: only its own worker gets it, and nothing shows it | `tests/unit/test_compose_credentials.py`, `tests/unit/test_settings.py`, `tests/unit/test_worker_assembly.py` |
| A refused password, and the check that lifts the refusal | `tests/db/workflows/test_icloud_sync.py` |
| Google's endpoints, PKCE, loopback redirects only | `tests/unit/test_google_oauth.py` |
| The listener and `af mailbox auth` | `tests/unit/test_loopback.py`, `tests/unit/test_cli_mailbox_auth.py` |
| What the database guarantees | `tests/db/test_mailbox_credentials.py` |
| Every refusal: nothing stored, grant withdrawn | `tests/db/workflows/test_mailbox_auth.py` |
| The whole path through the gateway and Temporal, and what each party sees | `tests/db/workflows/test_mailbox_auth_workflow.py` |
| The gateway's two routes | `tests/db/test_gateway_api.py` |
| The stack: the request reaches the right space's worker | `tests/integration/test_stack.py` |
