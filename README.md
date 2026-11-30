# 23step Official Plugins

Official plugins and extensions for **[23step](https://23step.com)** across **Claude Code**, **Cursor**, **OpenAI Codex**, **Gemini CLI**, and **Antigravity**.

This repository ships **two separate plugin bundles** so teams can adopt MCP inspection and telemetry recording independently:

1. **`23step` (Pure MCP + OAuth 2.1, zero hooks):** Connects your coding agent to `https://mcp.23step.com/mcp` with reusable skills for inspecting recorded runs, logs, diffs, screenshots, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**). Ships **no lifecycle hooks** and executes **no local binaries** for fast public directory review.
2. **`23step-recorder` (Opt-in Telemetry Recorder):** Ships lifecycle hooks (`step23_otel.py` / `cursor_step23_otel.py`) and a zero-dependency **browser OAuth 2.1 PKCE login CLI** (`step23_login.py`, matching `23step login`) to stream coding-agent telemetry to `https://api.23step.com/v1/traces`. Hooks fail open when unauthenticated and deduplicate automatically alongside repository/global `hooks.sh` installs.

## Supported Harnesses

### 1. `23step` — MCP Inspection & Session Marketplace (Zero Hooks)

| Harness | Bundle Path | Root Catalog / Entry | Install Command |
| :--- | :--- | :--- | :--- |
| **Claude Code** | [`plugins/claude/`](plugins/claude/) | `.claude-plugin/marketplace.json` | `/plugin marketplace add 23Step/23step-plugins` → `/plugin install 23step@23step` |
| **Cursor** | [`plugins/cursor/`](plugins/cursor/) | `.cursor-plugin/marketplace.json` | Add `23Step/23step-plugins` as a marketplace → install `23step` |
| **OpenAI Codex** | [`plugins/codex/`](plugins/codex/) | `.agents/plugins/marketplace.json` | `codex plugin marketplace add 23Step/23step-plugins` → `codex plugin add 23step@23step` |
| **Gemini CLI** | [`plugins/gemini/`](plugins/gemini/) | `gemini-extension.json` (root) | `gemini extensions install https://github.com/23Step/23step-plugins` |
| **Antigravity** | [`plugins/antigravity/`](plugins/antigravity/) | Self-contained bundle | `agy plugin install ./plugins/antigravity` or Agent Marketplace |

### 2. `23step-recorder` — Telemetry Recording Hooks + Browser Login CLI

| Harness | Bundle Path | Install Command |
| :--- | :--- | :--- |
| **Claude Code** | [`plugins/claude-recorder/`](plugins/claude-recorder/) | `/plugin install 23step-recorder@23step` |
| **Cursor** | [`plugins/cursor-recorder/`](plugins/cursor-recorder/) | Install `23step-recorder` from the `23Step/23step-plugins` marketplace |
| **OpenAI Codex** | [`plugins/codex-recorder/`](plugins/codex-recorder/) | `codex plugin add 23step-recorder@23step` (then trust in `/hooks`) |
| **Gemini CLI** | [`plugins/gemini-recorder/`](plugins/gemini-recorder/) | `gemini extensions install https://github.com/23Step/23step-gemini-recorder` |
| **Antigravity** | [`plugins/antigravity-recorder/`](plugins/antigravity-recorder/) | `agy plugin install ./plugins/antigravity-recorder` |

## Authentication

### MCP Plugin (`23step`): Native MCP OAuth 2.1

All five `23step` bundles connect directly over Streamable HTTP to `https://mcp.23step.com/mcp` using **MCP OAuth 2.1** (RFC 9728 Protected Resource Metadata, RFC 8414 Authorization Server Metadata on `https://app.23step.com`, mandatory PKCE `S256`, RFC 8707 audience binding, CIMD, and constrained DCR):

- **Interactive harnesses:** Click **Sign in / Authenticate** (or run `/mcp auth 23step`) to approve scopes in your browser.
- **Headless / CI fallback:** `https://mcp.23step.com/mcp` also accepts scoped `st_` API keys (`Authorization: Bearer $STEP23_MCP_KEY`).

### Recorder Plugin (`23step-recorder`): Browser Login CLI

Run the browser OAuth 2.1 PKCE login CLI once to mint a revocable `runs:write` key and save it atomically to `~/.config/23step-otel-key` (`chmod 600`):

```bash
# If the 23step binary is installed:
23step login

# Or run the zero-dependency Python login CLI bundled inside every 23step-recorder plugin:
python3 <recorder-plugin-dir>/scripts/step23_login.py

# Check authentication status without printing any secret:
python3 <recorder-plugin-dir>/scripts/step23_login.py --status
```

Hooks automatically deduplicate (`claim_cross_hook_event`) if a repository also installs hooks via [23step.com/getting-started](https://23step.com/getting-started) (`hooks.sh`).

## Included Skills

- **`23step` (shared across all 5 harnesses via [`shared/skills/`](shared/skills/)):**
  - `inspect-run` — Progressive-disclosure debugging and handoff
  - `resolve-plugin-tasks` — Triage and resolve open Session Marketplace plugin tasks
  - `query-lore-wiki` — Search and consult 23step Lore living engineering wiki pages
  - `setup-23step` — Verify MCP OAuth 2.1 connectivity and scopes
- **`23step-recorder` (shared across all 5 harnesses via [`shared/recorder-skills/`](shared/recorder-skills/)):**
  - `setup-23step-recorder` — Run the browser login CLI, verify `/v1/traces` auth status, and troubleshoot recording

## Development & Validation

Sync canonical hook scripts from a sibling `23Step.com` checkout, sync all 10 bundles (5 MCP + 5 recorder), and validate:

```bash
python3 scripts/sync_and_validate.py --sync --from-core ../23Step.com
python3 -W error -m unittest discover -s tests -v
```

### Ephemeral E2E Container (`step23-plugins-e2e`)

Run full isolated end-to-end tests against all five real harness CLIs (`claude`, `codex`, `cursor-agent`, `gemini`, and `agy`) inside a fresh ephemeral Docker container:

```bash
# Run all 5 MCP + recorder plugin checks hermetically
./e2e/run.sh

# Force rebuild image or test a single harness
./e2e/run.sh --build
./e2e/run.sh claude

# Also test against live 23step MCP + live telemetry upload & readback
STEP23_MCP_KEY="st_YOUR_KEY" ./e2e/run.sh live
```

## License

[MIT](LICENSE)
