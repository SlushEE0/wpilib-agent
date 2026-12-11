"""Fixed Gradle build/test jobs and guarded recorded-input replay.

Service supplies the trusted Workspace, JobRegistry and owned Run. User input
cannot select a Gradle task, JVM argument, executable or report destination.
Build/test work on any trusted project; replay alone needs desktop preparation.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import xml.etree.ElementTree as ET

from .desktop import build_environment, gradle, prepare, tracked, workspace_lock
from .logs import validate_log
from .workspace import OperationError

BUILD_TARGETS = frozenset({"compileJava", "classes"})
TEST_SUITES = frozenset({"test", "robotSmokeTest", "check"})
REPORT_ENV = "WPILIB_AGENT_TEST_REPORTS"
REPORT_INIT = Path(__file__).with_name("integration") / "agent-reports.gradle"
MAX_XML = 8 * 1024 * 1024
MAX_TEXT = 2 * 1024 * 1024
MAX_REPORTS = 256


def build(root, run, target: str = "classes", *, jobs=None):
    """Start a compileJava/classes job and return its host-local ID immediately."""
    if target not in BUILD_TARGETS:
        raise OperationError("INVALID_ARGUMENT", "Build target is not allowlisted", target=target)
    return _start(root, run, jobs, "build", target=target)


def test(root, run, suite: str = "test", *, jobs=None):
    """Start one fixed test/check/declared-smoke suite with fresh XML evidence."""
    if suite not in TEST_SUITES:
        raise OperationError("INVALID_ARGUMENT", "Test suite is not allowlisted", suite=suite)
    return _start(root, run, jobs, "test", suite=suite)


def replay(root, run, input_path, *, jobs=None):
    """Start a guarded replay; input must resolve below the owned workspace."""
    return _start(root, run, jobs, "replay", input_path=input_path)


def _start(root, run, jobs, kind, **argument):
    if jobs is None or not isinstance(root, (str, os.PathLike)):
        raise OperationError("INVALID_ARGUMENT", "Fixed Gradle jobs require trusted root, run and JobRegistry")
    job = jobs.start(kind, lambda _: _execute(kind, Path(root), run, argument))
    return {"job_id": job.id, "run_id": run.run_id}


async def _execute(kind, root, run, argument):
    cancelled = False
    try:
        result = await {"build": _build, "test": _test, "replay": _replay}[kind](root, run, **argument)
        state, error = ("completed", None) if result.get("ok") else ("failed", {
            "code": result.get("classification", "UNKNOWN_PROCESS_FAILURE"), "message": "Gradle job failed"})
    except asyncio.CancelledError:
        cancelled, state, result = True, "cancelled", {"ok": False, "classification": "CANCELLED"}
        error = {"code": "CANCELLED", "message": "Job cancelled"}
    except OperationError as exc:
        error = {"code": exc.code, "message": str(exc), "details": exc.details}
        state, result = "failed", {"ok": False, "classification": exc.code, "message": str(exc), **exc.details}
    except Exception as exc:
        state = "failed"
        error = {"code": "UNKNOWN_PROCESS_FAILURE", "message": "Job failed unexpectedly", "details": {"type": type(exc).__name__}}
        result = {"ok": False, "classification": error["code"], "message": error["message"]}
    run.finish(state, partial=cancelled or state == "failed" or bool(result.get("partial")), error=error)
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _build(root, run, *, target):
    run.update(kind="build", target=target, workspace=str(root))
    async with workspace_lock(root, run.store.directory):
        result = await gradle(root, target, run, env=build_environment(root))
    passed = result.get("returncode") == 0 and result["cleanup"]["verified"] and not result["timed_out"]
    return {"ok": passed, "target": target, "run_id": run.run_id, "returncode": result["returncode"],
            "timed_out": result["timed_out"], "cleanup": result["cleanup"],
            "classification": None if passed else _gradle_class(result),
            "artifacts": _registered(run, "gradle.stdout.txt", "gradle.stderr.txt")}


async def _test(root, run, *, suite):
    if suite == "robotSmokeTest":
        from .project import inspect_project

        report = await asyncio.to_thread(inspect_project, root)
        if not any(task["name"] == suite and task["kind"] == "declaration" for task in report["tasks"]):
            raise OperationError("UNSUPPORTED_SUITE", "The project does not declare robotSmokeTest")
    # The fixed init script fails closed if no Test task produces fresh XML;
    # build/test do not require a guarded desktop/AK project.
    env = os.environ.copy()
    env[REPORT_ENV] = str(run.file("reports"))
    init = run.file("agent-reports.gradle")
    init.write_bytes(REPORT_INIT.read_bytes())
    run.update(kind="test", suite=suite, workspace=str(root))
    async with workspace_lock(root, run.store.directory):
        result = await gradle(root, suite, run, options=("--init-script", str(init)), env=build_environment(root, env))
    paths = _reports(run.path / "reports")
    parsed = await asyncio.to_thread(_parse_reports, paths, run)
    passed = (result.get("returncode") == 0 and result["cleanup"]["verified"] and not result["timed_out"]
              and bool(paths) and parsed["complete"])
    classification = None if passed else "TEST_ASSERTION" if parsed["failures"] or parsed["errors"] else _gradle_class(result)
    return {"ok": passed, "suite": suite, "run_id": run.run_id, "returncode": result["returncode"],
            "timed_out": result["timed_out"], "cleanup": result["cleanup"], "classification": classification,
            "tests": parsed["tests"], "failures": parsed["failures"], "errors": parsed["errors"],
            "skipped": parsed["skipped"], "report_complete": parsed["complete"],
            "report_paths": parsed["paths"], "partial": bool(result["timed_out"] or not parsed["complete"]),
            "artifacts": _registered(run, "gradle.stdout.txt", "gradle.stderr.txt", "test-results.json")}


async def _replay(root, run, *, input_path):
    source = _input(root, run, input_path)
    source_log = await asyncio.to_thread(validate_log, source)
    before = source_log["sha256"]
    java, entry, env = await prepare(root, run)
    output = run.file("replay.wpilog")
    run.update(kind="replay", workspace=str(root), input_path=str(source), input_sha256=before)
    env.update(WPILIB_AGENT_MODE="replay", WPILIB_AGENT_PROTOCOL="1", WPILIB_AGENT_SESSION_ID=run.run_id)
    argv = [*java, "-Dreplay=true", f"-DreplayLog={source}", f"-DreplayOutput={output}", *entry]
    process = await tracked(argv, cwd=root, env=env, run=run, label="robot", timeout=300)
    after = await asyncio.to_thread(_digest, source)
    evidence = await asyncio.to_thread(_replay_evidence, run, output, before == after)
    if output.is_file() and output.stat().st_size:
        run.register("replay.wpilog", media_type="application/x-wpilog")
    passed = (process.get("returncode") == 0 and process["cleanup"]["verified"] and not process["timed_out"]
              and before == after and evidence["ready"] and evidence["eof"])
    return {"ok": passed, "run_id": run.run_id, "process": process,
            "input_sha256_before": before, "input_sha256_after": after, "input_unchanged": before == after,
            "replay_ready": evidence["ready"], "eof": evidence["eof"], "replay_log": evidence["log"],
            "output_path": str(output), "classification": None if passed else _replay_class(process, evidence, before == after),
            "new_physics_claim": False,
            "artifacts": _registered(run, "robot.stdout.txt", "robot.stderr.txt", "replay.wpilog")}


def _input(root, run, supplied):
    if not isinstance(supplied, (str, os.PathLike)):
        raise OperationError("INVALID_ARGUMENT", "Replay input path is required")
    candidate = Path(supplied).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    path = run.store.resolve_file(candidate)
    if path.suffix.lower() != ".wpilog":
        raise OperationError("INVALID_ARGUMENT", "Replay input must be a .wpilog regular file")
    return path


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _registered(run, *names):
    wanted = set(names)
    found = []
    offset = 0
    while True:
        page = run.store.list(run.run_id, offset, 200)
        found.extend(entry for entry in page["artifacts"] if entry["path"] in wanted)
        offset = page["next_offset"]
        if offset is None:
            return found


def _reports(parent):
    return sorted(path for path in parent.glob("**/*.xml") if path.is_file() and not path.is_symlink())


def _parse_reports(paths, run):
    if len(paths) > MAX_REPORTS:
        raise OperationError("LOG_FORMAT", "Too many test report files", partial=True)
    tests = failures = errors = skipped = 0
    suites = []
    for path in paths:
        if path.stat().st_size > MAX_XML:
            raise OperationError("LOG_FORMAT", "Test XML exceeds bounded size", partial=True)
        data = path.read_bytes()
        if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
            raise OperationError("SECURITY_DENIAL", "DTD and entities are forbidden in test XML", partial=True)
        try:
            root = ET.fromstring(data)
        except (ET.ParseError, ValueError) as error:
            raise OperationError("LOG_FORMAT", "Invalid test XML", partial=True, path=str(path)) from error
        if root.tag not in {"testsuite", "testsuites"}:
            raise OperationError("LOG_FORMAT", "Unexpected test XML root", partial=True)
        for suite in root.findall("testsuite") if root.tag == "testsuites" else [root]:
            count, failed, errored, skip = (_integer(suite.get(key)) for key in ("tests", "failures", "errors", "skipped"))
            tests += count
            failures += failed
            errors += errored
            skipped += skip
            cases = []
            for case in suite.findall("testcase"):
                detail = case.find("failure")
                status = "failed"
                if detail is None:
                    detail = case.find("error")
                    status = "error"
                if detail is None:
                    detail = case.find("skipped")
                    status = "skipped"
                if detail is None:
                    status = "passed"
                cases.append({"name": case.get("name"), "class": case.get("classname"), "status": status,
                              "message": _bounded_text(detail.get("message") if detail is not None else None),
                              "text": _bounded_text(detail.text if detail is not None else None),
                              "duration_s": _number(case.get("time"))})
            suites.append({"path": path.name, "name": suite.get("name"), "tests": count, "failures": failed,
                           "errors": errored, "skipped": skip, "cases": cases})
        entry = run.register(path.relative_to(run.path).as_posix(), media_type="application/xml")
        suites[-1]["artifact_path"] = entry["path"]
    complete = bool(paths) and failures + errors + skipped <= tests
    run.write("test-results.json", _json({"tests": tests, "failures": failures, "errors": errors,
                                         "skipped": skipped, "suites": suites}), media_type="application/json")
    paths_out = [entry["path"] for entry in _registered(run, "test-results.json", *(p.relative_to(run.path).as_posix() for p in paths))]
    return {"tests": tests, "failures": failures, "errors": errors, "skipped": skipped,
            "complete": complete, "paths": paths_out}


def _integer(value):
    try:
        result = int(value)
        return result if result >= 0 else 0
    except (TypeError, ValueError):
        return 0


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (TypeError, ValueError):
        return None


def _bounded_text(value):
    return value[:MAX_TEXT] if isinstance(value, str) else None


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _replay_evidence(run, output, unchanged):
    ready = eof = False
    for stream in ("stdout", "stderr"):
        path = run.file("robot." + stream + ".txt")
        if path.is_file():
            with path.open("rb") as source:
                source.seek(max(0, path.stat().st_size - MAX_TEXT))
                text = source.read(MAX_TEXT).decode("utf-8", errors="replace")
            ready |= "WPILIB_AGENT_REPLAY_READY" in text
            eof |= "WPILIB_AGENT_REPLAY_END" in text
    log = None
    if output.is_file() and output.stat().st_size and unchanged:
        try:
            log = validate_log(output)
            log.pop("identity", None)
        except OperationError:
            pass
    return {"ready": ready, "eof": eof and log is not None, "log": log}


def _gradle_class(result):
    if result["timed_out"]:
        return "SIM_STALL"
    text = (result.get("stderr_tail", "") + result.get("stdout_tail", "")).lower()
    if "could not resolve" in text or "dependency resolution" in text:
        return "DEPENDENCY_RESOLUTION"
    if "compilation failed" in text or ("compilejava" in text and "failed" in text):
        return "COMPILATION"
    return "UNKNOWN_PROCESS_FAILURE"


def _replay_class(process, evidence, unchanged):
    if process["timed_out"]:
        return "SIM_STALL"
    if not unchanged or not evidence["eof"]:
        return "LOG_FORMAT"
    if not evidence["ready"]:
        return "ROBOT_EXCEPTION" if process["returncode"] else "LOG_FORMAT"
    return "UNKNOWN_PROCESS_FAILURE"