import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from wpilib_agent.workspace import OperationError, Workspace


class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_inspection_matches_cli_and_rejects_extra_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'build.gradle').write_text('plugins { id "edu.wpi.first.GradleRIO" version "2026.2.1" }', encoding='utf-8')
            cache = root / 'not-created'
            cli = await asyncio.to_thread(subprocess.check_output, [sys.executable, '-m', 'wpilib_agent', 'inspect', '--project', temp], text=True)
            params = StdioServerParameters(command=sys.executable, args=['-m', 'wpilib_agent', 'mcp', '--project', temp, '--cache', str(cache)])
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
                init = await session.initialize()
                self.assertEqual(init.serverInfo.name, 'wpilib-agent')
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                self.assertIn('project_inspect', tools)
                self.assertFalse(tools['project_inspect'].inputSchema['additionalProperties'])
                self.assertNotIn('sync_wpilib', tools)
                result = await session.call_tool('project_inspect', {})
                self.assertFalse(result.isError)
                self.assertEqual(result.structuredContent['result'], json.loads(cli))
                self.assertEqual(result.structuredContent['result']['gradlerio'][0]['version'], '2026.2.1')
                failure = await session.call_tool('project_inspect', {'command': 'deploy'})
                self.assertTrue(failure.isError)
                self.assertEqual(failure.structuredContent['error']['code'], 'INVALID_ARGUMENT')
                inventory = await session.call_tool('knowledge_inventory', {})
                self.assertEqual(inventory.structuredContent['result']['sources'], [])
                self.assertFalse(cache.exists())

    def test_execution_scope_rejects_untrusted_root_and_symlink_wrapper(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as foreign:
            root = Path(temp).resolve()
            with self.assertRaises(OperationError) as denied:
                Workspace(root).select(execute=True)
            self.assertEqual(denied.exception.code, 'PROJECT_NOT_TRUSTED')
            with self.assertRaises(OperationError) as denied:
                Workspace(root, True).select(foreign, execute=True)
            self.assertEqual(denied.exception.code, 'PROJECT_NOT_TRUSTED')
            wrapper = root / ('gradlew.bat' if os.name == 'nt' else 'gradlew')
            external = Path(foreign) / 'outside'
            external.touch()
            try:
                wrapper.symlink_to(external)
            except OSError:
                self.skipTest('Creating symlinks requires additional OS permissions')
            with self.assertRaises(OperationError) as denied:
                Workspace(root, True).select(execute=True)
            self.assertEqual(denied.exception.code, 'PROJECT_NOT_TRUSTED')
