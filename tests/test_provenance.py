import unittest
from unittest import mock

from wpilib_agent import provenance


class ProvenanceTests(unittest.TestCase):
    def test_command_redacts_and_bounds_arguments(self):
        value = provenance.command(["java", "token=abc", "x" * 5000])
        self.assertEqual(value["argv"][1], "<redacted>")
        self.assertTrue(value["argv"][2].endswith("<truncated>"))
        self.assertNotIn("abc", value["rendered"])

    def test_jdk_probe_uses_sanitized_environment(self):
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stderr=b'version "17.0.1"', stdout=b"")
            provenance._jdk("/java")
            self.assertEqual(set(run.call_args.kwargs["env"]), {"PATH"})

    def test_stage_uses_supplied_start_time(self):
        run = mock.Mock()
        run._manifest = {"metadata": {}}
        entry = provenance.stage(run, "x", {}, started_ns=1, started_at="before")
        self.assertEqual(entry["started_at"], "before")
        self.assertGreaterEqual(entry["duration_ns"], 0)


if __name__ == "__main__":
    unittest.main()