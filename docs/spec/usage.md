# Usage and public interfaces

This guide documents the observed CLI and MCP interfaces in the current source tree. Inspect `wpilib-agent <command> --help` and MCP tool schemas for exact option spelling and defaults for the installed version.

## Prerequisites and install

The package requires Python `>=3.12,<3.13`; `uv` is used by the documented workflows. The pinned `runtime` extra supplies RobotPy NTCore/WPIUtil/WPIMath bindings used for NT4/WPILOG/native workflows. Desktop simulation additionally expects a desktop JDK 17 and a compatible WPILib/GradleRIO project. Current bridge preparation checks for GradleRIO 2026.2.1 and AdvantageKit 26.0.1. `doctor` reports installed packages, Java, native imports, port availability and what is not verified; a successful doctor report is not a runtime-compatibility certification.

From a source checkout:

```sh
uv sync --locked --extra runtime
uv run wpilib-agent doctor --project /absolute/path/to/robot
uv run wpilib-agent inspect --project /absolute/path/to/robot
```

An optional `semantic` extra supports local embedding and reranking workflows. Lexical research does not require semantic model acquisition. No remote GitHub release is implied by this repository checkout; the root README contains a conditional release-template install command and explicitly notes publication prerequisites.

## CLI command groups

All normal results are JSON; `--pretty` formats output. `--cache PATH` selects the evidence cache and `--full-coverage` disables summarization of long excluded-path lists. These presentation/cache options may be placed before or after the command.

### Inspection and evidence

```sh
wpilib-agent doctor [--project PATH]
wpilib-agent inspect --project PATH
wpilib-agent context --project PATH
wpilib-agent research --project PATH QUESTION [--library NAME ...] [--version VERSION] [--language java|cpp|other] [--path FRAGMENT] [--mode lexical|hybrid|semantic] [--limit N]
wpilib-agent sync-wpilib --version VERSION [--docs-ref REF]
wpilib-agent sync-repo --repo OWNER/REPO --ref REF --library NAME --version VERSION [--compatibility unknown|exact]
wpilib-agent fetch-doc URL --library NAME [--version VERSION]
wpilib-agent vendor-research PATH NAME
wpilib-agent vendor-artifact PATH NAME [--classifier sources|javadoc] [--approve-origin HTTPS_ORIGIN ...]
wpilib-agent inventory
wpilib-agent search QUERY [--library NAME] [--version VERSION] [--path FRAGMENT] [--mode lexical|hybrid|semantic] [--limit N]
wpilib-agent read DOCUMENT_ID [--start N] [--end N]
wpilib-agent build-embeddings [--model MODEL] [--revision REV] [--reranker MODEL]
wpilib-agent embedding-status
```

Project inspection is static. Evidence acquisition is explicit; ordinary research and MCP retrieval do not fetch sources. `sync-wpilib` requires an exact version. `sync-repo` requires an explicit repository/ref/library/version, resolves the ref to an immutable commit and rejects incomplete trees. `fetch-doc` is treated as unknown-authority narrative. `vendor-research` provides offline identity/source leads; `vendor-artifact` attempts declared source/Javadoc candidates and records partial failures. `--approve-origin` is a deliberate human approval, not a claim about hardware compatibility.

`research` scopes evidence to identified dependencies and versions. It reports citations and gaps; it does not formulate a generated answer. `search` directly queries indexed sources. `read` retrieves numbered document lines by cache-local numeric ID; IDs are not portable across independent caches. Invalidate an assumption with `inventory`, inspect the returned provenance and read cited lines before using an API claim.

### MCP and foreground JSON shell

```sh
wpilib-agent mcp --project /absolute/path/to/robot
wpilib-agent mcp --project /absolute/path/to/robot --allow-execution
wpilib-agent mcp --project /absolute/path/to/robot --read-only-nt 192.0.2.10:5810
wpilib-agent mcp --project /absolute/path/to/robot --allow-log /absolute/path/run.wpilog
wpilib-agent shell --project /absolute/path/to/robot --allow-execution
```

MCP uses stdio; stdout belongs exclusively to MCP protocol traffic. A bound project is context, not authorization: an MCP operation cannot grant execution. Omit `--allow-execution` for read-only project/research operations. `--read-only-nt` accepts a literal IP address and port configured by the human at process startup; it grants subscription-only observation. `--allow-log` permits a specific absolute WPILOG file as read-only evidence. Otherwise logs must resolve below the bound workspace or owned artifact store.

`wpilib-agent shell` is a foreground alternative. Supply one JSON array of CLI argv strings on each input line and receive one JSON result per line, e.g. `[[34m"sim","start"[0m]` (without escape sequences in actual input). Job/session identifiers are host-process local. The host closes owned jobs/sessions on shutdown. No general shell or arbitrary command tool is provided by the agent interface.

### Build, test, and replay

```sh
wpilib-agent build run --project PATH --allow-execution --target compileJava
wpilib-agent build run --project PATH --allow-execution --target classes
wpilib-agent test run --project PATH --allow-execution --suite test
wpilib-agent test run --project PATH --allow-execution --suite robotSmokeTest
wpilib-agent test run --project PATH --allow-execution --suite check
wpilib-agent replay run --project PATH --allow-execution --input PATH_TO_WPILOG
```

The same `--allow-execution` flag is supplied when starting MCP/shell, not per individual MCP call; CLI job subcommands require the flag directly. Operations use fixed Gradle target/suite choices, an owned project wrapper and a workspace lock. Gradle can still execute arbitrary project/plugin/test code on the host: these tools are for trusted code only. Replay input is restricted to an approved evidence path below the workspace/artifact roots. Replay is software execution against recorded inputs, not fresh physics.

### Simulation and experiment

A simulator session is owned by its foreground MCP/shell process. Start it from MCP or the foreground shell; standalone `wpilib-agent sim start` is deliberately refused because it would orphan lifecycle ownership. An experiment can be run as one finite standalone operation:

```sh
wpilib-agent sim experiment --project PATH --allow-execution --file scenario.json
```

For an interactive host use `sim_start`, then `sim_status`; virtual HID and mode operations; `sim_release_inputs`; then `sim_stop` or `sim_cancel`. MCP tool discovery lists schemas. CLI shell forms include `sim start`, `sim status --session ID`, `sim hid --session ID --port 0 --file input.json`, `sim mode --session ID --mode teleop --enabled`, and `sim release --session ID --port 0`. Per-command JSON can be provided with `--file`; files must be below approved artifact/workspace roots and at most 64 KiB. HID holds are bounded (40 ms–5 s; default 1 s); mode enablement and HID state are leases, not persistent settings. The `key` operation maps a small fixed token set to a virtual joystick button; it does not send OS keyboard events.

Scenario JSON is an object with:

- `name`: nonempty scenario name up to 80 characters.
- `duration_s`: 0.1–120 seconds.
- `inputs`: up to 512 ordered events strictly before the end. `kind` is `mode`, `hid` or `release`; event time is `at_s`. HID port numbers are 0–5; axis/button/POV maps use numeric string indices and strict values.
- `observe`: 1–32 unique exact NT topic names; wildcard syntax is forbidden.
- `assertions`: up to 32 declarative assertions, each with a named positive-width `window_s` contained within the scenario.

Supported assertion types are `input_zero_after`, `range`, `transition`, `dwell`, `tracking`, `overshoot`, `settle`, `drop_free`, and `command_lifecycle`. Assertion parameters are validated by `wpilib_agent/assertions.py`; select literal dotted JSON field paths only. Coverage gaps, missing topic data, possible upstream loss, invalid clock mapping, timing gaps and unverified log reconciliation may make a result inconclusive. No assertions constitute proof of physical behavior. `tests/fixtures/agent_robot/forward-release.json` is a synthetic example.

### NetworkTables, captures, and WPILOG

MCP exposes `nt_connect`, `nt_disconnect`, `nt_list`, `nt_get`, `nt_watch`, and `nt_query`. Remote observation is available only if `--read-only-nt IP:PORT` was supplied when starting the host; simulator observation is limited to the owned local simulator. Reads subscribe to announced values and do not publish or write. Captures are bounded in duration, sample count, rate, per-value size and total artifact size. Host monotonic receive timestamps are not robot-cycle timestamps. A full native queue drain can only indicate possible loss; upstream loss is not necessarily measurable.

`log inspect` inventories or pages supported values from `.wpilog` evidence. A path must be within approved roots unless individually added with `--allow-log`. `log compare` requires explicit left/right paths and explicit paired key/unit/tolerance definitions. It reports clock/provenance limitations and does not claim a new physics result. Use AdvantageScope to review produced logs and event markers; visual review is a human acceptance activity, not automatic validation.

### Jobs and artifacts

CLI forms include `job status --job JOB_ID`, `job cancel --job JOB_ID`, `artifact list --run RUN_ID [--project PATH] [--offset N] [--limit N]`, and `artifact purge --project PATH`. Artifacts are stored separately in the platform user data directory, grouped by workspace fingerprint. Runs include a manifest, registered files, state, partial/error status and relevant provenance. Purge removes terminal runs for the selected workspace; it does not delete evidence cache data. Tool installation removal does not delete user data.

## Error and outcome handling

The CLI returns nonzero status for errors; MCP returns a structured result with `ok` and typed error code/message/details. Read error details and the run manifest rather than treating process exit as the whole result. A successful Gradle process can still report incomplete test report parsing; a capture can be partial; a simulator can fail clean shutdown. These are represented explicitly.

## Source-backed contracts

Exact MCP tool names, Pydantic models and bounds are defined by `wpilib_agent/service.py` and dynamically published by `mcp_server.py`. Command parsing is in `wpilib_agent/cli.py`; behavioral contracts are implemented in the corresponding module and covered selectively by `tests/`. Use the installed command's help/schema as the authority when this guide becomes stale.
