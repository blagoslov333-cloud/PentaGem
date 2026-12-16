"""Tests for PentaGem 46-plugin bridge inventory and idempotent migration sync."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from pentagem import cli
from pentagem.plugin_bridge_sync import (
    BRIDGE_END_MARKER,
    BRIDGE_START_MARKER,
    EXTERNAL_MARKETPLACE_PLUGINS,
    LEGACY_DISABLED_PLUGINS,
    OWNED_MARKED_PLUGINS,
    PLUGIN_PRIMARY_SKILL_MAP,
    build_bridge_section,
    build_concat_rule_note,
    sync_owned_plugin_bridges,
    upsert_bridge_section,
    validate_plugin_inventory,
)


def test_plugin_inventory_disjoint_and_46_total() -> None:
    counts = validate_plugin_inventory()
    assert counts == {
        "unified": 1,
        "owned_marked": 15,
        "media_craft": 1,
        "external": 27,
        "legacy_disabled": 2,
        "total": 46,
    }
    with pytest.raises(ValueError):
        build_bridge_section("supabase")
    with pytest.raises(ValueError):
        build_bridge_section("trigem")
    with pytest.raises(ValueError):
        build_bridge_section("pentagem")


def test_upsert_migrates_legacy_markers_and_is_idempotent_preserving_crlf() -> None:
    legacy_md = (
        "# Skill\r\n\r\n"
        "<!-- TRIGEM_BRIDGE_START -->\r\nold body\r\n<!-- TRIGEM_BRIDGE_END -->\r\n"
    )
    section = build_bridge_section("os-pilot")
    assert "\\\\.\\pipe\\pentagem_cdp" in section
    assert ":9333" not in section

    updated, changed = upsert_bridge_section(legacy_md, section)
    assert changed is True
    assert "<!-- TRIGEM_BRIDGE_START -->" not in updated
    assert BRIDGE_START_MARKER in updated
    assert BRIDGE_END_MARKER in updated
    assert "\r\n" in updated

    again, changed2 = upsert_bridge_section(updated, section)
    assert changed2 is False
    assert again == updated


def test_sync_owned_plugin_bridges_and_cli_preserves_external_and_legacy(
    tmp_path: Path,
) -> None:
    plugins_root = tmp_path / "plugins"
    plugins_root.mkdir()

    for pid in OWNED_MARKED_PLUGINS:
        skill_dir = plugins_root / pid / "skills" / PLUGIN_PRIMARY_SKILL_MAP[pid]
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"# {pid}\n\n<!-- TRIGEM_BRIDGE_START -->\nlegacy\n<!-- TRIGEM_BRIDGE_END -->\n",
            encoding="utf-8",
        )

    concat_rule = plugins_root / "concat-director" / "rules" / "AGENTS.md"
    concat_rule.parent.mkdir(parents=True)
    concat_rule.write_text(
        "# Concat\n\n<!-- TRIGEM_BRIDGE_START -->\nold rule\n<!-- TRIGEM_BRIDGE_END -->\n",
        encoding="utf-8",
    )

    ext_skill = plugins_root / "supabase" / "skills" / "supabase" / "SKILL.md"
    ext_skill.parent.mkdir(parents=True)
    ext_skill.write_text("# Supabase External\n", encoding="utf-8")

    for leg_id in LEGACY_DISABLED_PLUGINS:
        leg_file = plugins_root / leg_id / "plugin.json"
        leg_file.parent.mkdir(parents=True)
        leg_file.write_text(json.dumps({"name": leg_id}), encoding="utf-8")

    # Dry run via CLI modifies nothing
    out_dry = io.StringIO()
    rc_dry = cli.main(
        ["cutover", "--sync-bridges", "--plugins-root", str(plugins_root), "--dry-run"],
        stdout=out_dry,
    )
    assert rc_dry == 0
    dry_payload = json.loads(out_dry.getvalue())
    assert dry_payload["mode"] == "sync_bridges"
    assert dry_payload["dry_run"] is True
    assert dry_payload["changed_count"] == 16
    assert "<!-- TRIGEM_BRIDGE_START -->" in concat_rule.read_text(encoding="utf-8")

    # Real run migrates all 15 owned SKILL.md files + concat-director AGENTS.md
    out_apply = io.StringIO()
    rc_apply = cli.main(
        ["cutover", "--sync-bridges", "--plugins-root", str(plugins_root)],
        stdout=out_apply,
    )
    assert rc_apply == 0
    apply_payload = json.loads(out_apply.getvalue())
    assert apply_payload["changed_count"] == 16
    assert apply_payload["missing_owned_plugins"] == []
    assert apply_payload["skipped_external_plugins"] == ["supabase"]
    assert apply_payload["skipped_legacy_plugins"] == sorted(LEGACY_DISABLED_PLUGINS)
    assert ext_skill.read_text(encoding="utf-8") == "# Supabase External\n"
    assert BRIDGE_START_MARKER in concat_rule.read_text(encoding="utf-8")
    assert "pentagem" in build_concat_rule_note()

    # Second run is 100% idempotent
    second = sync_owned_plugin_bridges(plugins_root, strict_inventory=True)
    assert second.changed_count == 0
    assert len(second.unchanged_files) == 15
    assert "supabase" in EXTERNAL_MARKETPLACE_PLUGINS
