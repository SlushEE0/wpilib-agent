import asyncio
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / 'tests/fixtures/agent_robot'


@unittest.skipUnless(os.environ.get('WPILIB_AGENT_NATIVE_TESTS') == '1', 'enable explicit native tests')
class NativeSimTests(unittest.IsolatedAsyncioTestCase):
    async def test_owned_fixture_input_and_release(self):
        with tempfile.TemporaryDirectory() as temp:
            params = StdioServerParameters(command=sys.executable,
                args=['-m', 'wpilib_agent', 'mcp', '--project', str(FIXTURE), '--allow-execution'],
                env={'JAVA_HOME': os.environ['JAVA_HOME'], 'XDG_DATA_HOME': temp, 'HOME': os.environ['HOME']})
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
                await client.initialize()

                async def call(name, **args):
                    response = await client.call_tool(name, args)
                    self.assertFalse(response.isError, response.structuredContent or response.content)
                    return response.structuredContent['result']

                job = await call('sim_start')
                sid = job['session_id']
                async with asyncio.timeout(330):
                    while (result := await call('job_status', job_id=job['job_id']))['state'] in {'QUEUED', 'RUNNING'}:
                        await asyncio.sleep(.15)
                self.assertEqual(result['state'], 'SUCCEEDED', result)
                self.assertEqual((await call('sim_status', session_id=sid))['state'], 'READY')
                disabled = await call('sim_set_hid', session_id=sid, port=0,
                                      axes={'1': -.6}, buttons={'1': True}, povs={'0': 90}, hold_s=3.)
                port = disabled['observed']['ports'][0]
                self.assertAlmostEqual(port['axes'][1], -.6, places=5)
                self.assertTrue(port['buttons'][0]); self.assertEqual(port['povs'][0], 90)
                self.assertFalse(disabled['observed']['enabled'])
                for mode in ('autonomous', 'test', 'teleop'):
                    ack = await call('sim_set_mode', session_id=sid, mode=mode, enabled=True)
                    self.assertEqual(ack['observed']['mode'], mode)
                await asyncio.sleep(.45)
                released = await call('sim_release_inputs', session_id=sid)
                self.assertEqual(released['observed']['ports'][0]['axes'][1], 0.)
                stopped = await call('sim_stop', session_id=sid)
                self.assertEqual(stopped['state'], 'STOPPED', stopped)
                self.assertTrue(stopped['released_confirmed'], stopped)
                self.assertTrue(stopped['cleanup']['cleanup']['verified'], stopped)
                denied = await client.call_tool('sim_set_mode', {'session_id': sid, 'mode': 'teleop', 'enabled': True})
                self.assertEqual(denied.structuredContent['error']['code'], 'SESSION_NOT_OWNED')

            from wpiutil.log import DataLogReader
            entries, values = {}, {}
            for record in DataLogReader(stopped['robot_wpilog_path']):
                if record.isStart():
                    item = record.getStartData()
                    entries[item.entry] = item.name
                elif not record.isControl():
                    name = entries.get(record.getEntry(), '')
                    if name.endswith(('/Fixture/SetpointMps', '/Fixture/VelocityMps')):
                        values.setdefault(name.rsplit('/', 1)[-1], []).append(record.getDouble())
            self.assertGreater(max(values['SetpointMps']), .59)
            self.assertGreater(max(values['VelocityMps']), .3)
            self.assertEqual(values['SetpointMps'][0], 0.)
            self.assertEqual(values['SetpointMps'][-1], 0.)

    async def test_expiry_and_owned_process_death(self):
        from wpilib_agent.service import Service
        from wpilib_agent.workspace import Workspace
        import signal

        if os.name != 'posix':
            self.skipTest('POSIX process-death probe')
        with tempfile.TemporaryDirectory() as temp:
            store = Path(temp).resolve()
            service = Service(Workspace(FIXTURE, True), store, data_dir=store)

            async def call(op, **args):
                response = await service.invoke(op, args)
                self.assertTrue(response['ok'], response)
                return response['result']

            async def boot():
                new = await call('sim_start')
                async with asyncio.timeout(330):
                    while (job := await call('job_status', job_id=new['job_id']))['state'] in {'QUEUED', 'RUNNING'}:
                        await asyncio.sleep(.1)
                self.assertEqual(job['state'], 'SUCCEEDED', job)
                return new['session_id'], job['result']['child_pid']

            try:
                with socket.socket() as port:
                    port.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    port.bind(('127.0.0.1', 5810))
                    port.listen()
                    denied = await call('sim_start')
                    blocked = await call('job_status', job_id=denied['job_id'])
                    async with asyncio.timeout(330):
                        while blocked['state'] in {'QUEUED', 'RUNNING'}:
                            await asyncio.sleep(.1)
                            blocked = await call('job_status', job_id=denied['job_id'])
                    self.assertEqual(blocked['state'], 'FAILED', blocked)
                sid, pid = await boot()
                await call('sim_set_mode', session_id=sid, mode='teleop', enabled=True)
                await call('sim_set_hid', session_id=sid, port=0, axes={'1': -.6}, buttons={'1': True}, hold_s=.3)
                async with asyncio.timeout(3):
                    while (status := await call('sim_status', session_id=sid))['enabled']:
                        await asyncio.sleep(.05)
                self.assertFalse(status['observed']['enabled'], status)
                self.assertEqual(status['observed']['ports'][0]['axes'][1], 0.)
                os.kill(pid, signal.SIGKILL)
                async with asyncio.timeout(8):
                    while (status := await call('sim_status', session_id=sid))['state'] != 'FAILED':
                        await asyncio.sleep(.05)
                self.assertFalse(status['released_confirmed'])
                self.assertTrue(status['cleanup']['cleanup']['verified'], status)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                sid2, _ = await boot()
                self.assertNotEqual(sid, sid2)
                stale = await service.invoke('sim_release_inputs', {'session_id': sid})
                self.assertEqual(stale['error']['code'], 'SESSION_NOT_OWNED')
            finally:
                await service.close()
