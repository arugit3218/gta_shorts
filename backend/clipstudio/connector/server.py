"""MCP server over stdio for Claude Desktop, built on the official ``mcp`` SDK's low-level server (tool
schemas come from the app as JSON Schema, which the low-level API takes as is).

Tools are fetched from the running app (``GET /api/director/tools``); when it's closed the bundled copy is
listed and every call answers "ClipStudio isn't running".
"""

from __future__ import annotations

import asyncio
import logging

from .bridge import NOT_RUNNING, Bridge, ProtocolMismatch, offline_registry

log = logging.getLogger("clipstudio.connector")


def build_server(bridge: Bridge | None = None):
    import mcp.types as types
    from mcp.server.lowlevel import Server

    bridge = bridge or Bridge()
    try:
        reg = bridge.tools() or offline_registry()
    except ProtocolMismatch as e:
        log.error("%s", e)
        reg = offline_registry() | {"instructions": str(e)}
    try:
        server = Server("clipstudio", instructions=reg.get("instructions"))
    except TypeError:  # older SDKs have no instructions argument
        server = Server("clipstudio")

    @server.list_tools()
    async def _list() -> list[types.Tool]:
        live = await asyncio.to_thread(_safe_tools, bridge)
        src = live or reg
        return [types.Tool(name=t["name"], description=t["description"], inputSchema=t["inputSchema"]) for t in src["tools"]]

    @server.call_tool()
    async def _call(name: str, arguments: dict | None):
        out = await asyncio.to_thread(bridge.call, name, arguments or {})
        content = [types.TextContent(type="text", text=out.get("text") or "")]
        for img in out.get("images") or []:
            content.append(types.ImageContent(type="image", data=img["data"], mimeType=img.get("mime", "image/jpeg")))
        return content

    return server


def _safe_tools(bridge: Bridge) -> dict | None:
    try:
        return bridge.tools()
    except ProtocolMismatch:
        return None


async def _main() -> None:
    from mcp.server.stdio import stdio_server

    server = build_server()
    async with stdio_server() as (r, w):
        await server.run(r, w, server.create_initialization_options())


def main() -> None:
    try:
        import mcp  # noqa: F401
    except ImportError:
        import sys

        sys.stderr.write("The ClipStudio connector needs the 'mcp' package: run `cd backend && uv sync`, then restart Claude Desktop.\n")
        raise SystemExit(1)
    asyncio.run(_main())


__all__ = ["NOT_RUNNING", "build_server", "main"]
