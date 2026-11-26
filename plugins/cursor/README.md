# 23step Plugin for Cursor

Connect Cursor to your existing [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**) over Streamable HTTP MCP.

This plugin ships **no lifecycle hooks** and executes **no local binaries**—it connects directly to `https://mcp.23step.com/mcp` to work with whatever data 23step already records.

## Setup

1. Create a 23step API key at [app.23step.com/app/account](https://app.23step.com/app/account?create=1&scopes=runs%3Aread+plugins%3Aread+plugins%3Acomment+plugins%3Atasks&name=cursor-plugin).
2. Export `STEP23_MCP_KEY` in the environment that launches Cursor:
   ```bash
   export STEP23_MCP_KEY="st_REPLACE_WITH_YOUR_KEY"
   ```
3. Install from the Cursor Plugin Marketplace (or add `23Step/23step-plugins` as a personal/team marketplace).

## Included Components

- **MCP server:** `23step` (`https://mcp.23step.com/mcp`)
- **Skills:** `inspect-run`, `resolve-plugin-tasks`, `query-lore-wiki`, `setup-23step`
- **Rule:** `rules/23step.mdc` (progressive disclosure and untrusted-data fencing)
