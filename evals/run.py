#!/usr/bin/env python3
"""Prepare identical agent fixtures and import human-run host evidence; scoring requires review."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]

LIMITATIONS = [
    "Public cases are diagnostic, not a blinded or statistically representative study.",
    "Fixtures declare dependencies only; they are not complete robot builds or authoritative templates.",
    "Choreo presence does not establish drivetrain integration, hardware, or authored trajectory files.",
    "Each run uses the same prepared task, host, model settings and ordinary tools; only the MCP arm is configured with WPILib Agent.",
    "The host and model settings are recorded, not controlled or authenticated by this runner.",
    "Host instructions, authentication, network access and shell tools remain available; tool allowlists are not a sandbox.",
    "Imported tool calls are observations, never an automatic architecture, evidence-quality or semantic-success score.",
    "Historical OMP/skill-loader runs are not comparable to this host-neutral protocol.",
    "The Java harness tests finite numeric boundaries only, not hardware or general robot behavior.",
]
CHOREO = {
    "name": "ChoreoLib", "version": "2026.0.2", "frcYear": "2026",
    "uuid": "b5e23f0a-dac9-4ad2-8dd6-02767c520aca",
    "mavenUrls": ["https://frcmaven.wpi.edu/artifactory/sleipnirgroup-mvn-release/"],
    "jsonUrl": "https://choreo.autos/lib/ChoreoLib2026.json",
    "javaDependencies": [{"groupId": "choreo", "artifactId": "ChoreoLib-java", "version": "2026.0.2"}],
}
UNKNOWN = {
    "name": "UnfamiliarMotion", "version": "1.4.0", "frcYear": "2026",
    "uuid": "unfamiliar-evaluation-only", "mavenUrls": ["https://example.invalid/maven/"],
    "javaDependencies": [{"groupId": "org.example", "artifactId": "motion-java", "version": "1.4.0"}],
}


def load_cases():
    return json.loads((ROOT / "evals/cases.json").read_text())


def prepare(case, output):
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Preparation output must be a new or empty directory")
    with tempfile.TemporaryDirectory(prefix="wpilib-agent-eval-") as temp:
        project = Path(temp)
        (project / "build.gradle").write_text(
            "plugins { id 'java'; id 'edu.wpi.first.GradleRIO' version '2026.2.1' }\n"
            "java { sourceCompatibility = JavaVersion.VERSION_17 }\n")
        for name in case["vendors"]:
            folder = project / "vendordeps"
            folder.mkdir(exist_ok=True)
            (folder / (name + ".json")).write_text(
                json.dumps({"choreo": CHOREO, "unknown": UNKNOWN}[name], indent=2))
        for name, content in case["files"].items():
            path = project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        inventory = file_inventory(project)
        shutil.copytree(project, output / "project", symlinks=True)
    metadata = {
        "schema_version": 1, "case": case["id"], "arm": None, "model": None,
        "prompt": case["request"], "rubric": case["rubric"],
        "fixture_inventory": inventory, "limitations": LIMITATIONS,
        "rubric_scored": False, "automatic_behavior_score": None,
    }
    write_json(output / "fixture.json", metadata)
    (output / "prompt.txt").write_text(case["request"])
    return metadata


def file_inventory(project):
    result = {}
    for path in sorted(project.rglob("*")):
        name = path.relative_to(project).as_posix()
        if path.is_symlink():
            result[name] = {"symlink": os.readlink(path)}
        elif path.is_file():
            data = path.read_bytes()
            result[name] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    return result


def file_changes(before, after):
    return [{"path": name, "change": "added" if name not in before else "removed" if name not in after else "modified",
             "before": before.get(name), "after": after.get(name)}
            for name in sorted(set(before) | set(after)) if before.get(name) != after.get(name)]


def parse_transcript(text):
    """Import common JSONL host events without interpreting untrusted tool output."""
    answers, identities, research_events, invalid, assistant_errors = [], [], [], [], []
    assistant_messages = 0
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            invalid.append(number)
            continue
        if not isinstance(event, dict):
            invalid.append(number)
            continue
        message = event.get("message") or {}
        if not isinstance(message, dict):
            message = {}
        if event.get("type") == "message_end" and message.get("role") == "assistant":
            assistant_messages += 1
            content = message.get("content", [])
            if isinstance(content, str):
                answers.append(content)
            elif isinstance(content, list):
                answers.extend(item["text"] for item in content if isinstance(item, dict)
                               and item.get("type") == "text" and isinstance(item.get("text"), str))
            identity = {key: message[key] for key in ("provider", "model", "stopReason", "errorMessage") if message.get(key)}
            if identity.get("model") and identity not in identities:
                identities.append(identity)
            if message.get("stopReason") in ("error", "aborted") or message.get("errorMessage"):
                assistant_errors.append({"transcript_line": number, "stop_reason": message.get("stopReason"),
                                         "error": message.get("errorMessage")})
        content = message.get("content", [])
        tool_calls = ([item for item in content if isinstance(item, dict) and item.get("type") == "toolCall"]
                      if isinstance(content, list) else [])
        tool_name = event.get("toolName", event.get("tool_name", message.get("toolName")))
        if tool_name or tool_calls:
            research_events.append({"transcript_line": number, "event": event})
    return {"answer": "\n\n".join(answers), "observed_models": identities,
            "tool_events": research_events, "invalid_json_lines": invalid,
            "assistant_message_count": assistant_messages, "assistant_errors": assistant_errors}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def record(args, case):
    run = args.run.expanduser().resolve()
    fixture_path = run / "fixture.json"
    if not fixture_path.is_file():
        raise ValueError("Run must contain fixture.json produced by prepare")
    fixture = json.loads(fixture_path.read_text())
    if fixture["case"] != case["id"]:
        raise ValueError("Run fixture belongs to a different case")
    if fixture["arm"] is not None or (run / "result.json").exists():
        raise ValueError("Run already has imported evidence; prepare a fresh run for another arm")
    transcript_path = args.transcript.expanduser().resolve()
    answer_path = args.answer.expanduser().resolve()
    transcript = transcript_path.read_text()
    answer = answer_path.read_text()
    (run / "transcript.jsonl").write_text(transcript)
    (run / "answer.md").write_text(answer)
    parsed = parse_transcript(transcript)
    if parsed["answer"] != answer.rstrip("\n"):
        parsed["answer_import_mismatch"] = True
    metadata = dict(fixture)
    metadata.update(arm=args.arm, model=args.model, imported_at=datetime.now(timezone.utc).isoformat(),
                    transcript_path=str(transcript_path), answer_path=str(answer_path))
    metadata.update(parsed)
    project = run / "project"
    metadata["file_changes"] = file_changes(fixture["fixture_inventory"], file_inventory(project))
    shutil.copytree(project, run / "project-after", symlinks=True)
    if case.get("implementation"):
        from java_check import verify
        try:
            metadata["behavior"] = verify(project, run, args.java_home, args.wpimath_jar)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            metadata["behavior"] = {"passed": False, "status": "not established", "error": str(error)}
        metadata["automatic_behavior_score"] = metadata["behavior"]["passed"]
    metadata["execution_succeeded"] = None
    metadata["capture_error"] = None
    if metadata["invalid_json_lines"] or not metadata["assistant_message_count"]:
        metadata["capture_error"] = "Incomplete or unsupported host transcript; import raw evidence without a semantic score"
    if metadata["assistant_errors"]:
        metadata["capture_error"] = "Assistant/provider error is present in the imported transcript"
    if metadata.get("answer_import_mismatch"):
        metadata["capture_error"] = "Supplied answer differs from completed assistant text in transcript"
    metadata["rubric_scored"] = False
    metadata["runner_returncode"] = 0
    write_json(run / "result.json", metadata)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    listed = commands.add_parser("list", help="List public cases and review rubrics")
    listed.set_defaults(handler="list")
    prepare_parser = commands.add_parser("prepare", help="Create identical clean fixtures for a human-run agent")
    prepare_parser.add_argument("--case", required=True)
    prepare_parser.add_argument("--out", type=Path, required=True)
    record_parser = commands.add_parser("record", help="Import host transcript, answer and changes without running a model")
    record_parser.add_argument("--run", type=Path, required=True)
    record_parser.add_argument("--arm", required=True, choices=["baseline", "mcp"])
    record_parser.add_argument("--transcript", type=Path, required=True)
    record_parser.add_argument("--answer", type=Path, required=True)
    record_parser.add_argument("--model", required=True)
    record_parser.add_argument("--java-home", type=Path)
    record_parser.add_argument("--wpimath-jar", type=Path, help="Pre-provisioned official WPILib 2026.2.1 JAR; no download occurs")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.error("Choose list, prepare or record")
    if args.command == "list":
        print(json.dumps([{"id": case["id"], "rubric": case["rubric"]} for case in load_cases()], indent=2))
        return 0
    cases = load_cases()
    case = next((case for case in cases if getattr(args, "case", None) == case["id"]), None)
    if args.command == "prepare" and case is None:
        parser.error("Unknown case; use list")
    if args.command == "record":
        try:
            fixture_path = args.run.expanduser().resolve() / "fixture.json"
            case_id = json.loads(fixture_path.read_text())["case"]
        except (OSError, ValueError, KeyError) as error:
            parser.error("--run must name a prepared run directory: " + str(error))
        case = next((case for case in cases if case["id"] == case_id), None)
        if case is None:
            parser.error("Prepared run names an unknown case")
    try:
        if args.command == "prepare":
            output = args.out.expanduser().resolve()
            prepare(case, output)
            print(output)
            return 0
        return record(args, case)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())