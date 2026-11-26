#!/usr/bin/env python3
"""End-to-end container test suite for 23step plugins across all 5 harnesses.

Runs inside an isolated `step23-plugins-e2e:latest` container and exercises:
  1. Static manifest/skill/sync validation and unit tests
  2. Claude Code CLI (`claude`): validate (0 dir warnings), marketplace add, install, details, MCP round-trip
  3. OpenAI Codex CLI (`codex`): marketplace add, plugin add, list, cached manifest inspection, MCP round-trip
  4. Gemini CLI (`gemini`): extensions link/list from root gemini-extension.json, MCP round-trip
  5. Antigravity CLI (`agy`): validate --strict (0 warnings), install, list --json, live stdio bridge E2E
  6. Cursor Agent CLI (`cursor-agent`): version, plugin/manifest checks, MCP round-trip
  7. Optional live 23step MCP + LLM integration when STEP23_MCP_KEY (and provider keys) are provided
"""
import json
import os
import re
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


def expand_header_value(raw: str, env: dict[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        key = match.group(1) or match.group(2) or match.group(3)
        return env.get(key, "")

    return re.sub(r"\$\{env:([A-Za-z0-9_]+)\}|\$\{([A-Za-z0-9_]+)\}|\$([A-Za-z0-9_]+)", repl, raw)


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
    # 1. Confirm unauthenticated request is rejected with 401.
    status_unauth, _, _ = http_mcp_rpc(
        mcp_url, {}, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}
    )
    assert status_unauth == 401, f"Expected 401 without auth on {mcp_url}, got {status_unauth}"

    headers = {"Authorization": auth_header}

    # 2. Initialize session.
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

    # 3. Send initialized notification.
    notif_status, _, _ = http_mcp_rpc(
        mcp_url, headers, {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert notif_status in (200, 202, 204), f"notifications/initialized failed ({notif_status})"

    # 4. List tools.
    status, list_body, _ = http_mcp_rpc(mcp_url, headers, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert status == 200, f"tools/list failed ({status}): {list_body}"
    tool_names = {t["name"] for t in (list_body.get("result") or {}).get("tools", [])}
    assert "get_run_summary" in tool_names, f"get_run_summary missing from tools/list: {tool_names}"
    if require_plugin_tools:
        missing = EXPECTED_TOOLS - tool_names
        assert not missing, f"Missing expected MCP tools: {missing}"

    # 5. Call get_run_summary.
    status, run_body, _ = http_mcp_rpc(
        mcp_url,
        headers,
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_run_summary", "arguments": {"limit": 2}}},
    )
    assert status == 200 and not (run_body.get("result") or {}).get("isError"), f"get_run_summary failed: {run_body}"

    # 6. Call get_plugin_summary & inspect_plugin_doc if exposed.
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

    return {"protocolVersion": protocol_version, "tools": sorted(tool_names)}


def verify_stdio_bridge_roundtrip(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    require_plugin_tools: bool = True,
) -> dict:
    merged_env = os.environ.copy()
    merged_env.update(env)
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=merged_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "23step-antigravity-e2e", "version": "1.0.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_run_summary", "arguments": {"limit": 2}},
            },
        ]
        if require_plugin_tools:
            messages.append(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "get_plugin_summary", "arguments": {"plugin": "all", "limit": 2}},
                }
            )
            messages.append(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "inspect_plugin_doc",
                        "arguments": {"plugin": "catch", "id": "sess_e2e_001"},
                    },
                }
            )

        payload_text = "\n".join(json.dumps(m) for m in messages) + "\n"
        stdout, stderr = proc.communicate(payload_text, timeout=45)
        assert proc.returncode == 0, f"Bridge exited {proc.returncode}: stderr={stderr}"
        responses = [json.loads(line) for line in stdout.splitlines() if line.strip()]
        by_id = {r["id"]: r for r in responses if "id" in r}
        assert 1 in by_id and "result" in by_id[1], f"initialize failed via bridge: {responses}"
        assert 2 in by_id and "result" in by_id[2], f"tools/list failed via bridge: {responses}"
        tool_names = {t["name"] for t in by_id[2]["result"].get("tools", [])}
        assert "get_run_summary" in tool_names, f"get_run_summary missing via bridge: {tool_names}"
        if require_plugin_tools:
            assert not (EXPECTED_TOOLS - tool_names), f"Missing tools via bridge: {EXPECTED_TOOLS - tool_names}"
            assert 4 in by_id and not by_id[4]["result"].get("isError")
            assert 5 in by_id and not by_id[5]["result"].get("isError")
        assert 3 in by_id and not by_id[3]["result"].get("isError")
        return {"tools": sorted(tool_names)}
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_repo_integrity() -> None:
    print("==> [core] Running sync_and_validate.py --check and unit tests")
    run_cmd(["python3", "scripts/sync_and_validate.py", "--check"], cwd=ROOT)
    run_cmd(["python3", "-W", "error", "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=ROOT)
    print("    PASS [core]")


def test_claude(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [claude] Validating, installing, and testing Claude Code plugin")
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
    assert "23step@23step" in listed and "enabled" in listed, f"Unexpected claude plugin list:\n{listed}"

    details = run_cmd(["claude", "plugin", "details", "23step@23step"]).stdout
    assert "Skills (4)" in details, f"Expected 4 skills in claude plugin details:\n{details}"
    assert "Hooks (0)" in details, f"Expected 0 hooks in claude plugin details:\n{details}"
    assert "MCP servers (1)" in details and "23step" in details, f"Expected 1 MCP server:\n{details}"

    mcp_cfg = json.loads((ROOT / "plugins" / "claude" / ".mcp.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["23step"]
    assert srv["type"] == "http" and srv["url"] == "https://mcp.23step.com/mcp"
    auth = expand_header_value(srv["headers"]["Authorization"], {"STEP23_MCP_KEY": mock_token})
    verify_streamable_http_roundtrip(mock_server.mcp_url, auth)
    print("    PASS [claude]")


def test_codex(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [codex] Installing and testing OpenAI Codex plugin")
    ver = run_cmd(["codex", "--version"]).stdout.strip()
    print(f"    codex version: {ver}")

    run_cmd(["codex", "plugin", "marketplace", "add", str(ROOT)])
    run_cmd(["codex", "plugin", "add", "23step@23step"])

    listed = run_cmd(["codex", "plugin", "list"]).stdout
    assert "23step@23step" in listed and "installed, enabled" in listed, (
        f"Unexpected codex plugin list:\n{listed}"
    )

    cached = Path.home() / ".codex" / "plugins" / "cache" / "23step" / "23step" / "1.0.0"
    assert cached.is_dir(), f"Expected Codex cached plugin at {cached}"
    assert not (cached / "hooks.json").exists() and not (cached / "hooks").exists()
    cached_skills = {p.name for p in (cached / "skills").iterdir() if p.is_dir()}
    assert cached_skills == EXPECTED_SKILLS, f"Unexpected Codex cached skills: {cached_skills}"

    mcp_cfg = json.loads((cached / ".mcp.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["23step"]
    assert srv["type"] == "http" and srv["url"] == "https://mcp.23step.com/mcp"
    env_var = srv["bearer_token_env_var"]
    assert env_var == "STEP23_MCP_KEY"
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")
    print("    PASS [codex]")


def test_gemini(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [gemini] Validating, linking, and testing Gemini CLI extension")
    ver = run_cmd(["gemini", "--version"]).stdout.strip()
    print(f"    gemini version: {ver}")

    run_cmd(["gemini", "extensions", "validate", str(ROOT)])
    run_cmd(["gemini", "extensions", "validate", str(ROOT / "plugins" / "gemini")])

    run_cmd(["gemini", "extensions", "link", "--consent", str(ROOT)])

    list_proc = run_cmd(["gemini", "extensions", "list"])
    listed = list_proc.stdout + "\n" + list_proc.stderr
    assert "23step (1.0.0)" in listed, f"Expected 23step (1.0.0) in gemini extensions list:\n{listed}"
    assert "GEMINI.md" in listed, f"Expected GEMINI.md in gemini extensions list:\n{listed}"
    assert "MCP servers:" in listed, f"Expected MCP servers section in gemini extensions list:\n{listed}"
    for skill in EXPECTED_SKILLS:
        assert f"{skill}:" in listed, f"Expected skill {skill} in gemini extensions list:\n{listed}"

    ext_cfg = json.loads((ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
    srv = ext_cfg["mcpServers"]["23step"]
    assert srv["httpUrl"] == "https://mcp.23step.com/mcp"
    auth = expand_header_value(srv["headers"]["Authorization"], {"STEP23_MCP_KEY": mock_token})
    verify_streamable_http_roundtrip(mock_server.mcp_url, auth)
    print("    PASS [gemini]")


def test_antigravity(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [antigravity] Strictly validating, installing, and testing Antigravity plugin")
    ver = run_cmd(["agy", "--version"]).stdout.strip()
    print(f"    agy version: {ver}")

    plugin_src = ROOT / "plugins" / "antigravity"
    run_cmd(["agy", "plugin", "validate", "--strict", str(plugin_src)])
    run_cmd(["agy", "plugin", "install", str(plugin_src)])

    listed_raw = run_cmd(["agy", "plugin", "list", "--json"]).stdout
    listed = json.loads(listed_raw)
    match = [p for p in listed if p.get("name") == "23step"]
    assert len(match) == 1, f"Expected 23step in agy plugin list: {listed}"
    entry = match[0]
    assert entry["enabled"] is True
    assert set(entry["skills"]) == EXPECTED_SKILLS
    assert entry["rules"] == ["AGENTS.md"]
    assert entry["mcpServers"] == ["23step"]

    installed_dir = Path(entry["path"])
    assert not (installed_dir / "hooks.json").exists()
    mcp_cfg = json.loads((installed_dir / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["23step"]
    assert srv["env"]["STEP23_MCP_URL"] == "https://mcp.23step.com/mcp"

    cmd = [srv["command"], *srv.get("args", [])]

    # 1. Test installed bridge via STEP23_MCP_KEY env var.
    verify_stdio_bridge_roundtrip(
        cmd,
        installed_dir,
        {"STEP23_MCP_URL": mock_server.mcp_url, "STEP23_MCP_KEY": mock_token},
    )

    # 2. Test installed bridge via ~/.config/23step/token file (no env var).
    token_file = Path.home() / ".config" / "23step" / "token"
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(mock_token + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)
    try:
        clean_env = {"STEP23_MCP_URL": mock_server.mcp_url, "STEP23_MCP_KEY": ""}
        verify_stdio_bridge_roundtrip(cmd, installed_dir, clean_env)
    finally:
        token_file.unlink(missing_ok=True)

    print("    PASS [antigravity]")


def test_cursor(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [cursor] Verifying Cursor Agent CLI and plugin bundle")
    ver = run_cmd(["cursor-agent", "--version"]).stdout.strip()
    print(f"    cursor-agent version: {ver}")

    # Verify CLI supports --plugin-dir and plugin marketplace subcommands.
    help_text = run_cmd(["cursor-agent", "--help"]).stdout
    assert "--plugin-dir" in help_text, "Expected --plugin-dir support in cursor-agent"
    plugin_help = run_cmd(["cursor-agent", "plugin", "--help"]).stdout
    assert "marketplace" in plugin_help

    pdir = ROOT / "plugins" / "cursor"
    manifest = json.loads((pdir / ".cursor-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "23step"
    assert not (pdir / "hooks").exists() and not (pdir / "hooks.json").exists()

    mcp_cfg = json.loads((pdir / "mcp.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["23step"]
    assert srv["url"] == "https://mcp.23step.com/mcp"
    auth = expand_header_value(srv["headers"]["Authorization"], {"STEP23_MCP_KEY": mock_token})
    verify_streamable_http_roundtrip(mock_server.mcp_url, auth)

    # Copy plugin mcp.json into a clean temp workspace .cursor/mcp.json to verify project MCP parsing.
    with tempfile.TemporaryDirectory() as td:
        cur_dir = Path(td) / ".cursor"
        cur_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pdir / "mcp.json", cur_dir / "mcp.json")
        # cursor-agent mcp list may require login in unauthenticated containers; ensure no JSON parse crash.
        proc = run_cmd(["cursor-agent", "mcp", "list"], cwd=Path(td), check=False)
        combined = proc.stdout + proc.stderr
        assert "SyntaxError" not in combined and "Invalid JSON" not in combined, (
            f"Cursor rejected mcp.json:\n{combined}"
        )

    print("    PASS [cursor]")


def test_live_23step() -> None:
    live_key = os.environ.get("STEP23_MCP_KEY", "").strip()
    if not live_key:
        print("==> [live] Skipped (set STEP23_MCP_KEY to test against live 23step MCP)")
        return

    mcp_url = os.environ.get("STEP23_MCP_URL", "").strip() or "https://mcp.23step.com/mcp"
    print(f"==> [live] Testing live 23step MCP endpoint ({mcp_url})")

    # 1. Direct Streamable HTTP round-trip (as used by Claude, Cursor, Codex, Gemini).
    info = verify_streamable_http_roundtrip(
        mcp_url, f"Bearer {live_key}", require_plugin_tools=False
    )
    print(f"    Direct HTTP MCP OK: protocol={info['protocolVersion']}, tools={info['tools']}")

    # 2. Installed Antigravity bridge round-trip against live 23step MCP.
    installed_dir = Path.home() / ".gemini" / "config" / "plugins" / "23step"
    if not installed_dir.is_dir():
        run_cmd(["agy", "plugin", "install", str(ROOT / "plugins" / "antigravity")])
    mcp_cfg = json.loads((installed_dir / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["23step"]
    bridge_info = verify_stdio_bridge_roundtrip(
        [srv["command"], *srv.get("args", [])],
        installed_dir,
        {"STEP23_MCP_URL": mcp_url, "STEP23_MCP_KEY": live_key},
        require_plugin_tools=False,
    )
    print(f"    Antigravity bridge live MCP OK: tools={bridge_info['tools']}")

    # 3. Optional live LLM check with Claude Code when ANTHROPIC_API_KEY is also set.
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
    valid = {"all", "claude", "codex", "cursor", "gemini", "antigravity", "live"}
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
