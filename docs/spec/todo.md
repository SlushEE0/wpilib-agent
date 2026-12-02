# Todo and remaining acceptance gaps

This is a forward-looking status list, not a list of capabilities that are already present. Priorities reflect the repository's stated release order: finish WPILib Agent before starting the separate OptixSim project. Do not represent an item as done based solely on fixture coverage or a CI definition.

## Release-blocking team acceptance

- [ ] Confirm that the configured GitHub `origin` is team-owned and private, establish the project license/access policy and release/tag process, and verify independent install instructions. The root README currently describes Git installation as a template; no published release is asserted.
- [ ] Perform a reproducible clean install from the intended private Git tag as a separate team member, including credential-helper/SSH access, Python 3.12 and `runtime` extra setup. Verify package resources ship in the wheel/sdist.
- [ ] Run the current automated Python/native/CI checks on supported environments and retain actual run results. Current CI workflow lists Ubuntu 24.04 x64, macOS 14 arm64 and Windows 2022 x64; checked-in configuration does not prove successful runs.
- [ ] Verify real supported-platform native dependencies, desktop JDK 17, GradleRIO 2026.2.1, AdvantageKit 26.0.1, compatible JNI and cleanup on each claimed platform. Document exceptions and remove unsupported claims rather than infer support from a synthetic fixture.
- [ ] Complete end-to-end human acceptance using the approved robot project in an isolated desktop environment; review logs, timestamps and experiment markers in AdvantageScope 26.0.0. No physical robot control is part of this acceptance.
- [ ] Review security/trust boundaries and operating procedure with the team: trusted Gradle code only, no physical robot network during simulation, explicit execution opt-in, read-only remote NT configuration and evidence retention/purge expectations.

## Product and documentation follow-through

- [ ] Keep this spec, command examples and root README onboarding synchronized with `OPERATIONS`, CLI parser and integration protocol as they evolve. Do not promise commands or platform support before implementation and verification.
- [ ] Record a current release evidence matrix (code revision, Python/JDK/platform/architecture, dependency versions, test results, human review, unresolved gaps) for any candidate release. Do not substitute historical `evals/VERIFIED.md` results for current acceptance.
- [ ] Add/retain representative examples for all public scenario assertion types and document their coverage, units, tolerance, clock and missing-data semantics. The code supports nine types; current tree includes a narrow synthetic forward-and-release scenario.
- [ ] Decide the team-approved process for reviewing/changing the Java bridge hooks, reference patch, pinned versions and `integration.json`; keep the machine-readable protocol and human-facing safety text in sync.
- [ ] Ensure artifact/evidence cache locations, backup expectations, retention and purge procedures are clear for team members; distinguish artifact purge from evidence-cache removal and tool uninstall.

## Known limits to preserve unless requirements change

- [ ] No real Driver Station, robot deployment, actuation or arbitrary writable NetworkTables. Do not implement any as a release gap.
- [ ] The Gradle project remains trusted host code, not sandboxed. Do not imply execution flags, owned subprocesses or task allowlists make an untrusted repository safe.
- [ ] NT update loss and time alignment remain partially unobservable. Preserve possible-loss, stale, missing, uncertainty and inconclusive statuses; never convert unknowns into success.
- [ ] Replay remains recorded-input software rerun rather than fresh physics. Preserve source logs and require explicit signal pairing/provenance for comparisons.
- [ ] OptixSim is a separate future Java project and must not begin before WPILib Agent is completed, independently installable, documented and accepted.
