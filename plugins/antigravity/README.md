# 23step Plugin for Antigravity

Connect Antigravity to your existing [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**) via MCP.

This plugin ships **no lifecycle hooks**—it only connects to `https://mcp.23step.com/mcp` using a zero-dependency Python standard-library stdio-to-Streamable-HTTP bridge (`scripts/mcp_bridge.py`) so Bearer authentication works reliably across both desktop and CLI Antigravity launches.

## Setup

1. Create a 23step API key at [app.23step.com/app/account](https://app.23step.com/app/account?create=1&scopes=runs%3Aread+plugins%3Aread+plugins%3Acomment+plugins%3Atasks&name=antigravity-plugin).
2. Either save it to `~/.config/23step/token` (works for both GUI and CLI launches):
   ```bash
   mkdir -p ~/.config/23step && chmod 700 ~/.config/23step
   printf '%s\n' 'st_REPLACE_WITH_YOUR_KEY' > ~/.config/23step/token
   chmod 600 ~/.config/23step/token
   ```
   Or export `STEP23_MCP_KEY` in your environment.
3. Install this plugin into `~/.gemini/config/plugins/23step` (or copy into `.agents/plugins/23step` for workspace scope, or install via the Antigravity Agent Marketplace once published).

## Included Components

- **MCP server:** `23step` (`https://mcp.23step.com/mcp` via `scripts/mcp_bridge.py`)
- **Skills:** `inspect-run`, `resolve-plugin-tasks`, `query-lore-wiki`, `setup-23step`
- **Rules:** `rules/AGENTS.md`
- **Brand asset:** `assets/logo.svg`
