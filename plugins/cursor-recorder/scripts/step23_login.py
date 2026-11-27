#!/usr/bin/env python3
"""Browser OAuth 2.1 PKCE login CLI for 23step telemetry recording hooks.

Starts a temporary loopback callback server, opens the 23step OAuth consent
screen in your browser, exchanges the single-use PKCE authorization code at
POST /oauth/cli-key for a revocable scoped st_ API key, and writes it with
0600 permissions to ~/.config/23step-otel-key (or ~/.config/23step-dev-key
when --dev is set).

Zero third-party dependencies (Python 3 standard library only).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DEFAULT_PROD_API = "https://api.23step.com"
DEFAULT_PROD_AUTH = "https://app.23step.com"
DEFAULT_DEV_URL = "https://dev.23step.com"
DEFAULT_CLIENT_ID = "23step-recorder"


def resolve_endpoints(api_flag: str = "", auth_flag: str = "", dev: bool = False) -> tuple[str, str]:
    api = (api_flag or "").strip().rstrip("/")
    auth = (auth_flag or "").strip().rstrip("/")
    if dev:
        api = api or DEFAULT_DEV_URL
        auth = auth or api
        return api, auth
    if not api:
        api = (os.environ.get("STEP23_API") or os.environ.get("STEP23_OTEL_ENDPOINT") or "").strip().rstrip("/")
    if not api:
        api = DEFAULT_PROD_API
    if not auth:
        low = api.lower()
        if low in (DEFAULT_PROD_API, DEFAULT_PROD_AUTH):
            api = DEFAULT_PROD_API
            auth = DEFAULT_PROD_AUTH
        else:
            auth = api
    return api, auth


def default_key_file(api_base: str, dev: bool = False) -> Path:
    explicit = (os.environ.get("STEP23_OTEL_KEY_FILE") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if dev or "dev.23step.com" in api_base.lower():
        return Path.home() / ".config" / "23step-dev-key"
    return Path.home() / ".config" / "23step-otel-key"


def default_key_name(client_id: str = DEFAULT_CLIENT_ID) -> str:
    host = ""
    try:
        host = (socket.gethostname() or "").strip()
    except Exception:
        host = ""
    if not host:
        return client_id
    return f"{client_id} ({host})"[:64].strip()


def pkce_challenge_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def write_key_file_atomic(path: Path, key: str) -> None:
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".23step-key-", suffix=".tmp", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key.strip() + "\n")
        os.replace(tmp_name, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def verify_telemetry_key(api_base: str, key: str, timeout: float = 10.0) -> tuple[int, str]:
    url = api_base.rstrip("/") + "/v1/traces"
    req = urllib.request.Request(
        url,
        data=b'{"resourceSpans":[]}',
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key.strip()}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(4096)
            return resp.status, ""
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(1024).decode("utf-8", errors="replace").strip()
        finally:
            exc.close()
        return exc.code, detail
    except Exception as exc:
        return 0, str(exc)


def run_browser_login(
    *,
    api_base: str,
    auth_base: str,
    client_id: str = DEFAULT_CLIENT_ID,
    scopes: str = "runs:write",
    key_name: str = "",
    key_file: Path | None = None,
    timeout: float = 180.0,
    open_browser=None,
    stderr=None,
) -> dict:
    err_stream = stderr if stderr is not None else sys.stderr
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(24)
    challenge = pkce_challenge_s256(verifier)

    done = threading.Event()
    result: dict[str, str] = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            err_code = (qs.get("error") or [""])[0].strip()
            if err_code:
                desc = (qs.get("error_description") or [""])[0].strip()
                msg = f"{err_code}: {desc}" if desc else err_code
                body = (
                    "<!DOCTYPE html><html><body style='font-family:system-ui;max-width:480px;margin:48px auto'>"
                    f"<h2>23step login cancelled</h2><p>{html.escape(msg)}</p>"
                    "<p>You can close this tab.</p></body></html>"
                ).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                result["error"] = msg
                done.set()
                return

            got_state = (qs.get("state") or [""])[0].strip()
            got_code = (qs.get("code") or [""])[0].strip()
            if got_state != state or not got_code:
                body = (
                    "<!DOCTYPE html><html><body style='font-family:system-ui;max-width:480px;margin:48px auto'>"
                    "<h2>Invalid login callback</h2><p>State mismatch or missing authorization code.</p>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                result["error"] = "OAuth callback state mismatch or missing code"
                done.set()
                return

            body = (
                "<!DOCTYPE html><html><body style='font-family:system-ui;max-width:480px;margin:48px auto'>"
                "<h2>Signed in to 23step</h2>"
                "<p>Your telemetry write key is being saved locally. You can close this tab and return to your agent.</p>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            result["code"] = got_code
            done.set()

    httpd = HTTPServer(("127.0.0.1", 0), CallbackHandler)
    port = httpd.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": scopes.strip() or "runs:write",
                "resource": api_base.rstrip("/"),
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        auth_url = f"{auth_base.rstrip('/')}/oauth/authorize?{query}"
        print(f"Open this URL to sign in to 23step:\n  {auth_url}", file=err_stream, flush=True)
        if open_browser is not None:
            try:
                open_browser(auth_url)
            except Exception as exc:
                print(
                    f"Could not launch browser automatically ({exc}); open the URL above manually.",
                    file=err_stream,
                    flush=True,
                )

        if not done.wait(timeout=max(1.0, float(timeout))):
            raise TimeoutError("Timed out waiting for browser login approval.")
        if result.get("error"):
            raise RuntimeError(result["error"])
        code = result.get("code", "")
        if not code:
            raise RuntimeError("Missing authorization code from callback.")
    finally:
        httpd.shutdown()
        httpd.server_close()

    exchange_payload = json.dumps(
        {
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": api_base.rstrip("/"),
            "key_name": (key_name or default_key_name(client_id)).strip(),
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{auth_base.rstrip('/')}/oauth/cli-key",
        data=exchange_payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            raw_err = exc.read(4096).decode("utf-8", errors="replace").strip()
        finally:
            exc.close()
        detail = raw_err
        try:
            parsed_err = json.loads(raw_err)
            if isinstance(parsed_err, dict) and parsed_err.get("error_description"):
                detail = f"{parsed_err.get('error', '')}: {parsed_err['error_description']}".strip(": ")
        except ValueError:
            pass
        raise RuntimeError(f"Login exchange failed ({exc.code}): {detail}") from exc

    api_key = str(data.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError("Server response did not include api_key.")
    if key_file is not None:
        write_key_file_atomic(key_file, api_key)
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sign in to 23step via your browser and save a revocable telemetry write key locally."
    )
    parser.add_argument("--api", default="", help="23step API base URL (default: https://api.23step.com)")
    parser.add_argument("--auth-url", default="", help="23step OAuth web URL (default: https://app.23step.com)")
    parser.add_argument("--dev", action="store_true", help="Sign in against the 23step dev environment")
    parser.add_argument("--client-id", default=DEFAULT_CLIENT_ID, help="OAuth client ID")
    parser.add_argument("--scopes", default="runs:write", help="Space-separated scopes to request")
    parser.add_argument("--name", default="", help="Name for the revocable API key created in Account > API keys")
    parser.add_argument("--key-file", default="", help="Destination key file path (mode 0600)")
    parser.add_argument("--no-browser", action="store_true", help="Print the login URL without launching a browser")
    parser.add_argument("--timeout", type=float, default=180.0, help="Seconds to wait for browser approval")
    parser.add_argument("--status", action="store_true", help="Verify whether a telemetry key is configured and valid")
    parser.add_argument("--json", action="store_true", help="Print JSON output (never includes the raw key)")
    args = parser.parse_args(argv)

    api_base, auth_base = resolve_endpoints(args.api, args.auth_url, dev=args.dev)
    target_file = Path(args.key_file).expanduser() if args.key_file else default_key_file(api_base, dev=args.dev)

    if args.status:
        source = str(target_file)
        key = (os.environ.get("STEP23_OTEL_KEY") or "").strip()
        if key:
            source = "env:STEP23_OTEL_KEY"
        elif (os.environ.get("STEP23_TOKEN") or "").strip():
            key = os.environ["STEP23_TOKEN"].strip()
            source = "env:STEP23_TOKEN"
        elif target_file.is_file():
            key = target_file.read_text(encoding="utf-8").strip()

        if not key:
            if args.json:
                print(json.dumps({"authenticated": False, "api": api_base, "key_file": str(target_file)}))
            else:
                print(f"Not logged in: no telemetry key found at {target_file}", file=sys.stderr)
            return 1

        status_code, detail = verify_telemetry_key(api_base, key)
        ok = status_code == 200
        if args.json:
            payload = {
                "authenticated": ok,
                "api": api_base,
                "source": source,
                "http_status": status_code,
            }
            if detail and not ok:
                payload["error"] = detail
            print(json.dumps(payload))
        elif ok:
            print(f"Authenticated ({api_base}, source={source})")
        else:
            print(f"Telemetry key rejected by {api_base}/v1/traces (HTTP {status_code}): {detail}", file=sys.stderr)
        return 0 if ok else 1

    opener = None if args.no_browser else webbrowser.open
    try:
        res = run_browser_login(
            api_base=api_base,
            auth_base=auth_base,
            client_id=args.client_id,
            scopes=args.scopes,
            key_name=args.name or default_key_name(args.client_id),
            key_file=target_file,
            timeout=args.timeout,
            open_browser=opener,
        )
    except Exception as exc:
        print(f"23step login failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "email": res.get("email", ""),
                    "org_id": res.get("org_id", ""),
                    "org_name": res.get("org_name", ""),
                    "key_id": res.get("key_id", ""),
                    "key_name": res.get("key_name", ""),
                    "scopes": res.get("scopes", []),
                    "key_file": str(target_file),
                    "api": api_base,
                }
            )
        )
        return 0

    print(f"Signed in as {res.get('email', '')} ({res.get('org_name', '')})")
    scopes_str = " ".join(res.get("scopes") or [])
    print(f"Saved key {res.get('key_name', '')!r} ({scopes_str}) to {target_file} (mode 0600)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
