import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wpilib_agent.artifacts import ArtifactStore, RUN_BYTES, WORKSPACE_BYTES
from wpilib_agent.workspace import OperationError


class ArtifactStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.workspace = self.base / "project"
        self.workspace.mkdir()
        self.data = self.base / "data"
        self.store = ArtifactStore(self.workspace, data_dir=self.data)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def error_code(self, callable_, code):
        with self.assertRaises(OperationError) as caught:
            callable_()
        self.assertEqual(caught.exception.code, code)

    def test_rejects_artifact_traversal(self):
        run = self.store.create()
        for path in ("../outside", "nested/../../outside", "/absolute"):
            self.error_code(lambda path=path: run.file(path), "INVALID_ARGUMENT")

    def test_rejects_symlinks_and_nonregular_files(self):
        run = self.store.create()
        outside = self.base / "outside"
        outside.write_text("private")
        link = run.path / "link"
        link.symlink_to(outside)
        self.error_code(lambda: run.file("link"), "SECURITY_DENIAL")
        self.error_code(lambda: self.store.resolve_file(link), "SECURITY_DENIAL")
        link.unlink()
        registered = run.path / "registered.txt"
        registered.write_text("evidence")
        run.register("registered.txt")
        registered.unlink()
        registered.symlink_to(outside)
        self.error_code(lambda: self.store.list(run.run_id), "SECURITY_DENIAL")
        registered.unlink()

        fifo = run.path / "pipe"
        if hasattr(os, "mkfifo"):
            os.mkfifo(fifo)
            self.error_code(lambda: run.register("pipe"), "SECURITY_DENIAL")
            self.error_code(lambda: self.store.purge(), "SECURITY_DENIAL")
            fifo.unlink()

    def test_manifest_traversal_is_rejected(self):
        run = self.store.create()
        (run.path / "evidence.txt").write_text("ok")
        run.register("evidence.txt")
        manifest_path = run.path / "run_manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["artifacts"][0]["path"] = "../outside"
        manifest_path.write_text(json.dumps(manifest))
        self.error_code(lambda: self.store.list(run.run_id), "SECURITY_DENIAL")

    def test_interrupted_owner_is_recovered_without_revival(self):
        run = self.store.create(metadata={"marker": "process-owned"})
        run_id = run.run_id
        run.write("result.txt", b"evidence")
        # Simulate a dead owner by releasing its process-held lock.
        run._lock.close()
        self.error_code(lambda: run.write("again.txt", b"no"), "RUN_NOT_OWNED")
        self.store._owned.pop(run_id)
        recovered = ArtifactStore(self.workspace, data_dir=self.data)
        try:
            result = recovered.list(run_id)
            self.assertEqual(result["state"], "interrupted")
            self.assertTrue(result["partial"])
            self.assertNotIn(run_id, recovered._owned)
            self.error_code(lambda: run.write("again.txt", b"no"), "RUN_NOT_OWNED")
        finally:
            recovered.close()

    def test_purge_refuses_active_run_and_removes_terminal_runs(self):
        active = self.store.create()
        active.write("active.txt", b"keep")
        outcome = self.store.purge()
        self.assertEqual(outcome["purged_run_ids"], [])
        self.assertEqual(self.store.list(active.run_id)["state"], "active")

        active.finish("completed")
        outcome = self.store.purge()
        self.assertIn(active.run_id, outcome["purged_run_ids"])
        self.error_code(lambda: self.store.list(active.run_id), "ARTIFACT_NOT_FOUND")

    def test_run_and_workspace_quotas_are_enforced_with_small_limits(self):
        run = self.store.create()
        with patch("wpilib_agent.artifacts.RUN_BYTES", 512), \
             patch("wpilib_agent.artifacts.WORKSPACE_BYTES", WORKSPACE_BYTES):
            self.error_code(lambda: run.write("too-large.bin", b"x" * 512), "QUOTA_EXCEEDED")
        self.assertTrue(run._manifest["partial"])
        self.assertFalse((run.path / "too-large.bin").exists())
        run.finish("failed", partial=True)

        other = self.store.create()
        with patch("wpilib_agent.artifacts.WORKSPACE_BYTES", 1), \
             patch("wpilib_agent.artifacts.RUN_BYTES", RUN_BYTES):
            self.error_code(lambda: other.check_quota(1), "QUOTA_EXCEEDED")
        other.finish("failed", partial=True)

    def test_retention_quota_evicts_old_terminal_run_only(self):
        first = self.store.create()
        first_id = first.run_id
        first.finish("completed")
        first_manifest = first.path / "run_manifest.json"
        value = json.loads(first_manifest.read_text())
        value["finished_at"] = "2000-01-01T00:00:00+00:00"
        first_manifest.write_text(json.dumps(value))
        second = self.store.create()
        second.finish("completed")
        with patch("wpilib_agent.artifacts.TERMINAL_RUNS", 1):
            self.store.create()
        self.error_code(lambda: self.store.list(first_id), "ARTIFACT_NOT_FOUND")
        self.store.close()


if __name__ == "__main__":
    unittest.main()
