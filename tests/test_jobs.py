import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from wpilib_agent.jobs import JobRegistry, spawn_process


class JobRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_result_keeps_classification_and_bounded_redacted_details(self):
        registry = JobRegistry()
        result = {
            "ok": False,
            "classification": "TEST_ASSERTION",
            "suite": "robotSmokeTest",
            "tests": 8,
            "failures": 1,
            "diagnostic_summary": {
                "code": "TEST_ASSERTION",
                "message": "expected value mismatch",
                "password": "sensitive-value",
                "verbose": "x" * 10_000,
            },
            "private_token": "another-secret",
        }

        job = registry.start("test", lambda _: _return(result))
        state = await _wait_terminal(registry, job.id)

        self.assertEqual(state["state"], "FAILED")
        self.assertEqual(state["result"], result)
        self.assertEqual(state["error"]["code"], "TEST_ASSERTION")
        self.assertEqual(state["error"]["details"]["tests"], 8)
        self.assertEqual(state["error"]["details"]["diagnostic_summary"]["password"], "[REDACTED]")
        self.assertEqual(state["error"]["details"]["diagnostic_summary"]["verbose"], "x" * 256 + "…")
        self.assertNotIn("sensitive-value", json.dumps(state["error"]))
        self.assertNotIn("another-secret", json.dumps(state["error"]))
        self.assertLessEqual(len(json.dumps(state["error"]).encode()), 4096)
        await registry.close()

    async def test_unknown_result_classification_is_typed_and_details_are_bounded(self):
        registry = JobRegistry()
        result = {"ok": False, "classification": "not-a-trusted-code", "cleanup": {"verified": False}}
        job = registry.start("failure", lambda _: _return(result))

        state = await _wait_terminal(registry, job.id)

        self.assertEqual(state["error"]["code"], "UNKNOWN_PROCESS_FAILURE")
        self.assertEqual(state["error"]["details"], {"cleanup": {"verified": False}})
        self.assertEqual(state["result"], result)
        await registry.close()

    async def test_cancel_waits_for_async_cleanup_before_terminal_state(self):
        registry = JobRegistry()
        started = asyncio.Event()
        cleanup_started = asyncio.Event()
        cleanup_release = asyncio.Event()

        async def work(_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await cleanup_release.wait()

        job = registry.start("cleanup", work)
        await started.wait()
        cancellation = asyncio.create_task(registry.cancel(job.id))
        await cleanup_started.wait()

        self.assertFalse(cancellation.done())
        self.assertEqual(registry.status(job.id)["state"], "CANCELLING")
        cleanup_release.set()
        state = await cancellation

        self.assertEqual(state["state"], "CANCELLED")
        self.assertEqual(state["error"]["code"], "CANCELLED")
        self.assertIsNotNone(state["finished_at"])
        await registry.close()

    async def test_cancel_is_idempotent(self):
        registry = JobRegistry()
        started = asyncio.Event()
        release = asyncio.Event()

        async def work(_):
            started.set()
            await release.wait()
            return {"ok": True}

        job = registry.start("cancel", work)
        await started.wait()
        first, second = await asyncio.gather(registry.cancel(job.id), registry.cancel(job.id))

        self.assertEqual(first["state"], "CANCELLED")
        self.assertEqual(second["state"], "CANCELLED")
        self.assertEqual(first["error"], second["error"])
        third = await registry.cancel(job.id)
        self.assertEqual(third["state"], "CANCELLED")
        self.assertEqual(third["finished_at"], first["finished_at"])
        release.set()
        await registry.close()

    @unittest.skipUnless(os.name == "posix", "POSIX process-group EOF ownership")
    async def test_supervisor_eof_terminates_descendant_process(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ready = root / "descendant.ready"
            terminated = root / "descendant.terminated"
            stdout, stderr = root / "stdout.txt", root / "stderr.txt"
            descendant = (
                "import pathlib, signal, sys;\n"
                f"ready=pathlib.Path({str(ready)!r}); terminated=pathlib.Path({str(terminated)!r})\n"
                "def stop(*_):\n    terminated.write_text('term')\n    raise SystemExit(0)\n"
                "signal.signal(signal.SIGTERM, stop)\n"
                "ready.write_text('ready')\n"
                "signal.pause()\n"
            )
            parent = (
                "import pathlib, subprocess, sys, time\n"
                f"subprocess.Popen([sys.executable, '-c', {descendant!r}])\n"
                f"ready=pathlib.Path({str(ready)!r})\n"
                "deadline=time.monotonic()+5\n"
                "while not ready.exists() and time.monotonic()<deadline:\n    time.sleep(.01)\n"
                "time.sleep(60)\n"
            )
            process = await spawn_process([sys.executable, "-c", parent], cwd=root,
                                          env=dict(os.environ), stdout=stdout, stderr=stderr, timeout=30)
            try:
                async with asyncio.timeout(5):
                    while not ready.exists():
                        await asyncio.sleep(.01)
                result = await process.close()
                self.assertTrue(terminated.exists(), "descendant did not receive group termination")
                self.assertTrue(result["cleanup"]["verified"], result)
                self.assertEqual(result["reason"], "owner_lost")
            finally:
                await process.close()


async def _return(value):
    return value


async def _wait_terminal(registry, job_id):
    async with asyncio.timeout(2):
        while True:
            state = registry.status(job_id)
            if state["state"] in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                return state
            await asyncio.sleep(0)
