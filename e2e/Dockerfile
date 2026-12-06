# Standalone ephemeral E2E sandbox image for testing 23step plugins across all 5 harnesses:
#   - Claude Code CLI (`claude`)
#   - OpenAI Codex CLI (`codex`)
#   - Cursor Agent CLI (`cursor-agent` / `agent`)
#   - Gemini CLI (`gemini`)
#   - Antigravity CLI (`agy`)
#
# Runs as non-root `runner` (uid 1001) so every run starts inside a fresh container with
# zero leaked host config or state.
FROM node:26-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# 1. Core runtime tools (Python 3, git, curl, jq, sudo) + non-root `runner` user.
RUN set -eux; \
    apt-get update && apt-get install -y --no-install-recommends \
      bash \
      ca-certificates \
      curl \
      git \
      jq \
      python3 \
      sudo \
      tar \
      unzip \
    && rm -rf /var/lib/apt/lists/*; \
    if ! id -u runner >/dev/null 2>&1; then \
      useradd -m -u 1001 -s /bin/bash runner; \
    fi; \
    echo "runner ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/runner; \
    chmod 0440 /etc/sudoers.d/runner; \
    mkdir -p /workspace && chown -R runner:runner /workspace

# 2. Install Claude Code (`claude`), GitHub Copilot CLI (`copilot`), OpenAI Codex (`codex`), and Gemini CLI (`gemini`).
RUN set -eux; \
    npm install -g --no-audit --no-fund \
      @anthropic-ai/claude-code \
      @github/copilot \
      @openai/codex \
      @google/gemini-cli; \
    npm cache clean --force; \
    claude --version; \
    copilot --version; \
    codex --version; \
    gemini --version

# 3. Install Cursor Agent CLI (`cursor-agent` / `agent`) into /opt/cursor-cli.
RUN set -eux; \
    mkdir -p /opt/cursor-cli; \
    HOME=/opt/cursor-cli curl -fsSL https://cursor.com/install | HOME=/opt/cursor-cli bash; \
    chmod -R a+rX /opt/cursor-cli; \
    CURSOR_TARGET="$(readlink -f /opt/cursor-cli/.local/bin/cursor-agent || readlink -f /opt/cursor-cli/.local/bin/agent)"; \
    test -n "${CURSOR_TARGET}" -a -x "${CURSOR_TARGET}"; \
    ln -sf "${CURSOR_TARGET}" /usr/local/bin/cursor-agent; \
    ln -sf "${CURSOR_TARGET}" /usr/local/bin/agent; \
    cursor-agent --version

# 4. Install Antigravity CLI (`agy`) into /opt/agy-cli.
RUN set -eux; \
    mkdir -p /opt/agy-cli; \
    HOME=/opt/agy-cli curl -fsSL https://antigravity.google/cli/install.sh | HOME=/opt/agy-cli bash; \
    chmod -R a+rX /opt/agy-cli; \
    AGY_TARGET="$(find /opt/agy-cli -type f -name agy -perm -111 | head -n1)"; \
    test -n "${AGY_TARGET}" -a -x "${AGY_TARGET}"; \
    ln -sf "${AGY_TARGET}" /usr/local/bin/agy; \
    agy --version

USER runner
WORKDIR /workspace
ENTRYPOINT []
CMD ["python3", "/workspace/e2e/test_plugins_e2e.py"]
