# 23step Official Plugins

Official plugins and extensions for **[23step](https://23step.com)** across **Claude Code**, **Cursor**, **OpenAI Codex**, **Gemini CLI**, and **Antigravity**.

Each bundle connects your coding agent to the hosted 23step MCP server (`https://mcp.23step.com/mcp`) and adds reusable skills for inspecting recorded runs, logs, diffs, screenshots, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**).

> **Zero plugin hooks:** None of these plugins ship lifecycle hooks or download local binaries. They strictly work with whatever session data 23step already records. To record new sessions from your machine or repositories, see [23step.com/getting-started](https://23step.com/getting-started).

## Supported Harnesses

| Harness | Bundle Path | Root Catalog / Entry | Install Command |
| :--- | :--- | :--- | :--- |
| **Claude Code** | [`plugins/claude/`](plugins/claude/) | `.claude-plugin/marketplace.json` | `/plugin marketplace add 23Step/23step-plugins` → `/plugin install 23step@23step` |
| **Cursor** | [`plugins/cursor/`](plugins/cursor/) | `.cursor-plugin/marketplace.json` | Add `23Step/23step-plugins` as a marketplace or install from Cursor Marketplace |
| **OpenAI Codex** | [`plugins/codex/`](plugins/codex/) | `.agents/plugins/marketplace.json` | `codex plugin marketplace add 23Step/23step-plugins` → `/plugins` |
| **Gemini CLI** | [`plugins/gemini/`](plugins/gemini/) | `gemini-extension.json` (root) | `gemini extensions install https://github.com/23Step/23step-plugins` |
| **Antigravity** | [`plugins/antigravity/`](plugins/antigravity/) | Self-contained bundle | Install `plugins/antigravity` into `~/.gemini/config/plugins/23step` or Agent Marketplace |

## Authentication (MCP OAuth 2.1)

All five bundles connect directly over Streamable HTTP to `https://mcp.23step.com/mcp` using **MCP OAuth 2.1** (RFC 9728 Protected Resource Metadata, RFC 8414 Authorization Server Metadata on `https://app.23step.com`, mandatory PKCE `S256`, RFC 8707 audience binding, CIMD, and constrained DCR):

- **Interactive harnesses (Antigravity, Claude Code, Cursor, Codex, Gemini CLI):** Click **Sign in / Authenticate** (or run `/mcp auth 23step`) to approve scopes in your browser—no manual API keys or `.zshrc` edits required.
- **Headless / CI fallback:** `https://mcp.23step.com/mcp` continues to accept scoped `st_` org API keys (`Authorization: Bearer $STEP23_MCP_KEY`) created at [app.23step.com/app/account](https://app.23step.com/app/account?create=1&scopes=runs%3Aread+plugins%3Aread+plugins%3Acomment+plugins%3Atasks&name=23step-plugin).

## Included Skills (Shared Across All 5 Harnesses)

Canonical sources live in [`shared/skills/`](shared/skills/) and are synced into every harness bundle:

- **`inspect-run`** — Progressive-disclosure debugging and handoff (`get_run_summary` → `search_run_logs` / `inspect_step` → `get_step_image`).
- **`resolve-plugin-tasks`** — Triage and resolve open tasks across Catch, Aegis, Attest, Lore, Stride, SchemaWatch, TestForge, and ShipLog (`get_plugin_summary` → `inspect_plugin_doc` → `comment_plugin` / `complete_plugin_task`).
- **`query-lore-wiki`** — Search and consult 23step Lore living engineering wiki pages grounded in past sessions.
- **`setup-23step`** — Configure `STEP23_MCP_KEY`, verify scopes, and test MCP connectivity.

## Launching in Official Directories

Once this repository is flipped from **private** to **public** (`https://github.com/23Step/23step-plugins`):

1. **Claude Code (`claude-plugins-official`):**
   - Run `claude plugin validate ./plugins/claude` locally.
   - Submit `23Step/23step-plugins` (`plugins/claude`) at [claude.ai/directory/manage](https://claude.ai/directory/manage).
2. **Cursor Plugin Marketplace:**
   - Submit `23Step/23step-plugins` (`plugins/cursor` / `.cursor-plugin/marketplace.json`) via Cursor's marketplace submission flow, or register in Cursor Team Marketplaces immediately.
3. **OpenAI Codex Directory:**
   - Users can immediately run `codex plugin marketplace add 23Step/23step-plugins`; submit `plugins/codex` to OpenAI's public plugin directory when publishing officially.
4. **Gemini CLI Extension Gallery:**
   - Users can immediately run `gemini extensions install https://github.com/23Step/23step-plugins`; submit the public repo URL to [geminicli.com/extensions](https://geminicli.com/extensions).
5. **Antigravity Agent Marketplace:**
   - Package and submit [`plugins/antigravity/`](plugins/antigravity/) (contains `plugin.json`, `mcp_config.json`, `scripts/mcp_bridge.py`, `rules/AGENTS.md`, `skills/`, and `assets/logo.svg`).

## Development & Validation

Edit shared skills, brand assets, or the Antigravity MCP bridge under `shared/`, then sync and validate all five bundles:

```bash
python3 scripts/sync_and_validate.py --sync
python3 -m unittest discover -s tests -v
```

### Ephemeral E2E Container (`step23-plugins-e2e`)

Run full isolated end-to-end tests against all five real harness CLIs (`claude`, `codex`, `cursor-agent`, `gemini`, and `agy`) inside a fresh ephemeral Docker container:

```bash
# Build step23-plugins-e2e:latest (if needed) and run all 5 harness checks hermetically
./e2e/run.sh

# Force rebuild image or test a single harness
./e2e/run.sh --build
./e2e/run.sh claude

# Also test against live 23step MCP (or a local 23step server at host.docker.internal)
STEP23_MCP_KEY="st_YOUR_KEY" ./e2e/run.sh
STEP23_MCP_KEY="st_YOUR_KEY" STEP23_MCP_URL="http://host.docker.internal:8080/mcp" ./e2e/run.sh live
```

## License

[MIT](LICENSE)
