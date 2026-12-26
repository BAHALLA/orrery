# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Build & Development Commands

Variants are **flags, not separate targets** (`SSO=1`, `PERSIST=1`, `MODE=socket|pubsub`,
`ROLE=`, `PROFILES=`). `make help` lists everything.

```bash
make install  # Python workspace (uv sync --all-extras) + web console (npm ci)
make check    # Full gate: lint + ty + Python tests + web gate — mirrors CI
make test     # Python tests only (~3300)
make test-web # Web console gate only (lint + format + types + tests + build)
make eval     # Run 33 agent eval scenarios (requires LLM credentials)
make lint     # ruff check + format check
make lint-workflows  # actionlint + zizmor over .github/workflows (pinned versions)
make demo     # Seeded incident (Kafka lag + OOM-looping worker) + console on :8000
make demo-reset  # Remove the demo's faults
make demo-gif # Re-record docs/images/console-demo.gif (scripted model, needs Chrome)
make fmt      # Auto-fix lint + formatting, Python *and* web
```

Run tests for a single agent:
```bash
uv run pytest agents/kafka-health/tests/ -v
```

Infrastructure — `up`/`down` act on **everything**; `PROFILES` narrows it:
```bash
make up                     # All containers (Kafka, Postgres + pgAdmin, observability, Keycloak, Elasticsearch)
make up PROFILES=tracing    # Just the base stack + Tempo/Grafana
make down                   # Stop everything (volumes kept)
make reset                  # Stop + wipe volumes (fixes cluster.id mismatch); prompts unless FORCE=1
make ps                     # What's running
make logs SERVICE=kafka     # Tail logs
```

The `demo` and `slack` compose profiles are deliberately **excluded** from `make up`:
they run the agent itself in Docker on the same ports as `make run-api` / `make run-slack`,
so starting them by default would collide with local runs.

Docker demo (full stack with web UI on :8000):
```bash
docker compose --profile demo up -d --build   # (Makefile docker-* wrappers were removed)
docker compose --profile demo down
```

Run the orchestrator (orrery-assistant composes every specialist agent, so run it
directly rather than each agent standalone). **One target per surface** — there are
no per-agent run targets:
```bash
make run-dev            # ADK Dev UI (in-memory)
make run-cli            # Terminal mode
make run-cli PERSIST=1  # Persistent store (Postgres via DATABASE_URL, else in-memory)
make run-api            # FastAPI front door + web console on 127.0.0.1:8000 (auth ON, dev JWT; API_HOST=0.0.0.0 for the LAN)
make run-api SSO=1      # …with Keycloak SSO (needs `make up PROFILES=sso`)
make run-web            # Web console dev server with HMR (Vite :5173)
make run-slack          # Slack bot (MODE=socket for Socket Mode)
make run-chat           # Google Chat bot (MODE=pubsub for Pub/Sub mode)
make run-triage         # Deterministic triage Workflow, one batch run
make dev-token ROLE=…   # Mint a local JWT (viewer|operator|admin)
```

`run-api` builds the web console into `core/orrery_core/serving/static/` before
starting, so it is the single command for "the product". A missing `npm` warns and
serves the existing bundle rather than failing — Node stays optional for
Python-only contributors.

## Architecture

This is a **DevOps/SRE agent platform** built on **Google ADK** (Agent Development Kit). It uses a **uv workspace** with Python 3.14.

### Read before editing

Detail lives next to the code. These files load when Claude opens a file in that folder with the
Read tool, not through `cat` or `sed`: **read the folder's `CLAUDE.md` before changing anything there.**

- `core/orrery_core/studio/CLAUDE.md` — Studio and outbound A2A (also for `core/orrery_core/a2a/`)
- `core/orrery_core/learning/CLAUDE.md` — Learning sandbox (also for `learning_gate.py`)
- `core/orrery_core/serving/CLAUDE.md` — Serving: HTTP, A2A, streaming, sessions, context (also for `web/` and the Slack/Google Chat bots)
- `core/orrery_core/security/CLAUDE.md` — Principals and acting as the user
- `core/orrery_core/plugins/CLAUDE.md` — Plugins: budgets, output cap, content defenses
- `core/orrery_core/tools/CLAUDE.md` — MCP servers and connection pooling (also for `security/token_exchange.py`)
- `core/orrery_core/persistence/CLAUDE.md` — Long-term memory
- `core/orrery_core/observability/CLAUDE.md` — Logging and tracing
- `core/orrery_core/reliability/CLAUDE.md` — Circuit breaker
- `core/orrery_core/agent/CLAUDE.md` — Agent factory and models
- `agents/orrery-assistant/CLAUDE.md` — orrery-assistant
- `agents/CLAUDE.md` — Specialists, evals and runtime editing (also for `registry.py`, `agent/catalog_store.py`, `serving/catalog_service.py`, `AgentGateway.replace_root_agent()`)
- `.github/CLAUDE.md` — CI workflows
- `scripts/demo/CLAUDE.md` — Demo

Rules from those files that hold everywhere:

- Never build a bare Kubernetes client: use `shared_api_client()` (`core/orrery_core/tools/kube.py`).
- Remote A2A agents are only ever `GuardedRemoteA2aTool`, never `RemoteA2aAgent`.
- The caller's identity never comes from session state or message text.
- Only a human decides on an approval: machine channels run with `can_decide=False`.
- Build replies with `extract_reply_text()`, never by iterating `content.parts`: it drops model thoughts.
- Keep `getattr(tool, "func", tool)` in every gate, so MCP tools (no Python function) stay guarded.
- `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS` stays `false`: spans would export attachments.
- Never put a supplied URL in a message or log; parse it with `orrery_core.safe_url.split_url`.
- PII redaction and safety screening edit results in place and return `None`, because a returned value ends the after-tool chain. Only a bare `str`/`bytes`, which can't be edited, is replaced by returning it.
- Uploaded files are never written to disk or stored.
- A new in-repo specialist needs its `orrery.specialists` entry point and a line in `registry._WORKSPACE_DISTRIBUTIONS`.

### Key Design Patterns

- **Plugins over per-agent callbacks**: Cross-cutting concerns (RBAC, guardrails, autonomy, metrics, audit, activity tracking, resilience, output capping, error handling, prompt-injection screening, PII redaction) are packaged as ADK `BasePlugin` subclasses in `core/orrery_core/plugins/` and registered once on the `Runner` via `default_plugins()`. Plugins apply globally to every agent, tool, and LLM call. Order matters: `IdentityStateGuardPlugin` is registered **first of all** (it snapshots the identity/authorization keys before every tool call and reverts any change the call made, except clearing a consumed confirmation decision; the `_role_set_by_server`/`_autonomy_set_by_server` locks are plain booleans in the same state, so without it they would protect only as long as no tool ever wrote a state key it shouldn't); `AuditPlugin` is registered **before** the gates (ADK's before-tool chain early-exits on the first non-None return, so audit records the attempt even when a gate denies the call), `ToolLedgerPlugin` right after audit and ahead of the gates (inert unless a caller arms a ledger with `tool_ledger_scope()`; it is the only way a transport learns which guarded calls ran *inside* an `AgentTool` specialist, whose events the sub-Runner consumes — the Google Chat bot uses it to say what a timed-out or drained turn already changed), `AutonomyPlugin` before `GuardrailsPlugin` (the level is a property of the process, so a tool it forbids is refused rather than queued for an approval that cannot help it), and `ToolOutputCapPlugin` runs last among after-tool observers (it returns a replacement for oversized results, which would early-exit the after chain).
  **The one exception is per-tool confirmation**, and it is load-bearing: `GuardrailsPlugin` enforces RBAC only, while the human-in-the-loop gate for `@confirm`/`@destructive` tools is an agent `before_tool_callback` (it must also work inside AgentTool sub-sessions and bare `adk web`, which no plugin registration covers). When it was wired by hand, two agents shipped without it (the docker specialist, then `remediation_actor`), so **`create_agent()` now appends `require_confirmation()` to any agent holding a guarded tool**, after the caller's own callbacks (RBAC refuses before anyone is asked to approve), unless a gate is already present. "A gate" means a callback marked with `mark_confirmation_gate()`: `require_confirmation()`, `dry_run()` and the Slack/Google Chat gates are; a new custom gate must be too, or `create_agent()` adds a second one. An agent built as a bare `LlmAgent(...)` gets none of this; for a **third-party** specialist the registry runs both checks at startup (`registry._check_plugin_gates`), since its code never meets this repo's tests. `agents/orrery-assistant/tests/test_confirmation_wiring.py` walks **both roots** and fails the build on any agent whose guarded tools are not behind a *marked* gate (`is_confirmation_gate`); extend the walker, never the exception list. The same file also fails on an **undecorated mutation**: a tool whose name carries a mutating verb (`orrery_core.looks_mutating`, token-based, a leading read verb wins) with no `@confirm`/`@destructive`, because every gate reads the decorator and a missing one makes a write a read everywhere at once. `STATE_ONLY_TOOLS` is the reviewed exemption for tools that only touch the agent's own state; stale entries fail too.
- **Autonomy levels (L2/L3/L4)**: `AutonomyPlugin` gates by *process mode*, orthogonal to RBAC's *who*: L2 read-only (fail-closed — only unguarded tools + whitelist), L3 mutating with `@destructive` blocked (+ blacklist), L4 destructive allowed after ADK-native `request_confirmation`. Always registered; with no `ORRERY_AUTONOMY_LEVEL` (or `default_plugins(autonomy_level=...)`) it is inert except for a server-pinned per-request level. A per-request override lives in `session.state["autonomy_level"]` but is honoured **only when written via `set_autonomy_level()`**, which also stamps `_autonomy_set_by_server` — session state is not a trust boundary (tools write to it, and tool output is attacker-reachable), so a bare value is ignored with a warning rather than promoting an L2 deployment to L4. Same defence RBAC has via `_role_set_by_server`. Refused calls return `{"status": "BLOCKED"}`; a call merely *paused* on an L4 confirmation returns `{"status": "AWAITING_CONFIRMATION"}` — the model reads that string, and "blocked" makes it report a one-answer-away action as failed. Both flow through the rest of the chain so audit/metrics observe them.
- **Blocking-tool concurrency**: every tool is `async def` around a blocking client and offloads via `asyncio.to_thread` / `run_in_executor(None, ...)` — both land on the loop's *default* executor. `configure_default_executor()` in `core/orrery_core/concurrency.py` replaces it with a pool sized from the **cgroup** CPU quota (v2 `cpu.max`, then v1, then the stdlib), because `os.cpu_count()` reports the host's cores, not the pod's limit. Called at startup by the HTTP front door (FastAPI lifespan) and `run_persistent`; override with `ORRERY_MAX_WORKER_THREADS`.
- **Cheap payload sizing**: `text_volume()` in `core/orrery_core/payload.py` sums string lengths over a structure instead of serializing it — O(nodes), not O(bytes). Used wherever a size *threshold* decides behaviour (PII offload, audit elision); serializing to make that decision would cost as much as the work being avoided.
- **Async tools**: All tool functions are `async def` and use `asyncio.to_thread()`, `asyncio.create_subprocess_exec()`, or `_run_sync()` to offload blocking I/O (Kafka, K8s, Docker, HTTP) to thread pool executors.
- **Agent factory function** in `core/orrery_core/agent/base.py`: `create_agent()`. Multi-step orchestration uses ADK 2.0 graph `Workflow`s (see ADR-003), not the deprecated `SequentialAgent`/`ParallelAgent`/`LoopAgent` wrappers.
- **RBAC via guardrail metadata**: `authorize()` in `core/orrery_core/security/rbac.py` infers minimum roles from `@destructive`/`@confirm` decorators (admin/operator/viewer). User role is read from `session.state["user_role"]`. Enforced globally via `GuardrailsPlugin`. A second, orthogonal axis answers *where*: `NamespaceScopeGuard` (opt-in via `ORRERY_PROTECTED_NAMESPACES`, comma-separated globs) refuses non-admin **mutations** targeting a protected namespace, resolving the effective namespace from the call's argument or the tool's signature default and failing closed when it can't (required-but-missing, or a non-string). Reads are never scoped. See `docs/adr/001-rbac.md`.
- **Input validation**: `core/orrery_core/security/validation.py` provides `validate_string()`, `validate_positive_int()`, `validate_url()`, `validate_path()`, `validate_list()` — all tools validate inputs at entry using the walrus operator pattern: `if err := validate_string(...): return err`.
- **Guardrails as decorators**: `@destructive(reason)` and `@confirm(reason)` attach metadata to tool functions. `GuardrailsPlugin` reads this metadata at runtime. Confirmations use args-hash + TTL to prevent bypass. Two modes: model-mediated (the default for bare `AgentGateway`/`adk web`/evals — a re-call in a new invocation counts as confirmed) and **requester-verified** (`AgentGateway(verified_confirmation=True)` — enabled on every shipped exposition: HTTP server, persistent runner, Slack bot, Google Chat bot) where the gate additionally requires a human decision recorded by the gateway — a deliberate word (`approve`/`confirm`/`proceed`/`go ahead`; a casual "ok"/"yes" doesn't count, deny is broad) sent by the *same verified actor* who triggered the pending action. Fail-closed: unknown requester, a second person's approval, or a decision that **predates the pending action** is refused — the gateway rewrites the decision key every turn (clearing it when the message isn't a decision) and the gate requires `decision.timestamp >= pending.created_at`, so an "approve" said before an action existed can never authorize it. The Slack/Google Chat bots gate through their own confirmation cards instead (`slack_confirmation` / `google_chat_confirmation`) with the same requester-only rule (`approval_refusal` / `_refuse_non_requester`); Deny stays open to anyone. Google Chat's decision channel is transport-dependent: reply `approve`/`deny` in the card's thread (default — the only channel that works over Pub/Sub, where a button click's synchronous round-trip can't complete), or inline buttons on HTTP deployments via `GOOGLE_CHAT_INTERACTIVE_BUTTONS=true`.
- **Authentication enforcement**: `set_user_role()` marks roles as server-trusted. `GuardrailsPlugin` calls `ensure_default_role()` via `before_agent_callback` to force `viewer` if the role wasn't set by the server, preventing privilege escalation.
- **Env parsing**: boolean and integer env vars go through `orrery_core/env.py` (`env_flag`, `env_int`), never a hand-written `in ("1", "true", ...)`. An unrecognised boolean raises at startup: the old copies read a typo as `false`, which for a default-on control (`AUTH_ENABLED`, `ORRERY_SAFETY_SCREEN`) was fail-open.
- **Pydantic-settings config**: Each agent subclasses `AgentConfig` for typed env var loading from `.env` files colocated with the agent module. A credential is `SecretStr` (`test_secret_settings.py` fails on a secret-named `str`), and a CLI child process gets `subprocess_env()` (an allowlist), never the inherited environment, which holds every secret.
- **Tests ignore the developer's `.env` for tracing**: agent modules call `load_agent_env()` and build their `App` at import time, i.e. during *collection*, before any fixture runs. The root `conftest.py` pins `OTEL_TRACING_ENABLED=false` in `pytest_configure` (`load_dotenv` never overrides a set variable). Otherwise a local `.env` with tracing on starts a real OTLP exporter that spews tracebacks at shutdown, which CI (no `.env`) never sees.
- **Vertex AI switch**: ADK 2.12 deprecated `GOOGLE_GENAI_USE_VERTEXAI` for `GOOGLE_GENAI_USE_ENTERPRISE`. Both are read, and the new name wins, matching google-genai. Use `orrery_core.vertex_ai_enabled()` rather than reading either variable directly.
- **All tests use mocks**: `@patch` on internal client getters (e.g., `_get_admin_client`). All tool tests are `async` with `@pytest.mark.asyncio`. No running Kafka/K8s/Docker required. Autouse fixtures reset cached clients between tests.
