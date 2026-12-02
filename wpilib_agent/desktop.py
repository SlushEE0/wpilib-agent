"""GradleRIO desktop preparation and direct JVM invocation; no deployment tasks."""
import asyncio
import time
from datetime import datetime, timezone
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

from .artifacts import _Lock
from .jobs import spawn_process
from .project import inspect_project
from . import provenance
from .workspace import OperationError

PREPARE = "simulateExternalJavaRelease"
TARGETS = frozenset({PREPARE, "compileJava", "classes", "test", "robotSmokeTest", "check"})
JARS = ("agent-fixture.jar", "Optix-FRC-Template.jar")


def environment() -> dict[str, str]:
    forbidden = {"JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "JAVA_OPTS", "GRADLE_OPTS", "REPLAY", "AKIT_LOG_PATH", "HALSIM_EXTENSIONS", "CLASSPATH"}
    return {key: value for key, value in os.environ.items()
            if key.upper() not in forbidden and not key.upper().startswith(("HALSIMWS_", "WPILIB_AGENT_"))}


def java_executable(env: dict[str, str]) -> str:
    home = env.get("JAVA_HOME")
    name = "java.exe" if os.name == "nt" else "java"
    exe = Path(home).expanduser() / "bin" / name if home else Path(shutil.which(name) or name)
    if not exe.is_absolute() or not exe.is_file():
        raise OperationError("ENVIRONMENT", "Set JAVA_HOME to a desktop JDK 17 installation")
    try:
        result = subprocess.run([str(exe), "-version"], env=env, capture_output=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OperationError("ENVIRONMENT", "Unable to run configured java -version") from error
    if result.returncode or not re.search(rb'\bversion "17(?:\.|"|\+)', result.stderr + result.stdout):
        raise OperationError("ENVIRONMENT", "GradleRIO desktop runtime requires JDK 17")
    return str(exe)


def _path(root: Path, value: Path, *, directory=False) -> Path:
    try:
        real = value.resolve(strict=True)
        valid = real.is_relative_to(root) and (real.is_dir() if directory else real.is_file())
    except (OSError, RuntimeError, ValueError):
        valid = False
    if not valid:
        raise OperationError("HALSIM_INIT", "Missing or outside-workspace GradleRIO output", path=str(value))
    return real


def _profile(root: Path) -> dict:
    report = inspect_project(root)
    releases = report["gradlerio"]
    if (len(releases) != 1 or releases[0]["version"] != "2026.2.1" or
            releases[0]["evidence"]["path"] not in {"build.gradle", "build.gradle.kts"}):
        raise OperationError("HALSIM_INIT", "Expected one explicit GradleRIO 2026.2.1 root declaration")
    return report


def _cmd_quote(value: str) -> str:
    # Inside cmd double quotes, & | < > ( ) @ ^ are literal; delayed expansion
    # is disabled (/v:off) so ! is literal. Only " and % remain dangerous;
    # neither is representable safely, so fail closed.
    if not value or '"' in value or "%" in value:
        raise OperationError("SECURITY_DENIAL", "Argument cannot be represented safely in cmd")
    return f'"{value}"'


def _wrapper(root: Path, task: str, options: tuple[str, ...]) -> list[str]:
    if task not in TARGETS:
        raise OperationError("SECURITY_DENIAL", "Task not on the fixed Gradle allowlist")
    args = ["--no-daemon", "--console=plain", *options, task]
    if os.name != "nt":
        return [str(root / "gradlew"), *args]
    shell = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32" / "cmd.exe"
    command = " ".join(_cmd_quote(part) for part in (".\\gradlew.bat", *args))
    return [str(shell), "/d", "/v:off", "/s", "/c", command]


async def tracked(argv, *, cwd, env, run, label, timeout):
    stdout, stderr = (run.file(f"{label}.{stream}.txt") for stream in ("stdout", "stderr"))
    process = await spawn_process(argv, cwd=cwd, env=env, stdout=stdout, stderr=stderr, timeout=timeout)
    complete = asyncio.create_task(process.wait())
    try:
        while not complete.done():
            await asyncio.wait({complete}, timeout=0.25)
            run.check_quota()
        return await complete
    finally:
        try:
            await process.close()
        finally:
            await asyncio.gather(complete, return_exceptions=True)
            for path in (stdout, stderr):
                if path.is_file():
                    try:
                        run.register(path.name, media_type="text/plain")
                    except OperationError as error:
                        if error.code != "QUOTA_EXCEEDED":
                            raise


def output_tail(path: Path, limit=4096) -> str:
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - limit))
        return stream.read(limit).decode("utf-8", errors="replace")


@asynccontextmanager
async def workspace_lock(root: Path, lock_dir: Path):
    lock = _Lock(lock_dir / ".gradle.lock")
    try:
        if not lock.acquire():
            raise OperationError("BUSY", "Gradle workspace is already in use", workspace=str(root))
        yield
    finally:
        lock.close()


async def gradle(root, task, run, *, options=(), env=None):
    env = environment() if env is None else env
    argv = _wrapper(root, task, options)
    run.update(gradle_task=task)
    result = await _tracked_provenance(argv, cwd=root, env=env, run=run, label="gradle", timeout=300)
    result["stdout_tail"] = output_tail(run.file("gradle.stdout.txt"))
    result["stderr_tail"] = output_tail(run.file("gradle.stderr.txt"))
    run.update(gradle=result)
    return result


async def _tracked_provenance(argv, *, cwd, env, run, label, timeout):
    started, started_at = time.monotonic_ns(), datetime.now(timezone.utc).isoformat()
    java = None
    if env.get("JAVA_HOME"):
        java = str(Path(env["JAVA_HOME"]) / ("bin/java.exe" if os.name == "nt" else "bin/java"))
    capture = await asyncio.to_thread(provenance.capture, cwd, java_path=java)
    result = await tracked(argv, cwd=cwd, env=env, run=run, label=label, timeout=timeout)
    provenance.stage(run, label, capture, argv=argv, started_ns=started, started_at=started_at,
                     returncode=result.get("returncode"), timed_out=result.get("timed_out"),
                     cleanup=result.get("cleanup"))
    return result


async def prepare(root, run):
    started, started_at = time.monotonic_ns(), datetime.now(timezone.utc).isoformat()
    profile = await asyncio.to_thread(_profile, root)
    ak = [vendor for vendor in profile["vendors"] if vendor["name"] == "AdvantageKit"]
    if len(ak) != 1 or ak[0]["version"] != "26.0.1":
        raise OperationError("HALSIM_INIT", "Expected declared AdvantageKit 26.0.1 for guarded runtime")
    env = environment()
    java = await asyncio.to_thread(java_executable, env)
    snapshot = await asyncio.to_thread(provenance.capture, root, java_path=java)
    provenance.stage(run, "prepare.capture", snapshot, started_ns=started, started_at=started_at)
    submitted = root / "build/sim/release_java.json"
    previous = submitted.stat().st_mtime_ns if submitted.is_file() else None
    async with workspace_lock(root, run.store.directory):
        result = await gradle(root, PREPARE, run, env=env)
        if result.get("returncode") != 0 or not result["cleanup"]["verified"]:
            tail = (result["stderr_tail"] + result["stdout_tail"]).lower()
            code = "DEPENDENCY_RESOLUTION" if "could not resolve" in tail else "COMPILATION" if "compilation failed" in tail else "HALSIM_INIT"
            raise OperationError(code, "GradleRIO desktop preparation failed", run_id=run.run_id, process=result)
        descriptor = _path(root, submitted)
        if descriptor.stat().st_mtime_ns == previous or descriptor.stat().st_size > 65536:
            raise OperationError("HALSIM_INIT", "GradleRIO descriptor is stale or oversized")
        try:
            info, = json.loads(descriptor.read_bytes())
            if info["type"] != "java" or info["mainClassName"] != "frc.robot.Main":
                raise ValueError
            libs = _path(root, Path(info["libraryDir"]), directory=True)
            selected, = (root / "build/libs" / name for name in JARS if (root / "build/libs" / name).is_file())
            jar = _path(root, selected)
            with zipfile.ZipFile(jar) as archive:
                if archive.getinfo("META-INF/MANIFEST.MF").file_size > 65536:
                    raise ValueError
                manifest = archive.read("META-INF/MANIFEST.MF").decode()
                if "Main-Class: frc.robot.Main" not in manifest.splitlines():
                    raise ValueError
                archive.getinfo("frc/robot/simagent/AgentSimBridge.class")
        except (KeyError, TypeError, ValueError, OSError, zipfile.BadZipFile) as error:
            raise OperationError("HALSIM_INIT", "Invalid desktop descriptor or missing guarded robot integration") from error
    loader = "PATH" if os.name == "nt" else "DYLD_LIBRARY_PATH" if sys.platform == "darwin" else "LD_LIBRARY_PATH"
    env[loader] = os.pathsep.join(part for part in (str(libs), env.get(loader)) if part)
    argv = [java, *(["-XstartOnFirstThread"] if sys.platform == "darwin" else []), f"-Djava.library.path={libs}"]
    provenance.stage(run, "desktop.argv", provenance.capture(root, java_path=java), argv=argv, started_ns=started, started_at=started_at)
    return argv, ["-cp", str(jar), info["mainClassName"]], env
