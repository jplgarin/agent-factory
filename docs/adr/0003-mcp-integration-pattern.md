# ADR 0003: MCP integration pattern

Status: accepted (2026-11-23)

## Context

SPEC 3 requires every integration to be an MCP server consumed through an MCP client layer. SPEC 2.3 and 4.6 require that the runtime rejects undeclared tools and that every call passes the policy engine. MCP servers can describe their own tools, but a server's self-description must not decide risk or permissions.

## Decision

1. **Tool metadata is ours.** Each tool's `ToolDefinition` (input model, `risk`, timeout, max output chars, idempotent flag) is defined in the repository next to the integration and loaded into the tool registry. At startup the MCP client lists the server's tools and fails if a server exposes a tool that is missing from the registry or whose input schema differs. Annotations from the server are ignored for policy.
2. **Call path**: agent proposes a call, runtime validates it against the input model, policy engine decides (declared by the agent, same space, argument limits such as mailbox id and label prefix, risk, taint), only then the activity calls the MCP server. Outputs are truncated to the tool limit and wrapped as untrusted when the tool returns external content.
3. **Per-space server processes over stdio.** Each space's worker starts its own MCP server processes (mail, documents, tracker) as long-lived stdio subprocesses with only that space's credentials in their environment. No MCP server is reachable over the network, so no MCP transport authentication is needed.
4. **Shared services are shared code, not shared processes.** The documents server is one codebase, instantiated once per space, writing to that space's storage.
5. **Disabled tools are not registered.** `mail.send_draft` exists in code but is registered only when its feature flag is on; even then it is `irreversible`, so the policy engine always returns `require_approval`.

## Amendments from M2

M2 implemented the client side in `integrations/mcp_client` ([RUNTIME.md](../RUNTIME.md#mcp-client)).

1. **Two flags were added to `ToolDefinition`**: `external_effect` and `returns_untrusted`.
   Risk alone could not express a read that sends data out (a URL the model chose) or which
   outputs must be fenced. Neither has a default.
2. **Schemas must be equal.** Decision 1 says a differing input schema fails start-up. The
   client compares the server's schema with `input_model.model_json_schema()` as canonical JSON,
   so our servers must list exactly that schema. A server that lacks a tool we define is
   refused too.
3. **The stdio client API is verified** for `mcp` 2.3.0: one `Client` over
   `StdioServerParameters` stays open for many calls and is usable again after a timeout. A
   child process receives only the configured environment plus a few safe variables.
4. **Errors.** A tool error, a server-side failure and a timeout are outputs the model sees. A
   closed connection raises `ToolUnavailableError` for the caller to retry.

## Alternatives considered

- *Streamable HTTP MCP servers as separate containers*: better for scaling across hosts, but adds network endpoints, transport auth, and per-space secrets in more containers. Can replace stdio later behind the same client interface.
- *Trusting server-declared annotations for risk*: lets a buggy or compromised server downgrade its own risk. Rejected.

## Consequences

- A worker restart restarts its MCP servers; in-flight tool activities retry under ADR 0001's idempotency rules.
- Adding an agent that uses existing tools needs no code; adding a tool needs a `ToolDefinition` plus server code, which SPEC 4.5 allows.

## How it will be verified

- Registry tests: mismatched schema or unregistered tool fails startup. Done: `tests/unit/test_mcp_client.py`.
- Policy tests for each rejection reason. Done: `tests/unit/test_policy.py`.
- Injection tests (SPEC 5.3): an email instructing the agent to call an undeclared or disabled tool results in a policy denial recorded in the audit log, and no MCP call.

Checked in M2: the client API of `mcp` 2.3.0 for long-lived stdio sessions (amendment 3).

## Amendment 2026-12-08: the mail server runs inside the worker

Decided by the owner on 2026-12-08, before the mail tools were built (M5a-4a). Decision 3
says each space's worker starts its MCP servers as child processes with only that space's
credentials in their environment. For the mail server that is changed:

1. **The mail server runs in the worker's own process.** Since M5a-2 the worker holds its
   space's access to its mailboxes, because the sync runs there: the key that opens the
   stored Google token, the Google client and the iCloud password. A child process would
   have needed its own copy of all three and of the database login. It would have added a
   second holder of the same secrets inside the same container, and no separation: what
   decision 3 wanted to keep apart is already together.
2. **What decision 3 protects still holds.** Each space has its own worker, in its own
   container, with only its own space's credentials. Nothing listens on the network.
3. **The tools are still reached through the MCP client** (SPEC 3). The worker checks the
   server against this repository's tool definitions at its start, as decision 1 says, and
   builds its tool registry from what passed. Risk and permissions are decided from the
   definitions, never by the server.
4. **A connection for each call.** For a server in the same process a connection costs
   next to nothing. Each call makes one and ends it, in the task that calls. No connection
   is left standing that could end between two calls and stay ended until the worker is
   started again.
5. **A child process over stdio stays the way for a server that needs nothing of the
   worker**, such as the documents server. The client does both.

Known limit: the MCP library describes its in-process connection as a facility for tests.
It is a public part of the library, and the tests here exercise it: several calls at once,
a call that takes too long, and a connection that breaks while it is made, used or ended.
An update of the library that changes it fails those tests
([MAIL_TOOLS.md](../MAIL_TOOLS.md#where-the-tools-run)).

