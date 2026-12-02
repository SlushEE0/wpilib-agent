import json
from pathlib import Path
import tempfile
import unittest

from wpilib_agent.project import inspect_project
from wpilib_agent.research import project_context


class EmptyKnowledge:
    def inventory(self):
        return {"sources": []}


class ContextBoundaryTests(unittest.TestCase):
    def test_installed_tools_do_not_contaminate_dependency_facts(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "build.gradle").write_text("plugins { id 'edu.wpi.first.GradleRIO' version '2026.2.1' }")
            for folder in (".venv", ".omp", ".agents", ".claude", ".evaluation-runs"):
                path = project / folder / "nested" / "build.gradle"
                path.parent.mkdir(parents=True)
                path.write_text("plugins { id 'edu.wpi.first.GradleRIO' version '2027.1.1' }")
            profile = inspect_project(project)
            self.assertEqual([fact["version"] for fact in profile["gradlerio"]], ["2026.2.1"])
            self.assertEqual(project_context(project, EmptyKnowledge())["dependencies"]["wpilib_versions"], ["2026.2.1"])

    def test_missing_or_modified_manifest_invalidates_project_context(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "vendordeps").mkdir()
            manifest = project / "vendordeps" / "device.json"
            manifest.write_text(json.dumps({"name": "Device", "version": "1.0", "frcYear": "2026"}))
            first = project_context(project, EmptyKnowledge())
            manifest.unlink()
            second = project_context(project, EmptyKnowledge())
            self.assertNotEqual(first["fingerprint"], second["fingerprint"])
            self.assertTrue(first["is_wpilib_project"])
            self.assertFalse(second["is_wpilib_project"])


if __name__ == "__main__":
    unittest.main()
