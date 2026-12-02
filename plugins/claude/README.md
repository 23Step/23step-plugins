# 23step Plugin for Claude Code

Connect Claude Code to your existing [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**) over Streamable HTTP MCP with native **MCP OAuth 2.1**.

This plugin ships **no lifecycle hooks** and executes **no local binaries**—it connects directly to `https://mcp.23step.com/mcp` to work with whatever data 23step already records.

## Setup

1. Install the plugin:
   - From the official Claude directory (`/plugin`), or
   - From the self-hosted marketplace:
     ```text
     /plugin marketplace add 23Step/23step-plugins
     /plugin install 23step@23step
     ```
2. Authenticate via MCP OAuth 2.1:
   - Run `/mcp` (or `/mcp auth 23step`) in Claude Code and approve access in your browser on `https://app.23step.com`.
   - No manual API keys or environment variables are needed for interactive use.

## Included Skills

- `inspect-run` — Progressive-disclosure run debugging (`get_run_summary` → `search_run_logs` / `inspect_step` → `get_step_image`)
- `resolve-plugin-tasks` — Triage and resolve Catch, Aegis, Attest, Lore, Stride, SchemaWatch, TestForge, and ShipLog findings
- `query-lore-wiki` — Search and read 23step Lore living engineering documentation
- `setup-23step` — Verify MCP OAuth 2.1 authentication, granted scopes, and connectivity

## Recording New Sessions

This plugin is intentionally hook-free. To automatically record Claude Code session telemetry (for 23step Cloud, Self-Hosted Docker, or 100% local `23step serve`), install the official [`23step` CLI](https://github.com/23Step/23step) (`brew install 23step/tap/23step` or `pip install 23step`) and run `23step hooks install --global claude`, or follow [open.23step.com](https://open.23step.com) / [23step.com/getting-started](https://23step.com/getting-started).
