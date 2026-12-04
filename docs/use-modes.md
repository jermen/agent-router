# Auth and use modes, by provider

Read on **2026-12-02** from the providers' own pages. Each row below is what a
registry entry records as `use_modes[].status` with `verified_on` and `source`.
A mode that is not `verified` is disabled: the registry does not validate with an
enabled model that has no verified mode, and eligibility refuses a model in a
mode it does not list as verified.

This is the project's reading of public terms and documentation, not a statement
by a provider and not legal advice. The operator of an installation reads the
sources again before enabling a mode and whenever a provider changes its terms.

## What "verified" covers

One deployment was read for and nothing wider: **a person's own installation**.
One person runs the router for themselves, on a machine they use alone, under
their own accounts; a gateway in front of it serves that one person. Bindings
that bind a native login refuse a second principal for this reason.

Not covered, and not to be read into the table: running the router **as a
service for other people**. A provider's terms for hosting its client are
different terms. Anthropic's, for example, apply to "preinstalling or running
Claude Code in your products or services (e.g. in hosted sandboxes or other
agent infrastructure)" and require its Commercial Terms of Service, an unmodified
binary with every built-in authentication method left in place, and this: "Each
end user must authenticate with their own Anthropic API key, Claude subscription
plan credentials, or 3P inference provider credential", with usage "billed
directly to the end user". [A1] Whoever wants to offer that reads those terms
and agrees them with the provider first; this table does not say it is allowed.

## The four combinations

| | `personal_interactive` | `unattended` |
| --- | --- | --- |
| **`native_subscription`**: the vendor's own client, signed in with a person's plan | One person, their own account, their own machine. The person starts each run from their own session; the router then runs the vendor's unmodified client without a terminal. | Scheduled, shared or service use of a personal plan. **Never enabled**, whatever a provider allows: `ModelRegistry` refuses an entry that records it as verified. |
| **`api_key`**: the provider's developer platform, billed per token | Allowed where the row below says so. Never a silent replacement for a subscription (ADR 0007). | Allowed where the row below says so. |

## Matrix

| Provider | Runtime adapter | Subscription login, person-triggered | Subscription login, unattended | API key, either use mode |
| --- | --- | --- | --- | --- |
| Anthropic | `claude-code` | **Verified** for a person's own installation [A1][A2][A3] | Disabled by design | **Verified** [A1][A4] |
| OpenAI | `codex` | **Verified** for a person's own installation [O1][O3] | Disabled by design | **Verified** [O2][O4] |
| Moonshot AI (Kimi) | `openai-compatible` | **Prohibited** for what the router does [K1] | Prohibited [K1] | **Verified**, Open Platform key [K2] |
| Google (Gemini CLI) | none yet | **Unverified** [G1] | Unverified | Not offered: no adapter, see below |

### Anthropic

* The subscription login is for the vendor's own client, used by its subscriber.
  "OAuth authentication is intended exclusively for purchasers of Claude Free,
  Pro, Max, Ultra, Team, and Enterprise subscription plans and is designed to
  support ordinary use of Claude Code and other native Anthropic applications."
  The same page does not "prevent an end user from signing in to the unmodified
  Claude Code binary with their own Claude subscription". [A1]
* Running the client without a terminal under a plan login is documented:
  "when you're signed in with your Claude plan, the Claude Agent SDK and
  `claude -p` still draw from your subscription limits". [A2]
* What is not allowed, and what the router therefore never does: "Anthropic does
  not permit third-party developers to offer Claude.ai login into their own
  applications, or to route requests through Free, Pro, Max, or Ultra plan
  credentials on behalf of their users." [A1] The consumer terms forbid sharing
  an account, and automated access "except when you are accessing our Services
  via an Anthropic API Key or where we otherwise explicitly permit it". [A3]
  The explicit permission relied on here is the documented `claude -p` under a
  plan login [A2]; it covers the subscriber's own use, and plan limits "assume
  ordinary, individual usage". [A1]
* API keys: "Developers building products or services that interact with
  Claude's capabilities, including those using the Agent SDK, should use API key
  authentication through Claude Console or a supported cloud provider." [A1]
  The commercial terms govern that use. [A4]

### OpenAI

* "`codex exec` reuses saved CLI authentication by default." [O1] The person's
  ChatGPT sign-in in the Codex CLI is what a person-triggered run uses.
* For automation the documentation names the API key: "API keys are the right
  default for automation because they are simpler to provision and rotate." [O1]
  "Use API key authentication for programmatic Codex CLI workflows, such as CI/CD
  jobs." [O2] OpenAI also documents running CI as one Codex account on a trusted
  private runner. The router does not use that path: unattended use of a
  personal plan is disabled here for every provider.
* Which terms govern depends on the account, not on the client. A ChatGPT
  sign-in of an individual is under the consumer Terms of Use: "You may not
  share your account credentials or make your account available to anyone
  else". Residents of the EEA, Switzerland and the UK have their own edition
  with the same sentence. [O3]
* An API key is under the Services Agreement, which "only applies to use of
  OpenAI's APIs, ChatGPT Enterprise, ChatGPT Business" and other services for
  businesses and developers: "Customer will not share Account access credentials
  or individual login credentials between multiple users", and will not "buy,
  sell, or transfer API keys from, to, or with a third party". [O4] A key in the
  registry is therefore the operator's own organisation's key.

### Moonshot AI (Kimi)

* A Kimi Code membership is not a login the router can use. "Kimi Code
  subscriptions are for personal interactive use only. Using it for
  non-interactive purposes — such as scripted batch execution or data annotation
  pipelines — goes beyond normal use." [K1] A run the router starts has no person
  at the client, so the membership is recorded as `prohibited` for both use
  modes, and there is no adapter for the Kimi CLI.
* The Open Platform is the supported way: "This license allows you to use
  Moonshot AI's application programming interfaces ("APIs") to integrate the
  Services into your own applications, products, or Services". Its account rule
  is the usual one: "You must not share your account credentials or make your
  account accessible to others". [K2]

### Google (Gemini CLI)

* "Directly accessing the services powering Gemini CLI (for example, the Gemini
  Code Assist service) using third-party software, tools, or services (for
  example, using OpenClaw with Gemini CLI OAuth) is a violation of applicable
  terms and policies." [G1] The page does not say whether another program may
  start the official client under a person's Google login, so the mode stays
  `unverified` and the entry disabled.
* The same documentation points third-party agents to a Gemini API or Vertex AI
  key. No adapter uses one yet; adding it is TCD-64's decision.
* The page carries a notice that Gemini CLI was replaced by another client in
  June 2026. An entry for the successor needs its own reading.

## What the router does to stay inside these terms

| Rule | Where it is enforced |
| --- | --- |
| A subscription login is never read, exported or sent anywhere: only `native:<account>` is accepted for it, and resolving such a reference is an error | `AuthBinding`, `config.credentials.resolve` |
| A subscription login is served by the model's manufacturer, never by a reseller or a gateway | `ModelEntry` |
| Whose login a native client signs in to follows from the client, not from what an entry calls its manufacturer | `config.snapshot.ADAPTERS` |
| A personal plan is never used unattended | `ModelEntry`, eligibility (`use_mode`) |
| A native login belongs to one person: bindings that bind one serve one principal | `config.snapshot.cross_problems` |
| A subscription model runs only where its account is bound on the machine, under the same credential reference | `ModelEntry.exclusion` (`account`) |
| A model that bills per use, or whose price is unknown, never replaces a subscription model silently | `ModelRegistry.paid_fallback`, `gate.dispatch_blocker` (`paid_fallback_consent`) |
| A mode that was withdrawn stops being used by runs that already started | `Configuration.refresh` |
| An API key is a reference into a secret store and is resolved only when used | `CredentialRef`, `config.credentials` |
| The vendor's client runs unmodified, with its documented non-interactive flags | TCD-64 (ADR 0007) |

## Keeping this current

1. A registry entry records `verified_on` and `source` for every verified mode.
   The source is the page that carries the permission, not a summary of it.
2. When a provider changes its terms, the operator reads the source again. A mode
   that can no longer be shown to be allowed is set to `unverified` or
   `prohibited` under a new registry version, and a model left without any
   verified mode is disabled in the same edit (the registry does not load
   otherwise). From the reload on no new run uses the mode, and a run that
   started earlier loses it at its next dispatch: its pins say what it may do at
   most, and today's registry and policy can only take from that.
3. A change of this table and a change of a registry are separate: the table says
   what the project read, the registry says what one installation enabled.

## Sources

Retrieved 2026-12-02. The date in brackets is the one the page shows.

* [A1] <https://code.claude.com/docs/en/legal-and-compliance> — Claude Code, "Legal and compliance" (no date shown)
* [A2] <https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan> — "Use the Claude Agent SDK with your Claude plan" (October 30, 2026)
* [A3] <https://www.anthropic.com/legal/consumer-terms> — Consumer Terms of Service (effective October 8, 2025)
* [A4] <https://www.anthropic.com/legal/commercial-terms> — Commercial Terms of Service (effective June 17, 2025)
* [O1] <https://learn.chatgpt.com/docs/non-interactive-mode> — Codex, "Non-interactive mode" (no date shown)
* [O2] <https://learn.chatgpt.com/docs/auth> — Codex, "Authentication" (no date shown)
* [O3] <https://openai.com/policies/row-terms-of-use/> — Terms of Use (effective January 1, 2026); for residents of the EEA, Switzerland and the UK <https://openai.com/policies/eu-terms-of-use/> (updated January 16, 2026)
* [O4] <https://openai.com/policies/services-agreement/> — OpenAI Services Agreement (updated December 1, 2025, effective January 1, 2026)
* [K1] <https://www.kimi.com/code/docs/en/kimi-code/community-guidelines.html> — Kimi Code Community Guidelines (no date shown)
* [K2] <https://platform.kimi.ai/docs/agreement/modeluse> — Terms of Service for Kimi OpenPlatform (last updated July 30, 2026)
* [G1] <https://geminicli.com/docs/resources/tos-privacy/> — Gemini CLI, "License, Terms of Service, and Privacy Notices" (last updated April 10, 2026)

Not found on any official page, and therefore not relied on: a definition of
"ordinary, individual usage" (Anthropic); a page of legal terms that names
`claude -p` (the permission is in product documentation and a help article);
a statement on scheduled personal use
of `codex exec` under a consumer plan (OpenAI); a statement on a program that
starts the official Gemini client under a Google login (Google).
