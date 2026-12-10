"""NotebookLM Studio Bridge Service (Issue 008)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from pentagem.asset_cache import AssetCacheService
from pentagem.attestation import ContextAttestationVerifier
from pentagem.cas import TtlClass
from pentagem.envelopes import BridgeResultEnvelope

STUDIO_ARTIFACT_KINDS = frozenset(
    {
        "audio_overview",
        "slide_deck",
        "video_overview",
        "mind_map",
        "reports",
        "flashcards",
        "quiz",
        "infographic",
    }
)


class NotebookStudioPort(Protocol):
    """Port for 3-tier Studio generation and extraction."""

    def generate_and_extract(
        self,
        notebook_id: str,
        artifact_kind: str,
        custom_prompt: str | None,
    ) -> dict[str, object] | None: ...


class NotebookStudioService:
    """Dispatches all 8 Studio generators with Cache-Before-Gate and 3-tier extraction."""

    def __init__(
        self,
        studio_port: NotebookStudioPort,
        asset_cache: AssetCacheService | None = None,
        attestation: ContextAttestationVerifier | None = None,
    ) -> None:
        self._port = studio_port
        self._cache = asset_cache
        self._attestation = attestation

    def handle(
        self,
        notebook_id: str,
        artifact_kind: str,
        custom_prompt: str | None = None,
        options: dict[str, Any] | None = None,
        force_refresh: bool = False,
        confirmation_token: str | None = None,
        async_queue: bool = False,
        workspace_root: Path | None = None,
        trusted_ctx: dict[str, Any] | None = None,
    ) -> BridgeResultEnvelope:
        req_hash = AssetCacheService.compute_request_hash(
            "notebook_studio",
            {
                "notebook_id": notebook_id,
                "artifact_kind": artifact_kind,
                "custom_prompt": custom_prompt,
                "options": options or {},
            },
        )
        if (
            self._attestation is not None
            and trusted_ctx is not None
            and workspace_root is not None
        ):
            self._attestation.verify_and_authorize(
                tool_name=f"bridge_notebook_studio:{artifact_kind}",
                args={
                    "notebook_id": notebook_id,
                    "artifact_kind": artifact_kind,
                    "workspace_root": workspace_root,
                    "_trusted_ctx": trusted_ctx,
                },
                target_surface="notebook",
                target_id=notebook_id,
            )

        if artifact_kind not in STUDIO_ARTIFACT_KINDS:
            return BridgeResultEnvelope(
                status="error",
                tool=artifact_kind,
                request_hash=req_hash,
                zero_paid_api_cost=True,
                error_code="UNSUPPORTED_ARTIFACT_KIND",
                remediation=f"Supported kinds: {sorted(STUDIO_ARTIFACT_KINDS)}",
            )

        if not force_refresh and self._cache is not None and workspace_root is not None:
            cached = self._cache.lookup(
                request_hash=req_hash,
                sha256=None,
                tool=artifact_kind,
                job_id=None,
                include_queue=False,
                limit=1,
                workspace_root=workspace_root,
            )
            if cached.status == "CACHE_HIT":
                return BridgeResultEnvelope(
                    status="ok",
                    tool=artifact_kind,
                    request_hash=req_hash,
                    sha256=cached.sha256,
                    artifact_path=cached.artifact_path,
                    cas_hash=cached.cas_hash,
                    zero_paid_api_cost=True,
                    citations=cached.citations,
                    metadata={**cached.metadata, "cache_hit": True},
                )

        extracted = self._port.generate_and_extract(notebook_id, artifact_kind, custom_prompt)
        if extracted is None or not extracted.get("content"):
            return BridgeResultEnvelope(
                status="error",
                tool=artifact_kind,
                request_hash=req_hash,
                zero_paid_api_cost=True,
                error_code="EXTRACTION_FAILED",
                remediation="3-tier extraction failed; zero stub files written.",
            )

        raw_bytes = extracted["content"]
        if not isinstance(raw_bytes, bytes):
            raw_bytes = str(raw_bytes).encode("utf-8")
        ext = str(extracted.get("ext", "bin"))
        rel_path = f".trigem_assets/studio/{artifact_kind}_{req_hash[:12]}.{ext}"

        sha256 = ""
        cas_hash = ""
        artifact_path = ""
        if self._cache is not None and workspace_root is not None:
            cas_rec = self._cache._cas.put_blob(
                raw_bytes, ttl_class=TtlClass.WORKING_BUS_30D
            )  # noqa: SLF001
            dest = workspace_root / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw_bytes)
            self._cache.record_asset(
                workspace_root=workspace_root,
                request_hash=req_hash,
                tool=artifact_kind,
                cas_record=cas_rec,
                rel_artifact_path=rel_path,
            )
            sha256 = cas_rec.sha256
            cas_hash = cas_rec.sha256
            artifact_path = str(workspace_root / rel_path)

        return BridgeResultEnvelope(
            status="ok",
            tool=artifact_kind,
            request_hash=req_hash,
            sha256=sha256,
            artifact_path=artifact_path,
            cas_hash=cas_hash,
            zero_paid_api_cost=True,
            metadata={"tier": str(extracted.get("tier", "download_demuxer")), "cache_hit": False},
        )
