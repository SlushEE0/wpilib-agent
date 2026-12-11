"""Deterministic safety checks for experiment scheduling and teardown.

No simulator, NT worker, or WPILOG is involved: the guarded session is faked at
the frame boundary so capture failure, deadline races, and observer cleanup
errors are exercised without native dependencies.
"""
import asyncio
import tempfile
from pathlib import Path
import time
import unittest

from wpilib_agent import experiments
from wpilib_agent.experiments import Scenario, execute
from wpilib_agent.simulation import neutral
from wpilib_agent.workspace import OperationError

_original_open = experiments.ObserverProcess.open


def observed(session):
    return {"mode": session.mode, "enabled": session.enabled,
            "ports": [dict(port) for port in session.ports]}


class FakeSession:
    def __init__(self):
        self.id = "00000000-0000-4000-8000-000000000001"
        self.state = "RUNNING"
        self.mode = "disabled"
        self.enabled = False
        self.ports = [neutral(port) for port in range(6)]
        self.experiment_reserved = True
        self.experiment_until = None
        self.mode_until = None
        self.hid_until = None
        self.anchors = []
        self.lock = asyncio.Lock()
        self.frames = []
        self.state_calls = 0
        self.delay_state = {}
        self.fail_capture = asyncio.Event()
        self.fail_on_enabled = True

    async def exchange(self, kind, payload):
        self.frames.append({"kind": kind, "payload": payload, "observed": observed(self)})
        return {"v": 1, "seq": len(self.frames), "kind": kind, "status": "ok",
                "cycle_us": len(self.frames) * 20000, "observed": observed(self)}

    async def send_state(self, hold, event_ids=()):
        self.state_calls += 1
        if self.delay_state.get(self.state_calls):
            await asyncio.sleep(self.delay_state[self.state_calls])
        result = await self.exchange("state", {"mode": self.mode, "enabled": self.enabled,
                                               "ports": self.ports, "lease_ms": round(hold * 1000),
                                               "event_ids": list(event_ids)})
        if self.enabled and self.fail_on_enabled:
            self.fail_capture.set()
        return result

    def states(self):
        return [frame for frame in self.frames if frame["kind"] == "state"]

    def enabled_states(self):
        return [frame for frame in self.states() if frame["payload"]["enabled"]]


class FakeSimulator:
    def __init__(self, session):
        self.session = session
        self.stops = []

    def active(self, session_id):
        if session_id != self.session.id or self.session.state in {"STOPPED", "FAILED", "CANCELLED"}:
            raise OperationError("SESSION_NOT_OWNED", "Session is not active")
        return self.session

    async def stop(self, session_id, *, cancel=False):
        self.stops.append((session_id, cancel))
        self.session.state = "CANCELLED" if cancel else "STOPPED"
        return {"session_id": self.session.id, "state": self.session.state,
                "robot_wpilog_path": None, "cleanup": {"verified": True},
                "released_confirmed": False}


class FakeObserver:
    def __init__(self, session, *, close_error=None, capture_timeout=1.5):
        self.session = session
        self.closed = False
        self.close_error = close_error
        self.capture_timeout = capture_timeout
        self.requests = []
        self.capture_stopped = asyncio.Event()
        self.capture_stop_reason = None

    async def request(self, method, **args):
        self.requests.append(method)
        if method == "list_topics":
            return {"connected": True, "topics": []}
        if method == "capture":
            try:
                await asyncio.wait_for(self.session.fail_capture.wait(), timeout=self.capture_timeout)
            except TimeoutError:
                pass
            raise OperationError("NT_DISCONNECTED", "observation worker exited")
        raise AssertionError("unexpected observer method " + method)

    async def close(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


class FakeRun:
    def __init__(self, root):
        self.run_id = "00000000-0000-4000-8000-0000000000ff"
        self.path = root / self.run_id
        self.path.mkdir(parents=True)
        self.store = type("Store", (), {"root": root, "runs_dir": root, "directory": root})()
        self.written = []
        self.fail_write = None
        self.finished = None

    def update(self, **metadata):
        return dict(metadata)

    def write(self, relative, content, *, media_type="application/octet-stream"):
        self.written.append(relative)
        if relative == self.fail_write:
            raise OperationError("QUOTA_EXCEEDED", "evidence quota exhausted")
        self.path.joinpath(relative).write_bytes(content if isinstance(content, bytes) else content.encode())
        return {"path": relative}

    def register(self, relative, *, media_type="application/octet-stream"):
        return {"path": relative}

    def finish(self, state="completed", *, partial=False, error=None):
        self.finished = {"state": state, "partial": partial, "error": error}
        return self.finished

    def file(self, relative):
        return self.path / relative


def scenario(duration_s=1.0, inputs=None):
    if inputs is None:
        inputs = [{"at_s": .05, "kind": "mode", "mode": "teleop", "enabled": True},
                  {"at_s": .6, "kind": "hid", "port": 0, "axes": {"1": -0.6}}]
    return Scenario.model_validate({"name": "safety", "duration_s": duration_s, "inputs": inputs,
                                     "observe": ["/AdvantageKit/Timestamp"], "assertions": []})


class ScheduleValidationTests(unittest.TestCase):
    def _scenario(self, inputs, duration_s=1.0):
        return Scenario.model_validate({"name": "schedule", "duration_s": duration_s, "inputs": inputs,
                                        "observe": ["/AdvantageKit/Timestamp"], "assertions": []})

    def test_descending_offsets_are_rejected(self):
        with self.assertRaises(ValueError) as error:
            self._scenario([{"at_s": .6, "kind": "mode", "mode": "teleop", "enabled": True},
                            {"at_s": .05, "kind": "mode", "mode": "disabled", "enabled": False}])
        self.assertIn("ordered", str(error.exception))

    def test_input_at_or_after_end_is_rejected(self):
        for at_s in (1.0, 1.5):
            with self.assertRaises(ValueError) as error:
                self._scenario([{"at_s": at_s, "kind": "mode", "mode": "teleop", "enabled": True}])
            self.assertIn("strictly before experiment end", str(error.exception))


class ExperimentSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_result_evidence_failure_fails_run_and_preserves_reason(self):
        simulator, session, run = self._prepare()
        run.fail_write = "experiment-result.json"
        result = {"outcome": "passed", "confidence": "full"}

        await experiments._teardown(simulator, session, run, result, [], None, None)

        self.assertEqual(result["outcome"], "error", result)
        self.assertEqual(result["confidence"], "limited", result)
        self.assertEqual(result["diagnostic_summary"]["code"], "QUOTA_EXCEEDED", result)
        self.assertTrue(any("Experiment result evidence was not written" in item["message"]
                            for item in result["cleanup_errors"]), result)
        self.assertEqual(run.finished["state"], "failed", run.finished)
        self.assertTrue(run.finished["partial"], run.finished)
        self.assertEqual(run.finished["error"]["code"], "QUOTA_EXCEEDED", run.finished)

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)

    def tearDown(self):
        self._directory.cleanup()

    def _prepare(self, *, delay_state=None, fail_on_enabled=True):
        session = FakeSession()
        session.delay_state = delay_state or {}
        session.fail_on_enabled = fail_on_enabled
        return FakeSimulator(session), session, FakeRun(self.root)

    async def _run(self, simulator, session, run, model, observer, timeout=15):
        async def open_observer(host, port):
            return observer

        experiments.ObserverProcess.open = open_observer
        try:
            return await asyncio.wait_for(execute(simulator, session, run, model, model.model_dump()), timeout)
        finally:
            experiments.ObserverProcess.open = _original_open

    async def test_capture_failure_during_schedule_aborts_before_next_input(self):
        simulator, session, run = self._prepare()
        observer = FakeObserver(session)
        result = await self._run(simulator, session, run, scenario(), observer)

        self.assertEqual(result["outcome"], "error", result)
        self.assertEqual(result["diagnostic_summary"]["code"], "NT_DISCONNECTED", result)
        self.assertEqual(len(session.enabled_states()), 1, session.frames)
        self.assertFalse([frame for frame in session.frames if frame["kind"] == "marker"
                          and any(event["kind"] == "hid.axis.set" for event in frame["payload"]["events"])],
                         session.frames)
        self.assertEqual(simulator.stops, [(session.id, True)], simulator.stops)
        self.assertTrue(observer.closed)
        self.assertFalse(session.experiment_reserved)
        self.assertIsNone(session.experiment_until)
        self.assertIsNone(session.hid_until)
        self.assertIsNone(session.mode_until)
        self.assertEqual(session.state, "CANCELLED")
        self.assertEqual(run.finished["state"], "failed", run.finished)
        self.assertTrue(run.finished["partial"], run.finished)
        self.assertIn("timeline.jsonl", run.written, run.written)

    async def test_capture_failure_before_baseline_sends_no_input(self):
        simulator, session, run = self._prepare()
        observer = FakeObserver(session, capture_timeout=0)
        result = await self._run(simulator, session, run, scenario(), observer)

        self.assertEqual(result["diagnostic_summary"]["code"], "NT_DISCONNECTED", result)
        self.assertEqual(session.states(), [], session.frames)
        self.assertEqual(simulator.stops, [(session.id, True)], simulator.stops)
        self.assertFalse(session.experiment_reserved)

    async def test_observer_close_error_still_stops_simulator(self):
        simulator, session, run = self._prepare()
        observer = FakeObserver(session, close_error=RuntimeError("nt worker wedged"))
        result = await self._run(simulator, session, run, scenario(), observer)

        self.assertEqual(result["outcome"], "error", result)
        self.assertEqual(result["diagnostic_summary"]["code"], "NT_DISCONNECTED", result)
        self.assertEqual(simulator.stops, [(session.id, True)], simulator.stops)
        self.assertTrue(observer.closed)
        self.assertEqual(session.state, "CANCELLED")
        self.assertFalse(session.experiment_reserved)
        self.assertIn("timeline.jsonl", run.written, run.written)
        self.assertEqual(run.finished["state"], "failed", run.finished)

    async def test_deadline_miss_never_sends_enabled_lease(self):
        simulator, session, run = self._prepare(delay_state={2: .07})
        observer = FakeObserver(session)
        model = scenario(duration_s=.1, inputs=[{"at_s": .05, "kind": "mode",
                                                 "mode": "teleop", "enabled": True}])
        result = await self._run(simulator, session, run, model, observer)

        self.assertEqual(result["outcome"], "inconclusive", result)
        self.assertEqual(result["diagnostic_summary"]["code"], "SCENARIO_INCONCLUSIVE", result)
        self.assertEqual(session.enabled_states(), [], session.frames)
        self.assertEqual(simulator.stops, [(session.id, True)], simulator.stops)
        self.assertFalse(session.experiment_reserved)

    async def test_baseline_clears_manual_hold_before_stimulus(self):
        simulator, session, run = self._prepare(fail_on_enabled=False)
        session.mode, session.enabled = "teleop", True
        session.hid_until, session.mode_until = time.monotonic() + 30, time.monotonic() + 30
        session.ports[0]["axes"][1] = 1.
        observer = FakeObserver(session, capture_timeout=1.2)
        result = await self._run(simulator, session, run, scenario(), observer)

        self.assertIn(result["outcome"], {"error", "inconclusive"}, result)
        baseline = session.states()[0]["payload"]
        self.assertEqual(baseline["mode"], "disabled", baseline)
        self.assertFalse(baseline["enabled"], baseline)
        self.assertTrue(all(port == neutral(port["port"], port["connected"]) for port in baseline["ports"]), baseline)
        self.assertIsNone(session.hid_until)
        self.assertIsNone(session.mode_until)
        self.assertEqual(session.ports[0]["axes"][1], 0.)
        self.assertEqual(len(session.enabled_states()), 2, session.frames)
        self.assertEqual(session.enabled_states()[1]["payload"]["ports"][0]["axes"][1], -0.6, session.frames)
        self.assertEqual(simulator.stops, [(session.id, True)], simulator.stops)


if __name__ == "__main__":
    unittest.main()