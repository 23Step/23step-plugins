# 23step Extension for Gemini CLI

Connect Gemini CLI to your existing [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**) over Streamable HTTP MCP with native **MCP OAuth 2.1**.

This extension ships **no lifecycle hooks** and executes **no local binaries**—it connects directly to `https://mcp.23step.com/mcp` to work with whatever data 23step already records.

## Setup

1. Install directly from GitHub (uses the root `gemini-extension.json`):
   ```bash
   gemini extensions install https://github.com/23Step/23step-plugins
   ```
   Or link this folder locally during development:
   ```bash
   gemini extensions link ./plugins/gemini
   ```
2. Complete the browser **MCP OAuth 2.1** sign-in prompt on `https://app.23step.com` when connecting to `23step` (no manual API keys or shell exports are needed for interactive use).

## Included Components

- **MCP server:** `23step` (`https://mcp.23step.com/mcp` over Streamable HTTP via `httpUrl` + OAuth 2.1)
- **Context file:** `GEMINI.md`
- **Skills:** `inspect-run`, `resolve-plugin-tasks`, `query-lore-wiki`, `setup-23step`

## Recording New Sessions

This extension is intentionally hook-free. To automatically record Gemini CLI session telemetry (for 23step Cloud, Self-Hosted Docker, or 100% local `23step serve`), install the official [`23step` CLI](https://github.com/23Step/23step) (`brew install 23step/tap/23step` or `pip install 23step`) and run `23step hooks install --global gemini`, or follow [open.23step.com](https://open.23step.com) / [23step.com/getting-started](https://23step.com/getting-started).
