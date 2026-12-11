"""Private NT worker, reachable only on its host's authenticated loopback stream."""
import asyncio
import json
import os
from pathlib import Path
import sys

from .artifacts import ArtifactStore
from .telemetry import Observer
from .workspace import OperationError


async def send(writer, value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(data) > 1024 * 1024:
        data = b'{"error":{"code":"RESPONSE_LIMIT","message":"NT worker response exceeds 1 MiB","details":{}}}'
    writer.write(data + b"\n")
    await writer.drain()


async def main():
    reader, writer = await asyncio.open_connection("127.0.0.1", int(os.environ["WPILIB_AGENT_NT_WORKER_PORT"]), limit=1024 * 1024)
    try:
        await send(writer, {"nonce": os.environ.pop("WPILIB_AGENT_NT_WORKER_NONCE"), "pid": os.getpid()})
        config = json.loads(await reader.readline())
        observer = Observer(config["host"], config["port"])
        try:
            await send(writer, {"result": {"created": True}})
            while line := await reader.readline():
                request = json.loads(line)
                method = request["method"]
                args = request["args"]
                try:
                    if method == "list_topics":
                        result = observer.list_topics(**args)
                    elif method == "get":
                        result = await observer.get(**args)
                    elif method == "capture":
                        root = Path(args.pop("root"))
                        data = Path(args.pop("data_dir"))
                        async def capture_stopped(detail):
                            await send(writer, {"capture_stopped": detail})
                        with ArtifactStore(root, data_dir=data) as store, store.create(kind="nt_capture") as run:
                            result = await observer.capture(run, on_stop=capture_stopped, **args)
                            result["run_id"] = run.run_id
                    else:
                        raise OperationError("INVALID_ARGUMENT", "Unknown NT worker operation")
                    await send(writer, {"result": result})
                except OperationError as error:
                    await send(writer, {"error": {"code": error.code, "message": str(error), "details": error.details}})
        finally:
            await observer.close()
    finally:
        writer.close()
        await writer.wait_closed()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (OSError, ValueError, EOFError, KeyError) as error:
        print(type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
