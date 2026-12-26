# orrery-assistant

- **Closed-loop remediation**: the remediation subgraph in `agents/orrery-assistant/orrery_assistant/remediation.py` runs act → verify → retry as `remediation_actor → remediation_verifier → verify_route` wired by a `RoutingMap` (`{"retry": actor, "done": summarizer}`). The actor's actions, playbook and the verifier's checks come from the enabled specialists' `SpecialistSpec.remediation` (`build_remediation()`); with none enabled the workflow has no remediation branch. The verifier calls `mark_remediation_resolved` to signal success; `verify_route` enforces the 3-iteration cap via a state counter (replaces the deprecated `LoopAgent` + `exit_loop`/`escalate`). The actor wires `require_confirmation()` like every other tool-calling agent — non-negotiable, because this is the one root that runs with no human in the conversation: `run_triage.py` pins `operator`, which RBAC lets past `@confirm` tools such as `scale_deployment`, so before the gate existed an unattended cron sweep could rescale a deployment the model chose. See [ADR-003](../../docs/adr/003-graph-workflow-inversion.md).

## orrery-assistant: chat root + deterministic triage Workflow (ADK 2.0)

There are **two roots** that reuse the same node agents (see
[ADR-003](../../docs/adr/003-graph-workflow-inversion.md), supersedes ADR-002):

1. **Interactive root** — `orrery_chat_agent`, a chat-mode `LlmAgent`
   (`mode="chat"`, set via `create_agent(mode=...)`). It holds real conversation
   history and routes free-form queries to the six specialist `AgentTool`s
   (kafka/k8s/observability/elasticsearch/docker/ops-journal), plus an
   `incident_triage_agent` `AgentTool` for single-turn full sweeps and a
   `LoadMemoryTool` (model-invoked `load_memory` for past-incident recall — the
   coordinator decides when to search memory rather than preloading every turn).
   This is the root for `adk web` / CLI / Slack / Chat,
   hosted by `App(root_agent=orrery_chat_agent)`. A chat-mode agent **must** be a
   root — ADK 2.0 forbids it as a routed node inside a graph.
2. **Batch root** — `orrery_triage_workflow`, a graph `Workflow` run by
   `make run-triage` for scheduled/batch incident response. A `Workflow` is not a
   `BaseAgent`, so it can't be an `AgentTool`/sub-agent of the chat root — hence the
   two are separate entrypoints. `create_agent()` LlmAgents are graph **nodes** (an
   `LlmAgent` is a `BaseNode` in ADK 2.0); routing is pure-Python `FunctionNode`s.
   Edges are chain-tuples (sequential), node-tuples (parallel), and `RoutingMap`
   dicts (conditional/loop); a `JoinNode` is the parallel fan-in barrier. Routing
   functions set `ctx.route`; nodes share data via `ctx.state` / `output_key`.
   `runner.py`/`server.py` accept `Agent | Workflow`.

```
orrery_chat_agent (chat-mode LlmAgent, interactive root)
  ├─ AgentTool: kafka / k8s / observability / elasticsearch / docker / ops_journal
  ├─ AgentTool: incident_triage_agent (single-turn full health sweep)
  └─ LoadMemoryTool (model-invoked past-incident recall)

orrery_triage_workflow (Workflow, batch root — `make run-triage`)
  START ─▶ [parallel] kafka/k8s/docker/observability/elasticsearch checkers
        ─▶ health_join (JoinNode, waits for all 5)
        ─▶ triage_summarizer (record_triage_verdict → incident_severity)
        ─▶ journal_writer ─▶ triage_route
              ├─("remediate")─▶ remediation_actor ⇄ remediation_verifier
              │                     └▶ verify_route ─("retry")▶ actor
              │                                     └("done")▶ summarizer ─▶ final_report
              └─("resolved")────────────────────────────────────▶ final_report
```

`triage_route` fails safe: if the LLM skips `record_triage_verdict`, it infers severity
from the per-system status reports and flags `triage_verdict_missing` rather than
silently resolving. The deprecated `create_sequential_agent` / `create_parallel_agent` /
`create_loop_agent` factories were removed — compose multi-step flows as graph
`Workflow`s instead.
