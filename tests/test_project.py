import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wpilib_agent.project import inspect_project


class ProjectInspectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def put(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        return path

    def manifest(self, **updates):
        value = {"name": "UnfamiliarMotion", "uuid": "unknown-uuid", "version": "2025.1.0",
                 "frcYear": "2025", "mavenUrls": ["https://vendor.example/maven/"],
                 "jsonUrl": "https://vendor.example/vendor.json", "javaDependencies": [
                     {"groupId": "org.example", "artifactId": "motion", "version": "3.2.1"}]}
        value.update(updates)
        return json.dumps(value)

    def test_exact_declarations_have_line_evidence_not_resolution_claims(self):
        self.put("build.gradle", '// id "edu.wpi.first.GradleRIO" version "2099.0.0"\n'
                 'plugins {\n    id "edu.wpi.first.GradleRIO" version "2025.3.2"\n}\n'
                 'java {\n sourceCompatibility = JavaVersion.VERSION_17\n'
                 ' targetCompatibility = JavaVersion.VERSION_17\n}\n'
                 'tasks.register("inspectOnly") { }\n')
        self.put("vendordeps/nested/NotTheVersion-2099.json", self.manifest())
        with patch("subprocess.run", side_effect=AssertionError("must not execute")):
            profile = inspect_project(self.root)
        self.assertEqual(profile["root"], str(self.root.resolve()))
        self.assertEqual(len(profile["gradlerio"]), 1)
        fact = profile["gradlerio"][0]
        self.assertEqual(fact["version"], "2025.3.2")
        self.assertEqual(fact["evidence"]["line"], 3)
        self.assertEqual(fact["evidence"]["path"], "build.gradle")
        self.assertEqual(fact["confidence"], "declared")
        self.assertFalse(fact["resolved"])
        self.assertEqual([f["version"] for f in profile["java"]], ["17", "17"])
        vendor = profile["vendors"][0]
        self.assertEqual(vendor["version"], "2025.1.0")
        self.assertEqual(vendor["javaDependencies"][0]["version"], "3.2.1")
        self.assertEqual(vendor["sha256"], hashlib.sha256((self.root / vendor["path"]).read_bytes()).hexdigest())
        self.assertEqual(profile["tasks"][0]["safe_to_execute"], "unknown")
        self.assertFalse(profile["tasks"][0]["verified"])

    def test_dynamic_gradlerio_not_resolved_from_properties(self):
        self.put("build.gradle.kts", 'plugins {\n id("edu.wpi.first.GradleRIO") version rioVersion\n}\n'
                 'java { toolchain { languageVersion.set(JavaLanguageVersion.of(17)) } }\n')
        self.put("gradle.properties", '# claimed rioVersion=2099.0.0\nrioVersion=2025.3.2\n')
        profile = inspect_project(self.root)
        self.assertIsNone(profile["gradlerio"][0]["version"])
        self.assertEqual(profile["gradlerio"][0]["confidence"], "unknown")
        self.assertEqual(profile["gradlerio"][0]["expression"], "rioVersion")
        self.assertEqual(profile["properties"][0]["value"], "2025.3.2")
        self.assertEqual(profile["java"][0]["version"], "17")

    def test_interpolation_computed_and_dynamic_selectors_are_unknown(self):
        for expression in ('"${rioVersion}"', '"2025." + patchVersion', '"2025.+"',
                           'providers.gradleProperty("rioVersion").get()', '"latest.release"'):
            with self.subTest(expression=expression):
                self.put("build.gradle", 'plugins { id "edu.wpi.first.GradleRIO" version ' + expression + ' }\n')
                fact = inspect_project(self.root)["gradlerio"][0]
                self.assertIsNone(fact["version"])
                self.assertEqual(fact["confidence"], "unknown")

    def test_kotlin_parenthesized_version_and_task_generics(self):
        self.put("settings.gradle.kts", 'pluginManagement { plugins {\n'
                 'id("edu.wpi.first.GradleRIO") version("2026.1.1")\n} }\n')
        self.put("build.gradle.kts", 'tasks.register<Jar>("archiveEvidence") {}\n'
                 'tasks.named("build") {}\njava.sourceCompatibility = JavaVersion.VERSION_21\n')
        profile = inspect_project(self.root)
        self.assertEqual(profile["gradlerio"][0]["version"], "2026.1.1")
        self.assertEqual(profile["java"][0]["version"], "21")
        self.assertEqual({t["name"] for t in profile["tasks"]}, {"archiveEvidence", "build"})
        self.assertEqual(next(t for t in profile["tasks"] if t["name"] == "build")["kind"], "configuration")

    def test_comments_and_quoted_examples_are_not_facts(self):
        self.put("build.gradle", '/* id "edu.wpi.first.GradleRIO" version "2099.1.0"\n'
                 'sourceCompatibility = 99\n tasks.register("unsafe") */\n'
                 'def example = "id \'edu.wpi.first.GradleRIO\' version \'2098.1.0\'"\n'
                 "def more = '''id 'edu.wpi.first.GradleRIO' version '2097.1.0' '''\n"
                 'def pattern = /id "edu.wpi.first.GradleRIO" version "2096.1.0"/\n'
                 '// sourceCompatibility = 98\n')
        profile = inspect_project(self.root)
        self.assertEqual(profile["gradlerio"], [])
        self.assertEqual(profile["java"], [])
        self.assertEqual(profile["tasks"], [])
        self.assertTrue(profile["issues"])

    def test_readme_and_robot_source_are_not_authority(self):
        self.put("README.md", 'id "edu.wpi.first.GradleRIO" version "2099.1.0"')
        self.put("src/main/java/frc/robot/Robot.java", 'sourceCompatibility = 99')
        profile = inspect_project(self.root)
        self.assertEqual(profile["configuration_files"], [])
        self.assertEqual(profile["gradlerio"], [])
        self.assertEqual(profile["java"], [])

    def test_malformed_manifests_remain_visible_and_hashed(self):
        cases = {"broken.json": "{", "array.json": "[]", "missing.json": "{}",
                 "duplicate.json": '{"name":"one","name":"two"}',
                 "wrong.json": self.manifest(mavenUrls="https://wrong.example", javaDependencies=[{"version": 42}])}
        for name, content in cases.items():
            self.put("vendordeps/" + name, content)
        profile = inspect_project(self.root)
        self.assertEqual(len(profile["vendors"]), len(cases))
        for vendor in profile["vendors"]:
            self.assertEqual(vendor["status"], "malformed")
            self.assertEqual(len(vendor["sha256"]), 64)
            self.assertTrue(vendor["issues"])
        self.assertGreaterEqual(len(profile["issues"]), len(cases))

    def test_wrapper_and_nested_project_detection_never_execute(self):
        self.put("gradlew", '#!/bin/sh\necho SHOULD_NOT_RUN\n')
        self.put("gradle/wrapper/gradle-wrapper.properties", '# ignored\ndistributionUrl=https\\://services.gradle.org/distributions/gradle-8.11-bin.zip\n')
        self.put("subproject/build.gradle", 'plugins { id "edu.wpi.first.GradleRIO" version "2025.3.2" }\n')
        self.put("build/build.gradle", 'plugins { id "edu.wpi.first.GradleRIO" version "2099.0.0" }\n')
        profile = inspect_project(self.root)
        self.assertEqual(len(profile["gradlerio"]), 1)
        self.assertEqual(profile["gradlerio"][0]["evidence"]["path"], "subproject/build.gradle")
        self.assertEqual(len(profile["wrappers"]), 2)
        properties = next(w for w in profile["wrappers"] if w["path"].endswith(".properties"))
        self.assertTrue(properties["distributionUrl"].startswith("https://"))
        self.assertTrue(all(not w["verified"] for w in profile["wrappers"]))

    def test_invalid_root_is_actionable_error(self):
        with self.assertRaisesRegex(ValueError, "not a directory"):
            inspect_project(self.root / "absent")

    def test_nested_block_comments_and_dollar_slashy_strings_hide_fake_declarations(self):
        self.put("build.gradle.kts", '/* outer /* nested */ id("edu.wpi.first.GradleRIO") version "2099.0.0" */\n'
                 'val example = $/ id "edu.wpi.first.GradleRIO" version "2098.0.0" /$\n'
                 'plugins { id("edu.wpi.first.GradleRIO") version "2025.3.2" }\n')
        profile = inspect_project(self.root)
        self.assertEqual([fact["version"] for fact in profile["gradlerio"]], ["2025.3.2"])
        self.assertEqual(profile["gradlerio"][0]["evidence"]["line"], 3)
