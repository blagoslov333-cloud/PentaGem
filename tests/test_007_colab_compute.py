"""Tests for Issue 007: Headless Colab Compute, Chunked Proxy Stream, and PVQ Kernel #3."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pentagem.cas import DlpScanner, NvmeCasStore, TtlClass
from pentagem.colab_compute import ColabComputeService
from pentagem.proxy_stream import CHUNK_SIZE_BYTES
from pentagem.wal_saga import WalSagaStore


class FakeClock:
    """Deterministic fake ClockPort."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    def now_utc(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now = self._now + timedelta(seconds=seconds)


@dataclass
class FakeColabApi:
    """Fake ColabApiPort for testing runtime lifecycle and tier fallback."""

    available_tiers: set[str] = field(default_factory=lambda: {"H100", "A100", "L4"})
    preempt_after_create: dict[str, int] = field(default_factory=dict)
    created_runtimes: list[dict[str, Any]] = field(default_factory=list)
    deleted_runtimes: list[str] = field(default_factory=list)
    attempted_tiers: list[str] = field(default_factory=list)
    token_refreshes: list[str] = field(default_factory=list)
    _counter: int = 0

    def create_runtime(
        self,
        *,
        tier: str,
        user_project: str,
        access_token: str,
    ) -> dict[str, Any]:
        self.attempted_tiers.append(tier)
        if tier not in self.available_tiers:
            raise RuntimeError(f"TIER_EXHAUSTED:{tier}")
        self._counter += 1
        runtime_id = f"rt-{tier.lower()}-{self._counter}"
        info = {
            "runtime_id": runtime_id,
            "tier": tier,
            "proxy_url": f"https://proxy.colab.example/{runtime_id}",
            "proxy_token": f"proxy-tok-{self._counter}-v1",
        }
        self.created_runtimes.append(info)
        return info

    def delete_runtime(self, *, runtime_id: str, user_project: str, access_token: str) -> None:
        self.deleted_runtimes.append(runtime_id)

    def refresh_proxy_token(
        self, *, runtime_id: str, user_project: str, access_token: str
    ) -> str:
        self.token_refreshes.append(runtime_id)
        return f"proxy-tok-{runtime_id}-refreshed-{len(self.token_refreshes)}"

    def execute_command(
        self,
        *,
        runtime_id: str,
        script_or_notebook: str,
        proxy_token: str,
        checkpoint_cas_hash: str | None = None,
    ) -> dict[str, Any]:
        tier = runtime_id.split("-")[1].upper()
        if self.preempt_after_create.get(tier, 0) > 0:
            self.preempt_after_create[tier] -= 1
            raise RuntimeError(f"PREEMPTED:{tier}:ckpt=ckpt-{tier.lower()}-sha256")
        return {
            "status": "ok",
            "output": f"executed on {runtime_id}",
            "checkpoint_sha256": checkpoint_cas_hash or "",
        }


@dataclass
class FakeProxyStreamPort:
    """Fake ColabProxyStreamPort capturing all chunk uploads/downloads and headers."""

    uploaded_chunks: list[dict[str, Any]] = field(default_factory=list)
    stored_blobs: dict[str, bytes] = field(default_factory=dict)
    on_chunk_upload: Any = None

    def upload_chunk(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
        chunk_index: int,
        data: bytes,
    ) -> None:
        if self.on_chunk_upload is not None:
            self.on_chunk_upload(chunk_index)
        self.uploaded_chunks.append(
            {
                "proxy_url": proxy_url,
                "headers": dict(headers),
                "blob_key": blob_key,
                "chunk_index": chunk_index,
                "size": len(data),
            }
        )
        existing = self.stored_blobs.get(blob_key, b"")
        self.stored_blobs[blob_key] = existing + data

    def download_chunk(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
        offset: int,
        length: int,
    ) -> bytes:
        blob = self.stored_blobs[blob_key]
        return blob[offset : offset + length]

    def get_blob_size(self, *, proxy_url: str, headers: dict[str, str], blob_key: str) -> int:
        return len(self.stored_blobs[blob_key])


def _make_service(
    tmp_path: Path,
    *,
    clock: FakeClock | None = None,
    api: FakeColabApi | None = None,
    proxy: FakeProxyStreamPort | None = None,
) -> tuple[
    ColabComputeService,
    NvmeCasStore,
    WalSagaStore,
    FakeColabApi,
    FakeProxyStreamPort,
    FakeClock,
]:
    clk = clock or FakeClock()
    cas = NvmeCasStore(tmp_path / "cas", clk, DlpScanner())
    wal = WalSagaStore(tmp_path / "wal.db", clk)
    colab_api = api or FakeColabApi()
    proxy_port = proxy or FakeProxyStreamPort()
    svc = ColabComputeService(
        api=colab_api,
        proxy_stream=proxy_port,
        cas=cas,
        wal=wal,
        clock=clk,
        user_project="pentagem-test-proj",
        access_token_provider=lambda: "ya29.host-only-token",
    )
    return svc, cas, wal, colab_api, proxy_port, clk


def test_chunked_proxy_stream_108mib_roundtrip_and_zero_oauth_headers(tmp_path: Path) -> None:
    """108 MiB (27 x 4 MiB) roundtrip seals exact SHA-256 in CAS with 0 OAuth headers in proxy."""
    svc, cas, _wal, _api, proxy, _clk = _make_service(tmp_path)
    payload = b"A" * (27 * CHUNK_SIZE_BYTES)
    expected_sha = hashlib.sha256(payload).hexdigest()
    cas.put_blob(payload, TtlClass.WORKING_BUS_30D)

    res_in = svc.handle(
        action="stream_cas_in",
        input_cas_hashes=[expected_sha],
        accelerator_tier="H100",
    )
    assert res_in.status == "ok"
    assert len(proxy.uploaded_chunks) == 27
    for chunk in proxy.uploaded_chunks:
        hdr_str = str(chunk["headers"]).lower()
        assert "authorization" not in hdr_str
        assert "bearer" not in hdr_str
        assert "drive.file" not in hdr_str
        assert "ya29." not in hdr_str
        assert "X-Colab-Runtime-Proxy-Token" in chunk["headers"]

    res_out = svc.handle(
        action="stream_cas_out",
        input_cas_hashes=[expected_sha],
        accelerator_tier="H100",
    )
    assert res_out.status == "ok"
    assert res_out.cas_hash == expected_sha
    assert res_out.zero_paid_api_cost is True


def test_exact_tier_only_quarantines_without_downgrade(tmp_path: Path) -> None:
    """exact_tier_only=True aborts cleanly on H100 exhaustion without trying A100 or L4."""
    api = FakeColabApi(available_tiers={"A100", "L4"})
    svc, _cas, _wal, api, _proxy, _clk = _make_service(tmp_path, api=api)

    res = svc.handle(
        action="execute_job",
        script_or_notebook="print('bench')",
        accelerator_tier="H100",
        exact_tier_only=True,
    )
    assert res.status == "quarantined"
    assert api.attempted_tiers == ["H100"]
    assert res.metadata.get("tier_used") is None


def test_workload_aware_fallback_h100_to_a100_to_l4_with_checkpoint(tmp_path: Path) -> None:
    """H100 exhausted -> A100 preempted -> 1-strike resume on L4 with checkpoint."""
    api = FakeColabApi(
        available_tiers={"A100", "L4"},
        preempt_after_create={"A100": 1},
    )
    svc, _cas, _wal, api, _proxy, _clk = _make_service(tmp_path, api=api)

    res = svc.handle(
        action="execute_job",
        script_or_notebook="train()",
        accelerator_tier="H100",
        exact_tier_only=False,
    )
    assert res.status == "ok"
    assert api.attempted_tiers == ["H100", "A100", "L4"]
    assert res.metadata.get("tier_used") == "L4"
    assert len(api.deleted_runtimes) == 2  # A100 preempted + L4 completed


def test_proxy_token_proactive_refresh_at_45_minutes(tmp_path: Path) -> None:
    """Advancing fake ClockPort past 2,700s refreshes proxy token before next chunk."""
    clk = FakeClock()
    api = FakeColabApi()
    proxy = FakeProxyStreamPort()

    def advance_on_chunk(idx: int) -> None:
        if idx == 1:
            clk.advance(2701)

    proxy.on_chunk_upload = advance_on_chunk
    svc, cas, _wal, api, proxy, clk = _make_service(tmp_path, clock=clk, api=api, proxy=proxy)

    payload = b"B" * (3 * CHUNK_SIZE_BYTES)
    sha = hashlib.sha256(payload).hexdigest()
    cas.put_blob(payload, TtlClass.WORKING_BUS_30D)

    res = svc.handle(
        action="stream_cas_in",
        input_cas_hashes=[sha],
        accelerator_tier="H100",
    )
    assert res.status == "ok"
    assert len(api.token_refreshes) == 1
    assert "refreshed" in proxy.uploaded_chunks[2]["headers"]["X-Colab-Runtime-Proxy-Token"]


def test_guaranteed_delete_reaper_on_crash_and_startup_orphan_recovery(tmp_path: Path) -> None:
    """Crash mid-execution deletes runtime; startup reap_orphaned_leases() cleans stale leases."""
    api = FakeColabApi()
    svc, _cas, wal, api, _proxy, clk = _make_service(tmp_path, api=api)

    # Simulate an orphaned lease persisted in WAL before a crash
    svc._persist_lease("orphan-job-1", "rt-h100-99", "H100")
    reaped = svc.reap_orphaned_leases()
    assert reaped == ["rt-h100-99"]
    assert "rt-h100-99" in api.deleted_runtimes
    assert svc.active_gpu_runtimes == 0


def test_execute_job_timeout_propagation_and_single_runtime_cas_roundtrip(tmp_path: Path) -> None:
    """execute_job stages input_cas_hashes, propagates timeout_sec, and seals PENTAGEM_CAS_OUT."""
    events: list[tuple[str, Any]] = []
    out_bytes = b"sealed-model-weights-v1"
    out_sha = hashlib.sha256(out_bytes).hexdigest()

    class SingleRuntimeFakeApi(FakeColabApi):
        def stage_cas_input(
            self,
            *,
            runtime_id: str,
            proxy_url: str,
            proxy_token: str,
            cas_hash: str,
            data: bytes,
        ) -> None:
            events.append(("stage", runtime_id, proxy_url, proxy_token, cas_hash, data))

        def execute_command(
            self,
            *,
            runtime_id: str,
            script_or_notebook: str,
            proxy_token: str,
            checkpoint_cas_hash: str | None = None,
            timeout_sec: float = 60.0,
        ) -> dict[str, Any]:
            events.append(("exec", runtime_id, timeout_sec))
            return {
                "output": "training complete\nPENTAGEM_CAS_OUT:outputs/model.bin\n",
                "checkpoint_sha256": "ckpt-fallback",
            }

        def download_cas_output(
            self,
            *,
            runtime_id: str,
            proxy_url: str,
            proxy_token: str,
            rel_path: str,
        ) -> bytes:
            events.append(("download", runtime_id, proxy_url, proxy_token, rel_path))
            return out_bytes

    api = SingleRuntimeFakeApi()
    svc, cas, _wal, api, _proxy, _clk = _make_service(tmp_path, api=api)

    in_bytes = b"input-dataset-payload"
    in_sha = cas.put_blob(in_bytes, TtlClass.WORKING_BUS_30D).sha256

    res = svc.handle(
        action="execute_job",
        script_or_notebook="print('run')",
        input_cas_hashes=[in_sha],
        accelerator_tier="H100",
        timeout_sec=1234,
    )

    assert res.status == "ok"
    assert res.cas_hash == out_sha
    assert res.metadata["output_cas_hashes"] == {"outputs/model.bin": out_sha}
    assert cas.get_blob(out_sha).read_bytes() == out_bytes
    assert [e[0] for e in events] == ["stage", "exec", "download"]
    # Same runtime used for stage, exec, and download; deleted only once at the end
    assert events[0][1] == events[1][1] == events[2][1]
    assert events[1][2] == 1234.0
    assert len(api.deleted_runtimes) == 1


def test_httpx_colab_adapter_stage_and_download_zero_oauth(tmp_path: Path) -> None:
    """HttpxColabApiAdapter stages /api/contents/cas_in/<sha> and downloads outputs with 0-OAuth."""
    import base64

    import httpx

    from pentagem.adapters_rest import HttpxColabApiAdapter
    from pentagem.proxy_stream import ZeroOAuthViolationError

    del tmp_path
    requests_seen: list[tuple[str, str, dict[str, str], bytes]] = []
    out_payload = b"hello-cas-out"

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(
            (request.method, str(request.url), dict(request.headers), request.content)
        )
        if request.method == "PUT" and request.url.path.endswith("/api/contents/cas_in"):
            return httpx.Response(201, json={"type": "directory"})
        if request.method == "PUT" and "/api/contents/cas_in/" in request.url.path:
            return httpx.Response(201, json={"type": "file"})
        if request.method == "GET" and request.url.path.endswith("/api/contents/outputs/res.bin"):
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "format": "base64",
                    "content": base64.b64encode(out_payload).decode("ascii"),
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = HttpxColabApiAdapter(client=client)

    in_data = b"staged-input-bytes"
    in_sha = hashlib.sha256(in_data).hexdigest()
    adapter.stage_cas_input(
        runtime_id="rt-1",
        proxy_url="https://proxy.example.com",
        proxy_token="tok-proxy-1",
        cas_hash=in_sha,
        data=in_data,
    )
    downloaded = adapter.download_cas_output(
        runtime_id="rt-1",
        proxy_url="https://proxy.example.com",
        proxy_token="tok-proxy-1",
        rel_path="outputs/res.bin",
    )
    assert downloaded == out_payload
    assert len(requests_seen) == 3
    for _m, _u, hdrs, _body in requests_seen:
        assert hdrs.get("x-colab-runtime-proxy-token") == "tok-proxy-1"
        assert "authorization" not in hdrs

    # Path traversal must be rejected
    try:
        adapter.download_cas_output(
            runtime_id="rt-1",
            proxy_url="https://proxy.example.com",
            proxy_token="tok-proxy-1",
            rel_path="../../etc/passwd",
        )
        raise AssertionError("Expected ValueError for path traversal")
    except ValueError:
        pass

    # Zero-OAuth must block bearer tokens in proxy_token
    try:
        adapter.stage_cas_input(
            runtime_id="rt-1",
            proxy_url="https://proxy.example.com",
            proxy_token="Bearer ya29.secret",
            cas_hash=in_sha,
            data=in_data,
        )
        raise AssertionError("Expected ZeroOAuthViolationError")
    except ZeroOAuthViolationError:
        pass


def test_execute_job_surfaces_execution_error_when_no_outputs(tmp_path: Path) -> None:
    """When execute_command returns error and no PENTAGEM_CAS_OUT, return status='error'."""

    class ErrorFakeApi(FakeColabApi):
        def execute_command(
            self,
            *,
            runtime_id: str,
            script_or_notebook: str,
            proxy_token: str,
            checkpoint_cas_hash: str | None = None,
            timeout_sec: float = 60.0,
        ) -> dict[str, Any]:
            del runtime_id, script_or_notebook, proxy_token, checkpoint_cas_hash, timeout_sec
            return {
                "output": "partial stdout",
                "error": "ModuleNotFoundError: No module named 'pytesseract'",
                "checkpoint_sha256": "abc",
            }

    svc, _cas, _wal, _api, _proxy, _clk = _make_service(tmp_path, api=ErrorFakeApi())
    res = svc.handle(
        action="execute_job",
        script_or_notebook="import pytesseract",
        accelerator_tier="H100",
    )
    assert res.status == "error"
    assert res.error_code == "COLAB_EXECUTION_ERROR"
    assert "pytesseract" in str(res.remediation)
    assert res.metadata["error"] == "ModuleNotFoundError: No module named 'pytesseract'"
    assert res.metadata["output"] == "partial stdout"


def test_fresh_access_token_fetched_for_delete_runtime_on_mid_run_expiry(tmp_path: Path) -> None:
    """access_token_provider() is called fresh on delete_runtime so mid-run expiry never 401s."""
    tokens_iter = iter(["tok-expired", "tok-fresh"])
    seen_create_tokens: list[str] = []
    seen_delete_tokens: list[str] = []

    class TokenTrackingApi(FakeColabApi):
        def create_runtime(
            self, *, tier: str, user_project: str, access_token: str
        ) -> dict[str, Any]:
            seen_create_tokens.append(access_token)
            return super().create_runtime(
                tier=tier, user_project=user_project, access_token=access_token
            )

        def delete_runtime(self, *, runtime_id: str, user_project: str, access_token: str) -> None:
            seen_delete_tokens.append(access_token)
            super().delete_runtime(
                runtime_id=runtime_id, user_project=user_project, access_token=access_token
            )

    svc, _cas, _wal, _api, _proxy, _clk = _make_service(tmp_path, api=TokenTrackingApi())
    svc._access_token_provider = lambda: next(tokens_iter)

    res = svc.handle(
        action="execute_job",
        script_or_notebook="print('ok')",
        accelerator_tier="L4",
    )
    assert res.status == "ok"
    assert seen_create_tokens == ["tok-expired"]
    assert seen_delete_tokens == ["tok-fresh"]


def test_download_cas_output_falls_back_to_content_prefix_on_404() -> None:
    """Colab Jupyter root '/' serves /content/<rel> at /api/contents/content/<rel>."""
    import base64

    import httpx

    from pentagem.adapters_rest import HttpxColabApiAdapter

    payload_bytes = b"celadon-mp4-bytes"
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/api/contents/bloodshot_out/a.mp4"):
            return httpx.Response(404, json={"message": "Not found"})
        if request.url.path.endswith("/api/contents/content/bloodshot_out/a.mp4"):
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "format": "base64",
                    "content": base64.b64encode(payload_bytes).decode("ascii"),
                },
            )
        return httpx.Response(500)

    adapter = HttpxColabApiAdapter(client=httpx.Client(transport=httpx.MockTransport(handler)))
    got = adapter.download_cas_output(
        runtime_id="rt-1",
        proxy_url="https://proxy.example.com",
        proxy_token="tok-proxy-1",
        rel_path="bloodshot_out/a.mp4",
    )
    assert got == payload_bytes
    assert seen_paths == [
        "/api/contents/bloodshot_out/a.mp4",
        "/api/contents/content/bloodshot_out/a.mp4",
    ]


def test_async_queue_colab_execute_job_and_cli_wait_roundtrip(tmp_path: Path) -> None:
    """async_queue=True returns queued immediately and pentagem-cli wait returns CAS hashes."""
    import io
    import json

    from pentagem import cli

    out_bytes = b"async-celadon-result"
    out_sha = hashlib.sha256(out_bytes).hexdigest()

    class AsyncFakeApi(FakeColabApi):
        def execute_command(
            self,
            *,
            runtime_id: str,
            script_or_notebook: str,
            proxy_token: str,
            checkpoint_cas_hash: str | None = None,
            timeout_sec: float = 60.0,
        ) -> dict[str, Any]:
            del runtime_id, script_or_notebook, proxy_token, checkpoint_cas_hash, timeout_sec
            return {
                "output": "done\nPENTAGEM_CAS_OUT:/content/bloodshot_out/clip.mp4\n",
                "checkpoint_sha256": "ckpt-async",
            }

        def download_cas_output(
            self,
            *,
            runtime_id: str,
            proxy_url: str,
            proxy_token: str,
            rel_path: str,
        ) -> bytes:
            del runtime_id, proxy_url, proxy_token
            assert rel_path == "bloodshot_out/clip.mp4"
            return out_bytes

    svc, cas, wal, _api, _proxy, _clk = _make_service(tmp_path, api=AsyncFakeApi())
    q = svc.handle(
        action="execute_job",
        script_or_notebook="print('render')",
        accelerator_tier="L4",
        job_id="async-job-1",
        async_queue=True,
    )
    assert q.status == "queued"
    assert q.metadata["job_id"] == "async-job-1"

    out = io.StringIO()
    rc = cli.main(
        ["wait", "--job-id", "async-job-1", "--wal-path", str(tmp_path / "wal.db"), "--timeout-s", "5"],
        stdout=out,
    )
    assert rc == 0, out.getvalue()
    data = json.loads(out.getvalue())
    assert data["state"] == "COMPLETED"
    assert data["cas_hash"] == out_sha
    assert data["output_cas_hashes"]["/content/bloodshot_out/clip.mp4"] == out_sha
    blob_path = cas.get_blob(out_sha)
    assert blob_path is not None and blob_path.read_bytes() == out_bytes


def test_resolve_interactive_redirect_uri_switches_when_port_occupied() -> None:
    """When 127.0.0.1:port is already occupied, OAuth callback picks a free loopback port."""
    import io
    import socket

    from pentagem import cli

    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    try:
        busy_port = busy.getsockname()[1]
        out = io.StringIO()
        resolved = cli._resolve_interactive_redirect_uri(  # noqa: SLF001
            f"http://127.0.0.1:{busy_port}/callback", out
        )
        assert resolved != f"http://127.0.0.1:{busy_port}/callback"
        assert resolved.startswith("http://127.0.0.1:")
        assert resolved.endswith("/callback")
    finally:
        busy.close()
