# 23step Extension for Gemini CLI

Connect Gemini CLI to your existing [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**) over Streamable HTTP MCP.

This extension ships **no lifecycle hooks** and executes **no local binaries**—it connects directly to `https://mcp.23step.com/mcp` to work with whatever data 23step already records.

## Setup

1. Create a 23step API key at [app.23step.com/app/account](https://app.23step.com/app/account?create=1&scopes=runs%3Aread+plugins%3Aread+plugins%3Acomment+plugins%3Atasks&name=gemini-cli-extension).
2. Export `STEP23_MCP_KEY` in your shell profile before launching `gemini`:
   ```bash
   export STEP23_MCP_KEY="st_REPLACE_WITH_YOUR_KEY"
   ```
3. Install directly from GitHub (uses the root `gemini-extension.json`):
   ```bash
   gemini extensions install https://github.com/23Step/23step-plugins
   ```
   Or link this folder locally during development:
   ```bash
   gemini extensions link ./plugins/gemini
   ```

## Included Components

- **MCP server:** `23step` (`https://mcp.23step.com/mcp` over Streamable HTTP via `httpUrl`)
- **Context file:** `GEMINI.md`
- **Skills:** `inspect-run`, `resolve-plugin-tasks`, `query-lore-wiki`, `setup-23step`
