#!/usr/bin/env python3
"""Local Streamable HTTP 23step MCP test server for hermetic plugin E2E tests.

Implements the exact JSON-RPC 2.0 Streamable HTTP contract exposed by
https://mcp.23step.com/mcp (Bearer auth, initialize, notifications/initialized,
tools/list, and tools/call across run + Session Marketplace plugin tools).
"""
import http.server
import json
import threading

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


class Mock23StepMCPServer:
    def __init__(self, expected_token: str):
        self.expected_token = expected_token
        self.requests: list[dict] = []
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

            def do_GET(self):
                if self.path == "/health":
                    self._write_json(200, {"ok": True, "env": "e2e-mock"})
                    return
                if self.path.startswith("/.well-known/oauth-protected-resource"):
                    self._write_json(
                        200,
                        {
                            "resource": parent.base_url,
                            "authorization_servers": [parent.base_url],
                            "bearer_methods_supported": ["header"],
                            "scopes_supported": ["runs:read", "plugins:read"],
                        },
                    )
                    return
                self._write_json(404, {"error": "not found"})

            def do_POST(self):
                if self.path != "/mcp":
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

                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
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
            return json.dumps(
                {
                    "runs": [
                        {
                            "run_id": "run_e2e_001",
                            "status": "completed",
                            "harness": "claude",
                            "git_repo": "23Step/23step-plugins",
                            "steps": 4,
                        }
                    ]
                }
            )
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
