import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET

from wpilib_agent.service import Service
from wpilib_agent.workspace import Workspace

FIXTURE = (Path(__file__).parent / 'fixtures/agent_robot').resolve()
BRIDGE_SOURCES = (Path(__file__).parents[1] / 'wpilib_agent/integration/optix2026').resolve()
GENERATED = {'build', '.gradle', 'logs'}


def _copy_regular_tree(source, destination, *, generated=()):
    """Copy only regular files/directories, rejecting links and special files."""
    if source.is_symlink():
        raise AssertionError(f'Refusing to copy symlink source: {source}')
    destination.mkdir(parents=True)
    for entry in sorted(source.iterdir(), key=lambda path: path.name):
        target = destination / entry.name
        if entry.is_symlink():
            raise AssertionError(f'Refusing to copy symlink: {entry}')
        if entry.is_dir():
            if entry.name not in generated:
                _copy_regular_tree(entry, target, generated=generated)
        elif entry.is_file():
            shutil.copy2(entry, target)
        else:
            raise AssertionError(f'Refusing to copy non-regular fixture entry: {entry}')


def _source_fingerprint(root):
    """Fingerprint source-controlled fixture inputs, excluding generated outputs."""
    digest = hashlib.sha256()
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        kept = []
        for name in directories:
            path = current_path / name
            if path.is_symlink():
                raise AssertionError(f'Original fixture contains a symlink: {path}')
            if name not in GENERATED:
                kept.append(name)
        directories[:] = kept
        for name in sorted(files):
            path = current_path / name
            if path.is_symlink():
                raise AssertionError(f'Original fixture contains a symlink: {path}')
            if not path.is_file():
                raise AssertionError(f'Original fixture contains a non-regular file: {path}')
            relative = path.relative_to(root).as_posix().encode()
            digest.update(len(relative).to_bytes(4, 'big'))
            digest.update(relative)
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
    return digest.hexdigest()


from wpilib_agent.gradle_jobs import _registered


class RegisteredArtifactPaginationTests(unittest.TestCase):
    def test_requested_artifacts_are_found_after_first_page(self):
        wanted = {"path": "test-results.json", "media_type": "application/json"}
        class Store:
            def __init__(self):
                self.calls = []

            def list(self, run_id, offset, limit):
                self.calls.append((offset, limit))
                entries = [{"path": f"reports/{index}.xml"} for index in range(200)]
                if offset == 0:
                    return {"artifacts": entries, "next_offset": 200}
                return {"artifacts": [wanted], "next_offset": None}

        store = Store()
        run = type("Run", (), {"run_id": "run-id", "store": store})()

        self.assertEqual(_registered(run, "test-results.json"), [wanted])
        self.assertEqual(store.calls, [(0, 200), (200, 200)])


@unittest.skipUnless(os.environ.get('WPILIB_AGENT_NATIVE_TESTS') == '1', 'explicit native test')
class GradleReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_deliberately_failing_named_assertion_is_retained(self):
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory) / 'sandbox'
            copied_fixture = sandbox / 'tests/fixtures/agent_robot'
            copied_bridge = sandbox / 'wpilib_agent/integration/optix2026'
            original_fingerprint = _source_fingerprint(FIXTURE)
            _copy_regular_tree(FIXTURE, copied_fixture, generated=GENERATED)
            _copy_regular_tree(BRIDGE_SOURCES, copied_bridge)

            failing_test = copied_fixture / 'src/test/java/frc/robot/DeliberatelyFailingNamedAssertionTest.java'
            failing_test.write_text('''package frc.robot;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

class DeliberatelyFailingNamedAssertionTest {
  @Test
  void deliberatelyFailingNamedAssertion() {
    assertEquals(1, 0, "deliberately failing named assertion");
  }
}
''', encoding='utf-8')

            service = Service(Workspace(copied_fixture, True), Path(directory), data_dir=Path(directory))
            try:
                response = await service.invoke('test_run', {'suite': 'test'})
                self.assertTrue(response['ok'], response)
                async with asyncio.timeout(330):
                    while (job := service.jobs.status(response['result']['job_id']))['state'] in {'QUEUED', 'RUNNING'}:
                        await asyncio.sleep(.1)
                self.assertEqual(job['state'], 'FAILED', job)
                result = job['result']
                self.assertEqual(result['classification'], 'TEST_ASSERTION', result)
                self.assertEqual(result['failures'], 1, result)
                self.assertEqual(result['errors'], 0, result)

                run_id = response['result']['run_id']
                listing = await service.invoke('artifact_list', {'run_id': run_id})
                self.assertTrue(listing['ok'], listing)
                entries = listing['result']['artifacts']
                by_path = {entry['path']: entry for entry in entries}
                self.assertIn('test-results.json', by_path)
                xml_entries = [entry for entry in entries if entry['media_type'] == 'application/xml']
                self.assertTrue(xml_entries, entries)
                manifest_root = Path(listing['result']['run_manifest_path']).parent

                results_path = manifest_root / by_path['test-results.json']['path']
                retained_results = json.loads(results_path.read_text(encoding='utf-8'))
                cases = [case for suite in retained_results['suites'] for case in suite['cases']]
                failing_case = next(case for case in cases if case['name'].removesuffix('()') == 'deliberatelyFailingNamedAssertion')
                self.assertEqual(failing_case['status'], 'failed')
                self.assertIn('expected: <1> but was: <0>', failing_case['message'])

                retained_xml = False
                for entry in xml_entries:
                    xml_path = manifest_root / entry['path']
                    xml_cases = ET.parse(xml_path).getroot().iter('testcase')
                    for case in xml_cases:
                        if case.get('name', '').removesuffix('()') != 'deliberatelyFailingNamedAssertion':
                            continue
                        failure = case.find('failure')
                        self.assertIsNotNone(failure)
                        self.assertIn('expected: <1> but was: <0>', failure.get('message', ''))
                        retained_xml = True
                self.assertTrue(retained_xml, 'named failing assertion missing from retained XML')
            finally:
                try:
                    await service.close()
                finally:
                    self.assertEqual(_source_fingerprint(FIXTURE), original_fingerprint)

    async def test_build_test_and_recorded_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(Workspace(FIXTURE, True), Path(directory), data_dir=Path(directory))

            async def run(op, **arguments):
                response = await service.invoke(op, arguments)
                self.assertTrue(response['ok'], response)
                async with asyncio.timeout(330):
                    while (job := service.jobs.status(response['result']['job_id']))['state'] in {'QUEUED', 'RUNNING'}:
                        await asyncio.sleep(.1)
                self.assertEqual(job['state'], 'SUCCEEDED', job)
                return job['result']

            try:
                build = await run('build_run', target='classes')
                self.assertEqual(build['returncode'], 0)
                test = await run('test_run', suite='test')
                self.assertEqual((test['tests'], test['failures'], test['errors']), (3, 0, 0))
                self.assertTrue(test['report_complete'])
                boot = await run('sim_start')
                session = boot['session_id']
                await service.invoke('sim_set_mode', {'session_id': session, 'mode': 'teleop', 'enabled': True})
                await service.invoke('sim_set_hid', {'session_id': session, 'port': 0, 'axes': {'1': -.6}, 'buttons': {'1': True}})
                await asyncio.sleep(.25)
                stopped = await service.invoke('sim_stop', {'session_id': session})
                self.assertEqual(stopped['result']['state'], 'STOPPED')
                source = stopped['result']['robot_wpilog_path']
                replay = await run('replay_run', input=source)
                self.assertTrue(replay['input_unchanged'])
                self.assertTrue(replay['replay_ready'] and replay['eof'])
                self.assertNotEqual(source, replay['output_path'])
                comparison = await service.invoke('log_compare', {'left': source, 'right': replay['output_path'], 'pairs': [
                    {'left_key': '/RealOutputs/Fixture/VelocityMps', 'right_key': '/ReplayOutputs/Fixture/VelocityMps',
                     'unit': 'm/s', 'abs_tolerance': .01}]})
                self.assertTrue(comparison['ok'], comparison)
                self.assertGreater(comparison['result']['pairs'][0]['count'], 0)
                self.assertFalse(comparison['result']['new_physics_claim'])
            finally:
                await service.close()