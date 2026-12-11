"""Bounded, non-secret provenance for trusted desktop process launches."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
import platform
import re
import subprocess
import time
from datetime import datetime, timezone

from .project import inspect_project
from .workspace import OperationError

_MAX_FILE_BYTES = 2 * 1024 * 1024
_SECRET_NAME = re.compile(r"(?:^|[_-])(?:token|secret|password|passwd|credential|api[_-]?key|private[_-]?key)(?:$|[_-])", re.IGNORECASE)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_project_file(root: Path, relative: str) -> dict:
    path = root / Path(relative)
    try:
        if Path(relative).is_absolute() or ".." in Path(relative).parts or path.is_symlink():
            return {"path": relative, "sha256": None, "status": "unsafe_or_unavailable"}
        stat = path.stat()
        if not path.is_file() or stat.st_size > _MAX_FILE_BYTES:
            return {"path": relative, "sha256": None, "status": "unavailable_or_oversize"}
        return {"path": relative, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "status": "declared_file"}
    except OSError:
        return {"path": relative, "sha256": None, "status": "unavailable"}


def _git_status(root: Path, env: dict[str, str], *, untracked: str) -> bool | None:
    """Observe status without retaining potentially sensitive path names."""
    try:
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "--no-pager",
                                     "-C", str(root), "status", "--porcelain=v1",
                                     f"--untracked-files={untracked}"],
                                    env=env, stdout=output, stderr=subprocess.DEVNULL,
                                    timeout=3, check=False)
            if result.returncode:
                return None
            output.seek(0, os.SEEK_END)
            return output.tell() > 0
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git(root: Path) -> dict:
    if not (root / ".git").exists():
        return {"status": "unavailable", "revision": None, "dirty": None,
                "tracked_dirty": None, "untracked_files_included": True}
    env = {"PATH": os.environ.get("PATH", ""), "GIT_OPTIONAL_LOCKS": "0",
           "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
    for name in ("LC_ALL", "LANG"):
        if name in os.environ:
            env[name] = os.environ[name]
    try:
        result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "--no-pager",
                                 "-C", str(root), "rev-parse", "--is-inside-work-tree", "HEAD"],
                                env=env, capture_output=True, timeout=3, check=False)
        if result.returncode:
            return {"status": "unavailable", "revision": None, "dirty": None,
                    "tracked_dirty": None, "untracked_files_included": True}
        revision = result.stdout.decode("ascii", errors="strict").splitlines()[-1].strip()
        if not re.fullmatch(r"[0-9a-f]{40,64}", revision):
            raise ValueError
        tracked_dirty = _git_status(root, env, untracked="no")
        dirty = _git_status(root, env, untracked="normal")
        return {"status": "observed" if dirty is not None else "revision_only", "revision": revision,
                "dirty": dirty, "tracked_dirty": tracked_dirty, "untracked_files_included": True,
                "status_paths_retained": False}
    except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "revision": None, "dirty": None,
                "tracked_dirty": None, "untracked_files_included": True,
                "status_paths_retained": False}


def _gradle_version(root: Path) -> dict:
    properties = root / "gradle/wrapper/gradle-wrapper.properties"
    try:
        if properties.is_symlink() or properties.stat().st_size > _MAX_FILE_BYTES:
            raise ValueError
        distribution = None
        for line in properties.read_text(encoding="utf-8-sig").splitlines():
            match = re.match(r"\s*distributionUrl\s*[=:]\s*(.*?)\s*$", line)
            if match:
                distribution = match[1].replace("\\:", ":")
        match = re.fullmatch(r"https://services\.gradle\.org/distributions/gradle-([0-9][0-9A-Za-z.+-]*)-(?:bin|all)\.zip", distribution or "")
        if not match:
            raise ValueError
        return {"status": "declared_unverified", "version": match[1], "source": properties.name}
    except (OSError, ValueError, UnicodeError):
        return {"status": "unknown", "version": None, "source": properties.name}


def _jdk(path: str) -> dict:
    value = {"path": path, "status": "unknown", "version": None}
    env = {"PATH": os.environ.get("PATH", "")}
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot")
        if system_root:
            env["SystemRoot"] = system_root
    try:
        result = subprocess.run([path, "-version"], env=env, capture_output=True, timeout=3, check=False)
        text = (result.stderr + result.stdout).decode("utf-8", errors="replace")
        match = re.search(r'\bversion "([^"\r\n]+)', text)
        value.update(status="observed" if result.returncode == 0 and match else "unavailable",
                     version=match[1] if match else None)
    except (OSError, subprocess.TimeoutExpired):
        value["status"] = "unavailable"
    return value


def capture(root, *, java_path: str | None = None) -> dict:
    """Capture declared source/tool facts, never environment or credential values."""
    root = Path(root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise OperationError("INVALID_ARGUMENT", "Workspace must be a directory")
    profile = inspect_project(root)
    paths = {entry["path"] for entry in profile["configuration_files"]}
    paths.update(entry["path"] for entry in profile["vendors"])
    paths.update(entry["path"] for entry in profile["wrappers"])
    files = [_safe_project_file(root, path) for path in sorted(paths)][:512]

    def declared(items):
        return [{"version": item.get("version"),
                 "evidence": {"path": item.get("evidence", {}).get("path"),
                              "line": item.get("evidence", {}).get("line")}}
                for item in items[:128]]

    return {"schema_version": 1, "captured_at": _utc(), "workspace": str(root),
            "project": {"configuration_sha256": {entry["path"]: entry["sha256"] for entry in profile["configuration_files"][:256]},
                        "vendor_manifest_sha256": {entry["path"]: entry["sha256"] for entry in profile["vendors"][:256]},
                        "wrapper_sha256": {entry["path"]: entry["sha256"] for entry in profile["wrappers"][:256]},
                        "files": files,
                        "declared": {"gradlerio": declared(profile["gradlerio"]), "java": declared(profile["java"])},
                        "limitations": profile["limitations"]},
            "git": _git(root),
            "tools": {"os": platform.platform(), "python": platform.python_version(),
                      "jdk": _jdk(java_path) if java_path else {"status": "not_probed", "version": None},
                      "gradle": _gradle_version(root)},
            "resolution": {"status": "unverified", "message": "Declared versions are not resolved dependencies or proof of native compatibility."}}


def command(argv) -> dict:
    """Return bounded executable metadata; Windows quoting is fail-closed."""
    from .desktop import _cmd_quote
    values = list(argv)
    if not values or any(not isinstance(value, str) or not value or "\0" in value for value in values):
        raise OperationError("INVALID_ARGUMENT", "Invalid executable command")
    safe = []
    for value in values[:64]:
        if _SECRET_NAME.search(value.split("=", 1)[0]):
            safe.append("<redacted>")
        elif len(value) > 4096:
            safe.append(value[:4096] + "<truncated>")
        else:
            safe.append(value)
    rendered = " ".join(_cmd_quote(value) for value in safe) if os.name == "nt" else json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
    return {"argv": safe, "rendered": rendered, "environment": "explicit_filtered_child_environment_only",
            "complete": len(values) == len(safe)}


def stage(run, name: str, provenance: dict, *, argv=None, started_ns: int | None = None,
          started_at: str | None = None, **extra) -> dict:
    started_ns = time.monotonic_ns() if started_ns is None else started_ns
    started_at = _utc() if started_at is None else started_at
    if type(started_ns) is not int or not isinstance(started_at, str):
        raise OperationError("INVALID_ARGUMENT", "Invalid monotonic stage start")
    finished_ns = time.monotonic_ns()
    entry = {"name": name, "started_at": started_at, "started_monotonic_ns": started_ns,
             "finished_at": _utc(), "finished_monotonic_ns": finished_ns,
             "duration_ns": finished_ns - started_ns, "provenance": provenance, **extra}
    if argv is not None:
        entry["command"] = command(argv)

    # Stage snapshots are detailed evidence, not manifest records. Store the
    # complete stage once in the run and keep only content-addressed
    # references in the manifest so repeated stages cannot exhaust its reserve.
    data = json.dumps(entry, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    relative = f"provenance/stage-{digest}.json"
    path = run.file(relative)
    if not path.exists():
        run.write(relative, data, media_type="application/json")
    reference = {"path": relative, "sha256": digest, "size_bytes": len(data)}
    manifest_entry = {"name": name, "started_at": started_at,
                      "started_monotonic_ns": started_ns, "finished_at": entry["finished_at"],
                      "finished_monotonic_ns": finished_ns, "duration_ns": entry["duration_ns"],
                      "provenance": reference}
    metadata = dict(run._manifest.get("metadata", {}))
    stages = list(metadata.get("stages", []))
    stages.append(manifest_entry)
    run.update(stages=stages)
    return entry


def redact_environment(env) -> dict[str, str]:
    """Return environment names only; inherited values are never persisted."""
    if not isinstance(env, dict):
        raise OperationError("INVALID_ARGUMENT", "Child environment must be an explicit mapping")
    return {key: "<redacted>" for key in env if isinstance(key, str)}