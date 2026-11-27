# 23step Recorder Guidelines

- Lifecycle hooks bundled in `23step-recorder` automatically stream Antigravity session telemetry to 23step once a local `runs:write` key exists in `~/.config/23step-otel-key` or `STEP23_OTEL_KEY`.
- To sign in via browser OAuth 2.1 PKCE or check authentication status, run `23step login` (or `python3 "$PLUGIN_ROOT/scripts/step23_login.py"` / `--status`).
- Never print, echo, or commit `~/.config/23step-otel-key`, `STEP23_OTEL_KEY`, `STEP23_TOKEN`, or any `st_` API key.
