"""Behavioral tests use fixture bytes at the network boundary, never the network."""

import hashlib
import io
import json
import sqlite3
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from wpilib_agent import knowledge
from wpilib_agent.knowledge import KnowledgeError, KnowledgeStore


def archive_bytes(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return buffer.getvalue()


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache = Path(self.temp.name)
        self.store = KnowledgeStore(self.cache)
        self.url = "https://example.org/official/source.txt"

    def ingest(self, text, version="2026.2.1", url=None, library="wpilib"):
        raw = text.encode("utf-8") if isinstance(text, str) else text
        with patch.object(knowledge, "_download", return_value=raw):
            return self.store.ingest_url(url or self.url, library, version)

    def ingest_zip(self, files, version="1.0", kind="source", coordinate=None):
        with patch.object(knowledge, "_download", return_value=archive_bytes(files)):
            return self.store.ingest_archive("https://example.org/org/vendor/1.0/vendor-1.0-sources.jar",
                                             "vendor", version, kind, coordinate=coordinate)

    def repo_download(self, files, sha="a" * 40, extra_tree=None, truncated=False):
        entries = []
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            blob = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\x00" + raw).hexdigest()
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob})
        entries.extend(extra_tree or [])
        payload = archive_bytes({"repository-" + sha + "/" + p: c for p, c in files.items()})
        calls = []

        def download(url, max_bytes=knowledge.MAX_DOWNLOAD_BYTES):
            calls.append(url)
            if "/commits/" in url:
                return json.dumps({"sha": sha}).encode()
            if "/git/trees/" in url:
                return json.dumps({"sha": sha, "tree": entries, "truncated": truncated}).encode()
            if url == "https://codeload.github.com/wpilibsuite/allwpilib/zip/" + sha:
                return payload
            raise AssertionError("Unexpected URL: " + url)

        return download, calls

    def test_empty_inventory_and_search_explain_missing_knowledge(self):
        self.assertEqual(self.store.inventory()["document_count"], 0)
        result = self.store.search("CommandScheduler")
        self.assertEqual(result["results"], [])
        self.assertIn("No knowledge indexed", result["message"])
        self.assertEqual(self.store.search("() -- :")["results"], [])

    def test_version_separation_and_library_filters(self):
        self.ingest("CommandScheduler oldBehavior", version="2025.3.2")
        self.ingest("CommandScheduler newBehavior", version="2026.2.1")
        self.ingest("CommandScheduler vendorBehavior", library="vendor")
        old = self.store.search("CommandScheduler", library="wpilib", version="2025.3.2")
        new = self.store.search("CommandScheduler", library="wpilib", version="2026.2.1")
        self.assertEqual(len(old["results"]), 1)
        self.assertIn("oldBehavior", old["results"][0]["text"])
        self.assertEqual(len(new["results"]), 1)
        self.assertIn("newBehavior", new["results"][0]["text"])
        self.assertNotEqual(old["results"][0]["document_id"], new["results"][0]["document_id"])
        self.assertEqual(self.store.inventory()["source_count"], 3)

    def test_actual_qualified_symbol_search_and_numbered_evidence(self):
        source = ["// line {}".format(i) for i in range(1, 126)]
        source[72] = "edu.wpi.first.wpilibj2.command.CommandScheduler.getInstance().run();"
        self.ingest("\n".join(source) + "\n")
        found = self.store.search("edu.wpi.first.wpilibj2.command.CommandScheduler")
        self.assertEqual(len(found["results"]), 1)
        result = found["results"][0]
        self.assertEqual((result["start_line"], result["end_line"]), (61, 120))
        self.assertIn({"number": 73, "text": source[72]}, result["lines"])
        read = self.store.read(result["document_id"], 72, 74)
        self.assertEqual(read["lines"][1], {"number": 73, "text": source[72]})
        self.assertEqual(read["total_lines"], 125)
        self.assertEqual(read["provenance"]["document_sha256"],
                         hashlib.sha256(("\n".join(source) + "\n").encode()).hexdigest())
        self.assertEqual(read["provenance"]["version"], "2026.2.1")
        self.assertEqual(read["provenance"]["url"], self.url)
        self.assertEqual(self.store.read(result["document_id"], 200, 210)["lines"], [])

    def test_natural_language_does_not_interpret_fts_operators(self):
        self.ingest("CommandScheduler OR runs safely")
        found = self.store.search('CommandScheduler OR (runs): "safely" *')
        self.assertEqual(len(found["results"]), 1)
        self.assertEqual(self.store.search("NOT NEAR unknown")["results"], [])
        # OR retrieval may match the literal symbol, but SQL-looking query text
        # must never alter the store or become an executable SQL/FTS program.
        self.assertEqual(len(self.store.search("CommandScheduler'); DROP TABLE documents; --")["results"]), 1)
        self.assertEqual(self.store.inventory()["document_count"], 1)
        with self.assertRaises(KnowledgeError):
            self.store.search("CommandScheduler", limit=0)

    def test_snapshots_are_idempotent_and_old_document_evidence_is_immutable(self):
        first = self.ingest("scheduler original behavior")
        document = self.store.search("original")["results"][0]
        repeated = self.ingest("scheduler original behavior")
        self.assertTrue(repeated["unchanged"])
        self.assertEqual(first["snapshot_id"], repeated["snapshot_id"])
        changed = self.ingest("scheduler replacement behavior")
        self.assertNotEqual(first["snapshot_id"], changed["snapshot_id"])
        self.assertEqual(self.store.search("original")["results"], [])
        self.assertEqual(self.store.read(document["document_id"])["text"], "scheduler original behavior")
        self.assertEqual(self.store.inventory()["snapshot_count"], 2)
        self.assertEqual(self.store.inventory()["document_count"], 1)
        # Snapshots survive constructing a fresh store/connection.
        self.assertEqual(KnowledgeStore(self.cache).search("replacement")["results"][0]["text"],
                         "scheduler replacement behavior")

    def test_failed_download_and_bad_archive_preserve_previous_index(self):
        first = self.ingest("scheduler reliable evidence")
        with patch.object(knowledge, "_download", side_effect=KnowledgeError("network unavailable")):
            with self.assertRaisesRegex(KnowledgeError, "network unavailable"):
                self.store.ingest_url(self.url, "wpilib", "2026.2.1")
        with patch.object(knowledge, "_download", return_value=b"not a zip"):
            with self.assertRaises(KnowledgeError):
                self.store.ingest_archive("https://example.org/source.jar", "vendor", "1.0")
        self.assertEqual(self.store.inventory()["sources"][0]["snapshot_id"], first["snapshot_id"])
        self.assertEqual(len(self.store.search("reliable")["results"]), 1)
        self.assertEqual(self.store.inventory()["source_count"], 1)

    def test_transaction_failure_preserves_previous_snapshot(self):
        first = self.ingest("transaction old evidence")
        with sqlite3.connect(str(self.store.database)) as db:
            db.execute("CREATE TRIGGER fixture_failure BEFORE INSERT ON documents "
                       "WHEN NEW.content LIKE '%replacement%' BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
        with self.assertRaisesRegex(KnowledgeError, "previous snapshot preserved"):
            self.ingest("transaction replacement evidence")
        inventory = self.store.inventory()
        self.assertEqual(inventory["snapshot_count"], 1)
        self.assertEqual(inventory["sources"][0]["snapshot_id"], first["snapshot_id"])
        self.assertEqual(len(self.store.search("old")["results"]), 1)

    def test_repository_ingests_all_text_families_not_a_curated_subset(self):
        files = {
            "wpilibj/src/main/java/RobotBase.java": "class RobotBase { /* RobotBaseEvidence */ }",
            "wpimath/src/main/native/cpp/Math.cpp": "// NativeEvidence\nint value;",
            "wpilibc/src/main/native/include/Robot.h": "// HeaderEvidence",
            "wpilibj/src/test/java/SchedulerTest.java": "// TestEvidence scheduler",
            "wpilibjExamples/src/main/java/examples/Robot.java": "// ExampleEvidence",
            "docs/design.rst": "DocumentationEvidence\n=====================",
            "build.gradle": "// BuildEvidence",
            "LICENSE": "LicenseEvidence permission granted",
            ".github/workflows/build.yml": "# WorkflowEvidence",
            "extensionless": "ExtensionlessEvidence",
            "generated/SomeOutput.java": "// GeneratedEvidence do not edit",
            "binary.png": b"\x89PNG\x00\xff",
            "asset.lfs": "version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 4\n",
        }
        downloader, calls = self.repo_download(files, extra_tree=[
            {"path": "thirdparty/submodule", "type": "commit", "mode": "160000", "sha": "b" * 40}])
        with patch.object(knowledge, "_download", side_effect=downloader):
            result = self.store.sync_repo("wpilibsuite/allwpilib", "refs/tags/v2026.2.1", "wpilib", "2026.2.1")
        self.assertEqual(result["coverage"]["indexed"], 11)
        self.assertEqual(result["coverage"]["skipped"]["binary_or_non_utf8"], 1)
        self.assertEqual(result["coverage"]["skipped"]["git_lfs_pointer"], 1)
        self.assertEqual(result["coverage"]["skipped"]["submodule"], 1)
        self.assertEqual(result["coverage"]["generated_candidates_included"], 1)
        for token in ("RobotBaseEvidence", "NativeEvidence", "HeaderEvidence", "TestEvidence", "ExampleEvidence",
                      "DocumentationEvidence", "BuildEvidence", "LicenseEvidence", "WorkflowEvidence",
                      "ExtensionlessEvidence", "GeneratedEvidence"):
            with self.subTest(token=token):
                evidence = self.store.search(token)["results"]
                self.assertEqual(len(evidence), 1)
                self.assertEqual(evidence[0]["provenance"]["commit"], "a" * 40)
                self.assertIn("/blob/" + "a" * 40 + "/", evidence[0]["provenance"]["document_url"])
        self.assertIn("refs%2Ftags%2Fv2026.2.1", calls[0])
        self.assertEqual(calls[-1], "https://codeload.github.com/wpilibsuite/allwpilib/zip/" + "a" * 40)

    def test_truncated_tree_never_silently_partially_indexes(self):
        downloader, calls = self.repo_download({"LICENSE": "permission"}, truncated=True)
        with patch.object(knowledge, "_download", side_effect=downloader):
            with self.assertRaisesRegex(KnowledgeError, "incomplete"):
                self.store.sync_repo("wpilibsuite/allwpilib", "main", "wpilib", "")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.store.inventory()["source_count"], 0)

    def test_repository_archive_and_blob_hash_must_match_resolved_tree(self):
        files = {"Robot.java": "class Robot {}"}
        downloader, _ = self.repo_download(files)

        def mismatched(url, max_bytes=knowledge.MAX_DOWNLOAD_BYTES):
            if "codeload.github.com" in url:
                return archive_bytes({"root/Robot.java": "class DifferentRobot {}"})
            return downloader(url, max_bytes)

        with patch.object(knowledge, "_download", side_effect=mismatched):
            with self.assertRaisesRegex(KnowledgeError, "hash mismatch"):
                self.store.sync_repo("wpilibsuite/allwpilib", "main", "wpilib", "")
        self.assertEqual(self.store.inventory()["source_count"], 0)

    def test_wpilib_pins_exact_tag_and_never_guesses_docs_branch(self):
        with patch.object(self.store, "sync_repo", return_value={"snapshot_id": 1}) as sync:
            result = self.store.sync_wpilib("2026.2.1")
            sync.assert_called_once_with("wpilibsuite/allwpilib", "refs/tags/v2026.2.1", "wpilib", "2026.2.1",
                                         compatibility="exact source version", authority="verified")
            self.assertIsNone(result["docs"])
        with patch.object(self.store, "sync_repo", return_value={"snapshot_id": 2}) as sync:
            result = self.store.sync_wpilib("2026.2.1", "main")
            self.assertEqual(sync.call_count, 2)
            self.assertEqual(sync.call_args.args, ("wpilibsuite/wpilib-docs", "main", "wpilib-docs", ""))
            self.assertEqual(sync.call_args.kwargs, {"compatibility": "unknown"})
            self.assertIn("unknown", result["docs_status"])
        with self.assertRaises(KnowledgeError):
            self.store.sync_wpilib("2026")

    def test_archive_retains_license_and_exact_coordinate_provenance(self):
        coordinate = {"groupId": "org.vendor", "artifactId": "api", "version": "1.0"}
        result = self.ingest_zip({"org/vendor/Api.java": "// VendorApiEvidence",
                                  "META-INF/LICENSE": "Redistribution permission LicenseEvidence"},
                                 coordinate=coordinate)
        self.assertEqual(result["provenance"]["coordinate"], coordinate)
        self.assertEqual(result["provenance"]["version"], "1.0")
        self.assertEqual(result["provenance"]["compatibility"], "unknown")
        self.assertEqual(result["coverage"]["indexed"], 2)
        evidence = self.store.search("LicenseEvidence")["results"][0]
        self.assertEqual(evidence["provenance"]["path"], "META-INF/LICENSE")
        self.assertEqual(evidence["provenance"]["coordinate"], coordinate)

    def test_archive_html_javadoc_is_rendered_with_links_not_script(self):
        result = self.ingest_zip({"org/vendor/Api.html":
                                 '<html><body><h1>VendorJavadocEvidence</h1><p>run()</p>'
                                 '<script>maliciousNeverIndex</script>'
                                 '<a href="../Guide.html">Guide</a></body></html>'}, kind="javadoc")
        self.assertEqual(result["provenance"]["kind"], "javadoc")
        found = self.store.search("VendorJavadocEvidence")["results"][0]
        self.assertEqual(found["provenance"]["document_kind"], "html")
        self.assertIn("Guide.html", found["text"])
        self.assertEqual(self.store.search("maliciousNeverIndex")["results"], [])

    def test_html_url_captures_text_and_links_plain_text_stays_exact(self):
        self.ingest('<html><body><p>OfficialEvidence &amp; behavior.</p>'
                    '<a href="../guide.html">Guide</a><style>hiddenStyle</style>'
                    '<script>hiddenScript</script></body></html>', url="https://example.org/docs/api.html")
        found = self.store.search("OfficialEvidence")["results"][0]
        self.assertIn("OfficialEvidence & behavior.", found["text"])
        self.assertIn("https://example.org/guide.html", found["text"])
        self.assertEqual(found["provenance"]["line_basis"], "stored rendered text")
        self.assertEqual(self.store.search("hiddenScript")["results"], [])
        self.assertEqual(self.store.search("hiddenStyle")["results"], [])
        self.ingest("# Markdown\n\n    code();\n", url="https://example.org/readme.md")
        document = self.store.search("Markdown")["results"][0]
        self.assertEqual(self.store.read(document["document_id"])["text"], "# Markdown\n\n    code();")

    def test_unsafe_archives_are_rejected_without_extracting(self):
        for name in ("../escape.java", "/absolute.java", "C:/escape.java", "dir/../../escape.java",
                     "dir\\escape.java", "dir/./escape.java"):
            with self.subTest(name=name):
                with self.assertRaises(KnowledgeError):
                    self.ingest_zip({name: "UnsafeEvidence"})
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            entry = zipfile.ZipInfo("linked.java")
            entry.create_system = 3
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(entry, "../../escape")
        with patch.object(knowledge, "_download", return_value=buffer.getvalue()):
            with self.assertRaisesRegex(KnowledgeError, "links"):
                self.store.ingest_archive("https://example.org/source.jar", "vendor", "1.0")
        self.assertEqual(self.store.inventory()["source_count"], 0)
        self.assertFalse((self.cache.parent / "escape.java").exists())

    def test_duplicate_archive_paths_are_rejected(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("a//Api.java", "original")
            archive.writestr("a/Api.java", "replacement")
        with patch.object(knowledge, "_download", return_value=buffer.getvalue()):
            with self.assertRaisesRegex(KnowledgeError, "Duplicate"):
                self.store.ingest_archive("https://example.org/source.jar", "vendor", "1.0")

    def test_oversize_and_binary_coverage_is_explicit(self):
        with patch.object(knowledge, "MAX_DOCUMENT_BYTES", 32):
            result = self.ingest_zip({"LICENSE": "LicenseEvidence", "huge.java": "x" * 33,
                                      "binary.class": b"\xca\xfe\xba\xbe\x00"})
        coverage = result["coverage"]
        self.assertEqual(coverage["entries"], 3)
        self.assertEqual(coverage["indexed"], 1)
        self.assertEqual(coverage["skipped"]["oversize"], 1)
        self.assertEqual(coverage["skipped"]["binary_or_non_utf8"], 1)
        self.assertIn({"path": "huge.java", "reason": "oversize"}, coverage["gaps"])
        with patch.object(knowledge, "MAX_EXPANDED_BYTES", 8):
            with self.assertRaisesRegex(KnowledgeError, "expanded size"):
                self.ingest_zip({"a.txt": "a" * 9})
        with patch.object(knowledge, "MAX_ARCHIVE_ENTRIES", 1):
            with self.assertRaisesRegex(KnowledgeError, "entry count"):
                self.ingest_zip({"a.txt": "a", "b.txt": "b"})

    def test_no_execution_of_source_content(self):
        marker = self.cache / "must-not-exist"
        self.ingest_zip({"build.gradle": "throw new RuntimeException('Do not execute');",
                         "payload.py": "from pathlib import Path\nPath({!r}).touch()".format(str(marker)),
                         "LICENSE": "UnexecutedEvidence"})
        self.assertFalse(marker.exists())
        self.assertEqual(self.store.inventory()["document_count"], 3)

    def test_non_https_and_invalid_identifiers_fail_before_network(self):
        with patch.object(knowledge, "_download") as download:
            for url in ("http://example.org/a", "file:///etc/passwd", "https://user:pass@example.org/a"):
                with self.subTest(url=url):
                    with self.assertRaises(KnowledgeError):
                        self.store.ingest_url(url, "vendor")
            for repo in ("https://github.com/wpilibsuite/allwpilib", "../allwpilib", "owner/repo/extra"):
                with self.subTest(repo=repo):
                    with self.assertRaises(KnowledgeError):
                        self.store.sync_repo(repo, "main", "wpilib", "")
            download.assert_not_called()

    def test_read_rejects_bad_ranges_and_unknown_ids(self):
        self.ingest("ReadEvidence")
        document_id = self.store.search("ReadEvidence")["results"][0]["document_id"]
        for start, end in ((0, 2), (3, 2), (1, 2001), (True, 2)):
            with self.subTest(start=start, end=end):
                with self.assertRaises(KnowledgeError):
                    self.store.read(document_id, start, end)
        with self.assertRaisesRegex(KnowledgeError, "Unknown"):
            self.store.read(99999)


class DownloadTests(unittest.TestCase):
    class Response:
        def __init__(self, chunks, length=None, url="https://example.org/source"):
            self.chunks = iter(chunks)
            self.headers = {} if length is None else {"Content-Length": str(length)}
            self.url = url

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return self.url

        def read1(self, amount):
            return next(self.chunks, b"")

    def download_response(self, response, limit=10):
        with patch.object(knowledge.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = response
            result = knowledge._download("https://example.org/source", max_bytes=limit)
            self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], knowledge.NETWORK_TIMEOUT)
            return result

    def test_download_accepts_complete_bytes_and_sets_timeout(self):
        self.assertEqual(self.download_response(self.Response([b"source"], 6)), b"source")

    def test_download_rejects_declared_and_streamed_oversize(self):
        with self.assertRaisesRegex(KnowledgeError, "exceeds"):
            self.download_response(self.Response([], 11))
        with self.assertRaisesRegex(KnowledgeError, "exceeds"):
            self.download_response(self.Response([b"123456", b"78901"]))

    def test_download_rejects_incomplete_and_insecure_responses(self):
        with self.assertRaisesRegex(KnowledgeError, "Incomplete"):
            self.download_response(self.Response([b"short"], 8))
        with self.assertRaisesRegex(KnowledgeError, "HTTPS"):
            self.download_response(self.Response([], url="http://example.org/source"))

    def test_download_errors_are_clear_and_https_redirects_are_required(self):
        with patch.object(knowledge.urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = TimeoutError("fixture timeout")
            with self.assertRaisesRegex(KnowledgeError, "Download failed.*fixture timeout"):
                knowledge._download("https://example.org/source")
        request = knowledge.urllib.request.Request("https://example.org/source")
        with self.assertRaises(KnowledgeError):
            knowledge._HTTPSRedirect().redirect_request(request, None, 302, "Found", {}, "http://example.org/a")
        with self.assertRaisesRegex(KnowledgeError, "Cross-origin redirect denied"):
            knowledge._HTTPSRedirect().redirect_request(request, None, 302, "Found", {}, "https://mirror.example/source")

    def test_download_enforces_wall_deadline(self):
        with patch.object(knowledge.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = self.Response([b"abc"])
            with patch.object(knowledge.time, "monotonic", side_effect=[0, knowledge.DOWNLOAD_DEADLINE + 1]):
                with self.assertRaisesRegex(KnowledgeError, "deadline"):
                    knowledge._download("https://example.org/source")


if __name__ == "__main__":
    unittest.main()
