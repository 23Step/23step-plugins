#!/usr/bin/env python3
"""End-to-end container test suite for 23step MCP and recorder plugins across all 5 harnesses.

Runs inside an isolated `step23-plugins-e2e:latest` container and exercises:
  1. Static manifest/skill/script/sync validation and unit tests
  2. Browser OAuth 2.1 PKCE login CLI (`step23_login.py`) against mock `/oauth/authorize` + `/oauth/cli-key`
  3. Claude Code CLI (`claude`): `23step` (MCP, 0 hooks) + `23step-recorder` (5 hooks + telemetry recording)
  4. OpenAI Codex CLI (`codex`): `23step` (MCP, 0 hooks) + `23step-recorder` (cached hooks + telemetry recording)
  5. Gemini CLI (`gemini`): `23step` (MCP, 0 hooks) + `23step-recorder` (extension hooks + telemetry recording)
  6. Antigravity CLI (`agy`): `23step` (MCP, 0 hooks) + `23step-recorder` (hooks.json + telemetry recording)
  7. Cursor Agent CLI (`cursor-agent`): `23step` (MCP, 0 hooks) + `23step-recorder` (Cursor hooks + telemetry recording)
  8. Cross-hook deduplication when both plugin and repo hooks fire on the same event
  9. Optional live 23step MCP + live recorder telemetry upload & MCP readback when STEP23_MCP_KEY is set
"""
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "e2e"))

from mock_23step_mcp import Mock23StepMCPServer  # noqa: E402

EXPECTED_SKILLS = {"inspect-run", "query-lore-wiki", "resolve-plugin-tasks", "setup-23step"}
EXPECTED_RECORDER_SKILLS = {"setup-23step-recorder"}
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


def run_shell_hook(
    cmd_str: str,
    payload: dict,
    *,
    cwd: Path,
    env: dict[str, str],
) -> dict:
    proc = run_cmd(
        ["bash", "-lc", cmd_str],
        cwd=cwd,
        env=env,
        input_text=json.dumps(payload),
        timeout=30,
    )
    out = proc.stdout.strip()
    return json.loads(out) if out else {}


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

    # 6. Call get_plugin_summary if exposed.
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


def verify_recorder_hook_uploads(
    mock_server: Mock23StepMCPServer,
    mock_token: str,
    *,
    harness_label: str,
    start_cmd: str,
    stop_cmd: str,
    start_payload: dict,
    stop_payload: dict,
    cwd: Path,
    extra_env: dict[str, str],
) -> None:
    before = len(mock_server.trace_batches)
    env = {
        "STEP23_OTEL_ENDPOINT": mock_server.base_url,
        "STEP23_API": mock_server.base_url,
        "STEP23_OTEL_KEY": mock_token,
        "STEP23_OTEL_TIMEOUT": "5",
        **extra_env,
    }
    run_shell_hook(start_cmd, start_payload, cwd=cwd, env=env)
    run_shell_hook(stop_cmd, stop_payload, cwd=cwd, env=env)
    after = len(mock_server.trace_batches)
    assert after > before, f"[{harness_label}] recorder hooks did not upload any OTLP traces to /v1/traces"


def test_repo_integrity() -> None:
    print("==> [core] Running sync_and_validate.py --check and unit tests")
    run_cmd(["python3", "scripts/sync_and_validate.py", "--check"], cwd=ROOT)
    run_cmd(["python3", "-W", "error", "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=ROOT)
    print("    PASS [core]")


def test_browser_login_cli(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [login-cli] Verifying browser OAuth 2.1 PKCE login CLI and --status")
    login_path = ROOT / "shared" / "scripts" / "step23_login.py"
    spec = importlib.util.spec_from_file_location("step23_login_e2e", login_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    with tempfile.TemporaryDirectory() as td:
        key_file = Path(td) / "23step-otel-key"

        def fake_browser(url: str) -> None:
            def hit():
                with urllib.request.urlopen(url, timeout=10.0) as resp:
                    resp.read()

            threading.Thread(target=hit, daemon=True).start()

        res = mod.run_browser_login(
            api_base=mock_server.base_url,
            auth_base=mock_server.base_url,
            client_id="23step-recorder",
            scopes="runs:write",
            key_name="e2e-recorder",
            key_file=key_file,
            timeout=15.0,
            open_browser=fake_browser,
        )
        assert res["api_key"] == mock_token
        assert key_file.read_text(encoding="utf-8").strip() == mock_token
        assert (os.stat(key_file).st_mode & 0o777) == 0o600

        status_proc = run_cmd(
            [
                "python3",
                str(login_path),
                "--api",
                mock_server.base_url,
                "--key-file",
                str(key_file),
                "--status",
                "--json",
            ]
        )
        status_out = json.loads(status_proc.stdout)
        assert status_out["authenticated"] is True and status_out["http_status"] == 200
    print("    PASS [login-cli]")


def test_claude(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [claude] Validating, installing, and testing 23step + 23step-recorder")
    ver = run_cmd(["claude", "--version"]).stdout.strip()
    print(f"    claude version: {ver}")

    val_plugin = run_cmd(["claude", "plugin", "validate", str(ROOT / "plugins" / "claude")])
    assert "These checks found nothing to report" in val_plugin.stdout, (
        f"Expected 0 Claude directory warnings, got:\n{val_plugin.stdout}"
    )
    run_cmd(["claude", "plugin", "validate", "--strict", str(ROOT / "plugins" / "claude-recorder")])
    run_cmd(["claude", "plugin", "validate", str(ROOT)])

    run_cmd(["claude", "plugin", "marketplace", "add", str(ROOT)])
    run_cmd(["claude", "plugin", "install", "23step@23step"])
    run_cmd(["claude", "plugin", "install", "23step-recorder@23step"])

    listed = run_cmd(["claude", "plugin", "list"]).stdout
    assert "23step@23step" in listed and "23step-recorder@23step" in listed and "enabled" in listed

    details = run_cmd(["claude", "plugin", "details", "23step@23step"]).stdout
    assert "Skills (4)" in details and "Hooks (0)" in details and "MCP servers (1)" in details

    rec_details = run_cmd(["claude", "plugin", "details", "23step-recorder@23step"]).stdout
    assert "Skills (1)" in rec_details and "Hooks (5)" in rec_details, f"Unexpected recorder details:\n{rec_details}"

    mcp_cfg = json.loads((ROOT / "plugins" / "claude" / ".mcp.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["23step"]
    assert srv["type"] == "http" and srv["url"] == "https://mcp.23step.com/mcp"
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")

    rec_root = ROOT / "plugins" / "claude-recorder"
    hooks = json.loads((rec_root / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    start_cmd = hooks["UserPromptSubmit"][0]["hooks"][0]["command"]
    stop_cmd = hooks["Stop"][0]["hooks"][0]["command"]
    sid = f"claude-e2e-{secrets.token_hex(4)}"
    verify_recorder_hook_uploads(
        mock_server,
        mock_token,
        harness_label="claude",
        start_cmd=start_cmd,
        stop_cmd=stop_cmd,
        start_payload={"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "Test Claude recorder plugin"},
        stop_payload={"hook_event_name": "Stop", "session_id": sid},
        cwd=ROOT,
        extra_env={"CLAUDE_PLUGIN_ROOT": str(rec_root)},
    )
    print("    PASS [claude]")


def test_codex(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [codex] Installing and testing 23step + 23step-recorder")
    ver = run_cmd(["codex", "--version"]).stdout.strip()
    print(f"    codex version: {ver}")

    run_cmd(["codex", "plugin", "marketplace", "add", str(ROOT)])
    run_cmd(["codex", "plugin", "add", "23step@23step"])
    run_cmd(["codex", "plugin", "add", "23step-recorder@23step"])

    listed = run_cmd(["codex", "plugin", "list"]).stdout
    assert "23step@23step" in listed and "23step-recorder@23step" in listed

    cached = Path.home() / ".codex" / "plugins" / "cache" / "23step" / "23step" / "1.0.0"
    assert cached.is_dir() and not (cached / "hooks.json").exists() and not (cached / "hooks").exists()
    assert {p.name for p in (cached / "skills").iterdir() if p.is_dir()} == EXPECTED_SKILLS

    rec_cached = Path.home() / ".codex" / "plugins" / "cache" / "23step" / "23step-recorder" / "1.0.0"
    assert rec_cached.is_dir() and (rec_cached / "hooks" / "hooks.json").is_file()
    assert {p.name for p in (rec_cached / "skills").iterdir() if p.is_dir()} == EXPECTED_RECORDER_SKILLS

    hooks = json.loads((rec_cached / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    start_cmd = hooks["UserPromptSubmit"][0]["hooks"][0]["command"]
    stop_cmd = hooks["Stop"][0]["hooks"][0]["command"]
    sid = f"codex-e2e-{secrets.token_hex(4)}"
    verify_recorder_hook_uploads(
        mock_server,
        mock_token,
        harness_label="codex",
        start_cmd=start_cmd,
        stop_cmd=stop_cmd,
        start_payload={"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "Test Codex recorder plugin"},
        stop_payload={"hook_event_name": "Stop", "session_id": sid},
        cwd=ROOT,
        extra_env={"CODEX_PLUGIN_ROOT": str(rec_cached)},
    )
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")
    print("    PASS [codex]")


def test_gemini(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [gemini] Validating, linking, and testing 23step + 23step-recorder")
    ver = run_cmd(["gemini", "--version"]).stdout.strip()
    print(f"    gemini version: {ver}")

    run_cmd(["gemini", "extensions", "validate", str(ROOT)])
    run_cmd(["gemini", "extensions", "validate", str(ROOT / "plugins" / "gemini")])
    run_cmd(["gemini", "extensions", "validate", str(ROOT / "plugins" / "gemini-recorder")])

    run_cmd(["gemini", "extensions", "link", "--consent", str(ROOT)])
    run_cmd(["gemini", "extensions", "link", "--consent", str(ROOT / "plugins" / "gemini-recorder")])

    list_proc = run_cmd(["gemini", "extensions", "list"])
    listed = list_proc.stdout + "\n" + list_proc.stderr
    assert "23step (1.0.0)" in listed and "23step-recorder (1.0.0)" in listed, f"Unexpected gemini extensions:\n{listed}"

    rec_root = ROOT / "plugins" / "gemini-recorder"
    hooks = json.loads((rec_root / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    start_cmd = hooks["BeforeAgent"][0]["hooks"][0]["command"].replace("${extensionPath}", str(rec_root))
    stop_cmd = hooks["AfterAgent"][0]["hooks"][0]["command"].replace("${extensionPath}", str(rec_root))
    sid = f"gemini-e2e-{secrets.token_hex(4)}"
    verify_recorder_hook_uploads(
        mock_server,
        mock_token,
        harness_label="gemini",
        start_cmd=start_cmd,
        stop_cmd=stop_cmd,
        start_payload={"hook_event_name": "BeforeAgent", "session_id": sid, "prompt": "Test Gemini recorder extension"},
        stop_payload={"hook_event_name": "AfterAgent", "session_id": sid},
        cwd=ROOT,
        extra_env={},
    )
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")
    print("    PASS [gemini]")


def test_antigravity(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [antigravity] Strictly validating, installing, and testing 23step + 23step-recorder")
    ver = run_cmd(["agy", "--version"]).stdout.strip()
    print(f"    agy version: {ver}")

    plugin_src = ROOT / "plugins" / "antigravity"
    rec_src = ROOT / "plugins" / "antigravity-recorder"
    run_cmd(["agy", "plugin", "validate", "--strict", str(plugin_src)])
    run_cmd(["agy", "plugin", "validate", "--strict", str(rec_src)])
    run_cmd(["agy", "plugin", "install", str(plugin_src)])
    run_cmd(["agy", "plugin", "install", str(rec_src)])

    listed = json.loads(run_cmd(["agy", "plugin", "list", "--json"]).stdout)
    by_name = {p.get("name"): p for p in listed}
    assert "23step" in by_name and "23step-recorder" in by_name

    entry = by_name["23step"]
    assert entry["enabled"] is True and set(entry["skills"]) == EXPECTED_SKILLS
    installed_dir = Path(entry["path"])
    assert not (installed_dir / "hooks.json").exists()
    mcp_cfg = json.loads((installed_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp_cfg["mcpServers"]["23step"]["url"] == "https://mcp.23step.com/mcp"
    assert "command" not in mcp_cfg["mcpServers"]["23step"]

    rec_entry = by_name["23step-recorder"]
    assert rec_entry["enabled"] is True and set(rec_entry["skills"]) == EXPECTED_RECORDER_SKILLS
    rec_installed = Path(rec_entry["path"])
    hooks_block = json.loads((rec_installed / "hooks.json").read_text(encoding="utf-8"))["step23-otel"]
    start_cmd = hooks_block["PreInvocation"][0]["command"]
    stop_cmd = hooks_block["Stop"][0]["command"]
    sid = f"agy-e2e-{secrets.token_hex(4)}"
    verify_recorder_hook_uploads(
        mock_server,
        mock_token,
        harness_label="antigravity",
        start_cmd=start_cmd,
        stop_cmd=stop_cmd,
        start_payload={"hookEventName": "PreInvocation", "conversationId": sid, "lastUserInput": "Test Antigravity recorder plugin"},
        stop_payload={"hookEventName": "Stop", "conversationId": sid},
        cwd=rec_installed,
        extra_env={"PLUGIN_ROOT": str(rec_installed)},
    )
    verify_streamable_http_roundtrip(mock_server.mcp_url, f"Bearer {mock_token}")
    print("    PASS [antigravity]")


def test_cursor(mock_server: Mock23StepMCPServer, mock_token: str) -> None:
    print("==> [cursor] Verifying Cursor Agent CLI and 23step + 23step-recorder bundles")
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

    rdir = ROOT / "plugins" / "cursor-recorder"
    hooks = json.loads((rdir / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    start_cmd = hooks["beforeSubmitPrompt"][0]["command"]
    stop_cmd = hooks["stop"][0]["command"]
    sid = f"cursor-e2e-{secrets.token_hex(4)}"
    verify_recorder_hook_uploads(
        mock_server,
        mock_token,
        harness_label="cursor",
        start_cmd=start_cmd,
        stop_cmd=stop_cmd,
        start_payload={"hook_event_name": "beforeSubmitPrompt", "conversation_id": sid, "prompt": "Test Cursor recorder plugin"},
        stop_payload={"hook_event_name": "stop", "conversation_id": sid, "status": "completed"},
        cwd=ROOT,
        extra_env={"CURSOR_PLUGIN_ROOT": str(rdir)},
    )

    with tempfile.TemporaryDirectory() as td:
        cur_dir = Path(td) / ".cursor"
        cur_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pdir / "mcp.json", cur_dir / "mcp.json")
        proc = run_cmd(["cursor-agent", "mcp", "list"], cwd=Path(td), check=False)
        combined = proc.stdout + proc.stderr
        assert "SyntaxError" not in combined and "Invalid JSON" not in combined
    print("    PASS [cursor]")


def derive_otel_base(mcp_url: str) -> str:
    explicit = os.environ.get("STEP23_OTEL_ENDPOINT", "").strip() or os.environ.get("STEP23_API", "").strip()
    if explicit:
        return explicit.rstrip("/")
    clean = mcp_url.strip().rstrip("/")
    if clean.endswith("/mcp"):
        clean = clean[:-4]
    if clean.lower() == "https://mcp.23step.com":
        return "https://api.23step.com"
    return clean


def test_live_23step() -> None:
    live_key = os.environ.get("STEP23_MCP_KEY", "").strip()
    if not live_key:
        print("==> [live] Skipped (set STEP23_MCP_KEY to test against live 23step MCP & recorder)")
        return

    mcp_url = os.environ.get("STEP23_MCP_URL", "").strip() or "https://mcp.23step.com/mcp"
    otel_base = derive_otel_base(mcp_url)
    print(f"==> [live] Testing live 23step MCP ({mcp_url}) + recorder telemetry ({otel_base})")

    # 1. Direct Streamable HTTP MCP round-trip (used by all 5 harnesses via MCP OAuth 2.1 / Bearer).
    info = verify_streamable_http_roundtrip(
        mcp_url, f"Bearer {live_key}", require_plugin_tools=False
    )
    print(f"    Direct HTTP MCP OK: protocol={info['protocolVersion']}, tools={info['tools']}")

    # 2. Verify installed Antigravity MCP plugin uses native Streamable HTTP url (no legacy stdio bridge).
    installed_dir = Path.home() / ".gemini" / "config" / "plugins" / "23step"
    if not installed_dir.is_dir():
        run_cmd(["agy", "plugin", "install", str(ROOT / "plugins" / "antigravity")])
    mcp_cfg = json.loads((installed_dir / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["23step"]
    assert srv.get("url") == "https://mcp.23step.com/mcp" and "command" not in srv, (
        f"Expected native Streamable HTTP config in Antigravity plugin, got: {srv}"
    )

    # 3. Record a real telemetry run through the installed `23step-recorder` plugin hooks when runs:write is granted,
    #    then confirm the newly recorded run appears in live MCP `get_run_summary`.
    if "set_run_prompt" in set(info["tools"]):
        rec_root = ROOT / "plugins" / "claude-recorder"
        status_proc = run_cmd(
            [
                "python3",
                str(rec_root / "scripts" / "step23_login.py"),
                "--api",
                otel_base,
                "--status",
                "--json",
            ],
            env={"STEP23_OTEL_KEY": live_key},
        )
        status_json = json.loads(status_proc.stdout)
        assert status_json.get("authenticated") is True, f"Live telemetry key rejected: {status_json}"

        hooks = json.loads((rec_root / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        nonce = secrets.token_hex(6)
        sid = f"plugins-e2e-{nonce}"
        prompt_marker = f"23step-recorder live E2E telemetry verification ({nonce})"
        hook_env = {
            "CLAUDE_PLUGIN_ROOT": str(rec_root),
            "STEP23_OTEL_ENDPOINT": otel_base,
            "STEP23_API": otel_base,
            "STEP23_OTEL_KEY": live_key,
            "STEP23_OTEL_TIMEOUT": "10",
        }
        run_shell_hook(
            hooks["UserPromptSubmit"][0]["hooks"][0]["command"],
            {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": prompt_marker, "cwd": str(ROOT)},
            cwd=ROOT,
            env=hook_env,
        )
        run_shell_hook(
            hooks["PostToolUse"][0]["hooks"][0]["command"],
            {
                "hook_event_name": "PostToolUse",
                "session_id": sid,
                "tool_name": "Bash",
                "tool_input": {"command": "echo 23step-recorder-ok"},
                "tool_response": {"stdout": "23step-recorder-ok", "exit_code": 0},
                "cwd": str(ROOT),
            },
            cwd=ROOT,
            env=hook_env,
        )
        run_shell_hook(
            hooks["Stop"][0]["hooks"][0]["command"],
            {"hook_event_name": "Stop", "session_id": sid, "cwd": str(ROOT)},
            cwd=ROOT,
            env=hook_env,
        )

        # Read back via live MCP get_run_summary to prove the telemetry run is visible!
        found = False
        last_body = {}
        for _ in range(6):
            st, body, _ = http_mcp_rpc(
                mcp_url,
                info["headers"],
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "get_run_summary", "arguments": {"q": nonce, "limit": 5}},
                },
            )
            last_body = body
            if st == 200 and nonce in json.dumps(body):
                found = True
                break
            time.sleep(1.5)
        assert found, f"Recorded live telemetry run ({nonce}) not visible in MCP get_run_summary: {last_body}"
        print(f"    Live recorder telemetry upload + MCP readback OK (session={sid})")
    else:
        print("    Skipping live telemetry upload check (key does not carry runs:write)")

    # 4. Optional live LLM check with Claude Code when ANTHROPIC_API_KEY is also set.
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
        test_browser_login_cli(mock_server, mock_token)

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

        print(
            f"\nALL E2E CHECKS PASSED (target={target}, "
            f"mock_mcp_requests={len(mock_server.requests)}, "
            f"mock_trace_batches={len(mock_server.trace_batches)})"
        )
        return 0
    finally:
        mock_server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
