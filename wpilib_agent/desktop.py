"""GradleRIO desktop preparation and direct JVM invocation; no deployment tasks."""
import asyncio
import urllib.parse
import time
import re
from datetime import datetime, timezone
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile


from .artifacts import _Lock
from .jobs import spawn_process
from .project import inspect_project
from . import provenance
from . import native
from .workspace import OperationError

PREPARE = "simulateExternalJavaRelease"
PREPARE_2027 = ("installDist", "simulateExternalJava")
TARGETS = frozenset({PREPARE, "simulateExternalJava", "installDist", "compileJava", "classes", "test", "robotSmokeTest", "check"})
JARS = ("agent-fixture.jar", "Optix-FRC-Template.jar")


def _validate_manifest_classpath(root: Path, jar: Path, seen=None) -> None:
    """Reject manifest Class-Path entries that could extend the explicit classpath."""
    root_real = Path(root).resolve()
    seen = set() if seen is None else seen
    if jar in seen:
        return
    seen.add(jar)
    try:
        with zipfile.ZipFile(jar) as archive:
            try:
                info = archive.getinfo("META-INF/MANIFEST.MF")
            except KeyError:
                return
            if info.file_size > 65536:
                raise ValueError("oversized manifest in " + str(jar))
            raw = archive.read(info).decode("utf-8", errors="strict")
    except (OSError, UnicodeError, zipfile.BadZipFile) as error:
        raise ValueError("unreadable manifest in " + str(jar)) from error
    attributes = {}
    for line in raw.splitlines():
        if not line:
            continue
        if line.startswith(" "):
            if not attributes:
                raise ValueError("malformed manifest in " + str(jar))
            key = next(reversed(attributes))
            attributes[key] += line[1:]
            continue
        key, sep, value = line.partition(": ")
        if not sep:
            raise ValueError("malformed manifest in " + str(jar))
        attributes[key] = value
    declared = attributes.get("Class-Path")
    if declared is None:
        return
    for token in declared.split():
        url = urllib.parse.urlsplit(token)
        if url.scheme not in ("", "file") or url.netloc not in ("", "localhost"):
            raise ValueError("unsupported Class-Path entry in " + str(jar))
        candidate = urllib.parse.unquote(url.path)
        if not candidate or os.path.isabs(candidate) or candidate.startswith("\\\\") or Path(candidate).is_absolute():
            raise ValueError("outside-workspace Class-Path entry in " + str(jar))
        target = jar.parent / candidate
        if target.is_symlink() or not target.is_file():
            raise ValueError("missing or symlinked Class-Path entry in " + str(jar))
        resolved = target.resolve()
        if not resolved.is_relative_to(root_real) or not resolved.is_relative_to(jar.parent.resolve()):
            raise ValueError("outside-workspace Class-Path entry in " + str(jar))
        if resolved.suffix.lower() == ".jar":
            _validate_manifest_classpath(root, resolved, seen)


DESKTOP_PROFILES = {
    "2026.2.1": {
        "profile": "2026.2.1",
        "plugin_id": "edu.wpi.first.GradleRIO",
        "gradlerio_version": "2026.2.1",
        "java_major": 17,
        "advantagekit_version": "26.0.1",
        "runtime_extra": "runtime",
        "runtime_version": "2026.2.1",
    },
    "2027.0.0-alpha-8": {
        "profile": "2027.0.0-alpha-8",
        "plugin_id": "org.wpilib.GradleRIO",
        "gradlerio_version": "2027.0.0-alpha-8",
        "java_major": 25,
        "advantagekit_version": "27.0.0-alpha-7",
        "runtime_extra": "runtime2027",
        "runtime_version": "2027.0.0a8",
    },
}


def environment() -> dict[str, str]:
    forbidden = {"JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "JAVA_OPTS", "GRADLE_OPTS", "REPLAY", "AKIT_LOG_PATH", "HALSIM_EXTENSIONS", "CLASSPATH"}
    return {key: value for key, value in os.environ.items()
            if key.upper() not in forbidden and not key.upper().startswith(("HALSIMWS_", "WPILIB_AGENT_"))}


def java_executable(env: dict[str, str], *, major: int = 17) -> str:
    if isinstance(major, bool) or not isinstance(major, int) or major < 1:
        raise OperationError("ENVIRONMENT", "Invalid required Java major version")
    home = env.get("JAVA_HOME")
    name = "java.exe" if os.name == "nt" else "java"
    exe = Path(home).expanduser() / "bin" / name if home else Path(shutil.which(name) or name)
    if not exe.is_absolute() or not exe.is_file():
        raise OperationError("ENVIRONMENT", "Set JAVA_HOME to a desktop JDK %d installation" % major)
    try:
        result = subprocess.run([str(exe), "-version"], env=env, capture_output=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OperationError("ENVIRONMENT", "Unable to run configured java -version") from error
    if result.returncode or not re.search((r'\bversion "%d(?:\.|"|\+)' % major).encode(), result.stderr + result.stdout):
        raise OperationError("ENVIRONMENT", "GradleRIO desktop runtime requires JDK %d" % major)
    return str(exe)


def profile_environment(env: dict[str, str], java: str) -> dict[str, str]:
    """Return a child environment pinned to the selected JDK, without reading project files."""
    executable = Path(java).resolve()
    home = executable.parent.parent
    selected = dict(env)
    selected["JAVA_HOME"] = str(home)
    selected["PATH"] = os.pathsep.join((str(home / "bin"), selected.get("PATH", "")))
    return selected


def desktop_profile(report: dict) -> dict:
    """Select one exact, trusted desktop profile from static project declarations."""
    releases = report.get("gradlerio") or []
    if len(releases) != 1:
        raise OperationError("RUNTIME_UNAVAILABLE", "Expected exactly one explicit GradleRIO root declaration")
    release = releases[0]
    if (release.get("evidence", {}).get("path") not in {"build.gradle", "build.gradle.kts"} or
            release.get("applied") is not True):
        raise OperationError("RUNTIME_UNAVAILABLE", "Expected exactly one applied GradleRIO root declaration")
    for profile in DESKTOP_PROFILES.values():
        if (release.get("plugin_id") == profile["plugin_id"] and
                release.get("version") == profile["gradlerio_version"]):
            declared_java = {fact.get("version") for fact in report.get("java") or []}
            declared_java.discard(None)
            if declared_java and declared_java != {str(profile["java_major"])}:
                raise OperationError("RUNTIME_UNAVAILABLE", "Declared Java version does not match the desktop profile")
            return dict(profile)
    raise OperationError("RUNTIME_UNAVAILABLE", "No supported desktop profile matches the declared GradleRIO plugin")


def _advantagekit_vendor(report: dict, profile: dict) -> dict:
    """Return the sole valid root AdvantageKit declaration for the profile."""
    expected = profile["advantagekit_version"]
    candidates = []
    for vendor in report.get("vendors") or []:
        path = vendor.get("path") or ""
        if path == "vendordeps/AdvantageKit.json" and vendor.get("name") == "AdvantageKit":
            candidates.append(vendor)
    if len(candidates) != 1:
        raise OperationError("RUNTIME_UNAVAILABLE",
                             "Expected one root AdvantageKit vendordep for guarded runtime")
    vendor = candidates[0]
    if (not _manifest_integrity(vendor) or vendor.get("path") != "vendordeps/AdvantageKit.json" or
            vendor.get("version") != expected):
        raise OperationError("RUNTIME_UNAVAILABLE",
                             "Expected declared AdvantageKit %s for guarded runtime" % expected)
    expected_years = {"2026"} if profile["profile"] == "2026.2.1" else {"2027", "2027_alpha7"}
    years = {vendor.get("frcYear"), vendor.get("wpilibYear")} - {None}
    if not years or not years.issubset(expected_years):
        raise OperationError("RUNTIME_UNAVAILABLE",
                             "AdvantageKit compatibility year does not match the desktop profile")
    dependencies = [item for item in vendor.get("javaDependencies") or []
                    if item.get("groupId") == "org.littletonrobotics.akit" and
                    item.get("artifactId") == "akit-java"]
    if len(dependencies) != 1 or dependencies[0].get("version") != expected:
        raise OperationError("RUNTIME_UNAVAILABLE",
                             "AdvantageKit Java dependency does not match the guarded runtime")
    jni = [item for item in vendor.get("jniDependencies") or []
           if item.get("groupId") == "org.littletonrobotics.akit" and
           item.get("artifactId") == "akit-wpilibio"]
    if len(jni) != 1 or jni[0].get("version") != expected:
        raise OperationError("RUNTIME_UNAVAILABLE",
                             "AdvantageKit JNI dependency does not match the guarded runtime")
    return vendor
def _manifest_integrity(vendor: dict) -> bool:
    """Reject unreadable or self-inconsistent manifest records; depend on declared versions only."""
    if vendor.get("status") != "valid":
        return False
    return all(value for key, value in vendor.items() if key in
               ("path", "sha256", "name", "uuid", "version"))



def _profile(root: Path) -> dict:
    report = inspect_project(root)
    return desktop_profile(report)


def _path(root: Path, value: Path, *, directory=False) -> Path:
    try:
        real = value.resolve(strict=True)
        valid = real.is_relative_to(root) and (real.is_dir() if directory else real.is_file())
    except (OSError, RuntimeError, ValueError):
        valid = False
    if not valid:
        raise OperationError("HALSIM_INIT", "Missing or outside-workspace GradleRIO output", path=str(value))
    return real


def _report(root: Path) -> dict:
    return inspect_project(root)


def build_environment(root: Path, env: dict[str, str] | None = None, *, required: bool = False) -> dict[str, str]:
    """Select the JDK for a recognized profile; unrecognized execution fails closed when required."""
    env = environment() if env is None else env
    try:
        profile = desktop_profile(_report(root))
    except OperationError:
        if required:
            raise
        return dict(env)
    java = java_executable(env, major=profile["java_major"])
    return profile_environment(env, java)


def _cmd_quote(value: str) -> str:
    # Inside cmd double quotes, & | < > ( ) @ ^ are literal; delayed expansion
    # is disabled (/v:off) so ! is literal. Only " and % remain dangerous;
    # neither is representable safely, so fail closed.
    if not value or '"' in value or "%" in value:
        raise OperationError("SECURITY_DENIAL", "Argument cannot be represented safely in cmd")
    return f'"{value}"'


def _wrapper(root: Path, task, options: tuple[str, ...]) -> list[str]:
    tasks = (task,) if isinstance(task, str) else tuple(task)
    if not tasks or any(item not in TARGETS for item in tasks):
        raise OperationError("SECURITY_DENIAL", "Task not on the fixed Gradle allowlist")
    args = ["--no-daemon", "--console=plain", *options, *tasks]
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
    run.update(gradle_task=task if isinstance(task, str) else " ".join(task))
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


async def prepare(root, run, *, report=None, profile=None):
    """Prepare a desktop launch using one already-authorized profile selection.

    Callers that already inspected the project may pass both ``report`` and
    ``profile`` so preparation cannot select a different profile from a later
    project read.  A caller that supplies neither keeps the standalone
    inspection behavior.
    """
    started, started_at = time.monotonic_ns(), datetime.now(timezone.utc).isoformat()
    if report is None:
        report = await asyncio.to_thread(_report, root)
    selected = desktop_profile(report)
    if profile is not None and profile != selected:
        raise OperationError("RUNTIME_UNAVAILABLE", "Selected desktop profile does not match the project declaration")
    profile = selected
    vendor = _advantagekit_vendor(report, profile)
    check_runtime(profile)
    env = environment()
    java = await asyncio.to_thread(java_executable, env, major=profile["java_major"])
    env = profile_environment(env, java)
    snapshot = await asyncio.to_thread(provenance.capture, root, java_path=java)
    provenance.stage(run, "prepare.capture", snapshot, started_ns=started, started_at=started_at)
    if profile["profile"] == "2027.0.0-alpha-8":
        return await _prepare_2027(root, run, report, profile, java, env, started, started_at)
    return await _prepare_2026(root, run, report, profile, java, env, started, started_at)


def check_runtime(profile):
    """Require installed native bindings for exactly the selected profile."""
    expected = profile["runtime_version"]
    generation = native.SUPPORTED_GENERATIONS.get(expected)
    if generation is None:
        raise OperationError("RUNTIME_UNAVAILABLE", "No native binding generation matches the desktop profile")
    installed = native.binding_metadata()
    distributions = installed["distributions"]
    for distribution in native.GENERATION_DISTRIBUTIONS[generation]:
        version = distributions.get(distribution)
        if version != expected:
            raise OperationError("RUNTIME_UNAVAILABLE", "Native runtime version does not match the desktop profile",
                                 distribution=distribution, installed=version, required=expected)
    if not installed["consistent"] or installed["generation"] != generation:
        raise OperationError("RUNTIME_UNAVAILABLE", "Installed native bindings do not match the desktop profile",
                             installed=installed["generation"], required=generation,
                             details={"mismatched": installed["mismatched"]})



async def _prepare_2026(root, run, report, profile, java, env, started, started_at):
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


async def _prepare_2027(root, run, report, profile, java, env, started, started_at):
    if os.name != "posix" or sys.platform != "linux":
        raise OperationError("RUNTIME_UNAVAILABLE", "The 2027 alpha desktop profile is supported only on Linux")
    submitted = root / "build/sim/java.json"
    previous = submitted.stat().st_mtime_ns if submitted.is_file() else None
    async with workspace_lock(root, run.store.directory):
        result = await gradle(root, PREPARE_2027, run, env=env)
        if result.get("returncode") != 0 or not result["cleanup"]["verified"]:
            tail = (result["stderr_tail"] + result["stdout_tail"]).lower()
            code = "DEPENDENCY_RESOLUTION" if "could not resolve" in tail else "COMPILATION" if "compilation failed" in tail else "HALSIM_INIT"
            raise OperationError(code, "GradleRIO desktop preparation failed", run_id=run.run_id, process=result)
        descriptor = _path(root, submitted)
        if descriptor.stat().st_mtime_ns == previous or descriptor.stat().st_size > 65536:
            raise OperationError("HALSIM_INIT", "GradleRIO descriptor is stale or oversized")
        try:
            entries = json.loads(descriptor.read_bytes())
            if not isinstance(entries, list) or len(entries) != 1:
                raise ValueError
            info = entries[0]
            if not isinstance(info, dict):
                raise ValueError
            if (info.get("type") != "java" or info.get("mainClassName") != "frc.robot.Main" or
                    info.get("taskPath") != ":run"):
                raise ValueError
            libs = _path(root, root / "build/jni/release", directory=True)
            declared = Path(info.get("libraryDir", ""))
            if (root / "build/jni/release").is_symlink():
                raise ValueError
            if not declared.is_absolute() or declared.resolve() != libs:
                raise ValueError
            native = libs / "libwpilibio.so"
            if native.is_symlink() or not native.is_file():
                raise ValueError
        except (TypeError, ValueError, OSError) as error:
            raise OperationError("HALSIM_INIT", "Invalid 2027 desktop descriptor") from error
        libdir = _path(root, root / "build/install/Optix-FRC-Template/lib", directory=True)
        jar = _path(root, libdir / "Optix-FRC-Template.jar")
        expected_akit = "akit-java-%s.jar" % profile["advantagekit_version"]
        akit_jars = [entry for entry in libdir.iterdir()
                     if entry.is_file() and not entry.is_symlink() and
                     entry.name.startswith("akit-java-") and entry.name.endswith(".jar")]
        if [entry.name for entry in akit_jars] != [expected_akit]:
            raise OperationError("HALSIM_INIT",
                                 "AdvantageKit Java artifact does not match the guarded runtime")
        try:
            with zipfile.ZipFile(akit_jars[0]) as archive:
                if archive.testzip() is not None:
                    raise ValueError
                archive.getinfo("org/littletonrobotics/junction/Logger.class")
        except (KeyError, OSError, ValueError, zipfile.BadZipFile) as error:
            raise OperationError("HALSIM_INIT",
                                 "Invalid AdvantageKit Java artifact") from error
        classpath = []
        try:
            with zipfile.ZipFile(jar) as archive:
                if archive.testzip() is not None:
                    raise ValueError
                if archive.getinfo("META-INF/MANIFEST.MF").file_size > 65536:
                    raise ValueError
                for required in ("frc/robot/Main.class", "frc/robot/simagent/AgentSimBridge.class"):
                    if archive.getinfo(required).file_size > 64 * 1024 * 1024:
                        raise ValueError
            for entry in sorted(libdir.iterdir(), key=lambda path: path.name):
                if entry.suffix.lower() != ".jar":
                    continue
                if entry.is_symlink() or not entry.is_file():
                    raise ValueError
                resolved = _path(root, entry)
                _validate_manifest_classpath(root, resolved)
                if os.pathsep in str(resolved):
                    raise ValueError
                classpath.append(str(resolved))
        except (KeyError, TypeError, ValueError, OSError, zipfile.BadZipFile) as error:
            raise OperationError("HALSIM_INIT", "Invalid 2027 install output or missing guarded robot integration") from error
    loader = "LD_LIBRARY_PATH"
    env[loader] = os.pathsep.join(part for part in (str(libs), env.get(loader)) if part)
    argv = [java, "--add-opens=java.base/jdk.internal.vm=ALL-UNNAMED",
            "--add-opens=java.base/java.lang=ALL-UNNAMED", "--enable-native-access=ALL-UNNAMED",
            f"-Djava.library.path={libs}"]
    entry = ["-cp", os.pathsep.join(classpath), "frc.robot.Main"]
    provenance.stage(run, "desktop.argv", provenance.capture(root, java_path=java), argv=argv + entry,
                     started_ns=started, started_at=started_at)
    return argv, entry, env
