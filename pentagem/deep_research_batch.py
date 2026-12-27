"""High-throughput Zero-TCP Gemini Deep Research batch engine (3x-5x speedup)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pentagem.adapters_cdp import (
    CDP_PIPE_NAME,
    CdpError,
    CdpRpcClientPort,
    Win32CdpPipeClient,
    _background_cdp_tab,
    _eval_cdp_js,
)

GEMINI_APP_URL = "https://gemini.google.com/u/0/app"
_THREAD_ID_RE = re.compile(r"^https://gemini\.google\.com/u/\d+/app/([a-zA-Z0-9_-]{8,})")
_WEBSITES_COUNT_RE = re.compile(
    r"(\d+)\s+(?:websites?|sites?|уебсайт[аи]?|сайт[аи]?|източниц[иа]?)",
    re.IGNORECASE,
)

_AUTH_URL_MARKERS = (
    "accounts.google.com",
    "/servicelogin",
    "/v3/signin",
    "/signin/identifier",
)
_AUTH_TEXT_MARKERS = (
    "sign in to continue",
    "sign in to gemini",
    "sign in to your google account",
    "sign in with google",
    "you need to sign in",
    "please sign in",
    "session expired",
    "verify it's you",
    "verify it\u2019s you",
    "влезте, за да продължите",
    "влезте в профила си",
)
_QUOTA_TEXT_MARKERS = (
    "limit reached",
    "you've reached your limit",
    "you\u2019ve reached your limit",
    "you have reached your limit",
    "daily limit reached",
    "quota exceeded",
    "out of quota",
    "deep research limit",
    "usage limit reached",
    "достигнахте лимита",
    "изчерпахте лимита",
    "достигнахте дневния си лимит",
)
_DOWNGRADE_TEXT_MARKERS = (
    "switched to flash",
    "using flash instead",
    "downgraded to flash",
    "continuing with flash",
    "responses will use flash",
    "fell back to flash",
    "pro limit reached, using flash",
    "ultra limit reached, using flash",
)
_TRANSIENT_TEXT_MARKERS = (
    "i seem to be encountering an error",
    "i'm having a hard time fulfilling your request",
    "i encountered an error doing what you asked",
    "can i try something else for you",
    "can i help you with something else instead",
    "something went wrong",
    "нещо се обърка",
    "възникна грешка",
)
_WRITING_STAGE_MARKERS = (
    "пишете своя доклад",
    "създаване на вашия отчет",
    "създаване на визуални",
    "creating your report",
    "writing your report",
)
_RESEARCHING_STAGE_MARKERS = (
    "researching ",
    "проучване на ",
    "generating a research plan",
    "генериране на план",
    "starting research",
)


class StopBatchError(RuntimeError):
    """Raised on AUTH_REQUIRED, QUOTA_COOLDOWN, or MODEL_DOWNGRADED to halt cleanly."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TransientGeminiError(RuntimeError):
    """Raised when Gemini UI emits a transient error response so caller can retry cleanly."""


@dataclass(frozen=True)
class DeepResearchJob:
    """Single Deep Research execution unit."""

    job_id: str
    title: str
    prompt: str
    output_path: Path
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PromptBudgetReport:
    """Assessment of Deep Research prompt length against the 2.2k-2.8k char sweet spot."""

    char_count: int
    recommended_min: int
    recommended_max: int
    exceeds_budget: bool
    under_budget: bool
    recommendation: str
    estimated_quota_multiplier: int


@dataclass(frozen=True)
class StallVerdict:
    """Progress-based stall decision for an active server-side Deep Research thread."""

    stalled: bool
    reason: str
    phase: str
    seconds_since_progress: float
    age_s: float


def extract_thread_id(url: str) -> str | None:
    """Return the Gemini conversation thread ID from `/u/<slot>/app/<id>`, or None."""
    m = _THREAD_ID_RE.match((url or "").strip())
    return m.group(1) if m else None


def is_thread_url(url: str) -> bool:
    """Return True when `url` points to a concrete Gemini conversation thread."""
    return extract_thread_id(url) is not None


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".dr_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def assess_prompt_budget(
    prompt: str,
    *,
    min_chars: int = 2200,
    max_chars: int = 2800,
) -> PromptBudgetReport:
    """Check whether a Deep Research prompt fits the 2,200-2,800 char sweet spot."""
    n = len((prompt or "").strip())
    exceeds = n > max_chars
    under = n < min_chars
    if exceeds:
        rec = (
            f"Prompt is {n} chars (>{max_chars}). Consider splitting into 2 focused 4-axis "
            "parts via split_prompt_two_parts() for ~2x faster generation (note: uses 2x quota)."
        )
    elif under:
        rec = (
            f"Prompt is {n} chars (<{min_chars}). Compact prompts run fast; add 3-4 concrete "
            "axes if deeper market/benchmark coverage is needed."
        )
    else:
        rec = f"Prompt is {n} chars, within optimal {min_chars}-{max_chars} char budget."
    return PromptBudgetReport(
        char_count=n,
        recommended_min=min_chars,
        recommended_max=max_chars,
        exceeds_budget=exceeds,
        under_budget=under,
        recommendation=rec,
        estimated_quota_multiplier=1,
    )


def split_prompt_two_parts(
    title: str,
    context_anchor: str,
    part_a_axes: Sequence[str],
    part_b_axes: Sequence[str],
    *,
    language_instruction: str = (
        "Проведи доказателствено базирано Deep Research проучване на български език "
        "(запазвайки точните английски термини, брандове и URL източници)."
    ),
) -> tuple[str, str]:
    """Build two focused ~4-axis prompts sharing a compact context anchor (opt-in 2x quota)."""
    anchor = context_anchor.strip()

    def _render(part_label: str, axes: Sequence[str]) -> str:
        lines = [
            language_instruction.strip(),
            "",
            f"=== ТЕМА ({part_label}): {title.strip()} ===",
            anchor,
            "",
            "=== ФОКУСИРАНИ ОСИ ЗА АНАЛИЗ (без общи клишета, с реални данни 2025-2026) ===",
        ]
        for idx, ax in enumerate(axes, start=1):
            lines.append(f"{idx}. {ax.strip()}")
        return "\n".join(lines).strip()

    return (
        _render("Част A — Пазар, Конкуренти, ICP и Цена", part_a_axes),
        _render("Част B — SOP, Канали, Възражения, Право и 90-дневен План", part_b_axes),
    )


_TRAILING_SOURCES_RE = re.compile(
    r"\n---\s*\n+##\s+(?:Извлечени източници и цитати|Sources|Citations)\b.*$",
    flags=re.DOTALL | re.IGNORECASE,
)


def _strip_report_chrome(md: str) -> str:
    text = (md or "").strip()
    if text.startswith("# ") and "\n---\n" in text[:1200]:
        _, _, rest = text.partition("\n---\n")
        text = rest.strip()
    text = _TRAILING_SOURCES_RE.sub("", text).strip()
    return text


def merge_split_reports(
    title: str,
    part_a_md: str,
    part_b_md: str,
    part_a_citations: Sequence[Mapping[str, str]] = (),
    part_b_citations: Sequence[Mapping[str, str]] = (),
    *,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Deterministically merge Part A + Part B reports and deduplicate external citations."""
    clean_a = _strip_report_chrome(part_a_md)
    clean_b = _strip_report_chrome(part_b_md)

    dedup_citations: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for item in (*part_a_citations, *part_b_citations):
        url = str(item.get("url") or "").strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        raw_title = str(item.get("title") or url).strip()
        dedup_citations.append({"title": raw_title, "url": url})

    lines: list[str] = [f"# Deep Research: {title.strip()}", ""]
    if metadata:
        for k, v in metadata.items():
            lines.append(f"- **{k}:** `{v}`")
    lines.append(f"- **Цитирани уникални външни източници:** `{len(dedup_citations)}`")
    lines.extend(["", "---", ""])
    if clean_a:
        lines.extend(["## Част A: Пазар, Конкуренти, ICP и Ценообразуване", "", clean_a, ""])
    if clean_b:
        lines.extend(
            ["## Част B: Оперативна Доставка, Канали, Право и 90-дневен План", "", clean_b, ""]
        )

    if dedup_citations:
        lines.extend(["---", "", "## Обединени източници и цитати", ""])
        for idx, c in enumerate(dedup_citations, start=1):
            lines.append(f"{idx}. [{c['title']}]({c['url']})")

    return "\n".join(lines).strip() + "\n"


class AimdInflightController:
    """AIMD controller separating browser tab concurrency from server-side inflight slots."""

    def __init__(
        self,
        *,
        initial_inflight: int = 4,
        min_inflight: int = 2,
        max_inflight: int = 6,
        increase_after_successes: int = 3,
        transient_cooldown_s: float = 20.0,
    ) -> None:
        if min_inflight < 1:
            raise ValueError("min_inflight must be >= 1")
        if max_inflight < min_inflight:
            raise ValueError("max_inflight must be >= min_inflight")
        self._min = min_inflight
        self._max = max_inflight
        self._current = max(min_inflight, min(max_inflight, initial_inflight))
        self._increase_after = max(1, increase_after_successes)
        self._cooldown_s = max(0.0, transient_cooldown_s)
        self._lock = threading.Lock()
        self._success_streak = 0
        self._transient_errors = 0
        self._scale_ups = 0
        self._scale_downs = 0

    @property
    def current_inflight(self) -> int:
        with self._lock:
            return self._current

    def record_success(self) -> int:
        """Record a clean server dispatch; step up +1 every `increase_after_successes`."""
        with self._lock:
            self._success_streak += 1
            if self._success_streak >= self._increase_after:
                self._success_streak = 0
                if self._current < self._max:
                    self._current += 1
                    self._scale_ups += 1
            return self._current

    def record_transient_error(self) -> float:
        """Multiplicatively halve server inflight limit on TransientGeminiError."""
        with self._lock:
            self._transient_errors += 1
            self._success_streak = 0
            nxt = max(self._min, self._current // 2)
            if nxt < self._current:
                self._current = nxt
                self._scale_downs += 1
            return self._cooldown_s

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "current_inflight": self._current,
                "min_inflight": self._min,
                "max_inflight": self._max,
                "success_streak": self._success_streak,
                "transient_errors": self._transient_errors,
                "scale_ups": self._scale_ups,
                "scale_downs": self._scale_downs,
            }


@dataclass
class _StallRecord:
    started_ts: float
    last_progress_ts: float
    fingerprint: tuple[Any, ...]


class ProgressStallDetector:
    """Phase-aware progress detector avoiding false kills when `.thinking-panel` is collapsed."""

    def __init__(
        self,
        *,
        idle_stall_s: float = 900.0,
        starting_stall_s: float = 1200.0,
        researching_stall_s: float = 1500.0,
        writing_stall_s: float = 2400.0,
        max_age_s: float = 4800.0,
    ) -> None:
        self._thresholds = {
            "idle": idle_stall_s,
            "starting": starting_stall_s,
            "researching": researching_stall_s,
            "writing": writing_stall_s,
        }
        self._max_age_s = max_age_s
        self._records: dict[str, _StallRecord] = {}
        self._lock = threading.Lock()

    @staticmethod
    def classify_phase(snapshot: Mapping[str, Any]) -> str:
        """Classify active Deep Research phase from DOM/manifest telemetry."""
        stop_visible = bool(snapshot.get("stopVisible", snapshot.get("stop_visible", False)))
        start_visible = bool(
            snapshot.get("startBtnVisible", snapshot.get("start_btn_visible", False))
        )
        report_len = int(snapshot.get("textLen", snapshot.get("report_len", 0)) or 0)
        websites_count = int(snapshot.get("websitesCount", snapshot.get("websites_count", 0)) or 0)
        stage_text = str(
            snapshot.get("lastMrHead", snapshot.get("stage", "")) or ""
        ).lower()

        if not stop_visible and report_len < 2500 and not start_visible:
            return "idle"
        if report_len >= 2500 or any(m in stage_text for m in _WRITING_STAGE_MARKERS):
            return "writing"
        if stop_visible and websites_count == 0 and not any(
            m in stage_text for m in _RESEARCHING_STAGE_MARKERS
        ):
            return "starting"
        return "researching"

    @staticmethod
    def _fingerprint(phase: str, snapshot: Mapping[str, Any]) -> tuple[Any, ...]:
        websites_count = int(snapshot.get("websitesCount", snapshot.get("websites_count", 0)) or 0)
        thinking_len = int(snapshot.get("thinkingLen", snapshot.get("thinking_len", 0)) or 0)
        report_len = int(snapshot.get("textLen", snapshot.get("report_len", 0)) or 0)
        stop_visible = bool(snapshot.get("stopVisible", snapshot.get("stop_visible", False)))
        stage_raw = str(snapshot.get("lastMrHead", snapshot.get("stage", "")) or "")
        stage_key = re.sub(r"\s+", " ", stage_raw).strip().lower()[:120]
        return (phase, websites_count, thinking_len, report_len, stop_visible, stage_key)

    def evaluate(
        self,
        job_id: str,
        snapshot: Mapping[str, Any],
        *,
        now_ts: float | None = None,
        started_ts_override: float | None = None,
    ) -> StallVerdict:
        now = time.monotonic() if now_ts is None else now_ts
        phase = self.classify_phase(snapshot)
        fp = self._fingerprint(phase, snapshot)

        with self._lock:
            rec = self._records.get(job_id)
            if rec is None:
                start_ts = started_ts_override if started_ts_override is not None else now
                rec = _StallRecord(started_ts=start_ts, last_progress_ts=now, fingerprint=fp)
                self._records[job_id] = rec
            elif fp != rec.fingerprint:
                rec.fingerprint = fp
                rec.last_progress_ts = now

            age_s = max(0.0, now - rec.started_ts)
            since_progress = max(0.0, now - rec.last_progress_ts)

        if age_s >= self._max_age_s:
            return StallVerdict(
                stalled=True,
                reason=f"max_age_exceeded:{int(age_s)}s",
                phase=phase,
                seconds_since_progress=since_progress,
                age_s=age_s,
            )

        threshold = self._thresholds.get(phase, self._thresholds["researching"])
        if since_progress >= threshold:
            return StallVerdict(
                stalled=True,
                reason=f"phase_stall_{phase}:{int(since_progress)}s",
                phase=phase,
                seconds_since_progress=since_progress,
                age_s=age_s,
            )

        return StallVerdict(
            stalled=False,
            reason="progressing",
            phase=phase,
            seconds_since_progress=since_progress,
            age_s=age_s,
        )

    def clear(self, job_id: str) -> None:
        with self._lock:
            self._records.pop(job_id, None)


def check_walls(url: str, ui_tail_text: str, active_tier: str | None) -> None:
    """Fail closed on Google auth wall, Flash/Hydrogen downgrade, or daily quota wall."""
    low_url = (url or "").lower()
    low_text = (ui_tail_text or "").lower()
    low_tier = (active_tier or "").lower()

    if any(m in low_url for m in _AUTH_URL_MARKERS) or any(
        m in low_text for m in _AUTH_TEXT_MARKERS
    ):
        raise StopBatchError(
            "AUTH_REQUIRED",
            f"Google authentication required in clean Chrome profile (url={url!r}). "
            "Run `pentagem-cli auth chrome` and sign in.",
        )

    if "flash" in low_tier or "hydrogen" in low_tier or any(
        m in low_text for m in _DOWNGRADE_TEXT_MARKERS
    ):
        raise StopBatchError(
            "MODEL_DOWNGRADED",
            f"Gemini downgraded to low-tier model (activeTier={active_tier!r}). "
            "Quarantine engaged.",
        )

    if any(m in low_text for m in _QUOTA_TEXT_MARKERS):
        raise StopBatchError(
            "QUOTA_COOLDOWN",
            "Gemini Deep Research / Pro daily usage limit or cooldown wall reached.",
        )


def _check_transient_error(state: Mapping[str, Any], label: str) -> None:
    low_head = str(state.get("lastMrHead") or "").lower()
    if (
        not state.get("stopVisible")
        and not state.get("startBtnVisible")
        and int(state.get("textLen") or 0) < 2500
        and any(m in low_head for m in _TRANSIENT_TEXT_MARKERS)
    ):
        raise TransientGeminiError(
            f"{label} hit transient Gemini UI error: {state.get('lastMrHead')!r}"
        )


_READY_JS_BOX = """(() => {
    const box = document.querySelector(
        'div[role="textbox"][aria-label*="Enter a prompt" i], '
        + 'div[role="textbox"][aria-label*="Въведете" i], '
        + 'rich-textarea .ql-editor[contenteditable="true"], '
        + 'div[role="textbox"][contenteditable="true"]'
    );
    const tierBtn = document.querySelector(
        'button[data-test-id="bard-mode-menu-button"], button[data-testid="bard-mode-menu-button"]'
    );
    const text = document.body ? (document.body.innerText || document.body.textContent || '') : '';
    return {
        ready: Boolean(box) && Boolean(tierBtn) && document.readyState === 'complete',
        url: String(location.href || ''),
        textTail: text.slice(-2500),
        activeTier: tierBtn ? (tierBtn.innerText || tierBtn.textContent || '').trim() : null
    };
})()"""

_READY_JS_THREAD = """(() => {
    const box = document.querySelector(
        'div[role="textbox"][aria-label*="Enter a prompt" i], '
        + 'div[role="textbox"][aria-label*="Въведете" i], '
        + 'rich-textarea .ql-editor[contenteditable="true"], '
        + 'div[role="textbox"][contenteditable="true"]'
    );
    const tierBtn = document.querySelector(
        'button[data-test-id="bard-mode-menu-button"], button[data-testid="bard-mode-menu-button"]'
    );
    const hasContent = Boolean(
        document.querySelector(
            'model-response, deep-research-immersive-panel, deep-research-report'
        )
    );
    const text = document.body ? (document.body.innerText || document.body.textContent || '') : '';
    return {
        ready: (hasContent || (Boolean(box) && Boolean(tierBtn)))
            && document.readyState === 'complete',
        url: String(location.href || ''),
        textTail: text.slice(-2500),
        activeTier: tierBtn ? (tierBtn.innerText || tierBtn.textContent || '').trim() : null
    };
})()"""

_SELECT_DEEP_RESEARCH_JS = """(async () => {
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();

    const hasActiveChip = () => {
        const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
        return btns.find((b) => {
            const a = norm(b.getAttribute('aria-label'));
            const t = norm(b.innerText || b.textContent);
            return (
                a.includes('deselect deep research')
                || (a.includes('deep research') && (
                    a.includes('deselect') || a.includes('remove')
                    || b.getAttribute('aria-pressed') === 'true'
                ))
                || (a.includes('дълбоко проучване') && (
                    a.includes('премах') || b.getAttribute('aria-pressed') === 'true'
                ))
                || (t === 'deep research' && b.closest(
                    'toolbox-drawer, .toolbox-drawer, .input-area, rich-textarea, form'
                ))
            );
        }) || null;
    };

    if (hasActiveChip()) {
        return {ok: true, alreadySelected: true};
    }

    const directBtn = Array.from(document.querySelectorAll(
        'input-area-v2 button, input-area-v2 [role="button"], '
        + 'toolbox-drawer button, .toolbox-drawer button, .input-area-container button'
    )).find((b) => {
        const a = norm(b.getAttribute('aria-label'));
        const t = norm(b.innerText || b.textContent);
        return !b.disabled && (
            t === 'deep research' || t === 'дълбоко проучване'
            || a === 'deep research' || a === 'дълбоко проучване'
        );
    });
    if (directBtn) {
        directBtn.click();
        await sleep(400);
        if (hasActiveChip()) return {ok: true, method: 'direct_btn'};
    }

    const menuSelectors = [
        'button[aria-label="Upload & tools"]',
        'button[aria-label*="tools" i]',
        'button[mattooltip*="tools" i]',
        'button[aria-label*="инструмент" i]',
        'button[aria-label*="Add files" i]',
        'toolbox-drawer button'
    ];
    let menuBtn = null;
    for (const sel of menuSelectors) {
        const found = Array.from(document.querySelectorAll(sel)).find((b) => !b.disabled);
        if (found) { menuBtn = found; break; }
    }
    if (!menuBtn) {
        return {ok: false, reason: 'tools_menu_button_missing'};
    }

    menuBtn.click();
    await sleep(350);

    const findMenuCandidate = (targets) => {
        const items = Array.from(document.querySelectorAll(
            'gem-menu-item, [role="menuitem"], [role="menuitemcheckbox"], '
            + '[role="menuitemradio"], .mat-mdc-menu-item, mat-list-item, button'
        ));
        for (const el of items) {
            const a = norm(el.getAttribute('aria-label'));
            const t = norm(el.innerText || el.textContent);
            for (const tgt of targets) {
                if (a === tgt || t === tgt || t.startsWith(tgt)) {
                    return el;
                }
            }
        }
        return null;
    };

    const drTargets = ['deep research', 'дълбоко проучване'];
    let itemEl = findMenuCandidate(drTargets);
    if (!itemEl) {
        const subEl = findMenuCandidate(['more tools', 'още инструменти']);
        if (subEl) {
            subEl.click();
            await sleep(350);
        }
        for (let i = 0; i < 20; i++) {
            itemEl = findMenuCandidate(drTargets);
            if (itemEl) break;
            await sleep(150);
        }
    }
    if (!itemEl) {
        const visibleItems = Array.from(document.querySelectorAll(
            'gem-menu-item, [role="menuitem"], [role="menuitemcheckbox"], .mat-mdc-menu-item'
        )).map(
            (e) => (e.innerText || e.textContent || e.getAttribute('aria-label') || '').trim()
        ).filter(Boolean);
        return {ok: false, reason: 'deep_research_menu_item_missing', visibleItems};
    }
    itemEl.click();
    for (let i = 0; i < 20; i++) {
        if (hasActiveChip()) return {ok: true, chipActive: true};
        await sleep(150);
    }
    return {ok: true, chipActive: false, clickedItem: (itemEl.innerText || '').trim()};
})()"""


def _build_submit_js(prompt: str) -> str:
    return f"""(async () => {{
        const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
        const box = document.querySelector(
            'div[role="textbox"][aria-label*="Enter a prompt" i], '
            + 'div[role="textbox"][aria-label*="Въведете" i], '
            + 'rich-textarea .ql-editor[contenteditable="true"], '
            + 'div[role="textbox"][contenteditable="true"]'
        );
        if (!box) return {{ok: false, reason: 'prompt_box_missing'}};
        const promptText = {json.dumps(prompt)};
        box.focus();
        await sleep(150);
        let inserted = false;
        try {{
            document.execCommand('selectAll', false, null);
            inserted = Boolean(document.execCommand('insertText', false, promptText));
        }} catch (_e) {{
            inserted = false;
        }}
        if (!inserted || ((box.innerText || box.textContent || '').trim().length < 50)) {{
            box.textContent = promptText;
        }}
        box.dispatchEvent(new Event('input', {{bubbles: true}}));
        box.dispatchEvent(new Event('change', {{bubbles: true}}));
        await sleep(300);

        const sendSel = (
            'button[aria-label*="Send" i], '
            + 'button[aria-label*="Изпращане" i], '
            + 'button[mattooltip*="Send" i], '
            + 'button.send-button'
        );
        let clicked = false;
        for (let i = 0; i < 30; i++) {{
            const btn = Array.from(document.querySelectorAll(sendSel)).find(
                (b) => !b.disabled && b.getAttribute('aria-hidden') !== 'true'
            );
            if (btn) {{
                btn.click();
                clicked = true;
                break;
            }}
            await sleep(150);
        }}
        if (!clicked) {{
            box.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}}));
        }}
        for (let i = 0; i < 30; i++) {{
            const urCount = document.querySelectorAll('user-query, model-response').length;
            const curHref = String(location.href || '');
            const remLen = (box.innerText || box.textContent || '').trim().length;
            if (
                urCount > 0
                || /\\/app\\/[a-zA-Z0-9_-]{{8,}}/.test(curHref)
                || (clicked && remLen === 0)
            ) {{
                return {{ok: true, urCount, href: curHref, clicked}};
            }}
            await sleep(250);
        }}
        return {{
            ok: false,
            reason: 'submit_not_registered',
            clicked,
            boxLen: (box.innerText || '').trim().length,
            href: String(location.href || '')
        }};
    }})()"""


_POLL_JS = """((allowClickStart, canExtractFinal) => {
        const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
        const isVisible = (el) => {
            if (!el) return false;
            const st = getComputedStyle(el);
            return st && st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
        };

        const stopBtn = Array.from(document.querySelectorAll('button')).find((b) => {
            const a = norm(b.getAttribute('aria-label'));
            const t = norm(b.innerText || b.textContent);
            return !b.disabled && b.getAttribute('aria-hidden') !== 'true' && isVisible(b) && (
                a.includes('stop') || t === 'stop' || a.includes('спиране') || t === 'стоп'
            );
        });
        const stopVisible = Boolean(stopBtn);

        const startLabels = [
            'start research',
            'започвам проучването',
            'започни проучването',
            'стартирай проучването',
            'начало на проучването'
        ];
        const startBtn = Array.from(document.querySelectorAll('button')).find((b) => {
            const a = norm(b.getAttribute('aria-label'));
            const t = norm(b.innerText || b.textContent);
            if (b.disabled || !isVisible(b)) return false;
            if (t.includes('without deep research') || t.includes('без дълбоко')) return false;
            return startLabels.some((lbl) => t === lbl || a === lbl || a.includes(lbl));
        });

        let clickedStart = false;
        if (allowClickStart && startBtn) {
            startBtn.click();
            clickedStart = true;
        }

        const tierBtn = document.querySelector(
            'button[data-test-id="bard-mode-menu-button"], '
            + 'button[data-testid="bard-mode-menu-button"]'
        );
        const activeTier = tierBtn ? (tierBtn.innerText || tierBtn.textContent || '').trim() : null;

        const mrAll = Array.from(document.querySelectorAll('model-response'));
        const lastMr = mrAll.length ? mrAll[mrAll.length - 1] : null;
        const lastMrText = lastMr ? (lastMr.innerText || lastMr.textContent || '').trim() : '';
        const alerts = Array.from(document.querySelectorAll(
            '[role="alert"], [role="dialog"], mat-dialog-container, '
            + 'snack-bar-container, simple-snack-bar'
        )).map((e) => (e.innerText || e.textContent || '').trim()).join(' ');
        const isDonePhrase = Boolean(
            lastMrText.includes("I've completed your research")
            || lastMrText.includes('completed your research')
            || lastMrText.includes('Завърших проучването')
        );
        const busyThinking = Boolean(
            !isDonePhrase
            && document.querySelector('thinking-dots-animation, [aria-busy="true"]')
            && (
                lastMrText.includes('Генериране на план')
                || lastMrText.includes('Generating a research plan')
                || lastMrText.includes('Starting research')
                || lastMrText.includes('Researching ')
                || lastMrText.includes('Проучване на ')
                || lastMrText.includes('Създаване на вашия отчет')
                || lastMrText.includes('Creating your report')
            )
        );

        const progressEl = document.querySelector(
            'mat-progress-bar, .deep-research-progress, '
            + '[class*="research-progress" i], [class*="thinking" i] mat-spinner'
        );
        const progressVisible = Boolean(
            progressEl && isVisible(progressEl) && !isDonePhrase
        ) || busyThinking;

        const thinkingEls = Array.from(document.querySelectorAll(
            'deep-research-immersive-panel .thinking-panel, .thinking-panel'
        ));
        let thinkingLen = 0;
        let thinkingText = '';
        for (const tEl of thinkingEls) {
            const rawT = (tEl.innerText || tEl.textContent || '').trim();
            if (rawT.length > thinkingLen) {
                thinkingLen = rawT.length;
                thinkingText = rawT;
            }
        }

        const immersivePanels = Array.from(document.querySelectorAll(
            'deep-research-immersive-panel, immersive-editor, deep-research-report'
        ));
        let immersiveReportRoot = null;
        let reportLen = 0;
        for (const panel of immersivePanels) {
            const cands = [];
            const isRep = panel.tagName.toLowerCase() === 'deep-research-report';
            if (isRep && !panel.querySelector('.thinking-panel')) {
                cands.push(panel);
            }
            cands.push(...Array.from(panel.querySelectorAll(
                'deep-research-report, response-container, message-content, .markdown-main-panel'
            )));
            for (const c of cands) {
                if (c.closest('.thinking-panel') || c.querySelector('.thinking-panel')) continue;
                const l = ((c.innerText || c.textContent) || '').trim().length;
                if (l > reportLen) {
                    reportLen = l;
                    immersiveReportRoot = c;
                }
            }
        }
        let reportRoot = immersiveReportRoot;
        const hasImmersive = Boolean(immersiveReportRoot && reportLen >= 1500);
        if (!reportRoot && lastMr) {
            const mc = lastMr.querySelector('.markdown-main-panel, message-content');
            const isClean = (
                mc && !mc.closest('.thinking-panel') && !mc.querySelector('.thinking-panel')
            );
            const cand = isClean ? mc : null;
            if (cand) {
                reportLen = ((cand.innerText || cand.textContent) || '').trim().length;
                reportRoot = cand;
            }
        }

        const openReportBtn = Array.from(
            document.querySelectorAll('model-response button')
        ).find((b) => {
            const t = norm(b.innerText || b.textContent);
            const a = norm(b.getAttribute('aria-label'));
            return isVisible(b) && (
                t === 'open' || t === 'отвори'
                || a.includes('open report') || a.includes('отваряне на отчета')
            );
        });

        const htmlToMd = (root) => {
            if (!root) return '';
            const walk = (node) => {
                if (node.nodeType === 3) return node.nodeValue || '';
                if (node.nodeType !== 1) return '';
                const tag = node.tagName.toLowerCase();
                if (tag === 'style' || tag === 'script' || tag === 'button') return '';
                const inner = () => Array.from(node.childNodes).map(walk).join('');
                if (tag === 'h1') return '\\n# ' + inner().trim() + '\\n\\n';
                if (tag === 'h2') return '\\n## ' + inner().trim() + '\\n\\n';
                if (tag === 'h3') return '\\n### ' + inner().trim() + '\\n\\n';
                if (tag === 'h4') return '\\n#### ' + inner().trim() + '\\n\\n';
                if (tag === 'p') return inner().trim() + '\\n\\n';
                if (tag === 'br') return '\\n';
                if (tag === 'strong' || tag === 'b') {
                    const txt = inner().trim();
                    return txt ? '**' + txt + '**' : '';
                }
                if (tag === 'em' || tag === 'i') {
                    const txt = inner().trim();
                    return txt ? '*' + txt + '*' : '';
                }
                if (tag === 'code') {
                    const parentTag = node.parentElement
                        ? node.parentElement.tagName.toLowerCase() : '';
                    if (parentTag === 'pre') return inner();
                    return '`' + inner().trim() + '`';
                }
                if (tag === 'pre') return '\\n```\\n' + inner().trim() + '\\n```\\n\\n';
                if (tag === 'blockquote') {
                    return '\\n> ' + inner().trim().replace(/\\n/g, '\\n> ') + '\\n\\n';
                }
                if (tag === 'a') {
                    const href = node.getAttribute('href') || '';
                    const txt = inner().trim() || href;
                    return href && href.startsWith('http') ? `[${txt}](${href})` : txt;
                }
                if (tag === 'li') return '- ' + inner().trim().replace(/\\n+/g, ' ') + '\\n';
                if (tag === 'ul' || tag === 'ol') return '\\n' + inner() + '\\n';
                if (tag === 'table') {
                    const rows = Array.from(node.querySelectorAll('tr'));
                    if (!rows.length) return inner();
                    let md = '\\n';
                    rows.forEach((tr, rIdx) => {
                        const cells = Array.from(tr.querySelectorAll('th, td')).map((td) => {
                            const raw = td.innerText || td.textContent || '';
                            return raw.replace(/\\s+/g, ' ').trim().replace(/\\|/g, '/');
                        });
                        if (!cells.length) return;
                        md += '| ' + cells.join(' | ') + ' |\\n';
                        if (rIdx === 0) md += '| ' + cells.map(() => '---').join(' | ') + ' |\\n';
                    });
                    return md + '\\n';
                }
                return inner();
            };
            const rawMd = walk(root).replace(/\\n{3,}/g, '\\n\\n').trim();
            if (rawMd.length >= (root.innerText || '').trim().length * 0.5) return rawMd;
            return (root.innerText || root.textContent || '').trim();
        };

        const citations = [];
        const seenHref = new Set();
        const citeScopes = [...immersivePanels, reportRoot, lastMr].filter(Boolean);
        for (const citeScope of citeScopes) {
            for (const a of Array.from(citeScope.querySelectorAll('a[href^="http"]'))) {
                const href = a.getAttribute('href') || '';
                if (!href || seenHref.has(href) || href.includes('gemini.google.com')) continue;
                seenHref.add(href);
                const rawTitle = (a.innerText || a.textContent || href)
                    .replace(/\\s+/g, ' ')
                    .replace(/\\s*Opens in a new window\\s*$/i, '')
                    .trim();
                citations.push({title: (rawTitle || href).slice(0, 160), url: href});
            }
        }

        let websitesCount = citations.length;
        const countMatches = (lastMrText + ' ' + thinkingText).match(
            /(\\d+)\\s+(?:websites?|sites?|уебсайт[аи]?|сайт[аи]?|източниц[иа]?)/gi
        ) || [];
        for (const m of countMatches) {
            const num = parseInt(m, 10);
            if (!Number.isNaN(num) && num > websitesCount) websitesCount = num;
        }

        const isPlanResponse = Boolean(
            lastMrText.includes('Съставих план за проучване')
            || lastMrText.includes("Here's a research plan")
            || lastMrText.includes('I can research')
        ) && !hasImmersive && Boolean(startBtn);

        const markdown = canExtractFinal ? htmlToMd(reportRoot) : '';
        return {
            url: String(location.href || ''),
            capturedThreadId: String(window.__pg_thread_id || ''),
            activeTier,
            wallText: (alerts + ' ' + lastMrText.slice(0, 1200)).trim(),
            stopVisible,
            startBtnVisible: Boolean(startBtn),
            clickedStart,
            progressVisible,
            busyThinking,
            hasImmersive,
            hasOpenReportBtn: Boolean(openReportBtn),
            isPlanResponse,
            textLen: reportLen,
            thinkingLen,
            websitesCount,
            mrCount: mrAll.length,
            lastMrLen: lastMrText.length,
            lastMrHead: lastMrText.slice(0, 260),
            markdown,
            citations
        };
    })"""


_PROCESS_SESSION_OBSERVER_JS = """(() => {
    if (window.__pgSessionObserverInstalled) return;
    window.__pgSessionObserverInstalled = true;
    window.__pg_thread_id = window.__pg_thread_id || '';
    const extractThreadId = (text) => {
        if (!text || window.__pg_thread_id) return;
        const direct = text.match(/c_([0-9a-f]{16})/);
        if (direct) {
            window.__pg_thread_id = direct[1];
            return;
        }
        const b64List = text.match(/[A-Za-z0-9+\\/_-]{20,}={0,2}/g) || [];
        for (const rawTok of b64List) {
            try {
                const norm = rawTok.replace(/-/g, '+').replace(/_/g, '/');
                const decoded = atob(norm);
                const m = decoded.match(/c_([0-9a-f]{16})/);
                if (m) {
                    window.__pg_thread_id = m[1];
                    return;
                }
            } catch (_e) {}
        }
    };
    const origOpen = XMLHttpRequest.prototype.open;
    const origSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function(_m, u) {
        this.__pgUrl = String(u || '');
        return origOpen.apply(this, arguments);
    };
    XMLHttpRequest.prototype.send = function() {
        if ((this.__pgUrl || '').includes('processSession')) {
            const scan = () => {
                try {
                    if (!this.responseType || this.responseType === 'text') {
                        extractThreadId(String(this.responseText || ''));
                    }
                } catch (_e) {}
            };
            this.addEventListener('progress', scan);
            this.addEventListener('loadend', scan);
        }
        return origSend.apply(this, arguments);
    };
})();"""


def _poll_state(
    rpc: CdpRpcClientPort,
    sid: str,
    *,
    allow_click_start: bool,
    can_extract: bool,
) -> dict[str, Any] | None:
    expr = (
        f"{_POLL_JS}({'true' if allow_click_start else 'false'}, "
        f"{'true' if can_extract else 'false'})"
    )
    st = _eval_cdp_js(rpc, sid, expr, timeout_sec=30.0)
    return st if isinstance(st, dict) else None


def _reload_tab(rpc: CdpRpcClientPort, sid: str) -> None:
    try:
        rpc.call(
            "cdp_send",
            {"method": "Page.reload", "params": {"ignoreCache": False}, "sessionId": sid},
            timeout_sec=20.0,
        )
    except Exception:
        _eval_cdp_js(rpc, sid, "location.reload(); true", timeout_sec=15.0)
    time.sleep(4.0)


def _wait_gemini_ready(
    rpc: CdpRpcClientPort,
    sid: str,
    *,
    require_box: bool = True,
    expected_thread_id: str | None = None,
    deadline_s: float = 60.0,
) -> str | None:
    expr = _READY_JS_BOX if require_box else _READY_JS_THREAD
    ready_deadline = time.monotonic() + deadline_s
    while True:
        st = _eval_cdp_js(rpc, sid, expr, timeout_sec=20.0)
        if isinstance(st, dict):
            cur_url = str(st.get("url") or "")
            check_walls(cur_url, str(st.get("textTail") or ""), st.get("activeTier"))
            url_ok = True if not expected_thread_id else (expected_thread_id in cur_url)
            if st.get("ready") and url_ok:
                return st.get("activeTier")
        if time.monotonic() >= ready_deadline:
            raise RuntimeError(
                f"Gemini App did not become ready in {int(deadline_s)}s "
                f"(expected_thread_id={expected_thread_id!r})"
            )
        time.sleep(0.35)


class PersistentHarvesterTab:
    """Single reusable background CDP tab with SPA stale-DOM reset & auto-recreation."""

    def __init__(self, rpc: CdpRpcClientPort) -> None:
        self._rpc = rpc
        self._target_id: str | None = None
        self._session_id: str | None = None
        self._navigations = 0
        self._tab_creations = 0

    @property
    def target_id(self) -> str | None:
        return self._target_id

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def tab_creations(self) -> int:
        return self._tab_creations

    def _open_tab(self) -> str:
        opened = self._rpc.call("open_background_tab", {"url": "about:blank"})
        target_id = str(opened["targetId"])
        attached = self._rpc.call(
            "cdp_send",
            {"method": "Target.attachToTarget", "params": {"targetId": target_id, "flatten": True}},
        )
        session_id = str(attached["sessionId"])
        for method, params in (
            ("Page.enable", {}),
            ("Runtime.enable", {}),
            ("Page.setWebLifecycleState", {"state": "active"}),
            ("Emulation.setFocusEmulationEnabled", {"enabled": True}),
        ):
            try:
                self._rpc.call(
                    "cdp_send",
                    {"method": method, "params": params, "sessionId": session_id},
                )
            except Exception:
                pass
        self._target_id = target_id
        self._session_id = session_id
        self._navigations = 0
        self._tab_creations += 1
        return session_id

    def ensure_tab(self) -> str:
        if self._session_id is not None:
            return self._session_id
        return self._open_tab()

    def navigate_to_thread(
        self,
        thread_url: str,
        *,
        ready_timeout_s: float = 45.0,
        require_box: bool = False,
    ) -> tuple[str, str | None]:
        """Navigate the persistent tab to `thread_url`, guarding against Angular SPA DOM bleed."""
        expected_id = extract_thread_id(thread_url)
        for attempt in range(2):
            sid = self.ensure_tab()
            try:
                if self._navigations > 0:
                    self._rpc.call(
                        "cdp_send",
                        {
                            "method": "Page.navigate",
                            "params": {"url": "about:blank"},
                            "sessionId": sid,
                        },
                        timeout_sec=15.0,
                    )
                    blank_deadline = time.monotonic() + 2.0
                    while time.monotonic() < blank_deadline:
                        href = _eval_cdp_js(
                            self._rpc, sid, "String(location.href || '')", timeout_sec=5.0
                        )
                        if str(href or "").startswith("about:blank"):
                            break
                        time.sleep(0.05)

                self._rpc.call(
                    "cdp_send",
                    {"method": "Page.navigate", "params": {"url": thread_url}, "sessionId": sid},
                    timeout_sec=25.0,
                )
                self._navigations += 1
                active_tier = _wait_gemini_ready(
                    self._rpc,
                    sid,
                    require_box=require_box,
                    expected_thread_id=expected_id,
                    deadline_s=ready_timeout_s,
                )
                return sid, active_tier
            except CdpError:
                self.close()
                if attempt == 1:
                    raise
        raise RuntimeError("Unreachable PersistentHarvesterTab navigation retry")

    def close(self) -> None:
        if self._target_id is not None:
            try:
                self._rpc.call("close_tab", {"targetId": self._target_id})
            except Exception:
                pass
        self._target_id = None
        self._session_id = None

    def __enter__(self) -> PersistentHarvesterTab:
        self.ensure_tab()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def stop_thread(
    rpc: CdpRpcClientPort,
    thread_url: str | None,
    *,
    harvester_tab: PersistentHarvesterTab | None = None,
) -> bool:
    """Click 'Stop response' on a thread before dropping/requeuing so zero zombie jobs remain."""
    if not thread_url or not is_thread_url(thread_url):
        return False

    stop_js = """(() => {
        const b = Array.from(document.querySelectorAll('button')).find((x) => {
            if (x.disabled || x.getAttribute('aria-hidden') === 'true') return false;
            const lbl = (x.getAttribute('aria-label') || '') + ' ' + (x.innerText || '');
            return /stop|спиране|^стоп$/i.test(lbl.trim());
        });
        if (b) { b.click(); return true; }
        return false;
    })()"""

    try:
        if harvester_tab is not None:
            sid, _ = harvester_tab.navigate_to_thread(thread_url, ready_timeout_s=30.0)
            for _ in range(8):
                cnt = _eval_cdp_js(
                    rpc,
                    sid,
                    "document.querySelectorAll('model-response, button').length",
                    timeout_sec=8.0,
                )
                if cnt and int(cnt) > 2:
                    break
                time.sleep(0.5)
            clicked = bool(_eval_cdp_js(rpc, sid, stop_js, timeout_sec=8.0))
            if clicked:
                time.sleep(1.0)
            return clicked

        with _background_cdp_tab(rpc, str(thread_url)) as (_tid, sid):
            _wait_gemini_ready(
                rpc,
                sid,
                require_box=False,
                expected_thread_id=extract_thread_id(thread_url),
                deadline_s=30.0,
            )
            clicked = bool(_eval_cdp_js(rpc, sid, stop_js, timeout_sec=8.0))
            if clicked:
                time.sleep(1.0)
            return clicked
    except Exception:
        return False


def format_report_markdown(
    job: DeepResearchJob,
    state: Mapping[str, Any],
    *,
    fallback_tier: str | None,
    elapsed_s: float,
) -> dict[str, Any]:
    """Format harvested report markdown + citations and write atomically to `job.output_path`."""
    md = str(state.get("markdown") or "").strip()
    citations = list(state.get("citations") or [])
    final_tier = str(state.get("activeTier") or fallback_tier or "Neon")
    thread_url = str(state.get("url") or GEMINI_APP_URL)

    header = [
        f"# Deep Research: {job.job_id} — {job.title}",
        "",
        f"- **Дата (UTC):** `{datetime.now(UTC).isoformat()}`",
        f"- **Модел (Verified Non-Flash):** `{final_tier}`",
        f"- **Gemini Thread URL:** {thread_url}",
        f"- **Цитирани външни източници:** `{len(citations)}`",
        "- **Маргинален API/Cloud разход:** `$0` (PentaGem Zero-TCP CDP)",
        "",
        "---",
        "",
        md,
    ]
    if citations:
        header.extend(["", "---", "", "## Извлечени източници и цитати", ""])
        for idx, c in enumerate(citations, start=1):
            header.append(f"{idx}. [{c.get('title', 'Източник')}]({c.get('url', '')})")

    full_doc = "\n".join(header).strip() + "\n"
    _atomic_write_text(job.output_path, full_doc)
    return {
        "status": "COMPLETED",
        "job_id": job.job_id,
        "file_path": str(job.output_path),
        "thread_url": thread_url,
        "model_badge": final_tier,
        "char_count": len(full_doc),
        "report_len": int(state.get("textLen") or len(md)),
        "source_count": len(citations),
        "citations": citations,
        "elapsed_s": round(elapsed_s, 2),
    }


def _load_manifest(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"updated_at": datetime.now(UTC).isoformat(), "jobs": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("jobs"), dict):
            return data
    except Exception:
        pass
    return {"updated_at": datetime.now(UTC).isoformat(), "jobs": {}}


def _update_manifest(
    path: Path, lock: threading.Lock, job_id: str, patch: Mapping[str, Any]
) -> None:
    with lock:
        data = _load_manifest(path)
        jobs = data.setdefault("jobs", {})
        cur = dict(jobs.get(job_id) or {})
        cur.update(patch)
        jobs[job_id] = cur
        data["updated_at"] = datetime.now(UTC).isoformat()
        _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


class DeepResearchBatchRunner:
    """High-throughput Deep Research runner with tab-vs-inflight decoupling, AIMD & Tab Reuse."""

    def __init__(
        self,
        rpc_factory: Callable[[], CdpRpcClientPort] | None = None,
        *,
        max_concurrent_tabs: int = 3,
        aimd: AimdInflightController | None = None,
        stall_detector: ProgressStallDetector | None = None,
        poll_interval_s: float = 1.5,
    ) -> None:
        self._rpc_factory = rpc_factory or (
            lambda: Win32CdpPipeClient(pipe_name=CDP_PIPE_NAME, max_attempts=12, auto_start=True)
        )
        self.max_concurrent_tabs = max(1, max_concurrent_tabs)
        self._tab_semaphore = threading.Semaphore(self.max_concurrent_tabs)
        self.aimd = aimd or AimdInflightController()
        self.stall_detector = stall_detector or ProgressStallDetector()
        self._poll_interval_s = max(0.01, poll_interval_s)

    def _open_rpc(self) -> CdpRpcClientPort:
        return self._rpc_factory()

    @staticmethod
    def _close_rpc(rpc: CdpRpcClientPort) -> None:
        close_fn = getattr(rpc, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def dispatch_single(
        self,
        job: DeepResearchJob,
        *,
        pause_on_plan: bool = False,
        resume_url: str | None = None,
        timeout_phase1_s: float = 300.0,
        reload_after_s: float = 75.0,
        manifest_path: Path | None = None,
        manifest_lock: threading.Lock | None = None,
    ) -> dict[str, Any]:
        """Open a bounded background tab, submit prompt, wait for plan/Start, and close tab."""
        t_start = time.monotonic()
        target_url = resume_url if (resume_url and is_thread_url(resume_url)) else GEMINI_APP_URL
        is_resumed = target_url != GEMINI_APP_URL

        with self._tab_semaphore:
            rpc = self._open_rpc()
            try:
                initial_url = target_url if is_resumed else "about:blank"
                with _background_cdp_tab(rpc, initial_url) as (_tid, sid):
                    if not is_resumed:
                        try:
                            rpc.call(
                                "cdp_send",
                                {
                                    "method": "Page.addScriptToEvaluateOnNewDocument",
                                    "params": {"source": _PROCESS_SESSION_OBSERVER_JS},
                                    "sessionId": sid,
                                },
                                timeout_sec=10.0,
                            )
                        except Exception:
                            pass
                        rpc.call(
                            "cdp_send",
                            {
                                "method": "Page.navigate",
                                "params": {"url": target_url},
                                "sessionId": sid,
                            },
                            timeout_sec=25.0,
                        )
                    active_tier = _wait_gemini_ready(
                        rpc,
                        sid,
                        require_box=not is_resumed,
                        expected_thread_id=extract_thread_id(target_url) if is_resumed else None,
                        deadline_s=60.0,
                    )
                    if not is_resumed:
                        sel_res = _eval_cdp_js(rpc, sid, _SELECT_DEEP_RESEARCH_JS, timeout_sec=30.0)
                        if not isinstance(sel_res, dict) or not sel_res.get("ok"):
                            raise RuntimeError(f"Failed selecting Deep Research tool: {sel_res!r}")
                        sent = _eval_cdp_js(
                            rpc, sid, _build_submit_js(job.prompt), timeout_sec=35.0
                        )
                        if not isinstance(sent, dict) or not sent.get("ok"):
                            time.sleep(min(1.0, self._poll_interval_s))
                            sent = _eval_cdp_js(
                                rpc, sid, _build_submit_js(job.prompt), timeout_sec=35.0
                            )
                        if not isinstance(sent, dict) or not sent.get("ok"):
                            raise RuntimeError(f"Failed submitting prompt: {sent!r}")

                    deadline = time.monotonic() + timeout_phase1_s
                    last_reload_at = time.monotonic()
                    reload_count = 0
                    saved_url = is_resumed

                    while True:
                        now_mono = time.monotonic()
                        if now_mono >= deadline:
                            raise TimeoutError(
                                f"{job.job_id} Phase-1 timed out after {timeout_phase1_s}s"
                            )

                        state = _poll_state(
                            rpc,
                            sid,
                            allow_click_start=not pause_on_plan,
                            can_extract=False,
                        )
                        if state is None:
                            time.sleep(self._poll_interval_s)
                            continue

                        cur_url = str(state.get("url") or target_url)
                        captured_id = str(state.get("capturedThreadId") or "").strip()
                        if (
                            not is_thread_url(cur_url)
                            and re.fullmatch(r"[0-9a-f]{16}", captured_id)
                        ):
                            effective_url = f"https://gemini.google.com/u/0/app/{captured_id}"
                        else:
                            effective_url = cur_url

                        if not saved_url and is_thread_url(effective_url):
                            saved_url = True
                            if manifest_path is not None and manifest_lock is not None:
                                _update_manifest(
                                    manifest_path,
                                    manifest_lock,
                                    job.job_id,
                                    {"thread_url": effective_url},
                                )

                        check_walls(
                            effective_url,
                            str(state.get("wallText") or ""),
                            state.get("activeTier") or active_tier,
                        )
                        _check_transient_error(state, job.job_id)

                        if pause_on_plan and state.get("startBtnVisible"):
                            badge = str(state.get("activeTier") or active_tier or "Neon")
                            return {
                                "status": "PLAN_READY",
                                "job_id": job.job_id,
                                "thread_url": effective_url,
                                "model_badge": badge,
                                "phase1_elapsed_s": round(time.monotonic() - t_start, 2),
                                "reload_count": reload_count,
                                "stage": str(state.get("lastMrHead") or "")[:180],
                            }

                        if state.get("clickedStart"):
                            phase1_s = round(time.monotonic() - t_start, 2)
                            time.sleep(min(4.0, max(0.05, self._poll_interval_s * 2)))
                            after = (
                                _poll_state(rpc, sid, allow_click_start=False, can_extract=False)
                                or state
                            )
                            after_url = str(after.get("url") or effective_url)
                            if not is_thread_url(after_url) and is_thread_url(effective_url):
                                after_url = effective_url
                            check_walls(
                                after_url,
                                str(after.get("wallText") or ""),
                                after.get("activeTier") or active_tier,
                            )
                            return {
                                "status": "DISPATCHED",
                                "job_id": job.job_id,
                                "thread_url": after_url,
                                "model_badge": str(
                                    after.get("activeTier") or active_tier or "Neon"
                                ),
                                "research_started_at": datetime.now(UTC).isoformat(),
                                "phase1_elapsed_s": phase1_s,
                                "reload_count": reload_count,
                                "stage": str(after.get("lastMrHead") or "")[:180],
                            }

                        report_len = int(state.get("textLen") or 0)
                        if (
                            (
                                state.get("hasImmersive")
                                or state.get("stopVisible")
                                or state.get("progressVisible")
                                or report_len >= 2500
                            )
                            and not state.get("startBtnVisible")
                            and (state.get("hasImmersive") or report_len >= 2500 or is_resumed)
                        ):
                            badge = str(state.get("activeTier") or active_tier or "Neon")
                            return {
                                "status": "DISPATCHED",
                                "job_id": job.job_id,
                                "thread_url": effective_url,
                                "model_badge": badge,
                                "research_started_at": datetime.now(UTC).isoformat(),
                                "phase1_elapsed_s": round(time.monotonic() - t_start, 2),
                                "reload_count": reload_count,
                                "stage": str(state.get("lastMrHead") or "")[:180],
                            }

                        p1_interval = reload_after_s if state.get("stopVisible") else min(
                            35.0, reload_after_s
                        )
                        stream_dropped_idle = (
                            not is_thread_url(cur_url)
                            and is_thread_url(effective_url)
                            and not state.get("stopVisible")
                            and int(state.get("lastMrLen") or 0) == 0
                            and (now_mono - t_start) >= min(15.0, reload_after_s)
                        )
                        if (
                            not is_thread_url(cur_url)
                            and is_thread_url(effective_url)
                            and not state.get("startBtnVisible")
                            and (stream_dropped_idle or (now_mono - last_reload_at) >= p1_interval)
                        ):
                            rpc.call(
                                "cdp_send",
                                {
                                    "method": "Page.navigate",
                                    "params": {"url": effective_url},
                                    "sessionId": sid,
                                },
                                timeout_sec=25.0,
                            )
                            _wait_gemini_ready(
                                rpc,
                                sid,
                                require_box=False,
                                expected_thread_id=extract_thread_id(effective_url),
                                deadline_s=30.0,
                            )
                            reload_count += 1
                            last_reload_at = time.monotonic()
                            continue

                        if (
                            is_thread_url(cur_url)
                            and (now_mono - last_reload_at) >= p1_interval
                            and not state.get("startBtnVisible")
                        ):
                            _reload_tab(rpc, sid)
                            reload_count += 1
                            last_reload_at = time.monotonic()
                            continue

                        time.sleep(self._poll_interval_s)
            finally:
                self._close_rpc(rpc)

    def harvest_session(
        self,
        rpc: CdpRpcClientPort,
        sid: str,
        job: DeepResearchJob,
        *,
        thread_url: str,
        active_tier: str | None = None,
        write_output: bool = True,
    ) -> dict[str, Any]:
        """Inspect and optionally extract a completed Deep Research report from `sid`."""
        t_start = time.monotonic()
        state: dict[str, Any] | None = None
        hydrate_deadline = time.monotonic() + min(15.0, max(0.2, self._poll_interval_s * 10))
        while True:
            state = _poll_state(rpc, sid, allow_click_start=False, can_extract=False)
            if isinstance(state, dict):
                rlen = int(state.get("textLen") or 0)
                if (
                    rlen >= 2500
                    or state.get("startBtnVisible")
                    or state.get("stopVisible")
                    or state.get("hasOpenReportBtn")
                ):
                    break
            if time.monotonic() >= hydrate_deadline:
                break
            time.sleep(min(1.5, self._poll_interval_s))

        state = _poll_state(rpc, sid, allow_click_start=True, can_extract=True)
        if state is None:
            return {
                "status": "IN_PROGRESS",
                "job_id": job.job_id,
                "thread_url": thread_url,
                "phase": "unknown",
                "stage": "poll_none",
            }

        cur_url = str(state.get("url") or thread_url)
        expected_id = extract_thread_id(thread_url)
        if expected_id and extract_thread_id(cur_url) and expected_id != extract_thread_id(cur_url):
            raise RuntimeError(
                f"Stale DOM guard tripped: expected {expected_id}, got {cur_url!r}"
            )

        check_walls(
            cur_url,
            str(state.get("wallText") or ""),
            state.get("activeTier") or active_tier,
        )
        _check_transient_error(state, job.job_id)

        if state.get("clickedStart"):
            time.sleep(min(3.0, self._poll_interval_s * 2))
            return {
                "status": "DISPATCHED",
                "job_id": job.job_id,
                "thread_url": cur_url,
                "research_started_at": datetime.now(UTC).isoformat(),
                "stage": "Start research clicked during harvest",
            }

        if (
            not state.get("hasImmersive")
            and state.get("hasOpenReportBtn")
            and not state.get("progressVisible")
            and not state.get("stopVisible")
        ):
            _eval_cdp_js(
                rpc,
                sid,
                """(() => {
                    const btns = Array.from(document.querySelectorAll('model-response button'));
                    const b = btns.find((x) => {
                        const t = (x.innerText || '').trim().toLowerCase();
                        const a = (x.getAttribute('aria-label') || '').toLowerCase();
                        return t === 'open' || t === 'отвори'
                            || a.includes('open report') || a.includes('отваряне на отчета');
                    });
                    if (b) b.click();
                    return Boolean(b);
                })()""",
                timeout_sec=10.0,
            )
            time.sleep(min(2.0, self._poll_interval_s * 2))
            state = _poll_state(rpc, sid, allow_click_start=False, can_extract=True) or state

        report_len = int(state.get("textLen") or 0)
        ready_for_done = (
            not state.get("stopVisible")
            and not state.get("startBtnVisible")
            and not state.get("progressVisible")
            and not state.get("isPlanResponse")
            and (state.get("hasImmersive") or report_len >= 6000)
        )
        md = str(state.get("markdown") or "").strip()
        if ready_for_done and len(md) >= 2500:
            time.sleep(min(2.0, self._poll_interval_s * 2))
            state2 = _poll_state(rpc, sid, allow_click_start=False, can_extract=True) or state
            md2 = str(state2.get("markdown") or "").strip()
            if (
                not state2.get("stopVisible")
                and not state2.get("progressVisible")
                and len(md2) >= 2500
                and abs(len(md2) - len(md)) <= 50
            ):
                if write_output:
                    return format_report_markdown(
                        job,
                        state2,
                        fallback_tier=active_tier,
                        elapsed_s=time.monotonic() - t_start,
                    )
                citations = list(state2.get("citations") or [])
                return {
                    "status": "COMPLETED",
                    "job_id": job.job_id,
                    "thread_url": cur_url,
                    "model_badge": str(state2.get("activeTier") or active_tier or "Neon"),
                    "report_len": int(state2.get("textLen") or len(md2)),
                    "char_count": len(md2),
                    "source_count": len(citations),
                    "elapsed_s": round(time.monotonic() - t_start, 2),
                }

        phase = self.stall_detector.classify_phase(state)
        return {
            "status": "IN_PROGRESS",
            "job_id": job.job_id,
            "thread_url": cur_url,
            "phase": phase,
            "report_len": report_len,
            "thinking_len": int(state.get("thinkingLen") or 0),
            "websites_count": int(state.get("websitesCount") or 0),
            "stop_visible": bool(state.get("stopVisible")),
            "stage": str(state.get("lastMrHead") or "").replace("\n", " ")[:180],
            "elapsed_s": round(time.monotonic() - t_start, 2),
            "last_checked_at": datetime.now(UTC).isoformat(),
        }

    def harvest_sweep(
        self,
        items: Sequence[tuple[DeepResearchJob, str]],
        *,
        reuse_tab: bool = True,
        write_output: bool = True,
    ) -> dict[str, Any]:
        """Harvest a batch of `(job, thread_url)` pairs via 1 persistent tab or cold tabs."""
        t0 = time.monotonic()
        results: list[dict[str, Any]] = []
        tab_creations = 0
        rpc = self._open_rpc()
        try:
            if reuse_tab:
                with PersistentHarvesterTab(rpc) as harvester:
                    for job, url in items:
                        try:
                            sid, tier = harvester.navigate_to_thread(url, ready_timeout_s=45.0)
                            res = self.harvest_session(
                                rpc,
                                sid,
                                job,
                                thread_url=url,
                                active_tier=tier,
                                write_output=write_output,
                            )
                        except StopBatchError:
                            raise
                        except Exception as exc:
                            res = {
                                "status": "ERROR",
                                "job_id": job.job_id,
                                "thread_url": url,
                                "error": str(exc),
                            }
                        results.append(res)
                    tab_creations = harvester.tab_creations
            else:
                for job, url in items:
                    try:
                        with _background_cdp_tab(rpc, url) as (_tid, sid):
                            tab_creations += 1
                            tier = _wait_gemini_ready(
                                rpc,
                                sid,
                                require_box=False,
                                expected_thread_id=extract_thread_id(url),
                                deadline_s=45.0,
                            )
                            res = self.harvest_session(
                                rpc,
                                sid,
                                job,
                                thread_url=url,
                                active_tier=tier,
                                write_output=write_output,
                            )
                    except StopBatchError:
                        raise
                    except Exception as exc:
                        res = {
                            "status": "ERROR",
                            "job_id": job.job_id,
                            "thread_url": url,
                            "error": str(exc),
                        }
                    results.append(res)
        finally:
            self._close_rpc(rpc)

        return {
            "reuse_tab": reuse_tab,
            "total_elapsed_s": round(time.monotonic() - t0, 2),
            "tab_creations": tab_creations,
            "results": results,
        }

    def run_batch(
        self,
        jobs: Sequence[DeepResearchJob],
        *,
        manifest_path: Path,
        force: bool = False,
        sweep_interval_s: float = 90.0,
        max_retries: int = 2,
        timeout_phase1_s: float = 300.0,
        pause_between_dispatches_s: float = 1.0,
    ) -> dict[str, Any]:
        """Run a full resumable batch with AIMD server inflight & persistent tab sweeps."""
        manifest_lock = threading.Lock()
        manifest = _load_manifest(manifest_path)

        pending_queue: list[DeepResearchJob] = []
        inflight: dict[str, DeepResearchJob] = {}
        retries: dict[str, int] = {}
        completed = 0
        halt_reason: str | None = None

        for job in jobs:
            entry = manifest["jobs"].get(job.job_id, {})
            if (
                not force
                and job.output_path.is_file()
                and job.output_path.stat().st_size >= 2500
                and entry.get("status") == "COMPLETED"
            ):
                continue
            t_url = entry.get("thread_url")
            if not force and t_url and is_thread_url(str(t_url)) and entry.get("status") != "ERROR":
                inflight[job.job_id] = job
            else:
                pending_queue.append(job)

        def _do_sweep() -> None:
            nonlocal completed, halt_reason
            if not inflight:
                return
            manifest_now = _load_manifest(manifest_path)
            sweep_pairs: list[tuple[DeepResearchJob, str]] = []
            for jid, job in list(inflight.items()):
                t_url = manifest_now["jobs"].get(jid, {}).get("thread_url")
                if not t_url or not is_thread_url(str(t_url)):
                    inflight.pop(jid, None)
                    pending_queue.append(job)
                else:
                    sweep_pairs.append((job, str(t_url)))
            if not sweep_pairs:
                return

            rpc = self._open_rpc()
            try:
                with PersistentHarvesterTab(rpc) as harvester:
                    for job, t_url in sweep_pairs:
                        try:
                            sid, tier = harvester.navigate_to_thread(t_url, ready_timeout_s=45.0)
                            res = self.harvest_session(
                                rpc, sid, job, thread_url=t_url, active_tier=tier, write_output=True
                            )
                        except StopBatchError as exc:
                            halt_reason = f"{exc.code}: {exc}"
                            _update_manifest(
                                manifest_path,
                                manifest_lock,
                                job.job_id,
                                {"status": exc.code, "error": str(exc)},
                            )
                            return
                        except TransientGeminiError as exc:
                            inflight.pop(job.job_id, None)
                            self.stall_detector.clear(job.job_id)
                            stop_thread(rpc, t_url, harvester_tab=harvester)
                            cooldown = self.aimd.record_transient_error()
                            tries = retries.get(job.job_id, 0)
                            if tries < max_retries:
                                retries[job.job_id] = tries + 1
                                _update_manifest(
                                    manifest_path,
                                    manifest_lock,
                                    job.job_id,
                                    {"status": "ERROR", "thread_url": None, "error": str(exc)},
                                )
                                pending_queue.append(job)
                            else:
                                _update_manifest(
                                    manifest_path,
                                    manifest_lock,
                                    job.job_id,
                                    {"status": "FAILED", "thread_url": None, "error": str(exc)},
                                )
                            if cooldown > 0:
                                time.sleep(cooldown)
                            continue
                        except Exception as exc:
                            _update_manifest(
                                manifest_path,
                                manifest_lock,
                                job.job_id,
                                {"status": "IN_PROGRESS", "last_error": str(exc)},
                            )
                            continue

                        if res["status"] == "COMPLETED":
                            res["completed_at"] = datetime.now(UTC).isoformat()
                            _update_manifest(manifest_path, manifest_lock, job.job_id, res)
                            inflight.pop(job.job_id, None)
                            self.stall_detector.clear(job.job_id)
                            completed += 1
                            continue

                        _update_manifest(manifest_path, manifest_lock, job.job_id, res)
                        if res.get("status") == "DISPATCHED":
                            self.stall_detector.clear(job.job_id)
                            continue

                        verdict = self.stall_detector.evaluate(job.job_id, res)
                        if verdict.stalled:
                            inflight.pop(job.job_id, None)
                            self.stall_detector.clear(job.job_id)
                            stop_thread(rpc, t_url, harvester_tab=harvester)
                            tries = retries.get(job.job_id, 0)
                            if tries < max_retries:
                                retries[job.job_id] = tries + 1
                                _update_manifest(
                                    manifest_path,
                                    manifest_lock,
                                    job.job_id,
                                    {
                                        "status": "ERROR",
                                        "failed_thread_url": t_url,
                                        "thread_url": None,
                                        "error": (
                                            f"Stall ({verdict.reason}); "
                                            f"retry {tries + 1}/{max_retries}"
                                        ),
                                    },
                                )
                                pending_queue.append(job)
                            else:
                                _update_manifest(
                                    manifest_path,
                                    manifest_lock,
                                    job.job_id,
                                    {
                                        "status": "FAILED",
                                        "failed_thread_url": t_url,
                                        "thread_url": None,
                                        "error": f"Stall ({verdict.reason}) exhausted",
                                    },
                                )
            finally:
                self._close_rpc(rpc)

        if inflight:
            _do_sweep()

        while (pending_queue or inflight) and halt_reason is None:
            slots = self.aimd.current_inflight - len(inflight)
            if slots > 0 and pending_queue:
                batch_jobs = [pending_queue.pop(0) for _ in range(min(slots, len(pending_queue)))]
                with ThreadPoolExecutor(max_workers=self.max_concurrent_tabs) as pool:
                    fut_map = {}
                    for idx, job in enumerate(batch_jobs):
                        if idx > 0 and pause_between_dispatches_s > 0:
                            time.sleep(pause_between_dispatches_s)
                        _update_manifest(
                            manifest_path,
                            manifest_lock,
                            job.job_id,
                            {
                                "status": "RUNNING",
                                "started_at": datetime.now(UTC).isoformat(),
                                "file_path": str(job.output_path),
                            },
                        )
                        fut = pool.submit(
                            self.dispatch_single,
                            job,
                            timeout_phase1_s=timeout_phase1_s,
                            manifest_path=manifest_path,
                            manifest_lock=manifest_lock,
                        )
                        fut_map[fut] = job

                    for fut in as_completed(fut_map):
                        job = fut_map[fut]
                        try:
                            res = fut.result()
                            _update_manifest(manifest_path, manifest_lock, job.job_id, res)
                            self.aimd.record_success()
                            if res["status"] == "COMPLETED":
                                completed += 1
                            else:
                                inflight[job.job_id] = job
                        except StopBatchError as exc:
                            halt_reason = f"{exc.code}: {exc}"
                            _update_manifest(
                                manifest_path,
                                manifest_lock,
                                job.job_id,
                                {"status": exc.code, "error": str(exc)},
                            )
                        except (TransientGeminiError, TimeoutError) as exc:
                            job_entry = _load_manifest(manifest_path)["jobs"].get(job.job_id, {})
                            dead_url = job_entry.get("thread_url")
                            with self._tab_semaphore:
                                rpc = self._open_rpc()
                                try:
                                    stop_thread(rpc, str(dead_url) if dead_url else None)
                                finally:
                                    self._close_rpc(rpc)
                            cooldown = self.aimd.record_transient_error()
                            tries = retries.get(job.job_id, 0)
                            if tries < max_retries:
                                retries[job.job_id] = tries + 1
                                _update_manifest(
                                    manifest_path,
                                    manifest_lock,
                                    job.job_id,
                                    {
                                        "status": "ERROR",
                                        "failed_thread_url": dead_url,
                                        "thread_url": None,
                                        "error": str(exc),
                                    },
                                )
                                pending_queue.append(job)
                            else:
                                _update_manifest(
                                    manifest_path,
                                    manifest_lock,
                                    job.job_id,
                                    {"status": "FAILED", "thread_url": None, "error": str(exc)},
                                )
                            if cooldown > 0:
                                time.sleep(cooldown)
                        except Exception as exc:
                            _update_manifest(
                                manifest_path,
                                manifest_lock,
                                job.job_id,
                                {"status": "ERROR", "error": str(exc)},
                            )

            if halt_reason is not None or not inflight:
                break

            if sweep_interval_s > 0:
                time.sleep(sweep_interval_s)
            _do_sweep()

        return {
            "completed_count": completed,
            "remaining_inflight": list(inflight.keys()),
            "remaining_queue": [j.job_id for j in pending_queue],
            "halted_reason": halt_reason,
            "aimd": self.aimd.snapshot(),
            "manifest_path": str(manifest_path),
        }
