# 23step Recorder Plugin for Claude Code

Automatically record Claude Code session telemetry—including user prompts, tool calls, commands, thoughts, and final responses—to [23step](https://23step.com) using bundled lifecycle hooks and atomic cross-hook deduplication.

This companion plugin is separated from the pure-MCP `23step` inspection plugin so teams can opt into telemetry recording independently. Hooks fail open and remain silent until you sign in.

## Install

```text
/plugin marketplace add 23Step/23step-plugins
/plugin install 23step-recorder@23step
```

## Browser Login Setup

Sign in once via the browser OAuth 2.1 PKCE login CLI to mint a revocable `runs:write` key and save it to `~/.config/23step-otel-key` (`chmod 600`):

```bash
23step login
# Or run the zero-dependency script bundled with this plugin:
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/step23_login.py"
```

Verify status at any time with `23step login --status` or `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/step23_login.py" --status`.

## Coexisting with Repository Hooks

If a repository already checks in `.claude/settings.json` hooks installed by `hooks.sh`, `step23_otel.py` deduplicates identical hook payloads across distinct script paths automatically so runs are never double-recorded.
