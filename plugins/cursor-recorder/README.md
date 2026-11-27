# 23step Recorder Plugin for Cursor

Automatically record Cursor agent telemetry (prompts, shell executions, MCP tool calls, edits, thoughts, and responses) to [23step](https://23step.com) using bundled lifecycle hooks and cross-hook deduplication.

## Setup

1. Install `23step-recorder` from the `23Step/23step-plugins` marketplace in Cursor.
2. Sign in via browser OAuth 2.1 PKCE login to save a revocable `runs:write` key to `~/.config/23step-otel-key` (`chmod 600`):
   ```bash
   23step login
   # Or run the bundled zero-dependency Python login CLI:
   python3 "${CURSOR_PLUGIN_ROOT}/scripts/step23_login.py"
   ```
3. Check status with `--status`. Hooks fail open if unauthenticated and deduplicate automatically if the repository also has `.cursor/hooks.json` installed by `hooks.sh`.
