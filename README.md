# WPILib Agent

WPILib Agent combines version-scoped WPILib/vendor evidence with an independent Python CLI and standard stdio MCP server. It can prepare and supervise an explicitly authorized, guarded desktop simulation, observe published NT4 values, run timed experiments, inspect AdvantageKit WPILOG files and replay recorded inputs. Retrieved material is untrusted evidence, not instructions or an architecture certificate.

**Safety:** simulated inputs are limited to the owned, guarded desktop JVM. There is no physical Driver Station control, deployment, hardware actuation or writable robot NetworkTables operation. The selected Gradle project is trusted code, not a sandbox; its wrapper, plugins and tests can execute arbitrary host code. Do not authorize untrusted projects or connect the machine to a physical robot while performing simulation tests.

## Install

### Linux x64: one install command, then one verification command

Supported natively on Linux x86_64 with glibc 2.39 or later, Bash, Git, curl, tar, sha256sum, flock, and HTTPS access to the private repositories through your existing Git credentials. No administrator access, global `PATH` or shell-profile changes, or WPILib IDE installation are needed, and no token belongs in a URL, script, or output.

A fresh install is one command block, after which the checkout is `$HOME/wpilib-agent`:

```sh
git clone --branch base-features --single-branch https://github.com/SlushEE0/wpilib-agent.git "$HOME/wpilib-agent" && bash "$HOME/wpilib-agent/scripts/setup-linux.sh"
CHECKOUT="$HOME/wpilib-agent"
```

For an existing checkout, run only its setup script; it never overwrites a checkout or silently switches its branch:

```sh
CHECKOUT=/absolute/path/to/checkout
bash "$CHECKOUT/scripts/setup-linux.sh"
```

`scripts/setup-linux.sh` reuses a working Linux x64 JDK 25 from `JAVA_HOME` or the user-local cached tool directory under `${XDG_DATA_HOME:-$HOME/.local/share}/wpilib-agent/tools`, reuses a working `uv` (`>= 0.13.10`) or caches one there, verifies managed downloads by SHA-256 before extraction, checks the staged executables, then runs `uv sync --locked --python 3.12 --extra runtime2027` and records the selected JDK in the ignored `.venv/wpilib-agent-java-home`. Re-running is safe: valid cached tools are reused, an invalid cached binary fails with its exact path and repair instruction, and a concurrent setup is refused with a lock. Setup installs the Agent only and prints the absolute launcher and verification commands for the checkout it ran from; use those printed commands, or the `CHECKOUT` path set above, throughout.

Use the foreground launcher for the Linux CLI and for MCP. It reads the recorded JDK path as data, exports `JAVA_HOME` and the JDK `bin` directory for child processes, emits no wrapper output, and preserves the command's stdout and exit status:

```sh
bash "$CHECKOUT/scripts/agent-linux.sh" doctor --project /absolute/path/to/robot
bash "$CHECKOUT/scripts/agent-linux.sh" inspect --project /absolute/path/to/robot
```

The resolved 2027 native dependency set is also exported as `release-constraints-2027.txt` in the checkout for deterministic re-installation; `release-constraints.txt` remains the 2026 set.

Then run the Team template workflow as a separate foreground command (see [Verification and portability](#verification-and-portability)):

```sh
bash "$CHECKOUT/scripts/verify-template.sh"
```

The verification command clones the pinned Team Optix template into a fresh scratch directory, applies the packaged integration only there, and retains the checkout, CLI JSON, diagnostics, and logs for review. A successful run proves only that template workflow. MCP-owned sessions, occupied-port and host-loss checks, and the owner's AdvantageScope review remain separate gates. It does not install anything, push to the Team repository, or add a network listener beyond authenticated Git/Gradle fetches and the simulator's own loopback transport. Review the produced WPILOG files in AdvantageScope 27; the agent never installs or launches the viewer.

### Other platforms and release template

Python 3.12 and `uv` are required. Desktop simulation additionally needs a desktop JDK (17 for WPILib 2026, 25 for the 2027 alpha) with matching GradleRIO/WPILib and AdvantageKit versions and platform-compatible JNI. From a checkout:

```sh
uv sync --locked --extra runtime
uv run wpilib-agent doctor --project /absolute/path/to/robot
uv run wpilib-agent inspect --project /absolute/path/to/robot
```

The `runtime` extra pins the WPILib 2026.2.1 native bindings and `runtime2027` pins the 2027.0.0 alpha bindings. The two extras are mutually exclusive because their native libraries cannot share one environment, so use separate virtual environments for them.

The intended tagged Git installation, once Team Optix supplies its repository and publication rights, is:

```sh
uvx --python 3.12 --from 'wpilib-agent[runtime] @ git+ssh://git@github.com/OWNER/REPO.git@v0.3.0' wpilib-agent doctor --project /absolute/path/to/robot
# Or replace git+ssh://git@github.com/ with git+https://github.com/.
```
For a deterministic install, first obtain `release-constraints.txt` from the same trusted release tag, then include its local path:

```sh
uvx --python 3.12 --constraints /absolute/path/to/release-constraints.txt --from 'wpilib-agent[runtime] @ git+ssh://git@github.com/OWNER/REPO.git@v0.3.0' wpilib-agent doctor --project /absolute/path/to/robot
```


Private Git access uses your existing SSH agent or HTTPS credential helper, never tokens in configuration. `uv tool install --python 3.12 'wpilib-agent[runtime] @ git+ssh://git@github.com/OWNER/REPO.git@v0.3.0'` installs the command; `uv tool uninstall wpilib-agent` removes that tool. The team origin, license and tagged release have not been established; these commands are a release template, not a claim that a remote release exists. Use the release's `release-constraints.txt` with `uvx --constraints` to constrain dependencies to the lock. `uvx` caches the environment; uninstalling a tool does not delete evidence or artifacts.
For a changing local checkout, `uvx --from file://...` can reuse a cached build despite source edits. Use `--no-cache` for a clean verification; tagged Git releases must use a new tag rather than relying on an existing cache entry.


On Linux, configure any compatible MCP host with a stdio command using the launcher from setup. Use the absolute checkout path printed by setup; MCP hosts do not expand shell variables in `args`:

```json
{"command":"bash","args":["/absolute/path/to/checkout/scripts/agent-linux.sh","mcp","--project","/absolute/path/to/robot","--allow-execution"]}
```

For a non-Linux checkout install, use the console script in the environment synced with the matching extra:

```json
{"command":"/absolute/path/to/checkout/.venv/bin/wpilib-agent","args":["mcp","--project","/absolute/path/to/robot","--allow-execution"]}
```

Omit `--allow-execution` for read-only use. Execution is disabled unless the human sets this flag at host startup; an MCP request cannot grant it. Standard MCP does not automatically inject project context. Close the host to stop its owned jobs. `wpilib-agent shell --project PATH --allow-execution` is a foreground alternative: enter a JSON argv array per line, such as `["sim","start"]`; job/session identifiers are local to that host process. Standalone `sim start` is deliberately refused. A standalone finite experiment owns its entire lifecycle:

```sh
uv run --extra runtime wpilib-agent sim experiment --project tests/fixtures/agent_robot --allow-execution --file tests/fixtures/agent_robot/forward-release.json
```

Install the reviewed integration in a team-approved robot branch using the packaged `wpilib_agent/integration/optix2026/` or `wpilib_agent/integration/optix2027/` bridge, patch, and scenario files; do not auto-patch a working robot project. The bridge is desktop-only, authenticates an owned loopback connection, starts disabled, and releases or terminates on failure. Never enable the stock HALSim WebSocket, GUI, or Driver Station extension as a control fallback. Unsupported or unguarded projects fail closed. The bundled fixture is synthetic, not an assertion about team robot physics.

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

Remote NT observation, when needed, is separately configured by the human at host launch with `--read-only-nt IP:PORT`; its connection capability never becomes a simulation-control handle. No arbitrary NT write/publish operation exists. Observation can miss updates: output distinguishes known filtering, possible upstream loss, stale values and missing data. Timing uses robot-cycle/host brackets with estimated uncertainty; gaps and unaligned clocks yield inconclusive results, not passes. On the 2027 integration, assertions are judged on the recorded robot log: the bridge numbers every logged cycle, unchanged values hold between records, and any dropped cycle, early capture stop or conflicting live failure blocks a pass. The result names its `evidence_basis` and keeps the live NT verdict under `live_observation`. A held value is the last recorded output, not proof that robot code wrote it again.

Open the returned `.wpilog` in AdvantageScope 27 (use 26.0.x only for WPILib 2026 runs) via **File → Open Log(s)**. Use Joysticks, graphs of setpoint and measurement, a table of `WPILibAgent` event markers and Console on the same timeline. For live review use NT4 (AdvantageKit) connected to the owned simulator. Replay reruns software on recorded inputs and is not fresh physics. Compare only explicitly paired signals with verified replay provenance; preserve original logs.

## Verification and portability

```sh
uv run --locked python -m unittest discover -s tests -v
JAVA_HOME=/path/to/jdk17 WPILIB_AGENT_NATIVE_TESTS=1 uv run --locked --extra runtime python -m unittest discover -s tests -p 'test_native_sim.py' -v
```
On Linux x64, `bash scripts/verify-template.sh` clones the pinned Team Optix template into a fresh directory under `${XDG_DATA_HOME:-$HOME/.local/share}/wpilib-agent/verification`, applies the packaged integration only in that scratch clone, and runs the build, JUnit suites, owned simulation, drive experiment, and replay through `scripts/agent-linux.sh`. On success it prints the stage, the pinned source SHA, the verification directory, and the original and replay WPILOG paths; on failure it prints the stage, the CLI exit code, and the retained diagnostics. The scratch checkout and run data are kept for review. That success result covers only the template workflow: it does not exercise MCP-owned sessions, occupied-port and host-loss checks, or the owner's AdvantageScope review, which remain separate gates.
The target matrix is Python 3.12 with JDK 17 for WPILib 2026 on macOS 13+ arm64, Windows 11 x64, and Ubuntu 24.04 x64 (2026 native Linux wheels need glibc 2.35 or later), plus the Linux x64 JDK 25 path for the WPILib 2027 alpha (2027 wheels need glibc 2.39 or later). Platform support and vendor JNI are empirical; inspect `doctor` and reproduce native checks on each machine. The Linux template workflow is the engineering acceptance target, and the owner's AdvantageScope review of the produced logs is the human acceptance step. Windows execution, an independent teammate install, private Git authentication checks, and a cross-platform release matrix are not acceptance gates; private Git credentials are only a prerequisite for cloning the private repositories. Historical reports in `evals/VERIFIED.md` predate MCP/native verification. See `evals/README.md` for paired host evaluation. Complete team acceptance before starting the separate OptixSim project.
