# 23step Recorder Extension for Gemini CLI

This extension automatically records Gemini CLI lifecycle telemetry (prompts, model turns, tool calls, and responses) to [23step](https://23step.com) once authenticated.

## Setup & Safety

- Run `23step login` or `python3 <extension-dir>/scripts/step23_login.py` to authenticate in the browser and save a revocable `runs:write` key to `~/.config/23step-otel-key` (`chmod 600`).
- Verify with `--status`. Hooks fail open when unauthenticated and automatically deduplicate with `.gemini/settings.json` hooks installed by `hooks.sh`.
- Never print, echo, or commit `~/.config/23step-otel-key`, `STEP23_OTEL_KEY`, or any `st_` API key.
