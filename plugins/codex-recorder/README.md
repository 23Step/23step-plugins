# 23step Recorder Plugin for OpenAI Codex

Automatically record OpenAI Codex session telemetry (prompts, tool calls, commands, and responses) to [23step](https://23step.com) via bundled lifecycle hooks and browser OAuth login.

## Setup

```bash
codex plugin marketplace add 23Step/23step-plugins
codex plugin add 23step-recorder@23step
```

Open `/hooks` in Codex to review and trust the plugin hooks, then sign in once via the browser login CLI:

```bash
23step login
# Or run the bundled zero-dependency Python login CLI:
python3 "${CODEX_PLUGIN_ROOT}/scripts/step23_login.py"
```

Hooks fail open when no write key is present and deduplicate automatically alongside `.codex/hooks.json` installs from `hooks.sh`.
