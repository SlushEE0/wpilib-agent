"""Host-local jobs and subprocess ownership (not a host security sandbox).

Callers select trusted executables/arguments and redact their own evidence. This
module never persists environment variables or commands. Job work MUST await
owned-process cleanup in ``finally``; cancellation is terminal only afterwards.
An OwnedProcess must be closed in finally, even when its direct child exits.
POSIX ownership covers the launched process group, not malicious descendants
that deliberately escape it with setsid(). Windows uses a kill-on-close Job
Object and a restricted inherited-handle list, before resuming the child.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import UUID, uuid4

from .workspace import OperationError


_MAX_JOBS = 1000
_TERMINAL = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _identifier(value: str) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError
        parsed = UUID(value)
        if str(parsed) != value:
            raise ValueError
        return value
    except (ValueError, AttributeError) as error:
        raise OperationError("INVALID_ARGUMENT", "Expected a canonical UUID") from error
_MAX_ERROR_BYTES = 4096
_MAX_ERROR_ITEMS = 20
_MAX_ERROR_TEXT = 256
_ERROR_CODES = frozenset({
    "ARTIFACT_NOT_FOUND", "BUSY", "CANCELLED", "CLOCK_ALIGNMENT", "CLOCK_UNSYNCED",
    "COMPILATION", "DEPENDENCY_RESOLUTION", "ENVIRONMENT", "HALSIM_INIT", "INVALID_ARGUMENT",
    "JOB_NOT_OWNED", "LOG_FORMAT", "NOT_SIMULATION", "NT4_CONNECTION", "NT_DISCONNECTED",
    "PROJECT_NOT_TRUSTED", "RESPONSE_LIMIT", "ROBOT_EXCEPTION", "RUNTIME_UNAVAILABLE",
    "SIM_NOT_READY", "SIM_PHYSICS_LIMITATION", "SIM_STALL", "TEST_ASSERTION",
    "UNKNOWN_PROCESS_FAILURE", "UNSUPPORTED_SUITE", "QUOTA_EXCEEDED", "CAPTURE_LIMIT",
    "CAPTURE_BACKPRESSURE", "CAPTURE_WRITE_FAILED", "CAPTURE_FINALIZE_TIMEOUT",
    "POSSIBLE_UPSTREAM_LOSS", "EVIDENCE_UNAVAILABLE", "CONNECTION_NOT_OWNED",
})


def _bounded_error(value, depth=0):
    """Keep compact diagnostic values while dropping suspicious or bulky data."""
    if depth >= 4:
        return {"omitted": "nesting_limit"}
    if value is None or type(value) is bool or type(value) is int:
        return value
    if type(value) is float:
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value if len(value) <= _MAX_ERROR_TEXT else value[:_MAX_ERROR_TEXT] + "…"
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key:
                continue
            lowered = key.lower()
            if any(word in lowered for word in ("authorization", "credential", "nonce", "password", "secret", "token")):
                result[key] = "[REDACTED]"
            elif key == "exception_type":
                result[key] = item if isinstance(item, str) and item.isidentifier() else "Exception"
            else:
                result[key] = _bounded_error(item, depth + 1)
            if len(result) >= _MAX_ERROR_ITEMS:
                result["omitted"] = "item_limit"
                break
        return result
    if isinstance(value, (list, tuple)):
        return {"items": [_bounded_error(item, depth + 1) for item in value[:_MAX_ERROR_ITEMS]],
                "omitted": max(0, len(value) - _MAX_ERROR_ITEMS)}
    return {"omitted": "unsupported_type"}


def _result_error(result: dict) -> dict:
    supplied = result.get("error")
    code = result.get("classification") or result.get("code")
    if isinstance(supplied, Mapping):
        code = supplied.get("code", code)
    if not isinstance(code, str) or code not in _ERROR_CODES:
        code = "UNKNOWN_PROCESS_FAILURE"
    details = supplied.get("details") if isinstance(supplied, Mapping) else None
    if details is None:
        fields = ("target", "suite", "returncode", "timed_out", "cleanup", "tests", "failures",
                  "errors", "skipped", "report_complete", "partial", "diagnostic_summary")
        details = {key: result[key] for key in fields if key in result}
    error = {"code": code, "message": "Job failed", "details": _bounded_error(details)}
    if len(json.dumps(error, ensure_ascii=False, allow_nan=False).encode()) > _MAX_ERROR_BYTES:
        error["details"] = {"omitted": "detail_limit"}
    return error


async def _finish(task: asyncio.Task):
    """Complete cleanup despite repeated cancellation, preserving cancellation."""
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


@dataclass
class Job:
    id: str
    kind: str
    state: str = "QUEUED"
    created_at: str = field(default_factory=_utc)
    started_at: str | None = None
    finished_at: str | None = None
    result: dict | None = None
    error: dict | None = None
    _task: asyncio.Task | None = field(default=None, repr=False)
    _cancel_requested: bool = field(default=False, repr=False)


class JobRegistry:
    """One event-loop/host registry; IDs confer no cross-host capabilities."""

    def __init__(self):
        self._jobs: dict[str, Job] = {}
        self._closed = False
        self._close_task: asyncio.Task | None = None

    def start(self, kind: str, work: Callable[[Job], Awaitable[dict]]) -> Job:
        if self._closed:
            raise OperationError("BUSY", "Job registry is closing")
        if not isinstance(kind, str) or not kind or len(kind) > 80 or not callable(work):
            raise OperationError("INVALID_ARGUMENT", "Invalid job kind or work")
        loop = asyncio.get_running_loop()
        if len(self._jobs) >= _MAX_JOBS:
            # Artifacts, rather than an unbounded host registry, retain history.
            oldest = next((key for key, item in self._jobs.items() if item.state in _TERMINAL), None)
            if oldest is None:
                raise OperationError("BUSY", "Host job capacity is exhausted")
            del self._jobs[oldest]
        job = Job(str(uuid4()), kind)
        self._jobs[job.id] = job
        job._task = loop.create_task(self._run(job, work), name=f"wpilib-job-{job.id}")
        return job

    async def _run(self, job: Job, work: Callable[[Job], Awaitable[dict]]) -> None:
        try:
            job.state = "RUNNING"
            job.started_at = _utc()
            if job._cancel_requested:
                asyncio.current_task().cancel()
            result = await work(job)
            if not isinstance(result, dict):
                raise TypeError("Job work must return a dictionary")
            json.dumps(result, allow_nan=False)
            # Keep evidence even when cancellation races with normal completion.
            job.result = result
            if job._cancel_requested:
                job.state = "CANCELLED"
                job.error = {"code": "CANCELLED", "message": "Job cancelled", "details": {}}
                return
            failed = result.get("ok") is False or result.get("timed_out") is True or (
                result.get("returncode") is not None and result.get("returncode") != 0
            ) or (isinstance(result.get("cleanup"), dict) and result["cleanup"].get("verified") is False)
            if failed:
                job.state = "FAILED"
                job.error = _result_error(result)
            else:
                job.state = "SUCCEEDED"
        except asyncio.CancelledError:
            job.state = "CANCELLED"
            job.error = {"code": "CANCELLED", "message": "Job cancelled", "details": {}}
        except OperationError as error:
            job.state = "FAILED"
            job.error = {"code": error.code, "message": str(error), "details": _bounded_error(error.details)}
        except Exception as error:
            job.state = "FAILED"
            job.error = {"code": "UNKNOWN_PROCESS_FAILURE", "message": "Job work failed",
                         "details": {"exception_type": type(error).__name__}}
        finally:
            job.finished_at = _utc()

    def _get(self, job_id: str) -> Job:
        job = self._jobs.get(_identifier(job_id))
        if job is None:
            raise OperationError("JOB_NOT_OWNED", "Job does not belong to this host")
        return job

    def status(self, id: str) -> dict:
        job = self._get(id)
        # Return JSON-detached snapshots so clients cannot mutate registry state.
        return json.loads(json.dumps({
            "job_id": job.id, "kind": job.kind, "state": job.state,
            "created_at": job.created_at, "started_at": job.started_at,
            "finished_at": job.finished_at, "result": job.result, "error": job.error,
        }, allow_nan=False))

    async def cancel(self, id: str) -> dict:
        job = self._get(id)
        if job.state not in _TERMINAL and not job._cancel_requested:
            job._cancel_requested = True
            # A task cancelled before its first step never runs finally. Let a
            # queued task enter _run and observe the flag instead.
            if job.state != "QUEUED":
                job.state = "CANCELLING"
                assert job._task is not None
                job._task.cancel()
        if job._task is not None:
            await asyncio.shield(job._task)
        return self.status(id)

    async def close(self) -> None:
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._close())
        await _finish(self._close_task)

    async def _close(self) -> None:
        await asyncio.gather(*(self.cancel(job.id) for job in list(self._jobs.values())))


class OwnedProcess:
    """A live owned process. wait() observes; close() terminates and reaps.

    wait() is safe to cancel without detaching ownership. close() is idempotent
    and cancellation-resistant, and returns cleanup evidence, never an assumed
    success. The launch deadline also applies if nobody calls wait().
    """

    def __init__(self, pid: int):
        self.pid = pid
        self._wait_task: asyncio.Task
        self._close_task: asyncio.Task | None = None

    async def wait(self) -> dict:
        return await asyncio.shield(self._wait_task)

    async def close(self) -> dict:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        return await _finish(self._close_task)

    async def _close(self) -> dict:
        raise NotImplementedError

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        await self.close()


class _PosixProcess(OwnedProcess):
    def __init__(self, supervisor: asyncio.subprocess.Process, pid: int):
        super().__init__(pid)
        self._supervisor = supervisor
        self._wait_task = asyncio.create_task(self._collect())

    async def _collect(self) -> dict:
        assert self._supervisor.stdout is not None
        try:
            frame = await self._supervisor.stdout.readline()
            result = json.loads(frame)
            if result.get("event") == "error":
                await self._supervisor.wait()
                raise OperationError("UNKNOWN_PROCESS_FAILURE", "Process supervisor failed",
                                     pid=self.pid, supervisor_error=result.get("error_type"),
                                     cleanup=result.get("cleanup"), cleanup_confirmed=False)
            if result.get("event") != "finished" or result.get("pid") != self.pid:
                raise ValueError
            await self._supervisor.wait()
            return {key: result[key] for key in ("pid", "returncode", "reason", "timed_out", "cleanup")}
        except (ValueError, KeyError, OSError):
            # Closing the pipe triggers the still-live supervisor's teardown.
            if self._supervisor.stdin is not None:
                self._supervisor.stdin.close()
            await self._supervisor.wait()
            raise OperationError("UNKNOWN_PROCESS_FAILURE", "Process supervisor lost its result",
                                 pid=self.pid, cleanup_confirmed=False) from None
        finally:
            if self._supervisor.stdin is not None:
                self._supervisor.stdin.close()

    async def _close(self) -> dict:
        if not self._wait_task.done() and self._supervisor.stdin is not None:
            self._supervisor.stdin.close()
        return await self._wait_task


async def _spawn_posix(argv, cwd, env, stdout, stderr, timeout) -> OwnedProcess:
    supervisor = None
    try:
        launch = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-I", str(Path(__file__).with_name("_supervisor.py")),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        ))
        try:
            supervisor = await asyncio.shield(launch)
        except asyncio.CancelledError:
            async def cancel_launch():
                pending = await launch
                assert pending.stdin is not None
                pending.stdin.close()
                await pending.wait()
            await _finish(asyncio.create_task(cancel_launch()))
            raise
        assert supervisor.stdin is not None and supervisor.stdout is not None
        spec = {"argv": argv, "cwd": str(cwd), "env": env,
                "stdout": str(stdout), "stderr": str(stderr), "timeout": timeout}
        frame = json.dumps(spec, allow_nan=False, separators=(",", ":")).encode() + b"\n"
        if len(frame) > 4 * 1024 * 1024:
            raise OperationError("INVALID_ARGUMENT", "Process launch data exceeds 4 MiB")
        supervisor.stdin.write(frame)
        await supervisor.stdin.drain()
        async with asyncio.timeout(10):
            message = json.loads(await supervisor.stdout.readline())
        if message.get("event") != "started" or type(message.get("pid")) is not int:
            raise OperationError("ENVIRONMENT", "Owned child could not be launched",
                                 supervisor_error=message.get("error_type"))
        return _PosixProcess(supervisor, message["pid"])
    except BaseException:
        if supervisor is not None:
            if supervisor.stdin is not None:
                supervisor.stdin.close()
            # The supervisor owns its own cleanup deadline, including startup
            # failures. Do not kill it before it has reaped its child.
            await _finish(asyncio.create_task(supervisor.wait()))
        raise


class _WindowsProcess(OwnedProcess):
    def __init__(self, backend, timeout: float):
        super().__init__(backend.pid)
        self._backend = backend
        self._stop = asyncio.Event()
        self._wait_task = asyncio.create_task(self._monitor(timeout))

    async def _monitor(self, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        reason = "exited"
        cleanup_task = None
        try:
            while not self._backend.exited():
                if self._stop.is_set():
                    reason = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    reason = "timeout"
                    break
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=min(0.05, max(0.001, deadline - time.monotonic())))
                except TimeoutError:
                    pass
            cleanup_task = asyncio.create_task(asyncio.to_thread(self._backend.close))
            cleanup, returncode = await _finish(cleanup_task)
            return {"pid": self.pid, "returncode": returncode, "reason": reason,
                    "timed_out": reason == "timeout", "cleanup": cleanup}
        except BaseException:
            if cleanup_task is None:
                cleanup_task = asyncio.create_task(asyncio.to_thread(self._backend.close))
            await _finish(cleanup_task)
            raise

    async def _close(self) -> dict:
        self._stop.set()
        return await self._wait_task


async def spawn_process(
    argv: Sequence[str], *, cwd: Path, env: dict[str, str],
    stdout: Path, stderr: Path, timeout: float, memory_limit: int | None = None,
) -> OwnedProcess:
    """Launch an argv array without a shell, retaining ownership until cleanup.

    Output paths must be distinct, new files; no append/clobber or output pipes.
    env is the full explicit child environment. A caller must scrub JVM/HAL and
    credential variables as appropriate. This primitive enforces ownership, not
    executable authorization or Gradle policy; those belong to the service.
    """
    if (isinstance(argv, (str, bytes)) or not argv or
            any(not isinstance(item, str) or "\0" in item for item in argv) or not argv[0]):
        raise OperationError("INVALID_ARGUMENT", "argv must be a nonempty string array")
    if (not isinstance(env, Mapping) or
            any(not isinstance(k, str) or not isinstance(v, str) or not k or "=" in k or "\0" in k + v
                for k, v in env.items())):
        raise OperationError("INVALID_ARGUMENT", "Invalid explicit process environment")
    if isinstance(timeout, bool) or not isinstance(timeout, (float, int)) or not math.isfinite(timeout) or timeout <= 0:
        raise OperationError("INVALID_ARGUMENT", "Process timeout must be positive and finite")
    cwd, stdout, stderr = Path(cwd).absolute(), Path(stdout).absolute(), Path(stderr).absolute()
    if stdout == stderr:
        raise OperationError("INVALID_ARGUMENT", "Process stdout and stderr must be separate files")
    if not cwd.is_dir():
        raise OperationError("INVALID_ARGUMENT", "Process cwd is not a directory")
    if os.name == "posix":
        return await _spawn_posix(list(argv), cwd, dict(env), stdout, stderr, float(timeout))
    if os.name == "nt":
        # Launch synchronously: cancellation cannot interrupt the suspended
        # create/assign/resume critical section and leak a pending child.
        return _WindowsProcess(_WindowsBackend(list(argv), cwd, dict(env), stdout, stderr, memory_limit), float(timeout))
    raise OperationError("RUNTIME_UNAVAILABLE", "Owned execution is unsupported on this OS")


async def run_process(
    argv: Sequence[str], *, cwd: Path, env: dict[str, str],
    stdout: Path, stderr: Path, timeout: float,
) -> dict:
    """Wait for a finite process; preserve logs and cleanup on cancellation.

    Nonzero exit, timeout, or unverified cleanup is returned as evidence, not a
    passing operation. The operation-specific caller classifies process output.
    """
    process = await spawn_process(argv, cwd=cwd, env=env, stdout=stdout, stderr=stderr, timeout=timeout)
    try:
        return await process.wait()
    finally:
        await process.close()


class _WindowsBackend:
    """Suspended CreateProcess + restricted handles + kill-on-close job.

    Imported only on Windows. No child instruction executes before successful
    job assignment. Failure to assign terminates the still-suspended process.
    """

    def __init__(self, argv, cwd, env, stdout, stderr, memory_limit):
        try:
            import ctypes
            from ctypes import wintypes
            import msvcrt
            import win32api
            import win32con
            import win32job
        except ImportError as error:
            raise OperationError("RUNTIME_UNAVAILABLE", "Windows ownership requires the runtime extra") from error

        self._api, self._job_api = win32api, win32job
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel = self._kernel
        handle = wintypes.HANDLE
        pointer = ctypes.c_void_p

        class StartupInfo(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", pointer), ("hStdInput", handle),
                ("hStdOutput", handle), ("hStdError", handle),
            ]

        class StartupInfoEx(ctypes.Structure):
            _fields_ = [("StartupInfo", StartupInfo), ("lpAttributeList", pointer)]

        class ProcessInformation(ctypes.Structure):
            _fields_ = [("hProcess", handle), ("hThread", handle),
                        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

        kernel.InitializeProcThreadAttributeList.argtypes = [pointer, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
        kernel.InitializeProcThreadAttributeList.restype = wintypes.BOOL
        kernel.UpdateProcThreadAttribute.argtypes = [pointer, wintypes.DWORD, ctypes.c_size_t, pointer, ctypes.c_size_t, pointer, pointer]
        kernel.UpdateProcThreadAttribute.restype = wintypes.BOOL
        kernel.DeleteProcThreadAttributeList.argtypes = [pointer]
        kernel.DeleteProcThreadAttributeList.restype = None
        kernel.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, pointer, pointer, wintypes.BOOL,
                                         wintypes.DWORD, pointer, wintypes.LPCWSTR,
                                         ctypes.POINTER(StartupInfoEx), ctypes.POINTER(ProcessInformation)]
        kernel.CreateProcessW.restype = wintypes.BOOL
        kernel.ResumeThread.argtypes = [handle]
        kernel.ResumeThread.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [handle]
        kernel.CloseHandle.restype = wintypes.BOOL
        kernel.GenerateConsoleCtrlEvent.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel.GenerateConsoleCtrlEvent.restype = wintypes.BOOL
        kernel.TerminateProcess.argtypes = [handle, wintypes.UINT]
        kernel.TerminateProcess.restype = wintypes.BOOL

        self._process = None
        self._job = None
        self._closed_result = None
        duplicated = []
        attributes = None
        initialized = False
        info = ProcessInformation()
        try:
            self._job = win32job.CreateJobObject(None, None)
            os.set_handle_inheritable(int(self._job), False)
            limits = win32job.QueryInformationJobObject(self._job, win32job.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if memory_limit is not None:
                limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
                limits["ProcessMemoryLimit"] = memory_limit
            win32job.SetInformationJobObject(self._job, win32job.JobObjectExtendedLimitInformation, limits)
            with open(os.devnull, "rb", buffering=0) as inp, open(stdout, "xb", buffering=0) as out, open(stderr, "xb", buffering=0) as err:
                current = win32api.GetCurrentProcess()
                for stream in (inp, out, err):
                    duplicated.append(win32api.DuplicateHandle(current, msvcrt.get_osfhandle(stream.fileno()),
                                                              current, 0, True, win32con.DUPLICATE_SAME_ACCESS))
                size = ctypes.c_size_t()
                kernel.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
                attributes = ctypes.create_string_buffer(size.value)
                if not kernel.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)):
                    raise ctypes.WinError(ctypes.get_last_error())
                initialized = True
                handles = (handle * 3)(*(int(item) for item in duplicated))
                # PROC_THREAD_ATTRIBUTE_HANDLE_LIST: only evidence files and
                # NUL are inherited. In particular, never inherit the Job handle.
                if not kernel.UpdateProcThreadAttribute(attributes, 0, 0x00020002, handles, ctypes.sizeof(handles), None, None):
                    raise ctypes.WinError(ctypes.get_last_error())
                # Windows 10+ JOB_LIST closes the owner-death race between
                # CreateProcess and AssignProcessToJobObject: assignment occurs
                # atomically inside process creation, while still suspended.
                jobs = (handle * 1)(int(self._job))
                if not kernel.UpdateProcThreadAttribute(attributes, 0, 0x0002000D, jobs, ctypes.sizeof(jobs), None, None):
                    raise ctypes.WinError(ctypes.get_last_error())
                startup = StartupInfoEx()
                startup.StartupInfo.cb = ctypes.sizeof(startup)
                startup.StartupInfo.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
                startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput, startup.StartupInfo.hStdError = handles
                startup.lpAttributeList = ctypes.cast(attributes, pointer)
                command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
                environment = ctypes.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in sorted(env.items(), key=lambda item: item[0].upper())) + "\0\0")
                flags = 0x00000004 | 0x00000200 | 0x00000400 | 0x00080000
                if not kernel.CreateProcessW(None, command, None, None, True, flags, environment, str(cwd), ctypes.byref(startup), ctypes.byref(info)):
                    raise ctypes.WinError(ctypes.get_last_error())
                self._process = info.hProcess
                self.pid = info.dwProcessId
                if not win32job.IsProcessInJob(self._process, self._job):
                    raise OSError("Child was not assigned to its ownership job")
                if kernel.ResumeThread(info.hThread) == 0xFFFFFFFF:
                    raise ctypes.WinError(ctypes.get_last_error())
        except BaseException as error:
            if self._process is not None:
                kernel.TerminateProcess(self._process, 1)
                import win32event
                win32event.WaitForSingleObject(self._process, 2000)
                kernel.CloseHandle(self._process)
            if self._job is not None:
                self._job.Close()
            raise OperationError("ENVIRONMENT", "Windows owned process launch failed",
                                 exception_type=type(error).__name__) from error
        finally:
            if info.hThread:
                kernel.CloseHandle(info.hThread)
            if initialized:
                kernel.DeleteProcThreadAttributeList(attributes)
            for item in duplicated:
                item.Close()

    def exited(self) -> bool:
        import win32event
        return win32event.WaitForSingleObject(self._process, 0) == win32event.WAIT_OBJECT_0

    def close(self):
        if self._closed_result is not None:
            return self._closed_result
        import win32event
        import win32process
        errors = []
        signals = []
        forced = False

        def active() -> int:
            return self._job_api.QueryInformationJobObject(self._job, self._job_api.JobObjectBasicAccountingInformation)["ActiveProcesses"]

        empty = False
        returncode = None
        try:
            if active():
                # CTRL_BREAK is the available cooperative Windows console
                # signal. GUI/no-console children may not support it; record
                # that limitation and still enforce the same two-second grace.
                if self._kernel.GenerateConsoleCtrlEvent(1, self.pid):
                    signals.append("CTRL_BREAK")
                else:
                    signals.append("CTRL_BREAK_UNAVAILABLE")
                deadline = time.monotonic() + 2.0
                while active() and time.monotonic() < deadline:
                    time.sleep(0.02)
                if active():
                    self._job_api.TerminateJobObject(self._job, 1)
                    signals.append("TERMINATE_JOB")
                    forced = True
                    deadline = time.monotonic() + 2.0
                    while active() and time.monotonic() < deadline:
                        time.sleep(0.02)
            empty = active() == 0
            terminated = win32event.WaitForSingleObject(self._process, 0) == win32event.WAIT_OBJECT_0
            if terminated:
                returncode = win32process.GetExitCodeProcess(self._process)
        except Exception as error:
            terminated = self.exited()
            errors.append({"operation": "job_cleanup", "exception_type": type(error).__name__})
        finally:
            # KILL_ON_JOB_CLOSE is the final safety net, including on host death.
            self._job.Close()
            self._kernel.CloseHandle(self._process)
        cleanup = {"signals": signals, "forced": forced, "process_terminated": terminated,
                   "group_empty": empty, "verified": terminated and empty and not errors, "errors": errors}
        self._closed_result = cleanup, returncode
        return self._closed_result
