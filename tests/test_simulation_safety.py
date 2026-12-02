import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from wpilib_agent.simulation import Session, Simulator, neutral, patched_port
from wpilib_agent.workspace import OperationError


class SimulationSafetyTests(unittest.IsolatedAsyncioTestCase):
    def make_simulator(self):
        run = SimpleNamespace(run_id="01234567-89ab-cdef-0123-456789abcdef")
        session = Session(run)
        session.state = "READY"
        jobs, store = Mock(), Mock()
        simulator = Simulator(jobs, store)
        simulator.current = session
        simulator.sessions[session.id] = session
        return simulator, session, jobs, store

    async def test_reservation_sets_neutral_baseline_and_blocks_manual_writer(self):
        simulator, session, _, _ = self.make_simulator()
        session.mode, session.enabled = "teleop", True
        session.ports[0] = patched_port(neutral(0), axes={"1": -.6}, buttons={"1": True})
        session.mode_until = session.hid_until = time.monotonic() + 5
        session.send_state = AsyncMock()

        result = await simulator.reserve(session.id)

        self.assertTrue(result["experiment_reserved"])
        self.assertTrue(session.experiment_reserved)
        self.assertEqual(session.mode, "disabled")
        self.assertFalse(session.enabled)
        self.assertTrue(all(port == neutral(port["port"], port["connected"]) for port in session.ports))
        with self.assertRaises(OperationError) as error:
            await simulator.apply(session.id, port=0, patch={"axes": {"1": .5}})
        self.assertEqual(error.exception.code, "BUSY")
        session.send_state.assert_awaited_once_with(.04)

    async def test_expired_manual_state_is_cleared_before_sparse_patch(self):
        simulator, session, _, _ = self.make_simulator()
        session.mode, session.enabled = "teleop", True
        session.ports[0] = patched_port(neutral(0), axes={"1": -.6}, buttons={"1": True})
        session.mode_until = session.hid_until = time.monotonic() - 1
        session.send_state = AsyncMock(return_value={"cycle_us": 100, "observed": {}})

        await simulator.apply(session.id, port=0, patch={"axes": {"2": .4}})

        self.assertEqual(session.mode, "disabled")
        self.assertFalse(session.enabled)
        self.assertEqual(session.ports[0]["axes"][1], 0.)
        self.assertEqual(session.ports[0]["axes"][2], .4)
        self.assertFalse(any(session.ports[0]["buttons"]))
        session.send_state.assert_awaited_once()

    def test_start_fails_closed_when_prior_cleanup_is_unverified(self):
        simulator, session, jobs, store = self.make_simulator()
        session.state = "FAILED"
        session.process = SimpleNamespace(pid=12345)
        session.cleanup = {"cleanup": {"verified": False}}

        with self.assertRaises(OperationError) as error:
            simulator.start(Path("/unused"))

        self.assertEqual(error.exception.code, "BUSY")
        self.assertIn("termination is unverified", str(error.exception))
        store.create.assert_not_called()
        jobs.start.assert_not_called()

    async def test_listener_and_nt_errors_do_not_skip_process_cleanup(self):
        simulator, session, _, _ = self.make_simulator()
        session.run.path = Path("/nonexistent")
        session.run.update = Mock()
        session.run.finish = Mock()

        class Listener:
            def close(self):
                raise OSError("listener close failed")

            async def wait_closed(self):
                return None

        class Process:
            pid = 42

            def __init__(self):
                self.closed = False

            async def wait(self):
                return {"reason": "exited", "returncode": 0}

            async def close(self):
                self.closed = True
                return {"reason": "exited", "returncode": 0, "cleanup": {"verified": True}}

        class Instance:
            stopped = False

            def stopClient(self):
                self.stopped = True
                raise OSError("client stop failed")

        class Timestamp:
            closed = False

            def close(self):
                self.closed = True

        listener, process, instance, timestamp = Listener(), Process(), Instance(), Timestamp()
        session.listener = listener
        session.process = process
        session.nt = instance
        session.nt_timestamp = timestamp
        ntcore = SimpleNamespace(NetworkTableInstance=SimpleNamespace(destroy=Mock()))

        with patch.dict("sys.modules", {"ntcore": ntcore}):
            status = await simulator._finalize(session, "CANCELLED", None)

        self.assertTrue(instance.stopped)
        self.assertTrue(timestamp.closed)
        ntcore.NetworkTableInstance.destroy.assert_called_once_with(instance)
        self.assertTrue(process.closed)
        self.assertEqual(status["state"], "FAILED")

    async def test_stopped_requires_natural_zero_exit(self):
        simulator, session, _, _ = self.make_simulator()
        session.run.path = Path("/nonexistent")
        session.run.update = Mock()
        session.run.finish = Mock()

        class Process:
            pid = 42

            async def wait(self):
                return {"reason": "exited", "returncode": 1}

            async def close(self):
                return {"reason": "exited", "returncode": 1,
                        "cleanup": {"verified": True}}

        session.process = Process()
        status = await simulator._finalize(session, "STOPPED", None)

        self.assertEqual(status["state"], "FAILED")
        self.assertEqual(status["error"]["code"], "SIM_STALL")
