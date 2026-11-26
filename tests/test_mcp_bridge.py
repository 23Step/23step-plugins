import http.server
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_PATH = Path(__file__).resolve().parent.parent / "shared" / "scripts" / "mcp_bridge.py"
spec = importlib.util.spec_from_file_location("mcp_bridge", BRIDGE_PATH)
mcp_bridge = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(mcp_bridge)


class MockMCPHandler(http.server.BaseHTTPRequestHandler):
    received_headers: list[dict[str, str]] = []
    received_bodies: list[dict] = []
    next_status = 200
    next_response: dict | None = None

    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        body = json.loads(raw)
        self.__class__.received_headers.append(dict(self.headers.items()))
        self.__class__.received_bodies.append(body)

        status = self.__class__.next_status
        self.send_response(status)
        if body.get("method") == "initialize" and status == 200:
            self.send_header("Mcp-Session-Id", "sess-test-123")
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if status == 202:
            return
        if self.__class__.next_response is not None:
            payload = self.__class__.next_response
        elif body.get("method") == "initialize":
            payload = {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {"protocolVersion": "2025-03-26", "capabilities": {}},
            }
        else:
            payload = {"jsonrpc": "2.0", "id": body.get("id"), "result": {"ok": True}}
        self.wfile.write(json.dumps(payload).encode("utf-8"))


class MCPBridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockMCPHandler)
        cls.port = cls.server.server_address[1]
        cls.url = f"http://127.0.0.1:{cls.port}/mcp"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        MockMCPHandler.received_headers.clear()
        MockMCPHandler.received_bodies.clear()
        MockMCPHandler.next_status = 200
        MockMCPHandler.next_response = None

    def test_missing_key_returns_rpc_error_and_suppresses_notifications(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(mcp_bridge, "KEY_FILES", ()):
                err = json.loads(mcp_bridge.forward_one('{"jsonrpc":"2.0","id":1,"method":"tools/list"}', self.url, {}))
                self.assertEqual(err["id"], 1)
                self.assertEqual(err["error"]["code"], -32001)
                self.assertIn("STEP23_MCP_KEY", err["error"]["message"])
                notif = mcp_bridge.forward_one('{"jsonrpc":"2.0","method":"notifications/initialized"}', self.url, {})
                self.assertEqual(notif, "")

    def test_resolve_key_from_custom_file(self):
        with tempfile.TemporaryDirectory() as td:
            key_path = Path(td) / "token"
            key_path.write_text("dummy-file-token\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"STEP23_MCP_KEY_FILE": str(key_path)}, clear=True):
                self.assertEqual(mcp_bridge.resolve_key(), "dummy-file-token")

    def test_initialize_propagates_protocol_and_session_headers(self):
        state: dict = {}
        with mock.patch.dict(os.environ, {"STEP23_MCP_KEY": "dummy-env-token"}, clear=True):
            out1 = json.loads(
                mcp_bridge.forward_one('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}', self.url, state)
            )
            self.assertEqual(out1["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(state["session_id"], "sess-test-123")
            self.assertEqual(state["protocol_version"], "2025-03-26")

            out2 = json.loads(
                mcp_bridge.forward_one('{"jsonrpc":"2.0","id":2,"method":"tools/list"}', self.url, state)
            )
            self.assertEqual(out2["result"], {"ok": True})
            second_headers = {k.lower(): v for k, v in MockMCPHandler.received_headers[1].items()}
            self.assertEqual(second_headers["authorization"], "Bearer dummy-env-token")
            self.assertEqual(second_headers["mcp-protocol-version"], "2025-03-26")
            self.assertEqual(second_headers["mcp-session-id"], "sess-test-123")

    def test_http_error_maps_to_rpc_error(self):
        MockMCPHandler.next_status = 401
        MockMCPHandler.next_response = {"error": "unauthorized"}
        with mock.patch.dict(os.environ, {"STEP23_MCP_KEY": "dummy-bad-token"}, clear=True):
            out = json.loads(mcp_bridge.forward_one('{"jsonrpc":"2.0","id":7,"method":"tools/list"}', self.url, {}))
            self.assertEqual(out["id"], 7)
            self.assertEqual(out["error"]["code"], -32000)
            self.assertIn("HTTP 401", out["error"]["message"])

    def test_invalid_json_ignored(self):
        self.assertEqual(mcp_bridge.forward_one("not-json", self.url, {}), "")


if __name__ == "__main__":
    unittest.main()
