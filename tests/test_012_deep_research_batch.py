"""Unit and integration tests for PentaGem 3x-5x Deep Research batch engine."""

from __future__ import annotations

import io
import json
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pentagem import cli
from pentagem.adapters_cdp import CdpError
from pentagem.deep_research_batch import (
    AimdInflightController,
    DeepResearchBatchRunner,
    DeepResearchJob,
    PersistentHarvesterTab,
    ProgressStallDetector,
    assess_prompt_budget,
    merge_split_reports,
    split_prompt_two_parts,
)


def test_aimd_inflight_controller_scaling_and_floor() -> None:
    ctrl = AimdInflightController(
        initial_inflight=4,
        min_inflight=2,
        max_inflight=6,
        increase_after_successes=3,
        transient_cooldown_s=12.0,
    )
    assert ctrl.current_inflight == 4

    # 3 consecutive successes -> +1 (5)
    assert ctrl.record_success() == 4
    assert ctrl.record_success() == 4
    assert ctrl.record_success() == 5

    # Another 3 -> +1 (6, capped)
    for _ in range(3):
        ctrl.record_success()
    assert ctrl.current_inflight == 6

    # Extra successes do not exceed max_inflight
    for _ in range(3):
        ctrl.record_success()
    assert ctrl.current_inflight == 6

    # Transient error -> halved to 3 and streak reset
    cooldown = ctrl.record_transient_error()
    assert cooldown == 12.0
    assert ctrl.current_inflight == 3

    # Another transient error -> max(2, 3 // 2) = 2 (floor)
    ctrl.record_transient_error()
    assert ctrl.current_inflight == 2
    ctrl.record_transient_error()
    assert ctrl.current_inflight == 2

    snap = ctrl.snapshot()
    assert snap["scale_ups"] == 2
    assert snap["scale_downs"] == 2
    assert snap["transient_errors"] == 3


def test_progress_stall_detector_phase_aware_and_collapsed_thinking_safe() -> None:
    det = ProgressStallDetector(
        idle_stall_s=900.0,
        starting_stall_s=1200.0,
        researching_stall_s=1500.0,
        writing_stall_s=2400.0,
        max_age_s=4800.0,
    )

    # Collapsed .thinking-panel (thinkingLen=0) during writing must NOT false-kill at 25m
    writing_snap = {
        "stopVisible": True,
        "thinkingLen": 0,
        "textLen": 180,
        "websitesCount": 210,
        "lastMrHead": "Пазарен анализ... Пишете своя доклад...",
    }
    v0 = det.evaluate("S-19", writing_snap, now_ts=1000.0)
    assert v0.phase == "writing"
    assert v0.stalled is False

    v25m = det.evaluate("S-19", writing_snap, now_ts=1000.0 + 1500.0)
    assert v25m.stalled is False

    v40m = det.evaluate("S-19", writing_snap, now_ts=1000.0 + 2400.0)
    assert v40m.stalled is True
    assert "phase_stall_writing" in v40m.reason

    # Researching phase: websitesCount increment resets timer; freeze at 25m stalls
    res_1 = {
        "stopVisible": True,
        "thinkingLen": 0,
        "websitesCount": 40,
        "lastMrHead": "Researching 40 websites",
    }
    res_2 = {
        "stopVisible": True,
        "thinkingLen": 0,
        "websitesCount": 85,
        "lastMrHead": "Researching 85 websites",
    }
    assert det.evaluate("S-07", res_1, now_ts=2000.0).stalled is False
    assert det.evaluate("S-07", res_2, now_ts=3000.0).stalled is False
    assert det.evaluate("S-07", res_2, now_ts=4000.0).stalled is False
    v_res_stall = det.evaluate("S-07", res_2, now_ts=4500.0)
    assert v_res_stall.stalled is True
    assert "phase_stall_researching" in v_res_stall.reason

    # Idle (stopVisible=False, report_len < 2500) stalls at 15m
    idle_snap = {"stopVisible": False, "textLen": 100, "lastMrHead": "Idle"}
    assert det.evaluate("S-idle", idle_snap, now_ts=100.0).stalled is False
    assert det.evaluate("S-idle", idle_snap, now_ts=1000.0).stalled is True

    # Max age ceiling triggers even when progressing
    v_start = det.evaluate("S-age", {"stopVisible": True, "websitesCount": 1}, now_ts=0.0)
    assert v_start.stalled is False
    v_age = det.evaluate("S-age", {"stopVisible": True, "websitesCount": 200}, now_ts=4800.0)
    assert v_age.stalled is True
    assert "max_age_exceeded" in v_age.reason


def test_prompt_budget_two_part_split_and_deterministic_merge() -> None:
    short_rep = assess_prompt_budget("x" * 2400)
    assert short_rep.exceeds_budget is False
    assert short_rep.under_budget is False
    assert short_rep.estimated_quota_multiplier == 1

    heavy_rep = assess_prompt_budget("x" * 5200)
    assert heavy_rep.exceeds_budget is True
    assert "split_prompt_two_parts" in heavy_rep.recommendation

    part_a, part_b = split_prompt_two_parts(
        "AI Guardrail Audit",
        "Услуга: B2B одит на AI агенти в ЕС и САЩ.",
        ["TAM/SAM пазар 2025-2027", "Конкуренти и цени"],
        ["Оперативен SOP", "GDPR и 90-дневен план"],
    )
    assert "Част A" in part_a
    assert "Част B" in part_b
    assert "Услуга: B2B одит на AI агенти" in part_a
    assert "Услуга: B2B одит на AI агенти" in part_b

    merged = merge_split_reports(
        "AI Guardrail Audit",
        (
            "# Deep Research: Part A\n\n- Meta\n\n---\n\nMarket body A\n\n---\n\n"
            "## Извлечени източници и цитати\n1. old"
        ),
        "# Deep Research: Part B\n\n- Meta\n\n---\n\nSOP body B",
        [
            {"title": "Src 1", "url": "https://example.com/a"},
            {"title": "Dup", "url": "https://example.com/shared"},
        ],
        [
            {"title": "Dup B", "url": "https://example.com/shared"},
            {"title": "Src 2", "url": "https://example.com/b"},
        ],
        metadata={"Модел": "Neon"},
    )
    assert merged.count("https://example.com/shared") == 1
    assert "Market body A" in merged
    assert "SOP body B" in merged
    assert "Цитирани уникални външни източници:** `3`" in merged


class _FakePersistentRpc:
    def __init__(self, *, fail_nav_once: bool = False) -> None:
        self.open_tabs = 0
        self.closed_tabs: list[str] = []
        self.navigations: list[str] = []
        self.current_url = "about:blank"
        self.fail_nav_once = fail_nav_once
        self._tab_seq = 0

    def call(
        self, method: str, params: Mapping[str, Any], timeout_sec: float = 30.0
    ) -> dict[str, Any]:
        _ = timeout_sec
        if method == "open_background_tab":
            self._tab_seq += 1
            self.open_tabs += 1
            self.current_url = str(params.get("url") or "about:blank")
            return {"targetId": f"tab-{self._tab_seq}"}
        if method == "close_tab":
            self.closed_tabs.append(str(params["targetId"]))
            return {"closed": True}
        if method == "cdp_send":
            cm = str(params["method"])
            cp = params.get("params") or {}
            if cm == "Target.attachToTarget":
                return {"sessionId": f"sess-{self._tab_seq}"}
            if cm == "Page.navigate":
                url = str(cp["url"])
                if self.fail_nav_once and url != "about:blank":
                    self.fail_nav_once = False
                    raise CdpError("tab crashed")
                self.navigations.append(url)
                self.current_url = url
                return {"frameId": "f1"}
            if cm == "Runtime.evaluate":
                expr = str(cp.get("expression") or "")
                if "location.href" in expr and "readyState" not in expr:
                    return {"result": {"value": self.current_url}}
                return {
                    "result": {
                        "value": {
                            "ready": True,
                            "url": self.current_url,
                            "textTail": "",
                            "activeTier": "Neon",
                        }
                    }
                }
        return {"ok": True}


def test_persistent_harvester_tab_reuses_one_tab_resets_dom_and_heals() -> None:
    rpc = _FakePersistentRpc()
    urls = [f"https://gemini.google.com/u/0/app/threadid0{i}" for i in range(1, 6)]
    with PersistentHarvesterTab(rpc) as tab:
        for url in urls:
            sid, tier = tab.navigate_to_thread(url)
            assert sid == "sess-1"
            assert tier == "Neon"
        assert tab.tab_creations == 1

    assert rpc.open_tabs == 1
    assert rpc.closed_tabs == ["tab-1"]
    # First navigate goes straight to URL 1; subsequent 4 reset via about:blank first
    assert rpc.navigations.count("about:blank") == 4
    for u in urls:
        assert u in rpc.navigations

    # Self-heal on CdpError during navigation
    heal_rpc = _FakePersistentRpc(fail_nav_once=True)
    with PersistentHarvesterTab(heal_rpc) as tab:
        sid, _ = tab.navigate_to_thread(urls[0])
        assert sid == "sess-2"
        assert tab.tab_creations == 2


class _FakeBatchRpc:
    """Thread-safe fake CDP RPC simulating dispatch, transient errors, stalls, and Flash halts."""

    def __init__(
        self,
        *,
        transient_once_for: set[str] | None = None,
        stall_once_for: set[str] | None = None,
        downgrade_flash_for: set[str] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._tab_seq = 0
        self.active_tabs: dict[str, str] = {}
        self.max_simultaneous_tabs = 0
        self.stop_clicked_urls: list[str] = []
        self.transient_once_for = set(transient_once_for or ())
        self.stall_once_for = set(stall_once_for or ())
        self.downgrade_flash_for = set(downgrade_flash_for or ())
        self._tab_state: dict[str, dict[str, Any]] = {}
        self._thread_jobs: dict[str, str] = {}
        self._attempts: dict[str, int] = {}

    def call(
        self, method: str, params: Mapping[str, Any], timeout_sec: float = 30.0
    ) -> dict[str, Any]:
        _ = timeout_sec
        with self._lock:
            if method == "open_background_tab":
                self._tab_seq += 1
                tid = f"tab-{self._tab_seq}"
                url = str(params.get("url") or "about:blank")
                self.active_tabs[tid] = url
                self.max_simultaneous_tabs = max(self.max_simultaneous_tabs, len(self.active_tabs))
                self._tab_state[f"sess-{self._tab_seq}"] = {
                    "tid": tid,
                    "url": url,
                    "submitted_job": None,
                    "polls": 0,
                }
                return {"targetId": tid}

            if method == "close_tab":
                tid = str(params["targetId"])
                self.active_tabs.pop(tid, None)
                return {"closed": True}

            if method == "cdp_send":
                cm = str(params["method"])
                cp = params.get("params") or {}
                sid = str(params.get("sessionId") or "")
                if cm == "Target.attachToTarget":
                    tid = str(cp["targetId"])
                    for s, info in self._tab_state.items():
                        if info["tid"] == tid:
                            return {"sessionId": s}
                    return {"sessionId": "sess-1"}
                if cm == "Page.navigate":
                    url = str(cp["url"])
                    if sid in self._tab_state:
                        self._tab_state[sid]["url"] = url
                    return {"frameId": "f1"}
                if cm == "Runtime.evaluate":
                    return {"result": {"value": self._eval(sid, str(cp.get("expression") or ""))}}
        return {"ok": True}

    def _eval(self, sid: str, expr: str) -> Any:
        info = self._tab_state[sid]
        cur_url = info["url"]

        if expr.strip() == "String(location.href || '')":
            return cur_url

        if "readyState === 'complete'" in expr:
            tier = "Neon"
            return {"ready": True, "url": cur_url, "textTail": "", "activeTier": tier}

        if "deep_research_menu_item_missing" in expr:
            return {"ok": True, "method": "direct_btn"}

        if "submit_not_registered" in expr:
            # Extract job marker from embedded JSON prompt
            job_id = "J-UNKNOWN"
            for cand in ("J-1", "J-2", "J-3", "J-4", "J-5"):
                if cand in expr:
                    job_id = cand
                    break
            self._attempts[job_id] = self._attempts.get(job_id, 0) + 1
            attempt = self._attempts[job_id]
            t_url = f"https://gemini.google.com/u/0/app/thr_{job_id.replace('-', '')}_{attempt:06d}"
            info["url"] = t_url
            info["submitted_job"] = job_id
            self._thread_jobs[t_url] = job_id
            return {"ok": True, "urCount": 1, "href": t_url, "clicked": True}

        if "/stop|спиране|^стоп$/i" in expr:
            self.stop_clicked_urls.append(cur_url)
            return True

        if "querySelectorAll('model-response, button').length" in expr:
            return 5

        if "allowClickStart" in expr or "startLabels" in expr:
            job_id = info.get("submitted_job") or self._thread_jobs.get(cur_url, "J-1")
            if job_id in self.downgrade_flash_for:
                return {
                    "url": cur_url,
                    "activeTier": "Flash",
                    "wallText": "",
                    "stopVisible": False,
                    "startBtnVisible": False,
                    "clickedStart": False,
                    "progressVisible": False,
                    "hasImmersive": False,
                    "textLen": 0,
                    "thinkingLen": 0,
                    "websitesCount": 0,
                    "lastMrHead": "",
                    "markdown": "",
                    "citations": [],
                }
            if job_id in self.transient_once_for:
                self.transient_once_for.remove(job_id)
                return {
                    "url": cur_url,
                    "activeTier": "Neon",
                    "wallText": "",
                    "stopVisible": False,
                    "startBtnVisible": False,
                    "clickedStart": False,
                    "progressVisible": False,
                    "hasImmersive": False,
                    "textLen": 0,
                    "thinkingLen": 0,
                    "websitesCount": 0,
                    "lastMrHead": "I seem to be encountering an error. Can I try something else?",
                    "markdown": "",
                    "citations": [],
                }

            # Phase-1 start click
            is_allow_start = "true" in expr.split("(")[-1].split(",")[0]
            if info.get("submitted_job") is not None and is_allow_start:
                return {
                    "url": cur_url,
                    "activeTier": "Neon",
                    "wallText": "",
                    "stopVisible": True,
                    "startBtnVisible": True,
                    "clickedStart": True,
                    "progressVisible": True,
                    "hasImmersive": False,
                    "textLen": 0,
                    "thinkingLen": 0,
                    "websitesCount": 0,
                    "lastMrHead": "Starting research...",
                    "markdown": "",
                    "citations": [],
                }

            # Harvest path
            if job_id in self.stall_once_for and cur_url.endswith("_000001"):
                return {
                    "url": cur_url,
                    "activeTier": "Neon",
                    "wallText": "",
                    "stopVisible": True,
                    "startBtnVisible": False,
                    "clickedStart": False,
                    "progressVisible": True,
                    "hasImmersive": False,
                    "textLen": 0,
                    "thinkingLen": 0,
                    "websitesCount": 12,
                    "lastMrHead": "Researching 12 websites",
                    "markdown": "",
                    "citations": [],
                }

            md_body = f"## Report for {job_id}\n\n" + ("Detailed empirical B2B market data. " * 120)
            return {
                "url": cur_url,
                "activeTier": "Neon",
                "wallText": "",
                "stopVisible": False,
                "startBtnVisible": False,
                "clickedStart": False,
                "progressVisible": False,
                "hasImmersive": True,
                "hasOpenReportBtn": False,
                "isPlanResponse": False,
                "textLen": len(md_body),
                "thinkingLen": 0,
                "websitesCount": 120,
                "lastMrHead": "I've completed your research.",
                "markdown": md_body,
                "citations": [{"title": f"Src {job_id}", "url": f"https://example.com/{job_id}"}],
            }

        return {"ok": True}


def test_batch_runner_decouples_tabs_applies_aimd_and_stops_stalled_jobs(tmp_path: Path) -> None:
    fake_rpc = _FakeBatchRpc(transient_once_for={"J-2"}, stall_once_for={"J-3"})
    stall_detector = ProgressStallDetector(researching_stall_s=0.05, max_age_s=30.0)
    aimd = AimdInflightController(
        initial_inflight=4,
        min_inflight=2,
        max_inflight=6,
        increase_after_successes=2,
        transient_cooldown_s=0.01,
    )
    runner = DeepResearchBatchRunner(
        rpc_factory=lambda: fake_rpc,
        max_concurrent_tabs=2,
        aimd=aimd,
        stall_detector=stall_detector,
        poll_interval_s=0.01,
    )
    jobs = [
        DeepResearchJob(
            job_id=f"J-{i}",
            title=f"Service {i}",
            prompt=f"Prompt for J-{i}",
            output_path=tmp_path / f"report_{i}.md",
        )
        for i in range(1, 5)
    ]
    summary = runner.run_batch(
        jobs,
        manifest_path=tmp_path / "manifest.json",
        sweep_interval_s=0.06,
        pause_between_dispatches_s=0.0,
    )
    assert summary["halted_reason"] is None
    assert summary["completed_count"] == 4
    assert fake_rpc.max_simultaneous_tabs <= 2
    assert summary["aimd"]["transient_errors"] == 1
    assert any("thr_J3_000001" in u for u in fake_rpc.stop_clicked_urls)
    for i in range(1, 5):
        content = (tmp_path / f"report_{i}.md").read_text(encoding="utf-8")
        assert f"Report for J-{i}" in content


def test_batch_runner_halts_immediately_on_flash_downgrade(tmp_path: Path) -> None:
    fake_rpc = _FakeBatchRpc(downgrade_flash_for={"J-1"})
    runner = DeepResearchBatchRunner(
        rpc_factory=lambda: fake_rpc,
        max_concurrent_tabs=2,
        poll_interval_s=0.01,
    )
    jobs = [
        DeepResearchJob(
            job_id="J-1",
            title="Service 1",
            prompt="Prompt J-1",
            output_path=tmp_path / "r1.md",
        )
    ]
    summary = runner.run_batch(
        jobs,
        manifest_path=tmp_path / "manifest.json",
        sweep_interval_s=0.01,
        pause_between_dispatches_s=0.0,
    )
    assert summary["completed_count"] == 0
    assert str(summary["halted_reason"]).startswith("MODEL_DOWNGRADED:")


def test_cli_deep_research_budget_check(tmp_path: Path) -> None:
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("x" * 5200, encoding="utf-8")
    out = io.StringIO()
    rc = cli.main(["deep-research", "budget-check", "--prompt-file", str(prompt_file)], stdout=out)
    assert rc == 0
    payload = json.loads(out.getvalue().strip())
    assert payload["command"] == "deep-research"
    assert payload["action"] == "budget-check"
    assert payload["char_count"] == 5200
    assert payload["exceeds_budget"] is True
    assert time.monotonic() > 0


class _CapturedSessionIdRpc:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.navigated_urls: list[str] = []
        self.observer_installed = False

    def call(
        self, method: str, params: Mapping[str, Any], timeout_sec: float = 30.0
    ) -> dict[str, Any]:
        _ = timeout_sec
        if method == "open_background_tab":
            self.url = str(params.get("url") or "about:blank")
            return {"targetId": "tab-cap"}
        if method == "close_tab":
            return {"closed": True}
        if method == "cdp_send":
            cm = str(params["method"])
            cp = params.get("params") or {}
            if cm == "Target.attachToTarget":
                return {"sessionId": "sess-cap"}
            if cm == "Page.addScriptToEvaluateOnNewDocument":
                self.observer_installed = "__pg_thread_id" in str(cp.get("source") or "")
                return {"identifier": "1"}
            if cm == "Page.navigate":
                self.url = str(cp["url"])
                self.navigated_urls.append(self.url)
                return {"frameId": "f1"}
            if cm == "Runtime.evaluate":
                expr = str(cp.get("expression") or "")
                if "readyState === 'complete'" in expr:
                    return {
                        "result": {
                            "value": {
                                "ready": True,
                                "url": self.url,
                                "textTail": "",
                                "activeTier": "Neon",
                            }
                        }
                    }
                if "deep_research_menu_item_missing" in expr:
                    return {"result": {"value": {"ok": True, "chipActive": True}}}
                if "submit_not_registered" in expr:
                    return {
                        "result": {
                            "value": {"ok": True, "urCount": 1, "href": self.url, "clicked": True}
                        }
                    }
                if "allowClickStart" in expr or "startLabels" in expr:
                    is_thread = self.url.endswith("/178914060c777478")
                    if not is_thread:
                        return {
                            "result": {
                                "value": {
                                    "url": self.url,
                                    "capturedThreadId": "178914060c777478",
                                    "activeTier": "Neon",
                                    "wallText": "",
                                    "stopVisible": False,
                                    "startBtnVisible": False,
                                    "clickedStart": False,
                                    "progressVisible": False,
                                    "hasImmersive": False,
                                    "textLen": 0,
                                    "thinkingLen": 0,
                                    "websitesCount": 0,
                                    "lastMrLen": 0,
                                    "lastMrHead": "",
                                    "markdown": "",
                                    "citations": [],
                                }
                            }
                        }
                    return {
                        "result": {
                            "value": {
                                "url": self.url,
                                "capturedThreadId": "178914060c777478",
                                "activeTier": "Neon",
                                "wallText": "",
                                "stopVisible": True,
                                "startBtnVisible": True,
                                "clickedStart": True,
                                "progressVisible": True,
                                "hasImmersive": False,
                                "textLen": 0,
                                "thinkingLen": 0,
                                "websitesCount": 0,
                                "lastMrLen": 40,
                                "lastMrHead": "Here's a research plan",
                                "markdown": "",
                                "citations": [],
                            }
                        }
                    }
        return {"ok": True}


def test_dispatch_single_captures_process_session_thread_id_and_recovers(tmp_path: Path) -> None:
    rpc = _CapturedSessionIdRpc()
    manifest_path = tmp_path / "manifest.json"
    manifest_lock = threading.Lock()
    runner = DeepResearchBatchRunner(rpc_factory=lambda: rpc, poll_interval_s=0.01)
    job = DeepResearchJob(
        job_id="CAP-1",
        title="Capture Test",
        prompt="Test prompt",
        output_path=tmp_path / "cap.md",
    )
    res = runner.dispatch_single(
        job,
        reload_after_s=0.02,
        timeout_phase1_s=2.0,
        manifest_path=manifest_path,
        manifest_lock=manifest_lock,
    )
    assert rpc.observer_installed is True
    assert res["status"] == "DISPATCHED"
    assert res["thread_url"] == "https://gemini.google.com/u/0/app/178914060c777478"
    assert "https://gemini.google.com/u/0/app/178914060c777478" in rpc.navigated_urls
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved["jobs"]["CAP-1"]["thread_url"] == (
        "https://gemini.google.com/u/0/app/178914060c777478"
    )

