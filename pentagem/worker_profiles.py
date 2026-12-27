"""Phase A Freehand-inspired worker profiles, passive meter, and lossless log truncation.

Implements "freedom inside, deterministic gates outside" without unsandboxed host execution:
- ``frontier_lean``: concise runtime brief + MCP off by default for frontier models (Neon/Carbon).
- ``volume_scaffolded``: keeps structured checklists for weaker/volume models (Hydrogen/Helium)
  per Freehand Paper Table 8 crutch-to-cage reversal (-5.1 to -6.7 pp without scaffolds), while
  still dropping unused MCP schemas by default.
- Passive 1-line tail meter (turn, context/window, tokens, cached %, USD ref cost, elapsed min).
- Lossless middle-truncation helper (20K head + 20K tail + full disk log path).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_CONTEXT_WINDOW_TOKENS = 1_000_000
DEFAULT_LOG_MAX_CHARS = 40_000

# Pricing cards ($ per 1M tokens). Antigravity subscription marginal cash cost is $0.00;
# these normalize token economics across tiers. Both source cards are kept explicit because
# FreeHand v0.1.6 agent.py lists Carbon at half of Paper Appendix C.
RATE_CARDS_PER_1M: dict[str, dict[str, dict[str, float]]] = {
    "freehand_repo": {
        "neon": {"input": 3.00, "cached": 0.15, "output": 15.00},
        "carbon": {"input": 2.00, "cached": 0.10, "output": 10.00},
        "helium": {"input": 1.75, "cached": 0.0875, "output": 8.75},
        "hydrogen": {"input": 1.50, "cached": 0.075, "output": 7.50},
    },
    "paper_app_c": {
        "neon": {"input": 3.00, "cached": 0.15, "output": 15.00},
        "carbon": {"input": 4.00, "cached": 0.20, "output": 20.00},
        "helium": {"input": 1.75, "cached": 0.0875, "output": 8.75},
        "hydrogen": {"input": 1.50, "cached": 0.075, "output": 7.50},
    },
}


@dataclass(frozen=True)
class WorkerProfile:
    """Typed subagent/worker harness preset aligned with Phase A of INS-2026-12-18-021."""

    name: str
    target_tier: str
    recommended_models: tuple[str, ...]
    enable_mcp_tools: bool
    include_passive_meter: bool
    log_overflow_max_chars: int
    rationale: str
    system_prompt: str


_FRONTIER_LEAN_PROMPT = (
    "You operate inside an isolated task directory under host boundary gates "
    "(no credentials, no client data, no paths outside your assigned scope, zero-OAuth).\n"
    "Your tools are the built-in file and shell tools. Choose whichever is most direct: "
    "shell scripts/pipelines are encouraged for batch data, log forensics, and noisy builds; "
    "use file edit tools when cleaner for targeted code changes.\n"
    "For noisy commands, redirect verbose stdout/stderr to a log file and inspect only slices "
    "or summaries. Pick practical command timeouts yourself.\n"
    "Verify your outputs against every requirement in the task spec before finishing. "
    "Finish with a concise summary containing exact artifact paths and verification output."
)

_VOLUME_SCAFFOLDED_PROMPT = (
    "You operate inside an isolated task directory under host boundary gates "
    "(no credentials, no client data, no paths outside your assigned scope, zero-OAuth).\n"
    "Follow this checklist step by step:\n"
    "1. INSPECT: Read TASK.md and list all files in the task directory before making edits.\n"
    "2. PLAN: Identify every explicit requirement, edge case, output schema, and exit code.\n"
    "3. IMPLEMENT: Make minimal, clean edits. For multi-file code fixes prefer read_file/edit_file/"
    "write_file; for multi-file log/data parsing or noisy builds redirect verbose output to a "
    "log file and summarize results.\n"
    "4. VERIFY: Run the relevant tests or deterministic checks and confirm exact output keys, "
    "rounding, sorting, line endings, and exit codes.\n"
    "5. REPORT: Reply concisely with exact file paths created/modified and verification results."
)

WORKER_PROFILES: dict[str, WorkerProfile] = {
    "frontier_lean": WorkerProfile(
        name="frontier_lean",
        target_tier="frontier",
        recommended_models=("Gemini Neon (High)", "Gemini Carbon (High)"),
        enable_mcp_tools=False,
        include_passive_meter=True,
        log_overflow_max_chars=DEFAULT_LOG_MAX_CHARS,
        rationale=(
            "Drops unused MCP schemas (~3.7K tok/turn) and micromanaging prose for frontier "
            "models while keeping hard host boundary gates."
        ),
        system_prompt=_FRONTIER_LEAN_PROMPT,
    ),
    "volume_scaffolded": WorkerProfile(
        name="volume_scaffolded",
        target_tier="volume",
        recommended_models=("Gemini Helium (Medium)", "Gemini Hydrogen (Low)"),
        enable_mcp_tools=False,
        include_passive_meter=True,
        log_overflow_max_chars=DEFAULT_LOG_MAX_CHARS,
        rationale=(
            "Retains structured 5-step checklist to avoid Freehand Paper Table 8 lower-tier "
            "accuracy loss (-5.1 to -6.7 pp) while dropping unused MCP schemas (~3.7K tok/turn)."
        ),
        system_prompt=_VOLUME_SCAFFOLDED_PROMPT,
    ),
}


@dataclass(frozen=True)
class PassiveMeterSnapshot:
    """Single-turn/session passive telemetry snapshot modeled on Freehand status_line."""

    turns: int
    context_tokens: int
    context_window_tokens: int
    context_fill_pct: float
    fresh_input_tokens: int
    cache_read_tokens: int
    total_prompt_tokens: int
    output_tokens: int
    total_tokens: int
    cache_hit_pct: float
    model_seen: str
    rate_card: str
    cost_known: bool
    ref_cost_usd: float | None
    elapsed_seconds: float
    elapsed_minutes: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_worker_profile(name: str, *, needs_mcp: bool = False) -> WorkerProfile:
    """Return a worker profile preset, optionally re-enabling MCP schemas when required."""
    key = str(name).strip().lower()
    if key not in WORKER_PROFILES:
        valid = ", ".join(sorted(WORKER_PROFILES))
        raise ValueError(f"Unknown worker profile {name!r}; expected one of: {valid}")
    base = WORKER_PROFILES[key]
    if needs_mcp and not base.enable_mcp_tools:
        return WorkerProfile(
            name=base.name,
            target_tier=base.target_tier,
            recommended_models=base.recommended_models,
            enable_mcp_tools=True,
            include_passive_meter=base.include_passive_meter,
            log_overflow_max_chars=base.log_overflow_max_chars,
            rationale=base.rationale + " (MCP enabled explicitly by caller.)",
            system_prompt=base.system_prompt,
        )
    return base


def select_profile_for_model(model_name: str, *, needs_mcp: bool = False) -> WorkerProfile:
    """Choose ``frontier_lean`` for Neon/Carbon and ``volume_scaffolded`` otherwise."""
    low = (model_name or "").strip().lower()
    if any(tok in low for tok in ("neon", "carbon")):
        return get_worker_profile("frontier_lean", needs_mcp=needs_mcp)
    return get_worker_profile("volume_scaffolded", needs_mcp=needs_mcp)


def resolve_rate_key(model_name: str) -> str | None:
    """Map an Antigravity model string to a known pricing tier key, or None if unknown."""
    low = (model_name or "").strip().lower()
    for key in ("neon", "carbon", "helium", "hydrogen"):
        if key in low:
            return key
    return None


def _parse_iso_ts(raw: str) -> float | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def compute_transcript_meter(
    transcript_path: Path,
    *,
    model_key: str | None = None,
    rate_card: str = "freehand_repo",
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS,
) -> PassiveMeterSnapshot:
    """Compute passive context/tokens/cost/time metrics from an Antigravity transcript.jsonl."""
    if rate_card not in RATE_CARDS_PER_1M:
        valid = ", ".join(sorted(RATE_CARDS_PER_1M))
        raise ValueError(f"Unknown rate_card {rate_card!r}; expected one of: {valid}")
    if not transcript_path.is_file():
        raise FileNotFoundError(f"Transcript not found: {transcript_path}")

    turns = 0
    fresh_in = 0
    cache_read = 0
    out_tok = 0
    last_context = 0
    model_seen = ""
    t_min: float | None = None
    t_max: float | None = None

    for raw_line in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        ts = _parse_iso_ts(str(obj.get("created_at") or ""))
        if ts is not None:
            t_min = ts if t_min is None else min(t_min, ts)
            t_max = ts if t_max is None else max(t_max, ts)
        if obj.get("type") == "PLANNER_RESPONSE":
            turns += 1
            step_in = max(0, int(obj.get("input_tokens") or 0))
            step_cache = max(0, int(obj.get("cache_read_tokens") or 0))
            step_out = max(0, int(obj.get("output_tokens") or 0))
            fresh_in += step_in
            cache_read += step_cache
            out_tok += step_out
            last_context = step_in + step_cache
            if obj.get("model"):
                model_seen = str(obj["model"])

    total_prompt = fresh_in + cache_read
    total_tokens = total_prompt + out_tok
    cache_hit_pct = round(100.0 * cache_read / total_prompt, 1) if total_prompt > 0 else 0.0
    window = max(1, int(context_window_tokens))
    ctx_pct = round(100.0 * last_context / window, 2)
    elapsed_s = round(t_max - t_min, 2) if (t_min is not None and t_max is not None) else 0.0
    elapsed_min = round(elapsed_s / 60.0, 2)

    resolved_key = resolve_rate_key(model_key or model_seen)
    rates = RATE_CARDS_PER_1M[rate_card].get(resolved_key or "")
    if rates is None:
        cost_known = False
        ref_cost_usd: float | None = None
    else:
        cost_known = True
        ref_cost_usd = round(
            (fresh_in * rates["input"] + cache_read * rates["cached"] + out_tok * rates["output"])
            / 1_000_000.0,
            5,
        )

    return PassiveMeterSnapshot(
        turns=turns,
        context_tokens=last_context,
        context_window_tokens=window,
        context_fill_pct=ctx_pct,
        fresh_input_tokens=fresh_in,
        cache_read_tokens=cache_read,
        total_prompt_tokens=total_prompt,
        output_tokens=out_tok,
        total_tokens=total_tokens,
        cache_hit_pct=cache_hit_pct,
        model_seen=model_seen or (model_key or "unknown"),
        rate_card=rate_card,
        cost_known=cost_known,
        ref_cost_usd=ref_cost_usd,
        elapsed_seconds=elapsed_s,
        elapsed_minutes=elapsed_min,
    )


def format_passive_meter_line(snap: PassiveMeterSnapshot) -> str:
    """Render a compact 1-line tail meter footer (zero prefix KV-cache invalidation)."""
    cost_part = (
        f" | ref ${snap.ref_cost_usd:.4f}"
        if snap.cost_known and snap.ref_cost_usd is not None
        else ""
    )
    return (
        f"[meter] turn {snap.turns} | "
        f"context {snap.context_tokens:,}/{snap.context_window_tokens:,} "
        f"({snap.context_fill_pct:.1f}%) | "
        f"in {snap.fresh_input_tokens:,} "
        f"(cached {snap.cache_read_tokens:,}, {snap.cache_hit_pct:.1f}%) "
        f"out {snap.output_tokens:,}{cost_part} | "
        f"{snap.elapsed_minutes:.2f} min elapsed"
    )


def middle_truncate_log(
    text: str,
    *,
    max_chars: int = DEFAULT_LOG_MAX_CHARS,
    log_path: Path | None = None,
) -> str:
    """Keep head + tail of noisy logs while pointing to the full file on disk."""
    limit = max(200, int(max_chars))
    if len(text) <= limit:
        return text
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(text, encoding="utf-8", errors="replace")
    half = limit // 2
    omitted_chars = len(text) - (half * 2)
    omitted_lines = text[half : len(text) - half].count("\n")
    loc = f" | full log: {log_path}" if log_path is not None else ""
    marker = (
        f"\n... [truncated {omitted_chars:,} chars / ~{omitted_lines:,} lines{loc}] ...\n"
    )
    return text[:half] + marker + text[-half:]


def profiles_summary_dict() -> dict[str, dict[str, Any]]:
    """Return JSON-serializable summary of all Phase A worker profiles."""
    out: dict[str, dict[str, Any]] = {}
    for name, prof in WORKER_PROFILES.items():
        d = asdict(prof)
        d["recommended_models"] = list(prof.recommended_models)
        d["prompt_word_count"] = len(prof.system_prompt.split())
        out[name] = d
    return out
