"""Tests for Phase A Freehand worker profiles, passive meter, and lossless log truncation."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from pentagem import cli
from pentagem.worker_profiles import (
    compute_transcript_meter,
    format_passive_meter_line,
    get_worker_profile,
    middle_truncate_log,
    select_profile_for_model,
)


def _write_transcript(path: Path, rows: list[dict[str, object]]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def test_worker_profiles_mcp_off_and_scaffold_tier_split() -> None:
    frontier = get_worker_profile("frontier_lean")
    volume = get_worker_profile("volume_scaffolded")

    assert frontier.enable_mcp_tools is False
    assert volume.enable_mcp_tools is False
    assert frontier.include_passive_meter is True
    assert volume.include_passive_meter is True

    # Frontier drops micromanaging 5-step checklist prose; volume retains scaffold
    assert len(frontier.system_prompt.split()) < len(volume.system_prompt.split())
    assert "1. INSPECT:" in volume.system_prompt
    assert "4. VERIFY:" in volume.system_prompt
    assert "1. INSPECT:" not in frontier.system_prompt
    assert "zero-OAuth" in frontier.system_prompt

    # Explicit opt-in restores MCP schemas when required
    with_mcp = get_worker_profile("frontier_lean", needs_mcp=True)
    assert with_mcp.enable_mcp_tools is True

    # Model-based routing matches Paper Table 8 crutch-to-cage split
    assert select_profile_for_model("Gemini Neon (High)").name == "frontier_lean"
    assert select_profile_for_model("gemini-4-carbon-high").name == "frontier_lean"
    assert select_profile_for_model("Gemini Helium (Medium)").name == "volume_scaffolded"
    assert select_profile_for_model("gemini-4-hydrogen-low").name == "volume_scaffolded"

    with pytest.raises(ValueError):
        get_worker_profile("does_not_exist")


def test_passive_meter_metrics_rate_cards_and_unknown_model(tmp_path: Path) -> None:
    t_path = _write_transcript(
        tmp_path / "transcript.jsonl",
        [
            {
                "type": "USER_INPUT",
                "created_at": "2026-12-20T12:00:00Z",
                "content": "go",
            },
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T12:01:00Z",
                "model": "gemini-4-carbon-high",
                "input_tokens": 30_000,
                "cache_read_tokens": 0,
                "output_tokens": 1_000,
            },
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T12:03:00Z",
                "model": "gemini-4-carbon-high",
                "input_tokens": 5_000,
                "cache_read_tokens": 30_000,
                "output_tokens": 2_000,
            },
        ],
    )

    repo_snap = compute_transcript_meter(t_path, rate_card="freehand_repo")
    paper_snap = compute_transcript_meter(t_path, rate_card="paper_app_c")

    assert repo_snap.turns == 2
    assert repo_snap.context_tokens == 35_000
    assert repo_snap.context_fill_pct == 3.5
    assert repo_snap.fresh_input_tokens == 35_000
    assert repo_snap.cache_read_tokens == 30_000
    assert repo_snap.output_tokens == 3_000
    assert repo_snap.total_tokens == 68_000
    assert repo_snap.cache_hit_pct == pytest.approx(46.2)
    assert repo_snap.elapsed_seconds == pytest.approx(180.0)
    assert repo_snap.elapsed_minutes == pytest.approx(3.0)
    assert repo_snap.cost_known is True
    # Paper App C bills Carbon at exactly 2x FreeHand repo dict
    assert paper_snap.ref_cost_usd == pytest.approx(2.0 * float(repo_snap.ref_cost_usd))

    line = format_passive_meter_line(repo_snap)
    assert "[meter] turn 2" in line
    assert "35,000/1,000,000 (3.5%)" in line
    assert "cached 30,000, 46.2%" in line
    assert "ref $" in line
    assert "3.00 min elapsed" in line

    # Unknown model omits cost instead of printing fabricated $0.00
    t_unk = _write_transcript(
        tmp_path / "unk.jsonl",
        [
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T12:00:00Z",
                "model": "mystery-model-x",
                "input_tokens": 1000,
                "cache_read_tokens": 0,
                "output_tokens": 100,
            }
        ],
    )
    unk_snap = compute_transcript_meter(t_unk)
    assert unk_snap.cost_known is False
    assert unk_snap.ref_cost_usd is None
    assert "$" not in format_passive_meter_line(unk_snap)


def test_middle_truncate_log_preserves_head_tail_and_writes_full_disk_copy(
    tmp_path: Path,
) -> None:
    short = "ok\n" * 10
    assert middle_truncate_log(short, max_chars=400) == short

    noisy_lines = [f"[DEBUG {i:04d}/2500] compiling sym_{i:04d}" for i in range(1, 2501)]
    noisy = "\n".join(noisy_lines) + "\n[BUILD] COMPLETE\n"
    full_path = tmp_path / "logs" / "build.log"
    truncated = middle_truncate_log(noisy, max_chars=2000, log_path=full_path)

    assert len(truncated) < 2300
    assert "[DEBUG 0001/2500]" in truncated
    assert "[BUILD] COMPLETE" in truncated
    assert str(full_path) in truncated
    assert full_path.read_text(encoding="utf-8") == noisy


def test_cli_worker_subcommands(tmp_path: Path) -> None:
    out_prof = io.StringIO()
    assert cli.main(["worker", "profiles"], stdout=out_prof) == 0
    profs = json.loads(out_prof.getvalue())["profiles"]
    assert set(profs) == {"frontier_lean", "volume_scaffolded"}
    assert profs["frontier_lean"]["enable_mcp_tools"] is False

    out_prompt = io.StringIO()
    assert cli.main(["worker", "prompt", "--model", "Gemini Neon (High)"], stdout=out_prompt) == 0
    pd = json.loads(out_prompt.getvalue())
    assert pd["name"] == "frontier_lean"
    assert pd["enable_mcp_tools"] is False

    t_path = _write_transcript(
        tmp_path / "t.jsonl",
        [
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T12:00:00Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 27000,
                "cache_read_tokens": 0,
                "output_tokens": 500,
            }
        ],
    )
    out_meter = io.StringIO()
    assert cli.main(["worker", "meter", "--transcript", str(t_path)], stdout=out_meter) == 0
    md = json.loads(out_meter.getvalue())
    assert md["meter_line"].startswith("[meter] turn 1")
    assert md["snapshot"]["total_tokens"] == 27500

    log_src = tmp_path / "raw.log"
    log_src.write_text(("x" * 100 + "\n") * 500, encoding="utf-8")
    out_trunc = io.StringIO()
    assert (
        cli.main(
            [
                "worker",
                "truncate-log",
                "--log-file",
                str(log_src),
                "--max-chars",
                "1000",
                "--out-log",
                str(tmp_path / "saved.log"),
            ],
            stdout=out_trunc,
        )
        == 0
    )
    td = json.loads(out_trunc.getvalue())
    assert td["truncated_chars"] < td["original_chars"]
    assert (tmp_path / "saved.log").is_file()
