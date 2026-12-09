"""CutoverManager: always-on rule token audit, readiness check, and dry-run/temp-dir cutover."""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class RuleTokenAudit:
    """Result of measuring always-on rule token budget."""

    total_tokens: int
    budget: int
    within_budget: bool


@dataclass(frozen=True)
class CutoverPlan:
    """Readiness verification result for PentaGem cutover."""

    ready: bool
    issues: list[str]
    token_audit: RuleTokenAudit


@dataclass(frozen=True)
class CutoverResult:
    """Result of apply or rollback operation."""

    mode: Literal["apply", "rollback"]
    dry_run: bool
    applied: bool
    rolled_back: bool
    target_plugin_dir: Path


class CutoverManager:
    """Manages atomic cutover & rollback without mutating live ~/.gemini during AFK runs."""

    def __init__(self, plugin_source: Path, token_budget: int = 10_000) -> None:
        self._plugin_source = plugin_source
        self._token_budget = token_budget

    def measure_always_on_rule_tokens(self, rules_paths: Sequence[Path]) -> RuleTokenAudit:
        total_chars = 0
        for p in rules_paths:
            if p.exists():
                total_chars += len(p.read_text(encoding="utf-8"))
        # Conservative ~4 chars/token estimate
        est_tokens = (total_chars + 3) // 4
        return RuleTokenAudit(
            total_tokens=est_tokens,
            budget=self._token_budget,
            within_budget=est_tokens < self._token_budget,
        )

    def verify_readiness(self, extra_rules: Sequence[Path] = ()) -> CutoverPlan:
        issues: list[str] = []
        required = (
            "plugin.json",
            "mcp_config.json",
            "hooks.json",
            "AGENTS.md",
            "skills/pentagem/SKILL.md",
        )
        for rel in required:
            if not (self._plugin_source / rel).exists():
                issues.append(f"Missing plugin file: {rel}")

        rules = [self._plugin_source / "AGENTS.md", *extra_rules]
        audit = self.measure_always_on_rule_tokens(rules)
        if not audit.within_budget:
            issues.append(f"Token budget exceeded: {audit.total_tokens} >= {audit.budget}")

        return CutoverPlan(ready=len(issues) == 0, issues=issues, token_audit=audit)

    def apply_or_rollback(
        self,
        mode: Literal["apply", "rollback"],
        dry_run: bool = True,
        target_root: Path | None = None,
    ) -> CutoverResult:
        if target_root is None:
            raise ValueError("target_root must be explicitly provided for cutover operations")

        dest_dir = target_root / "plugins" / "pentagem"
        if dry_run:
            return CutoverResult(
                mode=mode,
                dry_run=True,
                applied=False,
                rolled_back=False,
                target_plugin_dir=dest_dir,
            )

        if mode == "apply":
            if dest_dir.exists():
                shutil.rmtree(dest_dir)
            dest_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(self._plugin_source, dest_dir)
            return CutoverResult(
                mode="apply",
                dry_run=False,
                applied=True,
                rolled_back=False,
                target_plugin_dir=dest_dir,
            )

        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        return CutoverResult(
            mode="rollback",
            dry_run=False,
            applied=False,
            rolled_back=True,
            target_plugin_dir=dest_dir,
        )
