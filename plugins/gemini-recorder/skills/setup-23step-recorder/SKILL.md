---
name: setup-23step-recorder
description: Sign in to 23step via the browser login CLI and verify that the 23step-recorder plugin is uploading session telemetry events. Use when setting up 23step session recording, fixing missing runs, or checking recorder authentication status.
---

# Set Up & Verify 23step Recorder

The **`23step-recorder`** plugin ships lifecycle hooks that stream coding-agent telemetry (prompts, tool calls, commands, thoughts, responses, and diffs) to `https://api.23step.com/v1/traces`. Hooks fail open and stay silent until a local `runs:write` key is configured.

## 1. Check current authentication status

Run the bundled login CLI (or `23step login --status` if the `23step` binary is installed):

```bash
# Using the 23step CLI if installed:
23step login --status

# Or using the script bundled inside this plugin:
python3 "<plugin-root>/scripts/step23_login.py" --status
```

- **Exit 0:** A valid `runs:write` key is configured and accepted by `/v1/traces`.
- **Exit 1:** No key is saved yet (or the key was revoked). Continue to Step 2.

## 2. Sign in via browser login CLI (Recommended)

Launch the loopback OAuth 2.1 PKCE browser login flow:

```bash
# Using the 23step CLI if installed:
23step login

# Or using the bundled zero-dependency Python login CLI:
python3 "<plugin-root>/scripts/step23_login.py"
```

This opens `https://app.23step.com/oauth/authorize` in the user's browser, requests `runs:write` consent, creates a revocable machine key in **Account › API keys**, and saves it atomically to `~/.config/23step-otel-key` (`chmod 600`) without printing the secret.

- **Remote / SSH / headless terminal:** pass `--no-browser`, open the printed authorization URL manually, and complete approval.
- **CI / ephemeral containers:** export `STEP23_OTEL_KEY` (never print or commit its value).

## 3. Coexisting with repository or global `hooks.sh`

`step23_otel.py` performs atomic cross-hook event deduplication (`claim_cross_hook_event`). If a repository also checks in `.agents/hooks.json`, `.claude/settings.json`, `.cursor/hooks.json`, `.codex/hooks.json`, or `.gemini/settings.json`, both hooks can remain enabled safely without duplicating runs or events.

## 4. Safety

Never print, echo, log, or commit `~/.config/23step-otel-key`, `STEP23_OTEL_KEY`, `STEP23_TOKEN`, or any `st_` API key.
