import copy
import unittest
from unittest.mock import patch

from wpilib_agent.vendors import artifact_candidates, research_vendor


def vendor(**updates):
    record = {"path": "vendordeps/Mystery-2099.json", "sha256": "a" * 64,
              "name": "MysteryMotion", "uuid": "mystery-uuid", "version": "2025.99.0",
              "frcYear": "2025", "status": "valid", "issues": [],
              "jsonUrl": "https://publisher.example/Mystery.json",
              "mavenUrls": ["https://repo.example/releases/"],
              "javaDependencies": [{"groupId": "org.example.motion", "artifactId": "controller-java", "version": "3.7.2"}]}
    record.update(updates)
    return record


class VendorResearchTests(unittest.TestCase):
    def test_exact_source_and_javadoc_candidates_use_artifact_not_manifest_version(self):
        record = vendor()
        artifacts = artifact_candidates(record)
        self.assertEqual(len(artifacts), 2)
        self.assertEqual({a["classifier"] for a in artifacts}, {"sources", "javadoc"})
        for artifact in artifacts:
            self.assertEqual(artifact["version"], "3.7.2")
            self.assertEqual(artifact["coordinate"], "org.example.motion:controller-java:3.7.2")
            self.assertEqual(artifact["library"], "MysteryMotion")
            self.assertEqual(artifact["url"], "https://repo.example/releases/org/example/motion/controller-java/3.7.2/controller-java-3.7.2-" + artifact["classifier"] + ".jar")
            self.assertEqual(artifact["exists"], "unknown")
            self.assertEqual(artifact["compatibility"], "unknown")
            self.assertEqual(artifact["status"], "candidate")
            self.assertEqual(artifact["provenance"]["sha256"], record["sha256"])
            self.assertNotIn("2099", artifact["url"])
            self.assertNotIn("2025.99.0", artifact["url"])

    def test_unknown_vendor_still_has_concrete_research_actions(self):
        profile = {"vendors": [vendor()]}
        original = copy.deepcopy(profile)
        with patch("urllib.request.urlopen", side_effect=AssertionError("must be offline")), patch("subprocess.run", side_effect=AssertionError("must not execute")):
            report = research_vendor(profile, "mYsTeRyMoTiOn")
        self.assertEqual(profile, original)
        self.assertEqual(report["status"], "found")
        self.assertEqual(len(report["artifacts"]), 2)
        actions = {action["kind"] for action in report["actions"]}
        self.assertTrue({"discover_publisher", "discover_manifest", "discover_maven", "verify_identity", "verify_behavior", "fetch_artifacts"}.issubset(actions))
        self.assertTrue(any(action.get("url") == "https://publisher.example/Mystery.json" for action in report["actions"]))
        self.assertTrue(any("unknown" in uncertainty for uncertainty in report["uncertainties"]))
        self.assertTrue(all(source["compatibility"] == "unknown" for source in report["official_sources"]))

    def test_case_insensitive_uuid_selects_dependency(self):
        report = research_vendor({"vendors": [vendor()]}, "MYSTERY-UUID")
        self.assertEqual(report["status"], "found")
        self.assertEqual(report["dependency"]["name"], "MysteryMotion")

    def test_known_registry_never_claims_current_docs_match_installed(self):
        names = ("REVLib", "Phoenix6", "PathplannerLib", "ChoreoLib", "PhotonLib", "AdvantageKit")
        for name in names:
            with self.subTest(name=name):
                report = research_vendor({"vendors": [vendor(name=name, version="2023.1.0")]}, name)
                self.assertEqual(report["status"], "found")
                self.assertGreater(len(report["official_sources"]), 1)
                for source in report["official_sources"]:
                    self.assertTrue(source["url"].startswith("https://"))
                    self.assertTrue(source["provenance_url"].startswith("https://"))
                    self.assertEqual(source["compatibility"], "unknown")
                self.assertEqual(report["dependency"]["version"], "2023.1.0")
                self.assertEqual(report["artifacts"][0]["version"], "3.7.2")

    def test_uuid_registry_match_and_friendly_alias(self):
        record = vendor(name="CTRE-Phoenix (v6)", uuid="e995de00-2c64-4df5-8831-c1441420ff19")
        report = research_vendor({"vendors": [record]}, "Phoenix6")
        self.assertEqual(report["status"], "found")
        self.assertTrue(any("v6.docs.ctr-electronics.com" in source["url"] for source in report["official_sources"]))
        record["name"] = "Publisher renamed it"
        report = research_vendor({"vendors": [record]}, record["uuid"].upper())
        self.assertGreater(len(report["official_sources"]), 1)

    def test_no_manifest_does_not_invent_vendor_version(self):
        report = research_vendor({"vendors": []}, "REVLib")
        self.assertEqual(report["status"], "not_found")
        self.assertIsNone(report["dependency"])
        self.assertEqual(report["artifacts"], [])
        self.assertTrue(any(a["kind"] == "identify_manifest" for a in report["actions"]))
        self.assertTrue(any(a["kind"] == "discover_publisher" for a in report["actions"]))

    def test_dynamic_snapshot_and_missing_coordinates_never_produce_exact_candidates(self):
        for version in (None, "", "2025.+", "latest.release", "[1.0,2.0)", "${vendorVersion}", "3.7.2-SNAPSHOT", "../3.0"):
            with self.subTest(version=version):
                dependency = {"groupId": "org.example", "artifactId": "motion", "version": version}
                record = vendor(javaDependencies=[dependency])
                self.assertEqual(artifact_candidates(record), [])
                report = research_vendor({"vendors": [record]}, record["name"])
                self.assertEqual(report["artifacts"], [])
                self.assertTrue(any(a["kind"] == "resolve_coordinates" for a in report["actions"]))
                self.assertTrue(any("coordinate" in issue for issue in report["uncertainties"]))

    def test_prerelease_coordinates_are_candidates_not_installed_proof(self):
        record = vendor(javaDependencies=[{"groupId": "org.example", "artifactId": "motion", "version": "v2026.1.0-beta-2"}])
        artifacts = artifact_candidates(record)
        self.assertEqual(len(artifacts), 2)
        self.assertEqual(artifacts[0]["version"], "v2026.1.0-beta-2")
        self.assertEqual(artifacts[0]["exists"], "unknown")

    def test_unsafe_and_non_https_roots_are_not_fetch_candidates(self):
        roots = ["http://repo.example/", "file:///tmp/repo", "https://user:secret@repo.example/",
                 "https://repo.example/../private", "https://repo.example/%2e%2e/private",
                 "https://repo.example/?token=secret", "https://repo.example/#frag", "https://repo.example/with space"]
        record = vendor(mavenUrls=roots)
        self.assertEqual(artifact_candidates(record), [])
        report = research_vendor({"vendors": [record]}, record["name"])
        self.assertEqual(len([a for a in report["actions"] if a["kind"] == "discover_maven"]), len(roots))
        self.assertTrue(all(not a["usable_https_root"] for a in report["actions"] if a["kind"] == "discover_maven"))

    def test_multiple_repositories_deduplicated_and_versions_independent(self):
        record = vendor(mavenUrls=["https://repo.example/releases", "https://repo.example/releases/", "https://backup.example/repo"],
                        javaDependencies=[{"groupId": "org.example", "artifactId": "one", "version": "1.2.0"},
                                          {"groupId": "org.example", "artifactId": "two", "version": "2.5.0"}])
        artifacts = artifact_candidates(record)
        self.assertEqual(len(artifacts), 8)
        self.assertEqual({a["version"] for a in artifacts}, {"1.2.0", "2.5.0"})
        self.assertEqual(len({a["url"] for a in artifacts}), 8)

    def test_ambiguous_name_does_not_silently_choose_version(self):
        profile = {"vendors": [vendor(uuid="one"), vendor(uuid="two", version="2024.0.0")]}
        report = research_vendor(profile, "MysteryMotion")
        self.assertEqual(report["status"], "ambiguous")
        self.assertIsNone(report["dependency"])
        self.assertEqual(len(report["matches"]), 2)
        self.assertEqual(report["artifacts"], [])
        unique = research_vendor(profile, "two")
        self.assertEqual(unique["status"], "found")
        self.assertEqual(unique["dependency"]["version"], "2024.0.0")

    def test_partially_malformed_vendor_keeps_evidence_and_uncertainty(self):
        record = vendor(status="malformed", issues=[{"message": "invalid coordinate"}], javaDependencies=[{"version": None}])
        report = research_vendor({"vendors": [record]}, record["name"])
        self.assertEqual(report["dependency"]["issues"], record["issues"])
        self.assertTrue(any("inspection issues" in message for message in report["uncertainties"]))
        self.assertEqual(report["artifacts"], [])

    def test_empty_query_is_error(self):
        with self.assertRaises(ValueError):
            research_vendor({"vendors": []}, "  ")

    def test_frcmaven_includes_raw_api_download_endpoint_without_version_changes(self):
        record = vendor(name="ChoreoLib", mavenUrls=["https://frcmaven.wpi.edu/artifactory/release/"],
                        javaDependencies=[{"groupId": "choreo", "artifactId": "ChoreoLib-java", "version": "2026.0.2"}])
        artifacts = artifact_candidates(record)
        self.assertEqual(len(artifacts), 4)
        self.assertEqual({a["endpoint"] for a in artifacts}, {"canonical", "jfrog_api_download"})
        self.assertTrue(any(a["url"] == "https://frcmaven.wpi.edu/artifactory/api/download/release/choreo/ChoreoLib-java/2026.0.2/ChoreoLib-java-2026.0.2-sources.jar" for a in artifacts))
        self.assertTrue(all(a["version"] == "2026.0.2" for a in artifacts))
        self.assertTrue(all(a["status"] == "candidate" for a in artifacts))
