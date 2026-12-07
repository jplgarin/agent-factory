# Google OAuth: what Google allows, and how each mailbox is set up

This is the report PLAN asks for before M5a (gap G9, decision 5): Google's current rules for an
app that one person uses on their own Gmail with the `gmail.modify` scope, and the setup that
avoids authorising again every week. How the authorisation itself runs is in
[ADR 0007](adr/0007-private-network-and-oauth.md).

Read on 2026-12-07. The pages were read through a tool that returns excerpts, so the quotes
below are short. Each row names its page.

## What Google says

| Fact | Source |
| --- | --- |
| `gmail.modify` is a **restricted** scope: "Read, compose, and send emails from your Gmail account". It cannot delete permanently. `gmail.readonly` and `gmail.compose` are restricted too. Only `gmail.labels` is non-sensitive. | [Choose Gmail API scopes](https://developers.google.com/workspace/gmail/api/auth/scopes), updated 2026-09-10 |
| A project with user type **External** and publishing status **Testing** gets refresh tokens that expire 7 days after consent. | [Using OAuth 2.0](https://developers.google.com/identity/protocols/oauth2), updated 2026-11-19; [Manage App Audience](https://support.google.com/cloud/answer/15549945) |
| **External, published, not verified**: any Google user can authorise, with a warning screen, and "a hard cap of 100 total users applies". Google calls this "strongly discouraged". The 7 day expiry is stated for Testing only. | [OAuth app state overview](https://developers.google.com/identity/protocols/oauth2/production-readiness/overview), updated 2026-11-18 |
| A public app with restricted scopes needs restricted scope verification, and a security assessment if it stores or transmits the data on servers. | Choose Gmail API scopes |
| **Personal** is a third user type. "Only the Google Account that created the Personal mode application can sign in or authorize scopes." It needs no verification, shows no unverified app screen, has no user cap, and is not subject to the "7-day test user token expiration". | [Get started with the Google Auth Platform](https://support.google.com/cloud/answer/15544987); [When is verification not needed](https://support.google.com/cloud/answer/13464323) |
| Personal is chosen once, when the app is configured in a new project. "Once a project's user type is set to Personal, it cannot be switched to External or Internal", and an existing project cannot be switched to Personal. | Get started with the Google Auth Platform |
| For an account of a Google Workspace organisation in Personal mode, restricted Workspace scopes "might still require configuration by your organization's administrators". | Get started with the Google Auth Platform |
| **Internal** limits authorisation to members of the organisation. It needs no verification and is exempt from the warning screen and the user cap. It needs a Google Workspace or Cloud Identity organisation, so it is not available to a consumer Gmail account. | Manage App Audience; When is verification not needed |
| A refresh token also stops working when: the user revokes access; it is not used for six months; **the user changes password and the token has Gmail scopes**; the account passes 100 live refresh tokens for the client; an administrator restricts the service. | Using OAuth 2.0 |

## Options for a consumer Gmail mailbox

| Option | Weekly authorisation | Warning screen | Verification |
| --- | --- | --- | --- |
| External, Testing | Yes, every 7 days | Yes | No |
| External, published, not verified | No, by what the pages say | Yes, once per authorisation | Not for fewer than 100 users |
| **Personal** | **No** | **No** | **No** |
| External, published, verified | No | No | Yes, with a security assessment for restricted scopes on a server |

## Recommendation

| Mailbox | Google Cloud project | User type | OAuth client |
| --- | --- | --- | --- |
| `personal_gmail` | A new project created while signed in as that mailbox's own account | **Personal** | Desktop app |
| `synaption_workspace` | A new project inside the company's Workspace organisation | **Internal** | Desktop app |

This keeps one project per space, as ADR 0007 decided, and neither mailbox needs a weekly
authorisation. Personal mode also fits the check ADR 0007 already makes: the account that
authorises must be the mailbox's own account, and in Personal mode Google allows no other.

If Personal mode turns out not to grant `gmail.modify`, the fallback for `personal_gmail` is
External, published and not verified: one warning screen at each authorisation, and no 7 day
expiry by what the pages say. That needs a new project, because a Personal project cannot be
switched.

Whatever the user type, a token can stop working for the reasons in the last row of the first
table. A password change on the account is the likely one. So the system treats a refused
token as "this mailbox needs authorising again", stops syncing that mailbox, and says so. It
never retries a refused token in a loop.

## Decision (2026-12-07)

- `personal_gmail` uses a **Personal** project, as recommended.
- **The Synaption mailbox is not connected for now.** No Internal project is created, and the
  private configuration lists no mailbox for that space. Everything for it is built and
  tested with synthetic mailboxes, so connecting it later is a line in the configuration, a
  project and one authorisation.

## Not verified

- **`gmail.modify` in Personal mode has not been tried.** The pages set no scope limit for a
  consumer account in Personal mode. A third party reports authorising `gmail.readonly`, a
  scope of the same restricted class, with a Desktop client in Personal mode on 2026-11-28
  ([pull request](https://github.com/openclaw/gogcli/pull/1360)). The first real authorisation
  of `personal_gmail` settles it.
- **How long a Personal mode token really lasts.** The pages say the 7 day rule does not
  apply. Nobody here has held one for more than 7 days yet.
- **Whether the Workspace organisation needs the Internal app marked as trusted.** That
  depends on the organisation's API controls (Admin console, Security, API controls). If the
  authorisation is refused with `admin_policy_enforced`, that is the setting.

## Setting it up

Both projects are created by hand, once. Nothing here goes into the repository: the client ID
and secret go into `.env` (later the secret manager) as `AF_GOOGLE_CLIENT_ID_<SPACE>` and
`AF_GOOGLE_CLIENT_SECRET_<SPACE>`.

`personal_gmail`:

1. Open the Google Cloud console signed in **only** as the mailbox's account. A private window
   avoids picking another signed-in account by accident.
2. Create a new project. In Google Auth Platform, choose the user type **Personal**. This
   cannot be changed later for the project.
3. Enable the Gmail API in the project.
4. Create an OAuth client of type **Desktop app**. Download its JSON when it is shown: the
   secret is not shown again.

`synaption_workspace`:

1. Open the Google Cloud console signed in as the company account.
2. Create a new project inside the organisation. In Google Auth Platform, choose **Internal**.
3. Enable the Gmail API. Add the scope `https://www.googleapis.com/auth/gmail.modify`.
4. Create an OAuth client of type **Desktop app** and download its JSON.

Then authorise each mailbox with `af --space <space> mailbox auth <mailbox id>`. What that
command does, and what is checked before a token is kept, is in
[MAILBOXES.md](MAILBOXES.md#authorising-a-google-mailbox).
