# 23step Official Agent IDE Extensions & Skills

Official pure-MCP extensions and agent skills for **[23step](https://23step.com)** across **Claude Code**, **GitHub Copilot CLI**, **Cursor**, **OpenAI Codex**, **Gemini CLI**, and **Antigravity**.

This repository ships the zero-hook, zero-binary **`23step`** marketplace bundle so developers can connect any supported coding agent directly to `https://mcp.23step.com/mcp` via native **MCP OAuth 2.1** and immediately inspect recorded runs, logs, diffs, screenshots, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**).

> **Looking to record sessions (Cloud, Self-Hosted Docker, or 100% Local)?**
> Telemetry recording hooks, local `23step serve`, headless browser CDP capture, and the floating Overlay HUD all ship in the official Apache-2.0 [`23step` CLI](https://github.com/23Step/23step):
> ```bash
> brew install 23step/tap/23step   # or: pip install 23step
> 23step hooks install --global claude cursor codex gemini antigravity
> ```
> See [open.23step.com](https://open.23step.com) (100% local & Docker self-host) or [23step.com/getting-started](https://23step.com/getting-started) (23step Cloud).
> For hook-based plugin marketplace and enterprise MDM distribution (`23step-recorder`), see [`23Step/23step-marketplace`](https://github.com/23Step/23step-marketplace).

## Supported Harnesses (`23step` — Pure MCP + Skills, Zero Hooks)

| Harness | Bundle Path | Root Catalog / Entry | Install Command |
| :--- | :--- | :--- | :--- |
| **Claude Code** | [`plugins/claude/`](plugins/claude/) | `.claude-plugin/marketplace.json` | `/plugin marketplace add 23Step/23step-plugins` → `/plugin install 23step@23step` |
| **GitHub Copilot CLI** | [`plugins/copilot/`](plugins/copilot/) | `.github/plugin/marketplace.json` | `copilot plugin marketplace add 23Step/23step-plugins` → `copilot plugin install 23step@23step` |
| **Cursor** | [`plugins/cursor/`](plugins/cursor/) | `.cursor-plugin/marketplace.json` | Add `23Step/23step-plugins` as a marketplace → install `23step` |
| **OpenAI Codex** | [`plugins/codex/`](plugins/codex/) | `.agents/plugins/marketplace.json` | `codex plugin marketplace add 23Step/23step-plugins` → `codex plugin add 23step@23step` |
| **Gemini CLI** | [`plugins/gemini/`](plugins/gemini/) | `gemini-extension.json` (root) | `gemini extensions install https://github.com/23Step/23step-plugins` |
| **Antigravity** | [`plugins/antigravity/`](plugins/antigravity/) | Self-contained bundle | `agy plugin install ./plugins/antigravity` or Agent Marketplace |

## Authentication (Native MCP OAuth 2.1)

All five bundles connect directly over Streamable HTTP to `https://mcp.23step.com/mcp` using **MCP OAuth 2.1** (RFC 9728 Protected Resource Metadata, RFC 8414 Authorization Server Metadata on `https://app.23step.com`, mandatory PKCE `S256`, RFC 8707 audience binding, CIMD, and constrained DCR):

- **Interactive harnesses:** Click **Sign in / Authenticate** (or run `/mcp auth 23step`) to approve scopes in your browser.
- **Headless / CI fallback:** `https://mcp.23step.com/mcp` also accepts scoped `st_` API keys (`Authorization: Bearer $STEP23_MCP_KEY`).

## Included Skills

Shared across all 5 harnesses via [`shared/skills/`](shared/skills/):

- `inspect-run` — Progressive-disclosure debugging and cross-agent handoff (`<400` tokens)
- `resolve-plugin-tasks` — Triage and resolve open Session Marketplace plugin tasks
- `query-lore-wiki` — Search and consult 23step Lore living engineering wiki pages
- `setup-23step` — Verify MCP OAuth 2.1 connectivity and point users to the `23step` CLI for recording (Cloud, Self-Hosted Docker, or Local)

## Development & Validation

Sync shared skills/assets across all 5 bundles and validate:

```bash
python3 scripts/sync_and_validate.py --sync
python3 -W error -m unittest discover -s tests -v
```

### Ephemeral E2E Container (`step23-plugins-e2e`)

Run isolated end-to-end validation across all five real harness CLIs (`claude`, `codex`, `cursor-agent`, `gemini`, and `agy`) inside a fresh ephemeral Docker container:

```bash
./e2e/run.sh          # Validate all 5 pure-MCP bundles hermetically
./e2e/run.sh --build  # Rebuild container image first
```

## License

[MIT](LICENSE)
