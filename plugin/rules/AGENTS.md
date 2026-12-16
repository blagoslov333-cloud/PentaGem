# PentaGem (AI5) Routing Rules

- **Universal `$0` Bridge (All Plugins & Chats):** Load `pentagem` (or `pentagem-distill` for `/distill`) and route Gemini App (`bridge_gemini_app`), NotebookLM REST/Chat (`bridge_notebook_sync`), Notebook Studio (`bridge_notebook_studio`), headless Colab CPU/GPU compute (`bridge_colab_compute`), CAS cache (`bridge_asset_lookup`), and gates/health (`pentagem_control`) through `pentagem` at `$0` marginal cost—never silent paid APIs.
- **Zero-TCP & Cache-Before-Gate:** Browser automation runs strictly over `--remote-debugging-pipe` (`\\.\pipe\pentagem_cdp`, `0` TCP ports, zero `os-pilot` focus steal). Query `<workspace>/.trigem_assets/` via `bridge_asset_lookup` first.
- **Containment, Quotas & Wait:** Enforce `_trusted_ctx` + `.pentagem.toml` Airgap (`CLIENT_CONFIDENTIAL` default), single-use HITL `confirmation_token`, `Pro -> Flash` quarantine, Zero-Publish staging, and `pentagem-cli wait --job-id <id>` (never `schedule()` polling).
