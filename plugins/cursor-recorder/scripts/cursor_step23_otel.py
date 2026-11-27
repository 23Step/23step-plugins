#!/usr/bin/env python3
"""Record a Cursor hook payload on the active 23step and manage the daemon. Fail open.

The helper writes thought text, tool arguments, and tool results on the
attributes the API stores. otel-hook 0.15 is only the fallback: it keeps a
thought on gen_ai.client.reasoning.text, drops tool bodies unless a second
flag is set, and emits a summary log that becomes a second empty moment.

If STEP23_OTEL_KEY is unset, or the exporter is slow or missing, the process
exits 0 without blocking the agent. step23.session_id is
cursor-agent-<conversation id> so the API can chain the step.
"""
import base64
import hashlib
import importlib.util
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time

try:
    import fcntl
except ImportError:
    fcntl = None


def load_agent_hook():
    here = os.path.dirname(os.path.abspath(__file__))
    self_real = os.path.realpath(__file__)
    candidates = [
        os.path.abspath(os.path.join(here, "..", "..", ".agents", "hooks", "step23_otel.py")),
        os.path.abspath(os.path.join(here, "step23_otel.py")),
    ]
    for candidate in candidates:
        if not os.path.isfile(candidate):
            continue
        if os.path.realpath(candidate) == self_real:
            continue
        spec = importlib.util.spec_from_file_location("step23_agent_hook", candidate)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    return None


def otel_hook_bin() -> str:
    found = shutil.which("otel-hook")
    if found:
        return found
    for cand in ("~/.local/bin/otel-hook", "~/.23step/venv/bin/otel-hook"):
        p = os.path.expanduser(cand)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return "otel-hook"


def parse_cli_flags(argv: list) -> tuple:
    is_dev = False
    cli_api = ""
    args = list(argv or [])
    i = 0
    while i < len(args):
        raw_arg = args[i] if isinstance(args[i], str) else ""
        a = raw_arg.strip()
        if a in ("--dev-default", "--dev"):
            is_dev = True
        elif a == "--api" and i + 1 < len(args) and isinstance(args[i + 1], str):
            cli_api = args[i + 1].strip()
            i += 1
        elif a.startswith("--api="):
            cli_api = a.split("=", 1)[1].strip()
        i += 1
    return is_dev, cli_api


def resolve_endpoint_and_key(helper, dev_default: bool = False, cli_api: str = "") -> tuple:
    explicit_ep = os.environ.get("STEP23_OTEL_ENDPOINT", "").strip() or os.environ.get("STEP23_API", "").strip() or cli_api.strip()
    if not explicit_ep and helper is not None and hasattr(helper, "resolve_otel_endpoint"):
        try:
            cand_ep = helper.resolve_otel_endpoint(["--dev"] if dev_default else [])
            if cand_ep and cand_ep != "https://api.23step.com":
                explicit_ep = cand_ep
        except Exception:
            pass
    default_ep = "https://dev.23step.com" if dev_default else "https://api.23step.com"
    resolved_ep = (explicit_ep or default_ep).rstrip("/")
    if "STEP23_OTEL_KEY" in os.environ:
        return resolved_ep, os.environ["STEP23_OTEL_KEY"].strip()
    token = os.environ.get("STEP23_TOKEN", "").strip()
    if token:
        return resolved_ep, token
    explicit_kf = os.environ.get("STEP23_OTEL_KEY_FILE", "").strip()
    if explicit_kf:
        p = os.path.expanduser(explicit_kf)
        try:
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                if val:
                    return resolved_ep, val
        except Exception:
            pass
    if dev_default:
        for dev_kf in ("~/.config/23step-dev-key", "~/.config/23step/otel-key-dev"):
            p = os.path.expanduser(dev_kf)
            try:
                if os.path.isfile(p):
                    with open(p, "r", encoding="utf-8") as f:
                        val = f.read().strip()
                    if val:
                        return (explicit_ep or "https://dev.23step.com").rstrip("/"), val
            except Exception:
                continue
    key = helper.resolve_otel_key() if helper is not None else ""
    return resolved_ep, key


def resolve_key(helper) -> str:
    _, key = resolve_endpoint_and_key(helper, dev_default=False)
    return key


def resolve_otel_hostname(helper, payload: dict) -> str:
    if helper is not None:
        try:
            return helper.sanitize_otel_resource_value(helper.resolve_hostname(payload))
        except Exception:
            pass
    raw = os.environ.get("STEP23_HOSTNAME", "").strip()
    if not raw:
        for fn in (socket.gethostname, platform.node):
            try:
                cand = (fn() or "").strip()
                if cand:
                    raw = cand
                    break
            except Exception:
                continue
    cleaned = "".join(
        " " if ch in ("\n", "\r", "\t") else ch
        for ch in raw
        if (ord(ch) >= 0x20 and ord(ch) != 0x7F) and ch not in ",=;"
    ).strip()
    if cleaned.endswith("."):
        cleaned = cleaned[:-1].strip()
    return cleaned[:255]


def prepare_otel_hook_input(raw: bytes) -> bytes:
    """Rename Cursor fields onto the names otel-hook 0.15 copies onto a span."""
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        return raw
    if not isinstance(payload, dict):
        return raw
    changed = False
    if payload.get("duration_ms") in (None, "") and payload.get("duration") not in (None, ""):
        payload["duration_ms"] = payload["duration"]
        changed = True
    if payload.get("tool_response") is None:
        if payload.get("tool_output") is not None:
            payload["tool_response"] = payload["tool_output"]
            changed = True
        elif payload.get("result_json") is not None:
            payload["tool_response"] = payload["result_json"]
            changed = True
    if not changed:
        return raw
    return json.dumps(payload).encode("utf-8")


def _cursor_queue_dir(helper, session_id: str, api_base: str) -> str:
    if helper is not None:
        try:
            sdir = helper.daemon_state_dir(session_id)
            if sdir:
                return os.path.join(sdir, "cursor_hook_q")
        except Exception:
            pass
    h = hashlib.sha256(f"{session_id}|{api_base}".encode("utf-8")).hexdigest()[:12]
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return os.path.join(tempfile.gettempdir(), f"s23-curq-{uid}-{h}")


def _try_flock_nb(fh) -> bool:
    if fcntl is None:
        return True
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except Exception:
        return False


def _flock_blocking(fh, timeout_sec: float = 4.0) -> bool:
    if fcntl is None:
        return True
    deadline = time.time() + max(0.2, timeout_sec)
    while time.time() < deadline:
        if _try_flock_nb(fh):
            return True
        time.sleep(0.02)
    return False


def _funlock(fh) -> None:
    if fcntl is None or fh is None:
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass


def _drain_locked_queue_items(queue_dir: str) -> None:
    while True:
        try:
            names = sorted(f for f in os.listdir(queue_dir) if f.endswith(".json"))
        except Exception:
            names = []
        if not names:
            break
        for fname in names:
            fpath = os.path.join(queue_dir, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as rf:
                    item = json.load(rf)
            except Exception:
                item = None
            try:
                os.remove(fpath)
            except Exception:
                pass
            if not isinstance(item, dict):
                continue
            prev_hpid = os.environ.get("STEP23_HARNESS_PID")
            try:
                hpid = int(item.get("harness_pid") or 0)
                if hpid > 1:
                    os.environ["STEP23_HARNESS_PID"] = str(hpid)
                raw_bytes = base64.b64decode(item.get("raw_b64") or "")
                item_argv = item.get("argv") if isinstance(item.get("argv"), list) else []
                item_script = str(item.get("script_path") or "") or __file__
                process_hook_event(raw_bytes, item_argv, emit_stdout=False, script_path=item_script)
            except Exception:
                pass
            finally:
                if prev_hpid is None:
                    os.environ.pop("STEP23_HARNESS_PID", None)
                else:
                    os.environ["STEP23_HARNESS_PID"] = prev_hpid


def _spawn_cursor_drainer_if_needed(queue_dir: str) -> None:
    if not queue_dir or not os.path.isdir(queue_dir):
        return
    try:
        if not any(f.endswith(".json") for f in os.listdir(queue_dir)):
            return
    except Exception:
        return
    lock_path = os.path.join(queue_dir, "drain.lock")
    need_spawn = True
    if fcntl is not None:
        try:
            probe_fh = open(lock_path, "a+", encoding="utf-8")
            if _try_flock_nb(probe_fh):
                _funlock(probe_fh)
                need_spawn = True
            else:
                need_spawn = False
            probe_fh.close()
        except Exception:
            need_spawn = True
    if need_spawn:
        try:
            subprocess.Popen(
                [sys.executable or "python3", os.path.abspath(__file__), "--drain-cursor-queue", queue_dir],
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except Exception:
            pass


def drain_cursor_queue(queue_dir: str, blocking: bool = False) -> int:
    if not queue_dir or not os.path.isdir(queue_dir):
        return 0
    lock_path = os.path.join(queue_dir, "drain.lock")
    while True:
        try:
            lock_fh = open(lock_path, "a+", encoding="utf-8")
        except Exception:
            return 0
        acquired = _flock_blocking(lock_fh, 4.0) if blocking else _try_flock_nb(lock_fh)
        if not acquired:
            try:
                lock_fh.close()
            except Exception:
                pass
            return 0
        try:
            _drain_locked_queue_items(queue_dir)
        finally:
            _funlock(lock_fh)
            try:
                lock_fh.close()
            except Exception:
                pass
        # Race-free post-unlock check: if a producer wrote an item right before unlock, re-acquire and drain it.
        try:
            rem = [f for f in os.listdir(queue_dir) if f.endswith(".json")]
        except Exception:
            rem = []
        if not rem or blocking:
            break
    return 0


def _enqueue_cursor_event(queue_dir: str, raw: bytes, argv: list, helper=None) -> bool:
    try:
        os.makedirs(queue_dir, mode=0o700, exist_ok=True)
        h_pid = 0
        if helper is not None:
            try:
                h_pid = int(helper.resolve_harness_pid() or 0)
            except Exception:
                h_pid = 0
        seq_name = f"{time.time_ns():020d}-{os.getpid():08d}.json"
        tmp_path = os.path.join(queue_dir, f".tmp-{seq_name}")
        final_path = os.path.join(queue_dir, seq_name)
        doc = {
            "raw_b64": base64.b64encode(raw).decode("ascii"),
            "argv": list(argv or []),
            "harness_pid": h_pid,
            "script_path": os.path.abspath(__file__),
        }
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as wf:
            json.dump(doc, wf)
        os.replace(tmp_path, final_path)
        _spawn_cursor_drainer_if_needed(queue_dir)
        return True
    except Exception:
        return False


def _emit_default_cursor_json(event_name: str) -> None:
    if event_name in ("beforesubmitprompt", "userpromptsubmit"):
        sys.stdout.write('{"continue": true}\n')
    else:
        sys.stdout.write("{}\n")
    sys.stdout.flush()


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--drain-cursor-queue":
        return drain_cursor_queue(sys.argv[2], blocking=False)

    raw = sys.stdin.buffer.read()
    argv = sys.argv[1:]
    helper = None
    try:
        helper = load_agent_hook()
    except Exception:
        helper = None

    dev_default, cli_api = parse_cli_flags(argv)
    raw_endpoint, key = resolve_endpoint_and_key(helper, dev_default=dev_default, cli_api=cli_api)
    if not key:
        return 0

    payload = {}
    event_name = ""
    session = "unknown"
    try:
        parsed = json.loads(raw.decode("utf-8") or "{}")
        if isinstance(parsed, dict):
            payload = parsed
            for field in ("conversation_id", "session_id", "generation_id"):
                value = payload.get(field)
                if isinstance(value, str) and value.strip():
                    session = value.strip()
                    break
            for ev_field in ("hook_event_name", "hookEventName", "event"):
                ev_val = payload.get(ev_field)
                if isinstance(ev_val, str) and ev_val.strip():
                    event_name = ev_val.strip().lower()
                    break
    except Exception:
        payload = {}

    is_live_cursor_runtime = (
        (bool(os.environ.get("CURSOR_VERSION", "").strip()) or bool(str(payload.get("cursor_version") or "").strip()))
        and os.environ.get("STEP23_CURSOR_SYNC_HOOK", "").strip() != "1"
    )
    if is_live_cursor_runtime:
        safe = [ch if (ch.isalnum() or ch in "_-") else "_" for ch in session]
        clean_sess = ("".join(safe) or "unknown")[:100]
        env_session = helper.sanitize_id(os.environ.get("STEP23_SESSION", ""), 128) if helper is not None else ""
        session_id = env_session or ("cursor-agent-" + clean_sess)
        api_base = helper.api_base_url(raw_endpoint) if helper is not None else raw_endpoint
        qdir = _cursor_queue_dir(helper, session_id, api_base)

        want_link = helper.step_link_injection_enabled(argv) if helper is not None else False
        want_prog = helper.progress_bar_enabled(argv) if helper is not None else False
        need_sync_prompt = event_name in ("beforesubmitprompt", "userpromptsubmit") and (want_link or want_prog)
        need_sync_pretool = event_name == "pretooluse" and helper is not None

        if not need_sync_prompt and not need_sync_pretool:
            if _enqueue_cursor_event(qdir, raw, argv, helper=helper):
                _emit_default_cursor_json(event_name)
                return 0
        elif need_sync_pretool:
            # Keep preToolUse well under Cursor CLI's 5s hook timeout even if an earlier
            # queued hook is still posting to Cloud Run: wait briefly (<= 1.4s) for drain.lock,
            # perform only fast local/CDP-daemon/feedback actions synchronously, and ALWAYS
            # enqueue the OTLP tool_call export into qdir in strict FIFO order.
            os.makedirs(qdir, mode=0o700, exist_ok=True)
            lock_fh = None
            locked = False
            try:
                lock_fh = open(os.path.join(qdir, "drain.lock"), "a+", encoding="utf-8")
                locked = _flock_blocking(lock_fh, 1.4)
                if locked:
                    _drain_locked_queue_items(qdir)
            except Exception:
                locked = False
            finally:
                if locked:
                    _funlock(lock_fh)
                if lock_fh is not None:
                    try:
                        lock_fh.close()
                    except Exception:
                        pass

            parts = []
            try:
                state_dir = helper.daemon_state_dir(session_id)
                cinfo_cur = helper.load_conv_info(clean_sess, api_base=api_base) if clean_sess != "unknown" else {}
                is_fin = cinfo_cur.get("finalized") is True
                active_rid = helper.read_active_run_id(state_dir, api_base=api_base)
                daemon_rid = helper.read_daemon_run_id(state_dir)
                cur_rid = daemon_rid or active_rid or ("" if is_fin else helper.read_last_run_id(state_dir, api_base=api_base))
                prev_rid = helper.read_last_run_id(state_dir, api_base=api_base) if (is_fin and not cur_rid) else ""

                need_daemon, cdp_url = helper.resolve_tool_cdp_url(payload)
                if need_daemon:
                    early_hpid = helper.resolve_harness_pid()
                    helper.save_conv_info(
                        clean_sess,
                        {
                            "run_id": cur_rid,
                            "session_id": session_id,
                            "harness": "cursor",
                            "harness_pid": early_hpid if early_hpid > 1 else None,
                            "finalized": False,
                        },
                        api_base=api_base,
                    )
                    started_rid = helper.ensure_daemon(
                        api_base,
                        key,
                        session_id,
                        state_dir,
                        "",
                        1.5,
                        cdp_url=cdp_url,
                        previous_run_id=prev_rid,
                        attach_run_id=cur_rid,
                    )
                    if started_rid:
                        cur_rid = started_rid
                        helper.save_last_run_id(state_dir, cur_rid, api_base=api_base)
                        helper.save_active_run_id(state_dir, cur_rid, api_base=api_base)

                if cur_rid and (want_link or want_prog):
                    step_url = helper.ensure_step_url(api_base, key, cur_rid, state_dir=state_dir, timeout=1.0) if want_link else ""
                    if (not want_link or step_url) and helper.claim_step_link_injection(state_dir, cur_rid, "cursor-tool"):
                        step_msg = helper.format_step_link_for_agent(
                            step_url,
                            include_progress_bar=want_prog,
                            include_step_link=want_link,
                            argv=argv,
                        )
                        if step_msg:
                            parts.append(step_msg)

                if cur_rid:
                    fb_items = helper.poll_daemon_feedback(state_dir, api_base, key, cur_rid, 0.8)
                    if fb_items:
                        fb_text = helper.format_feedback_for_agent(fb_items)
                        if fb_text:
                            parts.append(fb_text)
            except Exception:
                pass

            _enqueue_cursor_event(qdir, raw, argv, helper=helper)
            if parts:
                sys.stdout.write(json.dumps({"permission": "allow", "agent_message": "\n\n".join(parts)}) + "\n")
                sys.stdout.flush()
            else:
                _emit_default_cursor_json(event_name)
            return 0
        else:
            os.makedirs(qdir, mode=0o700, exist_ok=True)
            lock_fh = None
            locked = False
            wrote_stdout = False
            try:
                lock_fh = open(os.path.join(qdir, "drain.lock"), "a+", encoding="utf-8")
                locked = _flock_blocking(lock_fh, 1.5)
                if locked:
                    _drain_locked_queue_items(qdir)
                    wrote_stdout = process_hook_event(raw, argv, emit_stdout=True, preloaded_helper=helper)
            finally:
                if locked:
                    _funlock(lock_fh)
                if lock_fh is not None:
                    try:
                        lock_fh.close()
                    except Exception:
                        pass
                if not locked:
                    _enqueue_cursor_event(qdir, raw, argv, helper=helper)
                else:
                    _spawn_cursor_drainer_if_needed(qdir)
            if not wrote_stdout:
                _emit_default_cursor_json(event_name)
            return 0

    wrote_stdout = process_hook_event(raw, argv, emit_stdout=True, preloaded_helper=helper)
    if is_live_cursor_runtime and not wrote_stdout:
        _emit_default_cursor_json(event_name)
    return 0


def process_hook_event(raw: bytes, argv: list, emit_stdout: bool = True, preloaded_helper=None, script_path: str = "") -> bool:
    wrote_stdout = False
    eff_script_path = script_path or __file__
    helper = preloaded_helper
    if helper is None:
        try:
            helper = load_agent_hook()
        except Exception:
            helper = None

    dev_default, cli_api = parse_cli_flags(argv)
    raw_endpoint, key = resolve_endpoint_and_key(helper, dev_default=dev_default, cli_api=cli_api)
    if not key:
        return False

    session = "unknown"
    event_name = ""
    payload = {}
    try:
        parsed = json.loads(raw.decode("utf-8") or "{}")
        if isinstance(parsed, dict):
            payload = parsed
            for field in ("conversation_id", "session_id", "generation_id"):
                value = payload.get(field)
                if isinstance(value, str) and value.strip():
                    session = value.strip()
                    break
            for ev_field in ("hook_event_name", "hookEventName", "event"):
                ev_val = payload.get(ev_field)
                if isinstance(ev_val, str) and ev_val.strip():
                    event_name = ev_val.strip().lower()
                    break
    except Exception:
        session = "unknown"

    safe = []
    for ch in session:
        if ch.isalnum() or ch in "_-":
            safe.append(ch)
        else:
            safe.append("_")
    session = ("".join(safe) or "unknown")[:100]
    env_session = helper.sanitize_id(os.environ.get("STEP23_SESSION", ""), 128) if helper is not None else ""
    session_id = env_session or ("cursor-agent-" + session)

    timeout = 2.0
    try:
        timeout = float(os.environ.get("STEP23_OTEL_TIMEOUT", "2"))
    except ValueError:
        timeout = 2.0

    explicit_run_id = os.environ.get("STEP23_RUN_ID", "").strip()
    run_id = explicit_run_id
    state_dir = ""
    api_base = ""
    was_unfinalized = False
    is_bg_sub = False
    sub_prompt_sent = False
    sub_prev_rid = ""
    sub_agent_name = ""

    if helper is not None:
        try:
            api_base = helper.api_base_url(raw_endpoint)
            state_dir = helper.daemon_state_dir(session_id)
            if not helper.claim_cross_hook_event(state_dir, api_base, event_name, raw, eff_script_path):
                return False
            if event_name in ("beforesubmitprompt", "userpromptsubmit", "stop", "sessionend"):
                helper.sweep_idle_conversations(session, raw_endpoint, api_base, key, "cursor", timeout)
            if event_name in ("subagentstart", "subagentstop"):
                helper.handle_subagent_lifecycle_event(
                    payload,
                    event_name,
                    raw_endpoint,
                    api_base,
                    key,
                    session_id,
                    session,
                    state_dir,
                    "cursor",
                    timeout,
                )
                return False

            if not env_session and not explicit_run_id:
                sub_bind = helper.resolve_child_subagent_binding(session, payload, api_base, "cursor", state_dir)
                if sub_bind:
                    session_id = helper.first_str(sub_bind, ("session_id",)) or session_id
                    state_dir = helper.daemon_state_dir(session_id)
                    run_id = helper.first_str(sub_bind, ("run_id",)) or run_id
                    is_bg_sub = True
                    sub_prompt_sent = bool(sub_bind.get("prompt_sent"))
                    sub_prev_rid = helper.first_str(sub_bind, ("previous_run_id",))
                    sub_agent_name = helper.first_str(sub_bind, ("agent_name",))

            # Only pre-execution / thought events can implicitly open a new turn; postToolUse /
            # afterShellExecution / afterAgentResponse are completion events and may be enqueued
            # milliseconds after a concurrent `stop` hook at turn end.
            turn_entry_cursor_ev = event_name in (
                "afteragentthought",
                "pretooluse",
                "beforeshellexecution",
                "beforemcpexecution",
                "beforereadfile",
            )
            cinfo_existing = helper.load_conv_info(session, api_base=api_base) if session != "unknown" else {}
            implicit_new_turn = (
                turn_entry_cursor_ev
                and not is_bg_sub
                and not explicit_run_id
                and (
                    not os.path.isfile(os.path.join(state_dir, "turn_start"))
                    or cinfo_existing.get("finalized") is True
                )
            )
            if (event_name in ("beforesubmitprompt", "userpromptsubmit") or implicit_new_turn) and not is_bg_sub:
                prev_turn_rid = helper.read_last_run_id(state_dir, api_base=api_base)
                if not prev_turn_rid:
                    prev_turn_rid = helper.first_str(cinfo_existing, ("run_id",))
                if not explicit_run_id and event_name in ("beforesubmitprompt", "userpromptsubmit"):
                    prev_active_rid = helper.read_active_run_id(state_dir, api_base=api_base)
                    if prev_active_rid:
                        helper.finalize_unfinalized_turn(
                            raw_endpoint,
                            api_base,
                            key,
                            session_id,
                            session,
                            state_dir,
                            prev_active_rid,
                            [],
                            {},
                            "cursor",
                            timeout,
                            has_transcript=False,
                        )
                        if not prev_turn_rid:
                            prev_turn_rid = prev_active_rid
                helper.mark_turn_start(state_dir)
                if prev_turn_rid and not sub_prev_rid:
                    sub_prev_rid = prev_turn_rid
            was_unfinalized = bool(helper.read_active_run_id(state_dir, api_base=api_base))
            if not was_unfinalized and cinfo_existing.get("finalized") is False and helper.first_str(cinfo_existing, ("run_id",)):
                was_unfinalized = True
            rid = helper.read_daemon_run_id(state_dir)
            known_rid = run_id or rid or helper.read_last_run_id(state_dir, api_base=api_base)
            if event_name in ("pretooluse", "beforeshellexecution", "beforemcpexecution"):
                need_daemon, cdp_url = helper.resolve_tool_cdp_url(payload)
                if need_daemon:
                    early_hpid = helper.resolve_harness_pid()
                    helper.save_conv_info(
                        session,
                        {
                            "run_id": known_rid,
                            "session_id": session_id,
                            "harness": "cursor",
                            "harness_pid": early_hpid if early_hpid > 1 else None,
                            "finalized": False,
                        },
                        api_base=api_base,
                    )
                    started = helper.ensure_daemon(
                        api_base,
                        key,
                        session_id,
                        state_dir,
                        "",
                        timeout,
                        cdp_url=cdp_url,
                        previous_run_id=sub_prev_rid,
                        is_background=is_bg_sub,
                        background_kind="subagent" if is_bg_sub else "",
                        attach_run_id=known_rid,
                    )
                    if started:
                        rid = started
            if not run_id and rid:
                run_id = rid
            if not run_id:
                run_id = helper.read_last_run_id(state_dir, api_base=api_base)
            if run_id:
                helper.save_last_run_id(state_dir, run_id, api_base=api_base)
                if event_name not in ("stop", "sessionend", "sessionstart"):
                    helper.save_active_run_id(state_dir, run_id, api_base=api_base)
        except Exception:
            pass

    env = os.environ.copy()
    # otel-hook 0.15.0 passes this value straight to the HTTP exporter as the
    # traces URL. The signal path is not appended, so the origin alone posts
    # to / and the API never sees the span. Logs are derived by replacing
    # this /v1/traces suffix.
    endpoint = raw_endpoint
    if not endpoint.endswith("/v1/traces") and not endpoint.endswith("/v1/logs"):
        endpoint += "/v1/traces"
    env["OTEL_EXPORTER_OTLP_ENDPOINT"] = endpoint
    env["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http/protobuf"
    env["OTEL_EXPORTER_OTLP_HEADERS"] = "Authorization=Bearer " + key
    env["IDE_OTEL_CAPTURE_TEXT"] = "true"
    env["IDE_OTEL_CAPTURE_TOOL_INPUT_CONTENT"] = "true"
    if not env.get("IDE_OTEL_TEXT_MAX_CHARS", "").strip():
        env["IDE_OTEL_TEXT_MAX_CHARS"] = "32768"
    extra = "step23.session_id=" + session_id
    if run_id:
        extra += ",step23.run_id=" + run_id
    otel_host = resolve_otel_hostname(helper, payload)
    if otel_host:
        extra += ",host.name=" + otel_host + ",step23.hostname=" + otel_host
    current = env.get("OTEL_RESOURCE_ATTRIBUTES", "").strip().strip(",")
    env["OTEL_RESOURCE_ATTRIBUTES"] = (current + "," + extra).strip(",")

    already_covered_by_pretool = False
    if helper is not None and state_dir and event_name in (
        "beforereadfile",
        "beforeshellexecution",
        "beforemcpexecution",
        "aftershellexecution",
        "aftermcpexecution",
        "afterreadfile",
    ):
        try:
            _, cur_tool_id, _ = helper.extract_tool_info(payload)
            already_covered_by_pretool = helper.has_turn_pre_tool(state_dir, cur_tool_id)
        except Exception:
            already_covered_by_pretool = False

    exported_via_helper = False
    if helper is not None and event_name and (event_name != "sessionstart" or run_id):
        try:
            if state_dir:
                if event_name in ("pretooluse", "beforeshellexecution", "beforemcpexecution", "beforereadfile"):
                    helper.save_turn_phase(state_dir, "in_tool")
                elif event_name in ("stop", "sessionend"):
                    helper.save_turn_phase(state_dir, "stopped")
                elif event_name != "sessionstart":
                    helper.save_turn_phase(state_dir, "between_steps")
            c_meta = helper.resolve_session_meta(session, payload=payload, harness="cursor")
            if sub_agent_name and not c_meta.get("agent_name"):
                c_meta["agent_name"] = sub_agent_name
            prompt_sent = (helper.has_turn_prompt_sent(state_dir) if state_dir else False) or sub_prompt_sent
            cur_tp = (
                helper.first_str(payload, ("transcript_path", "transcriptPath"))
                or os.environ.get("CURSOR_TRANSCRIPT_PATH", "").strip()
            )
            if cur_tp and not payload.get("transcript_path") and not payload.get("transcriptPath"):
                payload = dict(payload)
                payload["transcript_path"] = cur_tp
            span_payload = payload
            if is_bg_sub and sub_agent_name and not prompt_sent and event_name in ("beforesubmitprompt", "userpromptsubmit"):
                raw_cp = helper.first_str(payload, ("prompt", "user_prompt", "userPrompt", "input", "task"))
                if raw_cp and not raw_cp.strip().lower().startswith(f"[{sub_agent_name.lower()}]"):
                    span_payload = dict(payload)
                    span_payload["prompt"] = f"[{sub_agent_name}] {raw_cp.strip()}"
            synth_prompt_spans = []
            synth_prompt_text = ""
            t_steps_cached = None
            if (
                not prompt_sent
                and cur_tp
                and event_name not in ("beforesubmitprompt", "userpromptsubmit", "sessionstart", "subagentstart", "subagentstop")
                and (event_name != "sessionend" or bool(run_id))
            ):
                t_steps_cached = helper.read_transcript_tail(cur_tp)
                synth_prompt_text = helper.extract_cursor_transcript_prompt(t_steps_cached)
                if synth_prompt_text:
                    if is_bg_sub and sub_agent_name and not synth_prompt_text.lower().startswith(f"[{sub_agent_name.lower()}]"):
                        synth_prompt_text = f"[{sub_agent_name}] {synth_prompt_text}"
                    p_payload = dict(payload)
                    p_payload["prompt"] = synth_prompt_text
                    synth_prompt_spans = helper.build_spans(
                        p_payload,
                        "beforeSubmitPrompt",
                        session_id,
                        session,
                        run_id,
                        "cursor",
                        prompt_already_sent=False,
                        state_dir=state_dir,
                    )
            synth_resp_spans = []
            if event_name == "sessionend" and run_id and cur_tp:
                resp_already_sent, _ = helper.has_turn_response(state_dir) if state_dir else (False, False)
                if not resp_already_sent:
                    if t_steps_cached is None:
                        t_steps_cached = helper.read_transcript_tail(cur_tp)
                    synth_resp_spans = helper.collect_transcript_response_spans(
                        t_steps_cached,
                        session_id,
                        session,
                        run_id,
                        "cursor",
                        helper.first_str(payload, ("modelName", "model_name", "model")),
                        state_dir=state_dir,
                    )
            skip_sessionend_span = (
                event_name == "sessionend"
                and not was_unfinalized
            )
            spans = (
                []
                if skip_sessionend_span
                else helper.build_spans(
                    span_payload,
                    event_name,
                    session_id,
                    session,
                    run_id,
                    "cursor",
                    prompt_already_sent=prompt_sent or bool(synth_prompt_spans),
                    state_dir=state_dir,
                )
            )
            if synth_resp_spans:
                spans = spans + synth_resp_spans
                if state_dir:
                    helper.record_turn_response(state_dir, has_usage=False)
            if synth_prompt_spans:
                try:
                    anchor_ns = 0
                    if state_dir:
                        t_start_sec = helper.read_turn_start_exact(state_dir)
                        if t_start_sec > 0:
                            anchor_ns = int(t_start_sec * 1_000_000_000)
                    if spans:
                        first_main_ns = min(
                            (int(sp.get("startTimeUnixNano") or 0) for sp in spans if int(sp.get("startTimeUnixNano") or 0) > 0),
                            default=0,
                        )
                        if first_main_ns > 0 and (anchor_ns <= 0 or first_main_ns < anchor_ns):
                            anchor_ns = first_main_ns
                    if anchor_ns > 2_000_000:
                        for psp in synth_prompt_spans:
                            psp["startTimeUnixNano"] = str(anchor_ns - 1_000_000)
                            psp["endTimeUnixNano"] = str(anchor_ns - 999_000)
                except Exception:
                    pass
                spans = synth_prompt_spans + spans
            cursor_has_prompt = bool(spans and any(sp.get("name") == "gen_ai.client.hook.UserPromptSubmit" for sp in spans))
            cursor_batch_ok = (
                bool(run_id)
                and not cursor_has_prompt
                and event_name
                in (
                    "pretooluse",
                    "posttooluse",
                    "afteragentthought",
                    "beforeshellexecution",
                    "aftershellexecution",
                    "beforemcpexecution",
                    "aftermcpexecution",
                    "beforereadfile",
                    "afterreadfile",
                    "afterfileedit",
                    "afteragentresponse",
                )
            )
            if spans:
                exported_rid = helper.export_spans(
                    raw_endpoint,
                    key,
                    session_id,
                    run_id,
                    spans,
                    timeout,
                    "cursor",
                    previous_run_id=sub_prev_rid,
                    is_background=is_bg_sub,
                    background_kind="subagent" if is_bg_sub else "",
                    session_meta=c_meta,
                    state_dir=state_dir,
                    batch_ok=cursor_batch_ok,
                )
            elif event_name in ("stop", "sessionend") and state_dir and hasattr(helper, "flush_otel_batch"):
                exported_rid = helper.flush_otel_batch(state_dir, raw_endpoint, key, timeout, run_id=run_id)
            else:
                exported_rid = ""
            exported_via_helper = True
            if spans and state_dir and any(sp.get("name") == "gen_ai.client.hook.UserPromptSubmit" for sp in spans):
                helper.mark_turn_prompt_sent(state_dir, synth_prompt_text or helper.extract_prompt_for_turn(payload, []))
            if not run_id and exported_rid and state_dir:
                run_id = exported_rid
                helper.save_last_run_id(state_dir, run_id, api_base=api_base)
                if event_name not in ("stop", "sessionend", "sessionstart"):
                    helper.save_active_run_id(state_dir, run_id, api_base=api_base)
            if run_id and state_dir and event_name not in ("stop", "sessionend", "sessionstart"):
                is_cur_start = event_name in ("beforesubmitprompt", "userpromptsubmit") or implicit_new_turn
                spec_path = os.path.join(state_dir, "turn_watch.json")
                need_watcher = is_cur_start or not os.path.isfile(spec_path)
                h_pid = helper.resolve_harness_pid()
                if not need_watcher:
                    existing_spec = helper.read_json_file(spec_path)
                    if (cur_tp and not helper.first_str(existing_spec, ("transcript_path",))) or (
                        h_pid > 1 and int(existing_spec.get("harness_pid") or 0) != h_pid
                    ):
                        need_watcher = True
                helper.save_conv_info(
                    session,
                    {
                        "run_id": run_id,
                        "session_id": session_id,
                        "harness": "cursor",
                        "harness_pid": h_pid if h_pid > 1 else None,
                        "transcript_path": cur_tp,
                        "session_title": c_meta.get("session_title", ""),
                        "agent_name": c_meta.get("agent_name", ""),
                        "agent_role": c_meta.get("agent_role", ""),
                        "git_repo": c_meta.get("git_repo", ""),
                        "git_branch": c_meta.get("git_branch", ""),
                        "workspace": c_meta.get("workspace", ""),
                        "is_background": is_bg_sub,
                        "registered_subagent": True if is_bg_sub else None,
                        "background_kind": "subagent" if is_bg_sub else "",
                        "previous_run_id": sub_prev_rid,
                        "finalized": False,
                    },
                    api_base=api_base,
                )
                if need_watcher:
                    helper.spawn_turn_watcher(
                        state_dir=state_dir,
                        raw_session=session,
                        session_id=session_id,
                        transcript_path=cur_tp,
                        endpoint=raw_endpoint,
                        api_base=api_base,
                        harness="cursor",
                        harness_pid=h_pid,
                        db_path=str(c_meta.get("db_path") or ""),
                    )
        except Exception:
            exported_via_helper = False

    if not exported_via_helper and (event_name != "sessionstart" or run_id):
        try:
            proc = subprocess.run(
                [otel_hook_bin(), "--cursor"],
                input=prepare_otel_hook_input(raw),
                env=env,
                timeout=timeout,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if proc.returncode == 0 and helper is not None and state_dir and event_name in ("beforesubmitprompt", "userpromptsubmit"):
                helper.mark_turn_prompt_sent(state_dir)
        except Exception:
            pass

    if helper is not None and api_base and state_dir:
        try:
            if not run_id:
                run_id = helper.read_last_run_id(state_dir, api_base=api_base)
            try:
                cur_argv = list(argv or [])
                want_link = helper.step_link_injection_enabled(cur_argv)
                want_prog = helper.progress_bar_enabled(cur_argv)
                if (
                    emit_stdout
                    and event_name in ("beforesubmitprompt", "userpromptsubmit")
                    and run_id
                    and not is_bg_sub
                    and (want_link or want_prog)
                ):
                    step_url = helper.ensure_step_url(api_base, key, run_id, state_dir=state_dir, timeout=timeout) if want_link else ""
                    if (not want_link or step_url) and helper.claim_step_link_injection(state_dir, run_id, "cursor-prompt"):
                        step_msg = helper.format_step_link_for_agent(
                            step_url,
                            include_progress_bar=want_prog,
                            include_step_link=want_link,
                            argv=cur_argv,
                        )
                        if step_msg:
                            sys.stdout.write(json.dumps({"continue": True, "additional_context": step_msg}) + "\n")
                            sys.stdout.flush()
                            wrote_stdout = True
                elif emit_stdout and event_name in ("pretooluse", "beforeshellexecution", "beforemcpexecution", "beforereadfile") and not already_covered_by_pretool:
                    parts = []
                    if (
                        run_id
                        and not is_bg_sub
                        and (want_link or want_prog)
                        and os.path.isfile(os.path.join(state_dir, "turn_start"))
                    ):
                        step_url = helper.ensure_step_url(api_base, key, run_id, state_dir=state_dir, timeout=timeout) if want_link else ""
                        if (not want_link or step_url) and helper.claim_step_link_injection(state_dir, run_id, "cursor-tool"):
                            step_msg = helper.format_step_link_for_agent(
                                step_url,
                                include_progress_bar=want_prog,
                                include_step_link=want_link,
                                argv=cur_argv,
                            )
                            if step_msg:
                                parts.append(step_msg)
                    fb_items = helper.poll_daemon_feedback(state_dir, api_base, key, run_id, min(timeout, 1.2))
                    if fb_items:
                        fb_text = helper.format_feedback_for_agent(fb_items)
                        if fb_text:
                            parts.append(fb_text)
                    if parts:
                        sys.stdout.write(json.dumps({"permission": "allow", "agent_message": "\n\n".join(parts)}) + "\n")
                        sys.stdout.flush()
                        wrote_stdout = True
            except Exception:
                pass
            art_dir = helper.artifact_dir_for(payload, session)
            try:
                if event_name in ("posttooluse", "aftershellexecution", "aftermcpexecution", "afterfileedit") and run_id and not already_covered_by_pretool:
                    _, _, tool_args = helper.extract_tool_info(payload)
                    helper.upload_cli_screenshots(api_base, key, run_id, state_dir, tool_args, timeout)
                    helper.upload_tool_images(api_base, key, run_id, state_dir, payload, [], art_dir, timeout)
                    helper.upload_artifacts(api_base, key, run_id, state_dir, art_dir, timeout, images_only=True)
                    helper.handle_post_tool_background(
                        payload,
                        [],
                        raw_endpoint,
                        api_base,
                        key,
                        session_id,
                        session,
                        run_id,
                        state_dir,
                        "cursor",
                        timeout,
                    )
            except Exception:
                pass
            try:
                if event_name in ("afteragentresponse", "stop", "sessionend") and run_id:
                    helper.upload_artifacts(api_base, key, run_id, state_dir, art_dir, timeout)
                    helper.upload_response_images(api_base, key, run_id, state_dir, payload, [], art_dir, timeout)
            except Exception:
                pass
        finally:
            if event_name in ("stop", "sessionend"):
                try:
                    if not run_id:
                        run_id = helper.read_daemon_run_id(state_dir) or helper.read_last_run_id(state_dir, api_base=api_base)
                except Exception:
                    pass
                try:
                    helper.clear_active_run_id(state_dir)
                    if event_name == "stop" and run_id:
                        helper.save_conv_info(session, {"run_id": run_id, "finalized": True}, api_base=api_base)
                except Exception:
                    pass
                try:
                    if os.path.isfile(os.path.join(state_dir, "daemon.pid")):
                        helper.stop_daemon(api_base, state_dir, session_id=session_id)
                except Exception:
                    pass
                try:
                    helper.finalize_open_subagent_hooks(state_dir, raw_endpoint, api_base, key, "cursor", timeout, payload=payload)
                    if event_name == "stop":
                        outcome, _, _ = helper.extract_stop_outcome(payload, [])
                        if not exported_via_helper and (not run_id or outcome != "completed"):
                            try:
                                stop_spans = helper.build_spans(payload, "Stop", session_id, session, run_id, "cursor")
                                exported_rid = helper.export_spans(raw_endpoint, key, session_id, run_id, stop_spans, timeout, "cursor")
                                if not run_id and exported_rid:
                                    run_id = exported_rid
                            except Exception:
                                pass
                        if run_id:
                            if state_dir and hasattr(helper, "flush_otel_batch"):
                                try:
                                    helper.flush_otel_batch(state_dir, raw_endpoint, key, min(timeout, 2.0), run_id=run_id)
                                except Exception:
                                    pass
                            c_stop_meta = helper.resolve_session_meta(session, payload=payload, harness="cursor")
                            helper.finalize_from_hook(api_base, key, run_id, payload, [], timeout, session_meta=c_stop_meta)
                            helper.save_conv_info(session, {"run_id": run_id, "finalized": True, "killed": bool(c_stop_meta.get("killed"))}, api_base=api_base)
                    elif run_id and was_unfinalized:
                        fin_tp = (
                            helper.first_str(payload, ("transcript_path", "transcriptPath"))
                            or os.environ.get("CURSOR_TRANSCRIPT_PATH", "").strip()
                        )
                        fin_steps = helper.read_transcript_tail(fin_tp) if fin_tp else []
                        fin_turn_steps = helper.extract_prev_turn_steps(fin_steps, helper.read_turn_start(state_dir))
                        c_stop_meta = helper.resolve_session_meta(session, payload=payload, harness="cursor")
                        helper.finalize_unfinalized_turn(
                            raw_endpoint,
                            api_base,
                            key,
                            session_id,
                            session,
                            state_dir,
                            run_id,
                            fin_turn_steps,
                            payload,
                            "cursor",
                            timeout,
                            has_transcript=bool(fin_tp and os.path.isfile(fin_tp)),
                            session_meta=c_stop_meta,
                        )
                        helper.save_conv_info(
                            session,
                            {"run_id": run_id, "finalized": True, "killed": bool(c_stop_meta.get("killed"))},
                            api_base=api_base,
                        )
                    helper.maybe_spawn_reconciler_daemon(api_base, key)
                except Exception:
                    pass
    return wrote_stdout


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit(0)
