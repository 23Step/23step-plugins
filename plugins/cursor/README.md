# 23step Plugin for Cursor

Connect Cursor to your existing [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**) over Streamable HTTP MCP with native **MCP OAuth 2.1**.

This plugin ships **no lifecycle hooks** and executes **no local binaries**—it connects directly to `https://mcp.23step.com/mcp` to work with whatever data 23step already records.

## Setup

1. Install **23step** from the Cursor Plugin Marketplace (or add `23Step/23step-plugins` as a personal/team marketplace).
2. Open **Cursor Settings › MCP**, click **Connect / Authenticate** on `23step`, and approve access in your browser on `https://app.23step.com`.
3. No manual API keys or environment variables are needed for interactive use.

## Included Components

- **MCP server:** `23step` (`https://mcp.23step.com/mcp`, Streamable HTTP + OAuth 2.1)
- **Skills:** `inspect-run`, `resolve-plugin-tasks`, `query-lore-wiki`, `setup-23step`
- **Rule:** `rules/23step.mdc` (progressive disclosure and untrusted-data fencing)

## Recording New Sessions

This plugin is intentionally hook-free. To automatically record Cursor agent telemetry to 23step, install `23step-recorder` from `23Step/23step-plugins` or follow [23step.com/getting-started](https://23step.com/getting-started).
