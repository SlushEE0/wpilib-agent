# Architecture and module map

## Architectural shape

The package is a single Python distribution (`wpilib-agent`, entry point `wpilib_agent.cli:main`) with two local front doors: a JSON-producing CLI and a standard stdio MCP server. Both delegate stateful tool operations to `Service` and a shared validated operation registry (`wpilib_agent/service.py`). The project contains no remote control plane: services, jobs, simulator sessions, observer connections, and capability identifiers belong to one host process and are cleaned up when that process exits.

The high-level flow is:

1. A human selects/binds a workspace. Read-only inspection and research may inspect an explicit project; execution operations additionally require a bound workspace and explicit startup authorization.
2. `project.py` reads only bounded project configuration and vendordep declarations. `research.py` resolves eligible evidence scopes from those declarations and asks `knowledge.py`/`retrieval.py` for cached source passages.
3. A stdio MCP client or CLI invokes an operation. Pydantic schemas in `service.py` reject unknown fields, enforce strict types and bounds, and dispatch the operation.
4. Execution operations create host-owned jobs and workspace-scoped artifact runs. Gradle and Java children are launched through owned subprocess supervision, never through a shell on POSIX; the Gradle wrapper task set is fixed.
5. Simulation starts one desktop JVM built from the selected GradleRIO project and reviewed Java bridge. The JVM connects outbound to an ephemeral authenticated loopback bridge. Python sends bounded simulation inputs and independently subscribes to local NT4 telemetry.
6. Experiment/capture/log outputs are written as artifacts with manifests and provenance. Results report missing data, timing uncertainty, partial capture, and cleanup state rather than silently converting uncertainty into a pass.

## Components

| Module | Responsibility |
| --- | --- |
| `cli.py`, `__main__.py` | Argument parsing, JSON output, command dispatch, standalone operations, foreground JSON-argv shell, MCP startup. |
| `mcp_server.py` | Standard MCP over stdio; exposes `OPERATIONS` schemas and delegates calls to `Service`. Stdout is reserved for protocol traffic. |
| `service.py` | Shared operation registry, strict argument models, operation dispatch, session/job/observer ownership, common error envelopes and host shutdown. |
| `workspace.py` | Resolves existing directories and enforces human-selected execution root plus `--allow-execution`; execution requires a regular project-local Gradle wrapper. |
| `project.py` | Bounded static GradleRIO, Java, wrapper and vendordep inspection with source-line evidence, issues and limitations. Does not evaluate Gradle or robot code. |
| `research.py`, `vendors.py` | Project context and dependency-scoped evidence planning; vendor identity leads; citations and explicit evidence gaps. Vendor registry data is discovery guidance, not compatibility proof. |
| `knowledge.py`, `retrieval.py`, `chunking.py`, `embeddings.py`, `contextual.py`, `reranking.py` | Explicit HTTPS evidence acquisition, immutable SQLite snapshots, line-aware chunking, FTS5 lexical retrieval and optional local semantic/hybrid ranking/reranking. |
| `simulation.py`, `desktop.py` | Prepares GradleRIO desktop artifacts, launches the JVM, authenticates/owns the bridge, leases virtual inputs, observes lifecycle and enforces release/cleanup. |
| `integration/optix2026/AgentSimBridge.java` | Desktop-only JVM side of protocol v1. `template-hooks.patch` is a reference integration for approved copies; installation is never automatic. `integration.json` records protocol and required hooks. |
| `experiments.py`, `assertions.py`, `clock.py` | Validates timed scenarios, schedules inputs, records lifecycle markers, maps host/robot-cycle time with uncertainty, evaluates bounded data-only assertions. |
| `nt_process.py`, `telemetry.py` | Isolated subscription-only NT4 observer process, topic catalog/value reads and bounded capture/query. Host receive time is not a robot-cycle timestamp. |
| `logs.py` | Read-only WPILOG structural validation, supported value decoding, paging and explicit-pair comparison. No network code loading. |
| `gradle_jobs.py`, `jobs.py`, `_supervisor.py` | Fixed build/test/replay workflows, async job state, subprocess ownership/cancellation and descendant cleanup. |
| `artifacts.py`, `provenance.py` | Workspace-scoped private run directories, atomic manifests, quotas/retention, artifact registration, bounded launch provenance with secret values omitted. |

## Evidence and research data flow

Evidence acquisition is an explicit action; ordinary project inspection and MCP research read the cache only. Supported acquisition includes exact WPILib source releases (`sync-wpilib`), explicit GitHub repository refs (`sync-repo`), explicit HTTPS text (`fetch-doc`), and source/Javadoc archives discovered from vendordep declarations (`vendor-artifact`). Downloads are HTTPS-only with limits and archive/path validation. GitHub repository ingestion resolves an explicit ref to an immutable commit and rejects truncated/mismatched trees.

A source snapshot retains identity, metadata, coverage, source/archive digest, per-document digests, rendered text, line counts, and retrieval time. Historical snapshots remain available while the source's active snapshot changes. A local SQLite database is stored in the selected evidence cache. Lexical FTS5 search works without model acquisition. Semantic models and rerankers are acquired only through the explicit `build-embeddings` command; read-only research does not download a model.

`research` determines exact API scopes conservatively: version labels alone do not establish authority. Verified official exact releases and recognized publisher artifacts can be API evidence; narrative documentation and unverified archives are separately labeled. Results include source citations, line basis, source identity/digests, applicability notes and gaps. Retrieval does not generate an answer, execute project code, fetch evidence or approve architecture.

## Execution and data flow

`Service.invoke` validates a request before dispatch. Operations marked executable must pass `Workspace.select(..., execute=True)`. Each job uses a UUID scoped to its creating host process. Build/test/replay and simulator preparation write stdout/stderr, report summaries and provenance under a run directory; cancellation waits for cleanup. Artifacts have a JSON manifest and are only resolvable below the selected workspace or the owned artifact store, except for separately allowlisted absolute WPILOG paths.

Simulation preparation uses the GradleRIO `simulateExternalJavaRelease` task, validates a fresh descriptor and bridge-bearing application JAR, then invokes the desktop Java entry point directly. The Python side binds an ephemeral listener to `127.0.0.1`; the child must present matching session, nonce, PID and SIM runtime mode. The bridge protocol uses strict bounded JSONL and sequenced request/acknowledgment exchanges. NT4 readiness requires a matching session proof and advancing AdvantageKit timestamp. The bridge is not the stock HALSim WebSocket server.

The Java integration must be reviewed and installed by a human in an approved project branch. The patch describes hooks for launch validation, robot preparation, required mode, replay readiness, robot periodic ticking and close. See `integration/optix2026/integration.json` for protocol details and exact pinned integration dependencies.

## Public operation groups

The MCP registry currently exposes:

- Project/evidence: `project_inspect`, `doctor`, `knowledge_research`, `knowledge_read`, `knowledge_inventory`.
- Jobs/artifacts: `job_status`, `job_cancel`, `artifact_list`.
- Simulation: `sim_start`, `sim_status`, `sim_stop`, `sim_cancel`, `sim_set_hid`, `sim_set_mode`, `sim_release_inputs`, `sim_key`, `sim_experiment`.
- NetworkTables: `nt_connect`, `nt_disconnect`, `nt_list`, `nt_get`, `nt_watch`, `nt_query`.
- WPILOG: `log_inspect`, `log_compare`.
- Execution: `build_run`, `test_run`, `replay_run`.

Exact parameters are discoverable from MCP tool schemas and are also described under [Usage and public interfaces](usage.md). The CLI includes additional explicit evidence-maintenance commands that are intentionally not all MCP operations.

## Failure and result semantics

Tool results use `{ "ok": true, "result": ... }` or `{ "ok": false, "error": { "code", "message", "details" } }`. Validation and trust-boundary violations fail before launching work. Jobs distinguish queued/running/succeeded/failed/cancelled states and retain bounded diagnostics. Simulation `STOPPED` is only reported after confirmed neutral release, verified child termination and a valid WPILOG containing neutral state; forced termination or ambiguous cleanup is failure. Experiment assertion states can be passed, failed, or inconclusive; loss, missing topics, inadequate temporal coverage, clock uncertainty or unverified replay provenance are not passes.

## Core function reference

The principal entry points and contracts are:

- `cli.parser()`, `cli.dispatch(args)`, and `cli.main(argv=None)` build the CLI, route read-only research/acquisition commands and start the stateful foreground service. `_operation` maps shell/CLI arguments to the same service operations.
- `service.Service.invoke(operation, arguments)` validates against `OPERATIONS`, enforces the execution workspace for operations marked executable, dispatches a method and returns the bounded result envelope. `service.doctor(...)` reports local environment facts and explicit unverified statuses.
- `project.inspect_project(root)` performs conservative static inspection. `research.project_context(project, store)` forms dependency/evidence context; `research.research(project, question, store, ...)` selects eligible scopes and returns cited evidence plus gaps.
- `knowledge.KnowledgeStore.sync_wpilib(...)`, `.sync_repo(...)`, `.ingest_url(...)`, and `.ingest_archive(...)` are explicit acquisition methods; `.inventory()`, `.search(...)`, and `.read(...)` query the retained evidence cache. `retrieval.search(...)` ranks filtered evidence; `embeddings.build(...)` explicitly creates a local semantic index.
- `simulation.Simulator.start(root)`, `.apply(...)`, `.reserve(...)`, `.release(...)`, `.stop(...)`, and `.close()` own a guarded simulator lifecycle and input lease. `desktop.prepare(root, run)` prepares/validates the desktop JVM entry point; it does not install integration hooks.
- `experiments.Scenario` validates a finite schedule and `experiments.execute(...)` runs it, capturing and reconciling evidence. `assertions.evaluate(...)` evaluates declared assertions against normalized samples; `clock.ClockMap` supplies a host/robot-cycle mapping with quality/uncertainty metadata.
- `telemetry.Observer` exposes subscribe-only NT operations and `telemetry.query(...)` queries an existing capture; `logs.inspect_log(...)`, `logs.validate_log(...)`, and `logs.compare_logs(...)` read and compare WPILOG evidence without network code loading.
- `gradle_jobs.build(...)`, `.test(...)`, and `.replay(...)` start the fixed allowed jobs; `jobs.JobRegistry` owns local job state and cancellation; `artifacts.ArtifactStore` owns private run manifests/files and quota/retention behavior.

These names describe internal Python APIs, not a stable third-party library contract. The supported agent-facing interface is the CLI plus MCP schemas; internal functions may change with implementation.
