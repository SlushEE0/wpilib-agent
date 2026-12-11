import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pydantic import ValidationError

from wpilib_agent.cli import _validation_fields
from wpilib_agent.experiments import Scenario


SCENARIO = {
    "name": "pov-error",
    "duration_s": 1.0,
    "inputs": [{"kind": "hid", "at_s": 0.1, "port": 0, "povs": {"8": 540}}],
    "observe": ["/AdvantageKit/RealOutputs/Drive/RequestedSpeeds"],
    "assertions": [],
}


class ValidationFieldsTests(unittest.TestCase):
    def test_validation_fields_are_json_serializable(self):
        with mock.patch("wpilib_agent.experiments.native.pov_limit", return_value=8):
            with self.assertRaises(ValidationError) as captured:
                Scenario.model_validate(SCENARIO)
        fields = _validation_fields(captured.exception)
        self.assertTrue(fields)
        for field in fields:
            self.assertIsInstance(field["path"], list)
            self.assertIsInstance(field["message"], str)
        json.dumps(fields)


class StandaloneExperimentErrorTests(unittest.TestCase):
    def test_invalid_pov_scenario_reports_invalid_argument_on_stdout(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            scenario = directory / "scenario.json"
            scenario.write_text(json.dumps(SCENARIO), encoding="utf-8")
            script = (
                "import sys\n"
                "from unittest.mock import patch, AsyncMock\n"
                "from wpilib_agent.cli import main\n"
                "with patch('wpilib_agent.cli._service') as service, "
                "patch('wpilib_agent.experiments.native.pov_limit', return_value=8):\n"
                "    service.return_value.artifacts.return_value.resolve_file = lambda path: path\n"
                "    service.return_value.close = AsyncMock()\n"
                "    service.return_value.invoke = AsyncMock()\n"
                "    result = main(['sim', 'experiment', '--project', sys.argv[1],"
                " '--allow-execution', '--file', sys.argv[2]])\n"
                "    service.return_value.invoke.assert_not_awaited()\n"
                "    raise SystemExit(result)\n"
            )
            result = subprocess.run(
                [sys.executable, "-c", script, temp, str(scenario)],
                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "")
        body = json.loads(result.stdout)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "INVALID_ARGUMENT")
        self.assertTrue(body["error"]["details"]["fields"])


if __name__ == "__main__":
    unittest.main()