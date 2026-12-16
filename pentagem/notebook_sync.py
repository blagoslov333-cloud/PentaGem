"""Notebook Truth Plane & Sync Service (Issue 008)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Protocol

from pentagem.asset_cache import AssetCacheService
from pentagem.attestation import ContextAttestationVerifier
from pentagem.envelopes import BridgeResultEnvelope

ACTIVE_SOURCE_STATES = frozenset({"ACTIVE", "STATE_ACTIVE", "INDEXED", "READY"})
MAX_CONTEXT_PACK_WORDS = 400_000


class NotebookRestPort(Protocol):
    """Port for notebook.googleapis.com/v1 REST operations."""

    def create_notebook(self, title: str) -> dict[str, object]: ...
    def get_notebook(self, notebook_id: str) -> dict[str, object] | None: ...
    def list_notebooks(self, page_size: int | None = None) -> list[dict[str, object]]: ...
    def update_notebook(self, notebook_id: str, title: str) -> dict[str, object]: ...
    def delete_notebook(self, notebook_id: str) -> bool: ...
    def add_sources(
        self, notebook_id: str, sources: list[dict[str, object]]
    ) -> list[dict[str, object]]: ...
    def get_source_status(self, notebook_id: str, source_id: str) -> str: ...


class NotebookCdpPort(Protocol):
    """Port for CDP fallback operations (notebook_chat, create_note)."""

    def query_notebook(self, notebook_id: str, question: str) -> dict[str, object]: ...


class NotebookSyncService:
    """REST-first NotebookLM Truth Plane with Context Pack & Clean-Room Fork support."""

    def __init__(
        self,
        rest_port: NotebookRestPort,
        cdp_port: NotebookCdpPort | None = None,
        asset_cache: AssetCacheService | None = None,
        attestation: ContextAttestationVerifier | None = None,
        max_poll_attempts: int = 32,
        poll_interval_s: float = 0.0,
    ) -> None:
        self._rest = rest_port
        self._cdp = cdp_port
        self._cache = asset_cache
        self._attestation = attestation
        self._max_poll_attempts = max_poll_attempts
        self._poll_interval_s = max(0.0, float(poll_interval_s))

    def _envelope(
        self,
        *,
        status: str,
        tool: str,
        request_hash: str,
        citations: tuple[dict[str, object], ...] = (),
        error_code: str | None = None,
        remediation: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> BridgeResultEnvelope:
        return BridgeResultEnvelope(
            status=status,
            tool=tool,
            request_hash=request_hash,
            zero_paid_api_cost=True,
            citations=citations,
            error_code=error_code,
            remediation=remediation,
            metadata=metadata or {},
        )

    def _wait_for_sources_active(self, notebook_id: str) -> bool:
        nb = self._rest.get_notebook(notebook_id)
        if nb is None:
            return False
        sources = nb.get("sources") or []
        if not isinstance(sources, list):
            return True
        for src in sources:
            if not isinstance(src, dict):
                continue
            src_id = str(src.get("source_id", ""))
            state = str(src.get("state", "ACTIVE"))
            attempts = 0
            while state not in ACTIVE_SOURCE_STATES and attempts < self._max_poll_attempts:
                if attempts > 0 and self._poll_interval_s > 0:
                    time.sleep(self._poll_interval_s)
                state = self._rest.get_source_status(notebook_id, src_id)
                attempts += 1
            if state not in ACTIVE_SOURCE_STATES:
                return False
        return True

    def handle(
        self,
        action: str | None = None,
        notebook_id: str | None = None,
        title: str | None = None,
        body: str | None = None,
        question: str | None = None,
        slug: str | None = None,
        version: int | None = None,
        page_size: int | None = None,
        file_paths: list[str] | None = None,
        urls: list[str] | None = None,
        drive_urls: list[str] | None = None,
        inline_markdown: dict[str, str] | None = None,
        include_second_brain: bool = False,
        force_refresh: bool = False,
        async_queue: bool = False,
        workspace_root: Path | None = None,
        trusted_ctx: dict[str, Any] | None = None,
    ) -> BridgeResultEnvelope:
        act = action or "sync_sources"
        req_hash = AssetCacheService.compute_request_hash(
            f"notebook_sync:{act}",
            {
                "notebook_id": notebook_id,
                "title": title,
                "question": question,
                "slug": slug,
                "version": version,
            },
        )
        if (
            self._attestation is not None
            and trusted_ctx is not None
            and workspace_root is not None
        ):
            self._attestation.verify_and_authorize(
                tool_name=f"bridge_notebook_sync:{act}",
                args={
                    "notebook_id": notebook_id,
                    "title": title,
                    "workspace_root": workspace_root,
                    "_trusted_ctx": trusted_ctx,
                },
                target_surface="notebook",
                target_id=notebook_id,
            )

        if act == "create_notebook":
            nb = self._rest.create_notebook(title or "untitled")
            return self._envelope(status="ok", tool=act, request_hash=req_hash, metadata=dict(nb))

        if act == "get_notebook":
            nb = self._rest.get_notebook(notebook_id or "")
            if nb is None:
                return self._envelope(
                    status="error",
                    tool=act,
                    request_hash=req_hash,
                    error_code="NOT_FOUND",
                    remediation="Verify notebook_id exists.",
                )
            return self._envelope(status="ok", tool=act, request_hash=req_hash, metadata=dict(nb))

        if act == "list_notebooks":
            items = self._rest.list_notebooks(page_size=page_size)
            return self._envelope(
                status="ok", tool=act, request_hash=req_hash, metadata={"notebooks": items}
            )

        if act == "update_notebook":
            nb = self._rest.update_notebook(notebook_id or "", title or "")
            return self._envelope(status="ok", tool=act, request_hash=req_hash, metadata=dict(nb))

        if act == "delete_notebook":
            deleted = self._rest.delete_notebook(notebook_id or "")
            return self._envelope(
                status="ok" if deleted else "error",
                tool=act,
                request_hash=req_hash,
                metadata={"deleted": deleted},
            )

        if act == "resolve_notebook_title":
            matches = [
                nb
                for nb in self._rest.list_notebooks()
                if str(nb.get("title", "")).lower() == (title or "").lower()
            ]
            return self._envelope(
                status="ok" if matches else "error",
                tool=act,
                request_hash=req_hash,
                error_code=None if matches else "NOT_FOUND",
                metadata={"matches": matches},
            )

        if act == "sync_sources":
            sources: list[dict[str, object]] = []
            for p in file_paths or []:
                sources.append({"type": "file", "path": p, "state": "ACTIVE"})
            for u in urls or []:
                sources.append({"type": "url", "url": u, "state": "ACTIVE"})
            for du in drive_urls or []:
                sources.append({"type": "drive_url", "url": du, "state": "ACTIVE"})
            for name, content in (inline_markdown or {}).items():
                sources.append(
                    {"type": "inline", "title": name, "body": content, "state": "ACTIVE"}
                )
            added = self._rest.add_sources(notebook_id or "", sources)
            return self._envelope(
                status="ok",
                tool=act,
                request_hash=req_hash,
                metadata={"added_count": len(added), "sources": added},
            )

        if act == "compile_context_pack":
            chunks: list[str] = []
            total_words = 0
            for name, content in (inline_markdown or {}).items():
                words = content.split()
                if total_words + len(words) > MAX_CONTEXT_PACK_WORDS:
                    remaining = MAX_CONTEXT_PACK_WORDS - total_words
                    chunks.append(f"# {name}\n" + " ".join(words[:remaining]))
                    total_words = MAX_CONTEXT_PACK_WORDS
                    break
                chunks.append(f"# {name}\n{content}")
                total_words += len(words)
            return self._envelope(
                status="ok",
                tool=act,
                request_hash=req_hash,
                metadata={
                    "word_count": total_words,
                    "max_words": MAX_CONTEXT_PACK_WORDS,
                    "include_second_brain": include_second_brain,
                    "chunks": chunks,
                },
            )

        if act == "notebook_chat":
            if not self._wait_for_sources_active(notebook_id or ""):
                return self._envelope(
                    status="error",
                    tool=act,
                    request_hash=req_hash,
                    error_code="INGESTION_TIMEOUT",
                    remediation="Wait for all notebook sources to reach ACTIVE or STATE_ACTIVE.",
                )
            if self._cdp is None:
                return self._envelope(
                    status="error",
                    tool=act,
                    request_hash=req_hash,
                    error_code="CDP_UNAVAILABLE",
                    remediation="Provide a NotebookCdpPort for notebook_chat.",
                )
            res = self._cdp.query_notebook(notebook_id or "", question or "")
            raw_cites = res.get("citations") or []
            cites = tuple(c for c in raw_cites if isinstance(c, dict))
            return self._envelope(
                status="ok",
                tool=act,
                request_hash=req_hash,
                citations=cites,
                metadata={"answer": res.get("answer", "")},
            )

        if act == "create_note":
            return self._envelope(
                status="ok",
                tool=act,
                request_hash=req_hash,
                metadata={"notebook_id": notebook_id, "title": title, "body": body or ""},
            )

        if act == "clean_room_fork":
            old_nb = self._rest.get_notebook(notebook_id or "")
            if old_nb is None:
                return self._envelope(
                    status="error",
                    tool=act,
                    request_hash=req_hash,
                    error_code="NOT_FOUND",
                    remediation="Source notebook not found for clean_room_fork.",
                )
            next_ver = (version or 1) + 1
            new_title = f"distill-{slug or 'notebook'}-v{next_ver}"
            new_nb = self._rest.create_notebook(new_title)
            new_id = str(new_nb["notebook_id"])
            active_sources = [
                {k: v for k, v in s.items() if k != "source_id"}
                for s in (old_nb.get("sources") or [])
                if isinstance(s, dict)
                and (
                    s.get("state") in ACTIVE_SOURCE_STATES
                    or self._rest.get_source_status(notebook_id or "", str(s.get("source_id", "")))
                    in ACTIVE_SOURCE_STATES
                )
            ]
            if active_sources:
                self._rest.add_sources(new_id, active_sources)
            old_title = str(old_nb.get("title", ""))
            if "[ARCHIVED]" not in old_title:
                self._rest.update_notebook(notebook_id or "", f"[ARCHIVED] {old_title}".strip())
            return self._envelope(
                status="ok",
                tool=act,
                request_hash=req_hash,
                metadata={
                    "new_notebook_id": new_id,
                    "new_title": new_title,
                    "archived_notebook_id": notebook_id,
                    "migrated_sources": len(active_sources),
                },
            )

        return self._envelope(
            status="error",
            tool=act,
            request_hash=req_hash,
            error_code="UNSUPPORTED_ACTION",
            remediation=f"Unknown action: {act}",
        )
