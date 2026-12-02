import asyncio
import os
from pathlib import Path
import socket
import tempfile
import unittest

from wpilib_agent.service import Service
from wpilib_agent.workspace import Workspace


@unittest.skipUnless(os.environ.get('WPILIB_AGENT_NATIVE_TESTS') == '1', 'enable explicit native tests')
class TelemetryIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_subscription_values_capture_and_control_denial(self):
        import ntcore
        from wpimath.geometry import Pose2d, Rotation2d

        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            server = ntcore.NetworkTableInstance.create()
            server.startServer(str(root / 'nt.json'), '127.0.0.1', 0, port)
            service = Service(Workspace(root), root / 'cache', data_dir=root / 'data', read_only_nt=('127.0.0.1', port))
            speed = server.getDoubleTopic('/synthetic/speed').publish()
            pose = server.getStructTopic('/synthetic/pose', Pose2d).publish()
            active = server.getBooleanTopic('/synthetic/active').publish()
            try:
                speed.set(0.5)
                active.set(False)
                pose.set(Pose2d(1., 2., Rotation2d(.5)))

                async def call(operation, **payload):
                    result = await service.invoke(operation, payload)
                    self.assertTrue(result['ok'], result)
                    return result['result']

                connection = (await call('nt_connect'))['connection_id']
                async with asyncio.timeout(5):
                    while True:
                        inventory = await call('nt_list', connection_id=connection, prefix='/synthetic/')
                        if '/synthetic/speed' in str(inventory):
                            break
                        await asyncio.sleep(.05)
                denied = await service.invoke('sim_set_mode', {'session_id': connection, 'mode': 'teleop', 'enabled': True})
                self.assertEqual(denied['error']['code'], 'SESSION_NOT_OWNED')
                rejected = await service.invoke('nt_get', {'connection_id': connection, 'topics': ['/synthetic/speed'], 'publish': 1})
                self.assertEqual(rejected['error']['code'], 'INVALID_ARGUMENT')
                values = await call('nt_get', connection_id=connection, topics=['/synthetic/speed', '/synthetic/pose'])
                self.assertIn('0.5', str(values))
                capture = await call('nt_watch', connection_id=connection, topics=['/synthetic/speed'], duration_s=1.2)
                for value in (1.5, 2.5, 3.5):
                    await asyncio.sleep(.18)
                    speed.set(value)
                    server.flush()
                async with asyncio.timeout(5):
                    while (job := await call('job_status', job_id=capture['job_id']))['state'] in {'QUEUED', 'RUNNING'}:
                        await asyncio.sleep(.05)
                self.assertEqual(job['state'], 'SUCCEEDED', job)
                series = await call('nt_query', run_id=job['result']['run_id'], capture_id=job['result']['capture_id'],
                                    topics=['/synthetic/speed'], start_us=0, end_us=5_000_000, aggregation='max')
                self.assertIn('3.5', str(series))
                await call('nt_disconnect', connection_id=connection)
            finally:
                await service.close()
                speed.close(); active.close(); pose.close()
                server.stopServer()
                ntcore.NetworkTableInstance.destroy(server)
