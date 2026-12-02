import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from wpilib_agent.cli import dispatch


def run_cli(*args, input_text=None):
    return subprocess.run([sys.executable, "-m", "wpilib_agent", *map(str, args)],
                          input=input_text, capture_output=True, text=True)

class VendorAcquisitionTests(unittest.TestCase):
    def test_fetches_all_coordinates_and_surfaces_partial_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            args = argparse.Namespace(command="vendor-artifact", project=Path(temp), cache=Path(temp),
                                      name="Motion", classifier="sources")
            artifacts = [
                {"url": "https://example.org/first.jar", "library": "Motion", "version": "1.0", "classifier": "sources", "coordinate": "org.example:first:1.0"},
                {"url": "https://example.org/second.jar", "library": "Motion", "version": "2.0", "classifier": "sources", "coordinate": "org.example:second:2.0"},
            ]
            with patch("wpilib_agent.project.inspect_project", return_value={}), patch(
                "wpilib_agent.vendors.research_vendor", return_value={"artifacts": artifacts}
            ), patch("wpilib_agent.knowledge.KnowledgeStore") as store:
                store.return_value.ingest_archive.side_effect = [{"snapshot_id": 1}, ValueError("unpublished")]
                result = dispatch(args)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"]["code"], "DEPENDENCY_RESOLUTION")
            details = result["error"]["details"]
            self.assertEqual([a["artifact"]["coordinate"] for a in details["acquired"]], ["org.example:first:1.0"])
            self.assertEqual([a["coordinate"] for a in details["failures"]], ["org.example:second:2.0"])


class CLIContractTests(unittest.TestCase):
    def test_invalid_cli_args_are_json_on_stdout_with_exit_two(self):
        result = run_cli("inspect")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "")
        body = json.loads(result.stdout)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "INVALID_ARGUMENT")

    def test_help_remains_normal(self):
        result = run_cli("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("usage:", result.stdout.lower())
        self.assertEqual(result.stderr, "")

    def test_partial_acquisition_is_failure_envelope_with_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp:
            script = """
import sys
from unittest.mock import patch
from wpilib_agent.cli import main
items = [
 {"url":"https://example.org/first.jar","library":"Motion","version":"1.0","classifier":"sources","coordinate":"org.example:first:1.0"},
 {"url":"https://example.org/second.jar","library":"Motion","version":"2.0","classifier":"sources","coordinate":"org.example:second:2.0"},
]
with patch("wpilib_agent.project.inspect_project", return_value={}), \\
     patch("wpilib_agent.vendors.research_vendor", return_value={"artifacts":items}), \\
     patch("wpilib_agent.knowledge.KnowledgeStore") as store:
    store.return_value.ingest_archive.side_effect = [{"snapshot_id":1}, ValueError("unpublished")]
    raise SystemExit(main(["vendor-artifact", sys.argv[1], "Motion"]))
"""
            result = subprocess.run([sys.executable, "-c", script, temp], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "")
        body = json.loads(result.stdout)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "DEPENDENCY_RESOLUTION")
        self.assertEqual(len(body["error"]["details"]["acquired"]), 1)
        self.assertEqual(len(body["error"]["details"]["failures"]), 1)

    def test_unknown_project_is_json_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / "missing"
            result = run_cli("vendor-research", missing, "Motion")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "")
        body = json.loads(result.stdout)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "INVALID_ARGUMENT")

    def test_shell_invalid_lines_stay_one_json_record_each(self):
        result = run_cli("shell", input_text='not json\n["inspect","--help"]\n')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(json.loads(lines[1])["error"]["code"], "INVALID_ARGUMENT")
        self.assertNotIn("usage:", result.stdout.lower())

    def test_generic_exception_is_json_failure_on_stdout(self):
        script = """
from unittest.mock import patch
from wpilib_agent.cli import main
with patch("wpilib_agent.cli.dispatch", side_effect=RuntimeError("boom")):
    raise SystemExit(main(["inventory"]))
"""
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "")
        body = json.loads(result.stdout)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "UNKNOWN_PROCESS_FAILURE")
        self.assertEqual(body["error"]["details"]["exception_message"], "boom")
 
if __name__ == "__main__":
    unittest.main()
