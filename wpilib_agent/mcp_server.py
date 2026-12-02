"""Standard MCP over stdio; stdout belongs exclusively to the SDK."""
import asyncio
import json
import signal

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool

from . import __version__
from ._stdin import Utf8Lines
from .service import OPERATIONS, Service


async def serve(service: Service) -> None:
    server = Server("wpilib-agent", version=__version__)

    @server.list_tools()
    async def tools():
        return [Tool(name=name, description=spec.description, inputSchema=spec.model.model_json_schema())
                for name, spec in OPERATIONS.items()]

    @server.call_tool(validate_input=False)
    async def call(name: str, arguments: dict) -> CallToolResult:
        result = await service.invoke(name, arguments)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
                              structuredContent=result, isError=not result["ok"])

    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()
    installed = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, owner.cancel)
        except NotImplementedError:
            break
        installed.append(sig)
    stdin = Utf8Lines(1024 * 1024)
    try:
        async with stdio_server(stdin=stdin) as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        stdin.close()
        for sig in installed:
            loop.remove_signal_handler(sig)
        await service.close()
