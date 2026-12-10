"""Gemini App Bridge Service (Issue 008)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from pentagem.asset_cache import AssetCacheService
from pentagem.attestation import ContextAttestationVerifier
from pentagem.cas import TtlClass
from pentagem.envelopes import BridgeResultEnvelope

GEMINI_APP_TOOLS = frozenset(
    {
        "create_image",
        "create_video",
        "create_music",
        "canvas",
        "guided_learning",
        "deep_research",
        "search_google",
        "ask_upload",
    }
)


class GeminiAppPort(Protocol):
    """Port for Gemini App web automation."""

    def invoke(self, tool: str, prompt: str, **kwargs: object) -> dict[str, object]: ...


class GeminiAppBridgeService:
    """Dispatches 7 Gemini App tools + ask_upload with Pro->Flash quarantine & Zero-Publish."""

    def __init__(
        self,
        gemini_port: GeminiAppPort,
        asset_cache: AssetCacheService | None = None,
        attestation: ContextAttestationVerifier | None = None,
    ) -> None:
        self._port = gemini_port
        self._cache = asset_cache
        self._attestation = attestation
        self._quarantined = False

    @property
    def is_quarantined(self) -> bool:
        return self._quarantined

    def handle(
        self,
        tool: str,
        prompt: str,
        aspect_ratio: str | None = None,
        duration: str | None = None,
        output_format: str | None = None,
        attachment_paths: list[str] | None = None,
        notebook_id: str | None = None,
        notebook_title: str | None = None,
        force_refresh: bool = False,
        confirmation_token: str | None = None,
        async_queue: bool = False,
        workspace_root: Path | None = None,
        trusted_ctx: dict[str, Any] | None = None,
    ) -> BridgeResultEnvelope:
        req_hash = AssetCacheService.compute_request_hash(
            "gemini_app",
            {
                "tool": tool,
                "prompt": prompt,
                "aspect_ratio": aspect_ratio,
                "duration": duration,
                "output_format": output_format,
            },
        )
        if (
            self._attestation is not None
            and trusted_ctx is not None
            and workspace_root is not None
        ):
            self._attestation.verify_and_authorize(
                tool_name=f"bridge_gemini_app:{tool}",
                args={
                    "tool": tool,
                    "prompt": prompt,
                    "workspace_root": workspace_root,
                    "_trusted_ctx": trusted_ctx,
                },
                target_surface="gemini_app",
            )

        if self._quarantined:
            return BridgeResultEnvelope(
                status="error",
                tool=tool,
                request_hash=req_hash,
                zero_paid_api_cost=True,
                error_code="MODEL_DOWNGRADED",
                remediation="Session quarantined due to Pro->Flash downgrade.",
            )

        if tool not in GEMINI_APP_TOOLS:
            return BridgeResultEnvelope(
                status="error",
                tool=tool,
                request_hash=req_hash,
                zero_paid_api_cost=True,
                error_code="UNSUPPORTED_TOOL",
                remediation=f"Supported tools: {sorted(GEMINI_APP_TOOLS)}",
            )

        if not force_refresh and self._cache is not None and workspace_root is not None:
            cached = self._cache.lookup(
                request_hash=req_hash,
                sha256=None,
                tool=tool,
                job_id=None,
                include_queue=False,
                limit=1,
                workspace_root=workspace_root,
            )
            if cached.status == "CACHE_HIT":
                return BridgeResultEnvelope(
                    status="ok",
                    tool=tool,
                    request_hash=req_hash,
                    sha256=cached.sha256,
                    artifact_path=cached.artifact_path,
                    cas_hash=cached.cas_hash,
                    zero_paid_api_cost=True,
                    citations=cached.citations,
                    metadata={**cached.metadata, "cache_hit": True},
                )

        result = self._port.invoke(
            tool,
            prompt,
            aspect_ratio=aspect_ratio,
            duration=duration,
            output_format=output_format,
            attachment_paths=attachment_paths,
            notebook_id=notebook_id,
            notebook_title=notebook_title,
        )
        badge = str(result.get("model_badge", "Pro")).strip().lower()
        if "flash" in badge:
            self._quarantined = True
            return BridgeResultEnvelope(
                status="error",
                tool=tool,
                request_hash=req_hash,
                zero_paid_api_cost=True,
                error_code="MODEL_DOWNGRADED",
                remediation="Pro->Flash downgrade detected; output quarantined.",
            )

        raw_bytes = result.get("content", b"")
        if not isinstance(raw_bytes, bytes):
            raw_bytes = str(raw_bytes).encode("utf-8")
        ext = str(result.get("ext", "md"))
        rel_path = f".trigem_assets/gemini/{tool}_{req_hash[:12]}.{ext}"

        sha256 = ""
        cas_hash = ""
        artifact_path = ""
        if self._cache is not None and workspace_root is not None and raw_bytes:
            cas_rec = self._cache._cas.put_blob(
                raw_bytes, ttl_class=TtlClass.WORKING_BUS_30D
            )  # noqa: SLF001
            dest = workspace_root / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw_bytes)
            self._cache.record_asset(
                workspace_root=workspace_root,
                request_hash=req_hash,
                tool=tool,
                cas_record=cas_rec,
                rel_artifact_path=rel_path,
            )
            sha256 = cas_rec.sha256
            cas_hash = cas_rec.sha256
            artifact_path = str(workspace_root / rel_path)

        return BridgeResultEnvelope(
            status="ok",
            tool=tool,
            request_hash=req_hash,
            sha256=sha256,
            artifact_path=artifact_path,
            cas_hash=cas_hash,
            zero_paid_api_cost=True,
            metadata={"model_badge": str(result.get("model_badge", "Pro")), "zero_publish": True},
        )
