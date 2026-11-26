#!/usr/bin/env python3
"""Zero-dependency Stdio-to-Streamable-HTTP MCP bridge for 23step.

Reads newline-delimited JSON-RPC 2.0 messages on stdin, forwards each via HTTP
POST to STEP23_MCP_URL (default https://mcp.23step.com/mcp) with Bearer
authentication, and writes JSON-RPC responses on stdout.

Key resolution order:
  1. STEP23_MCP_KEY, STEP23_TOKEN, STEP23_OTEL_KEY environment variables
  2. STEP23_MCP_KEY_FILE environment variable (if set)
  3. ~/.config/23step/mcp-key, ~/.config/23step/token, ~/.config/23step-otel-key
"""
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_MCP_URL = "https://mcp.23step.com/mcp"
KEY_FILES = (
    "~/.config/23step/mcp-key",
    "~/.config/23step/token",
    "~/.config/23step-otel-key",
)


def resolve_key() -> str:
    for env_name in ("STEP23_MCP_KEY", "STEP23_TOKEN", "STEP23_OTEL_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    custom_file = os.environ.get("STEP23_MCP_KEY_FILE", "").strip()
    candidates = ([custom_file] if custom_file else []) + list(KEY_FILES)
    for raw_path in candidates:
        path = os.path.expanduser(raw_path)
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as fh:
                    val = fh.read().strip()
                if val:
                    return val
        except OSError:
            continue
    return ""


def make_rpc_error(req_id, code: int, message: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        },
        separators=(",", ":"),
    )


def forward_one(raw_line: str, mcp_url: str, session_state: dict) -> str:
    try:
        parsed = json.loads(raw_line)
    except ValueError:
        return ""
    is_notification = isinstance(parsed, dict) and "id" not in parsed
    req_id = parsed.get("id") if isinstance(parsed, dict) else None

    key = resolve_key()
    if not key:
        if is_notification:
            return ""
        return make_rpc_error(
            req_id,
            -32001,
            "23step MCP key is not configured. Set STEP23_MCP_KEY or save a runs:read key to "
            "~/.config/23step/token (create one at https://app.23step.com/app/account).",
        )

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {key}",
        "User-Agent": "23step-plugin-mcp-bridge/1.0",
    }
    if session_state.get("protocol_version"):
        headers["MCP-Protocol-Version"] = session_state["protocol_version"]
    if session_state.get("session_id"):
        headers["Mcp-Session-Id"] = session_state["session_id"]

    req = urllib.request.Request(
        mcp_url,
        data=raw_line.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=55.0) as resp:
            status = resp.status
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                session_state["session_id"] = sid.strip()
            body = resp.read().decode("utf-8", errors="replace").strip()
            if is_notification or status == 202 or not body:
                return ""
            obj = json.loads(body)
            if (
                isinstance(parsed, dict)
                and parsed.get("method") == "initialize"
                and isinstance(obj, dict)
                and isinstance(obj.get("result"), dict)
            ):
                pv = obj["result"].get("protocolVersion")
                if isinstance(pv, str) and pv.strip():
                    session_state["protocol_version"] = pv.strip()
            return json.dumps(obj, separators=(",", ":"))
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(4096).decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        if is_notification:
            return ""
        return make_rpc_error(req_id, -32000, f"23step MCP HTTP {exc.code}: {err_body or exc.reason}")
    except Exception as exc:
        if is_notification:
            return ""
        return make_rpc_error(req_id, -32000, f"23step MCP bridge error: {exc}")


def main() -> int:
    mcp_url = os.environ.get("STEP23_MCP_URL", "").strip() or DEFAULT_MCP_URL
    session_state: dict = {}
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        out = forward_one(raw, mcp_url, session_state)
        if out:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
