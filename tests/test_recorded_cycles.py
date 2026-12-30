"""Recorded-cycle evidence: held values, dropped cycles, and conflict handling."""
import json
import struct
import types
import unittest
from unittest import mock

from wpilib_agent import experiments
from wpilib_agent.experiments import CYCLES, OBSERVED, Scenario, _judge_recorded, _recorded
from wpilib_agent.logs import CHASSIS_SCHEMA
from wpilib_agent.simulation import neutral

SPEED = "/RealOutputs/Drive/RequestedSpeeds"
TOPIC = "/AdvantageKit" + SPEED
TYPES = {"/Timestamp": "int64", CYCLES: "int64", OBSERVED: "string", SPEED: "struct:ChassisVelocities",
         "/.schema/struct:ChassisVelocities": "structschema"}


class Clock:
    def at_cycle(self, stamp):
        return {"host_ns": stamp * 1000}


class Adapter:
    """Replay (kind, entry, timestamp, payload) tuples through the adapter surface."""

    def __init__(self, records):
        self.items = records

    def open(self, path):
        return path

    def records(self, reader):
        return iter(self.items)

    def is_start(self, record):
        return record[0] == "start"

    def is_control(self, record):
        return record[0] == "start"

    def get_start_data(self, record):
        return record[3]

    def get_entry(self, record):
        return record[1]

    def get_timestamp(self, record):
        return record[2]

    def get_raw(self, record):
        return record[3]


def log(*, cycles=51, drop=(), speed=lambda n: 0.0, counter=True):
    """Write only changed fields per cycle, as the pinned AdvantageKit writer does."""
    names = {name: index for index, name in enumerate(TYPES)}
    records = [("start", index, 0, types.SimpleNamespace(entry=index, name=name, type=TYPES[name], metadata=""))
               for name, index in names.items()]
    last = {}
    for n in range(cycles):
        if n in drop:
            continue
        values = {"/Timestamp": struct.pack("<q", n), SPEED: struct.pack("<3d", speed(n), 0.0, 0.0),
                  OBSERVED: json.dumps({"ports": [neutral(p) for p in range(6)]}).encode(),
                  "/.schema/struct:ChassisVelocities": CHASSIS_SCHEMA.encode()}
        if counter:
            values[CYCLES] = struct.pack("<q", n + 1)
        for name, raw in values.items():
            if last.get(name) != raw:
                records.append(("data", names[name], n * 20000, raw))
        last = values
    return records


def scenario(low=-0.05, high=0.05):
    return Scenario.model_validate({
        "name": "recorded", "duration_s": 1.0, "inputs": [], "observe": [TOPIC],
        "assertions": [{"name": "request", "type": "range", "topic": TOPIC, "field": "vx", "window_s": [0.2, 0.8],
                        "min": low, "max": high, "unit": "m/s"},
                       {"name": "neutral", "type": "input_zero_after", "port": 0, "window_s": [0.2, 0.8]}]})


class RecordedCycleTests(unittest.TestCase):
    def judge(self, records, *, live=("inconclusive", "inconclusive"), complete=True, model=None):
        model = model or scenario()
        with mock.patch.object(experiments.native, "wpilog", return_value=Adapter(records)):
            recorded = _recorded("robot.wpilog", model.observe, Clock(), 0, model.duration_s)
        return recorded, _judge_recorded(model, recorded, [{"status": s} for s in live],
                                         schedule_complete=complete, clock_uncertainty_s=0.01)

    def test_unchanged_value_is_evidence_at_every_logged_cycle(self):
        recorded, (assertions, status, missing) = self.judge(log())
        self.assertEqual((recorded["cycles"], recorded["lost_cycles"], recorded["complete"]), (51, 0, True))
        self.assertEqual(status, "passed", assertions)
        self.assertEqual(missing, set())

    def test_one_dropped_cycle_is_counted_and_blocks_a_pass(self):
        recorded, (assertions, status, _) = self.judge(log(drop={25}))
        self.assertEqual(recorded["lost_cycles"], 1)
        self.assertEqual(status, "inconclusive")
        self.assertEqual({item["status"] for item in assertions}, {"inconclusive"})

    def test_recorded_violation_fails(self):
        _, (_, status, _) = self.judge(log(speed=lambda n: 1.0 if n == 25 else 0.0))
        self.assertEqual(status, "failed")

    def test_truncated_log_and_incomplete_schedule_are_inconclusive(self):
        self.assertEqual(self.judge(log(cycles=43))[1][1], "inconclusive")
        self.assertEqual(self.judge(log(), complete=False)[1][1], "inconclusive")

    def test_live_failure_blocks_a_recorded_pass(self):
        assertions, status, _ = self.judge(log(), live=("failed", "inconclusive"))[1]
        self.assertEqual(status, "inconclusive")
        self.assertIn("contradicts", assertions[0]["reason"])

    def test_log_without_cycle_counter_is_not_recorded_evidence(self):
        with mock.patch.object(experiments.native, "wpilog", return_value=Adapter(log(counter=False))):
            self.assertIsNone(_recorded("robot.wpilog", [TOPIC], Clock(), 0, 1.0))


if __name__ == "__main__":
    unittest.main()
