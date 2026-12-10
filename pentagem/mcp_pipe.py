"""Named Pipe JSON-RPC 2.0 server for PentaGem (pentagemd)."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pentagem.airgap import AirgapPolicyLoader
from pentagem.asset_cache import AssetCacheService
from pentagem.attestation import CloudSurface, ContextAttestationVerifier
from pentagem.cas import NvmeCasStore
from pentagem.cdp_supervisor import build_current_user_sddl
from pentagem.control_service import ControlService
from pentagem.dpapi import DpapiSecretStore
from pentagem.envelopes import BridgeResultEnvelope
from pentagem.hooks import load_or_create_host_hmac_key
from pentagem.nightly_ticket import NightlyTicketManager
from pentagem.ports import ClockPort
from pentagem.quota_pacer import AutoQuotaPacer
from pentagem.wal_saga import WalSagaStore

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


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)


def _default_handler(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "tool": name, "arguments": arguments}


def _json_safe(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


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


def build_default_mcp_server(
    state_dir: Path | None = None,
    *,
    secret_store: DpapiSecretStore | None = None,
    clock: ClockPort | None = None,
    attestation: ContextAttestationVerifier | None = None,
) -> McpPipeServer:
    """Build a 6-tool McpPipeServer wired to local CAS, WAL, Quota, Airgap, and Control."""
    root = state_dir or (Path.home() / ".pentagem")
    root.mkdir(parents=True, exist_ok=True)
    clk: ClockPort = clock or _SystemClock()
    dpapi = secret_store or DpapiSecretStore()

    cas = NvmeCasStore(root / "cas", clock=clk)
    cache = AssetCacheService(cas, clock=clk)
    wal = WalSagaStore(root / "pentagem_wal.db", clock=clk)
    pacer = AutoQuotaPacer(root / "quota.db", clock=clk)
    nightly = NightlyTicketManager(dpapi_store=dpapi, clock=clk)
    airgap = AirgapPolicyLoader(secret_store=dpapi, clock=clk)

    if attestation is None:
        hmac_key = load_or_create_host_hmac_key(
            key_path=root / "attestation_hmac.dpapi",
            secret_store=dpapi,
        )
        verifier = ContextAttestationVerifier(hmac_key=hmac_key, airgap_loader=airgap, clock=clk)
    else:
        verifier = attestation

    control = ControlService(
        quota_pacer=pacer,
        nightly_manager=nightly,
        attestation=verifier,
        airgap_loader=airgap,
        wal_store=wal,
    )

    def _asset_lookup_handler(_name: str, args: dict[str, Any]) -> dict[str, Any]:
        ws = Path(str(args.get("workspace_root", ".")))
        env = cache.lookup(
            request_hash=args.get("request_hash"),
            sha256=args.get("sha256"),
            tool=args.get("tool"),
            job_id=args.get("job_id"),
            include_queue=bool(args.get("include_queue", False)),
            limit=int(args.get("limit", 10)),
            workspace_root=ws,
        )
        return _json_safe(asdict(env))

    def _control_handler(_name: str, args: dict[str, Any]) -> dict[str, Any]:
        ws_raw = args.get("workspace_root")
        ws = Path(str(ws_raw)) if ws_raw is not None else None
        env = control.handle(
            action=str(args.get("action", "")),
            slug=args.get("slug"),
            stage=args.get("stage"),
            gate=args.get("gate"),
            approved=args.get("approved"),
            thread_urls=args.get("thread_urls"),
            metrics=args.get("metrics"),
            thresholds=args.get("thresholds"),
            passed=args.get("passed"),
            fallback_verdict=args.get("fallback_verdict"),
            nightly_ticket_path=args.get("nightly_ticket_path"),
            job_id=args.get("job_id"),
            parameters=args.get("parameters"),
            workspace_root=ws,
            trusted_ctx=args.get("_trusted_ctx"),
        )
        return _json_safe(asdict(env))

    def _make_bridge_handler(
        surface: CloudSurface,
        default_tool: str,
    ) -> ToolHandler:
        def _handler(name: str, args: dict[str, Any]) -> dict[str, Any]:
            if "_trusted_ctx" in args:
                verifier.verify_and_authorize(tool_name=name, args=args, target_surface=surface)

            ws_raw = args.get("workspace_root")
            tool_label = str(args.get("tool") or args.get("artifact_kind") or default_tool)
            req_hash = AssetCacheService.compute_request_hash(name, dict(args))
            if ws_raw is not None and not args.get("force_refresh", False):
                cached = cache.lookup(
                    request_hash=req_hash,
                    sha256=None,
                    tool=tool_label,
                    job_id=args.get("job_id"),
                    include_queue=False,
                    limit=1,
                    workspace_root=Path(str(ws_raw)),
                )
                if cached.status == "CACHE_HIT":
                    return _json_safe(asdict(cached))

            env = BridgeResultEnvelope(
                status="ERROR",
                tool=tool_label,
                request_hash=req_hash,
                zero_paid_api_cost=True,
                error_code="AUTH_REQUIRED",
                remediation=(
                    f"Live {surface} runtime adapter is not initialized in pentagemd; "
                    "complete `pentagem-cli auth google` and `pentagem-cli auth chrome` first."
                ),
            )
            return _json_safe(asdict(env))

        return _handler

    handlers: dict[str, ToolHandler] = {
        "bridge_asset_lookup": _asset_lookup_handler,
        "pentagem_control": _control_handler,
        "bridge_notebook_sync": _make_bridge_handler("notebook", "notebook_sync"),
        "bridge_notebook_studio": _make_bridge_handler("notebook", "notebook_studio"),
        "bridge_gemini_app": _make_bridge_handler("gemini_app", "gemini_app"),
        "bridge_colab_compute": _make_bridge_handler("colab", "colab_compute"),
    }
    return McpPipeServer(tool_handlers=handlers)


def _get_current_user_sid() -> str | None:
    if sys.platform != "win32":
        return None
    import subprocess

    proc = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or "," not in proc.stdout:
        return None
    parts = [p.strip().strip('"') for p in proc.stdout.strip().split(",")]
    return parts[-1] if parts else None


def _build_win32_security_attributes(sddl: str) -> tuple[Any, Any] | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    advapi32 = ctypes.windll.advapi32
    sd = wintypes.LPVOID()
    ok = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl,
        1,  # SDDL_REVISION_1
        ctypes.byref(sd),
        None,
    )
    if not ok:
        return None
    sa = _SecurityAttributes()
    sa.nLength = ctypes.sizeof(_SecurityAttributes)
    sa.lpSecurityDescriptor = sd
    sa.bInheritHandle = False
    return sa, sd


def serve_mcp_pipe(
    pipe_name: str = PIPE_NAME,
    max_instances: int = 8,
    server: McpPipeServer | None = None,
    max_sessions: int | None = None,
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
    dispatcher = server or build_default_mcp_server()

    sa_bundle = None
    sid = _get_current_user_sid()
    if sid:
        sa_bundle = _build_win32_security_attributes(build_current_user_sddl(sid))

    sa_ptr = ctypes.byref(sa_bundle[0]) if sa_bundle is not None else None
    sessions = 0
    try:
        while max_sessions is None or sessions < max_sessions:
            handle = kernel32.CreateNamedPipeW(
                pipe_name,
                pipe_access_duplex,
                pipe_type_byte | pipe_wait,
                max_instances,
                65536,
                65536,
                0,
                sa_ptr,
            )
            if handle == invalid_handle:
                return 1
            try:
                if kernel32.ConnectNamedPipe(handle, None) == 0:
                    err = kernel32.GetLastError()
                    if err != 535:  # ERROR_PIPE_CONNECTED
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
                    kernel32.FlushFileBuffers(handle)
                kernel32.DisconnectNamedPipe(handle)
            finally:
                kernel32.CloseHandle(handle)
            sessions += 1
    finally:
        if sa_bundle is not None:
            kernel32.LocalFree(sa_bundle[1])
    return 0


def main() -> int:
    """Console entrypoint for pentagemd."""
    return serve_mcp_pipe()
