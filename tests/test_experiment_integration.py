import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest

from wpilib_agent.service import Service
from wpilib_agent.workspace import Workspace

FIXTURE = Path(__file__).parent / 'fixtures' / 'agent_robot'


@unittest.skipUnless(os.environ.get('WPILIB_AGENT_NATIVE_TESTS') == '1', 'explicit native test')
class ExperimentTests(unittest.IsolatedAsyncioTestCase):
    async def test_forward_release_with_single_wpilog(self):
        root = FIXTURE.resolve()
        scenario = json.loads((root / 'forward-release.json').read_text())
        with tempfile.TemporaryDirectory() as directory:
            service = Service(Workspace(root, True), Path(directory), data_dir=Path(directory))
            try:
                start = await service.invoke('sim_start', {})
                self.assertTrue(start['ok'], start)
                boot = start['result']
                async with asyncio.timeout(330):
                    while (job := service.jobs.status(boot['job_id']))['state'] in {'QUEUED', 'RUNNING'}:
                        await asyncio.sleep(.1)
                self.assertEqual(job['state'], 'SUCCEEDED', job)
                experiment = await service.invoke('sim_experiment', {'session_id': boot['session_id'], **scenario})
                self.assertTrue(experiment['ok'], experiment)
                async with asyncio.timeout(20):
                    while (job := service.jobs.status(experiment['result']['job_id']))['state'] in {'QUEUED', 'RUNNING'}:
                        await asyncio.sleep(.1)
                self.assertEqual(job['state'], 'SUCCEEDED', job)
                result = job['result']
                self.assertEqual(result['outcome'], 'passed', result)
                self.assertTrue(result['same_log']['verified'], result)
                self.assertLessEqual(result['same_log']['max_hid_marker_delta_us'], 40000)
                self.assertTrue(Path(result['robot_wpilog_path']).is_file())
                self.assertTrue(Path(result['timeline_index_path']).is_file())
            finally:
                await service.close()


    async def test_missing_topic_is_inconclusive(self):
        root = FIXTURE.resolve()
        scenario = json.loads((root / 'forward-release.json').read_text())
        missing = '/AdvantageKit/RealOutputs/Fixture/DoesNotExist'
        scenario['observe'].append(missing)
        scenario['assertions'].append({'name': 'missing data', 'type': 'range', 'topic': missing,
                                       'window_s': [1.0, 2.0], 'min': 0.0, 'max': 1.0, 'unit': 'unitless'})
        with tempfile.TemporaryDirectory() as directory:
            service = Service(Workspace(root, True), Path(directory), data_dir=Path(directory))
            try:
                start = (await service.invoke('sim_start', {}))['result']
                async with asyncio.timeout(330):
                    while (job := service.jobs.status(start['job_id']))['state'] in {'QUEUED', 'RUNNING'}:
                        await asyncio.sleep(.1)
                self.assertEqual(job['state'], 'SUCCEEDED', job)
                result = await service.invoke('sim_experiment', {'session_id': start['session_id'], **scenario})
                self.assertTrue(result['ok'], result)
                async with asyncio.timeout(20):
                    while (job := service.jobs.status(result['result']['job_id']))['state'] in {'QUEUED', 'RUNNING'}:
                        await asyncio.sleep(.1)
                self.assertEqual(job['state'], 'SUCCEEDED', job)
                self.assertEqual(job['result']['outcome'], 'inconclusive', job)
                self.assertIn(missing, job['result']['missing_topics'])
            finally:
                await service.close()