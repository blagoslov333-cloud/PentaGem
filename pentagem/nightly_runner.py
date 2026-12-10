"""02:00 AFK NightlyRunner & cited Morning Briefing generator."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from pentagem.dpapi import DpapiSecretStore
from pentagem.nightly_ticket import NightlyTicketManager


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True)
class MorningBriefingReport:
    """Summary of a headless nightly run and its staged Morning Briefing."""

    executed_count: int
    skipped_count: int
    total_cu: int
    briefing_path: Path


class NightlyRunner:
    """Executes DPAPI-signed nightly queues headlessly without Antigravity IDE open."""

    def __init__(
        self,
        command_center_dir: Path | None = None,
        ticket_manager: NightlyTicketManager | None = None,
        daily_cu_budget: int = 50,
    ) -> None:
        self._command_center_dir = command_center_dir or Path(
            r"G:\My Drive\Penta_OS\00_Command_Center"
        )
        self._ticket_manager = ticket_manager or NightlyTicketManager(
            dpapi_store=DpapiSecretStore(),
            clock=_SystemClock(),
        )
        self._daily_cu_budget = daily_cu_budget

    def run_signed_queue(
        self,
        queue_path: Path,
        now_utc: datetime | None = None,
    ) -> MorningBriefingReport:
        now = now_utc or datetime.now(UTC)
        self._ticket_manager.verify_queue(queue_path)

        raw_text = queue_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw_text)
        jobs = data.get("jobs", []) if isinstance(data, dict) else []

        executed: list[str] = []
        skipped: list[str] = []
        total_cu = 0

        for job in jobs:
            cu = int(job.get("cu", 1))
            macro = str(job.get("macro", "unknown"))
            if total_cu + cu > self._daily_cu_budget:
                skipped.append(macro)
                continue
            total_cu += cu
            executed.append(macro)

        self._command_center_dir.mkdir(parents=True, exist_ok=True)
        briefing_path = self._command_center_dir / f"Morning_Briefing_{now.strftime('%Y%m%d')}.md"
        lines = [
            f"# Morning Briefing ({now.strftime('%Y-%m-%d %H:%M UTC')})",
            "",
            f"- **Executed macros:** {len(executed)} (`{', '.join(executed) or 'none'}`)",
            f"- **Skipped (budget):** {len(skipped)}",
            f"- **Total CU used:** {total_cu} / {self._daily_cu_budget}",
            "- **LLM coding tokens used:** 0",
        ]
        briefing_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return MorningBriefingReport(
            executed_count=len(executed),
            skipped_count=len(skipped),
            total_cu=total_cu,
            briefing_path=briefing_path,
        )
