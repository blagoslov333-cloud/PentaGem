"""Universal 46-plugin PentaGem bridge inventory and idempotent SKILL.md / rule sync."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

UNIFIED_PENTAGEM_ID: str = "pentagem"
MEDIA_CRAFT_PLUGIN_ID: str = "media-craft-suite"
LEGACY_DISABLED_PLUGINS: frozenset[str] = frozenset({"trigem", "colab-mcp"})

OWNED_MARKED_PLUGINS: frozenset[str] = frozenset(
    {
        "ambient-mentor",
        "browser-use",
        "chat-namer",
        "chatterbox",
        "concat-director",
        "craft-anything",
        "design-studio",
        "life-pulse",
        "os-pilot",
        "quadgate",
        "sim",
        "tiktok-director",
        "token-meter",
        "tool-forge",
        "voice-switchboard",
    }
)

EXTERNAL_MARKETPLACE_PLUGINS: frozenset[str] = frozenset(
    {
        "android-cli-plugin",
        "anydo",
        "canva",
        "chemistry",
        "chrome-devtools-plugin",
        "data-agent-kit-plugin",
        "firebase",
        "flutter",
        "gcalendar",
        "gdocs",
        "gdrive",
        "gemini-api",
        "genomics",
        "gmail",
        "google_maps_platform",
        "google-antigravity-sdk",
        "google-cloud-developer",
        "google-developer-knowledge",
        "gsheets",
        "gslides",
        "invideo",
        "modern-web-guidance-plugin",
        "notion",
        "science-overview",
        "scientific-literature",
        "structural-biology",
        "supabase",
    }
)

ALL_INVENTORY_PLUGINS: frozenset[str] = (
    frozenset({UNIFIED_PENTAGEM_ID, MEDIA_CRAFT_PLUGIN_ID})
    | OWNED_MARKED_PLUGINS
    | EXTERNAL_MARKETPLACE_PLUGINS
    | LEGACY_DISABLED_PLUGINS
)

PLUGIN_PRIMARY_SKILL_MAP: dict[str, str] = {
    "ambient-mentor": "ambient-mentor",
    "browser-use": "browser-use",
    "chat-namer": "chat-namer",
    "chatterbox": "chatterbox",
    "concat-director": "pro-video-director",
    "craft-anything": "craft-anything",
    "design-studio": "design-studio",
    "life-pulse": "life-pulse",
    "os-pilot": "os-browser-pilot",
    "quadgate": "quadgate",
    "sim": "sim-learn",
    "tiktok-director": "tiktok-growth-director",
    "token-meter": "token-meter",
    "tool-forge": "tool-forge",
    "voice-switchboard": "switchboard",
}

PLUGIN_ROLE_MAP: dict[str, str] = {
    "concat-director": "media",
    "chatterbox": "media",
    "design-studio": "media",
    "tiktok-director": "media",
    "ambient-mentor": "learning",
    "craft-anything": "craft_research",
    "life-pulse": "personal_vault",
    "quadgate": "engineering_meta",
    "sim": "engineering_meta",
    "tool-forge": "engineering_meta",
    "browser-use": "engineering_meta",
    "os-pilot": "engineering_meta",
    "voice-switchboard": "engineering_meta",
    "token-meter": "engineering_meta",
    "chat-namer": "engineering_meta",
}

BRIDGE_START_MARKER = "<!-- PENTAGEM_BRIDGE_START -->"
BRIDGE_END_MARKER = "<!-- PENTAGEM_BRIDGE_END -->"
LEGACY_START_MARKER = "<!-- TRIGEM_BRIDGE_START -->"
LEGACY_END_MARKER = "<!-- TRIGEM_BRIDGE_END -->"


def validate_plugin_inventory() -> dict[str, int]:
    """Assert the exact 1 + 15 + 1 + 27 + 2 = 46 disjoint plugin inventory invariants."""
    core_pair = {UNIFIED_PENTAGEM_ID, MEDIA_CRAFT_PLUGIN_ID}
    assert core_pair.isdisjoint(OWNED_MARKED_PLUGINS)
    assert core_pair.isdisjoint(EXTERNAL_MARKETPLACE_PLUGINS)
    assert core_pair.isdisjoint(LEGACY_DISABLED_PLUGINS)
    assert OWNED_MARKED_PLUGINS.isdisjoint(EXTERNAL_MARKETPLACE_PLUGINS)
    assert OWNED_MARKED_PLUGINS.isdisjoint(LEGACY_DISABLED_PLUGINS)
    assert EXTERNAL_MARKETPLACE_PLUGINS.isdisjoint(LEGACY_DISABLED_PLUGINS)
    assert len(OWNED_MARKED_PLUGINS) == 15
    assert len(EXTERNAL_MARKETPLACE_PLUGINS) == 27
    assert len(LEGACY_DISABLED_PLUGINS) == 2
    assert len(ALL_INVENTORY_PLUGINS) == 46
    assert frozenset(PLUGIN_ROLE_MAP.keys()) == OWNED_MARKED_PLUGINS
    assert frozenset(PLUGIN_PRIMARY_SKILL_MAP.keys()) == OWNED_MARKED_PLUGINS
    return {
        "unified": 1,
        "owned_marked": len(OWNED_MARKED_PLUGINS),
        "media_craft": 1,
        "external": len(EXTERNAL_MARKETPLACE_PLUGINS),
        "legacy_disabled": len(LEGACY_DISABLED_PLUGINS),
        "total": len(ALL_INVENTORY_PLUGINS),
    }


validate_plugin_inventory()


@dataclass(frozen=True, slots=True)
class RulePatchResult:
    """Result of patching a single rule file non-destructively."""

    path: Path
    changed: bool
    existed: bool
    bytes_after: int


@dataclass(frozen=True, slots=True)
class BridgeSyncReport:
    """Summary of syncing PentaGem Bridge sections across owned custom plugins."""

    plugins_root: Path
    updated_files: tuple[Path, ...] = ()
    unchanged_files: tuple[Path, ...] = ()
    missing_owned_plugins: tuple[str, ...] = ()
    skipped_external_plugins: tuple[str, ...] = ()
    skipped_legacy_plugins: tuple[str, ...] = ()
    concat_rule_patch: RulePatchResult | None = None

    @property
    def changed_count(self) -> int:
        extra = 1 if (self.concat_rule_patch and self.concat_rule_patch.changed) else 0
        return len(self.updated_files) + extra


_ROLE_GUIDANCE: dict[str, str] = {
    "media": (
        "Generate B-roll, Veo clips/GIFs, music tracks, images, Canvas prototypes, or Studio "
        "artifacts (`audio_overview`, `video_overview`, `slide_deck`, `infographic`) at `$0` via "
        "`bridge_gemini_app` / `bridge_notebook_studio` (or headless `bridge_colab_compute`), "
        "reusing `<workspace>/.trigem_assets/` via `bridge_asset_lookup` behind Zero-Publish."
    ),
    "learning": (
        "Create grounded study guides, `guided_learning`, `flashcards`, `quiz`, `mind_map`, "
        "`reports`, or `audio_overview` at `$0` via `bridge_gemini_app`, `bridge_notebook_sync`, "
        "and `bridge_notebook_studio`, reading `<workspace>/.trigem_assets/` via "
        "`bridge_asset_lookup`."
    ),
    "craft_research": (
        "Run web-grounded synthesis (`search_google`, `deep_research` with HITL confirmation), "
        "Notebook sync (`bridge_notebook_sync`), headless Colab analysis (`bridge_colab_compute`), "
        "and `reports`/`infographic` via `bridge_notebook_studio` at `$0`."
    ),
    "personal_vault": (
        "Sync curated vault notes through `$0` Notebook REST v1 (`bridge_notebook_sync`), attach "
        "files with `ask_upload`, and generate `reports`/`mind_map` via `bridge_notebook_studio` "
        "and `bridge_asset_lookup` while preserving `.env` and `.pentagem.toml` Airgap containment."
    ),
    "engineering_meta": (
        "Route synthesis, `canvas`, `search_google`, `deep_research`, Notebook Truth Plane "
        "(`bridge_notebook_sync`), and headless Colab compute (`bridge_colab_compute`) at `$0` via "
        "`pentagem` without stealing OS focus; use `pentagem_control` for gates and health."
    ),
}

_PLUGIN_SPECIFIC_HINTS: dict[str, str] = {
    "concat-director": (
        "Feed generated `.trigem_assets/` clips, images, and music beds into local FFmpeg / "
        "Concat timelines (`-14 LUFS`, `$0` local editing)."
    ),
    "chatterbox": (
        "Use `audio_overview` and `create_music` outputs in `.trigem_assets/` as zero-cost "
        "reference beds or dialogue stems alongside local TTS."
    ),
    "design-studio": (
        "Pull `create_image`, `canvas`, `slide_deck`, and `infographic` deliverables from "
        "`.trigem_assets/` into local design iterations."
    ),
    "tiktok-director": (
        "Use Veo `create_video` (`Format: GIF` or MP4 -> `ffmpeg` GIF), `create_image`, and "
        "`create_music` with Zero-Publish local staging."
    ),
    "os-pilot": (
        "Never invoke OS focus, keyboard, or cursor hooks inside PentaGem's zero-TCP "
        "`--remote-debugging-pipe` (`\\\\.\\pipe\\pentagem_cdp`); external Antigravity UI control "
        "remains permitted."
    ),
    "craft-anything": (
        "Use `bridge_colab_compute` (`exact_tier_only=True`) for reproducible remote benchmarks "
        "and `bridge_notebook_sync` for citation-grounded reverse-engineering reports."
    ),
    "quadgate": (
        "Pair PVQ-Stack specs with `pentagem_control` Double-Grill gates and `bridge_colab_compute`"
        " (`exact_tier_only=True`) for Stage-5 empirical verification."
    ),
    "tool-forge": (
        "Check `<workspace>/.trigem_assets/` via `bridge_asset_lookup` before forging wrappers; "
        "dispatch heavy compute via `bridge_colab_compute` instead of bespoke cloud clients."
    ),
}


def build_bridge_section(plugin_id: str) -> str:
    """Build the canonical marked PentaGem Bridge Markdown section for an owned plugin."""
    if plugin_id in EXTERNAL_MARKETPLACE_PLUGINS:
        raise ValueError(
            f"Refusing to generate SKILL patch for external Marketplace plugin: {plugin_id}"
        )
    if plugin_id in LEGACY_DISABLED_PLUGINS:
        raise ValueError(f"Refusing to generate SKILL patch for legacy plugin: {plugin_id}")
    if plugin_id in {UNIFIED_PENTAGEM_ID, MEDIA_CRAFT_PLUGIN_ID}:
        raise ValueError(f"Plugin '{plugin_id}' manages its own native docs; skip patch.")
    if plugin_id not in OWNED_MARKED_PLUGINS:
        raise ValueError(f"Unknown plugin id outside OWNED_MARKED_PLUGINS: {plugin_id}")

    role = PLUGIN_ROLE_MAP[plugin_id]
    role_text = _ROLE_GUIDANCE[role]
    hint = _PLUGIN_SPECIFIC_HINTS.get(plugin_id, "")
    hint_line = f"- **Plugin Fit (`{plugin_id}`):** {hint}\n" if hint else ""

    lines = [
        BRIDGE_START_MARKER,
        "## PentaGem (AI5) Bridge (`$0` Zero-TCP Integration)",
        "",
        "Load the `pentagem` skill before invoking external multimodal, research, NotebookLM, "
        "or Colab compute flows:",
        f"- **Role Routing ({role}):** {role_text}",
    ]
    if hint_line:
        lines.append(hint_line.rstrip("\n"))
    lines.extend(
        [
            (
                "- **Quota, Airgap & Reactive Wait:** Check `<workspace>/.trigem_assets/` first "
                "(`bridge_asset_lookup`). Honor `.pentagem.toml` Airgap Policy and fresh HITL "
                "`confirmation_token` on heavy ops (`create_video`, `create_music`, "
                "`deep_research`, `audio_overview`, `video_overview`, heavy GPU Colab); use "
                "`pentagem-cli wait --job-id <id>` (zero `schedule()` polling) and fail loudly "
                "on `AUTH_REQUIRED`/`QUOTA_COOLDOWN`/`MODEL_DOWNGRADED` with zero paid fallback."
            ),
            BRIDGE_END_MARKER,
        ]
    )
    return "\n".join(lines)


def build_concat_rule_note() -> str:
    """Return the compact non-destructive rule note for concat-director/rules/AGENTS.md."""
    return "\n".join(
        [
            BRIDGE_START_MARKER,
            (
                "- **PentaGem Bridge ($0 Media & Compute):** For generative B-roll, Veo/GIF "
                "clips, music, images, or Audio Overviews, load `pentagem` and use `$0` "
                "`bridge_gemini_app` / `bridge_notebook_studio` / `bridge_colab_compute` / "
                "`bridge_asset_lookup` (`.trigem_assets/`); keep editing 100% local FFmpeg & `$0`."
            ),
            BRIDGE_END_MARKER,
        ]
    )


def _locate_span(text: str, start_marker: str, end_marker: str) -> tuple[int, int] | None:
    start_count = text.count(start_marker)
    end_count = text.count(end_marker)
    if start_count != end_count or start_count > 1:
        raise ValueError(
            f"Malformed bridge markers ({start_marker}): "
            f"start_count={start_count}, end_count={end_count}"
        )
    if start_count == 0:
        return None
    start_idx = text.index(start_marker)
    end_idx = text.index(end_marker)
    if end_idx < start_idx:
        raise ValueError(f"Malformed bridge markers: {end_marker} precedes {start_marker}")
    return start_idx, end_idx + len(end_marker)


def upsert_bridge_section(markdown_text: str, section_block: str) -> tuple[str, bool]:
    """Idempotently replace legacy TRIGEM_BRIDGE or existing PENTAGEM_BRIDGE blocks."""
    new_span = _locate_span(markdown_text, BRIDGE_START_MARKER, BRIDGE_END_MARKER)
    legacy_span = _locate_span(markdown_text, LEGACY_START_MARKER, LEGACY_END_MARKER)
    if new_span is not None and legacy_span is not None:
        raise ValueError("Document contains both legacy TRIGEM_BRIDGE and PENTAGEM_BRIDGE markers")

    newline = "\r\n" if "\r\n" in markdown_text else "\n"
    normalized_section = section_block.replace("\r\n", "\n").strip("\n")
    if newline != "\n":
        normalized_section = normalized_section.replace("\n", newline)

    active_span = new_span if new_span is not None else legacy_span
    if active_span is not None:
        start_idx, after_end = active_span
        updated = markdown_text[:start_idx] + normalized_section + markdown_text[after_end:]
    else:
        stripped = markdown_text.rstrip("\r\n")
        if not stripped:
            updated = normalized_section + newline
        else:
            updated = stripped + newline + newline + normalized_section + newline

    return updated, updated != markdown_text


def _resolve_owned_skill_paths(plugin_dir: Path, plugin_id: str) -> list[Path]:
    skills_dir = plugin_dir / "skills"
    if not skills_dir.is_dir():
        return []
    primary_skill = skills_dir / PLUGIN_PRIMARY_SKILL_MAP[plugin_id] / "SKILL.md"
    if primary_skill.is_file():
        return [primary_skill]
    discovered = sorted(skills_dir.glob("*/SKILL.md"))
    return [discovered[0]] if discovered else []


def patch_concat_director_rules(
    plugins_root: Path,
    *,
    dry_run: bool = False,
) -> RulePatchResult:
    """Non-destructively migrate the compact PentaGem Bridge note in concat-director rules."""
    rules_path = plugins_root / "concat-director" / "rules" / "AGENTS.md"
    if not rules_path.is_file():
        return RulePatchResult(path=rules_path, changed=False, existed=False, bytes_after=0)

    original = rules_path.read_text(encoding="utf-8")
    updated, changed = upsert_bridge_section(original, build_concat_rule_note())
    if changed and not dry_run:
        rules_path.write_text(updated, encoding="utf-8")
    return RulePatchResult(
        path=rules_path,
        changed=changed,
        existed=True,
        bytes_after=len(updated.encode("utf-8")),
    )


def sync_owned_plugin_bridges(
    plugins_root: Path,
    *,
    include_concat_rule_patch: bool = True,
    dry_run: bool = False,
    strict_inventory: bool = False,
) -> BridgeSyncReport:
    """Idempotently sync PentaGem Bridge sections across the 15 marked owned plugins."""
    if not plugins_root.is_dir():
        raise FileNotFoundError(f"Plugins root directory does not exist: {plugins_root}")

    updated_files: list[Path] = []
    unchanged_files: list[Path] = []
    missing_owned: list[str] = []
    skipped_external: list[str] = []
    skipped_legacy: list[str] = []

    for ext_id in sorted(EXTERNAL_MARKETPLACE_PLUGINS):
        if (plugins_root / ext_id).exists():
            skipped_external.append(ext_id)
    for leg_id in sorted(LEGACY_DISABLED_PLUGINS):
        if (plugins_root / leg_id).exists():
            skipped_legacy.append(leg_id)

    for plugin_id in sorted(OWNED_MARKED_PLUGINS):
        plugin_dir = plugins_root / plugin_id
        if not plugin_dir.is_dir():
            missing_owned.append(plugin_id)
            continue
        skill_paths = _resolve_owned_skill_paths(plugin_dir, plugin_id)
        if not skill_paths:
            missing_owned.append(plugin_id)
            continue
        section = build_bridge_section(plugin_id)
        for skill_path in skill_paths:
            original = skill_path.read_text(encoding="utf-8")
            updated, changed = upsert_bridge_section(original, section)
            if changed:
                if not dry_run:
                    skill_path.write_text(updated, encoding="utf-8")
                updated_files.append(skill_path)
            else:
                unchanged_files.append(skill_path)

    if strict_inventory and missing_owned:
        raise FileNotFoundError(
            f"Missing owned plugin directories or SKILL.md files: {missing_owned}"
        )

    concat_patch = (
        patch_concat_director_rules(plugins_root, dry_run=dry_run)
        if include_concat_rule_patch
        else None
    )

    return BridgeSyncReport(
        plugins_root=plugins_root,
        updated_files=tuple(updated_files),
        unchanged_files=tuple(unchanged_files),
        missing_owned_plugins=tuple(missing_owned),
        skipped_external_plugins=tuple(skipped_external),
        skipped_legacy_plugins=tuple(skipped_legacy),
        concat_rule_patch=concat_patch,
    )
