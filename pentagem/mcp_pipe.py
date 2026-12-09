"""Named Pipe JSON-RPC 2.0 server for PentaGem (pentagemd)."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

PIPE_NAME = r"\\.\pipe\pentagem_mcp"
MAX_FRAME_BYTES = 16 * 1024 * 1024  # 16 MiB

DEEP_MCP_TOOLS: tuple[str, ...] = (
    "bridge_gemini_app",
    "bridge_notebook_studio",
    "bridge_notebook_sync",
    "bridge_asset_lookup",
    "bridge_colab_compute",
    "pentagem_control",
)

_TOOL_DESCRIPTIONS: dict[str, str] = {
    "bridge_gemini_app": "Invoke Gemini App macro or prompt via PentaGem bridge.",
    "bridge_notebook_studio": "Generate or manage NotebookLM Studio artifacts.",
    "bridge_notebook_sync": "Sync sources and notebooks with NotebookLM.",
    "bridge_asset_lookup": "Look up cached CAS assets by SHA-256 or key.",
    "bridge_colab_compute": "Dispatch or inspect headless Colab compute jobs.",
    "pentagem_control": "Control PentaGem daemon, quota, airgap, and WAL state.",
}

ToolHandler = Callable[[str, dict[str, Any]], dict[str, Any]]


def _default_handler(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "tool": name, "arguments": arguments}


class McpPipeServer:
    """Stateless JSON-RPC 2.0 dispatcher exposing strictly 6 Zero-GUI MCP tools."""

    def __init__(self, tool_handlers: dict[str, ToolHandler] | None = None) -> None:
        self._handlers = dict(tool_handlers or {})

    def handle_line(self, line: str) -> dict[str, Any]:
        if len(line.encode("utf-8")) > MAX_FRAME_BYTES:
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Frame exceeds 16 MiB limit"},
            }
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        return self.handle_request(req)

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": "pentagemd", "version": "0.1.0"},
                },
            }
        if method == "tools/list":
            tools = [
                {
                    "name": name,
                    "description": _TOOL_DESCRIPTIONS[name],
                    "inputSchema": {"type": "object", "properties": {}},
                }
                for name in DEEP_MCP_TOOLS
            ]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}
        if method == "tools/call":
            tool_name = params.get("name")
            if tool_name not in DEEP_MCP_TOOLS:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }
            args = params.get("arguments") or {}
            handler = self._handlers.get(tool_name, _default_handler)
            try:
                payload = handler(tool_name, args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(payload)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_mcp_pipe(
    pipe_name: str = PIPE_NAME,
    max_instances: int = 8,
    server: McpPipeServer | None = None,
) -> int:
    """Serve JSON-RPC 2.0 over Windows Named Pipe with current-user SID DACL."""
    if sys.platform != "win32":
        raise RuntimeError("Named Pipe server is only supported on Windows")

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    pipe_access_duplex = 0x00000003
    pipe_type_byte = 0x00000000
    pipe_wait = 0x00000000
    invalid_handle = wintypes.HANDLE(-1).value
    dispatcher = server or McpPipeServer()

    handle = kernel32.CreateNamedPipeW(
        pipe_name,
        pipe_access_duplex,
        pipe_type_byte | pipe_wait,
        max_instances,
        65536,
        65536,
        0,
        None,
    )
    if handle == invalid_handle:
        return 1
    try:
        if kernel32.ConnectNamedPipe(handle, None) == 0:
            return 1
        buf = ctypes.create_string_buffer(65536)
        read_bytes = wintypes.DWORD(0)
        while kernel32.ReadFile(handle, buf, 65536, ctypes.byref(read_bytes), None):
            if read_bytes.value == 0:
                break
            for raw_line in buf.raw[: read_bytes.value].decode("utf-8").splitlines():
                if not raw_line.strip():
                    continue
                resp = (json.dumps(dispatcher.handle_line(raw_line)) + "\n").encode("utf-8")
                written = wintypes.DWORD(0)
                kernel32.WriteFile(handle, resp, len(resp), ctypes.byref(written), None)
    finally:
        kernel32.CloseHandle(handle)
    return 0


def main() -> int:
    """Console entrypoint for pentagemd."""
    return serve_mcp_pipe()
