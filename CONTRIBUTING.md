# Contributing to PentaGem

Thank you for your interest in contributing to **PentaGem (AI⁵)**!

## Development Setup

1. Clone the repository and install in editable mode with dev dependencies (Python 3.12+ required):

   ```bash
   git clone https://github.com/blagoslov333-cloud/pentagem.git
   cd pentagem
   python -m pip install -e ".[dev]"
   ```

2. Run all verification checks locally before opening a pull request:

   ```bash
   ruff check .
   pytest -v -m "not hitl"
   ```

## Architectural & Quality Standards

- **Zero-GUI & Six-Tool Deep MCP Surface:** Keep the MCP interface focused on the 6 deep tools (`bridge_gemini_app`, `bridge_notebook_studio`, `bridge_notebook_sync`, `bridge_asset_lookup`, `bridge_colab_compute`, `pentagem_control`) and headless `pentagem-cli` workflows.
- **Fail-Closed Security & Zero-TCP Invariants:** Never bypass `ContextAttestationVerifier`, `AirgapPolicyLoader`, `DlpScrubber`, or DPAPI sealing. Do not expose unauthenticated loopback TCP debugging ports or inject user OAuth tokens into Colab VMs.
- **Cross-Platform Testability:** Keep core modules importable on Linux, macOS, and Windows (deferring Win32-only `ctypes.windll` / `ctypes.wintypes` usage behind runtime guards or port interfaces), and mark live external/Win32-only integration tests appropriately (`@pytest.mark.hitl` or `sys.platform != "win32"`).
- **No Secret or Personal Path Leakage:** Never commit `.env`, `credentials.json`, `token*.json`, `*.dpapi`, `*.db`, personal emails, or machine-specific absolute paths.
- **Line Length & Style:** Follow `pyproject.toml` Ruff rules (`E`, `F`, `I`, `UP`, `B`, max line length `100`).

## Pull Request Checklist

- [ ] `ruff check .` passes with zero warnings or errors.
- [ ] `pytest -v -m "not hitl"` passes without regressions.
- [ ] Security boundaries, `.formal/invariants.lock`, and `SPEC_AUDIT.md` remain intact.
