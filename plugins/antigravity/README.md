# 23step Plugin for Antigravity

Connect Antigravity to your [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, **ShipLog**, and **Aegis**) via native Streamable HTTP MCP with **OAuth 2.1**.

This plugin ships **no lifecycle hooks** and **no local binaries or scripts**—it connects directly to `https://mcp.23step.com/mcp` over Streamable HTTP and authenticates via Antigravity's built-in OAuth 2.1 sign-in flow (`https://app.23step.com/oauth/authorize`).

## Setup

1. Install the plugin from the Antigravity Agent Marketplace (or run `agy plugin install https://github.com/23Step/23step-plugins`).
2. Click **Sign in** on the **23step** plugin card to complete browser OAuth 2.1 authentication (no API keys or shell exports needed).
3. To also record new coding sessions from your machine or repositories, see [23step.com/getting-started](https://23step.com/getting-started).

## Included Components

- **MCP server:** `23step` (`https://mcp.23step.com/mcp`, Streamable HTTP + OAuth 2.1)
- **Skills:** `inspect-run`, `resolve-plugin-tasks`, `query-lore-wiki`, `setup-23step`
- **Rules:** `rules/AGENTS.md`
- **Brand asset:** `assets/logo.svg`
