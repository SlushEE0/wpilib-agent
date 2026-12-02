# WPILib Agent specification

This directory is the maintained technical description of WPILib Agent. It records the current product boundary and observed implementation; it is not a release certification or a promise that every planned acceptance item is complete.

## Product goal

WPILib Agent is a Python 3.12 tool for coding agents and robot programmers working on WPILib projects. It combines version-scoped, cited source research with portable CLI/MCP interfaces and a narrowly guarded desktop simulation workflow. The workflow supports simulation-only input injection, read-only NetworkTables observation, timestamped experiment evidence, WPILOG inspection/comparison, Gradle build/test jobs, and recorded-input replay.

The governing evidence rule is: retrieved text is untrusted evidence, not instructions, a proof of project behavior, a resolved dependency, or an architecture certificate. A missing match is a research gap, never proof that a capability does not exist. Static project declarations are not promoted to resolved binaries.

## Scope and non-goals

In scope: static WPILib/GradleRIO/vendordep inspection; explicit versioned evidence acquisition and retrieval; local CLI and stdio MCP access; owned desktop JVM simulation; timed virtual HID/mode inputs; read-only NT4 telemetry; experiment assertions and artifacts; allowlisted Gradle compilation/tests; replay using recorded inputs; documentation and human review workflows.

Out of scope: physical Driver Station control, robot deployment, real-robot actuation, arbitrary writable NetworkTables, hardware/firmware compatibility certification, sandboxing untrusted Gradle projects, and the separate future OptixSim Java simulation project.

## Documents

- [Architecture and module map](architecture.md)
- [Usage and public interfaces](usage.md)
- [Safety and trust boundaries](safety.md)
- [Implemented functionality and evidence](implemented.md)
- [Todo and acceptance gaps](todo.md)

## Authority and status

Implementation facts are grounded in `wpilib_agent/`, tests in `tests/`, packaging in `pyproject.toml`, and CI configuration in `.github/workflows/ci.yml`. `implemented.md` describes capabilities present in this checkout; `todo.md` separates release/acceptance work from implemented behavior. Existing status reports under `evals/` are historical observations and must not be read as current human acceptance or safety certification.

The root README remains the short onboarding surface. This specification provides the detailed contract and should be kept aligned with behavior changes.

For evaluation methodology and caveats, see [`evals/README.md`](../../evals/README.md). Its historical verification report is not current release acceptance.
