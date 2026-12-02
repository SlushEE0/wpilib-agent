"""Evaluation infrastructure behavior, not semantic-success proxies."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def load_eval(name):
    spec = importlib.util.spec_from_file_location("wpilib_eval_" + name, ROOT / "evals" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load_eval("run")
retrieval = load_eval("retrieval")
java_check = load_eval("java_check")


class AgentEvaluationTests(unittest.TestCase):
    def test_public_cases_and_harnesses_are_preserved(self):
        cases = runner.load_cases()
        self.assertEqual(len(cases), 7)
        self.assertTrue(next(case for case in cases if case.get("implementation")))
        self.assertTrue(hasattr(runner, "file_inventory"))
        self.assertTrue(hasattr(runner, "file_changes"))
        self.assertIn("HeadingCheck", java_check.HARNESS)

    def test_prepare_is_identical_except_for_recorded_arm(self):
        case = {"id": "test", "request": "Review the fixture.", "vendors": ["choreo", "unknown"],
                "files": {"src/main/java/frc/robot/RunRoller.java": "class RunRoller {}"}, "rubric": ["Exact evidence"]}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = root / "baseline", root / "mcp"
            runner.prepare(case, first)
            runner.prepare(case, second)
            for name in ("fixture.json", "prompt.txt", "project/build.gradle", "project/vendordeps/choreo.json",
                         "project/vendordeps/unknown.json", "project/src/main/java/frc/robot/RunRoller.java"):
                self.assertEqual((first / name).read_bytes(), (second / name).read_bytes())
            self.assertIsNone(json.loads((first / "fixture.json").read_text())["arm"])
            with self.assertRaisesRegex(ValueError, "empty"):
                runner.prepare(case, first)

    def test_prompts_do_not_reveal_scoring_or_native_discovery(self):
        cases = json.loads((ROOT / "evals/cases.json").read_text())
        forbidden = ("research the installed", "native capability", "load skill", "mathutil", "anglemodulus", "wpilib_research")
        for case in cases:
            for phrase in forbidden:
                self.assertNotIn(phrase, case["request"].lower())
        implementation = next(case for case in cases if case.get("implementation"))
        self.assertIn("(-pi, pi]", implementation["request"])

    def test_transcript_import_is_observation_not_semantic_score(self):
        events = [
            {"type": "tool_execution_start", "toolName": "host_search", "args": {"query": "autonomous"}},
            {"type": "tool_execution_end", "toolName": "host_search", "result": {"gaps": ["Unknown library"]}},
            {"type": "message_end", "message": {"role": "assistant", "provider": "existing", "model": "model",
             "content": [{"type": "text", "text": "Evidence is missing."}], "stopReason": "stop"}},
        ]
        parsed = runner.parse_transcript("not-json\n" + "\n".join(json.dumps(event) for event in events))
        self.assertEqual(parsed["answer"], "Evidence is missing.")
        self.assertEqual(parsed["assistant_message_count"], 1)
        self.assertEqual(parsed["invalid_json_lines"], [1])
        self.assertEqual(len(parsed["tool_events"]), 2)
        self.assertEqual(parsed["tool_events"][1]["transcript_line"], 3)
        self.assertEqual(parsed["observed_models"][0]["model"], "model")
        self.assertNotIn("passed", parsed)

    def test_assistant_errors_are_not_hidden_by_process_success(self):
        event = {"type": "message_end", "message": {"role": "assistant", "model": "existing/model",
                 "content": [], "stopReason": "error", "errorMessage": "Provider failed"}}
        parsed = runner.parse_transcript(json.dumps(event))
        self.assertEqual(parsed["assistant_errors"], [{"transcript_line": 1, "stop_reason": "error", "error": "Provider failed"}])

    def test_record_imports_host_evidence_without_running_a_model(self):
        case = {"id": "review", "request": "Review.", "vendors": [], "files": {}, "rubric": ["Evidence"]}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run = root / "run"
            runner.prepare(case, run)
            transcript = root / "host.jsonl"
            answer = root / "answer.md"
            event = {"type": "message_end", "message": {"role": "assistant", "model": "configured/model",
                     "content": [{"type": "text", "text": "Human-reviewed evidence."}], "stopReason": "stop"}}
            transcript.write_text(json.dumps(event) + "\n")
            answer.write_text("Human-reviewed evidence.\n")
            args = type("Args", (), {"run": run, "arm": "mcp", "model": "configured/model",
                        "transcript": transcript, "answer": answer, "java_home": None, "wpimath_jar": None})()
            with patch.object(runner.subprocess, "run", side_effect=AssertionError("runner must not execute a model")):
                self.assertEqual(runner.record(args, case), 0)
            result = json.loads((run / "result.json").read_text())
            self.assertEqual(result["arm"], "mcp")
            self.assertEqual(result["model"], "configured/model")
            self.assertTrue(result["rubric_scored"] is False)
            self.assertIsNone(result["automatic_behavior_score"])
            self.assertEqual(result["tool_events"], [])
            self.assertEqual((run / "transcript.jsonl").read_bytes(), transcript.read_bytes())
            self.assertTrue((run / "project-after").is_dir())

    def test_records_added_modified_removed_and_binary_files(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            (project / "remove.txt").write_text("old")
            (project / "change.bin").write_bytes(b"\x00\xff")
            before = runner.file_inventory(project)
            (project / "remove.txt").unlink()
            (project / "change.bin").write_bytes(b"\x00\x01")
            (project / "added.txt").write_text("new")
            changes = runner.file_changes(before, runner.file_inventory(project))
            self.assertEqual({row["path"]: row["change"] for row in changes},
                             {"remove.txt": "removed", "change.bin": "modified", "added.txt": "added"})

    def test_java_prerequisite_failure_never_attempts_subprocess_or_download(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            source = project / "src/main/java/frc/robot/HeadingError.java"
            source.parent.mkdir(parents=True)
            source.write_text("package frc.robot; public final class HeadingError {}")
            output = project / "output"
            output.mkdir()
            with patch.object(java_check.shutil, "which", return_value="java"), patch.object(java_check.subprocess, "run") as process:
                result = java_check.verify(project, output)
            self.assertFalse(result["passed"])
            self.assertEqual(result["status"], "not established")
            process.assert_not_called()
            self.assertFalse(hasattr(java_check, "urllib"))


class RetrievalEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.case = {"id": "concept", "query": "smooth a driver demand", "library": "wpilib", "version": "2026.2.1",
                     "expected": [{"path": "filter/Limiter.java", "symbols": ["calculate"]}]}

    def result(self, version="2026.2.1", text="calculate(double input)"):
        return {"document_id": 7, "start": 1, "end": 3, "text": text,
                "provenance": {"library": "wpilib", "version": version, "path": "filter/Limiter.java", "repo": "wpilibsuite/allwpilib"}}

    def test_symbol_recall_requires_version_and_exact_symbol_not_nearby_path(self):
        scored = retrieval.score_results(self.case, [self.result("2025.3.2"), self.result(text="recalculate(input)"), self.result()])
        self.assertEqual(scored["path_recall_at_k"], 1)
        self.assertEqual(scored["symbol_recall_at_k"], 1)
        self.assertEqual(scored["reciprocal_rank"], 1 / 3)
        path_only = retrieval.score_results(self.case, [self.result(text="class Limiter {}")])
        self.assertEqual(path_only["path_recall_at_k"], 1)
        self.assertEqual(path_only["symbol_recall_at_k"], 0)

    def test_unofficial_fork_is_not_an_official_evidence_hit(self):
        result = self.result()
        result["provenance"]["repo"] = "random/fork"
        self.assertEqual(retrieval.score_results(self.case, [result])["symbol_hits"], 0)

    def test_duplicate_chunks_cannot_inflate_recall(self):
        scored = retrieval.score_results(self.case, [self.result(), self.result()])
        self.assertEqual(scored["symbol_hits"], 1)
        self.assertEqual(scored["symbol_recall_at_k"], 1)

    def test_scopes_query_without_passing_expected_answers_to_search(self):
        store = Mock()
        store.search.return_value = {"results": [self.result()], "retrieval": {"effective_mode": "lexical"}}
        report = retrieval.evaluate(store, [self.case], ["lexical"], 4)
        store.search.assert_called_once_with("smooth a driver demand", library="wpilib", version="2026.2.1", limit=4, mode="lexical")
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["summary"]["lexical"]["symbol_recall_at_k"], 1)

    def test_hybrid_fallback_is_missing_prerequisite_not_quality_claim(self):
        store = Mock()
        store.search.return_value = {"results": [self.result()], "retrieval": {
            "effective_mode": "lexical", "semantic": {"available": False, "state": "missing"}}}
        report = retrieval.evaluate(store, [self.case], ["lexical", "hybrid"], 8)
        self.assertEqual(report["status"], "missing prerequisites")
        self.assertEqual(report["summary"]["lexical"]["symbol_recall_at_k"], 1)
        self.assertIsNone(report["summary"]["hybrid"]["symbol_recall_at_k"])
        self.assertFalse(report["summary"]["hybrid"]["complete"])

    def test_cache_preflight_rejects_wrong_version_and_unofficial_source(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp)
            self.assertTrue(retrieval.prerequisites(cache, [self.case]))
            with sqlite3.connect(cache / "knowledge.sqlite3") as db:
                db.executescript("CREATE TABLE sources(active_snapshot INTEGER); CREATE TABLE snapshots(id INTEGER, library TEXT, version TEXT, metadata TEXT); CREATE TABLE documents(snapshot_id INTEGER, path TEXT, content TEXT);")
                db.execute("INSERT INTO sources VALUES (1)")
                db.execute("INSERT INTO snapshots VALUES (1, 'wpilib', '2025.3.2', ?)", (json.dumps({"repo": "wpilibsuite/allwpilib"}),))
                db.execute("INSERT INTO documents VALUES (1, 'filter/Limiter.java', 'calculate')")
            self.assertTrue(retrieval.prerequisites(cache, [self.case]))
            with sqlite3.connect(cache / "knowledge.sqlite3") as db:
                db.execute("UPDATE snapshots SET version='2026.2.1',metadata=?", (json.dumps({"repo": "random/fork"}),))
            self.assertTrue(retrieval.prerequisites(cache, [self.case]))
            with sqlite3.connect(cache / "knowledge.sqlite3") as db:
                db.execute("UPDATE snapshots SET metadata=?", (json.dumps({"repo": "wpilibsuite/allwpilib"}),))
            self.assertEqual(retrieval.prerequisites(cache, [self.case]), [])


if __name__ == "__main__":
    unittest.main()