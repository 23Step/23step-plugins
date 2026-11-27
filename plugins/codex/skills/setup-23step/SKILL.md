---
name: setup-23step
description: Configure and verify the 23step MCP connection (OAuth 2.1 sign-in or headless API key fallback) and guide users who also want to enable 23step session recording. Use when 23step MCP tools fail with authentication errors or when the user asks how to set up or test the 23step plugin.
---

# Set Up & Verify the 23step Plugin

This plugin connects your coding agent to the hosted 23step MCP server (`https://mcp.23step.com/mcp`) using **MCP OAuth 2.1** (PKCE `S256`, RFC 9728 Protected Resource Metadata, CIMD & DCR) without installing any plugin lifecycle hooks.

## 1. Sign in with MCP OAuth 2.1 (Recommended)

When your harness connects to `https://mcp.23step.com/mcp`, it receives an OAuth 2.1 `401` challenge pointing to `https://mcp.23step.com/.well-known/oauth-protected-resource` and launches a browser sign-in flow on `https://app.23step.com/oauth/authorize`:

- **Antigravity:** Open the **23step** plugin card in Plugins Manager and click **Sign in**.
- **Claude Code:** Run `/mcp` (or `/mcp auth 23step`) and approve access in the browser.
- **Cursor:** Open **Cursor Settings › MCP**, click **Connect / Authenticate** on `23step`, and approve access in the browser.
- **OpenAI Codex / Gemini CLI:** Accept the browser OAuth prompt when connecting to `23step`.

No manual API keys or shell exports are required for interactive use.

## 2. Verify connectivity

Call `get_run_summary(limit=3)` (and `get_plugin_summary(plugin="all", limit=3)` if plugin scopes were granted):
- **Success:** Report the number of accessible runs/reports and offer next steps (`inspect-run`, `resolve-plugin-tasks`, or `query-lore-wiki`).
- **`401` / not signed in:** Trigger the harness's OAuth sign-in flow (above).
- **`403` / missing scope:** Re-authorize with `runs:read`, `plugins:read`, `plugins:comment`, and `plugins:tasks`.

## 3. Headless / CI fallback (API key)

For non-interactive CI containers or older clients without browser OAuth support, `https://mcp.23step.com/mcp` also accepts scoped `st_` org API keys via `Authorization: Bearer <key>`:

1. Create a scoped key at:
   `https://app.23step.com/app/account?create=1&scopes=runs%3Aread+plugins%3Aread+plugins%3Acomment+plugins%3Atasks&name=23step-plugin`
2. Export `STEP23_MCP_KEY` (never print or commit its value) or store it in `~/.config/23step/token` (`chmod 600`).

## 4. Recording new sessions

This `23step` MCP plugin intentionally ships **no hooks** so it stays lightweight and read/review-focused. To record coding-agent telemetry automatically, install the companion **`23step-recorder`** plugin from `23Step/23step-plugins` and sign in with `23step login` (or `python3 <recorder-plugin>/scripts/step23_login.py`), or follow `https://23step.com/getting-started`.
