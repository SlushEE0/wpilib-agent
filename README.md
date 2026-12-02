# WPILib Agent

WPILib Agent combines version-scoped WPILib/vendor evidence with an independent Python CLI and standard stdio MCP server. It can prepare and supervise an explicitly authorized, guarded desktop simulation, observe published NT4 values, run timed experiments, inspect AdvantageKit WPILOG files and replay recorded inputs. Retrieved material is untrusted evidence, not instructions or an architecture certificate.

**Safety:** simulated inputs are limited to the owned, guarded desktop JVM. There is no physical Driver Station control, deployment, hardware actuation or writable robot NetworkTables operation. The selected Gradle project is trusted code, not a sandbox; its wrapper, plugins and tests can execute arbitrary host code. Do not authorize untrusted projects or connect the machine to a physical robot while performing simulation tests.

## Install

Python 3.12 and `uv` are required. Desktop simulation additionally needs a desktop JDK 17, GradleRIO/WPILib 2026.2.1, AdvantageKit 26.0.1 and platform-compatible JNI. From a checkout:

```sh
uv sync --locked --extra runtime
uv run wpilib-agent doctor --project /absolute/path/to/robot
uv run wpilib-agent inspect --project /absolute/path/to/robot
```

The intended tagged Git installation, once Team Optix supplies its repository and publication rights, is:

```sh
uvx --python 3.12 --from 'wpilib-agent[runtime] @ git+ssh://git@github.com/OWNER/REPO.git@v0.3.0' wpilib-agent doctor --project /absolute/path/to/robot
# Or replace git+ssh://git@github.com/ with git+https://github.com/.
```

Private Git access uses your existing SSH agent or HTTPS credential helper, never tokens in configuration. `uv tool install --python 3.12 'wpilib-agent[runtime] @ git+ssh://git@github.com/OWNER/REPO.git@v0.3.0'` installs the command; `uv tool uninstall wpilib-agent` removes that tool. The team origin, license and tagged release have not been established; these commands are a release template, not a claim that a remote release exists. Use the release's `release-constraints.txt` with `uvx --constraints` to constrain dependencies to the lock. `uvx` caches the environment; uninstalling a tool does not delete evidence or artifacts.
For a changing local checkout, `uvx --from file://...` can reuse a cached build despite source edits. Use `--no-cache` for a clean verification; tagged Git releases must use a new tag rather than relying on an existing cache entry.


Configure any compatible MCP host with a stdio command such as:

```json
{"command":"uvx","args":["--python","3.12","--from","wpilib-agent[runtime] @ git+ssh://git@github.com/OWNER/REPO.git@v0.3.0","wpilib-agent","mcp","--project","/absolute/path/to/robot","--allow-execution"]}
```

Omit `--allow-execution` for read-only use. Execution is disabled unless the human sets this flag at host startup; an MCP request cannot grant it. Standard MCP does not automatically inject project context. Close the host to stop its owned jobs. `wpilib-agent shell --project PATH --allow-execution` is a foreground alternative: enter a JSON argv array per line, such as `["sim","start"]`; job/session identifiers are local to that host process. Standalone `sim start` is deliberately refused. A standalone finite experiment owns its entire lifecycle:

```sh
uv run --extra runtime wpilib-agent sim experiment --project tests/fixtures/agent_robot --allow-execution --file tests/fixtures/agent_robot/forward-release.json
```

Install the reviewed integration in a team-approved robot branch using `wpilib_agent/integration/optix2026/template-hooks.patch` and `AgentSimBridge.java`; do not auto-patch a working robot project. The bridge is desktop-only, authenticates an owned loopback connection, starts disabled and releases/terminates on failure. Never enable the stock HALSim WebSocket, GUI or Driver Station extension as a control fallback. Unsupported or unguarded projects fail closed. The bundled fixture is synthetic, not an assertion about team robot physics.

## Evidence and research

Inspection is static; declared versions are not resolved binaries. Acquisition is explicit and does not run during ordinary research:

```sh
uv run wpilib-agent sync-wpilib --version 2026.2.1
uv run wpilib-agent vendor-research /absolute/path/to/robot ChoreoLib
uv run wpilib-agent vendor-artifact /absolute/path/to/robot ChoreoLib --classifier sources --approve-origin https://frcmaven.wpi.edu
uv run wpilib-agent research --project /absolute/path/to/robot 'How can authored trajectory events trigger actions?' --library ChoreoLib
uv run wpilib-agent inventory
uv run wpilib-agent read DOCUMENT_ID --start 1 --end 80
```

Use `--version`, `--language`, and `--path` to narrow research. Unknown or conflicting declarations cannot establish an exact API version. Missing evidence is a gap, not proof that a capability is absent. Citations include source identity, digest, line basis and applicability; numeric document IDs are local to one cache. Lexical retrieval is available offline without model downloads; the optional `semantic` extra and `build-embeddings` are explicit local model acquisition. Override the evidence cache with `--cache` or `WPILIB_AGENT_CACHE`. Existing legacy cache data is preserved. Artifact runs are stored separately in the platform user data directory; `artifact purge --project PATH` removes terminal owned runs, not the evidence cache.

## Observe and review

MCP exposes `sim_start`, `sim_set_mode`, `sim_set_hid`, `sim_release_inputs`, `sim_experiment`, `nt_list`, `nt_get`, `nt_watch`, `nt_query`, `log_inspect`, `log_compare`, `build_run`, `test_run`, `replay_run`, job status/cancel and artifact inventory. Discover exact input schemas with MCP tool discovery. CLI counterparts use `sim`, `nt`, `log`, `build`, `test`, and `replay` subcommands. Foreground hosts return job identifiers; finite standalone jobs wait for completion.

Remote NT observation, when needed, is separately configured by the human at host launch with `--read-only-nt IP:PORT`; its connection capability never becomes a simulation-control handle. No arbitrary NT write/publish operation exists. Observation can miss updates: output distinguishes known filtering, possible upstream loss, stale values and missing data. Timing uses robot-cycle/host brackets with estimated uncertainty; gaps and unaligned clocks yield inconclusive results, not passes.

Open the returned `.wpilog` in AdvantageScope 26.0.0 via **File → Open Log(s)**. Use Joysticks, graphs of setpoint and measurement, a table of `WPILibAgent` event markers and Console on the same timeline. For live review use NT4 (AdvantageKit) connected to the owned simulator. Replay reruns software on recorded inputs and is not fresh physics. Compare only explicitly paired signals with verified replay provenance; preserve original logs.

## Verification and portability

```sh
uv run --locked python -m unittest discover -s tests -v
JAVA_HOME=/path/to/jdk17 WPILIB_AGENT_NATIVE_TESTS=1 uv run --locked --extra runtime python -m unittest discover -s tests -p 'test_native_sim.py' -v
```

The initial target matrix is Python 3.12/JDK 17 on macOS 13+ arm64, Windows 11 x64 and Ubuntu 24.04 x64 (native Linux wheels require glibc 2.35 or later). Platform support and vendor JNI are empirical; inspect `doctor` and reproduce native checks on each machine. Team template integration, independent teammate bootstrap, private Git authentication, AdvantageScope visual review and human acceptance are release gates, not implied by fixture success. Historical reports in `evals/VERIFIED.md` predate MCP/native verification. See `evals/README.md` for paired host evaluation. Complete team acceptance before starting the separate OptixSim project.
