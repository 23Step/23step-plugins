---
name: setup-23step
description: Configure and verify the 23step MCP connection (API key, scopes, and connectivity check) and guide users who also want to enable 23step session recording. Use when 23step MCP tools fail with authentication errors or when the user asks how to set up or test the 23step plugin.
---

# Set Up & Verify the 23step Plugin

This plugin connects your coding agent to the hosted 23step MCP server (`https://mcp.23step.com/mcp`) to read whatever sessions, runs, screenshots, and Session Marketplace plugin reports 23step already records—without installing any plugin lifecycle hooks.

## 1. Check whether an API key is configured

Never print or commit the value of an API key. Only check whether it is present:
- Environment variable: `STEP23_MCP_KEY` (supported by all harnesses)
- Optional key files (supported by the Antigravity bridge): `~/.config/23step/mcp-key`, `~/.config/23step/token`, or `~/.config/23step-otel-key`

## 2. Create a scoped 23step API key

Direct the user to create an API key at:
- **Read runs + Session Marketplace plugins (recommended):**
  `https://app.23step.com/app/account?create=1&scopes=runs%3Aread+plugins%3Aread+plugins%3Acomment+plugins%3Atasks&name=23step-plugin`
- **Read-only runs:**
  `https://app.23step.com/app/account?create=1&scopes=runs%3Aread&name=23step-mcp`
- Add `runs:write` if you also want the agent to call `annotate_run`, `set_run_prompt`, or `record_command`.

Have the user export the key in their shell profile (for example `~/.zshrc` or `~/.bashrc`) and restart the harness:

```bash
export STEP23_MCP_KEY="st_REPLACE_WITH_YOUR_KEY"
```

For Antigravity, users can alternatively save the key to `~/.config/23step/token` (`chmod 600 ~/.config/23step/token`) so it works across desktop launches without shell exports.

## 3. Verify connectivity

Call `get_run_summary(limit=3)` (and `get_plugin_summary(plugin="all", limit=3)` if plugin scopes were granted):
- **Success:** Report the number of accessible runs/reports and offer next steps (`inspect-run`, `resolve-plugin-tasks`, or `query-lore-wiki`).
- **`401` / missing key:** Confirm `STEP23_MCP_KEY` is exported in the environment that launched the harness, then restart the harness.
- **`403` / missing scope:** Confirm the key includes `runs:read` (and `plugins:read` for Session Marketplace reports).

## 4. Recording new sessions

This plugin only connects to 23step data via MCP—it intentionally ships **no hooks**. If the user has not yet configured 23step recording for their machine or repository, point them to `https://23step.com/getting-started`.
