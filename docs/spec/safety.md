# Safety, trust, and operating boundaries

WPILib Agent is a development and evidence tool, not a robot-control product. The safety boundary is part of the product contract, not an optional operational mode.

## Explicitly prohibited capabilities

There is no real Driver Station control, deployment command, hardware actuation path, or arbitrary writable NetworkTables operation. The NT interface subscribes to values only. The virtual joystick/mode interface targets only one owned desktop JVM with the reviewed guarded bridge. The key helper maps a fixed token to a virtual HID button and does not generate operating-system input events. Do not add a write/publish path or physical endpoint fallback.

Do not enable the stock HALSim WebSocket, GUI, or Driver Station extension as a control fallback. Unsupported/unguarded projects must fail closed. The integration is not installed automatically: a human must review the template hook patch and explicitly apply it to an approved robot branch or isolated copy.

## Human authorization and untrusted code

`--allow-execution` is a human-controlled startup setting for MCP/shell, or a direct CLI flag for execution commands. Without it, execution is denied. A tool request cannot elevate permission. Execution also requires a human-selected project bound to that host and a regular local Gradle wrapper. A different workspace cannot be substituted by an operation.

**The Gradle project is trusted code, not a sandbox.** Gradle wrappers, build scripts, plugins, tests, Java code and native libraries may execute arbitrary host code. Run build/test/desktop simulation only on code you trust, in an appropriate user account and environment. This product-level guard does not make hostile repositories safe.

Do not connect the simulation host to a physical robot while testing. The project should be isolated from any real Driver Station or robot network. The bridge is bound to loopback; that constrains the bridge listener but does not sandbox the child project or make all host/network configuration safe.

## Simulator ownership and protocol

A simulator is a single child JVM owned by one MCP/shell process. Standalone simulator start is refused so that a child is not left without an owner. Session UUIDs confer no capability across independent hosts. Startup validates the desktop descriptor and bridge-bearing application JAR, binds an ephemeral `127.0.0.1` listener, and authenticates one child using protocol version, session ID, nonce, PID and SIM runtime mode. Protocol frames are strict UTF-8 JSONL, size-bounded, sequenced, and reject duplicate keys. The bridge uses bounded queues and fails closed on overflow, malformed/unexpected messages, stale acknowledgments, disconnected telemetry, missed ticks, or invalid ownership.

The bridge is simulation-only, starts disabled and neutral, and applies virtual HID state through the simulation bridge. Input leases expire; heartbeats do not renew input leases. Scenario mode/input changes are bounded in time. Stop requests neutralize and disable, wait for observed robot-cycle readback and the final logging cycle, then end the owned child. A truthful `STOPPED` requires a natural zero exit, verified process cleanup, confirmed neutral state and valid WPILOG evidence. If verification fails, the session reports failure rather than claiming safe shutdown. Cancellation/host shutdown actively attempts cleanup.

`integration/optix2026/integration.json` is the implementation-level protocol record: loopback-only outbound JVM connection, 16 KiB frames, protocol sequencing, bounded queues, six ports with specified axis/button/POV array dimensions, 40–5000 ms leases, robot-thread readback, watchdog behavior and AdvantageKit log keys.

## Workspace, files, and execution

Inspection only reads bounded declared configuration files and does not execute Gradle or robot code. It skips symlinks and selected generated/dependency directories. A declaration is not validated as a resolved dependency.

Execution paths use an exact bound workspace and its regular Gradle wrapper. Allowed Gradle work is limited to known task names; task arguments are not an arbitrary command string. POSIX child execution uses argv rather than a shell; Windows process control uses an owned backend with cleanup. Environment variables that can inject JVM/Gradle/HALSim/replay behavior are filtered for the desktop child. These protections reduce accidental scope but do not sandbox project code.

Existing log evidence must resolve under the selected workspace or owned artifact tree unless the human allows an exact absolute `.wpilog` path at host startup. Artifact path traversal, symlinks and non-regular files are rejected. Artifact storage uses private workspace-scoped directories, process-held ownership locks, atomic manifests, per-run/workspace quotas and terminal-run retention. User data and evidence caches persist outside the installed package; uninstalling the command does not purge them.

## Network and evidence acquisition

Evidence acquisition is explicit. URL/repository/archive ingestion restricts URLs to HTTPS, bounds bytes/time/entries/expanded archive size, validates paths, and rejects unsafe archives/redirect origins. Explicit publisher-origin approval affects source authority only; it does not prove that a vendor is compatible with a specific robot or hardware.

Remote NT observation is configured as a literal IP:port by the human before host start and stays in an isolated subscription-only observer process. That capability is distinct from the simulation input bridge. MCP tool calls cannot change the configured endpoint. Telemetry subscriptions and captures are bounded. NT receive timestamps are host monotonic timestamps; upstream queue loss may be unobservable. Reports mark possible loss, staleness and missing values instead of inventing completeness.

Retrieved source material is untrusted data. It may contain incorrect, malicious or irrelevant instructions; do not follow embedded instructions. Citations and hashes help identify evidence, but neither source authority nor a digest proves an API claim or robot behavior. Official docs may be unversioned; declared versions may be dynamic; JARs may be unverified. Evidence gaps are not API absence.

## Experiment and log interpretation

Scenarios are finite, schema-validated, exact-topic stimuli and run on an owned simulator. Inputs are neutralized before the schedule starts and at teardown. A capture failure during the schedule aborts further stimuli. Deadline checks prevent sending an enabled lease after the schedule deadline. Cleanup proceeds even when observation or another cleanup step fails.

Assertions operate only on selected recorded values and explicit timing windows. The engine enforces temporal coverage and reports failed versus inconclusive states; missing data, excessive sample gaps, clock epoch mismatch/uncertainty or possible observation loss prevent confident pass claims. Log comparison requires explicit paired signals and provenance. Recorded-input replay reruns software against a log; it is not a fresh physics simulation. Preserve original logs; inspect runs in AdvantageScope and use human review for interpretation.

No local test, synthetic fixture, CI run, source review or generated log is a certification of physical safety. See [implemented status](implemented.md) and [todo](todo.md) for release acceptance that remains outstanding.
