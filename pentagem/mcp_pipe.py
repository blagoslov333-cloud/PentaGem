"""Named Pipe JSON-RPC 2.0 server and Win32 client stream for PentaGem (pentagemd)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pentagem.adapters_cdp import (
    CDP_PIPE_NAME,
    CdpGeminiAppAdapter,
    CdpNotebookChatAdapter,
    CdpNotebookStudioAdapter,
    CdpRpcClientPort,
    CdpSupervisorUnavailableError,
    Win32CdpPipeClient,
)
from pentagem.adapters_rest import (
    HttpxColabApiAdapter,
    HttpxColabProxyStreamAdapter,
    HttpxNotebookRestAdapter,
    build_lazy_oauth_manager,
)
from pentagem.airgap import AirgapPolicyLoader
from pentagem.asset_cache import AssetCacheService
from pentagem.attestation import CloudSurface, ContextAttestationVerifier
from pentagem.cas import NvmeCasStore
from pentagem.cdp_supervisor import build_current_user_sddl
from pentagem.colab_compute import ColabComputeService
from pentagem.control_service import ControlService
from pentagem.dpapi import DpapiSecretStore
from pentagem.envelopes import BridgeResultEnvelope
from pentagem.gemini_app_bridge import GeminiAppBridgeService
from pentagem.hooks import load_or_create_host_hmac_key
from pentagem.nightly_ticket import NightlyTicketManager
from pentagem.notebook_studio import NotebookStudioService
from pentagem.notebook_sync import NotebookSyncService
from pentagem.oauth import REQUIRED_GOOGLE_SCOPES
from pentagem.ports import ClockPort
from pentagem.quota_pacer import AutoQuotaPacer
from pentagem.wal_saga import WalSagaStore

PIPE_NAME = r"\\.\pipe\pentagem_mcp"
MAX_FRAME_BYTES = 16 * 1024 * 1024  # 16 MiB
_ERROR_PIPE_BUSY = 231
_ERROR_FILE_NOT_FOUND = 2
_ERROR_BROKEN_PIPE = 109
_ERROR_PIPE_CONNECTED = 535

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


def _obj_schema(
    props: dict[str, dict[str, Any]],
    required: list[str] | None = None,
) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "bridge_gemini_app": _obj_schema(
        {
            "tool": {"type": "string"},
            "prompt": {"type": "string"},
            "aspect_ratio": {"type": "string"},
            "duration": {"type": "string"},
            "output_format": {"type": "string"},
            "attachment_paths": {"type": "array", "items": {"type": "string"}},
            "notebook_id": {"type": "string"},
            "notebook_title": {"type": "string"},
            "force_refresh": {"type": "boolean"},
            "confirmation_token": {"type": "string"},
            "async_queue": {"type": "boolean"},
            "workspace_root": {"type": "string"},
        },
        required=["tool", "prompt"],
    ),
    "bridge_notebook_studio": _obj_schema(
        {
            "notebook_id": {"type": "string"},
            "artifact_kind": {"type": "string"},
            "custom_prompt": {"type": "string"},
            "options": {"type": "object"},
            "force_refresh": {"type": "boolean"},
            "confirmation_token": {"type": "string"},
            "async_queue": {"type": "boolean"},
            "workspace_root": {"type": "string"},
        },
        required=["notebook_id", "artifact_kind"],
    ),
    "bridge_notebook_sync": _obj_schema(
        {
            "action": {"type": "string"},
            "notebook_id": {"type": "string"},
            "title": {"type": "string"},
            "body": {"type": "string"},
            "question": {"type": "string"},
            "slug": {"type": "string"},
            "version": {"type": "integer"},
            "page_size": {"type": "integer"},
            "file_paths": {"type": "array", "items": {"type": "string"}},
            "urls": {"type": "array", "items": {"type": "string"}},
            "drive_urls": {"type": "array", "items": {"type": "string"}},
            "inline_markdown": {"type": "object"},
            "include_second_brain": {"type": "boolean"},
            "force_refresh": {"type": "boolean"},
            "async_queue": {"type": "boolean"},
            "workspace_root": {"type": "string"},
        }
    ),
    "bridge_asset_lookup": _obj_schema(
        {
            "request_hash": {"type": "string"},
            "sha256": {"type": "string"},
            "tool": {"type": "string"},
            "job_id": {"type": "string"},
            "include_queue": {"type": "boolean"},
            "limit": {"type": "integer"},
            "workspace_root": {"type": "string"},
        }
    ),
    "bridge_colab_compute": _obj_schema(
        {
            "action": {"type": "string"},
            "script_or_notebook": {"type": "string"},
            "input_cas_hashes": {"type": "array", "items": {"type": "string"}},
            "batch_jobs": {"type": "array", "items": {"type": "object"}},
            "stop_on_error": {"type": "boolean"},
            "include_remote": {"type": "boolean"},
            "accelerator_tier": {"type": "string"},
            "exact_tier_only": {"type": "boolean"},
            "checkpoint_interval_sec": {"type": "integer"},
            "timeout_sec": {"type": "integer"},
            "job_id": {"type": "string"},
            "confirmation_token": {"type": "string"},
            "async_queue": {"type": "boolean"},
            "workspace_root": {"type": "string"},
        },
        required=["action"],
    ),
    "pentagem_control": _obj_schema(
        {
            "action": {"type": "string"},
            "slug": {"type": "string"},
            "stage": {"type": "string"},
            "gate": {"type": "string"},
            "approved": {"type": "boolean"},
            "thread_urls": {"type": "array", "items": {"type": "string"}},
            "metrics": {"type": "object"},
            "thresholds": {"type": "object"},
            "passed": {"type": "boolean"},
            "fallback_verdict": {"type": "string"},
            "nightly_ticket_path": {"type": "string"},
            "job_id": {"type": "string"},
            "parameters": {"type": "object"},
            "workspace_root": {"type": "string"},
        },
        required=["action"],
    ),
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

    def handle_line(self, line: str) -> dict[str, Any] | None:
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

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        if "id" not in req and isinstance(method, str):
            return None

        req_id = req.get("id")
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
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            tools = [
                {
                    "name": name,
                    "description": _TOOL_DESCRIPTIONS[name],
                    "inputSchema": _TOOL_SCHEMAS[name],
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
                err_body: dict[str, Any] = {"error": str(exc)}
                err_code = getattr(exc, "code", None)
                if err_code is not None:
                    err_body["error_code"] = err_code
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(err_body)}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _has_active_colab_leases(wal: WalSagaStore) -> bool:
    with wal._connect() as conn:  # noqa: SLF001
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='colab_gpu_leases'"
        ).fetchone()
        if has_tbl is None:
            return False
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM colab_gpu_leases WHERE status = 'ACTIVE'"
        ).fetchone()
        return bool(row and int(row["cnt"]) > 0)


def build_default_mcp_server(
    state_dir: Path | None = None,
    *,
    secret_store: DpapiSecretStore | None = None,
    clock: ClockPort | None = None,
    attestation: ContextAttestationVerifier | None = None,
    require_attestation: bool = True,
    oauth_client_id: str | None = None,
    http_client: Any | None = None,
    notebook_service: NotebookSyncService | None = None,
    colab_service: ColabComputeService | None = None,
    studio_service: NotebookStudioService | None = None,
    gemini_service: GeminiAppBridgeService | None = None,
    cdp_pipe_name: str = CDP_PIPE_NAME,
    cdp_client: CdpRpcClientPort | None = None,
) -> McpPipeServer:
    """Build a 6-tool McpPipeServer with fail-closed attestation and lazy REST bridges."""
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

    # Internal services use attestation=None so single-use tool_call_id nonces verify once.
    control = ControlService(
        quota_pacer=pacer,
        nightly_manager=nightly,
        attestation=None,
        airgap_loader=airgap,
        wal_store=wal,
    )

    state: dict[str, Any] = {
        "notebook": notebook_service,
        "colab": colab_service,
        "studio": studio_service,
        "gemini": gemini_service,
        "cdp_client": cdp_client,
        "reap_checked": False,
    }

    def _get_cdp_client() -> CdpRpcClientPort | None:
        if state["cdp_client"] is not None:
            return state["cdp_client"]
        if (root / "chrome-profile").is_dir():
            cli = Win32CdpPipeClient(pipe_name=cdp_pipe_name, max_attempts=2, auto_start=True)
            state["cdp_client"] = cli
            return cli
        return None

    def _get_notebook_service() -> NotebookSyncService | None:
        if state["notebook"] is not None:
            svc: NotebookSyncService = state["notebook"]
            if svc._cdp is None:  # noqa: SLF001
                cdp_cli = _get_cdp_client()
                if cdp_cli is not None:
                    svc._cdp = CdpNotebookChatAdapter(cdp_cli)  # noqa: SLF001
            return svc
        oauth_info = build_lazy_oauth_manager(
            root,
            secret_store=dpapi,
            clock=clk,
            client_id=oauth_client_id,
            http_client=http_client,
        )
        if oauth_info is None:
            return None
        mgr, _quota_project = oauth_info
        rest_adapter = HttpxNotebookRestAdapter(mgr, client=http_client)
        cdp_cli = _get_cdp_client()
        chat_port = CdpNotebookChatAdapter(cdp_cli) if cdp_cli is not None else None
        svc = NotebookSyncService(
            rest_port=rest_adapter,
            cdp_port=chat_port,
            asset_cache=cache,
            attestation=None,
            poll_interval_s=1.0 if http_client is None else 0.0,
        )
        state["notebook"] = svc
        return svc

    def _get_studio_service() -> NotebookStudioService | None:
        if state["studio"] is not None:
            return state["studio"]
        cdp_cli = _get_cdp_client()
        if cdp_cli is None:
            return None
        svc = NotebookStudioService(
            studio_port=CdpNotebookStudioAdapter(cdp_cli),
            asset_cache=cache,
            attestation=None,
        )
        state["studio"] = svc
        return svc

    def _get_gemini_service() -> GeminiAppBridgeService | None:
        if state["gemini"] is not None:
            return state["gemini"]
        cdp_cli = _get_cdp_client()
        if cdp_cli is None:
            return None
        svc = GeminiAppBridgeService(
            gemini_port=CdpGeminiAppAdapter(cdp_cli),
            asset_cache=cache,
            attestation=None,
        )
        state["gemini"] = svc
        return svc

    def _get_colab_service() -> ColabComputeService | None:
        svc: ColabComputeService | None = state["colab"]
        if svc is None:
            oauth_info = build_lazy_oauth_manager(
                root,
                secret_store=dpapi,
                clock=clk,
                client_id=oauth_client_id,
                http_client=http_client,
            )
            if oauth_info is None:
                return None
            mgr, quota_project = oauth_info

            def _token_provider() -> str:
                hdr = mgr.get_access_token(REQUIRED_GOOGLE_SCOPES).authorization
                return hdr.removeprefix("Bearer ").strip()

            svc = ColabComputeService(
                api=HttpxColabApiAdapter(client=http_client),
                proxy_stream=HttpxColabProxyStreamAdapter(client=http_client),
                cas=cas,
                wal=wal,
                clock=clk,
                user_project=quota_project,
                access_token_provider=_token_provider,
                quota_pacer=pacer,
                quota_snapshot_path=root / "colab_quota_snapshot.json",
            )
            state["colab"] = svc

        if not state["reap_checked"]:
            state["reap_checked"] = True
            if _has_active_colab_leases(wal):
                svc.reap_orphaned_leases()
        return svc

    if _has_active_colab_leases(wal):
        _get_colab_service()

    def _authorize(
        name: str,
        args: dict[str, Any],
        target_surface: CloudSurface | None,
        target_id: str | None = None,
    ) -> tuple[Path | None, dict[str, Any]]:
        if require_attestation or "_trusted_ctx" in args:
            verified = verifier.verify_and_authorize(
                tool_name=name,
                args=args,
                target_surface=target_surface,
                target_id=target_id,
            )
            if verified.args.get("workspace_root") is not None:
                effective_ws = Path(str(verified.args["workspace_root"])).resolve()
            else:
                effective_ws = verified.cwd
            return effective_ws, verified.args

        clean = {k: v for k, v in args.items() if k != "_trusted_ctx"}
        ws_raw = clean.get("workspace_root")
        ws = Path(str(ws_raw)).resolve() if ws_raw is not None else None
        return ws, clean

    def _asset_lookup_handler(name: str, args: dict[str, Any]) -> dict[str, Any]:
        ws, clean = _authorize(name, args, None)
        env = cache.lookup(
            request_hash=clean.get("request_hash"),
            sha256=clean.get("sha256"),
            tool=clean.get("tool"),
            job_id=clean.get("job_id"),
            include_queue=bool(clean.get("include_queue", False)),
            limit=int(clean.get("limit", 10)),
            workspace_root=ws or Path(".").resolve(),
        )
        return _json_safe(asdict(env))

    def _control_handler(name: str, args: dict[str, Any]) -> dict[str, Any]:
        ws, clean = _authorize(name, args, None)
        env = control.handle(
            action=str(clean.get("action", "")),
            slug=clean.get("slug"),
            stage=clean.get("stage"),
            gate=clean.get("gate"),
            approved=clean.get("approved"),
            thread_urls=clean.get("thread_urls"),
            metrics=clean.get("metrics"),
            thresholds=clean.get("thresholds"),
            passed=clean.get("passed"),
            fallback_verdict=clean.get("fallback_verdict"),
            nightly_ticket_path=clean.get("nightly_ticket_path"),
            job_id=clean.get("job_id"),
            parameters=clean.get("parameters"),
            workspace_root=ws,
            trusted_ctx=None,
        )
        return _json_safe(asdict(env))

    def _auth_required_envelope(
        surface: CloudSurface,
        tool_label: str,
        req_hash: str,
        remediation: str | None = None,
    ) -> dict[str, Any]:
        env = BridgeResultEnvelope(
            status="ERROR",
            tool=tool_label,
            request_hash=req_hash,
            zero_paid_api_cost=True,
            error_code="AUTH_REQUIRED",
            remediation=remediation
            or (
                f"Live {surface} runtime adapter is not initialized in pentagemd; "
                "set PENTAGEM_OAUTH_CLIENT_ID and complete `pentagem-cli auth google` "
                "and `pentagem-cli auth chrome` first."
            ),
        )
        return _json_safe(asdict(env))

    def _cache_before_gate(
        req_hash: str,
        tool_label: str,
        clean: dict[str, Any],
        ws: Path | None,
    ) -> dict[str, Any] | None:
        if ws is None or clean.get("force_refresh", False):
            return None
        cached = cache.lookup(
            request_hash=req_hash,
            sha256=None,
            tool=tool_label,
            job_id=clean.get("job_id"),
            include_queue=False,
            limit=1,
            workspace_root=ws,
        )
        if cached.status == "CACHE_HIT":
            return _json_safe(asdict(cached))
        return None

    def _notebook_sync_handler(name: str, args: dict[str, Any]) -> dict[str, Any]:
        raw_nb_id = args.get("notebook_id")
        target_id = str(raw_nb_id) if raw_nb_id is not None else None
        ws, clean = _authorize(name, args, "notebook", target_id)
        tool_label = str(clean.get("action") or "sync_sources")
        req_hash = AssetCacheService.compute_request_hash(name, _json_safe(clean))

        svc = _get_notebook_service()
        if svc is None:
            hit = _cache_before_gate(req_hash, tool_label, clean, ws)
            if hit is not None:
                return hit
            return _auth_required_envelope("notebook", tool_label, req_hash)

        try:
            env = svc.handle(
                action=clean.get("action"),
                notebook_id=clean.get("notebook_id"),
                title=clean.get("title"),
                body=clean.get("body"),
                question=clean.get("question"),
                slug=clean.get("slug"),
                version=clean.get("version"),
                page_size=clean.get("page_size"),
                file_paths=clean.get("file_paths"),
                urls=clean.get("urls"),
                drive_urls=clean.get("drive_urls"),
                inline_markdown=clean.get("inline_markdown"),
                include_second_brain=bool(clean.get("include_second_brain", False)),
                force_refresh=bool(clean.get("force_refresh", False)),
                async_queue=bool(clean.get("async_queue", False)),
                workspace_root=ws,
                trusted_ctx=None,
            )
            return _json_safe(asdict(env))
        except (CdpSupervisorUnavailableError, OSError):
            return _auth_required_envelope(
                "notebook",
                tool_label,
                req_hash,
                remediation=(
                    "pentagem-cdp-supervisor is offline; complete `pentagem-cli auth chrome` "
                    "and start `pentagem-cli cdp start`."
                ),
            )

    def _colab_handler(name: str, args: dict[str, Any]) -> dict[str, Any]:
        ws, clean = _authorize(name, args, "colab")
        req_hash = AssetCacheService.compute_request_hash(name, _json_safe(clean))

        svc = _get_colab_service()
        if svc is None:
            hit = _cache_before_gate(req_hash, "colab_compute", clean, ws)
            if hit is not None:
                return hit
            return _auth_required_envelope("colab", "colab_compute", req_hash)

        env = svc.handle(
            action=clean.get("action", "probe_quota"),
            script_or_notebook=clean.get("script_or_notebook"),
            input_cas_hashes=clean.get("input_cas_hashes"),
            accelerator_tier=clean.get("accelerator_tier", "H100"),
            exact_tier_only=bool(clean.get("exact_tier_only", False)),
            checkpoint_interval_sec=int(clean.get("checkpoint_interval_sec", 1800)),
            timeout_sec=int(clean.get("timeout_sec", 3600)),
            job_id=clean.get("job_id"),
            confirmation_token=clean.get("confirmation_token"),
            async_queue=bool(clean.get("async_queue", False)),
            workspace_root=ws,
            trusted_ctx=None,
            batch_jobs=clean.get("batch_jobs"),
            stop_on_error=bool(clean.get("stop_on_error", False)),
            include_remote=bool(clean.get("include_remote", False)),
        )
        return _json_safe(asdict(env))

    def _studio_handler(name: str, args: dict[str, Any]) -> dict[str, Any]:
        raw_nb_id = args.get("notebook_id")
        target_id = str(raw_nb_id) if raw_nb_id is not None else None
        ws, clean = _authorize(name, args, "notebook", target_id)
        tool_label = str(clean.get("artifact_kind") or "notebook_studio")
        req_hash = AssetCacheService.compute_request_hash(name, _json_safe(clean))
        hit = _cache_before_gate(req_hash, tool_label, clean, ws)
        if hit is not None:
            return hit
        svc = _get_studio_service()
        if svc is None:
            return _auth_required_envelope("notebook", tool_label, req_hash)
        try:
            env = svc.handle(
                notebook_id=str(clean.get("notebook_id", "")),
                artifact_kind=str(clean.get("artifact_kind", "")),
                custom_prompt=clean.get("custom_prompt"),
                options=clean.get("options"),
                force_refresh=bool(clean.get("force_refresh", False)),
                confirmation_token=clean.get("confirmation_token"),
                async_queue=bool(clean.get("async_queue", False)),
                workspace_root=ws,
                trusted_ctx=None,
            )
            return _json_safe(asdict(env))
        except (CdpSupervisorUnavailableError, OSError):
            return _auth_required_envelope(
                "notebook",
                tool_label,
                req_hash,
                remediation=(
                    "pentagem-cdp-supervisor is offline; complete `pentagem-cli auth chrome` "
                    "and start `pentagem-cli cdp start`."
                ),
            )

    def _gemini_handler(name: str, args: dict[str, Any]) -> dict[str, Any]:
        ws, clean = _authorize(name, args, "gemini_app")
        tool_label = str(clean.get("tool") or "gemini_app")
        req_hash = AssetCacheService.compute_request_hash(name, _json_safe(clean))
        hit = _cache_before_gate(req_hash, tool_label, clean, ws)
        if hit is not None:
            return hit
        svc = _get_gemini_service()
        if svc is None:
            return _auth_required_envelope("gemini_app", tool_label, req_hash)
        try:
            env = svc.handle(
                tool=str(clean.get("tool", "")),
                prompt=str(clean.get("prompt", "")),
                aspect_ratio=clean.get("aspect_ratio"),
                duration=clean.get("duration"),
                output_format=clean.get("output_format"),
                attachment_paths=clean.get("attachment_paths"),
                notebook_id=clean.get("notebook_id"),
                notebook_title=clean.get("notebook_title"),
                force_refresh=bool(clean.get("force_refresh", False)),
                confirmation_token=clean.get("confirmation_token"),
                async_queue=bool(clean.get("async_queue", False)),
                workspace_root=ws,
                trusted_ctx=None,
            )
            return _json_safe(asdict(env))
        except (CdpSupervisorUnavailableError, OSError):
            return _auth_required_envelope(
                "gemini_app",
                tool_label,
                req_hash,
                remediation=(
                    "pentagem-cdp-supervisor is offline; complete `pentagem-cli auth chrome` "
                    "and start `pentagem-cli cdp start`."
                ),
            )

    handlers: dict[str, ToolHandler] = {
        "bridge_asset_lookup": _asset_lookup_handler,
        "pentagem_control": _control_handler,
        "bridge_notebook_sync": _notebook_sync_handler,
        "bridge_notebook_studio": _studio_handler,
        "bridge_gemini_app": _gemini_handler,
        "bridge_colab_compute": _colab_handler,
    }
    return McpPipeServer(tool_handlers=handlers)


def iter_framed_lines(
    read_chunk: Callable[[], bytes],
    max_frame_bytes: int = MAX_FRAME_BYTES,
) -> Iterator[tuple[str | None, dict[str, Any] | None]]:
    """Accumulate arbitrary byte chunks into <=16 MiB newline-delimited UTF-8 frames."""
    buf = bytearray()
    draining_oversized = False

    while True:
        chunk = read_chunk()
        if not chunk:
            break
        start = 0
        while start < len(chunk):
            nl = chunk.find(b"\n", start)
            if nl == -1:
                piece = chunk[start:]
                if not draining_oversized:
                    if len(buf) + len(piece) > max_frame_bytes:
                        buf.clear()
                        draining_oversized = True
                    else:
                        buf.extend(piece)
                break

            piece = chunk[start:nl]
            start = nl + 1
            if draining_oversized:
                draining_oversized = False
                yield (
                    None,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Frame exceeds 16 MiB limit"},
                    },
                )
                continue

            if len(buf) + len(piece) > max_frame_bytes:
                buf.clear()
                yield (
                    None,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Frame exceeds 16 MiB limit"},
                    },
                )
                continue

            raw_line = bytes(buf) + piece
            buf.clear()
            if not raw_line.strip():
                continue
            try:
                yield raw_line.decode("utf-8"), None
            except UnicodeDecodeError as exc:
                yield (
                    None,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Invalid UTF-8 frame: {exc}"},
                    },
                )

    if draining_oversized:
        yield (
            None,
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Frame exceeds 16 MiB limit"},
            },
        )
    elif buf.strip():
        try:
            yield bytes(buf).decode("utf-8"), None
        except UnicodeDecodeError as exc:
            yield (
                None,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Invalid UTF-8 frame: {exc}"},
                },
            )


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


def _configure_win32_apis(kernel32: Any, advapi32: Any) -> Any:
    import ctypes
    from ctypes import wintypes

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    kernel32.CreateNamedPipeW.restype = wintypes.HANDLE

    kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.ConnectNamedPipe.restype = wintypes.BOOL

    kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    kernel32.DisconnectNamedPipe.restype = wintypes.BOOL

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.WaitNamedPipeW.restype = wintypes.BOOL

    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL

    kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel32.FlushFileBuffers.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = wintypes.DWORD
    return _SecurityAttributes


def _build_win32_security_attributes(sddl: str, kernel32: Any, advapi32: Any) -> tuple[Any, Any]:
    import ctypes

    sa_cls = _configure_win32_apis(kernel32, advapi32)
    sd = ctypes.c_void_p()
    ok = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl,
        1,  # SDDL_REVISION_1
        ctypes.byref(sd),
        None,
    )
    if not ok or not sd.value:
        raise RuntimeError(f"Failed to convert Win32 SDDL security descriptor: {sddl}")
    sa = sa_cls()
    sa.nLength = ctypes.sizeof(sa_cls)
    sa.lpSecurityDescriptor = sd.value
    sa.bInheritHandle = False
    return sa, sd


def _write_all(kernel32: Any, handle: Any, data: bytes) -> bool:
    import ctypes
    from ctypes import wintypes

    offset = 0
    written = wintypes.DWORD(0)
    while offset < len(data):
        view = data[offset:]
        chunk_buf = ctypes.create_string_buffer(view, len(view))
        ok = kernel32.WriteFile(
            handle,
            chunk_buf,
            len(view),
            ctypes.byref(written),
            None,
        )
        if not ok or written.value == 0:
            return False
        offset += int(written.value)
    return True


def _serve_client_session(
    handle: Any,
    dispatcher: McpPipeServer,
    kernel32: Any,
    sem: threading.Semaphore,
) -> None:
    import ctypes
    from ctypes import wintypes

    buf = ctypes.create_string_buffer(65536)
    read_bytes = wintypes.DWORD(0)

    def _read_chunk() -> bytes:
        ok = kernel32.ReadFile(handle, buf, 65536, ctypes.byref(read_bytes), None)
        if not ok or read_bytes.value == 0:
            return b""
        return bytes(buf.raw[: read_bytes.value])

    try:
        for line_text, frame_err in iter_framed_lines(_read_chunk, MAX_FRAME_BYTES):
            resp_obj = frame_err if frame_err is not None else dispatcher.handle_line(
                line_text or ""
            )
            if resp_obj is None:
                continue
            payload = (json.dumps(resp_obj) + "\n").encode("utf-8")
            if not _write_all(kernel32, handle, payload):
                break
            kernel32.FlushFileBuffers(handle)
    finally:
        kernel32.FlushFileBuffers(handle)
        kernel32.DisconnectNamedPipe(handle)
        kernel32.CloseHandle(handle)
        sem.release()


def serve_mcp_pipe(
    pipe_name: str = PIPE_NAME,
    max_instances: int = 8,
    server: McpPipeServer | None = None,
    max_sessions: int | None = None,
) -> int:
    """Serve JSON-RPC 2.0 over a multi-instance Windows Named Pipe with strict SID DACL."""
    if sys.platform != "win32":
        raise RuntimeError("Named Pipe server is only supported on Windows")

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    _configure_win32_apis(kernel32, advapi32)

    sid = _get_current_user_sid()
    if not sid:
        raise RuntimeError("Cannot determine current Windows user SID for Named Pipe DACL")
    sa, sd = _build_win32_security_attributes(build_current_user_sddl(sid), kernel32, advapi32)

    pipe_access_duplex = 0x00000003
    file_flag_first_pipe_instance = 0x00080000
    pipe_type_byte = 0x00000000
    pipe_wait = 0x00000000
    invalid_handle = wintypes.HANDLE(-1).value
    dispatcher = server or build_default_mcp_server()
    sa_ptr = ctypes.byref(sa)

    sem = threading.Semaphore(max(1, max_instances))
    workers: list[threading.Thread] = []
    sessions = 0
    try:
        while max_sessions is None or sessions < max_sessions:
            sem.acquire()
            open_mode = (
                pipe_access_duplex | file_flag_first_pipe_instance
                if sessions == 0
                else pipe_access_duplex
            )
            handle = kernel32.CreateNamedPipeW(
                pipe_name,
                open_mode,
                pipe_type_byte | pipe_wait,
                max_instances,
                65536,
                65536,
                0,
                sa_ptr,
            )
            if handle == invalid_handle or not handle:
                sem.release()
                return 1
            if kernel32.ConnectNamedPipe(handle, None) == 0:
                err = kernel32.GetLastError()
                if err != _ERROR_PIPE_CONNECTED:
                    kernel32.CloseHandle(handle)
                    sem.release()
                    return 1

            t = threading.Thread(
                target=_serve_client_session,
                args=(handle, dispatcher, kernel32, sem),
                daemon=True,
            )
            t.start()
            workers = [w for w in workers if w.is_alive()]
            workers.append(t)
            sessions += 1

        for w in workers:
            w.join(timeout=10.0)
    finally:
        for w in workers:
            if w.is_alive():
                w.join(timeout=2.0)
        kernel32.LocalFree(sd)
    return 0


class Win32PipeClientStream:
    """Line-buffered UTF-8 client stream over a 64-bit Win32 Named Pipe handle."""

    def __init__(self, handle: Any, kernel32: Any) -> None:
        self._handle = handle
        self._kernel32 = kernel32
        self._rx_buf = bytearray()
        self._closed = False

    def write(self, data: str) -> int:
        raw = data.encode("utf-8")
        if not _write_all(self._kernel32, self._handle, raw):
            raise OSError(f"WriteFile failed on Named Pipe: {self._kernel32.GetLastError()}")
        return len(data)

    def flush(self) -> None:
        self._kernel32.FlushFileBuffers(self._handle)

    def readline(self) -> str:
        import ctypes
        from ctypes import wintypes

        buf = ctypes.create_string_buffer(65536)
        read_bytes = wintypes.DWORD(0)
        while True:
            nl = self._rx_buf.find(b"\n")
            if nl != -1:
                line = bytes(self._rx_buf[: nl + 1])
                del self._rx_buf[: nl + 1]
                return line.decode("utf-8")
            ok = self._kernel32.ReadFile(self._handle, buf, 65536, ctypes.byref(read_bytes), None)
            if not ok or read_bytes.value == 0:
                if self._rx_buf:
                    rem = bytes(self._rx_buf)
                    self._rx_buf.clear()
                    return rem.decode("utf-8")
                return ""
            self._rx_buf.extend(buf.raw[: read_bytes.value])

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._kernel32.CloseHandle(self._handle)


def open_windows_named_pipe(
    pipe_name: str = PIPE_NAME,
    *,
    max_attempts: int = 8,
    initial_backoff_ms: int = 50,
    max_backoff_ms: int = 2000,
) -> Win32PipeClientStream:
    """Connect to a Windows Named Pipe using 64-bit safe CreateFileW + exponential backoff."""
    if sys.platform != "win32":
        raise RuntimeError("Windows Named Pipe client is only supported on Windows")

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    _configure_win32_apis(kernel32, advapi32)

    generic_rw = 0x80000000 | 0x40000000
    open_existing = 3
    invalid_handle = wintypes.HANDLE(-1).value
    backoff_ms = initial_backoff_ms

    for attempt in range(max_attempts):
        handle = kernel32.CreateFileW(pipe_name, generic_rw, 0, None, open_existing, 0, None)
        if handle != invalid_handle and handle:
            return Win32PipeClientStream(handle, kernel32)
        err = kernel32.GetLastError()
        if err not in (_ERROR_PIPE_BUSY, _ERROR_FILE_NOT_FOUND) or attempt == max_attempts - 1:
            raise OSError(f"Failed to connect to {pipe_name} (winerror={err})")
        kernel32.WaitNamedPipeW(pipe_name, backoff_ms)
        time.sleep(backoff_ms / 1000.0)
        backoff_ms = min(max_backoff_ms, backoff_ms * 2)

    raise OSError(f"Exhausted retries connecting to {pipe_name}")


def _wait_for_pipe_ready(pipe_name: str, timeout_ms: int = 2000) -> bool:
    if sys.platform != "win32":
        return True
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.WaitNamedPipeW.restype = wintypes.BOOL
    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = wintypes.DWORD

    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        if kernel32.WaitNamedPipeW(pipe_name, 50):
            return True
        if kernel32.GetLastError() != _ERROR_FILE_NOT_FOUND:
            return True
        time.sleep(0.05)
    return False


def _spawn_detached_pipe_daemon(
    pipe_name: str,
    subcommand: Sequence[str],
    mutex_name: str,
) -> int:
    """Spawn a detached Win32 background pipe daemon serialized under a named mutex."""
    cmd = [sys.executable, "-m", "pentagem.cli", *subcommand, "--pipe-name", pipe_name]
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform != "win32":
        proc = subprocess.Popen(cmd, **popen_kwargs)
        return int(proc.pid)

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    mutex = kernel32.CreateMutexW(None, False, mutex_name)
    if mutex:
        kernel32.WaitForSingleObject(mutex, 5000)
    try:
        if _wait_for_pipe_ready(pipe_name, timeout_ms=60):
            return 0
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        popen_kwargs["creationflags"] = detached | new_group | no_window
        proc = subprocess.Popen(cmd, **popen_kwargs)
        _wait_for_pipe_ready(pipe_name, timeout_ms=2500)
        return int(proc.pid)
    finally:
        if mutex:
            kernel32.ReleaseMutex(mutex)
            kernel32.CloseHandle(mutex)


def spawn_detached_mcp_daemon(pipe_name: str = PIPE_NAME) -> int:
    """Spawn a detached background pentagemd daemon if none is listening on pipe_name."""
    return _spawn_detached_pipe_daemon(
        pipe_name,
        ("daemon", "start"),
        "Local\\pentagem_mcp_spawn_lock",
    )


def connect_or_start_mcp_pipe(
    pipe_name: str = PIPE_NAME,
    *,
    opener: Callable[..., Any] | None = None,
    daemon_spawner: Callable[[str], int] | None = None,
) -> Any:
    """Connect to pentagemd Named Pipe, auto-spawning a detached daemon on winerror=2."""
    open_fn = opener or open_windows_named_pipe
    try:
        return open_fn(pipe_name, max_attempts=2, initial_backoff_ms=50, max_backoff_ms=100)
    except OSError as exc:
        if getattr(exc, "winerror", None) != _ERROR_FILE_NOT_FOUND and "winerror=2" not in str(exc):
            raise
    spawner = daemon_spawner or spawn_detached_mcp_daemon
    spawner(pipe_name)
    return open_fn(pipe_name, max_attempts=20, initial_backoff_ms=100, max_backoff_ms=500)


def main() -> int:
    """Console entrypoint for pentagemd."""
    return serve_mcp_pipe()
