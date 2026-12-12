# ADR 0007: Compatibility assumptions, pinned and dated

Status: accepted (TCD-62). Checked on 2026-12-02 against the versions installed on
the first gateway host. Each owning ticket re-verifies its row against the version it
ships with and updates this table.

## Pins

| Component | Pinned version | How it was checked |
| --- | --- | --- |
| GridCTL | `v1.0.0-rc.3-9-gc1af8634` | `gridctl version`; `docs/config-schema.md` at commit `c1af8634` |
| ai-rulez | `5.15.0` | `ai-rulez --version`; configuration, includes and user-scope reference pages; since TCD-70 a development dependency that `tests/test_bundle.py` runs |
| Claude Code | `2.1.334` (client bundle, TCD-70); `2.1.336` (runtime adapter, TCD-64) | `claude --version`, `claude --help`; the adapter's flags, events and errors with the installed client against a stand-in for its API (ADR 0014) |
| Codex CLI | `0.172.0` (client bundle, TCD-70); `0.173.0` (runtime adapter, TCD-64); `0.174.0` (MCP listing, TCD-107) | `codex --version`, `codex exec --help`; the adapter's flags, sandbox, events and errors the same way (ADR 0014); what `codex mcp list --json` and `codex mcp get --json` print, by `tests/test_codex_live.py` (ADR 0012) |
| MCP Python SDK | `mcp` `2.3.0`, pinned exactly | The front end is written against the SDK's low-level server; `tests/test_server.py` |
| Python | 3.12 or newer | CI image |

*Amended by TCD-107, 2026-12-12.* Codex `0.174.0` is the release installed on the
gateway host. Its MCP listing has one more setting of a URL server
(`http_headers_helper_env_vars`, ADR 0012), and `tests/test_codex_live.py` passes
with `0.172.0`, `0.173.0` and `0.174.0`.

## Assumptions the design depends on

### GridCTL

1. **Caller identity is not forwarded downstream.** A downstream URL server receives
   the static `auth` credential and static `headers` from the stack file. There is no
   per-caller header or token exchange. Hence one principal per gateway stack and
   router process (ADR 0003).
2. **Client labels are not authentication.** With bearer, API-key or no gateway
   auth, the `client` query parameter, `X-Gridctl-Client-Id` and `clientInfo.name`
   are self-declared; the documentation calls per-client scoping "a least-privilege
   guardrail for cooperating clients, not an authentication boundary". Only gateway
   OAuth mode yields a verified `identity_claim`.
3. **Groups curate, they do not authorize.** A gateway has one bearer or API-key
   token, and that token is valid at `/mcp` and at every `/groups/{name}/mcp`. The
   reference says group names, client selectors and session ids "are not credentials
   or credential-bound identities". With such a token, whoever can call a group
   endpoint can call the default endpoint and sees the full surface. Under gateway
   OAuth the scopes admit a request and a verified `clients:` profile restricts
   tools, at the default endpoint too; that mode is not used in the MVP (item 1).
   **One gateway instance is therefore one tool surface.** A group name alone is
   never a boundary.
4. **`policy:` can block tools by name** (`block`, last match wins,
   `block_destructive`). `require_approval` is enforced as block. A denial is an
   in-band tool error.
5. **Deferred tool discovery** exposes only `search_tools` and `call_tool`; the
   router's tools are then called as `agent-router__task_status` through
   `call_tool`. The client skill must support both the deferred and the full
   surface.
6. **`gridctl link` owns the gateway entry it writes** and records the configuration
   path, entry name and a hash of the value in `~/.gridctl/project.lock.yaml`;
   `gridctl project status` reports drift. It keeps unrelated values of the file and
   rewrites its formatting, so the guarantee is about values, not bytes (ADR 0002).
   Claude Code is a supported link target. **Codex is not**, so its gateway entry is
   maintained by hand.

### Role isolation: the one supported configuration

Read from the pinned configuration reference, and then observed with the pinned
program on a gateway the tests start (`tests/test_gridctl_live.py`, ADR 0012). Not
observed on a gateway a person runs: `agent-router tools check` is that check, on
the installation it is run on.

Each tool surface is its own gateway instance: its own stack file, port and token,
and only the servers and tools of that surface.

| Stack | Used by | Serves | Credential held by |
| --- | --- | --- | --- |
| The user's existing gateway | The client session | Everything the user already has, plus the `agent-router` server | The user's client |
| `autoroute-context` | The router itself | Read tools for context: Jira, OpenViking | The router |
| `autoroute-reviewer` | Planner, reviewer and investigator runs | Read-only repository and monitoring tools | The router; projected into that run's configuration |
| `autoroute-worker` | Implementer and integrator runs | Repository-scoped write tools, no deployment tool | The router; projected into that run's configuration |

* A child run's MCP configuration holds the URL of its role's stack, the name of
  the variable its token is in, and nothing else. The token is in the environment of
  that one process, and is put there only once that client has listed the
  configuration's servers as all it runs (ADR 0012). A classifier run gets no MCP
  configuration.
* The `agent-router` server exists only in the user's gateway. No role stack can
  reach it, so a worker that finds a gateway finds no task tool.
* Toward the router, the user's gateway is an account of the machine and presents
  no credential. It starts `agent-router mcp serve` as a process of its own, and the
  supervisor takes the caller from the account at the other end of its socket
  (ADR 0011, ADR 0012). No client label reaches the router. Whoever reaches that
  gateway acts as the account it runs under, which is one person only where the
  gateway serves one person. The account is the whole of the identity claim. (Revised by
  TCD-66: this said before that the entry carried a static credential bound to a
  principal. A local-process entry carries none.)
* `LocalBindings.endpoints[].profiles` says which profile gets which endpoint. An
  endpoint credential belongs to one endpoint and is never an identity credential;
  bindings that share one do not validate
  (`fixtures/v1/valid/LocalBindings/gateway.yaml`).
* Without GridCTL the same rule holds for direct endpoints: one credential per
  endpoint, handed only to the profiles the endpoint lists.

Conformance check (`agent-router tools check`, ADR 0012), per installation: with
each bound credential, list the tools at the bound endpoint and hold them against
what every profile it is bound for may have; ask each HTTP endpoint again without a
credential and with a made-up one and expect two refusals; confirm that no two
endpoints are opened by one credential value and that no role's endpoint lists an
`agent-router` tool. The check, a call through the router and a child's
configuration ask one admission decision, so an endpoint the check does not pass is
not used. A group endpoint is not listed: a binding to one is refused by
its address. A token is not presented to another stack: a credential goes to the
endpoint it is bound to and to no other one. (Revised by TCD-66 from the sketch
that stood here.)

### ai-rulez

1. A command is generated as a skill for both clients: `.claude/skills/<id>/SKILL.md`
   and `.agents/skills/<id>/`.
2. Includes import content only: "MCP servers, hooks and other configuration are not
   imported, and an include's own includes are ignored."
3. At user scope "only hooks, permissions and managed settings are merged into a
   settings document, never MCP servers". Files not written by ai-rulez are never
   replaced; shared settings documents get only the keys ai-rulez owns.
4. Profiles select generated content. They have no runtime effect.
5. A local include of a project must lie inside the project. A hook is declared
   by the configuration that generates, never by an include. With
   `skip_outputs = ["instructions"]`, `[mcp] self_server = false`,
   `[session_start] generate = false` and `builtins = false` a project gets the
   bundle's command and the hook entries and nothing of ai-rulez's own
   (observed with the pinned release, [clients.md](../clients.md)).

### Native clients

1. Claude Code: non-interactive `claude -p`; explicit `--mcp-config`, `--settings`,
   `--allowed-tools`, `--disallowed-tools`, `--add-dir`; skills resolve as
   `/skill-name`. A `UserPromptSubmit` hook can add context to a prompt. The design
   does not assume that a hook can change the selected model or suppress a prompt.
2. Codex: non-interactive `codex exec` with `-m`, `-s read-only|workspace-write`,
   `-C`, `-c key=value` overrides and `-p` profiles; skills are read from
   `.agents/skills`.
3. Neither client guarantees that an instruction-only prefix match is deterministic.
   Prefix activation that must be reliable is implemented by a hook or thin entry
   point and proven per pinned version in TCD-70. If a version cannot provide it, that
   is reported as a compatibility blocker. Decided in ADR 0011: the hook of
   `UserPromptSubmit`, proven against each client's documented event; the live
   sessions are still to be observed ([clients.md](../clients.md), "Limits").
4. Flags are verified per installed version before use (TCD-64); a missing or changed
   flag fails readiness, it is not guessed around. Done in ADR 0014: readiness looks
   for every option a run is started with in the client's own help, and
   `agent-router runtime check` asks it of every model the machine can run.
5. Codex runs a model's commands in bubblewrap and in nothing else on Linux, and a
   sandbox that cannot start fails no run (ADR 0014). A Codex model is therefore
   used only where the sandbox probe passes for the router's user.

## Auth and use modes

| Mode | Meaning | Status in the MVP |
| --- | --- | --- |
| `native_subscription` + `personal_interactive` | The user's own login in the vendor's CLI, delegation the user triggered from their own session | Supported once verified per provider and recorded with a dated source in the registry; what was read is in [use-modes.md](../use-modes.md) |
| `native_subscription` + `unattended` | Shared or scheduled use of a personal subscription | Disabled. A registry entry that records it as verified does not validate |
| `api_key` + either use mode | Paid API under an organisation key from a secret store | Supported per model once verified; never a silent fallback from a subscription |

A subscription token is never exported, relayed to another inference endpoint or
shared between people. A use mode that nobody verified stays disabled; the registry
schema refuses an enabled model without a verified mode.

**Fallback to a paid model.** A fallback is an edge the registry names
(`fallback`), and every such dispatch records the attempt it replaces. The router
does not depend on that record to know a fallback when it sees one: any later
attempt of a node on another model is decided as a fallback of the attempt before
it, and one that does not name a failed attempt is refused (ADR 0005). When the edge
leads from a model that is not metered to one that may bill (a metered model, or
one whose price is unknown: only a subscription is known not to bill per use),
the request must state a budget above zero (`TaskRequest.budget`); that amount is the caller's consent.
Without it the dispatch is refused before it happens, the run ends `blocked` with
`paid_fallback_consent`, and the person can submit again with a budget. Eligibility,
policy and qualification are checked for the fallback model exactly as for the first
one (`gate.dispatch_blocker`, ADR 0005).

**Accounts are local.** A registry names the account a subscription model runs on;
`LocalBindings.accounts` says which logins exist on a machine. A subscription model
is eligible only where an account of that name is bound for the same runtime and
tenant under the same credential reference (exclusion reason `account`), so a
shared registry never makes one person's installation run on another's login, and
an adapter is never left with two answers about which login to use. The binding is
configuration. That the login behind it exists and belongs to the person is
verified on the installation: readiness in ADR 0009, the login itself in TCD-64.
