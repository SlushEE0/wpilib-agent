"""Host facade for an isolated subscription-only NT worker."""
import asyncio
import hmac
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile

from .desktop import environment
from .jobs import spawn_process
from .workspace import OperationError


class ObserverProcess:
    @classmethod
    async def open(cls, host, port, *, on_abort=None, on_dead=None):
        self = cls()
        self._temp = tempfile.TemporaryDirectory(prefix="wpilib-nt-")
        self._lock = asyncio.Lock()
        self._process = self._writer = self._monitor = None
        self._on_abort = on_abort
        self._on_dead = on_dead
        self._dead_notified = False
        self._aborted = False
        self.capture_stopped = asyncio.Event()
        self.capture_stop_reason = None
        base = Path(self._temp.name)
        nonce = secrets.token_hex(32)
        accepted = asyncio.get_running_loop().create_future()
        pid_ready = asyncio.Event()

        async def accept(reader, writer):
            try:
                async with asyncio.timeout(2):
                    hello = json.loads(await reader.readline())
                    await pid_ready.wait()
                if (not accepted.done() and hello.get("pid") == self._process.pid and
                        hmac.compare_digest(hello.get("nonce", ""), nonce)):
                    accepted.set_result((reader, writer))
                    return
            except (ValueError, TypeError, OSError, TimeoutError, AttributeError):
                pass
            writer.close()

        listener = await asyncio.start_server(accept, "127.0.0.1", 0, limit=1024 * 1024)
        try:
            env = environment()
            env.update(WPILIB_AGENT_NT_WORKER_PORT=str(listener.sockets[0].getsockname()[1]),
                       WPILIB_AGENT_NT_WORKER_NONCE=nonce)
            self._process = await spawn_process(
                [sys.executable, "-I", "-m", "wpilib_agent._nt_worker"], cwd=base, env=env,
                stdout=base / "out", stderr=base / "err", timeout=1800, memory_limit=256 * 1024**2)
            pid_ready.set()
            async with asyncio.timeout(5):
                self._reader, self._writer = await accepted
                self._writer.write(json.dumps({"host": host, "port": port}).encode() + b"\n")
                await self._writer.drain()
                await self._response()
            self._monitor = asyncio.create_task(self._watch_memory())
            return self
        except BaseException:
            await self.close()
            raise
        finally:
            listener.close()

    async def _watch_memory(self):
        if os.name != "posix":
            return
        try:
            while True:
                probe = await asyncio.create_subprocess_exec("/bin/ps", "-o", "rss=", "-p", str(self._process.pid),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                out, _ = await probe.communicate()
                if not out.strip():
                    return
                rss = int(out)
                if rss >= 256 * 1024:
                    self._aborted = True
                    await self._close_unlocked()
                    if self._on_abort is not None:
                        await self._on_abort()
                    return
                await asyncio.sleep(.01)
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError, TypeError):
            self._aborted = True
            await self._close_unlocked()
            if self._on_abort is not None:
                await self._on_abort()

    async def _notify_dead(self):
        if not self._dead_notified:
            self._dead_notified = True
            if self._on_dead is not None:
                await self._on_dead()

    async def _response(self):
        while True:
            line = await self._reader.readline()
            if not line:
                await self._notify_dead()
                raise OperationError("NT_DISCONNECTED", "NT observation worker exited; capture may be partial")
            message = json.loads(line)
            if set(message) == {"capture_stopped"} and isinstance(message["capture_stopped"], dict):
                self.capture_stop_reason = message["capture_stopped"]
                self.capture_stopped.set()
                continue
            if "error" in message:
                error = message["error"]
                raise OperationError(error["code"], error["message"], **error["details"])
            if set(message) != {"result"} or not isinstance(message["result"], dict):
                raise ValueError("Invalid NT worker response")
            return message["result"]

    async def request(self, method, **args):
        async with self._lock:
            if self._writer is None or self._writer.is_closing():
                raise OperationError("NT_DISCONNECTED", "NT observation worker is closed")
            if method == "capture":
                self.capture_stopped.clear()
                self.capture_stop_reason = None
            try:
                async with asyncio.timeout(125 if method == "capture" else 5):
                    self._writer.write(json.dumps({"method": method, "args": args}, allow_nan=False).encode() + b"\n")
                    await self._writer.drain()
                    return await self._response()
            except OperationError as error:
                if error.code == "NT_DISCONNECTED":
                    await self._close_unlocked()
                raise
            except (OSError, TimeoutError, ValueError, TypeError, json.JSONDecodeError, asyncio.CancelledError):
                await self._notify_dead()
                await self._close_unlocked()
                raise

    async def _close_unlocked(self):
        if self._monitor is not None and self._monitor is not asyncio.current_task():
            self._monitor.cancel()
            await asyncio.gather(self._monitor, return_exceptions=True)
            self._monitor = None
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self._process is not None:
            await self._process.close()
            self._process = None
        self._temp.cleanup()

    async def close(self):
        async with self._lock:
            await self._close_unlocked()
