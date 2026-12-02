"""Read standard input without tying signal shutdown to a blocked pipe read."""
import asyncio
import os
import sys
import threading


class StdinLines:
    def __init__(self, limit: int):
        self.loop = asyncio.get_running_loop()
        self.limit = limit
        self.request = threading.Semaphore(0)
        self.queue = asyncio.Queue(1)
        self.closed = False
        threading.Thread(target=self._read, name="wpilib-agent-stdin", daemon=True).start()

    def _read(self):
        fd = sys.stdin.fileno()
        pending = bytearray()
        eof = False
        while True:
            self.request.acquire()
            if self.closed:
                return
            try:
                while (end := pending.find(b"\n")) < 0 and len(pending) <= self.limit and not eof:
                    chunk = os.read(fd, min(8192, self.limit + 1 - len(pending)))
                    if chunk:
                        pending.extend(chunk)
                    else:
                        eof = True
                count = end + 1 if end >= 0 else len(pending)
                if count > self.limit:
                    line = ValueError("Input line exceeds the configured byte limit")
                else:
                    line = bytes(pending[:count])
                    del pending[:count]
            except OSError as error:
                line = error
            if self.closed or self.loop.is_closed():
                return
            try:
                self.loop.call_soon_threadsafe(self.queue.put_nowait, line)
            except RuntimeError:
                return
            if not isinstance(line, bytes) or not line:
                return

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.closed:
            raise StopAsyncIteration
        self.request.release()
        line = await self.queue.get()
        if isinstance(line, Exception):
            self.close()
            raise line
        if not line:
            self.close()
            raise StopAsyncIteration
        return line

    def close(self):
        self.closed = True
        self.request.release()


class Utf8Lines(StdinLines):
    async def __anext__(self):
        return (await super().__anext__()).decode("utf-8")
