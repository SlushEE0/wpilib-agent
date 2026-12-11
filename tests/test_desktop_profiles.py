import importlib.metadata
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

from wpilib_agent import desktop, native
from wpilib_agent.desktop import DESKTOP_PROFILES, build_environment, desktop_profile
from wpilib_agent.project import inspect_project
from wpilib_agent.workspace import OperationError

ROOT = Path(__file__).parents[1]


class _Store:
    def __init__(self, directory):
        self.directory = directory


class _Run:
    def __init__(self, path):
        self.path = path
        self.run_id = "01234567-89ab-cdef-0123-456789abcdef"
        self.store = _Store(path)

    def file(self, name):
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def update(self, **_):
        pass

    def check_quota(self):
        pass

    def register(self, *_args, **_kwargs):
        return {"path": _args[0] if _args else None}


class DesktopProfileTests(unittest.TestCase):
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
        value = {"name": "AdvantageKit", "uuid": "unknown-uuid", "version": "27.0.0-alpha-7",
                 "wpilibYear": "2027_alpha7", "mavenUrls": ["https://vendor.example/maven/"],
                 "jsonUrl": None, "javaDependencies": [{"groupId": "org.littletonrobotics.akit",
                                                        "artifactId": "akit-java",
                                                        "version": "27.0.0-alpha-7"}],
                 "jniDependencies": [{"groupId": "org.littletonrobotics.akit",
                                      "artifactId": "akit-wpilibio",
                                      "version": "27.0.0-alpha-7"}]}
        value.update(updates)
        return json.dumps(value)

    def alpha_project(self):
        self.put("build.gradle", "plugins {\n    id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8'\n}\n"
                 "java {\n    sourceCompatibility = JavaVersion.VERSION_25\n"
                 "    targetCompatibility = JavaVersion.VERSION_25\n}\n")
        self.put("vendordeps/AdvantageKit.json", self.manifest())

    def test_literal_alpha_declaration_selects_only_one_profile(self):
        self.alpha_project()
        report = inspect_project(self.root)
        self.assertEqual(report["gradlerio"][0]["plugin_id"], "org.wpilib.GradleRIO")
        profile = desktop_profile(report)
        self.assertEqual(profile["profile"], "2027.0.0-alpha-8")
        self.assertEqual(profile["java_major"], 25)
        self.assertEqual(profile["advantagekit_version"], "27.0.0-alpha-7")
        self.assertEqual(profile["runtime_extra"], "runtime2027")
        self.assertEqual(DESKTOP_PROFILES["2027.0.0-alpha-8"]["runtime_version"], "2027.0.0a8")

    def test_existing_2026_fixture_stesting_profile_is_unchanged(self):
        report = inspect_project(ROOT / "tests/fixtures/agent_robot")
        profile = desktop_profile(report)
        self.assertEqual(profile["profile"], "2026.2.1")
        self.assertEqual(profile["plugin_id"], "edu.wpi.first.GradleRIO")
        self.assertEqual(profile["java_major"], 17)
        self.assertEqual(report["vendors"][0]["frcYear"], "2026")
        self.assertIsNone(report["vendors"][0]["wpilibYear"])

    def test_conflicting_and_unresolved_pins_fail_closed(self):
        self.put("build.gradle", "plugins {\n    id 'edu.wpi.first.GradleRIO' version '2026.2.1'\n"
                 "    id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8'\n}\n")
        with self.assertRaises(OperationError) as error:
            desktop_profile(inspect_project(self.root))
        self.assertEqual(error.exception.code, "RUNTIME_UNAVAILABLE")
        self.put("build.gradle", "plugins {\n    id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-9'\n}\n")
        with self.assertRaises(OperationError) as error:
            desktop_profile(inspect_project(self.root))
        self.assertEqual(error.exception.code, "RUNTIME_UNAVAILABLE")
        self.put("build.gradle", "plugins {\n    id 'org.wpilib.GradleRIO' version rioVersion\n}\n")
        with self.assertRaises(OperationError) as error:
            desktop_profile(inspect_project(self.root))
        self.assertEqual(error.exception.code, "RUNTIME_UNAVAILABLE")
        self.put("sub/build.gradle", "plugins {\n    id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8'\n}\n")
        self.put("build.gradle", "plugins {\n    id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8'\n}\n")
        with self.assertRaises(OperationError) as error:
            desktop_profile(inspect_project(self.root))
        self.assertEqual(error.exception.code, "RUNTIME_UNAVAILABLE")

    def test_declared_java_version_must_match_profile(self):
        self.put("build.gradle", "plugins {\n    id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8'\n}\n"
                 "java { sourceCompatibility = JavaVersion.VERSION_17 }\n")
        with self.assertRaises(OperationError) as error:
            desktop_profile(inspect_project(self.root))
        self.assertEqual(error.exception.code, "RUNTIME_UNAVAILABLE")

    def test_manifest_year_variants_and_conflicts(self):
        self.put("vendordeps/alpha.json", self.manifest())
        self.put("vendordeps/plain.json", self.manifest(frcYear="2027", wpilibYear=None))
        self.put("vendordeps/conflict.json", self.manifest(frcYear="2026", wpilibYear="2027_alpha7"))
        self.put("vendordeps/bad.json", self.manifest(wpilibYear="2027-alpha7"))
        vendors = {vendor["path"]: vendor for vendor in inspect_project(self.root)["vendors"]}
        self.assertEqual(vendors["vendordeps/alpha.json"]["wpilibYear"], "2027_alpha7")
        self.assertIsNone(vendors["vendordeps/alpha.json"]["frcYear"])
        self.assertEqual(vendors["vendordeps/plain.json"]["frcYear"], "2027")
        self.assertEqual(vendors["vendordeps/conflict.json"]["status"], "malformed")
        self.assertEqual(vendors["vendordeps/bad.json"]["status"], "malformed")

    def test_runtime_extras_are_mutually_exclusive(self):
        installed = {
            name: ("2026.2.1" if "2026" in name else None)
            for name in native.ALL_DISTRIBUTIONS
        }
        installed.update({
            "pyntcore": "2026.2.1",
            "robotpy-wpiutil": "2026.2.1",
            "robotpy-native-ntcore": "2026.2.1",
            "robotpy-native-wpiutil": "2026.2.1",
            "robotpy-native-wpimath": "2026.2.1",
            "robotpy-wpimath": "2027.0.0a8",
        })

        def version(distribution):
            value = installed[distribution]
            if value is None:
                raise importlib.metadata.PackageNotFoundError(distribution)
            return value

        with mock.patch("wpilib_agent.native.importlib.metadata.version", side_effect=version):
            with self.assertRaises(OperationError) as error:
                native.require_supported_bindings()
        self.assertEqual(error.exception.code, "RUNTIME_UNAVAILABLE")
        self.assertIn(
            {"distribution": "robotpy-wpimath", "installed": "2027.0.0a8", "required": "2026.2.1"},
            error.exception.details["details"]["mismatched"],
        )

    def test_non_root_and_unapplied_plugin_declarations_fail_closed(self):
        for name, content in (
                ("pluginManagement", "pluginManagement {\n plugins {\n id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8'\n }\n}\n"),
                ("nested", "buildscript {\n plugins {\n id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8'\n }\n}\n"),
                ("unapplied", "plugins {\n id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8' apply false\n}\n"),
        ):
            with self.subTest(name=name):
                self.put("build.gradle", content)
                self.put("vendordeps/AdvantageKit.json", self.manifest())
                with self.assertRaises(OperationError):
                    desktop_profile(inspect_project(self.root))

    def test_plugin_declaration_inside_plugins_block_stays_applied(self):
        self.put("build.gradle", "plugins {\n id 'java'\n id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8'\n}\n")
        self.assertTrue(inspect_project(self.root)["gradlerio"][0]["applied"])

    def test_advantagekit_manifest_must_be_exact_root_declaration(self):
        profile = DESKTOP_PROFILES["2027.0.0-alpha-8"]
        self.alpha_project()
        cases = (
                ("malformed", self.manifest(frcYear="2026")),
                ("dependency", self.manifest(javaDependencies=[{"groupId": "org.littletonrobotics.akit",
                                                                "artifactId": "akit-java",
                                                                "version": "27.0.0-alpha-6"}])),
                ("year", self.manifest(wpilibYear="2027_alpha6")),
                ("missing", self.manifest(name="OtherVendor")),
        )
        for name, manifest in cases:
            with self.subTest(name=name):
                self.put("vendordeps/AdvantageKit.json", manifest)
                with self.assertRaises(OperationError):
                    desktop._advantagekit_vendor(inspect_project(self.root), profile)
        self.alpha_project()
        (self.root / "vendordeps/AdvantageKit.json").unlink()
        self.put("vendordeps/other/AdvantageKit.json", self.manifest())
        with self.assertRaises(OperationError):
            desktop._advantagekit_vendor(inspect_project(self.root), profile)

    def test_build_environment_requires_profile_jdk(self):
        self.alpha_project()
        env = {"JAVA_HOME": str(self.root / "missing-jdk"), "PATH": "/usr/bin"}
        with self.assertRaises(OperationError):
            build_environment(self.root, env)


class AlphaPrepareTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.run = _Run(self.root / "run")
        self.run.path.mkdir()
        (self.root / "build.gradle").write_text(
            "plugins {\n    id 'org.wpilib.GradleRIO' version '2027.0.0-alpha-8'\n}\n"
            "java { sourceCompatibility = JavaVersion.VERSION_25 }\n", encoding="utf-8")
        (self.root / "vendordeps").mkdir()
        (self.root / "vendordeps/AdvantageKit.json").write_text(json.dumps({
            "name": "AdvantageKit", "uuid": "u", "version": "27.0.0-alpha-7", "wpilibYear": "2027_alpha7",
            "mavenUrls": [], "jsonUrl": None,
            "javaDependencies": [{"groupId": "org.littletonrobotics.akit", "artifactId": "akit-java",
                                  "version": "27.0.0-alpha-7"}],
            "jniDependencies": [{"groupId": "org.littletonrobotics.akit", "artifactId": "akit-wpilibio",
                                 "version": "27.0.0-alpha-7"}]}), encoding="utf-8")

    def install(self, classpath_entries=(), bridge=True, descriptor=None):
        lib = self.root / "build/install/Optix-FRC-Template/lib"
        lib.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(lib / "Optix-FRC-Template.jar", "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\n\r\n")
            archive.writestr("frc/robot/Main.class", b"x")
            if bridge:
                archive.writestr("frc/robot/simagent/AgentSimBridge.class", b"x")
        for name in classpath_entries:
            target = lib / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\n\r\n")
        akit = lib / "akit-java-27.0.0-alpha-7.jar"
        with zipfile.ZipFile(akit, "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\n\r\n")
            archive.writestr("org/littletonrobotics/junction/Logger.class", b"x")
        jni = self.root / "build/jni/release"
        jni.mkdir(parents=True, exist_ok=True)
        (jni / "libwpilibio.so").write_bytes(b"x")
        info = descriptor if descriptor is not None else [{
            "type": "java", "name": "n", "extensions": [], "environment": {"EVIL": "1"},
            "libraryDir": str(jni), "mainClassName": "frc.robot.Main", "taskPath": ":run", "debugPort": 5}]
        (self.root / "build/sim").mkdir(parents=True, exist_ok=True)
        (self.root / "build/sim/java.json").write_text(json.dumps(info), encoding="utf-8")

    async def invoke(self):
        responses = []

        async def fake_gradle(root, task, run, *, options=(), env=None):
            responses.append(task)
            result = {"returncode": 0, "timed_out": False, "cleanup": {"verified": True},
                      "stdout_tail": "", "stderr_tail": ""}
            if task == ("installDist", "simulateExternalJava"):
                (self.root / "build/sim/java.json").touch()
            return result

        java = sys.executable
        with mock.patch.object(desktop, "gradle", fake_gradle), \
                mock.patch.object(desktop, "check_runtime", lambda profile: None), \
                mock.patch.object(desktop, "java_executable", lambda env, *, major=17: java), \
                mock.patch.object(desktop, "provenance"):
            result = await desktop.prepare(self.root, self.run)
        return result, responses

    async def test_alpha_preparation_uses_fixed_sequence_and_sorted_classpath(self):
        self.install(classpath_entries=("b.jar", "a.jar", "notes.txt"))
        (java, entry, env), tasks = await self.invoke()
        self.assertEqual(tasks, [("installDist", "simulateExternalJava")])
        self.assertEqual(entry[0], "-cp")
        parts = entry[1].split(os.pathsep)
        self.assertEqual([Path(part).name for part in parts],
                         ["Optix-FRC-Template.jar", "a.jar", "akit-java-27.0.0-alpha-7.jar", "b.jar"])
        self.assertIn("--enable-native-access=ALL-UNNAMED", java)
        self.assertEqual(entry[2], "frc.robot.Main")
        self.assertNotIn("EVIL", env)

    async def test_alpha_preparation_rejects_invalid_descriptor_and_classpath(self):
        self.install(bridge=False)
        with self.assertRaises(OperationError):
            await self.invoke()
        self.install(descriptor=[{"type": "java", "libraryDir": "/", "mainClassName": "other",
                                  "taskPath": ":run"}])
        with self.assertRaises(OperationError):
            await self.invoke()
        outside = self.root.parent / "escaped.jar"
        outside.write_bytes(b"x")
        self.addCleanup(outside.unlink)
        os.symlink(outside, self.root / "build/install/Optix-FRC-Template/lib/evil.jar")
        with self.assertRaises(OperationError):
            await self.invoke()

    async def test_alpha_preparation_rejects_non_object_descriptor(self):
        for descriptor in ([None], [1], [[]]):
            with self.subTest(descriptor=descriptor):
                self.install(descriptor=descriptor)
                with self.assertRaises(OperationError) as error:
                    await self.invoke()
                self.assertEqual(error.exception.code, "HALSIM_INIT")

    async def test_alpha_preparation_rejects_classpath_path_separator(self):
        separator = os.pathsep
        self.install(classpath_entries=("a" + separator + "b.jar",))
        with self.assertRaises(OperationError) as error:
            await self.invoke()
        self.assertEqual(error.exception.code, "HALSIM_INIT")
    async def test_alpha_preparation_rejects_manifest_classpath_escape(self):
        def manifest(value):
            return "Manifest-Version: 1.0\r\nClass-Path: " + value + "\r\n\r\n"
        self.install(classpath_entries=("a.jar",))
        lib = self.root / "build/install/Optix-FRC-Template/lib"
        with zipfile.ZipFile(lib / "a.jar", "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", manifest("../outside.jar"))
        (self.root / "build/install/Optix-FRC-Template/outside.jar").write_bytes(b"x")
        with self.assertRaises(OperationError) as error:
            await self.invoke()
        self.assertEqual(error.exception.code, "HALSIM_INIT")
        self.install(classpath_entries=("a.jar",))
        with zipfile.ZipFile(lib / "a.jar", "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", manifest("https://attacker.example/evil.jar"))
        with self.assertRaises(OperationError):
            await self.invoke()

    async def test_alpha_preparation_rejects_transitive_manifest_classpath_escape(self):
        self.install(classpath_entries=("a.jar", "b.jar"))
        lib = self.root / "build/install/Optix-FRC-Template/lib"
        with zipfile.ZipFile(lib / "a.jar", "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\nClass-Path: b.jar\r\n\r\n")
        with zipfile.ZipFile(lib / "b.jar", "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\nClass-Path: ../../outside.jar\r\n\r\n")
        (self.root / "build/install/outside.jar").write_bytes(b"x")
        with self.assertRaises(OperationError):
            await self.invoke()

    async def test_alpha_preparation_allows_contained_fat_jar_manifest(self):
        self.install(classpath_entries=("a.jar",))
        lib = self.root / "build/install/Optix-FRC-Template/lib"
        with zipfile.ZipFile(lib / "inside.jar", "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\n\r\n")
        with zipfile.ZipFile(lib / "a.jar", "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\nClass-Path: inside.jar\r\n\r\n")
        (java, entry, env), _ = await self.invoke()
        self.assertIn(str(lib / "a.jar"), entry[1])

    async def test_alpha_preparation_rejects_symlinked_release_jni_directory(self):
        self.install()
        release = self.root / "build/jni/release"
        debug = self.root / "build/jni/debug"
        debug.mkdir(parents=True)
        for child in release.iterdir():
            child.unlink()
        release.rmdir()
        release.symlink_to(debug, target_is_directory=True)
        with self.assertRaises(OperationError):
            await self.invoke()

    async def test_alpha_preparation_rejects_alias_release_jni_directory(self):
        self.install()
        release = self.root / "build/jni/release"
        debug = self.root / "build/jni/debug"
        debug.mkdir(parents=True)
        release.rename(self.root / "build/jni/original")
        release.symlink_to(debug, target_is_directory=True)
        info = [{"type": "java", "libraryDir": str(debug), "mainClassName": "frc.robot.Main", "taskPath": ":run"}]
        (self.root / "build/sim/java.json").write_text(json.dumps(info), encoding="utf-8")
        with self.assertRaises(OperationError):
            await self.invoke()

    def test_runtime_check_requires_selected_generation(self):
        distributions_2026 = {
            "pyntcore": "2026.2.1",
            "robotpy-wpiutil": "2026.2.1",
            "robotpy-wpimath": "2026.2.1",
            "robotpy-wpilog": None,
        }
        distributions_2027 = {
            "pyntcore": "2027.0.0a8",
            "robotpy-wpilog": "2027.0.0a8",
            "robotpy-wpiutil": "2027.0.0a8",
            "robotpy-wpimath": "2027.0.0a8",
        }

        def metadata(generation, distributions):
            return {"generation": generation, "supported": True,
                    "distributions": distributions, "imports": {},
                    "mismatched": [], "consistent": True}

        profile = DESKTOP_PROFILES["2026.2.1"]
        with mock.patch.object(native, "binding_metadata",
                               return_value=metadata("2027", distributions_2026)):
            with self.assertRaises(OperationError) as error:
                desktop.check_runtime(profile)
        self.assertEqual(error.exception.code, "RUNTIME_UNAVAILABLE")
        self.assertEqual(error.exception.details["installed"], "2027")
        self.assertEqual(error.exception.details["required"], "2026")

        profile = DESKTOP_PROFILES["2027.0.0-alpha-8"]
        with mock.patch.object(native, "binding_metadata",
                               return_value=metadata("2026", distributions_2027)):
            with self.assertRaises(OperationError) as error:
                desktop.check_runtime(profile)
        self.assertEqual(error.exception.code, "RUNTIME_UNAVAILABLE")
        self.assertEqual(error.exception.details["installed"], "2026")
        self.assertEqual(error.exception.details["required"], "2027")

    def test_java_executable_checks_major_after_successful_version_probe(self):
        env = {"JAVA_HOME": str(self.root)}
        executable = self.root / "bin" / ("java.exe" if os.name == "nt" else "java")
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"x")
        result = mock.Mock(returncode=0, stdout=b"", stderr=b'openjdk version "25.0.1" 2025-10-21\n')
        with mock.patch.object(desktop.subprocess, "run", return_value=result) as run:
            self.assertEqual(desktop.java_executable(env, major=25), str(executable))
        run.assert_called_once()
        result.stderr = b'openjdk version "17.0.1" 2025-10-21\n'
        with mock.patch.object(desktop.subprocess, "run", return_value=result):
            with self.assertRaises(OperationError) as error:
                desktop.java_executable(env, major=25)
        self.assertEqual(error.exception.code, "ENVIRONMENT")


if __name__ == "__main__":
    unittest.main()
