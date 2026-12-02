"""Private POSIX process owner; stdin EOF means the host has disappeared.

Run as an isolated Python script, not as a public command. The protocol stays on
stdin/stdout; the owned child's output goes directly to its evidence files.
"""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time


TERM_GRACE_S = 2.0
KILL_WAIT_S = 2.0


def _emit(value: dict) -> None:
    try:
        sys.stdout.write(json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, OSError):
        pass


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False


def _cleanup(child: subprocess.Popen) -> dict:
    errors = []
    sent = []
    forced = False
    probe_errors = []
    # Only a freshly launched, still-owned process group is ever signalled.
    # Never load a PID or process group from an artifact or a previous host.
    for sig, grace in ((signal.SIGTERM, TERM_GRACE_S), (signal.SIGKILL, KILL_WAIT_S)):
        try:
            if not _group_exists(child.pid):
                break
            os.killpg(child.pid, sig)
            sent.append(sig.name)
            forced |= sig == signal.SIGKILL
        except ProcessLookupError:
            break
        except OSError as error:
            errors.append({"operation": sig.name, "errno": error.errno})
            break
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            child.poll()
            try:
                if not _group_exists(child.pid):
                    break
            except OSError as error:
                # A group probe can be denied during process exit before
                # waitpid observes it. Keep waiting/reaping; never interpret a
                # denied probe as an empty group or abandon teardown early.
                if not probe_errors or probe_errors[-1] != error.errno:
                    probe_errors.append(error.errno)
            time.sleep(0.02)
    child.poll()
    try:
        group_empty = not _group_exists(child.pid)
    except OSError as error:
        errors.append({"operation": "probe_group", "errno": error.errno})
        group_empty = False
    return {
        "signals": sent,
        "forced": forced,
        "process_terminated": child.returncode is not None,
        "group_empty": group_empty,
        "verified": child.returncode is not None and group_empty and not errors,
        "errors": errors,
        "transient_probe_errors": probe_errors,
    }


def main() -> int:
    if os.name != "posix":
        return 2
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    child = None
    reason = "exited"
    stage = "launch"
    try:
        # Buffered readline may read control bytes ahead of the selector. The
        # host cannot send stop until it has received the started message.
        line = sys.stdin.buffer.readline(4 * 1024 * 1024 + 1)
        if not line.endswith(b"\n") or len(line) > 4 * 1024 * 1024:
            raise ValueError("Invalid supervisor launch frame")
        spec = json.loads(line)
        with open(spec["stdout"], "xb", buffering=0) as out, open(spec["stderr"], "xb", buffering=0) as err:
            child = subprocess.Popen(
                spec["argv"], cwd=spec["cwd"], env=spec["env"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                close_fds=True, start_new_session=True,
            )
        _emit({"event": "started", "pid": child.pid})
        deadline = time.monotonic() + spec["timeout"]
        stage = "monitor"
        with selectors.DefaultSelector() as selector:
            selector.register(sys.stdin.fileno(), selectors.EVENT_READ)
            while child.poll() is None:
                if stopping:
                    reason = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    reason = "timeout"
                    break
                if selector.select(min(0.05, max(0.0, deadline - time.monotonic()))):
                    command = os.read(sys.stdin.fileno(), 64)
                    reason = "owner_lost" if not command else "cancelled"
                    break
        stage = "cleanup"
        cleanup = _cleanup(child)
        _emit({"event": "finished", "pid": child.pid, "returncode": child.returncode,
               "reason": reason, "timed_out": reason == "timeout", "cleanup": cleanup})
        return 0 if cleanup["verified"] else 1
    except BaseException as error:
        cleanup = _cleanup(child) if child is not None else None
        # Do not echo argv, inherited environment, or arbitrary exception text.
        _emit({"event": "error", "error_type": type(error).__name__, "errno": getattr(error, "errno", None),
               "stage": stage, "cleanup": cleanup})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
