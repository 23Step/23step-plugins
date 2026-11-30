# 23step Recorder Extension for Gemini CLI

Automatically record Gemini CLI session telemetry (prompts, model turns, tool calls, and responses) to [23step](https://23step.com) using bundled extension hooks and browser OAuth login.

## Setup

```bash
gemini extensions install https://github.com/23Step/23step-gemini-recorder
# Or link locally from this monorepo during development:
# gemini extensions link ./plugins/gemini-recorder

23step login
# Or run the bundled zero-dependency Python login CLI:
python3 ~/.gemini/extensions/23step-recorder/scripts/step23_login.py
```

Hooks fail open until authenticated and deduplicate automatically alongside `.gemini/settings.json` hooks from `hooks.sh`.
