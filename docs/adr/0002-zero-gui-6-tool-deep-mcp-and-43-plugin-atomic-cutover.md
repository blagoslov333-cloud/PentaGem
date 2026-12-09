# 0002. Zero-GUI Six-Tool Deep MCP Surface and 43-Plugin Atomic Cutover

PentaGem ships with zero graphical UI panels (retiring HTML MCP App Cockpits) and operates 100% through Headless CLI and automatic chat/skill routing across all 43 Antigravity plugins within the `< 10,000` always-on rule token budget. In pure Python 3.12+, a 50-line stateless `stdio` proxy in `mcp_config.json` bridges Antigravity to `pentagemd` and exposes a six-tool deep-module interface: four signature-compatible `bridge_*` aliases (`bridge_gemini_app`, `bridge_notebook_studio`, `bridge_notebook_sync`, `bridge_asset_lookup`) plus `bridge_colab_compute` and `pentagem_control`, enabling an atomic cutover that disables `trigem` and `colab-mcp` only after all five Windows 11 preflight probes pass.

## Considered Options

- **Three-mode HTML MCP App Side-Pane Cockpit**: Rejected because all day-to-day workflows run directly through chat and plugin skills; dropping GUI code eliminates bundle maintenance and UI drift.
- **Granular 16+ CRUD MCP toolset or Rust supervisor binary**: Rejected to keep LLM tool context compact, hide lifecycle/cleanup invariants inside deep modules, and avoid maintaining a second Rust/Cargo build toolchain alongside Python 3.12.
- **In-place refactor inside live `TriGem` or permanent dual-plugin coexistence**: Rejected to avoid breaking active 43-plugin workflows during development or competing over Chrome sessions and rule token budgets.
