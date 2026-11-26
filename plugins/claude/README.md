# 23step Plugin for Claude Code

Connect Claude Code to your existing [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**) over Streamable HTTP MCP.

This plugin ships **no lifecycle hooks** and executes **no local binaries**—it connects directly to `https://mcp.23step.com/mcp` to work with whatever data 23step already records.

## Setup

1. Create a 23step API key at [app.23step.com/app/account](https://app.23step.com/app/account?create=1&scopes=runs%3Aread+plugins%3Aread+plugins%3Acomment+plugins%3Atasks&name=claude-code-plugin) (include `runs:read`, plus `plugins:read`, `plugins:comment`, `plugins:tasks`, or `runs:write` as needed).
2. Export it in your shell profile before launching Claude Code:
   ```bash
   export STEP23_MCP_KEY="st_REPLACE_WITH_YOUR_KEY"
   ```
3. Install the plugin:
   - From this marketplace:
     ```text
     /plugin marketplace add 23Step/23step-plugins
     /plugin install 23step@23step
     ```
   - Or from the official Claude directory once published (`/plugin`).

## Included Skills

- `inspect-run` — Progressive-disclosure run debugging (`get_run_summary` → `search_run_logs` / `inspect_step` → `get_step_image`)
- `resolve-plugin-tasks` — Triage and resolve Catch, Aegis, Attest, Lore, Stride, SchemaWatch, TestForge, and ShipLog findings
- `query-lore-wiki` — Search and read 23step Lore living engineering documentation
- `setup-23step` — Verify `STEP23_MCP_KEY`, scopes, and MCP connectivity
