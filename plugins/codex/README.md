# 23step Plugin for OpenAI Codex

Connect OpenAI Codex to your existing [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**) over Streamable HTTP MCP.

This plugin ships **no lifecycle hooks** and executes **no local binaries**—it connects directly to `https://mcp.23step.com/mcp` to work with whatever data 23step already records.

## Setup

1. Create a 23step API key at [app.23step.com/app/account](https://app.23step.com/app/account?create=1&scopes=runs%3Aread+plugins%3Aread+plugins%3Acomment+plugins%3Atasks&name=codex-plugin).
2. Export `STEP23_MCP_KEY` in your shell profile before launching Codex:
   ```bash
   export STEP23_MCP_KEY="st_REPLACE_WITH_YOUR_KEY"
   ```
3. Add the marketplace and install `23step`:
   ```bash
   codex plugin marketplace add 23Step/23step-plugins
   ```
   Then run `/plugins` inside Codex and install **23step**.

## Included Components

- **MCP server:** `23step` (`https://mcp.23step.com/mcp` via `bearer_token_env_var: "STEP23_MCP_KEY"`)
- **Skills:** `inspect-run`, `resolve-plugin-tasks`, `query-lore-wiki`, `setup-23step`
