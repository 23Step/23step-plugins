#!/usr/bin/env python3
"""End-to-end container test suite for the pure-MCP 23step plugin across all 5 harnesses.

Runs inside an isolated `step23-plugins-e2e:latest` container and exercises:
  1. Static manifest/skill/asset/sync validation and MCP bridge unit tests (strictly 0 hooks)
  2. Claude Code CLI (`claude`): validate & install `23step@23step` (MCP, 0 hooks, 4 skills)
  3. OpenAI Codex CLI (`codex`): install `23step@23step` (MCP, 0 hooks, 4 skills)
  4. Gemini CLI (`gemini`): validate & link `23step` extension (MCP, 0 hooks, 4 skills)
  5. Antigravity CLI (`agy`): strict validate & install `23step` (MCP, 0 hooks, 4 skills)
  6. Cursor Agent CLI (`cursor-agent`): validate `23step` bundle & MCP config (0 hooks)
  7. Streamable HTTP MCP round-trip (`initialize`, `tools/list`, `get_run_summary`, `get_plugin_summary`)
  8. Optional live 23step MCP verification when STEP23_MCP_KEY is set
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "e2e"))

from mock_23step_mcp import Mock23StepMCPServer  # noqa: E402

EXPECTED_SKILLS = {"inspect-run", "query-lore-wiki", "resolve-plugin-tasks", "setup-23step"}
EXPECTED_TOOLS = {
    "get_run_summary",
    "inspect_step",
    "search_run_logs",
    "get_step_image",
    "get_plugin_summary",
    "inspect_plugin_doc",
}


def run_cmd(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    check: bool = True,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"Command failed ({proc.returncode}): {' '.join(args)}\n"
            f"--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}"
        )
    return proc


def http_mcp_rpc(url: str, headers: dict[str, str], payload: dict) -> tuple[int, dict, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            body = json.loads(raw) if raw else {}
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, body, resp_headers
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(4096).decode("utf-8", errors="replace").strip()
        finally:
            exc.close()
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"raw": raw}
        return exc.code, body, {}


def verify_streamable_http_roundtrip(mcp_url: str, auth_header: str, *, require_plugin_tools: bool = True) -> dict:
    status_unauth, _, _ = http_mcp_rpc(
        mcp_url, {}, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}
    )
    assert status_unauth == 401, f"Expected 401 without auth on {mcp_url}, got {status_unauth}"

    headers = {"Authorization": auth_header}
    status, init_body, resp_headers = http_mcp_rpc(
        mcp_url,
        headers,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "23step-plugins-e2e", "version": "1.0.0"},
            },
        },
    )
    assert status == 200, f"initialize failed ({status}): {init_body}"
    result = init_body.get("result") or {}
    protocol_version = result.get("protocolVersion") or "2025-03-26"
    headers["MCP-Protocol-Version"] = protocol_version
    if resp_headers.get("mcp-session-id"):
        headers["Mcp-Session-Id"] = resp_headers["mcp-session-id"]

    notif_status, _, _ = http_mcp_rpc(
        mcp_url, headers, {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert notif_status in (200, 202, 204), f"notifications/initialized failed ({notif_status})"

    status, list_body, _ = http_mcp_rpc(mcp_url, headers, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert status == 200, f"tools/list failed ({status}): {list_body}"
    tool_names = {t["name"] for t in (list_body.get("result") or {}).get("tools", [])}
    assert "get_run_summary" in tool_names, f"get_run_summary missing from tools/list: {tool_names}"
    if require_plugin_tools:
        missing = EXPECTED_TOOLS - tool_names
        assert not missing, f"Missing expected MCP tools: {missing}"

    status, run_body, _ = http_mcp_rpc(
        mcp_url,
        headers,
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_run_summary", "arguments": {"limit": 2}}},
    )
    assert status == 200 and not (run_body.get("result") or {}).get("isError"), f"get_run_summary failed: {run_body}"

    if "get_plugin_summary" in tool_names:
        status, plug_body, _ = http_mcp_rpc(
            mcp_url,
            headers,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_plugin_summary", "arguments": {"plugin": "all", "limit": 2}},
            },
        )
        assert status == 200 and not (plug_body.get("result") or {}).get("isError"), f"get_plugin_summary failed: {plug_body}"

    return {"protocolVersion": protocol_version, "tools": sorted(tool_names), "headers": headers}


def test_repo_integrity() -> None:
    print("==> [core] Running sync_and_validate.py --check and unit tests")
    run_cmd(["python3", "scripts/sync_and_validate.py", "--check"], cwd=ROOT)
    run_cmd(["python3", "-W", "error", "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=ROOT)
    print("    PASS [core]")


def test_claude(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [claude] Validating, installing, and testing pure-MCP 23step")
    ver = run_cmd(["claude", "--version"]).stdout.strip()
    print(f"    claude version: {ver}")

    val_plugin = run_cmd(["claude", "plugin", "validate", str(ROOT / "plugins" / "claude")])
    assert "These checks found nothing to report" in val_plugin.stdout, (
        f"Expected 0 Claude directory warnings, got:\n{val_plugin.stdout}"
    )
    run_cmd(["claude", "plugin", "validate", str(ROOT)])

    run_cmd(["claude", "plugin", "marketplace", "add", str(ROOT)])
    run_cmd(["claude", "plugin", "install", "23step@23step"])

    listed = run_cmd(["claude", "plugin", "list"]).stdout
    assert "23step@23step" in listed and "enabled" in listed

    details = run_cmd(["claude", "plugin", "details", "23step@23step"]).stdout
    assert "Skills (4)" in details and "Hooks (0)" in details and "MCP servers (1)" in details

    mcp_cfg = json.loads((ROOT / "plugins" / "claude" / ".mcp.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["23step"]
    assert srv["type"] == "http" and srv["url"] == "https://mcp.23step.com/mcp"
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")
    print("    PASS [claude]")


def test_copilot(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [copilot] Installing and testing pure-MCP 23step")
    ver = run_cmd(["copilot", "--version"]).stdout.strip().splitlines()[0]
    print(f"    copilot version: {ver}")

    run_cmd(["copilot", "plugin", "marketplace", "add", str(ROOT)])
    browse = run_cmd(["copilot", "plugin", "marketplace", "browse", "23step"]).stdout
    assert "23step" in browse, f"Missing 23step in marketplace browse:\n{browse}"

    inst = run_cmd(["copilot", "plugin", "install", "23step@23step"])
    combined_inst = inst.stdout + "\n" + inst.stderr
    assert "Installed 4 skills" in combined_inst, f"Expected 4 skills installed:\n{combined_inst}"
    assert "Skipped MCP server" not in combined_inst and "unknown transport" not in combined_inst, (
        f"Unexpected MCP warning during install:\n{combined_inst}"
    )

    listed = json.loads(run_cmd(["copilot", "plugin", "list", "--json"]).stdout)
    entry = next((p for p in listed if p.get("name") == "23step"), None)
    assert entry and entry.get("enabled") is True and entry.get("marketplace") == "23step", listed
    root_path = Path(entry["rootPath"]).resolve()
    assert root_path == (ROOT / "plugins" / "copilot").resolve(), root_path
    assert not (root_path / "hooks").exists() and not (root_path / "hooks.json").exists()
    assert not (root_path / "com.github.copilot").exists()
    assert {p.name for p in (root_path / "skills").iterdir() if p.is_dir()} == EXPECTED_SKILLS

    mcp_get = run_cmd(["copilot", "mcp", "get", "23step"])
    assert "Status: Enabled" in mcp_get.stdout, mcp_get.stdout
    assert "URL: https://mcp.23step.com/mcp" in mcp_get.stdout, mcp_get.stdout
    assert "Source: Plugin" in mcp_get.stdout, mcp_get.stdout
    assert "Tools: * (all)" in mcp_get.stdout, mcp_get.stdout

    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")
    print("    PASS [copilot]")


def test_codex(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [codex] Installing and testing pure-MCP 23step")
    ver = run_cmd(["codex", "--version"]).stdout.strip()
    print(f"    codex version: {ver}")

    run_cmd(["codex", "plugin", "marketplace", "add", str(ROOT)])
    run_cmd(["codex", "plugin", "add", "23step@23step"])

    listed = run_cmd(["codex", "plugin", "list"]).stdout
    assert "23step@23step" in listed

    cached = Path.home() / ".codex" / "plugins" / "cache" / "23step" / "23step" / "1.0.0"
    assert cached.is_dir() and not (cached / "hooks.json").exists() and not (cached / "hooks").exists()
    assert {p.name for p in (cached / "skills").iterdir() if p.is_dir()} == EXPECTED_SKILLS
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")
    print("    PASS [codex]")


def test_gemini(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [gemini] Validating, linking, and testing pure-MCP 23step")
    ver = run_cmd(["gemini", "--version"]).stdout.strip()
    print(f"    gemini version: {ver}")

    run_cmd(["gemini", "extensions", "validate", str(ROOT)])
    run_cmd(["gemini", "extensions", "validate", str(ROOT / "plugins" / "gemini")])
    run_cmd(["gemini", "extensions", "link", "--consent", str(ROOT)])

    list_proc = run_cmd(["gemini", "extensions", "list"])
    listed = list_proc.stdout + "\n" + list_proc.stderr
    assert "23step (1.0.0)" in listed, f"Unexpected gemini extensions:\n{listed}"
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")
    print("    PASS [gemini]")


def test_antigravity(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [antigravity] Strictly validating, installing, and testing pure-MCP 23step")
    ver = run_cmd(["agy", "--version"]).stdout.strip()
    print(f"    agy version: {ver}")

    plugin_src = ROOT / "plugins" / "antigravity"
    run_cmd(["agy", "plugin", "validate", "--strict", str(plugin_src)])
    run_cmd(["agy", "plugin", "install", str(plugin_src)])

    listed = json.loads(run_cmd(["agy", "plugin", "list", "--json"]).stdout)
    by_name = {p.get("name"): p for p in listed}
    assert "23step" in by_name

    entry = by_name["23step"]
    assert entry["enabled"] is True and set(entry["skills"]) == EXPECTED_SKILLS
    installed_dir = Path(entry["path"])
    assert not (installed_dir / "hooks.json").exists()
    mcp_cfg = json.loads((installed_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp_cfg["mcpServers"]["23step"]["url"] == "https://mcp.23step.com/mcp"
    assert "command" not in mcp_cfg["mcpServers"]["23step"]
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")
    print("    PASS [antigravity]")


def test_cursor(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [cursor] Verifying Cursor Agent CLI and pure-MCP 23step bundle")
    ver = run_cmd(["cursor-agent", "--version"]).stdout.strip()
    print(f"    cursor-agent version: {ver}")

    help_text = run_cmd(["cursor-agent", "--help"]).stdout
    assert "--plugin-dir" in help_text
    assert "marketplace" in run_cmd(["cursor-agent", "plugin", "--help"]).stdout

    pdir = ROOT / "plugins" / "cursor"
    assert not (pdir / "hooks").exists() and not (pdir / "hooks.json").exists()
    mcp_cfg = json.loads((pdir / "mcp.json").read_text(encoding="utf-8"))
    assert mcp_cfg["mcpServers"]["23step"]["url"] == "https://mcp.23step.com/mcp"
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")

    with tempfile.TemporaryDirectory() as td:
        cur_dir = Path(td) / ".cursor"
        cur_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pdir / "mcp.json", cur_dir / "mcp.json")
        proc = run_cmd(["cursor-agent", "mcp", "list"], cwd=Path(td), check=False)
        combined = proc.stdout + proc.stderr
        assert "SyntaxError" not in combined and "Invalid JSON" not in combined
    print("    PASS [cursor]")


def test_live_23step() -> None:
    live_key = os.environ.get("STEP23_MCP_KEY", "").strip()
    if not live_key:
        print("==> [live] Skipped (set STEP23_MCP_KEY to test against live 23step MCP)")
        return

    mcp_url = os.environ.get("STEP23_MCP_URL", "").strip() or "https://mcp.23step.com/mcp"
    print(f"==> [live] Testing live 23step MCP ({mcp_url})")

    info = verify_streamable_http_roundtrip(
        mcp_url, f"Bearer {live_key}", require_plugin_tools=False
    )
    print(f"    Direct HTTP MCP OK: protocol={info['protocolVersion']}, tools={info['tools']}")

    installed_dir = Path.home() / ".gemini" / "config" / "plugins" / "23step"
    if not installed_dir.is_dir():
        run_cmd(["agy", "plugin", "install", str(ROOT / "plugins" / "antigravity")])
    mcp_cfg = json.loads((installed_dir / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["23step"]
    assert srv.get("url") == "https://mcp.23step.com/mcp" and "command" not in srv, (
        f"Expected native Streamable HTTP config in Antigravity plugin, got: {srv}"
    )

    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        print("    Running live Claude Code prompt with installed 23step@23step plugin...")
        proc = run_cmd(
            [
                "claude",
                "-p",
                "Call the 23step MCP tool get_run_summary with limit 1 and reply with ONLY the word OK if the tool call succeeded.",
                "--dangerously-skip-permissions",
                "--max-turns",
                "4",
            ],
            env={"STEP23_MCP_KEY": live_key},
            timeout=120,
        )
        assert "OK" in proc.stdout, f"Live Claude plugin prompt did not confirm OK:\n{proc.stdout}\n{proc.stderr}"
        print("    Live Claude Code MCP tool call OK")

    print("    PASS [live]")


def main() -> int:
    target = (os.environ.get("STEP23_E2E_TARGET", "all") or "all").strip().lower()
    valid = {"all", "claude", "copilot", "codex", "cursor", "gemini", "antigravity", "live"}
    if target not in valid:
        print(f"Unknown STEP23_E2E_TARGET={target!r}; expected one of {sorted(valid)}", file=sys.stderr)
        return 2

    mock_token = "e2e-mock-bearer-token"
    mock_server = Mock23StepMCPServer(mock_token)
    mock_server.start()
    try:
        test_repo_integrity()

        if target in ("all", "claude"):
            test_claude(mock_server, mock_token)
        if target in ("all", "copilot"):
            test_copilot(mock_server, mock_token)
        if target in ("all", "codex"):
            test_codex(mock_server, mock_token)
        if target in ("all", "gemini"):
            test_gemini(mock_server, mock_token)
        if target in ("all", "antigravity"):
            test_antigravity(mock_server, mock_token)
        if target in ("all", "cursor"):
            test_cursor(mock_server, mock_token)
        if target in ("all", "live"):
            test_live_23step()

        print(f"\nALL E2E CHECKS PASSED (target={target}, mock_mcp_requests={len(mock_server.requests)})")
        return 0
    finally:
        mock_server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
