import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest

from wpilib_agent.telemetry import _BoundedCaptureQueue, _CaptureWriter
from wpilib_agent.workspace import OperationError


class _FakeRun:
    def __init__(self, root, *, fail_quota=False):
        self.run_id = "run"
        self.root = Path(root)
        self.checks = []
        self.writes = []
        self.registrations = []
        self.updates = []
        self.thread_ids = []
        self.fail_quota = fail_quota
        self.active = True

    def _live(self):
        if not self.active:
            raise OperationError("RUN_NOT_OWNED", "Run is closed")

    def file(self, relative):
        self._live()
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def check_quota(self, additional_bytes=0):
        self._live()
        self.checks.append(additional_bytes)
        self.thread_ids.append(threading.get_ident())
        if self.fail_quota:
            raise OperationError("QUOTA_EXCEEDED", "quota exhausted")

    def write(self, relative, content, *, media_type="application/octet-stream"):
        self._live()
        data = content.encode("utf-8") if isinstance(content, str) else content
        self.thread_ids.append(threading.get_ident())
        self.writes.append((relative, data))
        path = self.file(relative)
        with path.open("xb") as stream:
            stream.write(data)
        return self.register(relative, media_type=media_type)

    def register(self, relative, *, media_type="application/octet-stream"):
        self._live()
        path = self.file(relative)
        self.registrations.append((relative, media_type, path.stat().st_size))
        return {"artifact_id": "artifact", "path": relative, "size_bytes": path.stat().st_size,
                "media_type": media_type}

    def update(self, **metadata):
        self._live()
        self.updates.append(metadata)
        return metadata


class CaptureWriterTests(unittest.TestCase):
    def test_queue_is_bounded_and_fifo(self):
        queue = _BoundedCaptureQueue(max_items=2, max_bytes=20)
        self.assertTrue(queue.put("first", 5))
        self.assertTrue(queue.put("second", 5))
        self.assertFalse(queue.put("third", 5))
        self.assertEqual(queue.get(), ("first", 5))
        queue.complete(5)
        self.assertTrue(queue.put("third", 5))
        self.assertEqual(queue.get(), ("second", 5))

    def test_small_payloads_stay_in_their_row_without_extra_files(self):
        with tempfile.TemporaryDirectory() as directory:
            run = _FakeRun(directory)
            writer = _CaptureWriter(run, "captures/inline.jsonl", "inline", ["/x"], 0)
            writer.start()
            writer.wait_ready()
            payload = bytes(range(24))
            self.assertTrue(writer.submit((json.dumps({"kind": "sample", "seq": 1}) + "\n").encode(), payload))
            writer.close({"partial": False, "error": None, "filtered": {}, "possible_upstream_loss": False})
            writer.join()
            rows = [json.loads(line) for line in run.file("captures/inline.jsonl").read_text().splitlines()]
            raw = next(row for row in rows if row["kind"] == "sample")["raw"]
            self.assertEqual(base64.b64decode(raw["data"]), payload)
            self.assertEqual(raw["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(run.writes, [])

    def test_writer_commits_rows_and_blobs_in_fifo_order(self):
        with tempfile.TemporaryDirectory() as directory:
            run = _FakeRun(directory)
            writer = _CaptureWriter(run, "captures/capture.jsonl", "capture", ["/topic"], 1)
            writer.start()
            writer.wait_ready()
            self.assertTrue(writer.submit((json.dumps({"kind": "sample", "seq": 1}) + "\n").encode()))
            self.assertTrue(writer.submit((json.dumps({"kind": "sample", "seq": 2}) + "\n").encode(), b"raw" * 1024))
            writer.close({"partial": False, "error": None, "filtered": {},
                          "possible_upstream_loss": False, "backpressure": False})
            result = writer.join()
            run.active = False

            artifact = Path(directory) / result["artifact"]["path"]
            rows = [json.loads(line) for line in artifact.read_text().splitlines()]
            samples = [row for row in rows if row["kind"] == "sample"]
            self.assertEqual([row["seq"] for row in samples], [1, 2])
            self.assertEqual(samples[1]["raw"]["path"], "captures/blobs/" + samples[1]["raw"]["sha256"])
            self.assertEqual(run.writes[0][0], samples[1]["raw"]["path"])
            self.assertEqual(len(set(run.thread_ids)), 1)
            self.assertNotIn(threading.get_ident(), run.thread_ids)
            self.assertEqual(len(run.checks), len(rows))
            self.assertIn(("captures/capture.jsonl", "application/x-ndjson", artifact.stat().st_size),
                          run.registrations)
            self.assertTrue(any(path == samples[1]["raw"]["path"] for path, _, _ in run.registrations))

    def test_writer_failure_is_fail_closed_and_joined(self):
        with tempfile.TemporaryDirectory() as directory:
            run = _FakeRun(directory, fail_quota=True)
            writer = _CaptureWriter(run, "captures/capture.jsonl", "capture", ["/topic"], 1)
            writer.start()
            with self.assertRaises(OperationError) as raised:
                writer.wait_ready()
            self.assertEqual(raised.exception.code, "QUOTA_EXCEEDED")
            writer.close({"partial": True, "error": "QUOTA_EXCEEDED", "filtered": {},
                          "possible_upstream_loss": False, "backpressure": False})
            writer.join()
            self.assertIsNotNone(writer.failure)
            self.assertEqual(writer.failure.code, "QUOTA_EXCEEDED")
            self.assertFalse(writer._thread.is_alive())
