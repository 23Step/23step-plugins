# 23step Recorder Plugin for Antigravity

Automatically record Antigravity session telemetry (prompts, tool calls, commands, thoughts, and responses) to [23step](https://23step.com) using bundled lifecycle hooks and browser OAuth login.

## Setup

```bash
agy plugin install ./plugins/antigravity-recorder
23step login
# Or run the bundled zero-dependency Python login CLI:
python3 ~/.gemini/config/plugins/23step-recorder/scripts/step23_login.py
```

Hooks fail open until authenticated and automatically deduplicate with `.agents/hooks.json` hooks installed by `hooks.sh`.
