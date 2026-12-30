"""Headless CLI (pentagem-cli) with zero-timer reactive wakeup."""

from __future__ import annotations

import argparse
import http.server
import json
import os
import signal
import socket
import sqlite3
import sys
import threading
import time
import webbrowser
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import parse_qs, urlparse, urlunparse

from pentagem.adapters_cdp import (
    CDP_PIPE_NAME,
    CdpRpcClientPort,
    CdpSupervisorUnavailableError,
    Win32CdpPipeClient,
    default_chrome_executable,
    serve_cdp_supervisor_pipe,
)
from pentagem.adapters_rest import (
    HttpxColabApiAdapter,
    HttpxColabProxyStreamAdapter,
    build_lazy_oauth_manager,
)
from pentagem.airgap import AirgapAllowlist, AirgapPolicyLoader
from pentagem.cas import NvmeCasStore
from pentagem.chrome_auth import ChromeCleanAuthBootstrap
from pentagem.colab_compute import ColabComputeService
from pentagem.colab_quota import (
    DEFAULT_BILLING_DAY,
    DEFAULT_MONTHLY_GRANT_CU,
    ColabQuotaSnapshot,
    compute_expiry_pacing,
    fetch_live_ccu_info_via_cdp,
    load_quota_snapshot,
    rates_table_dict,
    save_quota_snapshot,
)
from pentagem.cutover import CutoverManager
from pentagem.dpapi import DpapiSecretStore
from pentagem.mcp_pipe import PIPE_NAME, build_default_mcp_server, serve_mcp_pipe
from pentagem.nightly_runner import NightlyRunner
from pentagem.nightly_ticket import NightlyTicketManager
from pentagem.oauth import REQUIRED_GOOGLE_SCOPES, AuthRequiredError, GooglePkceAuthManager
from pentagem.plugin_bridge_sync import sync_owned_plugin_bridges
from pentagem.ports import BrowserLauncherPort, ClockPort, OAuthHttpPort
from pentagem.quota_pacer import AutoQuotaPacer
from pentagem.wal_saga import JobState, WalSagaStore
from pentagem.worker_profiles import (
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    DEFAULT_LOG_MAX_CHARS,
    compute_transcript_meter,
    format_passive_meter_line,
    get_worker_profile,
    middle_truncate_log,
    profiles_summary_dict,
    select_profile_for_model,
)

_TERMINAL_OR_GATE_STATES = {
    JobState.COMPLETED,
    JobState.QUARANTINED,
    JobState.FAILED,
}


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)


class _HttpxOAuthHttpPort:
    def post_form(
        self,
        url: str,
        data: Mapping[str, str],
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, Mapping[str, object]]:
        import httpx

        resp = httpx.post(url, data=dict(data), headers=dict(headers or {}), timeout=30.0)
        return resp.status_code, resp.json()


def _emit(out: TextIO, payload: dict[str, Any]) -> None:
    out.write(json.dumps(payload) + "\n")
    out.flush()


def _default_chrome_exe() -> str | Path:
    return default_chrome_executable()


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok and int(code.value) == 259)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pentagem-cli")
    sub = parser.add_subparsers(dest="command", required=True)

    auth_p = sub.add_parser("auth")
    auth_p.add_argument("provider", choices=["google", "chrome"])
    auth_p.add_argument("--client-id", default=os.environ.get("PENTAGEM_OAUTH_CLIENT_ID", ""))
    auth_p.add_argument("--client-secret", default=None)
    auth_p.add_argument("--credentials-file", type=Path, default=None)
    auth_p.add_argument(
        "--quota-project", default=os.environ.get("PENTAGEM_QUOTA_PROJECT", "")
    )
    auth_p.add_argument("--redirect-uri", default="http://127.0.0.1:8765/callback")
    auth_p.add_argument("--code", default=None)
    auth_p.add_argument("--code-verifier", default=None)
    auth_p.add_argument(
        "--token-path", type=Path, default=Path.home() / ".pentagem" / "oauth_token.dpapi"
    )
    auth_p.add_argument("--interactive", action="store_true")
    auth_p.add_argument("--manual", action="store_true")
    auth_p.add_argument("--reuse-existing", action="store_true")
    auth_p.add_argument(
        "--profile-dir", type=Path, default=Path.home() / ".pentagem" / "chrome-profile"
    )
    auth_p.add_argument("--chrome-exe", default=None)

    daemon_p = sub.add_parser("daemon")
    daemon_p.add_argument("action", choices=["start", "stop", "status"])
    daemon_p.add_argument("--state-dir", type=Path, default=Path.home() / ".pentagem")
    daemon_p.add_argument("--pipe-name", default=PIPE_NAME)

    cdp_p = sub.add_parser("cdp")
    cdp_p.add_argument("action", choices=["start", "status", "stop", "open-tab", "close-tab"])
    cdp_p.add_argument("--state-dir", type=Path, default=Path.home() / ".pentagem")
    cdp_p.add_argument("--pipe-name", default=CDP_PIPE_NAME)
    cdp_p.add_argument(
        "--profile-dir", type=Path, default=Path.home() / ".pentagem" / "chrome-profile"
    )
    cdp_p.add_argument("--chrome-exe", default=None)
    cdp_p.add_argument("--url", default="about:blank")
    cdp_p.add_argument("--target-id", default=None)

    quota_p = sub.add_parser("quota")
    quota_p.add_argument("action", choices=["status", "reset"])
    quota_p.add_argument("--db-path", type=Path, default=Path.home() / ".pentagem" / "quota.db")
    quota_p.add_argument("--snapshot-path", type=Path, default=None)
    quota_p.add_argument("--live-cu-balance", type=float, default=None)
    quota_p.add_argument("--days-left", type=int, default=None)
    quota_p.add_argument("--monthly-pool-cu", type=float, default=DEFAULT_MONTHLY_GRANT_CU)
    quota_p.add_argument("--billing-day", type=int, default=None)
    quota_p.add_argument("--reason", default="operator_reset")

    colab_p = sub.add_parser("colab")
    colab_p.add_argument("action", choices=["status", "rates", "reap", "snapshot"])
    colab_p.add_argument("--state-dir", type=Path, default=Path.home() / ".pentagem")
    colab_p.add_argument("--remote", action="store_true")
    colab_p.add_argument("--balance-cu", type=float, default=None)
    colab_p.add_argument("--subscription-tier", default="SUBSCRIPTION_TIER_PRO_PLUS")
    colab_p.add_argument("--billing-day", type=int, default=DEFAULT_BILLING_DAY)
    colab_p.add_argument("--monthly-grant-cu", type=float, default=DEFAULT_MONTHLY_GRANT_CU)
    colab_p.add_argument("--source", default="manual_operator_snapshot")
    colab_p.add_argument("--live-cdp", action="store_true")
    colab_p.add_argument("--cdp-pipe-name", default=CDP_PIPE_NAME)
    colab_p.add_argument("--client-id", default=None)

    airgap_p = sub.add_parser("airgap")
    airgap_p.add_argument("action", choices=["sign", "verify"])
    airgap_p.add_argument("--workspace-root", type=Path, default=Path("."))
    airgap_p.add_argument("--allow-zero-oauth-colab", action="store_true")
    airgap_p.add_argument("--notebook-id", action="append", default=[])
    airgap_p.add_argument("--expires-hours", type=int, default=24)
    airgap_p.add_argument(
        "--surface", choices=["drive", "colab", "notebook", "gemini_app"], default=None
    )
    airgap_p.add_argument("--target-id", default=None)

    nightly_p = sub.add_parser("nightly")
    nightly_p.add_argument("action", choices=["sign", "run"])
    nightly_p.add_argument(
        "--queue-path", type=Path, default=Path.home() / ".pentagem" / "nightly_queue.yaml"
    )
    nightly_p.add_argument(
        "--command-center-dir",
        type=Path,
        default=Path(r"G:\My Drive\Penta_OS\00_Command_Center"),
    )
    nightly_p.add_argument("--daily-cu-budget", type=int, default=50)

    wait_p = sub.add_parser("wait")
    wait_p.add_argument("--job-id", required=True)
    wait_p.add_argument(
        "--wal-path",
        type=Path,
        default=Path.home() / ".pentagem" / "pentagem_wal.db",
    )
    wait_p.add_argument("--timeout-s", type=float, default=30.0)

    cutover_p = sub.add_parser("cutover")
    mode_grp = cutover_p.add_mutually_exclusive_group(required=True)
    mode_grp.add_argument("--verify", action="store_true")
    mode_grp.add_argument("--apply", action="store_true")
    mode_grp.add_argument("--rollback", action="store_true")
    mode_grp.add_argument("--sync-bridges", action="store_true")
    cutover_p.add_argument("--dry-run", action="store_true")
    cutover_p.add_argument("--target-root", type=Path, default=None)
    cutover_p.add_argument("--extra-rules-dir", type=Path, default=None)
    cutover_p.add_argument("--plugins-root", type=Path, default=None)

    dr_p = sub.add_parser("deep-research")
    dr_p.add_argument(
        "action",
        choices=["budget-check", "benchmark-phase1", "harvest", "batch"],
    )
    dr_p.add_argument("--prompt", default=None)
    dr_p.add_argument("--prompt-file", type=Path, default=None)
    dr_p.add_argument("--runs", type=int, default=3)
    dr_p.add_argument(
        "--pause-on-plan",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    dr_p.add_argument("--timeout-s", type=float, default=180.0)
    dr_p.add_argument("--url", action="append", default=[])
    dr_p.add_argument(
        "--reuse-tab",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    dr_p.add_argument("--jobs-json", type=Path, default=None)
    dr_p.add_argument(
        "--manifest",
        type=Path,
        default=Path.home() / ".pentagem" / "deep_research_manifest.json",
    )
    dr_p.add_argument("--max-tabs", type=int, default=3)
    dr_p.add_argument("--initial-inflight", type=int, default=4)
    dr_p.add_argument("--max-inflight", type=int, default=6)
    dr_p.add_argument("--sweep-interval", type=float, default=90.0)
    dr_p.add_argument("--max-age-s", type=float, default=4800.0)
    dr_p.add_argument("--force", action="store_true")

    wk_p = sub.add_parser("worker")
    wk_p.add_argument("action", choices=["profiles", "prompt", "meter", "truncate-log"])
    wk_p.add_argument("--profile", default=None)
    wk_p.add_argument("--model", default=None)
    wk_p.add_argument("--needs-mcp", action="store_true")
    wk_p.add_argument("--transcript", type=Path, default=None)
    wk_p.add_argument(
        "--rate-card",
        choices=["freehand_repo", "paper_app_c"],
        default="freehand_repo",
    )
    wk_p.add_argument("--context-window", type=int, default=DEFAULT_CONTEXT_WINDOW_TOKENS)
    wk_p.add_argument("--log-file", type=Path, default=None)
    wk_p.add_argument("--max-chars", type=int, default=DEFAULT_LOG_MAX_CHARS)
    wk_p.add_argument("--out-log", type=Path, default=None)

    return parser


def _lookup_colab_lease_state(wal_path: Path, job_id: str) -> dict[str, Any] | None:
    if not wal_path.is_file():
        return None
    try:
        conn = sqlite3.connect(wal_path, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT job_id, runtime_id, tier, status, created_at "
                "FROM colab_gpu_leases WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _handle_wait(job_id: str, wal_path: Path, timeout_s: float, out: TextIO) -> int:
    store = WalSagaStore(wal_path, clock=_SystemClock())
    done_event = threading.Event()
    deadline = threading.Event()
    timer = threading.Timer(timeout_s, deadline.set)
    timer.daemon = True
    timer.start()
    try:
        while not deadline.is_set():
            rec = store.get_job(job_id)
            if rec is not None and rec.state in _TERMINAL_OR_GATE_STATES:
                payload = dict(rec.payload) if isinstance(rec.payload, dict) else {}
                out_obj: dict[str, Any] = {
                    "job_id": rec.job_id,
                    "state": rec.state.value,
                    "error_code": payload.get("error_code") or getattr(rec, "error_code", None),
                }
                for key in (
                    "status",
                    "cas_hash",
                    "output_cas_hashes",
                    "elapsed_sec",
                    "estimated_cu_burned",
                    "tier_used",
                    "remediation",
                    "error",
                    "output",
                ):
                    if key in payload and payload[key] is not None:
                        out_obj[key] = payload[key]
                _emit(out, out_obj)
                return 0 if rec.state == JobState.COMPLETED else 2
            if rec is None:
                lease = _lookup_colab_lease_state(wal_path, job_id)
                if lease is not None and str(lease.get("status", "")).upper() == "RELEASED":
                    _emit(
                        out,
                        {
                            "job_id": job_id,
                            "state": "RELEASED",
                            "runtime_id": lease.get("runtime_id"),
                            "tier": lease.get("tier"),
                        },
                    )
                    return 0
            done_event.wait(0.05)
    finally:
        timer.cancel()

    _emit(out, {"job_id": job_id, "state": "TIMEOUT"})
    return 3


def _load_oauth_client_from_json(path: Path) -> tuple[str, str | None]:
    data = json.loads(path.read_text(encoding="utf-8"))
    sec = data.get("installed") or data.get("web") or data
    if not isinstance(sec, dict):
        return "", None
    cid = str(sec.get("client_id", "")).strip()
    secret = str(sec.get("client_secret", "")).strip() or None
    return cid, secret


def _extract_oauth_code(raw: str) -> str:
    text = raw.strip()
    if "code=" in text:
        qs = parse_qs(urlparse(text).query)
        codes = qs.get("code")
        if codes and codes[0].strip():
            return codes[0].strip()
    return text


def _is_loopback_port_available(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _resolve_interactive_redirect_uri(redirect_uri: str, out: TextIO) -> str:
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8765
    if host not in {"127.0.0.1", "localhost"}:
        return redirect_uri
    if _is_loopback_port_available(host, port):
        return redirect_uri
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((host, 0))
        free_port = int(probe.getsockname()[1])
    finally:
        probe.close()
    rebound = urlunparse(parsed._replace(netloc=f"{host}:{free_port}"))
    out.write(
        f"Note: {host}:{port} is already in use; switching OAuth callback to {rebound}\n"
    )
    out.flush()
    return rebound


def _receive_oauth_callback_code(
    redirect_uri: str,
    authorize_url: str,
    out: TextIO,
    timeout_s: float = 300.0,
) -> str:
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8765
    expected_path = parsed.path or "/callback"
    captured: dict[str, str] = {}

    class _CallbackServer(http.server.HTTPServer):
        allow_reuse_address = False

        def server_bind(self) -> None:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            req_url = urlparse(self.path)
            if req_url.path != expected_path:
                self.send_response(404)
                self.end_headers()
                return
            qs = parse_qs(req_url.query)
            if "code" in qs and qs["code"]:
                captured["code"] = qs["code"][0].strip()
                body = (
                    b"<html><body><h2>PentaGem OAuth OK</h2>"
                    b"<p>You can close this tab and return to PowerShell.</p>"
                    b"</body></html>"
                )
                self.send_response(200)
            else:
                captured["error"] = (qs.get("error") or ["missing_code"])[0]
                body = b"<html><body><h2>PentaGem OAuth Failed</h2></body></html>"
                self.send_response(400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    server = _CallbackServer((host, port), _Handler)
    server.timeout = 1.0
    out.write(
        f"Opening browser (or open manually):\n{authorize_url}\n"
        f"Waiting for callback on {redirect_uri}...\n"
    )
    out.flush()
    try:
        try:
            webbrowser.open(authorize_url)
        except Exception:
            pass
        deadline = time.monotonic() + timeout_s
        while "code" not in captured and "error" not in captured:
            if time.monotonic() >= deadline:
                break
            server.handle_request()
    finally:
        server.server_close()
    return captured.get("code", "")


def _handle_auth(
    args: argparse.Namespace,
    *,
    dpapi: DpapiSecretStore,
    http: OAuthHttpPort,
    launcher: BrowserLauncherPort | None,
    clock: ClockPort,
    stdin: TextIO,
    out: TextIO,
) -> int:
    if args.provider == "chrome":
        exe = args.chrome_exe or _default_chrome_exe()
        bootstrap = ChromeCleanAuthBootstrap(launcher=launcher, chrome_executable=exe)
        pid = bootstrap.launch_clean_profile(args.profile_dir)
        _emit(
            out,
            {
                "command": "auth",
                "provider": "chrome",
                "status": "launched",
                "pid": pid,
                "profile_dir": str(args.profile_dir),
            },
        )
        return 0

    client_id = args.client_id.strip()
    client_secret = (args.client_secret or "").strip() or None
    quota_project = args.quota_project.strip()
    if args.credentials_file is not None:
        file_cid, file_secret = _load_oauth_client_from_json(args.credentials_file)
        client_id = client_id or file_cid
        client_secret = client_secret or file_secret

    if not client_id:
        _emit(
            out,
            {
                "command": "auth",
                "provider": "google",
                "error": "--client-id or --credentials-file is required",
            },
        )
        return 2

    if (
        args.reuse_existing
        and args.token_path.is_file()
        and (not client_secret or not quota_project)
    ):
        existing_mgr = GooglePkceAuthManager(
            client_id=client_id,
            http=http,
            secret_store=dpapi,
            token_path=args.token_path,
            clock=clock,
        )
        try:
            existing_rec = existing_mgr._load_record()  # noqa: SLF001
        except AuthRequiredError:
            existing_rec = None
        if existing_rec is not None:
            client_secret = client_secret or existing_rec.client_secret
            quota_project = quota_project or existing_rec.quota_project.strip()

    mgr = GooglePkceAuthManager(
        client_id=client_id,
        http=http,
        secret_store=dpapi,
        token_path=args.token_path,
        clock=clock,
        client_secret=client_secret,
    )
    if args.code:
        if not args.code_verifier or not quota_project:
            _emit(
                out,
                {
                    "command": "auth",
                    "provider": "google",
                    "error": "--code-verifier and --quota-project are required with --code",
                },
            )
            return 2
        rec = mgr.exchange_code(
            code=_extract_oauth_code(args.code),
            code_verifier=args.code_verifier.strip(),
            redirect_uri=args.redirect_uri,
            quota_project=quota_project,
        )
        _emit(
            out,
            {
                "command": "auth",
                "provider": "google",
                "status": "sealed",
                "quota_project": rec.quota_project,
                "token_path": str(args.token_path),
                "scopes": list(rec.scopes),
            },
        )
        return 0

    effective_redirect_uri = args.redirect_uri
    if args.interactive and stdin is sys.stdin and not args.manual:
        effective_redirect_uri = _resolve_interactive_redirect_uri(effective_redirect_uri, out)

    challenge = mgr.build_authorize_url(REQUIRED_GOOGLE_SCOPES, effective_redirect_uri)
    if args.interactive:
        if not quota_project:
            _emit(
                out,
                {
                    "command": "auth",
                    "provider": "google",
                    "error": "Interactive code and --quota-project are required",
                },
            )
            return 2
        if stdin is sys.stdin and not args.manual:
            code = _receive_oauth_callback_code(effective_redirect_uri, challenge.authorize_url, out)
        else:
            out.write(f"Open in browser:\n{challenge.authorize_url}\nPaste ?code= value: ")
            out.flush()
            code = _extract_oauth_code(stdin.readline())
        if not code:
            _emit(
                out,
                {
                    "command": "auth",
                    "provider": "google",
                    "error": "Interactive code and --quota-project are required",
                },
            )
            return 2
        rec = mgr.exchange_code(
            code=code,
            code_verifier=challenge.code_verifier,
            redirect_uri=effective_redirect_uri,
            quota_project=quota_project,
        )
        _emit(
            out,
            {
                "command": "auth",
                "provider": "google",
                "status": "sealed",
                "quota_project": rec.quota_project,
                "token_path": str(args.token_path),
                "scopes": list(rec.scopes),
            },
        )
        return 0

    _emit(
        out,
        {
            "command": "auth",
            "provider": "google",
            "status": "challenge",
            "authorize_url": challenge.authorize_url,
            "code_verifier": challenge.code_verifier,
            "code_challenge": challenge.code_challenge,
            "redirect_uri": args.redirect_uri,
            "token_path": str(args.token_path),
        },
    )
    return 0


def _handle_daemon(
    args: argparse.Namespace,
    *,
    dpapi: DpapiSecretStore,
    clock: ClockPort,
    out: TextIO,
) -> int:
    args.state_dir.mkdir(parents=True, exist_ok=True)
    pid_file = args.state_dir / "pentagemd.pid"

    if args.action == "start":
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
        try:
            server = build_default_mcp_server(
                state_dir=args.state_dir,
                secret_store=dpapi,
                clock=clock,
            )
            return serve_mcp_pipe(pipe_name=args.pipe_name, server=server)
        finally:
            if pid_file.exists():
                pid_file.unlink()

    if args.action == "stop":
        stopped, pid = _stop_pid_file(pid_file)
        _emit(out, {"command": "daemon", "action": "stop", "stopped": stopped, "pid": pid})
        return 0

    pid = int(pid_file.read_text(encoding="utf-8").strip()) if pid_file.is_file() else None
    running = _is_pid_running(pid) if pid is not None else False

    wal = WalSagaStore(args.state_dir / "pentagem_wal.db", clock=clock)
    active_leases = 0
    with wal._connect() as conn:  # noqa: SLF001
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='colab_gpu_leases'"
        ).fetchone()
        if has_tbl is not None:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM colab_gpu_leases WHERE status = 'ACTIVE'"
            ).fetchone()
            active_leases = int(row["cnt"]) if row else 0

    _emit(
        out,
        {
            "command": "daemon",
            "action": "status",
            "running": running,
            "pid": pid,
            "pipe_name": args.pipe_name,
            "active_gpu_leases": active_leases,
        },
    )
    return 0


def _stop_pid_file(pid_file: Path) -> tuple[bool, int | None]:
    pid = int(pid_file.read_text(encoding="utf-8").strip()) if pid_file.is_file() else None
    running = _is_pid_running(pid) if pid is not None else False
    stopped = False
    if pid is not None and running:
        try:
            os.kill(pid, signal.SIGTERM)
            stopped = True
        except OSError:
            stopped = False
    if pid_file.is_file():
        pid_file.unlink()
    return stopped, pid


def _handle_cdp(
    args: argparse.Namespace,
    *,
    out: TextIO,
    cdp_client: CdpRpcClientPort | None = None,
) -> int:
    args.state_dir.mkdir(parents=True, exist_ok=True)
    pid_file = args.state_dir / "cdp_supervisor.pid"

    if args.action == "start":
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
        try:
            return serve_cdp_supervisor_pipe(
                pipe_name=args.pipe_name,
                chrome_executable=args.chrome_exe or _default_chrome_exe(),
                profile_dir=args.profile_dir,
            )
        finally:
            if pid_file.exists():
                pid_file.unlink()

    if args.action == "stop":
        stopped, pid = _stop_pid_file(pid_file)
        _emit(out, {"command": "cdp", "action": "stop", "stopped": stopped, "pid": pid})
        return 0

    client: CdpRpcClientPort = cdp_client or Win32CdpPipeClient(
        pipe_name=args.pipe_name, max_attempts=2
    )

    if args.action == "status":
        pid = int(pid_file.read_text(encoding="utf-8").strip()) if pid_file.is_file() else None
        running = _is_pid_running(pid) if pid is not None else False
        health: dict[str, Any] = {}
        try:
            health = client.call("health", {})
            running = True
        except CdpSupervisorUnavailableError:
            if pid_file.exists() and not running:
                pid_file.unlink()
        _emit(
            out,
            {
                "command": "cdp",
                "action": "status",
                "running": running,
                "pid": pid,
                "pipe_name": args.pipe_name,
                "chrome_pid": health.get("pid"),
                "chrome_alive": bool(health.get("alive", False)),
                "tcp_ports_open": int(health.get("tcp_ports_open", 0)),
                "active_tabs": int(health.get("active_tabs", 0)),
            },
        )
        return 0

    if args.action == "open-tab":
        res = client.call("open_background_tab", {"url": args.url})
        _emit(out, {"command": "cdp", "action": "open-tab", **res})
        return 0

    if not args.target_id:
        _emit(out, {"command": "cdp", "action": "close-tab", "error": "--target-id is required"})
        return 2
    res = client.call("close_tab", {"targetId": args.target_id})
    _emit(out, {"command": "cdp", "action": "close-tab", **res})
    return 0


def _handle_quota(args: argparse.Namespace, *, clock: ClockPort, out: TextIO) -> int:
    pacer = AutoQuotaPacer(args.db_path, clock=clock)
    if args.action == "reset":
        pacer.reset_quarantine(args.reason)
        _emit(
            out,
            {"command": "quota", "action": "reset", "status": "reset", "reason": args.reason},
        )
        return 0

    snapshot_path = args.snapshot_path or (args.db_path.parent / "colab_quota_snapshot.json")
    telemetry_24h = pacer.summarize_telemetry(24.0)
    env_dict: dict[str, Any] | None = None
    pacing_dict: dict[str, Any] | None = None
    snapshot_captured_at: str | None = None
    remediation: str | None = None

    if args.live_cu_balance is not None:
        balance = float(args.live_cu_balance)
        billing_day = int(args.billing_day or DEFAULT_BILLING_DAY)
        pacing = compute_expiry_pacing(
            balance_cu=balance,
            now_utc=clock.now_utc(),
            billing_day_of_month=billing_day,
            monthly_grant_cu=float(args.monthly_pool_cu),
        )
        days_left = (
            int(args.days_left) if args.days_left is not None else pacing.days_to_next_renewal
        )
        env = pacer.compute_envelope(
            live_cu_balance=balance,
            days_left=days_left,
            monthly_pool_cu=float(args.monthly_pool_cu),
        )
        env_dict = asdict(env)
        pacing_dict = asdict(pacing)
        balance_source = "cli_override"
    else:
        snap = load_quota_snapshot(snapshot_path)
        if snap is not None:
            billing_day = int(args.billing_day or snap.billing_day_of_month)
            monthly_pool = (
                float(args.monthly_pool_cu)
                if float(args.monthly_pool_cu) != DEFAULT_MONTHLY_GRANT_CU
                else snap.monthly_grant_cu
            )
            pacing = compute_expiry_pacing(
                balance_cu=snap.balance_cu,
                now_utc=clock.now_utc(),
                billing_day_of_month=billing_day,
                monthly_grant_cu=monthly_pool,
            )
            days_left = (
                int(args.days_left) if args.days_left is not None else pacing.days_to_next_renewal
            )
            env = pacer.compute_envelope(
                live_cu_balance=snap.balance_cu,
                days_left=days_left,
                monthly_pool_cu=monthly_pool,
            )
            env_dict = asdict(env)
            pacing_dict = asdict(pacing)
            balance_source = f"snapshot:{snap.source}"
            snapshot_captured_at = snap.captured_at_utc
        else:
            balance_source = "unmeasured"
            remediation = (
                "No live Colab CU snapshot found; run "
                "`pentagem-cli colab snapshot --live-cdp` or pass `--live-cu-balance`."
            )

    with pacer._connect() as conn:  # noqa: SLF001
        row = conn.execute(
            "SELECT quarantined, quarantine_reason FROM quota_state WHERE id = 1"
        ).fetchone()
    payload: dict[str, Any] = {
        "command": "quota",
        "action": "status",
        "quarantined": bool(row["quarantined"]) if row else False,
        "quarantine_reason": str(row["quarantine_reason"]) if row else "",
        "balance_source": balance_source,
        "snapshot_captured_at_utc": snapshot_captured_at,
        "snapshot_path": str(snapshot_path),
        "envelope": env_dict,
        "expiry_pacing": pacing_dict,
        "telemetry_24h": telemetry_24h,
    }
    if remediation:
        payload["remediation"] = remediation
    _emit(out, payload)
    return 0


def _handle_colab(
    args: argparse.Namespace,
    *,
    dpapi: DpapiSecretStore,
    clock: ClockPort,
    out: TextIO,
    cdp_client: CdpRpcClientPort | None = None,
    colab_api: Any | None = None,
    http_client: Any | None = None,
) -> int:
    state_dir: Path = args.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = state_dir / "colab_quota_snapshot.json"

    if args.action == "rates":
        _emit(
            out,
            {
                "command": "colab",
                "action": "rates",
                "rates": rates_table_dict(),
            },
        )
        return 0

    if args.action == "snapshot":
        if args.live_cdp:
            client: CdpRpcClientPort = cdp_client or Win32CdpPipeClient(
                pipe_name=args.cdp_pipe_name,
                max_attempts=2,
            )
            snap = fetch_live_ccu_info_via_cdp(
                client,
                clock=clock,
                subscription_tier=str(args.subscription_tier),
                billing_day_of_month=int(args.billing_day),
                monthly_grant_cu=float(args.monthly_grant_cu),
            )
        else:
            if args.balance_cu is None:
                _emit(
                    out,
                    {
                        "command": "colab",
                        "action": "snapshot",
                        "error": "--balance-cu or --live-cdp is required",
                    },
                )
                return 2
            snap = ColabQuotaSnapshot(
                balance_cu=float(args.balance_cu),
                captured_at_utc=clock.now_utc().isoformat(),
                subscription_tier=str(args.subscription_tier),
                source=str(args.source),
                billing_day_of_month=int(args.billing_day),
                monthly_grant_cu=float(args.monthly_grant_cu),
            )
        save_quota_snapshot(snapshot_path, snap)
        pacing = compute_expiry_pacing(
            balance_cu=snap.balance_cu,
            now_utc=clock.now_utc(),
            billing_day_of_month=snap.billing_day_of_month,
            monthly_grant_cu=snap.monthly_grant_cu,
        )
        _emit(
            out,
            {
                "command": "colab",
                "action": "snapshot",
                "snapshot_path": str(snapshot_path),
                "snapshot": snap.to_dict(),
                "expiry_pacing": asdict(pacing),
            },
        )
        return 0

    wal = WalSagaStore(state_dir / "pentagem_wal.db", clock=clock)
    cas = NvmeCasStore(state_dir / "cas", clock=clock)
    pacer = AutoQuotaPacer(state_dir / "quota.db", clock=clock)

    if colab_api is not None:
        api = colab_api
        quota_project = "injected-project"

        def _token_provider() -> str:
            return "injected-token"
    else:
        oauth_info = build_lazy_oauth_manager(
            state_dir,
            secret_store=dpapi,
            clock=clock,
            client_id=args.client_id,
            http_client=http_client,
        )
        if oauth_info is None:
            _emit(
                out,
                {
                    "command": "colab",
                    "action": args.action,
                    "error_code": "AUTH_REQUIRED",
                    "error": (
                        "Google OAuth token or PENTAGEM_OAUTH_CLIENT_ID is not configured; "
                        "run `pentagem-cli auth google` first."
                    ),
                },
            )
            return 2
        mgr, quota_project = oauth_info
        api = HttpxColabApiAdapter(client=http_client)

        def _token_provider() -> str:
            hdr = mgr.get_access_token(REQUIRED_GOOGLE_SCOPES).authorization
            return hdr.removeprefix("Bearer ").strip()

    svc = ColabComputeService(
        api=api,
        proxy_stream=HttpxColabProxyStreamAdapter(client=http_client),
        cas=cas,
        wal=wal,
        clock=clock,
        user_project=quota_project,
        access_token_provider=_token_provider,
        quota_pacer=pacer,
        quota_snapshot_path=snapshot_path,
    )

    if args.action == "reap":
        env = svc.handle(action="reap_runtime", include_remote=bool(args.remote))
        _emit(
            out,
            {
                "command": "colab",
                "action": "reap",
                "status": env.status,
                **env.metadata,
            },
        )
        return 0

    env = svc.handle(action="probe_quota")
    _emit(
        out,
        {
            "command": "colab",
            "action": "status",
            "status": env.status,
            **env.metadata,
        },
    )
    return 0


def _handle_airgap(
    args: argparse.Namespace,
    *,
    dpapi: DpapiSecretStore,
    clock: ClockPort,
    out: TextIO,
) -> int:
    loader = AirgapPolicyLoader(secret_store=dpapi, clock=clock)
    if args.action == "sign":
        expires = clock.now_utc() + timedelta(hours=args.expires_hours)
        allowlist = AirgapAllowlist(
            allow_zero_oauth_colab=bool(args.allow_zero_oauth_colab),
            dedicated_notebook_ids=tuple(args.notebook_id),
            expires_at_utc=expires,
        )
        sig = loader.sign_allowlist(args.workspace_root, allowlist)
        _emit(
            out,
            {
                "command": "airgap",
                "action": "sign",
                "workspace_root": str(args.workspace_root.resolve()),
                "expires_at_utc": expires.isoformat(),
                "dpapi_signature_b64": sig,
            },
        )
        return 0

    pol = loader.load(args.workspace_root)
    payload: dict[str, Any] = {
        "command": "airgap",
        "action": "verify",
        "project_slug": pol.project_slug,
        "sensitivity": pol.sensitivity,
        "allowlist_valid": pol.allowlist_valid,
        "fail_closed_reason": pol.fail_closed_reason,
    }
    if args.surface is not None:
        dec = loader.is_surface_allowed(pol, args.surface, args.target_id)
        payload.update(
            {
                "surface": args.surface,
                "allowed": dec.allowed,
                "code": dec.code,
                "reason": dec.reason,
            }
        )
        _emit(out, payload)
        return 0 if dec.allowed else 2

    _emit(out, payload)
    return 0


def _handle_nightly(
    args: argparse.Namespace,
    *,
    dpapi: DpapiSecretStore,
    clock: ClockPort,
    out: TextIO,
) -> int:
    tm = NightlyTicketManager(dpapi_store=dpapi, clock=clock)
    if args.action == "sign":
        sig_path = tm.sign_queue(args.queue_path)
        _emit(
            out,
            {
                "command": "nightly",
                "action": "sign",
                "queue_path": str(args.queue_path),
                "sig_path": str(sig_path),
            },
        )
        return 0

    runner = NightlyRunner(
        command_center_dir=args.command_center_dir,
        ticket_manager=tm,
        daily_cu_budget=args.daily_cu_budget,
    )
    rep = runner.run_signed_queue(args.queue_path, now_utc=clock.now_utc())
    _emit(
        out,
        {
            "command": "nightly",
            "action": "run",
            "executed_count": rep.executed_count,
            "skipped_count": rep.skipped_count,
            "total_cu": rep.total_cu,
            "briefing_path": str(rep.briefing_path),
        },
    )
    return 0


def _resolve_prompt_arg(args: argparse.Namespace) -> str:
    if args.prompt_file is not None:
        return args.prompt_file.read_text(encoding="utf-8")
    if args.prompt is not None:
        return str(args.prompt)
    return ""


def _handle_deep_research(
    args: argparse.Namespace,
    *,
    out: TextIO,
    cdp_client: CdpRpcClientPort | None = None,
) -> int:
    import statistics

    from pentagem.deep_research_batch import (
        AimdInflightController,
        DeepResearchBatchRunner,
        DeepResearchJob,
        ProgressStallDetector,
        StopBatchError,
        assess_prompt_budget,
    )

    if args.action == "budget-check":
        prompt_text = _resolve_prompt_arg(args)
        if not prompt_text.strip():
            _emit(
                out,
                {
                    "command": "deep-research",
                    "action": "budget-check",
                    "error": "--prompt or --prompt-file is required",
                },
            )
            return 2
        rep = assess_prompt_budget(prompt_text)
        _emit(out, {"command": "deep-research", "action": "budget-check", **asdict(rep)})
        return 0

    rpc_factory = (lambda: cdp_client) if cdp_client is not None else None
    runner = DeepResearchBatchRunner(
        rpc_factory=rpc_factory,
        max_concurrent_tabs=max(1, args.max_tabs),
        aimd=AimdInflightController(
            initial_inflight=max(1, args.initial_inflight),
            max_inflight=max(1, args.max_inflight),
        ),
        stall_detector=ProgressStallDetector(max_age_s=max(60.0, args.max_age_s)),
    )

    if args.action == "benchmark-phase1":
        prompt_text = _resolve_prompt_arg(args)
        if not prompt_text.strip():
            _emit(
                out,
                {
                    "command": "deep-research",
                    "action": "benchmark-phase1",
                    "error": "--prompt or --prompt-file is required",
                },
            )
            return 2
        runs: list[dict[str, Any]] = []
        timings: list[float] = []
        try:
            for idx in range(1, max(1, args.runs) + 1):
                job = DeepResearchJob(
                    job_id=f"BENCH-{idx}",
                    title=f"Phase1 Benchmark {idx}",
                    prompt=prompt_text,
                    output_path=Path(f"bench_{idx}.md"),
                )
                res = runner.dispatch_single(
                    job,
                    pause_on_plan=bool(args.pause_on_plan),
                    timeout_phase1_s=float(args.timeout_s),
                )
                runs.append(res)
                if "phase1_elapsed_s" in res:
                    timings.append(float(res["phase1_elapsed_s"]))
        except StopBatchError as exc:
            _emit(
                out,
                {
                    "command": "deep-research",
                    "action": "benchmark-phase1",
                    "halted_code": exc.code,
                    "error": str(exc),
                    "runs": runs,
                },
            )
            return 2
        summary = {
            "count": len(timings),
            "min_s": min(timings) if timings else None,
            "median_s": round(statistics.median(timings), 2) if timings else None,
            "max_s": max(timings) if timings else None,
            "all_zero_reloads": all(int(r.get("reload_count", 0)) == 0 for r in runs),
        }
        _emit(
            out,
            {
                "command": "deep-research",
                "action": "benchmark-phase1",
                "summary": summary,
                "runs": runs,
            },
        )
        return 0

    if args.action == "harvest":
        urls = [u for u in (args.url or []) if str(u).strip()]
        if not urls:
            _emit(
                out,
                {
                    "command": "deep-research",
                    "action": "harvest",
                    "error": "At least one --url is required",
                },
            )
            return 2
        pairs = [
            (
                DeepResearchJob(
                    job_id=f"HARVEST-{idx}",
                    title=f"Harvest {idx}",
                    prompt="",
                    output_path=Path(f"harvest_{idx}.md"),
                ),
                url,
            )
            for idx, url in enumerate(urls, start=1)
        ]
        try:
            rep = runner.harvest_sweep(
                pairs, reuse_tab=bool(args.reuse_tab), write_output=False
            )
        except StopBatchError as exc:
            _emit(
                out,
                {
                    "command": "deep-research",
                    "action": "harvest",
                    "halted_code": exc.code,
                    "error": str(exc),
                },
            )
            return 2
        _emit(out, {"command": "deep-research", "action": "harvest", **rep})
        return 0

    if args.jobs_json is None or not args.jobs_json.is_file():
        _emit(
            out,
            {
                "command": "deep-research",
                "action": "batch",
                "error": "--jobs-json pointing to a valid JSON list is required",
            },
        )
        return 2
    raw_jobs = json.loads(args.jobs_json.read_text(encoding="utf-8"))
    jobs = [
        DeepResearchJob(
            job_id=str(item["job_id"]),
            title=str(item.get("title") or item["job_id"]),
            prompt=str(item["prompt"]),
            output_path=Path(item["output_path"]),
            metadata=dict(item.get("metadata") or {}),
        )
        for item in raw_jobs
    ]
    rep = runner.run_batch(
        jobs,
        manifest_path=args.manifest,
        force=bool(args.force),
        sweep_interval_s=float(args.sweep_interval),
    )
    _emit(out, {"command": "deep-research", "action": "batch", **rep})
    return 2 if rep.get("halted_reason") else 0


def _handle_worker(args: argparse.Namespace, *, out: TextIO) -> int:
    if args.action == "profiles":
        _emit(out, {"command": "worker", "action": "profiles", "profiles": profiles_summary_dict()})
        return 0

    if args.action == "prompt":
        if args.profile:
            prof = get_worker_profile(str(args.profile), needs_mcp=bool(args.needs_mcp))
        elif args.model:
            prof = select_profile_for_model(str(args.model), needs_mcp=bool(args.needs_mcp))
        else:
            _emit(
                out,
                {
                    "command": "worker",
                    "action": "prompt",
                    "error": "--profile or --model is required",
                },
            )
            return 2
        _emit(
            out,
            {
                "command": "worker",
                "action": "prompt",
                "name": prof.name,
                "target_tier": prof.target_tier,
                "enable_mcp_tools": prof.enable_mcp_tools,
                "include_passive_meter": prof.include_passive_meter,
                "prompt_word_count": len(prof.system_prompt.split()),
                "system_prompt": prof.system_prompt,
            },
        )
        return 0

    if args.action == "meter":
        if args.transcript is None or not args.transcript.is_file():
            _emit(
                out,
                {
                    "command": "worker",
                    "action": "meter",
                    "error": "--transcript pointing to an existing transcript.jsonl is required",
                },
            )
            return 2
        snap = compute_transcript_meter(
            args.transcript,
            model_key=args.model,
            rate_card=str(args.rate_card),
            context_window_tokens=int(args.context_window),
        )
        _emit(
            out,
            {
                "command": "worker",
                "action": "meter",
                "meter_line": format_passive_meter_line(snap),
                "snapshot": snap.to_dict(),
            },
        )
        return 0

    if args.log_file is None or not args.log_file.is_file():
        _emit(
            out,
            {
                "command": "worker",
                "action": "truncate-log",
                "error": "--log-file pointing to an existing file is required",
            },
        )
        return 2
    raw = args.log_file.read_text(encoding="utf-8", errors="replace")
    dest = args.out_log or args.log_file
    truncated = middle_truncate_log(raw, max_chars=int(args.max_chars), log_path=dest)
    _emit(
        out,
        {
            "command": "worker",
            "action": "truncate-log",
            "original_chars": len(raw),
            "truncated_chars": len(truncated),
            "log_path": str(dest),
            "content": truncated,
        },
    )
    return 0


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stdin: TextIO | None = None,
    secret_store: DpapiSecretStore | None = None,
    oauth_http: OAuthHttpPort | None = None,
    browser_launcher: BrowserLauncherPort | None = None,
    clock: ClockPort | None = None,
    cdp_client: CdpRpcClientPort | None = None,
    colab_api: Any | None = None,
    http_client: Any | None = None,
) -> int:
    """Entrypoint for pentagem-cli."""
    out = stdout or sys.stdout
    in_stream = stdin or sys.stdin
    dpapi = secret_store or DpapiSecretStore()
    http: OAuthHttpPort = oauth_http or _HttpxOAuthHttpPort()
    clk: ClockPort = clock or _SystemClock()
    args = _build_parser().parse_args(argv)

    if args.command == "wait":
        return _handle_wait(args.job_id, args.wal_path, args.timeout_s, out)

    if args.command == "auth":
        return _handle_auth(
            args,
            dpapi=dpapi,
            http=http,
            launcher=browser_launcher,
            clock=clk,
            stdin=in_stream,
            out=out,
        )

    if args.command == "daemon":
        return _handle_daemon(args, dpapi=dpapi, clock=clk, out=out)

    if args.command == "cdp":
        return _handle_cdp(args, out=out, cdp_client=cdp_client)

    if args.command == "quota":
        return _handle_quota(args, clock=clk, out=out)

    if args.command == "colab":
        return _handle_colab(
            args,
            dpapi=dpapi,
            clock=clk,
            out=out,
            cdp_client=cdp_client,
            colab_api=colab_api,
            http_client=http_client,
        )

    if args.command == "airgap":
        return _handle_airgap(args, dpapi=dpapi, clock=clk, out=out)

    if args.command == "nightly":
        return _handle_nightly(args, dpapi=dpapi, clock=clk, out=out)

    if args.command == "deep-research":
        return _handle_deep_research(args, out=out, cdp_client=cdp_client)

    if args.command == "worker":
        return _handle_worker(args, out=out)

    mgr = CutoverManager(plugin_source=Path(__file__).resolve().parents[1] / "plugin")
    if args.sync_bridges:
        plugins_root = (
            args.plugins_root
            if args.plugins_root is not None
            else (
                args.target_root / "plugins"
                if args.target_root is not None
                else Path.home() / ".gemini" / "config" / "plugins"
            )
        )
        rep = sync_owned_plugin_bridges(plugins_root, dry_run=args.dry_run)
        _emit(
            out,
            {
                "mode": "sync_bridges",
                "dry_run": args.dry_run,
                "plugins_root": str(rep.plugins_root),
                "changed_count": rep.changed_count,
                "updated_files": [str(p) for p in rep.updated_files],
                "unchanged_files": [str(p) for p in rep.unchanged_files],
                "missing_owned_plugins": list(rep.missing_owned_plugins),
                "skipped_external_plugins": list(rep.skipped_external_plugins),
                "skipped_legacy_plugins": list(rep.skipped_legacy_plugins),
                "concat_rule_changed": bool(
                    rep.concat_rule_patch and rep.concat_rule_patch.changed
                ),
            },
        )
        return 0

    if args.verify:
        extra_rules = (
            list(args.extra_rules_dir.glob("*/rules/*.md")) if args.extra_rules_dir else []
        )
        plan = mgr.verify_readiness(extra_rules=extra_rules)
        _emit(
            out,
            {
                "ready": plan.ready,
                "issues": plan.issues,
                "token_audit": asdict(plan.token_audit),
            },
        )
        return 0 if plan.ready else 1

    mode = "apply" if args.apply else "rollback"
    res = mgr.apply_or_rollback(mode, dry_run=args.dry_run, target_root=args.target_root)
    _emit(
        out,
        {
            "mode": mode,
            "dry_run": res.dry_run,
            "applied": res.applied,
            "rolled_back": res.rolled_back,
            "target_plugin_dir": str(res.target_plugin_dir),
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
