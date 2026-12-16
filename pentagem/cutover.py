"""CutoverManager: always-on rule token audit, readiness check, and dry-run/temp-dir cutover."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

_FRONTMATTER_RE = re.compile(r"^---\s*\r?\n(.*?)\r?\n---", re.DOTALL)
_ALWAYS_ON_TRIGGERS = frozenset({"", "always_on", "always"})


def _is_always_on_rule(text: str) -> bool:
    """Return True unless YAML frontmatter marks the rule as conditional (not always_on)."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return True
    for line in match.group(1).splitlines():
        if line.strip().lower().startswith("trigger:"):
            trig = line.split(":", 1)[1].strip().strip("\"'").lower()
            return trig in _ALWAYS_ON_TRIGGERS
    return True


def _has_command_hooks(entries: Any) -> bool:
    if not isinstance(entries, list) or not entries:
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "command" and str(entry.get("command", "")).strip():
            return True
        nested = entry.get("hooks")
        if isinstance(nested, list) and _has_command_hooks(nested):
            return True
    return False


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
        seen: set[Path] = set()
        for p in rules_paths:
            if not p.is_file():
                continue
            resolved = p.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            text = p.read_text(encoding="utf-8", errors="replace")
            if _is_always_on_rule(text):
                total_chars += len(text)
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
            "rules/AGENTS.md",
            "skills/pentagem/SKILL.md",
            "skills/pentagem-distill/SKILL.md",
        )
        for rel in required:
            if not (self._plugin_source / rel).exists():
                issues.append(f"Missing plugin file: {rel}")

        hooks_path = self._plugin_source / "hooks.json"
        if hooks_path.is_file():
            try:
                hooks_cfg = json.loads(hooks_path.read_text(encoding="utf-8"))
                section = hooks_cfg.get("pentagem") if isinstance(hooks_cfg, dict) else None
                for evt in ("SessionStart", "PreInvocation", "PreToolUse"):
                    if not isinstance(section, dict) or not _has_command_hooks(section.get(evt)):
                        issues.append(f"Invalid or missing command hook for {evt} in hooks.json")
            except (OSError, json.JSONDecodeError) as exc:
                issues.append(f"Invalid hooks.json: {exc}")

        rules = [self._plugin_source / "rules" / "AGENTS.md", *extra_rules]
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
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copytree(self._plugin_source, dest_dir, dirs_exist_ok=True)
            src_rels = {
                p.relative_to(self._plugin_source).as_posix()
                for p in self._plugin_source.rglob("*")
                if p.is_file()
            }
            for existing in sorted(dest_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                if existing.is_file() or existing.is_symlink():
                    if existing.relative_to(dest_dir).as_posix() not in src_rels:
                        existing.unlink()
                elif existing.is_dir():
                    try:
                        existing.rmdir()
                    except OSError:
                        pass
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
