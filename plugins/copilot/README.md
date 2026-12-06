# 23step — GitHub Copilot CLI Plugin (Pure MCP + Skills)

Connect GitHub Copilot CLI to your existing [23step](https://23step.com) runs, screenshots, logs, and Session Marketplace reports (**Catch**, **Aegis**, **Attest**, **Lore**, **Stride**, **SchemaWatch**, **TestForge**, and **ShipLog**) over Streamable HTTP MCP with native **MCP OAuth 2.1**.

This plugin ships **no lifecycle hooks** and executes **no local binaries**—it connects directly to `https://mcp.23step.com/mcp` to work with whatever data 23step already records.

## Install

```bash
copilot plugin marketplace add 23Step/23step-plugins
copilot plugin install 23step@23step
```

## Authenticate

Approve the browser OAuth 2.1 flow when GitHub Copilot CLI connects to `23step`, or set a scoped `st_` API key (`runs:read`, `plugins:read`) for headless/CI environments.

## Recording New Sessions

This plugin is intentionally hook-free. To automatically record GitHub Copilot CLI session telemetry (for 23step Cloud, Self-Hosted Docker, or 100% local `23step serve`), either install the official [`23step` CLI](https://github.com/23Step/23step) (`23step hooks install --global copilot`) or install **`23step-recorder`** from [`23Step/23step-marketplace`](https://github.com/23Step/23step-marketplace).
