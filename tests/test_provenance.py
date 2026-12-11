import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from wpilib_agent import provenance
from wpilib_agent.artifacts import ArtifactStore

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
        run.file.return_value = Path("/tmp/provenance-test.json")
        run.write.return_value = {"path": "provenance/test.json", "size_bytes": 2}
        entry = provenance.stage(run, "x", {}, started_ns=1, started_at="before")
        self.assertEqual(entry["started_at"], "before")
        self.assertGreaterEqual(entry["duration_ns"], 0)

    def test_stage_retains_detail_as_artifact_and_manifest_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            with ArtifactStore(project, data_dir=root / "data") as store:
                with store.create() as run:
                    snapshot = {"schema_version": 1, "workspace": str(project)}
                    entry = provenance.stage(run, "launch", snapshot, started_ns=1, started_at="before")
                    reference = run._manifest["metadata"]["stages"][0]["provenance"]
                    self.assertEqual(entry["provenance"], snapshot)
                    self.assertEqual(reference["sha256"], provenance.hashlib.sha256(
                        json.dumps(entry, separators=(",", ":")).encode()).hexdigest())
                    detail = json.loads((run.path / reference["path"]).read_text())
                    self.assertEqual(detail, entry)


if __name__ == "__main__":
    unittest.main()