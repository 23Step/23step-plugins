#!/usr/bin/env python3
"""Local Streamable HTTP 23step test server for hermetic plugin + recorder E2E tests.

Implements:
  - Streamable HTTP MCP JSON-RPC 2.0 (`/mcp`, RFC 9728 metadata)
  - OTLP traces ingestion (`/v1/traces`, `/runs/<id>/finalize`, `/runs/<id>/feedback`)
  - OAuth 2.1 loopback PKCE CLI login (`/oauth/authorize`, `/oauth/cli-key`)
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import http.server
import json
import threading
import urllib.parse

TOOLS = [
    {"name": "get_run_summary", "description": "Compact <400-token run manifest."},
    {"name": "inspect_step", "description": "Inspect one 1-based step."},
    {"name": "search_run_logs", "description": "Search logs, diffs, and notes."},
    {"name": "get_step_image", "description": "Fetch downscaled step screenshot."},
    {"name": "set_run_prompt", "description": "Store prompt and session metadata."},
    {"name": "record_command", "description": "Record redacted shell command metadata."},
    {"name": "annotate_run", "description": "Append an agent note to a run or frame."},
    {"name": "get_plugin_summary", "description": "Fast <450-token plugin digest."},
    {"name": "inspect_plugin_doc", "description": "Inspect one plugin document or task."},
    {"name": "comment_plugin", "description": "Write a comment on a plugin document or task."},
    {"name": "complete_plugin_task", "description": "Mark a plugin task done or reopened."},
]


def _extract_attr(attrs: list[dict], key: str) -> str:
    for item in attrs or []:
        if item.get("key") == key:
            val = item.get("value") or {}
            return str(val.get("stringValue") or val.get("intValue") or "")
    return ""


class Mock23StepMCPServer:
    def __init__(self, expected_token: str):
        self.expected_token = expected_token
        self.requests: list[dict] = []
        self.trace_batches: list[dict] = []
        self.recorded_runs: dict[str, dict] = {}
        self.finalized_runs: set[str] = set()
        self._oauth_codes: dict[str, dict] = {}
        self._lock = threading.Lock()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _write_json(self, status: int, obj: dict | None, extra_headers: dict | None = None):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if obj is not None:
                    self.wfile.write(json.dumps(obj).encode("utf-8"))

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b""
                if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return raw

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/health":
                    self._write_json(200, {"ok": True, "env": "e2e-mock"})
                    return
                if parsed.path.startswith("/.well-known/oauth-protected-resource"):
                    self._write_json(
                        200,
                        {
                            "resource": parent.base_url,
                            "authorization_servers": [parent.base_url],
                            "bearer_methods_supported": ["header"],
                            "scopes_supported": ["runs:read", "runs:write", "plugins:read"],
                        },
                    )
                    return
                if parsed.path == "/oauth/authorize":
                    qs = urllib.parse.parse_qs(parsed.query)
                    client_id = (qs.get("client_id") or [""])[0]
                    redirect_uri = (qs.get("redirect_uri") or [""])[0]
                    state = (qs.get("state") or [""])[0]
                    challenge = (qs.get("code_challenge") or [""])[0]
                    method = (qs.get("code_challenge_method") or [""])[0]
                    scope = (qs.get("scope") or ["runs:write"])[0]
                    resource = (qs.get("resource") or [parent.base_url])[0]
                    if not client_id or not redirect_uri or method.upper() != "S256" or not challenge:
                        self._write_json(400, {"error": "invalid_request"})
                        return
                    code = f"stoc_mock_{len(parent._oauth_codes) + 1}"
                    with parent._lock:
                        parent._oauth_codes[code] = {
                            "client_id": client_id,
                            "redirect_uri": redirect_uri,
                            "challenge": challenge,
                            "scope": scope,
                            "resource": resource,
                            "used": False,
                        }
                    sep = "&" if "?" in redirect_uri else "?"
                    dest = f"{redirect_uri}{sep}" + urllib.parse.urlencode(
                        {"code": code, "state": state, "iss": parent.base_url}
                    )
                    self.send_response(302)
                    self.send_header("Location", dest)
                    self.end_headers()
                    return
                if parsed.path.startswith("/runs/") and parsed.path.endswith("/feedback"):
                    self._write_json(200, {"items": [], "latest_seq": 0})
                    return
                self._write_json(404, {"error": "not found"})

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/oauth/cli-key":
                    body = json.loads(self._read_body().decode("utf-8") or "{}")
                    code = str(body.get("code") or "")
                    verifier = str(body.get("code_verifier") or "")
                    redirect_uri = str(body.get("redirect_uri") or "")
                    client_id = str(body.get("client_id") or "")
                    key_name = str(body.get("key_name") or client_id or "23step-recorder")
                    with parent._lock:
                        rec = parent._oauth_codes.get(code)
                        if not rec or rec["used"]:
                            self._write_json(400, {"error": "invalid_grant", "error_description": "code invalid or used"})
                            return
                        digest = hashlib.sha256(verifier.encode("ascii")).digest()
                        computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
                        if (
                            rec["redirect_uri"] != redirect_uri
                            or (client_id and rec["client_id"] != client_id)
                            or computed != rec["challenge"]
                        ):
                            self._write_json(400, {"error": "invalid_grant", "error_description": "PKCE or redirect mismatch"})
                            return
                        rec["used"] = True
                    self._write_json(
                        200,
                        {
                            "api_key": parent.expected_token,
                            "key_id": "key_mock_cli",
                            "key_name": key_name,
                            "org_id": "org_mock_e2e",
                            "org_name": "Mock E2E Org",
                            "email": "e2e-plugin-bot@23step.com",
                            "scopes": rec["scope"].split(),
                        },
                    )
                    return

                if parsed.path == "/v1/traces":
                    auth = self.headers.get("Authorization", "")
                    if auth != f"Bearer {parent.expected_token}":
                        self._write_json(401, {"error": "unauthorized"})
                        return
                    raw_bytes = self._read_body()
                    body = json.loads(raw_bytes.decode("utf-8") or "{}")
                    res_spans = body.get("resourceSpans") or []
                    session_id = ""
                    harness = ""
                    span_count = 0
                    for rs in res_spans:
                        r_attrs = (rs.get("resource") or {}).get("attributes") or []
                        session_id = session_id or _extract_attr(r_attrs, "step23.session_id")
                        harness = harness or _extract_attr(r_attrs, "step23.harness")
                        for ss in rs.get("scopeSpans") or []:
                            spans = ss.get("spans") or []
                            span_count += len(spans)
                            for sp in spans:
                                s_attrs = sp.get("attributes") or []
                                session_id = session_id or _extract_attr(s_attrs, "step23.session_id")
                                harness = harness or _extract_attr(s_attrs, "step23.harness")
                    headers = {}
                    if span_count > 0:
                        run_id = "run_" + hashlib.sha256((session_id or f"anon-{len(parent.trace_batches)}").encode("utf-8")).hexdigest()[:12]
                        with parent._lock:
                            parent.trace_batches.append(
                                {
                                    "session_id": session_id,
                                    "harness": harness,
                                    "run_id": run_id,
                                    "span_count": span_count,
                                }
                            )
                            rec = parent.recorded_runs.setdefault(
                                run_id,
                                {
                                    "run_id": run_id,
                                    "session_id": session_id,
                                    "status": "running",
                                    "harness": harness or "unknown",
                                    "steps": 0,
                                },
                            )
                            rec["steps"] += span_count
                        headers["X-Step23-Run-Id"] = run_id
                        headers["X-Step23-Step-Url"] = f"{parent.base_url}/s/{run_id}"
                    self._write_json(200, {"partialSuccess": {}}, extra_headers=headers)
                    return

                if parsed.path.startswith("/runs/") and parsed.path.endswith("/finalize"):
                    auth = self.headers.get("Authorization", "")
                    if auth != f"Bearer {parent.expected_token}":
                        self._write_json(401, {"error": "unauthorized"})
                        return
                    run_id = parsed.path.split("/")[2]
                    with parent._lock:
                        parent.finalized_runs.add(run_id)
                        if run_id in parent.recorded_runs:
                            parent.recorded_runs[run_id]["status"] = "completed"
                    self._write_json(200, {"ok": True, "run_id": run_id})
                    return

                if parsed.path != "/mcp":
                    self._write_json(404, {"error": "not found"})
                    return

                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {parent.expected_token}":
                    self._write_json(
                        401,
                        {"error": "unauthorized"},
                        extra_headers={
                            "WWW-Authenticate": (
                                f'Bearer realm="mcp", '
                                f'resource_metadata="{parent.base_url}/.well-known/oauth-protected-resource"'
                            )
                        },
                    )
                    return

                raw = self._read_body().decode("utf-8")
                body = json.loads(raw)
                method = body.get("method", "")
                req_id = body.get("id")
                params = body.get("params") or {}

                with parent._lock:
                    parent.requests.append(
                        {
                            "method": method,
                            "params": params,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                        }
                    )

                if "id" not in body:
                    self._write_json(202, None)
                    return

                if method == "initialize":
                    self._write_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "serverInfo": {"name": "23step", "version": "0.2.0-e2e"},
                                "capabilities": {"tools": {}},
                            },
                        },
                        extra_headers={"Mcp-Session-Id": "e2e-session-001"},
                    )
                    return

                if method == "tools/list":
                    self._write_json(
                        200,
                        {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}},
                    )
                    return

                if method == "tools/call":
                    tool_name = params.get("name", "")
                    args = params.get("arguments") or {}
                    text = parent._handle_tool_call(tool_name, args)
                    self._write_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": text}],
                                "isError": False,
                            },
                        },
                    )
                    return

                self._write_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    },
                )

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.mcp_url = f"{self.base_url}/mcp"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def _handle_tool_call(self, tool_name: str, args: dict) -> str:
        if tool_name == "get_run_summary":
            with self._lock:
                runs = list(self.recorded_runs.values())
            if not runs:
                runs = [
                    {
                        "run_id": "run_e2e_001",
                        "status": "completed",
                        "harness": "claude",
                        "git_repo": "23Step/23step-plugins",
                        "steps": 4,
                    }
                ]
            return json.dumps({"runs": runs})
        if tool_name == "get_plugin_summary":
            plugin = args.get("plugin") or "all"
            return json.dumps(
                {
                    "plugin": plugin,
                    "docs": [
                        {
                            "plugin": "catch" if plugin == "all" else plugin,
                            "id": "sess_e2e_001",
                            "title": "Verify plugin manifests",
                            "open_tasks": 1,
                        }
                    ],
                }
            )
        if tool_name == "inspect_plugin_doc":
            return json.dumps(
                {
                    "plugin": args.get("plugin", "catch"),
                    "id": args.get("id", "sess_e2e_001"),
                    "tasks": [
                        {
                            "id": "task_1",
                            "severity": "medium",
                            "title": "Confirm Streamable HTTP auth header",
                            "done": False,
                        }
                    ],
                }
            )
        if tool_name == "complete_plugin_task":
            return json.dumps(
                {
                    "ok": True,
                    "task_id": args.get("task_id", "task_1"),
                    "done": args.get("done", True),
                }
            )
        return json.dumps({"ok": True, "tool": tool_name, "args": args})

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
