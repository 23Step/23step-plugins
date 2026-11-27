import importlib.util
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "e2e"))

from mock_23step_mcp import Mock23StepMCPServer  # noqa: E402

LOGIN_PATH = ROOT / "shared" / "scripts" / "step23_login.py"
spec = importlib.util.spec_from_file_location("step23_login", LOGIN_PATH)
assert spec and spec.loader
step23_login = importlib.util.module_from_spec(spec)
spec.loader.exec_module(step23_login)


class RecorderAndLoginTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.token = "st_mock_recorder_0123456789abcdef0123456789"
        cls.server = Mock23StepMCPServer(cls.token)
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def setUp(self):
        self.server.trace_batches.clear()
        self.server.recorded_runs.clear()
        self.server.finalized_runs.clear()

    def test_resolve_endpoints_prod_dev_and_custom(self):
        self.assertEqual(
            step23_login.resolve_endpoints("", "", dev=False),
            ("https://api.23step.com", "https://app.23step.com"),
        )
        self.assertEqual(
            step23_login.resolve_endpoints("", "", dev=True),
            ("https://dev.23step.com", "https://dev.23step.com"),
        )
        self.assertEqual(
            step23_login.resolve_endpoints("https://staging.23step.com/", "", dev=False),
            ("https://staging.23step.com", "https://staging.23step.com"),
        )

    def test_browser_login_pkce_writes_0600_and_status_succeeds(self):
        with tempfile.TemporaryDirectory() as td:
            key_file = Path(td) / "nested" / "23step-otel-key"
            stderr_buf = io.StringIO()

            def open_fake(auth_url: str) -> None:
                def hit():
                    with urllib.request.urlopen(auth_url, timeout=10.0) as resp:
                        resp.read()

                threading.Thread(target=hit, daemon=True).start()

            res = step23_login.run_browser_login(
                api_base=self.server.base_url,
                auth_base=self.server.base_url,
                client_id="23step-recorder",
                scopes="runs:write",
                key_name="unit-test-recorder",
                key_file=key_file,
                timeout=10.0,
                open_browser=open_fake,
                stderr=stderr_buf,
            )
            self.assertEqual(res["api_key"], self.token)
            self.assertNotIn(self.token, stderr_buf.getvalue())
            self.assertEqual(key_file.read_text(encoding="utf-8").strip(), self.token)
            self.assertEqual(os.stat(key_file).st_mode & 0o777, 0o600)

            code, _ = step23_login.verify_telemetry_key(self.server.base_url, self.token)
            self.assertEqual(code, 200)

    def test_browser_login_rejects_state_mismatch(self):
        def tamper_state(auth_url: str) -> None:
            parsed = urllib.parse.urlparse(auth_url)
            qs = urllib.parse.parse_qs(parsed.query)
            cb = qs["redirect_uri"][0]
            bad_cb = f"{cb}?code=stoc_fake&state=wrong-state"

            def hit():
                try:
                    with urllib.request.urlopen(bad_cb, timeout=5.0) as resp:
                        resp.read()
                except urllib.error.HTTPError as exc:
                    exc.close()
                except Exception:
                    pass

            threading.Thread(target=hit, daemon=True).start()

        with self.assertRaises(RuntimeError) as ctx:
            step23_login.run_browser_login(
                api_base=self.server.base_url,
                auth_base=self.server.base_url,
                timeout=5.0,
                open_browser=tamper_state,
                stderr=io.StringIO(),
            )
        self.assertIn("state mismatch", str(ctx.exception).lower())

    def test_cross_hook_dedup_between_plugin_and_repo_hooks(self):
        plugin_hook = ROOT / "plugins" / "claude-recorder" / "scripts" / "step23_otel.py"
        with tempfile.TemporaryDirectory() as td:
            repo_hook = Path(td) / ".agents" / "hooks" / "step23_otel.py"
            repo_hook.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(plugin_hook, repo_hook)

            sid = f"dedup-{secrets.token_hex(6)}"
            payload = json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": sid,
                    "prompt": "Ensure plugin and repo hooks never double-record",
                }
            )
            env = {
                **os.environ,
                "STEP23_OTEL_ENDPOINT": self.server.base_url,
                "STEP23_API": self.server.base_url,
                "STEP23_OTEL_KEY": self.token,
                "STEP23_OTEL_TIMEOUT": "5",
            }
            p1 = subprocess.run(
                ["python3", str(plugin_hook), "--claude"],
                input=payload,
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            count_after_first = len(self.server.trace_batches)
            self.assertGreaterEqual(count_after_first, 1)

            # Second distinct script path receiving identical event must deduplicate.
            p2 = subprocess.run(
                ["python3", str(repo_hook), "--claude"],
                input=payload,
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertEqual(
                len(self.server.trace_batches),
                count_after_first,
                "Expected cross-hook dedup to prevent duplicate trace upload",
            )

    def test_cursor_recorder_loads_sibling_agent_hook_and_uploads(self):
        cursor_hook = ROOT / "plugins" / "cursor-recorder" / "scripts" / "cursor_step23_otel.py"
        sid = f"cursor-unit-{secrets.token_hex(6)}"
        payload = json.dumps(
            {
                "hook_event_name": "beforeSubmitPrompt",
                "conversation_id": sid,
                "prompt": "Cursor plugin sibling loader check",
            }
        )
        env = {
            **os.environ,
            "STEP23_OTEL_ENDPOINT": self.server.base_url,
            "STEP23_API": self.server.base_url,
            "STEP23_OTEL_KEY": self.token,
            "STEP23_OTEL_TIMEOUT": "5",
        }
        proc = subprocess.run(
            ["python3", str(cursor_hook)],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertGreaterEqual(len(self.server.trace_batches), 1)


if __name__ == "__main__":
    unittest.main()
