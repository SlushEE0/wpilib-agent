# Implemented functionality and observed status

This file distinguishes code present in the checkout from product/release acceptance. It is a source-based inventory, not a claim that all workflows were run or that safety is certified. Check individual modules and tests for exact details. No checks were run while preparing this document.

## Present in the implementation

### Packaging and front doors

- Python package `wpilib-agent` version `0.3.0`, requires Python 3.12, with `wpilib-agent` console entry point and `python -m wpilib_agent` entry point (`pyproject.toml`, `wpilib_agent/cli.py`).
- JSON CLI with project inspection, doctor, context, research, inventory/search/read, source sync/acquisition, vendor discovery, optional embeddings, MCP stdio host, foreground JSON-argv shell, jobs/artifact management, simulator, NT, WPILOG, build/test/replay command groups.
- Standard MCP server publishing the shared strict Pydantic operation schemas (`mcp_server.py`, `service.py`). The current registry contains project/doctor, research/read/inventory, job/artifact, simulator, NT observation, WPILOG inspect/compare, and build/test/replay operations.
- Shared operation validation rejects extra fields and constrains input shapes, ranges and result size. Tool/session/job IDs are local ownership references, not persistent remote capabilities.

### Project inspection and research

- Static Gradle/GradleRIO, Java, wrapper and vendordep inspection, with line-level declaration evidence, hashes, parse issues and explicit limitations (`project.py`). It does not resolve dependencies or evaluate dynamic Gradle expressions.
- Vendor identity discovery for a curated set of common vendordeps plus candidate Maven source/Javadoc artifacts (`vendors.py`). Unknown/ambiguous vendors are reported rather than fabricated.
- Explicit, bounded HTTPS ingestion of exact WPILib/repository sources, text URLs and source/Javadoc archives; immutable SQLite snapshots, coverage counts, document/source hashes, line references and preserved history (`knowledge.py`). Existing source snapshot becomes active after successful transaction.
- Lexical FTS5, optional local semantic retrieval and hybrid reciprocal-rank fusion with optional reranking; source-scope/version/library/path/language filters and explicit semantic availability/downgrade diagnostics (`retrieval.py`, `embeddings.py`).
- Dependency-aware evidence assembly with exact API versus conceptual/unverified tiers, source citations and gaps. It does not answer with generated prose, fetch evidence, download models, execute code or certify architecture (`research.py`).
- Read-only cache access for research operations; explicit sync/build commands are required to acquire or migrate evidence. Cache selection supports `--cache` and `WPILIB_AGENT_CACHE`; user data artifacts are separate.

### Desktop simulation and experiments

- Human-selected workspace, explicit execution opt-in, local wrapper requirement, fixed task names, owned job lifecycle and owned child-process cleanup (`workspace.py`, `jobs.py`, `_supervisor.py`, `desktop.py`).
- Guarded desktop JVM preparation through GradleRIO `simulateExternalJavaRelease`; checks expected GradleRIO 2026.2.1/AdvantageKit 26.0.1 integration, fresh descriptor/JAR and bridge class; direct Java launch with filtered environment (`desktop.py`).
- Protocol-v1 `AgentSimBridge.java` and reference hooks/manifest for 2026 integration. Startup authenticates an owned loopback connection using nonce/session/PID/runtime mode, then validates NT proof and advancing AdvantageKit timestamps (`simulation.py`, `integration/optix2026/`).
- One host-owned simulator session, mode and virtual HID updates for ports 0–5, fixed key-token-to-button mapping, timed leases, neutralization, watchdog/cleanup, lifecycle state and WPILOG log/release verification (`simulation.py`). Standalone `sim start` is refused; standalone finite experiments own and close their simulator.
- Timed experiment schema, ordered bounded inputs, exact observed topics, event markers, bounded telemetry capture, host-to-cycle clock mapping, assertion evaluation, replay reconciliation and safe teardown (`experiments.py`, `assertions.py`, `clock.py`).
- Nine assertion kinds are accepted: input zero after, range, transition, dwell, tracking, overshoot, settle, drop-free and command lifecycle. Missing coverage, clock uncertainty and possible capture loss can yield inconclusive rather than pass.

### Observation, logs, jobs, and artifacts

- Isolated read-only NT4 observer process; announced topic listing, selected-value reads, freshness metadata, bounded capture/query and explicit loss/filtered/stale/missing indicators (`nt_process.py`, `telemetry.py`). No NT publish/write API exists.
- Read-only WPILOG structural validation and paging of decoded records, explicit paired signal comparisons with tolerance, timestamp basis/provenance disclosure (`logs.py`).
- Fixed Gradle compile targets (`compileJava`, `classes`) and test suites (`test`, `robotSmokeTest`, `check`), owned async jobs, cancellation/cleanup, bounded test-report parsing, and guarded recorded-input replay (`gradle_jobs.py`, `jobs.py`).
- Private workspace-scoped run stores, atomic manifests, artifact registration, traversal/symlink/nonregular-file checks, quotas, interrupted-run recovery and terminal retention (`artifacts.py`).
- Bounded launch provenance captures declared project/JDK/Gradle facts and command metadata while omitting environment values and redacting sensitive argument values (`provenance.py`).

## Test and CI coverage present in the tree

The test suite includes focused modules for project parsing, knowledge ingestion/scope, retrieval/reranking, research, MCP/CLI behavior, native simulation, simulation/experiment safety, telemetry integration, Gradle/replay, jobs, artifacts, provenance, evaluation accounting, and project-context boundaries (`tests/test_*.py`). The fixture robot is synthetic and includes a small Java robot/test plus vendordep/experiment fixtures (`tests/fixtures/agent_robot/`). Test names exercise, among other cases, traversal/symlink rejection, version separation, missing/unverified evidence, strict MCP arguments, execution-root rejection, cancellation cleanup, simulator lease expiry and neutral release, experiment aborts on capture/deadline failures, telemetry gaps and replay.

`.github/workflows/ci.yml` defines portable package/resource/CLI/MCP smoke checks and native fixture acceptance across Ubuntu 24.04 x64, macOS 14 arm64 and Windows 2022 x64. The workflow configuration is evidence of intended automated coverage only; it is not evidence that the current branch workflow has passed. Native tests are environment-gated and human evaluation/AdvantageScope review are not automated acceptance.

## Current limits and unverified claims

- Static declarations cannot establish resolved Gradle dependencies, dynamic plugin resolution, safe wrapper behavior, actual runtime compatibility, or robot behavior.
- Official docs can be unversioned; exact source/JAR authority requires provenance rules. The package does not assert that retrieved evidence is exhaustive.
- The 2026 desktop integration is tied to pinned GradleRIO/AdvantageKit/JDK assumptions; no automatic project migration or arbitrary project support exists.
- A local process boundary and task allowlist are not a sandbox for Gradle plugins, tests or user code.
- Native NT queue overflow/upstream loss is not completely measurable; clocks are mapped with estimates and gaps/unaligned clocks remain inconclusive.
- Replay is recorded-input software rerun, not simulated fresh physics. Log comparison requires explicit signal pairing and verified provenance.
- User/team acceptance, private remote install bootstrap, signed/tagged release publication, approved project integration, AdvantageScope review and full supported-platform empirical evidence remain separate acceptance gates. See [todo](todo.md).

## Main implementation map

See [architecture](architecture.md) for module responsibilities and data flow; [usage](usage.md) for commands and MCP schemas; [safety](safety.md) for operating constraints. This file must be updated whenever capability status changes, rather than using planned work as if already implemented.
