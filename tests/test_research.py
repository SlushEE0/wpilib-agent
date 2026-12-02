import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wpilib_agent.knowledge import KnowledgeStore
from wpilib_agent.research import project_context, research


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "robot"
        self.project.mkdir()
        (self.project / "build.gradle").write_text("plugins { id 'edu.wpi.first.GradleRIO' version '2026.2.1' }\n")
        self.store = KnowledgeStore(self.root / "cache")

    def ingest(self, text, library, version, filename="contract.md"):
        with patch("wpilib_agent.knowledge._download", return_value=text.encode()):
            self.store.ingest_url("https://official.example/" + library + "/" + version + "/" + filename,
                                  library, version)

    def vendor(self, version="2026.0.2"):
        directory = self.project / "vendordeps"
        directory.mkdir(exist_ok=True)
        (directory / "arbitrary.json").write_text(json.dumps({
            "name": "ChoreoLib", "version": version, "frcYear": "2026",
            "uuid": "12345678-90ab-cdef-1234-567890abcdef",
            "mavenUrls": ["https://official.example/maven"],
            "javaDependencies": [{"groupId": "choreo", "artifactId": "ChoreoLib-java", "version": version}],
        }))

    def test_context_changes_with_dependency_content_not_robot_source(self):
        self.vendor()
        first = project_context(self.project, self.store)
        (self.project / "Robot.java").write_text("// robot code is not dependency authority")
        self.assertEqual(first["fingerprint"], project_context(self.project, self.store)["fingerprint"])
        self.vendor("2026.0.3")
        self.assertNotEqual(first["fingerprint"], project_context(self.project, self.store)["fingerprint"])
        self.assertTrue(first["is_wpilib_project"])
        self.assertEqual(first["dependencies"]["confidence"], "declared, not resolved")

    def test_unknown_version_never_searches_latest_cached_api(self):
        (self.project / "build.gradle").write_text("plugins { id 'edu.wpi.first.GradleRIO' version wpilibVersion }\n")
        self.ingest("trajectory events", "wpilib", "2027.1.1")
        result = research(self.project, "trajectory events", self.store, mode="lexical")
        self.assertEqual(result["evidence"], [])
        self.assertEqual(result["scopes"]["api"], [])
        self.assertTrue(any("unresolved" in gap for gap in result["gaps"]))

    def test_versions_are_scoped_and_vendor_not_buried(self):
        self.vendor()
        self.ingest("# Trajectory\ntrajectory events native library", "wpilib", "2026.2.1")
        self.ingest("# Trajectory\ntrajectory events WRONG NEXT SEASON", "ChoreoLib", "2027.0.0")
        self.ingest("# Trajectory\ntrajectory events authored trigger", "ChoreoLib", "2026.0.2")
        self.ingest("# Trajectory\ntrajectory events narrative", "wpilib-docs", "")
        result = research(self.project, "trajectory events", self.store, mode="lexical", limit=4)
        libraries = {e["provenance"]["library"] for e in result["evidence"]}
        self.assertEqual(libraries, {"wpilib", "ChoreoLib", "wpilib-docs"})
        self.assertFalse(any("WRONG NEXT SEASON" in e["text"] for e in result["evidence"]))
        self.assertTrue(all(e["reference"].startswith("snapshot:") for e in result["evidence"]))
        self.assertTrue(all("unknown" in e["applicability"] for e in result["evidence"]))

    def test_alias_selects_declared_vendor_and_unknown_name_is_not_fabricated(self):
        self.vendor()
        report = research(self.project, "trajectory events", self.store, libraries=["Choreo"], mode="lexical")
        self.assertEqual([r["dependency"]["name"] for r in report["vendor_research"]], ["ChoreoLib"])
        report = research(self.project, "trajectory events", self.store, libraries=["Invented"], mode="lexical")
        self.assertEqual(report["evidence"], [])
        self.assertTrue(any("not identified" in g for g in report["gaps"]))

    def test_non_wpilib_project_does_not_get_automatic_domain_guidance(self):
        (self.project / "build.gradle").unlink()
        self.assertFalse(project_context(self.project, self.store)["is_wpilib_project"])


    def test_official_coordinate_archive_is_exact_api_scope(self):
        self.vendor()
        with patch("wpilib_agent.knowledge._download", return_value=__import__("tests.test_knowledge", fromlist=["archive_bytes"]).archive_bytes({"choreo/ChoreoLib.java": "class Authored {} // exact API"})):
            self.store.ingest_archive("https://official.example/choreo/ChoreoLib-java/2026.0.2/ChoreoLib-java-2026.0.2-sources.jar",
                                      "ChoreoLib", "2026.0.2", "source",
                                      coordinate={"groupId": "choreo", "artifactId": "ChoreoLib-java", "version": "2026.0.2"}, authority="publisher")
        result = research(self.project, "authored API", self.store, libraries=["ChoreoLib"], mode="lexical")
        self.assertEqual([scope["coordinate"] for scope in result["scopes"]["api"]],
                         [["choreo", "ChoreoLib-java", "2026.0.2"]])
        self.assertTrue(any(item["provenance"]["role"] == "official_release" for item in result["evidence"]))

    def test_unverified_archive_is_not_exact_api_scope(self):
        payload = __import__("tests.test_knowledge", fromlist=["archive_bytes"]).archive_bytes({"Mystery.java": "class Unverified {}"})
        with patch("wpilib_agent.knowledge._download", return_value=payload):
            self.store.ingest_archive("https://mirror.example/mystery/1.0/mystery-1.0-sources.jar",
                                      "Mystery", "1.0", "source",
                                      coordinate={"groupId": "org.mystery", "artifactId": "mystery", "version": "1.0"},
                                      authority="unknown")
        self.assertFalse(self.store.search("Unverified")["results"][0]["provenance"].get("role") == "official_release")

    def test_malformed_manifest_cannot_establish_exact_api_scope(self):
        directory = self.project / "vendordeps"
        directory.mkdir(exist_ok=True)
        (directory / "arbitrary.json").write_text(json.dumps({
            "name": "ChoreoLib", "version": "2026.0.2", "frcYear": "2026",
            "mavenUrls": ["https://official.example/maven"],
            "javaDependencies": [{"groupId": "choreo", "artifactId": "ChoreoLib-java", "version": "2026.0.2"}],
        }))
        with patch("wpilib_agent.knowledge._download", return_value=__import__("tests.test_knowledge", fromlist=["archive_bytes"]).archive_bytes({"choreo/ChoreoLib.java": "class Authored {}"})):
            self.store.ingest_archive("https://official.example/choreo/ChoreoLib-java/2026.0.2/ChoreoLib-java-2026.0.2-sources.jar",
                                      "ChoreoLib", "2026.0.2", "source",
                                      coordinate={"groupId": "choreo", "artifactId": "ChoreoLib-java", "version": "2026.0.2"}, authority="publisher")
        result = research(self.project, "authored", self.store, libraries=["ChoreoLib"], mode="lexical")
        self.assertEqual(result["scopes"]["api"], [])
        self.assertTrue(any("malformed" in gap for gap in result["gaps"]))

    def test_dynamic_gradlerio_declaration_disables_exact_scope_despite_literal(self):
        (self.project / "build.gradle").write_text(
            "plugins { id 'edu.wpi.first.GradleRIO' version '2026.2.1' }\n"
            "plugins { id 'edu.wpi.first.GradleRIO' version wpilibVersion }\n")
        self.ingest("trajectory events", "wpilib", "2026.2.1")
        result = research(self.project, "trajectory events", self.store, mode="lexical")
        self.assertEqual(result["scopes"]["api"], [])
        self.assertTrue(any("dynamic or unresolved" in gap for gap in result["gaps"]))

    def test_distinct_coordinates_sharing_library_and_version_both_scanned(self):
        (self.project / "vendordeps").mkdir(exist_ok=True)
        (self.project / "vendordeps" / "arbitrary.json").write_text(json.dumps({
            "name": "ChoreoLib", "version": "2026.0.2", "frcYear": "2026",
            "uuid": "12345678-90ab-cdef-1234-567890abcdef",
            "mavenUrls": ["https://official.example/maven"],
            "javaDependencies": [
                {"groupId": "choreo", "artifactId": "ChoreoLib-java", "version": "2026.0.2"},
                {"groupId": "choreo", "artifactId": "ChoreoLib-extra", "version": "2026.0.2"},
            ],
        }))
        for artifact in ("ChoreoLib-java", "ChoreoLib-extra"):
            with patch("wpilib_agent.knowledge._download", return_value=__import__("tests.test_knowledge", fromlist=["archive_bytes"]).archive_bytes({"choreo/" + artifact + ".java": "class Authored { void " + artifact.replace("-", "") + "() {} }"})):
                self.store.ingest_archive("https://official.example/choreo/{0}/2026.0.2/{0}-2026.0.2-sources.jar".format(artifact),
                                          "ChoreoLib", "2026.0.2", "source",
                                          coordinate={"groupId": "choreo", "artifactId": artifact, "version": "2026.0.2"},
                                          authority="publisher")
        result = research(self.project, "Authored", self.store, libraries=["ChoreoLib"], mode="lexical", limit=8)
        coordinates = {tuple(scope["coordinate"]) for scope in result["scopes"]["api"]}
        self.assertEqual(coordinates, {("choreo", "ChoreoLib-java", "2026.0.2"),
                                       ("choreo", "ChoreoLib-extra", "2026.0.2")})

    def test_unapproved_coordinate_never_establishes_vendor_api_scope(self):
        self.vendor()
        with patch("wpilib_agent.knowledge._download", return_value=__import__("tests.test_knowledge", fromlist=["archive_bytes"]).archive_bytes({"choreo/ChoreoLib.java": "class Authored {}"})):
            self.store.ingest_archive("https://mirror.example/choreo/ChoreoLib-java/2026.0.2/ChoreoLib-java-2026.0.2-sources.jar",
                                      "ChoreoLib", "2026.0.2", "source",
                                      coordinate={"groupId": "choreo", "artifactId": "ChoreoLib-java", "version": "2026.0.2"},
                                      authority="unknown")
        result = research(self.project, "Authored", self.store, libraries=["ChoreoLib"], mode="lexical")
        self.assertEqual(result["scopes"]["api"], [])
        self.assertTrue(result["scopes"]["unverified"])
        untrusted = [e for e in result["evidence"] if e["evidence_kind"] == "unverified"]
        self.assertTrue(untrusted)
        self.assertTrue(all("untrusted" in item["applicability"] for item in untrusted))

    def test_coordinate_free_snapshot_cannot_open_api_scope(self):
        self.vendor()
        self.ingest("# ChoreoLib\nAuthored trajectory contract", "ChoreoLib", "2026.0.2")
        result = research(self.project, "Authored", self.store, libraries=["ChoreoLib"], mode="lexical")
        self.assertEqual(result["scopes"]["api"], [])
        self.assertTrue(any("exact coordinate" in gap for gap in result["gaps"]))

    def test_language_filter_applies_before_ranking(self):
        with patch("wpilib_agent.knowledge._download", return_value=b"trajectory events native"):
            self.store.ingest_url("https://official.example/src/main/native/One.h", "wpilib", "2026.2.1")
        with patch("wpilib_agent.knowledge._download", return_value=b"trajectory events native"):
            self.store.ingest_url("https://official.example/src/main/native/Two.cpp", "wpilib", "2026.2.1")
        with patch("wpilib_agent.knowledge._download", return_value=b"trajectory events native"):
            self.store.ingest_url("https://official.example/src/main/native/Three.cxx", "wpilib", "2026.2.1")
        with patch("wpilib_agent.knowledge._download", return_value=b"trajectory events java"):
            self.store.ingest_url("https://official.example/src/main/java/Contract.java", "wpilib", "2026.2.1")
        result = research(self.project, "trajectory events", self.store, mode="lexical", limit=1, language="java")
        self.assertEqual([item["provenance"]["path"] for item in result["evidence"]],
                         ["src/main/java/Contract.java"])

    def test_version_filter_applies_to_selected_vendor_not_gradlerio(self):
        self.vendor("2026.0.2")
        self.ingest("trajectory events", "ChoreoLib", "2026.0.2")
        result = research(self.project, "trajectory events", self.store, libraries=["ChoreoLib"],
                          mode="lexical", version="2026.0.2")
        self.assertFalse(any("does not match" in gap for gap in result["gaps"]))

    def test_exact_vendor_evidence_precedes_wpilib_when_budget_is_small(self):
        self.vendor()
        self.ingest("trajectory events wpilib", "wpilib", "2026.2.1")
        with patch("wpilib_agent.knowledge._download", return_value=__import__("tests.test_knowledge", fromlist=["archive_bytes"]).archive_bytes({"choreo/ChoreoLib.java": "class Authored {} // trajectory events"})):
            self.store.ingest_archive("https://official.example/choreo/ChoreoLib-java/2026.0.2/ChoreoLib-java-2026.0.2-sources.jar",
                                      "ChoreoLib", "2026.0.2", "source",
                                      coordinate={"groupId": "choreo", "artifactId": "ChoreoLib-java", "version": "2026.0.2"},
                                      authority="publisher")
        result = research(self.project, "trajectory events", self.store, mode="lexical", limit=1)
        self.assertEqual([item["provenance"]["library"] for item in result["evidence"]], ["ChoreoLib"])

    def test_citation_reports_license_or_explicit_unknown(self):
        self.ingest("trajectory events", "wpilib", "2026.2.1")
        result = research(self.project, "trajectory events", self.store, mode="lexical")
        self.assertTrue(result["evidence"])
        self.assertTrue(all(item["citation"]["license"] == "unknown" for item in result["evidence"]))


if __name__ == "__main__":
    unittest.main()
