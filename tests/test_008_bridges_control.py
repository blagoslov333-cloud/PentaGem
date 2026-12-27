"""Tests for Issue 008: Notebook Truth Plane, Studio & Gemini Bridges, ControlService."""

from __future__ import annotations

from pathlib import Path

from pentagem.asset_cache import AssetCacheService
from pentagem.cas import NvmeCasStore
from pentagem.envelopes import BridgeResultEnvelope
from pentagem.notebook_sync import NotebookRestPort, NotebookSyncService


class FakeNotebookRestPort(NotebookRestPort):
    def __init__(self) -> None:
        self.notebooks: dict[str, dict[str, object]] = {}
        self.sources: dict[str, list[dict[str, object]]] = {}
        self.status_sequences: dict[str, list[str]] = {}
        self.chat_calls: list[tuple[str, str]] = []
        self._counter = 0

    def create_notebook(self, title: str) -> dict[str, object]:
        self._counter += 1
        nb_id = f"nb-{self._counter}"
        nb = {"notebook_id": nb_id, "title": title, "sources": []}
        self.notebooks[nb_id] = nb
        self.sources[nb_id] = []
        return nb

    def get_notebook(self, notebook_id: str) -> dict[str, object] | None:
        nb = self.notebooks.get(notebook_id)
        if nb is None:
            return None
        return {**nb, "sources": list(self.sources.get(notebook_id, []))}

    def list_notebooks(self, page_size: int | None = None) -> list[dict[str, object]]:
        items = list(self.notebooks.values())
        return items[:page_size] if page_size is not None else items

    def update_notebook(self, notebook_id: str, title: str) -> dict[str, object]:
        nb = self.notebooks[notebook_id]
        nb["title"] = title
        return nb

    def delete_notebook(self, notebook_id: str) -> bool:
        self.notebooks.pop(notebook_id, None)
        self.sources.pop(notebook_id, None)
        return True

    def add_sources(
        self, notebook_id: str, sources: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        added = []
        for idx, src in enumerate(sources):
            src_id = f"{notebook_id}-src-{len(self.sources.get(notebook_id, [])) + idx + 1}"
            rec = {"source_id": src_id, "state": src.get("state", "ACTIVE"), **src}
            self.sources.setdefault(notebook_id, []).append(rec)
            added.append(rec)
        return added

    def get_source_status(self, notebook_id: str, source_id: str) -> str:
        seq = self.status_sequences.get(source_id)
        if seq:
            return seq.pop(0) if len(seq) > 1 else seq[0]
        for src in self.sources.get(notebook_id, []):
            if src["source_id"] == source_id:
                return str(src.get("state", "ACTIVE"))
        return "ACTIVE"


class FakeCdpChatPort:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def query_notebook(self, notebook_id: str, question: str) -> dict[str, object]:
        self.calls.append((notebook_id, question))
        return {
            "answer": f"Grounded answer to: {question}",
            "citations": [{"source_id": f"{notebook_id}-src-1", "quote": "verified fact"}],
        }


def test_notebook_sync_crud_polling_and_clean_room_fork(tmp_path: Path) -> None:
    cas = NvmeCasStore(tmp_path / "cas")
    cache = AssetCacheService(cas)
    rest = FakeNotebookRestPort()
    cdp = FakeCdpChatPort()
    svc = NotebookSyncService(rest_port=rest, cdp_port=cdp, asset_cache=cache)

    created = svc.handle(
        action="create_notebook", title="distill-alpha-v1", workspace_root=tmp_path
    )
    assert isinstance(created, BridgeResultEnvelope)
    assert created.status == "ok"
    assert created.zero_paid_api_cost is True
    nb_id = str(created.metadata["notebook_id"])

    # Add source that transitions PROCESSING -> PROCESSING -> STATE_ACTIVE
    src_id = f"{nb_id}-src-1"
    rest.sources[nb_id].append({"source_id": src_id, "title": "doc.md", "state": "PROCESSING"})
    rest.status_sequences[src_id] = ["PROCESSING", "PROCESSING", "STATE_ACTIVE"]

    chat_res = svc.handle(
        action="notebook_chat",
        notebook_id=nb_id,
        question="What is the truth?",
        workspace_root=tmp_path,
    )
    assert chat_res.status == "ok"
    assert chat_res.zero_paid_api_cost is True
    assert len(chat_res.citations) == 1
    assert cdp.calls == [(nb_id, "What is the truth?")]

    # Clean-Room Fork: distill-alpha-v2 with only active sources, old marked [ARCHIVED]
    rest.sources[nb_id].append(
        {"source_id": f"{nb_id}-src-2", "title": "stale.md", "state": "FAILED"}
    )
    fork_res = svc.handle(
        action="clean_room_fork",
        notebook_id=nb_id,
        slug="alpha",
        version=1,
        workspace_root=tmp_path,
    )
    assert fork_res.status == "ok"
    assert fork_res.zero_paid_api_cost is True
    assert fork_res.metadata["new_title"] == "distill-alpha-v2"
    assert "[ARCHIVED]" in str(rest.notebooks[nb_id]["title"])
    new_id = str(fork_res.metadata["new_notebook_id"])
    assert len(rest.sources[new_id]) == 1


def test_notebook_studio_8_generators_cache_before_gate_and_loud_extraction_failed(
    tmp_path: Path,
) -> None:
    from pentagem.notebook_studio import STUDIO_ARTIFACT_KINDS, NotebookStudioService

    assert len(STUDIO_ARTIFACT_KINDS) == 8

    class FakeStudioPort:
        def __init__(self, fail_extraction: bool = False) -> None:
            self.calls = 0
            self.fail_extraction = fail_extraction

        def generate_and_extract(
            self, notebook_id: str, artifact_kind: str, custom_prompt: str | None
        ) -> dict[str, object] | None:
            self.calls += 1
            if self.fail_extraction:
                return None
            return {
                "tier": "oopif_data_app_data",
                "content": f"artifact-{artifact_kind}".encode(),
                "ext": "json",
            }

    cas = NvmeCasStore(tmp_path / "cas")
    cache = AssetCacheService(cas)
    port = FakeStudioPort()
    studio = NotebookStudioService(studio_port=port, asset_cache=cache)

    res1 = studio.handle(
        notebook_id="nb-1",
        artifact_kind="mind_map",
        workspace_root=tmp_path,
    )
    assert res1.status == "ok"
    assert res1.zero_paid_api_cost is True
    assert port.calls == 1

    # Cache-Before-Gate hit: zero port calls
    res2 = studio.handle(
        notebook_id="nb-1",
        artifact_kind="mind_map",
        workspace_root=tmp_path,
    )
    assert res2.status == "ok"
    assert res2.metadata.get("cache_hit") is True
    assert port.calls == 1

    # Loud EXTRACTION_FAILED on selector drift, zero stub files
    failing_studio = NotebookStudioService(
        studio_port=FakeStudioPort(fail_extraction=True),
        asset_cache=cache,
    )
    fail_res = failing_studio.handle(
        notebook_id="nb-1",
        artifact_kind="infographic",
        force_refresh=True,
        workspace_root=tmp_path,
    )
    assert fail_res.status == "error"
    assert fail_res.error_code == "EXTRACTION_FAILED"
    assert fail_res.zero_paid_api_cost is True
    assert fail_res.artifact_path == ""


def test_gemini_app_bridge_7_tools_plus_ask_upload_and_flash_quarantine(tmp_path: Path) -> None:
    from pentagem.gemini_app_bridge import GEMINI_APP_TOOLS, GeminiAppBridgeService

    assert len(GEMINI_APP_TOOLS) == 8  # 7 tools + ask_upload

    class FakeGeminiPort:
        def __init__(self, badge: str = "Pro") -> None:
            self.badge = badge
            self.calls = 0

        def invoke(self, tool: str, prompt: str, **kwargs: object) -> dict[str, object]:
            self.calls += 1
            return {
                "model_badge": self.badge,
                "content": f"gemini-{tool}:{prompt}".encode(),
                "ext": "md",
            }

    cas = NvmeCasStore(tmp_path / "cas")
    cache = AssetCacheService(cas)
    port = FakeGeminiPort(badge="Pro")
    svc = GeminiAppBridgeService(gemini_port=port, asset_cache=cache)

    ok_res = svc.handle(
        tool="deep_research", prompt="PentaGem architecture", workspace_root=tmp_path
    )
    assert ok_res.status == "ok"
    assert ok_res.zero_paid_api_cost is True
    assert port.calls == 1

    # Pro -> Flash downgrade latches MODEL_DOWNGRADED quarantine
    flash_svc = GeminiAppBridgeService(gemini_port=FakeGeminiPort(badge="Flash"), asset_cache=cache)
    q_res = flash_svc.handle(
        tool="create_image",
        prompt="diagram",
        force_refresh=True,
        workspace_root=tmp_path,
    )
    assert q_res.status == "error"
    assert q_res.error_code == "MODEL_DOWNGRADED"
    assert q_res.zero_paid_api_cost is True
    assert flash_svc.is_quarantined is True


def test_control_service_double_grill_gates_and_zero_llm_macros(tmp_path: Path) -> None:
    from pentagem.control_service import ControlResultEnvelope, ControlService

    ctrl = ControlService()

    # Stage-2 (research) blocked without grill_1
    blocked_s2 = ctrl.handle(action="distill_stage", slug="alpha", stage="research")
    assert isinstance(blocked_s2, ControlResultEnvelope)
    assert blocked_s2.status == "error"
    assert blocked_s2.error_code == "GATE_BLOCKED"
    assert blocked_s2.model_calls == 0

    # Approve grill_1 -> Stage-2 succeeds
    ctrl.handle(action="approve_gate", slug="alpha", gate="grill_1", approved=True)
    ok_s2 = ctrl.handle(action="distill_stage", slug="alpha", stage="research")
    assert ok_s2.status == "ok"
    assert ok_s2.model_calls == 0

    # Stage-6 (handoff) blocked without grill_2 + build
    blocked_s6 = ctrl.handle(action="distill_stage", slug="alpha", stage="handoff")
    assert blocked_s6.status == "error"
    assert blocked_s6.error_code == "GATE_BLOCKED"

    ctrl.handle(action="approve_gate", slug="alpha", gate="grill_2", approved=True)
    ctrl.handle(action="approve_gate", slug="alpha", gate="build", approved=True)
    ok_s6 = ctrl.handle(action="distill_stage", slug="alpha", stage="handoff")
    assert ok_s6.status == "ok"
    assert ok_s6.model_calls == 0

    # MacroEngine executes with model_calls == 0
    macro_res = ctrl.handle(
        action="run_macro",
        slug="alpha",
        parameters={"steps": ["harvest", "compile_pack", "stage_local"]},
    )
    assert macro_res.status == "ok"
    assert macro_res.model_calls == 0
    assert macro_res.zero_paid_api_cost is True

    # Operational control actions
    for act in ("quota_status", "quota_reset", "airgap_status", "daemon_health"):
        r = ctrl.handle(action=act, workspace_root=tmp_path)
        assert r.status == "ok"
        assert r.model_calls == 0
        assert r.zero_paid_api_cost is True

    health = ctrl.handle(action="daemon_health", workspace_root=tmp_path)
    assert isinstance(health.metadata["sqlite_version"], str)
    assert isinstance(health.metadata["sqlite_fts5_safe"], bool)
    assert isinstance(health.metadata["sqlite_advisory"], str)
