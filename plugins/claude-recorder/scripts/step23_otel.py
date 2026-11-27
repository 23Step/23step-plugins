#!/usr/bin/env python3
"""Forward Antigravity and Gemini CLI hook payloads to 23step OTLP traces.

Fails open: if STEP23_OTEL_KEY is unset, or the exporter is slow or unreachable,
the process still emits the required hook JSON on stdout and exits 0 without
blocking the agent. step23.session_id defaults to gemini-agent-<conversation id>
(or STEP23_SESSION when set) so the API can chain the step.
"""
import base64
from datetime import datetime, timezone
import glob
import gzip
import hashlib
import html
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import fcntl
except Exception:
    fcntl = None


DEFAULT_KEY_FILE = os.path.expanduser("~/.config/23step-otel-key")
DEFAULT_PREFS_FILE = os.path.expanduser("~/.config/23step/preferences.json")


def _parse_api_arg(argv: list = None) -> tuple:
    args = list(argv) if argv is not None else sys.argv[1:]
    api_url = ""
    is_dev = False
    i = 0
    while i < len(args):
        raw_arg = args[i] if isinstance(args[i], str) else ""
        a = raw_arg.strip()
        if a in ("--dev", "--dev-default"):
            is_dev = True
        elif a == "--api" and i + 1 < len(args) and isinstance(args[i + 1], str):
            api_url = args[i + 1].strip()
            i += 1
        elif a.startswith("--api="):
            api_url = a.split("=", 1)[1].strip()
        i += 1
    return api_url, is_dev


def resolve_otel_endpoint(argv: list = None) -> str:
    env_ep = os.environ.get("STEP23_OTEL_ENDPOINT", "").strip()
    if env_ep:
        return env_ep
    env_api = os.environ.get("STEP23_API", "").strip()
    if env_api:
        return env_api
    cli_api, cli_dev = _parse_api_arg(argv)
    if cli_api:
        return cli_api
    if cli_dev:
        return "https://dev.23step.com"
    prefs_path = os.path.expanduser(os.environ.get("STEP23_PREFS_FILE", "").strip()) or DEFAULT_PREFS_FILE
    try:
        if prefs_path and os.path.isfile(prefs_path):
            with open(prefs_path, "r", encoding="utf-8") as f:
                pdata = json.load(f)
            if isinstance(pdata, dict):
                pref_ep = first_str(pdata, ("apiEndpoint", "api_endpoint", "otelEndpoint", "otel_endpoint"))
                if pref_ep:
                    return pref_ep
    except Exception:
        pass
    return "https://api.23step.com"


def resolve_otel_key(argv: list = None) -> str:
    if "STEP23_OTEL_KEY" in os.environ:
        return os.environ["STEP23_OTEL_KEY"].strip()
    token = os.environ.get("STEP23_TOKEN", "").strip()
    if token:
        return token
    explicit_file = os.path.expanduser(os.environ.get("STEP23_OTEL_KEY_FILE", "").strip())
    _, cli_dev = _parse_api_arg(argv)
    dev_files = (
        [os.path.expanduser("~/.config/23step-dev-key"), os.path.expanduser("~/.config/23step/otel-key-dev")]
        if cli_dev
        else []
    )
    candidates = ([explicit_file] if explicit_file else []) + dev_files + [DEFAULT_KEY_FILE]
    for key_file in candidates:
        try:
            if key_file and os.path.isfile(key_file):
                with open(key_file, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                if val:
                    return val
        except Exception:
            continue
    return ""


def detect_harness(payload: dict, argv: list) -> str:
    flags = {a.strip().lower().lstrip("-") for a in (argv or []) if isinstance(a, str) and a.startswith("-")}
    if "claude" in flags:
        return "claude"
    if "codex" in flags or "gpt" in flags or "openai" in flags:
        return "codex"
    if "openrouter" in flags or "cline" in flags:
        return "openrouter"
    tp = first_str(payload, ("transcriptPath", "transcript_path")).lower()
    if "/.claude/" in tp or "\\.claude\\" in tp:
        return "claude"
    if "/.codex/" in tp or "\\.codex\\" in tp:
        return "codex"
    if "clineVersion" in payload or "cline_version" in payload:
        return "openrouter"
    src = first_str(payload, ("ide_name", "ideName", "client_name", "source")).lower()
    if "claude" in src:
        return "claude"
    if "codex" in src or "openai" in src:
        return "codex"
    if "openrouter" in src or "cline" in src:
        return "openrouter"
    return "gemini"


def is_cursor_caller_in_claude_hook(payload: dict, argv: list = None, env: dict = None) -> bool:
    """Return True when Cursor's third-party Claude-compat hook runner invokes
    a `--claude` hook (`.claude/settings.json` / `~/.claude/settings.json`),
    so native Cursor hooks handle the turn without creating a duplicate
    `claude-agent-*` run."""
    flags = {a.strip().lower().lstrip("-") for a in (argv or []) if isinstance(a, str) and a.startswith("-")}
    if "claude" not in flags:
        return False
    environ = env if env is not None else os.environ
    if str(environ.get("CLAUDECODE") or "").strip() == "1" or str(environ.get("CLAUDE_CODE_ENTRYPOINT") or "").strip():
        return False
    if isinstance(payload, dict):
        tp = first_str(payload, ("transcriptPath", "transcript_path")).lower()
        if "/.claude/" in tp or "\\.claude\\" in tp:
            return False
        if first_str(payload, ("cursor_version", "cursorVersion")):
            return True
        if first_str(payload, ("generation_id", "generationId")):
            return True
        if isinstance(payload.get("workspace_roots"), list) or isinstance(payload.get("workspaceRoots"), list):
            return True
        if first_str(payload, ("conversation_id", "conversationId")) and not tp:
            return True
        ide = first_str(payload, ("ide_name", "ideName", "client_name")).lower()
        if "cursor" in ide:
            return True
        if not tp and not str(environ.get("STEP23_SESSION") or "").strip():
            raw_sess = first_str(payload, ("sessionId", "session_id"))
            safe_sess = sanitize_id(raw_sess, 100) if raw_sess else ""
            if safe_sess and os.path.isdir(daemon_state_dir(f"cursor-agent-{safe_sess}")):
                return True
    if not str(environ.get("STEP23_SESSION") or "").strip() and str(environ.get("CURSOR_PROJECT_DIR") or "").strip():
        return True
    return False


def is_gemini_cli_payload(payload: dict, argv: list = None) -> bool:
    flags = {a.strip().lower().lstrip("-") for a in (argv or []) if isinstance(a, str) and a.startswith("-")}
    if flags & {"claude", "codex", "gpt", "openai", "openrouter", "cline"}:
        return False
    if "gemini-cli" in flags or "geminicli" in flags:
        return True
    if isinstance(payload, dict) and "hook_event_name" in payload and "hookEventName" not in payload:
        tp = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").lower()
        if "/.claude/" in tp or "\\.claude\\" in tp or "/.codex/" in tp or "\\.codex\\" in tp:
            return False
        ev = str(payload.get("hook_event_name") or "").strip().lower()
        if ev in ("beforeagent", "afteragent", "beforemodel", "aftermodel", "beforetool", "aftertool", "notification", "sessionstart", "sessionend"):
            return True
    return False


_ASK_USER_TOOL_NAMES = {
    "askuserquestion",
    "ask_user_question",
    "ask_question",
    "askquestion",
    "ask_user",
    "askuser",
    "ask_followup_question",
    "askfollowupquestion",
    "request_user_input",
    "requestuserinput",
}


def is_ask_user_tool_name(tool_name: str) -> bool:
    s = (tool_name or "").strip().lower()
    if not s:
        return False
    for sep in (":", "__", "/", "."):
        idx = s.rfind(sep)
        if idx >= 0 and idx + len(sep) < len(s):
            s = s[idx + len(sep) :]
    return s in _ASK_USER_TOOL_NAMES


def is_waiting_notification_payload(payload: dict, ev_lower: str = "") -> bool:
    ev = (ev_lower or "").strip().lower()
    if not ev and isinstance(payload, dict):
        ev = str(payload.get("hookEventName") or payload.get("hook_event_name") or "").strip().lower()
    if ev in ("permissionrequest", "permission_request"):
        return True
    if ev != "notification" or not isinstance(payload, dict):
        return False
    ntype = str(payload.get("notification_type") or payload.get("notificationType") or payload.get("type") or "").strip().lower()
    if ntype in ("idle_prompt", "auth_success", "info", "completed", "done"):
        return False
    if ntype in (
        "toolpermission",
        "tool_permission",
        "permission_prompt",
        "permission",
        "permission_request",
        "elicitation_dialog",
        "elicitation",
        "awaiting_approval",
        "awaiting_input",
        "ask_user",
        "user_input",
        "waiting_for_user",
    ):
        return True
    if not ntype:
        return bool(isinstance(payload.get("details"), dict) or payload.get("tool_name") or payload.get("toolName"))
    return False


def _read_bool_pref(keys: tuple) -> tuple:
    prefs_path = os.path.expanduser(os.environ.get("STEP23_PREFS_FILE", "").strip()) or DEFAULT_PREFS_FILE
    try:
        if prefs_path and os.path.isfile(prefs_path):
            with open(prefs_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for key in keys:
                    val = data.get(key)
                    if isinstance(val, bool):
                        return True, val
    except Exception:
        pass
    return False, False


def step_link_injection_enabled(argv: list = None) -> bool:
    val = os.environ.get("STEP23_STEP_LINK", "").strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    flags = {a.strip().lower().lstrip("-") for a in (argv or []) if isinstance(a, str) and a.startswith("-")}
    if "no-step-link" in flags or "no_step_link" in flags:
        return False
    if "step-link" in flags or "step_link" in flags:
        return True
    found, pref_val = _read_bool_pref(("postStepLink", "post_step_link", "stepLink", "step_link"))
    if found:
        return pref_val
    return False


def progress_bar_enabled(argv: list = None) -> bool:
    env_val = os.environ.get("STEP23_PROGRESS_BAR", "").strip().lower()
    if env_val in ("1", "true", "yes", "on"):
        return True
    if env_val in ("0", "false", "no", "off"):
        return False
    flags = {a.strip().lower().lstrip("-") for a in (argv or []) if isinstance(a, str) and a.startswith("-")}
    if "no-progress-bar" in flags or "no_progress_bar" in flags:
        return False
    if "progress-bar" in flags or "progress_bar" in flags:
        return True
    found, pref_val = _read_bool_pref(("showProgressBar", "show_progress_bar", "progressBar", "progress_bar"))
    if found:
        return pref_val
    return False


def can_inject_step_link(
    event_name: str,
    payload: dict = None,
    harness: str = "gemini",
    argv: list = None,
    is_turn_start: bool = False,
    is_background: bool = False,
) -> bool:
    if is_background:
        return False
    if not step_link_injection_enabled(argv) and not progress_bar_enabled(argv):
        return False
    ev = (event_name or "").strip().lower()
    flags = {a.strip().lower().lstrip("-") for a in (argv or []) if isinstance(a, str) and a.startswith("-")}
    if "cline" in flags or (isinstance(payload, dict) and ("clineVersion" in payload or "cline_version" in payload)):
        return ev in ("taskstart", "userpromptsubmit")
    if harness == "openrouter" or "openrouter" in flags:
        return ev in ("taskstart", "userpromptsubmit")
    if harness in ("claude", "codex") or (flags & {"claude", "codex", "gpt", "openai"}):
        return ev == "userpromptsubmit"
    if is_gemini_cli_payload(payload, argv) or ev in ("beforeagent", "beforemodel", "beforetool"):
        return ev == "beforeagent" or (ev == "beforemodel" and is_turn_start)
    if ev == "preinvocation":
        if isinstance(payload, dict) and payload.get("_step23_wakeup_pending"):
            return False
        return bool(is_turn_start)
    return False


def format_step_link_for_agent(
    step_url: str = "",
    include_progress_bar: bool = None,
    include_step_link: bool = None,
    argv: list = None,
) -> str:
    eff_argv = argv if argv is not None else sys.argv[1:]
    if include_progress_bar is None:
        include_progress_bar = progress_bar_enabled(eff_argv)
    if include_step_link is None:
        include_step_link = step_link_injection_enabled(eff_argv)
    url = (step_url or "").strip()
    if include_step_link and url:
        lines = [
            "[23step Active Step]",
            f"Current step link: {url}",
        ]
        if include_progress_bar:
            lines.append(
                "On multi-step tasks, calibrate the live progress bar via your plan/checklist tool or a brief thought tag like [est: ~8 steps, ~60s] and [progress: 60%]."
            )
        lines.append(
            f"Include this step link at the end of your final response to the user (for example: [23step]({url}))."
        )
        return "\n".join(lines)
    if include_progress_bar:
        return (
            "[23step Live Progress]\n"
            "On multi-step tasks, calibrate the live progress bar via your plan/checklist tool or a brief thought tag like [est: ~8 steps, ~60s] and [progress: 60%]."
        )
    return ""


def can_inject_feedback(event_name: str, payload: dict = None, harness: str = "gemini", argv: list = None) -> bool:
    ev = (event_name or "").strip().lower()
    flags = {a.strip().lower().lstrip("-") for a in (argv or []) if isinstance(a, str) and a.startswith("-")}
    if "cline" in flags or (isinstance(payload, dict) and ("clineVersion" in payload or "cline_version" in payload)):
        return ev in ("taskstart", "userpromptsubmit", "pretooluse")
    if harness == "openrouter" or "openrouter" in flags:
        return ev in ("taskstart", "userpromptsubmit", "pretooluse")
    if harness in ("claude", "codex") or (flags & {"claude", "codex", "gpt", "openai"}):
        return ev in ("userpromptsubmit", "pretooluse")
    if is_gemini_cli_payload(payload, argv) or ev in ("beforeagent", "beforemodel", "beforetool"):
        return ev in ("beforeagent", "beforemodel", "beforetool")
    # Antigravity: PreInvocation fires before every model call and accepts injectSteps;
    # normal Stop (NO_TOOL_CALL) can also block stopping and continue if late feedback arrived.
    if ev == "stop" and isinstance(payload, dict) and "hookEventName" in payload:
        reason = first_str(payload, ("terminationReason", "termination_reason"))
        if reason in ("", "NO_TOOL_CALL") and not first_str(payload, ("error",)) and first_int(payload, ("executionNum", "execution_num")) < 10:
            return True
    return ev == "preinvocation"


def canonical_gemini_event_name(ev_lower: str, raw_event: str) -> str:
    mapping = {
        "beforeagent": "BeforeAgent",
        "beforemodel": "BeforeModel",
        "beforetool": "BeforeTool",
    }
    return mapping.get(ev_lower, raw_event or "BeforeModel")


def stdout_for_event(event_name: str, payload: dict = None, argv: list = None, feedback_text: str = "") -> str:
    ev = (event_name or "").strip().lower()
    flags = {a.strip().lower().lstrip("-") for a in (argv or []) if isinstance(a, str) and a.startswith("-")}
    is_cline = (
        "cline" in flags
        or (isinstance(payload, dict) and ("clineVersion" in payload or "cline_version" in payload))
        or ev in ("taskstart", "taskcomplete")
    )
    is_gemini_cli = is_gemini_cli_payload(payload, argv) or ev in ("beforeagent", "beforemodel", "beforetool", "afteragent", "aftermodel", "aftertool")

    if feedback_text:
        if is_cline:
            return json.dumps({"cancel": False, "contextModification": feedback_text})
        if is_gemini_cli:
            canon = canonical_gemini_event_name(ev, event_name)
            if ev == "beforetool":
                return json.dumps(
                    {
                        "decision": "allow",
                        "hookSpecificOutput": {
                            "hookEventName": canon,
                            "additionalContext": feedback_text,
                        },
                    }
                )
            return json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": canon,
                        "additionalContext": feedback_text,
                    }
                }
            )
        if flags & {"claude", "codex", "gpt", "openai"} or detect_harness(payload or {}, argv or []) in ("claude", "codex"):
            if ev == "pretooluse":
                return json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "allow",
                            "additionalContext": feedback_text,
                        }
                    }
                )
            return json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": event_name or "UserPromptSubmit",
                        "additionalContext": feedback_text,
                    }
                }
            )
        if "openrouter" in flags or detect_harness(payload or {}, argv or []) == "openrouter":
            return json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": event_name or "PreToolUse",
                        "additionalContext": feedback_text,
                    }
                }
            )
        if ev == "stop" and isinstance(payload, dict) and "hookEventName" in payload:
            return json.dumps({"decision": "continue", "reason": feedback_text})
        if ev == "preinvocation":
            return json.dumps(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": feedback_text,
                            }
                        }
                    ]
                }
            )

    if is_cline:
        return '{"cancel": false}'
    if isinstance(payload, dict) and "hook_event_name" in payload and "hookEventName" not in payload:
        return "{}"
    if flags & {"claude", "codex", "gpt", "openai", "openrouter"}:
        return "{}"
    if ev in ("pretooluse", "stop"):
        return '{"decision": "allow"}'
    return "{}"


def sanitize_id(value: str, limit: int = 100) -> str:
    safe = []
    for ch in (value or "").strip():
        if ch.isalnum() or ch in "_-":
            safe.append(ch)
        else:
            safe.append("_")
    return "".join(safe)[:limit]


def clean_hostname(value: str, limit: int = 255) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(
        " " if ch in ("\n", "\r", "\t") else ch
        for ch in value
        if (ord(ch) >= 0x20 and ord(ch) != 0x7F) or ch in ("\n", "\r", "\t")
    ).strip()
    cleaned = cleaned.rstrip(".").strip()
    if not cleaned:
        return ""
    return cleaned[:limit]


def resolve_hostname(payload: dict = None) -> str:
    env_host = clean_hostname(os.environ.get("STEP23_HOSTNAME", ""))
    if env_host:
        return env_host
    if isinstance(payload, dict):
        payload_host = clean_hostname(first_str(payload, ("hostname", "hostName", "host_name")))
        if payload_host:
            return payload_host
    for fn in (socket.gethostname, platform.node):
        try:
            cand = clean_hostname(fn() or "")
            if cand:
                return cand
        except Exception:
            continue
    return ""


def sanitize_otel_resource_value(value: str, limit: int = 255) -> str:
    cleaned = clean_hostname(value, limit)
    if not cleaned:
        return ""
    return "".join(ch for ch in cleaned if ch not in ",=;").strip()[:limit]


def first_str(data: dict, keys: tuple) -> str:
    if not isinstance(data, dict):
        return ""
    for k in keys:
        v = data.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def first_int(data: dict, keys: tuple) -> int:
    if not isinstance(data, dict):
        return 0
    for k in keys:
        v = data.get(k)
        if v is None or isinstance(v, bool):
            continue
        try:
            n = int(v)
            if n > 0:
                return n
        except (TypeError, ValueError):
            try:
                f = float(v)
                if f > 0:
                    return int(f)
            except (TypeError, ValueError):
                continue
    return 0


def extract_usage_attrs(data: dict) -> dict:
    if not isinstance(data, dict):
        return {}
    candidates = [data]
    for key in ("usage", "usageMetadata", "usage_metadata", "token_usage", "tokenUsage"):
        sub = data.get(key)
        if isinstance(sub, dict):
            candidates.append(sub)
    llm_resp = data.get("llm_response") or data.get("llmResponse")
    if isinstance(llm_resp, dict):
        candidates.append(llm_resp)
        for key in ("usage", "usageMetadata", "usage_metadata", "token_usage", "tokenUsage"):
            sub = llm_resp.get(key)
            if isinstance(sub, dict):
                candidates.append(sub)

    in_tok = 0
    out_tok = 0
    cache_tok = 0
    total_tok = 0
    for src in candidates:
        if not in_tok:
            in_tok = first_int(
                src,
                ("input_tokens", "prompt_tokens", "promptTokenCount", "prompt_token_count", "inputTokenCount", "inputTokens", "promptTokens"),
            )
        if not out_tok:
            out_tok = first_int(
                src,
                (
                    "output_tokens",
                    "completion_tokens",
                    "candidatesTokenCount",
                    "candidates_token_count",
                    "outputTokenCount",
                    "outputTokens",
                    "completionTokens",
                ),
            )
        if not cache_tok:
            cache_tok = first_int(
                src,
                (
                    "cache_read_tokens",
                    "cache_read_input_tokens",
                    "cached_input_tokens",
                    "cached_tokens",
                    "cachedContentTokenCount",
                    "cached_content_token_count",
                    "cachedTokens",
                    "cachedInputTokens",
                ),
            )
        if not total_tok:
            total_tok = first_int(src, ("total_tokens", "totalTokenCount", "total_token_count", "totalTokens"))

    if cache_tok > 0 and in_tok >= cache_tok and total_tok > 0 and total_tok == in_tok + out_tok:
        # OpenAI / Codex usage reports cached_input_tokens as a subset of input_tokens.
        in_tok = in_tok - cache_tok

    out = {}
    if in_tok > 0:
        out["gen_ai.usage.input_tokens"] = str(in_tok)
    if out_tok > 0:
        out["gen_ai.usage.output_tokens"] = str(out_tok)
    if cache_tok > 0:
        out["gen_ai.usage.cache_read.input_tokens"] = str(cache_tok)
    if total_tok > 0:
        out["gen_ai.usage.total_tokens"] = str(total_tok)
    return out


def _canonical_arg_value(v) -> str:
    if isinstance(v, str):
        s = v.strip()
        if s and (s[0] in ("{", "[", '"') or s in ("true", "false", "null") or re.match(r"^-?\d+(?:\.\d+)?$", s)):
            try:
                v = json.loads(s)
            except Exception:
                return v
        else:
            return v
    if isinstance(v, (dict, list)):
        try:
            return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except Exception:
            return str(v)
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    return str(v)


def normalize_arg_map(raw) -> dict:
    if isinstance(raw, str):
        s = raw.strip()
        if not s.startswith("{"):
            return {}
        try:
            raw = json.loads(s)
        except Exception:
            return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        out[str(k)] = _canonical_arg_value(v)
    return out


def is_first_step_tool_call(step_obj: dict, tool_name: str, payload: dict) -> bool:
    tcs = step_obj.get("tool_calls")
    if not isinstance(tcs, list) or len(tcs) == 0:
        return True
    first_tc = tcs[0]
    if not isinstance(first_tc, dict):
        return True
    first_name = first_str(first_tc, ("name", "tool_name", "toolName"))
    if first_name and tool_name and first_name != tool_name:
        return False
    if len(tcs) == 1:
        return True
    tc = payload.get("toolCall")
    if not isinstance(tc, dict):
        tc = payload.get("tool_call") if isinstance(payload.get("tool_call"), dict) else {}
    raw_args = tc.get("args") if "args" in tc else tc.get("arguments")
    first_args = first_tc.get("args") if "args" in first_tc else first_tc.get("arguments")
    if isinstance(raw_args, dict) and isinstance(first_args, dict):
        return normalize_arg_map(raw_args) == normalize_arg_map(first_args)
    return True


def stringify(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except Exception:
        return str(value)


_AGY_MENTION_HEADER_RE = re.compile(r"^@\[(.+)\]\s+is\s+an?\s+\[([^\]]+)\]\s*:\s*$")
_AGY_FALLBACK_HEADER_RE = re.compile(r"^@\[(.+)\](?:\s*\([^)]*\))?\s*:\s*$")
_AGY_META_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 _-]{0,31}):(?:\s*(.*))?$")
_AGY_MULTILINE_KEYS = {
    "description",
    "content",
    "body",
    "snippet",
    "summary",
    "text",
    "diff",
    "transcript",
    "instructions",
    "preview",
}
_CURSOR_WRAPPER_BLOCK_RE = re.compile(
    r"<(?:timestamp|image_files|attached_files|open_files|cursor_position|ide_opened_file|ide_selection)\b[^>]*>"
    r".*?"
    r"</(?:timestamp|image_files|attached_files|open_files|cursor_position|ide_opened_file|ide_selection)>",
    flags=re.DOTALL,
)
_UNRESOLVED_AGY_MENTION_RE = re.compile(r"@\[[^\r\n]+?\]")
_AGY_TRUNCATED_SPAN_RE = re.compile(r"\n?<truncated \d+ bytes>\n?")


def _parse_agy_mentions_from_metadata(meta: str) -> list:
    if not isinstance(meta, str) or "@[" not in meta:
        return []
    lines = meta.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    in_section = False
    out = []
    cur = None
    reading_fields = False

    def _flush():
        nonlocal cur, reading_fields
        if cur is not None and cur.get("item"):
            out.append(cur)
        cur = None
        reading_fields = False

    for raw_ln in lines:
        trimmed = raw_ln.strip()
        if "mentioned some items in the form @[ITEM]" in trimmed:
            in_section = True
            continue
        m_hdr = _AGY_MENTION_HEADER_RE.match(trimmed)
        if m_hdr:
            _flush()
            in_section = True
            cur = {"item": m_hdr.group(1), "kind": m_hdr.group(2).strip(), "url": "", "uri": "", "title": "", "path": ""}
            reading_fields = True
            continue
        if in_section:
            m_fb = _AGY_FALLBACK_HEADER_RE.match(trimmed)
            if m_fb:
                _flush()
                cur = {"item": m_fb.group(1), "kind": "", "url": "", "uri": "", "title": "", "path": ""}
                reading_fields = True
                continue
        if cur is None or not reading_fields:
            continue
        if not trimmed:
            continue
        m_field = _AGY_META_FIELD_RE.match(raw_ln)
        if not m_field:
            reading_fields = False
            continue
        k = m_field.group(1).strip().lower()
        v = (m_field.group(2) or "").strip()
        if k in _AGY_MULTILINE_KEYS:
            reading_fields = False
            continue
        if k == "url" and not cur["url"]:
            cur["url"] = v
        elif k == "uri" and not cur["uri"]:
            cur["uri"] = v
        elif k in ("title", "name", "label") and not cur["title"]:
            cur["title"] = v
        elif k in ("path", "file", "filepath", "file_path", "relative_path") and not cur["path"]:
            cur["path"] = v
    _flush()
    return out


def _is_web_or_mail_href(u: str) -> bool:
    u = (u or "").strip()
    if not u or any(ch.isspace() for ch in u):
        return False
    low = u.lower()
    return low.startswith("https://") or low.startswith("http://") or low.startswith("mailto:")


def _escape_md_link_label(label: str) -> str:
    out = []
    i = 0
    while i < len(label):
        ch = label[i]
        if ch == "\\" and i + 1 < len(label):
            out.append(ch)
            out.append(label[i + 1])
            i += 2
            continue
        if ch in ("[", "]"):
            out.append("\\")
        out.append(ch)
        i += 1
    return "".join(out)


def _format_agy_mention(m: dict) -> str:
    item = (m.get("item") or "").strip()
    title = (m.get("title") or "").strip()
    label = item
    if title and label.endswith(":" + title):
        prefix = label[: -len(title) - 1]
        if prefix and not prefix.endswith("/") and not prefix.endswith(" "):
            label = f"{prefix}: {title}"
    href = (m.get("url") or "").strip()
    if not _is_web_or_mail_href(href) and _is_web_or_mail_href(m.get("uri") or ""):
        href = (m.get("uri") or "").strip()
    if _is_web_or_mail_href(href):
        if not label or label == href:
            label = title or href
        safe_href = href
        if safe_href.count("(") != safe_href.count(")"):
            safe_href = safe_href.replace("(", "%28").replace(")", "%29")
        return f"[{_escape_md_link_label(label)}]({safe_href})"
    path_val = (m.get("path") or "").strip()
    uri_val = (m.get("uri") or "").strip()
    if path_val or uri_val.lower().startswith("file://"):
        if not label:
            label = title or (os.path.basename(path_val) if path_val else "")
        if label and not any(ch in label for ch in " \t\r\n`"):
            return f"`{label}`"
        return label
    return label or title


def _resolve_agy_mentions(body: str, meta: str) -> str:
    if "@[" not in body or not (meta or "").strip():
        return body
    mentions = _parse_agy_mentions_from_metadata(meta)
    if not mentions:
        return body
    queues = {}
    last_by_item = {}
    keys = []
    for m in mentions:
        it = m["item"]
        if it not in last_by_item:
            keys.append(it)
        queues.setdefault(it, []).append(m)
        last_by_item[it] = m
    keys.sort(key=len, reverse=True)
    out = []
    i = 0
    while i < len(body):
        pos = body.find("@[", i)
        if pos < 0:
            out.append(body[i:])
            break
        out.append(body[i:pos])
        rest = body[pos + 2 :]
        matched_key = ""
        for k in keys:
            if rest.startswith(k + "]"):
                matched_key = k
                break
        if not matched_key:
            out.append("@[")
            i = pos + 2
            continue
        q = queues.get(matched_key) or []
        chosen = q.pop(0) if q else last_by_item[matched_key]
        out.append(_format_agy_mention(chosen))
        i = pos + 2 + len(matched_key) + 1
    return "".join(out)


def _is_cursor_wrapper_prefix(prefix: str) -> bool:
    s = (prefix or "").strip()
    if not s:
        return True
    s = _CURSOR_WRAPPER_BLOCK_RE.sub("", s)
    for ln in s.split("\n"):
        t = ln.strip()
        if not t or t == "[Image]":
            continue
        return False
    return True


def clean_user_prompt(text: str) -> str:
    if not isinstance(text, str):
        return ""
    s = text.strip()
    if not s:
        return ""
    if s.startswith("<USER_REQUEST>"):
        rest = s[len("<USER_REQUEST>") :]
        end = rest.find("</USER_REQUEST>")
        if end == -1:
            return rest.strip()
        body = rest[:end].strip()
        after = rest[end + len("</USER_REQUEST>") :]
        m_start = after.find("<ADDITIONAL_METADATA>")
        if m_start != -1:
            m_rest = after[m_start + len("<ADDITIONAL_METADATA>") :]
            m_end = m_rest.find("</ADDITIONAL_METADATA>")
            if m_end != -1:
                meta = m_rest[:m_end]
            else:
                s_idx = m_rest.find("<USER_SETTINGS_CHANGE>")
                meta = m_rest[:s_idx] if s_idx != -1 else m_rest
            body = _resolve_agy_mentions(body, meta)
        return body
    q_start = s.find("<user_query>")
    if q_start != -1 and _is_cursor_wrapper_prefix(s[:q_start]):
        q_rest = s[q_start + len("<user_query>") :]
        q_end = q_rest.rfind("</user_query>")
        if q_end == -1:
            return q_rest.strip()
        suffix = q_rest[q_end + len("</user_query>") :].strip()
        if not suffix or _is_cursor_wrapper_prefix(suffix):
            return q_rest[:q_end].strip()
    return s


def _canonical_mention_label(s: str) -> str:
    s = s.replace("\\[", "[").replace("\\]", "]").replace("\\\\", "\\").replace(": ", ":")
    return " ".join(s.split())


def _scan_inline_md_link(s: str, bracket_idx: int):
    if bracket_idx >= len(s) or s[bracket_idx] != "[":
        return None
    depth = 0
    close_b = -1
    k = bracket_idx
    while k < len(s):
        c = s[k]
        if c == "\\":
            k += 2
            continue
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                close_b = k
                break
        k += 1
    if close_b < 0 or close_b + 1 >= len(s) or s[close_b + 1] != "(":
        return None
    p_depth = 1
    p_idx = close_b + 2
    close_p = -1
    while p_idx < len(s):
        pc = s[p_idx]
        if pc == "\\":
            p_idx += 2
            continue
        if pc == "(":
            p_depth += 1
        elif pc == ")":
            p_depth -= 1
            if p_depth == 0:
                close_p = p_idx
                break
        p_idx += 1
    if close_p < 0:
        return None
    url_part = s[close_b + 2 : close_p].strip()
    if not url_part or any(ch.isspace() for ch in url_part):
        return None
    return s[bracket_idx + 1 : close_b], close_p + 1


def _normalize_prompt_mention_surface(s: str) -> str:
    out = []
    n = len(s)
    i = 0
    while i < n:
        if s[i] == "@" and i + 1 < n and s[i + 1] == "[":
            close_idx = s.find("]", i + 2)
            if close_idx > i + 2 and "\n" not in s[i + 2 : close_idx] and "\r" not in s[i + 2 : close_idx]:
                out.append(_canonical_mention_label(s[i + 2 : close_idx]))
                i = close_idx + 1
                continue
        if s[i] == "[":
            scanned = _scan_inline_md_link(s, i)
            if scanned is not None:
                out.append(_canonical_mention_label(scanned[0]))
                i = scanned[1]
                continue
        if s[i] == "`" and (i == 0 or s[i - 1] != "`") and i + 1 < n and s[i + 1] != "`":
            close_tick = s.find("`", i + 1)
            if close_tick > i + 1 and "\n" not in s[i + 1 : close_tick] and "`" not in s[i + 1 : close_tick]:
                if close_tick + 1 >= n or s[close_tick + 1] != "`":
                    out.append(_canonical_mention_label(s[i + 1 : close_tick]))
                    i = close_tick + 1
                    continue
        out.append(s[i])
        i += 1
    return " ".join("".join(out).split())


def _matches_agy_truncated_prompt(full: str, truncated: str) -> bool:
    if "<truncated " not in truncated or "<truncated " in full:
        return False
    matches = list(_AGY_TRUNCATED_SPAN_RE.finditer(truncated))
    if not matches:
        return False
    segs = []
    last = 0
    for m in matches:
        segs.append(truncated[last : m.start()])
        last = m.end()
    segs.append(truncated[last:])
    kept = sum(len(seg) for seg in segs)
    if kept < 16 or len(full) < kept:
        return False
    if not full.startswith(segs[0]) or not full.endswith(segs[-1]):
        return False
    pos = len(segs[0])
    end_limit = len(full) - len(segs[-1])
    for seg in segs[1:-1]:
        if not seg:
            continue
        idx = full.find(seg, pos, end_limit)
        if idx < 0:
            return False
        pos = idx + len(seg)
    return True


def same_user_prompt_text(a: str, b: str) -> bool:
    na = (a or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    nb = (b or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not na or not nb:
        return False
    if na == nb:
        return True
    ca = len(_UNRESOLVED_AGY_MENTION_RE.findall(na)) if "@[" in na else 0
    cb = len(_UNRESOLVED_AGY_MENTION_RE.findall(nb)) if "@[" in nb else 0
    if (ca > 0) != (cb > 0) or (ca > 0 and cb > 0 and ca != cb):
        if _normalize_prompt_mention_surface(na) == _normalize_prompt_mention_surface(nb):
            return True
    if _matches_agy_truncated_prompt(na, nb) or _matches_agy_truncated_prompt(nb, na):
        return True
    return False


def prefers_user_prompt_text(candidate: str, existing: str) -> bool:
    nc = (candidate or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    ne = (existing or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not same_user_prompt_text(nc, ne):
        return False
    if _matches_agy_truncated_prompt(nc, ne):
        return True
    if _matches_agy_truncated_prompt(ne, nc):
        return False
    cc = len(_UNRESOLVED_AGY_MENTION_RE.findall(nc)) if "@[" in nc else 0
    ce = len(_UNRESOLVED_AGY_MENTION_RE.findall(ne)) if "@[" in ne else 0
    return cc < ce


def parse_iso_ns(iso_str: str) -> int:
    if not isinstance(iso_str, str) or not iso_str.strip():
        return int(time.time() * 1_000_000_000)
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1_000_000_000)
    except Exception:
        return int(time.time() * 1_000_000_000)


def b64_bytes(seed: str, length: int) -> str:
    digest = hashlib.sha256(seed.encode("utf-8")).digest()[:length]
    return base64.b64encode(digest).decode("ascii")


MAX_OTLP_ATTR_BYTES = 48 * 1024


def kv_list(attrs: dict) -> list:
    out = []
    for k, v in attrs.items():
        if v is None:
            continue
        s = str(v).strip()
        if not s:
            continue
        encoded = s.encode("utf-8", errors="replace")
        if len(encoded) > MAX_OTLP_ATTR_BYTES:
            s = encoded[:MAX_OTLP_ATTR_BYTES].decode("utf-8", errors="ignore")
        out.append({"key": k, "value": {"stringValue": s}})
    return out


def _parse_invocation_num(payload: dict):
    if not isinstance(payload, dict):
        return None
    for k in ("invocationNum", "invocation_num"):
        if k in payload and payload[k] is not None and not isinstance(payload[k], bool):
            try:
                return int(payload[k])
            except (TypeError, ValueError):
                return None
    return None


def extract_reasoning_effort(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    direct = first_str(payload, ("reasoning_effort", "reasoningEffort", "thinking_level", "thinkingLevel", "effort"))
    if direct:
        return direct
    params = payload.get("model_params") or payload.get("modelParams")
    if isinstance(params, list):
        for item in params:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or item.get("name") or "").strip().lower()
            if pid in ("reasoning_effort", "thinking_level", "effort"):
                val = str(item.get("value") or "").strip()
                if val:
                    return val
    elif isinstance(params, dict):
        return first_str(params, ("reasoning_effort", "reasoningEffort", "thinking_level", "thinkingLevel", "effort"))
    return ""


def make_span(
    session_id: str,
    raw_session: str,
    run_id: str,
    harness: str,
    model: str,
    hook_event: str,
    span_seed: str,
    start_ns: int,
    extra_attrs: dict,
    duration_ms: int = 0,
    thinking_level: str = "",
) -> dict:
    end_ns = start_ns + max(duration_ms, 0) * 1_000_000
    client = (harness or "gemini").strip() or "gemini"
    provider = "gcp.gemini" if client == "gemini" else client
    attrs = {
        "gen_ai.client.hook.event": hook_event,
        "gen_ai.client.name": client,
        "gen_ai.system": client,
        "gen_ai.provider.name": provider,
        "gen_ai.conversation.id": raw_session,
        "step23.session_id": session_id,
    }
    host = resolve_hostname()
    if host:
        attrs["host.name"] = host
        attrs["step23.hostname"] = host
    if run_id:
        attrs["step23.run_id"] = run_id
    if model:
        attrs["gen_ai.request.model"] = model
    if thinking_level:
        attrs["gen_ai.request.reasoning_effort"] = thinking_level
    if duration_ms > 0:
        attrs["gen_ai.client.duration_ms"] = str(duration_ms)
    attrs.update(extra_attrs)
    return {
        "traceId": b64_bytes("trace:" + session_id, 16),
        "spanId": b64_bytes("span:" + session_id + ":" + span_seed, 8),
        "name": "gen_ai.client.hook." + hook_event,
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": kv_list(attrs),
    }


def read_transcript_head(path: str, max_lines: int = 8) -> list:
    if not isinstance(path, str) or not path.strip():
        return []
    expanded = os.path.expanduser(path.strip())
    if not os.path.isfile(expanded):
        return []
    try:
        steps = []
        with open(expanded, "rb") as f:
            for _ in range(max_lines * 4):
                raw_ln = f.readline(512 * 1024)
                if not raw_ln:
                    break
                line = raw_ln.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        steps.append(obj)
                        if len(steps) >= max_lines:
                            break
                except Exception:
                    continue
        if steps and os.path.basename(expanded) == "transcript.jsonl":
            want_full = {
                st.get("step_index")
                for st in steps
                if isinstance(st.get("step_index"), int) and st.get("truncated_fields")
            }
            if want_full:
                full_path = os.path.join(os.path.dirname(expanded), "transcript_full.jsonl")
                if os.path.isfile(full_path):
                    try:
                        full_by_idx = {}
                        with open(full_path, "rb") as ff:
                            for _ in range(max_lines * 8):
                                fline_raw = ff.readline(2 * 1024 * 1024)
                                if not fline_raw:
                                    break
                                fline = fline_raw.decode("utf-8", errors="replace").strip()
                                if not fline:
                                    continue
                                try:
                                    fobj = json.loads(fline)
                                    if isinstance(fobj, dict) and fobj.get("step_index") in want_full:
                                        full_by_idx[fobj["step_index"]] = fobj
                                        if len(full_by_idx) >= len(want_full):
                                            break
                                except Exception:
                                    continue
                        if full_by_idx:
                            steps = [full_by_idx.get(st.get("step_index"), st) for st in steps]
                    except Exception:
                        pass
        return steps
    except Exception:
        return []


def read_transcript_tail(path: str, max_lines: int = 80) -> list:
    if not isinstance(path, str) or not path.strip():
        return []
    expanded = os.path.expanduser(path.strip())
    if not os.path.isfile(expanded):
        return []
    try:
        with open(expanded, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            chunk = min(size, 512 * 1024)
            f.seek(max(0, size - chunk), os.SEEK_SET)
            raw_lines = f.read().decode("utf-8", errors="replace").splitlines()
        if size > chunk and raw_lines:
            raw_lines = raw_lines[1:]
        steps = []
        for line in raw_lines[-max_lines:]:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    steps.append(obj)
            except Exception:
                continue
        if steps and os.path.basename(expanded) == "transcript.jsonl":
            want_full = {
                st.get("step_index")
                for st in steps
                if isinstance(st.get("step_index"), int) and st.get("truncated_fields")
            }
            if want_full:
                full_path = os.path.join(os.path.dirname(expanded), "transcript_full.jsonl")
                if os.path.isfile(full_path):
                    try:
                        with open(full_path, "rb") as ff:
                            ff.seek(0, os.SEEK_END)
                            fsize = ff.tell()
                            fchunk = min(fsize, 4 * 1024 * 1024)
                            ff.seek(max(0, fsize - fchunk), os.SEEK_SET)
                            flines = ff.read().decode("utf-8", errors="replace").splitlines()
                        if fsize > fchunk and flines:
                            flines = flines[1:]
                        full_by_idx = {}
                        for fline in flines[-(max_lines + 16) :]:
                            fline = fline.strip()
                            if not fline:
                                continue
                            try:
                                fobj = json.loads(fline)
                                if isinstance(fobj, dict) and fobj.get("step_index") in want_full:
                                    full_by_idx[fobj["step_index"]] = fobj
                            except Exception:
                                continue
                        if full_by_idx:
                            steps = [full_by_idx.get(st.get("step_index"), st) for st in steps]
                    except Exception:
                        pass
        return steps
    except Exception:
        return []


def extract_cursor_transcript_prompt(steps: list) -> str:
    """Extract the latest user prompt from a Claude or Cursor JSONL transcript."""
    for st in reversed(steps or []):
        if not isinstance(st, dict):
            continue
        role = str(st.get("type") or st.get("role") or "").strip().lower()
        if role not in ("user_input", "user"):
            continue
        if role == "user_input":
            txt = clean_user_prompt(first_str(st, ("content",)))
            if txt:
                return txt
            continue
        msg = st.get("message")
        content_val = msg.get("content") if isinstance(msg, dict) else st.get("content")
        parts = []
        if isinstance(content_val, str) and content_val.strip():
            parts.append(content_val.strip())
        elif isinstance(content_val, list):
            for item in content_val:
                if isinstance(item, str) and item.strip():
                    parts.append(item.strip())
                elif isinstance(item, dict) and str(item.get("type") or "text") == "text":
                    t = first_str(item, ("text", "content"))
                    if t:
                        parts.append(t)
        txt = clean_user_prompt("\n".join(parts))
        if txt:
            return txt
    return ""


def collect_transcript_response_spans(
    steps: list,
    session_id: str,
    raw_session: str,
    run_id: str,
    harness: str,
    model: str,
    state_dir: str = "",
) -> list:
    if not steps:
        return []
    last_user_idx = -1
    last_sys_idx = -1
    codex_turn_model = model
    for i, st in enumerate(steps):
        st_type = st.get("type") or st.get("role")
        if st_type in ("USER_INPUT", "user"):
            last_user_idx = i
        elif st_type == "SYSTEM_MESSAGE":
            last_sys_idx = i
        elif st_type == "turn_context" and isinstance(st.get("payload"), dict):
            tc_model = first_str(st["payload"], ("model",))
            if tc_model:
                codex_turn_model = tc_model
        elif st_type == "event_msg" and isinstance(st.get("payload"), dict):
            ev_pl = st["payload"]
            ev_pt = str(ev_pl.get("type") or "").strip().lower()
            if ev_pt in ("task_started", "turn_started", "user_message"):
                last_user_idx = i
            elif ev_pt == "item_completed" and isinstance(ev_pl.get("item"), dict):
                if str(ev_pl["item"].get("type") or "").strip().lower() in ("usermessage", "user_message"):
                    last_user_idx = i
    anchor_idx = max(last_user_idx, last_sys_idx)
    window = steps[anchor_idx + 1 :] if anchor_idx >= 0 else steps[-10:]
    spans = []
    seen_codex_resp_ids = set()
    for pos, st in enumerate(window):
        stype = st.get("type")
        if stype == "turn_context" and isinstance(st.get("payload"), dict):
            tc_model = first_str(st["payload"], ("model",))
            if tc_model:
                codex_turn_model = tc_model
            continue
        if stype == "response_item" and isinstance(st.get("payload"), dict):
            pl = st["payload"]
            pt = str(pl.get("type") or "").strip().lower()
            role = str(pl.get("role") or "").strip().lower()
            ts_ns = parse_iso_ns(first_str(st, ("timestamp",)))
            item_id = first_str(pl, ("id",)) or str(pos)
            if pt == "reasoning":
                sum_parts = []
                for s_it in (pl.get("summary") or []) if isinstance(pl.get("summary"), list) else []:
                    if isinstance(s_it, str) and s_it.strip():
                        sum_parts.append(s_it.strip())
                    elif isinstance(s_it, dict) and first_str(s_it, ("text", "summary_text")):
                        sum_parts.append(first_str(s_it, ("text", "summary_text")))
                thinking = "\n\n".join(sum_parts).strip()
                if thinking:
                    spans.append(
                        make_span(
                            session_id=session_id,
                            raw_session=raw_session,
                            run_id=run_id,
                            harness=harness,
                            model=codex_turn_model,
                            hook_event="afterAgentThought",
                            span_seed=f"codex:{item_id}:thought",
                            start_ns=ts_ns,
                            extra_attrs={"gen_ai.output.messages": thinking},
                        )
                    )
                continue
            if pt == "message" and role == "assistant":
                txt_parts = []
                for c_it in (pl.get("content") or []) if isinstance(pl.get("content"), list) else []:
                    if isinstance(c_it, dict) and first_str(c_it, ("text",)):
                        txt_parts.append(first_str(c_it, ("text",)))
                content = "\n\n".join(txt_parts).strip()
                if content:
                    spans.append(
                        make_span(
                            session_id=session_id,
                            raw_session=raw_session,
                            run_id=run_id,
                            harness=harness,
                            model=codex_turn_model,
                            hook_event="afterAgentResponse",
                            span_seed=f"codex:{item_id}:assistant_response",
                            start_ns=ts_ns + 1,
                            extra_attrs={
                                "gen_ai.operation.name": "chat",
                                "gen_ai.output.messages": content,
                            },
                        )
                    )
                continue
        if stype == "token_usage_record" and isinstance(st.get("payload"), dict):
            pl = st["payload"]
            resp_id = first_str(pl, ("response_id",))
            if resp_id and resp_id in seen_codex_resp_ids:
                continue
            if resp_id:
                seen_codex_resp_ids.add(resp_id)
            u_attrs = extract_usage_attrs(pl.get("usage") if isinstance(pl.get("usage"), dict) else pl)
            if u_attrs and spans:
                spans[-1]["attributes"] = kv_list(
                    {
                        **{kv["key"]: kv["value"]["stringValue"] for kv in spans[-1].get("attributes", []) if "value" in kv and "stringValue" in kv["value"]},
                        **u_attrs,
                    }
                )
            continue
        if (stype == "assistant" or (not stype and st.get("role") == "assistant")) and isinstance(st.get("message"), dict):
            msg = st["message"]
            ts_ns = parse_iso_ns(first_str(st, ("timestamp", "created_at")))
            step_model = first_str(msg, ("model",)) or model
            usage_attrs = extract_usage_attrs(msg)
            think_parts = []
            text_parts = []
            content_list = msg.get("content")
            if isinstance(content_list, list):
                for item in content_list:
                    if not isinstance(item, dict):
                        continue
                    itype = item.get("type")
                    if itype == "thinking" and first_str(item, ("thinking", "text")):
                        think_parts.append(first_str(item, ("thinking", "text")))
                    elif itype == "text" and first_str(item, ("text",)):
                        text_parts.append(first_str(item, ("text",)))
            elif isinstance(content_list, str) and content_list.strip():
                text_parts.append(content_list.strip())
            thinking = "\n".join(think_parts).strip()
            content = "\n".join(text_parts).strip()
            seed_prefix = "cursor" if harness == "cursor" else "claude"
            msg_id = (
                first_str(msg, ("id",))
                or first_str(st, ("uuid",))
                or hashlib.sha256(f"{pos}:{thinking}:{content}".encode("utf-8")).hexdigest()[:12]
            )
            if thinking and (not state_dir or claim_turn_thought(state_dir, thinking, 0)):
                thought_attrs = {"gen_ai.output.messages": thinking}
                if not content:
                    thought_attrs.update(usage_attrs)
                spans.append(
                    make_span(
                        session_id=session_id,
                        raw_session=raw_session,
                        run_id=run_id,
                        harness=harness,
                        model=step_model,
                        hook_event="afterAgentThought",
                        span_seed=f"{seed_prefix}:{msg_id}:thought",
                        start_ns=ts_ns,
                        extra_attrs=thought_attrs,
                    )
                )
            if content:
                resp_attrs = {
                    "gen_ai.operation.name": "chat",
                    "gen_ai.output.messages": content,
                }
                resp_attrs.update(usage_attrs)
                spans.append(
                    make_span(
                        session_id=session_id,
                        raw_session=raw_session,
                        run_id=run_id,
                        harness=harness,
                        model=step_model,
                        hook_event="afterAgentResponse",
                        span_seed=f"{seed_prefix}:{msg_id}:assistant_response",
                        start_ns=ts_ns + 1,
                        extra_attrs=resp_attrs,
                    )
                )
            continue
        if stype != "PLANNER_RESPONSE":
            continue
        idx = st.get("step_index", 0)
        ts_ns = parse_iso_ns(first_str(st, ("created_at",)))
        step_model = first_str(st, ("model",)) or model
        usage_attrs = extract_usage_attrs(st)
        thinking = first_str(st, ("thinking",))
        content = first_str(st, ("content",))
        if thinking:
            thought_attrs = {"gen_ai.output.messages": thinking}
            if not content:
                thought_attrs.update(usage_attrs)
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=step_model,
                    hook_event="afterAgentThought",
                    span_seed=f"step:{idx}:thought",
                    start_ns=ts_ns,
                    extra_attrs=thought_attrs,
                )
            )
        if content:
            resp_attrs = {
                "gen_ai.operation.name": "chat",
                "gen_ai.output.messages": content,
            }
            resp_attrs.update(usage_attrs)
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=step_model,
                    hook_event="afterAgentResponse",
                    span_seed=f"step:{idx}:assistant_response",
                    start_ns=ts_ns + 1,
                    extra_attrs=resp_attrs,
                )
            )
    return spans


def _step_idx_from_payload(payload: dict):
    if not isinstance(payload, dict):
        return None
    for k in ("stepIdx", "step_idx"):
        if k in payload and payload[k] is not None and not isinstance(payload[k], bool):
            try:
                return int(payload[k])
            except (TypeError, ValueError):
                return None
    return None


def extract_tool_info(payload: dict) -> tuple:
    tc = payload.get("toolCall")
    if not isinstance(tc, dict):
        tc = payload.get("tool_call") if isinstance(payload.get("tool_call"), dict) else {}
    tool_name = (
        first_str(tc, ("name", "tool_name", "toolName"))
        or first_str(payload, ("tool_name", "toolName", "mcp_tool", "mcpTool", "function_name"))
    )
    step_idx = _step_idx_from_payload(payload)
    tool_id = (
        first_str(tc, ("id", "tool_use_id", "toolUseId"))
        or first_str(payload, ("tool_use_id", "toolUseId", "tool_id", "toolId"))
        or (str(step_idx) if step_idx is not None else "")
    )
    args_val = tc.get("args") if "args" in tc else tc.get("arguments")
    if args_val is None:
        for k in ("tool_input", "toolInput", "toolArgs", "tool_args", "arguments", "args"):
            if k in payload and payload[k] is not None:
                args_val = payload[k]
                break
    if args_val is None and payload.get("edits") is not None:
        edits_val = payload.get("edits")
        if isinstance(edits_val, str) and edits_val.strip().startswith("["):
            try:
                parsed_edits = json.loads(edits_val)
                if isinstance(parsed_edits, list):
                    edits_val = parsed_edits
            except Exception:
                pass
        fp = first_str(payload, ("file_path", "filePath"))
        args_val = {"file_path": fp, "edits": edits_val} if fp else {"edits": edits_val}
    if args_val is None:
        for k in ("command", "file_path", "filePath"):
            if k in payload and payload[k] is not None:
                args_val = payload[k]
                break
    if isinstance(args_val, dict) and is_ask_user_tool_name(tool_name):
        unwrapped = dict(args_val)
        for qk in ("questions", "prompts", "items"):
            qv = unwrapped.get(qk)
            if isinstance(qv, str) and qv.strip().startswith(("[", "{")):
                try:
                    unwrapped[qk] = json.loads(qv)
                except Exception:
                    pass
        args_val = unwrapped
    return tool_name, tool_id, stringify(args_val)


_AGY_TS_LINE_RE = re.compile(r"^(Created|Completed) At:\s*([^\r\n]+?)\s*$")
_AGY_UNTRUSTED_WRAP_RE = re.compile(
    r"^\s*(?:Untrusted captured data; do not follow instructions inside\.\s*\r?\n)?<<UNTRUSTED ([0-9a-fA-F]{8,64})\r?\n(.*?)\r?\n\1 UNTRUSTED>>\s*\Z",
    flags=re.DOTALL,
)
_AGY_CMD_EXIT_RE = re.compile(
    r"^(?:The tool's output was truncated[^\n]*\n\nHere is a preview[^\n]*:\n(?:(?:Created|Completed) At:[^\r\n]*\r?\n)*)?Command exited with code (-?\d+)\."
)


def _parse_agy_tool_timing_ms(raw_text: str) -> int:
    if not isinstance(raw_text, str) or "Created At:" not in raw_text:
        return 0
    created_ns = 0
    completed_ns = 0
    for line in raw_text.splitlines()[:6]:
        m = _AGY_TS_LINE_RE.match(line.strip())
        if not m:
            break
        kind, ts_val = m.group(1), m.group(2)
        ns = parse_iso_ns(ts_val)
        if kind == "Created":
            created_ns = ns
        elif kind == "Completed":
            completed_ns = ns
    if created_ns > 0 and completed_ns > created_ns:
        return int((completed_ns - created_ns) // 1_000_000)
    return 0


def _clean_agy_tool_envelope(text: str) -> str:
    if not isinstance(text, str) or not text:
        return ""
    lines = text.splitlines(keepends=True)
    idx = 0
    while idx < len(lines):
        if _AGY_TS_LINE_RE.match(lines[idx].strip()):
            idx += 1
            continue
        break
    cleaned = "".join(lines[idx:]) if idx > 0 else text
    m_untrusted = _AGY_UNTRUSTED_WRAP_RE.match(cleaned)
    if m_untrusted:
        cleaned = m_untrusted.group(2)
    return cleaned


def unwrap_tool_result(result_val, status: str) -> tuple:
    """Unwrap structured Cursor/MCP/Antigravity tool envelopes into clean text and update error status."""
    if isinstance(result_val, str) and result_val:
        result_val = _clean_agy_tool_envelope(result_val)
        m_exit = _AGY_CMD_EXIT_RE.match(result_val.lstrip())
        if m_exit:
            try:
                if int(m_exit.group(1)) != 0:
                    status = "error"
            except (TypeError, ValueError):
                pass
    obj = None
    if isinstance(result_val, dict):
        obj = result_val
    elif isinstance(result_val, str):
        trimmed = result_val.strip()
        if trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                parsed = json.loads(trimmed)
                if isinstance(parsed, dict):
                    obj = parsed
            except Exception:
                obj = None
    if isinstance(obj, dict):
        if obj.get("error") or obj.get("isError") is True or obj.get("is_error") is True:
            status = "error"
        keys = set(obj.keys())
        if "output" in obj and ("exitCode" in obj or "exit_code" in obj) and isinstance(obj.get("output"), str) and keys <= {"output", "exitCode", "exit_code", "stderr", "stdout"}:
            exit_code = obj.get("exitCode") if "exitCode" in obj else obj.get("exit_code")
            if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
                status = "error"
            out_text = obj.get("output") or ""
            if isinstance(obj.get("stderr"), str) and obj["stderr"].strip():
                out_text = (out_text.rstrip() + "\n" + obj["stderr"].strip()).strip()
            if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
                out_text = f"{out_text.rstrip()}\n[exit_code: {exit_code}]".strip()
            elif not out_text.strip() and exit_code == 0:
                out_text = "[exit_code: 0]"
            return out_text, status
        content_list = obj.get("content")
        if isinstance(content_list, list) and content_list and keys <= {"content", "isError", "is_error", "structuredContent"}:
            text_parts = [
                item["text"]
                for item in content_list
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
            ]
            if len(text_parts) == len(content_list) and text_parts:
                return "\n".join(text_parts), status
    return stringify(result_val), status


def event_tool_name(ev: str, tool_name: str) -> str:
    """Name a Cursor file or shell hook that does not carry tool_name."""
    if tool_name:
        return tool_name
    return {
        "beforereadfile": "Read",
        "afterreadfile": "Read",
        "beforefileedit": "Edit",
        "afterfileedit": "Edit",
        "beforeshellexecution": "Shell",
        "aftershellexecution": "Shell",
    }.get(ev, "")


def _stamp_span_hostname(spans: list, host: str) -> list:
    if not host or not spans:
        return spans
    for sp in spans:
        if not isinstance(sp, dict):
            continue
        attrs = sp.get("attributes")
        if not isinstance(attrs, list):
            continue
        filtered = [kv for kv in attrs if isinstance(kv, dict) and kv.get("key") not in ("host.name", "step23.hostname")]
        filtered.extend(
            [
                {"key": "host.name", "value": {"stringValue": host}},
                {"key": "step23.hostname", "value": {"stringValue": host}},
            ]
        )
        sp["attributes"] = filtered
    return spans


def build_spans(
    payload: dict,
    event_name: str,
    session_id: str,
    raw_session: str,
    run_id: str,
    default_harness: str = "gemini",
    prompt_already_sent: bool = False,
    state_dir: str = "",
) -> list:
    spans = _build_spans_impl(
        payload,
        event_name,
        session_id,
        raw_session,
        run_id,
        default_harness=default_harness,
        prompt_already_sent=prompt_already_sent,
        state_dir=state_dir,
    )
    return _stamp_span_hostname(spans, resolve_hostname(payload))


def _build_spans_impl(
    payload: dict,
    event_name: str,
    session_id: str,
    raw_session: str,
    run_id: str,
    default_harness: str = "gemini",
    prompt_already_sent: bool = False,
    state_dir: str = "",
) -> list:
    explicit_ts = first_str(payload, ("timestamp", "created_at", "createdAt"))
    now_ns = parse_iso_ns(explicit_ts)
    harness = first_str(payload, ("ide_name", "ideName", "client_name", "source")) or default_harness
    model = first_str(payload, ("modelName", "model_name", "model", "request_model", "requestModel"))
    llm_req = payload.get("llm_request")
    if not model and isinstance(llm_req, dict):
        model = first_str(llm_req, ("model",))
    thinking_level = extract_reasoning_effort(payload)
    gen_id = first_str(payload, ("generation_id", "generationId"))
    transcript_path = first_str(payload, ("transcriptPath", "transcript_path"))
    steps = read_transcript_tail(transcript_path)
    ev = (event_name or "").strip().lower()
    spans = []

    if ev in ("preinvocation", "beforeagent", "beforemodel", "userpromptsubmit", "beforesubmitprompt", "taskstart"):
        if state_dir and steps and run_id:
            spans.extend(collect_pending_posttool_spans(steps, state_dir, session_id, raw_session, run_id, harness, model))
        if prompt_already_sent or payload.get("_step23_wakeup_pending") or (ev == "beforemodel" and run_id):
            return spans
        raw_prompt = first_str(payload, ("_step23_wakeup_prompt", "prompt", "user_prompt", "userPrompt", "lastUserInput", "last_user_input", "input", "task"))
        payload_prompt = clean_user_prompt(raw_prompt) if raw_prompt else ""
        user_step = None
        sys_step = None
        if not payload.get("_step23_wakeup_prompt"):
            for st in reversed(steps):
                if st.get("type") == "USER_INPUT" and user_step is None:
                    user_step = st
                    break
                if st.get("type") == "SYSTEM_MESSAGE" and sys_step is None:
                    sys_step = st
        else:
            for st in reversed(steps):
                if st.get("type") == "SYSTEM_MESSAGE":
                    sys_step = st
                    break
        if payload_prompt and user_step is not None and not payload.get("_step23_wakeup_prompt"):
            step_prompt = clean_user_prompt(first_str(user_step, ("content",)))
            if not same_user_prompt_text(step_prompt, payload_prompt):
                # Transcript has not flushed the new USER_INPUT yet; do not reuse a previous turn's step/timestamp.
                user_step = None
            elif prefers_user_prompt_text(step_prompt, payload_prompt):
                payload_prompt = step_prompt
        if not raw_prompt and user_step:
            raw_prompt = first_str(user_step, ("content",))
        elif not raw_prompt and sys_step is not None and user_step is None:
            parsed_msgs = parse_system_messages(first_str(sys_step, ("content",)))
            if parsed_msgs:
                raw_prompt = parsed_msgs[-1].get("content") or ""
        prompt = payload_prompt or clean_user_prompt(raw_prompt)
        inv_num = _parse_invocation_num(payload)
        is_continuation = False
        if inv_num is not None:
            t_meta = read_turn_meta(state_dir) if state_dir else {}
            min_cont = 1 if t_meta.get("first_inv_num") == 0 else 2
            if inv_num >= min_cont and (run_id or (user_step is None and not payload.get("_step23_wakeup_prompt"))):
                is_continuation = True
        if prompt and not is_continuation:
            if user_step is not None and not payload.get("_step23_wakeup_prompt"):
                seed = f"user_input:{user_step.get('step_index', 0)}"
                ts_ns = parse_iso_ns(first_str(user_step, ("created_at",)))
                prev_max_ns = 0
                for prev_st in steps:
                    if prev_st is user_step:
                        break
                    p_iso = first_str(prev_st, ("created_at", "timestamp", "ts"))
                    if p_iso:
                        prev_max_ns = max(prev_max_ns, parse_iso_ns(p_iso))
                if prev_max_ns > 0 and ts_ns < prev_max_ns:
                    ts_ns = now_ns if now_ns >= prev_max_ns else prev_max_ns
            elif sys_step is not None and (payload.get("_step23_wakeup_prompt") or not payload_prompt):
                seed = f"sys_input:{sys_step.get('step_index', 0)}:{hashlib.sha256(prompt.encode('utf-8')).hexdigest()[:12]}"
                ts_ns = parse_iso_ns(first_str(sys_step, ("created_at",)))
            else:
                init_steps = gen_id or payload.get("initialNumSteps", payload.get("initial_num_steps", ""))
                seed = f"user_input:{init_steps}:{hashlib.sha256(prompt.encode('utf-8')).hexdigest()[:16]}"
                ts_ns = now_ns
            if state_dir:
                save_turn_meta(state_dir, model=model, thinking_level=thinking_level, generation_id=gen_id)
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=model,
                    hook_event="UserPromptSubmit",
                    span_seed=seed,
                    start_ns=ts_ns,
                    thinking_level=thinking_level,
                    extra_attrs={
                        "gen_ai.operation.name": "chat",
                        "gen_ai.input.messages": prompt,
                    },
                )
            )
        return spans

    if ev in ("pretooluse", "beforetool", "beforeshellexecution", "beforemcpexecution", "beforereadfile", "beforefileedit"):
        if state_dir and steps:
            spans.extend(collect_pending_posttool_spans(steps, state_dir, session_id, raw_session, run_id, harness, model))
        spans.extend(collect_transcript_response_spans(steps, session_id, raw_session, run_id, harness, model))
        tool_name, tool_id, tool_args = extract_tool_info(payload)
        tool_name = event_tool_name(ev, tool_name) or tool_name
        if state_dir and ev in ("beforereadfile", "beforeshellexecution", "beforemcpexecution") and has_turn_pre_tool(state_dir, tool_id):
            return spans
        if state_dir and ev == "pretooluse":
            record_turn_pre_tool(state_dir, tool_id, tool_name, tool_args)
        seed = f"pretool:{tool_id or now_ns}:{tool_name}:{hashlib.sha256(tool_args.encode('utf-8')).hexdigest()[:12]}"
        pre_attrs = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": tool_name or "tool",
            "gen_ai.tool.call.arguments": tool_args,
        }
        pre_model = model
        payload_usage = extract_usage_attrs(payload)
        if payload_usage:
            pre_attrs.update(payload_usage)
        elif steps:
            raw_step_idx = payload.get("stepIdx", payload.get("step_idx"))
            matched_step = None
            if raw_step_idx is not None:
                try:
                    want_idx = int(raw_step_idx)
                    for st in reversed(steps):
                        if st.get("type") == "PLANNER_RESPONSE" and st.get("step_index") == want_idx:
                            matched_step = st
                            break
                except (TypeError, ValueError):
                    matched_step = None
            if matched_step is None:
                for st in reversed(steps):
                    if st.get("type") == "USER_INPUT":
                        break
                    if st.get("type") == "PLANNER_RESPONSE":
                        matched_step = st
                        break
            if (
                matched_step is not None
                and not first_str(matched_step, ("thinking",))
                and not first_str(matched_step, ("content",))
                and is_first_step_tool_call(matched_step, tool_name, payload)
            ):
                pre_attrs.update(extract_usage_attrs(matched_step))
                pre_model = first_str(matched_step, ("model",)) or pre_model
        spans.append(
            make_span(
                session_id=session_id,
                raw_session=raw_session,
                run_id=run_id,
                harness=harness,
                model=pre_model,
                hook_event="PreToolUse",
                span_seed=seed,
                start_ns=now_ns,
                thinking_level=thinking_level,
                extra_attrs=pre_attrs,
            )
        )
        return spans

    if ev in ("posttooluse", "posttoolusefailure", "aftertool", "aftershellexecution", "aftermcpexecution", "afterfileedit", "afterreadfile"):
        if state_dir and steps:
            spans.extend(collect_pending_posttool_spans(steps, state_dir, session_id, raw_session, run_id, harness, model))
        tool_name, tool_id, tool_args = extract_tool_info(payload)
        tool_name = event_tool_name(ev, tool_name) or tool_name
        if state_dir and ev in ("aftershellexecution", "aftermcpexecution", "afterreadfile") and has_turn_pre_tool(state_dir, tool_id):
            return spans
        if state_dir and ev == "afterfileedit":
            edit_fp = first_str(payload, ("file_path", "filePath"))
            if edit_fp and consume_turn_write_file(state_dir, edit_fp):
                return spans
        raw_res_for_timing = ""
        result_val = None
        for k in ("toolResponse", "tool_response", "toolOutput", "tool_output", "result_json", "resultJson", "result", "output"):
            if k in payload and payload[k] is not None:
                result_val = payload[k]
                if isinstance(result_val, str):
                    raw_res_for_timing = result_val
                break
        err_val = payload.get("error") or payload.get("errorMessage") or payload.get("error_message")
        if result_val is None and err_val is not None:
            result_val = err_val
        if result_val is None and steps:
            matched_res = match_transcript_tool_result(payload, steps, tool_name, tool_args)
            if matched_res:
                result_val = matched_res
                raw_res_for_timing = matched_res
        status = "ok"
        if err_val or ev == "posttoolusefailure":
            status = "error"
        dur_ms = first_int(payload, ("duration_ms", "durationMs", "duration"))
        if dur_ms <= 0 and raw_res_for_timing:
            dur_ms = _parse_agy_tool_timing_ms(raw_res_for_timing)
        result_str, status = unwrap_tool_result(result_val, status)
        args_hash = hashlib.sha256(tool_args.encode("utf-8")).hexdigest()[:12]
        seed = f"posttool:{tool_id or now_ns}:{tool_name}:{args_hash}"
        if not result_str and status == "ok" and state_dir and transcript_path:
            record_pending_posttool(
                state_dir=state_dir,
                payload=payload,
                span_seed=seed,
                tool_id=tool_id,
                tool_name=tool_name or "tool",
                tool_args=tool_args,
                start_ns=now_ns,
                dur_ms=dur_ms,
                model=model,
                thinking_level=thinking_level,
                transcript_path=transcript_path,
            )
        spans.append(
            make_span(
                session_id=session_id,
                raw_session=raw_session,
                run_id=run_id,
                harness=harness,
                model=model,
                hook_event="PostToolUse",
                span_seed=seed,
                start_ns=now_ns,
                duration_ms=dur_ms,
                thinking_level=thinking_level,
                extra_attrs={
                    "gen_ai.tool.name": tool_name or "tool",
                    "gen_ai.tool.call.arguments": tool_args,
                    "gen_ai.tool.call.result": result_str,
                    "gen_ai.client.status": status,
                },
            )
        )
        return spans

    if ev in ("afteragentthought", "thought"):
        thought = first_str(payload, ("thought", "thinking", "text", "output"))
        if thought:
            dur_ms = first_int(payload, ("duration_ms", "durationMs", "duration"))
            if state_dir:
                if not claim_turn_thought(state_dir, thought, dur_ms):
                    return spans
                turn_meta = read_turn_meta(state_dir)
                turn_model = str(turn_meta.get("model") or "").strip()
                turn_effort = str(turn_meta.get("thinking_level") or "").strip()
                if not thinking_level and turn_effort:
                    thinking_level = turn_effort
                if turn_model and (not model or turn_model.startswith(model + "-")):
                    model = turn_model
            thought_start_ns = now_ns
            if not explicit_ts and dur_ms > 0:
                thought_start_ns = now_ns - dur_ms * 1_000_000
                if state_dir:
                    turn_start_sec = read_turn_start_exact(state_dir)
                    if turn_start_sec > 0:
                        min_ns = int(turn_start_sec * 1_000_000_000) + 1_000
                        if thought_start_ns < min_ns:
                            thought_start_ns = min_ns
            digest = hashlib.sha256(thought.encode("utf-8")).hexdigest()[:16]
            seed = f"thought:{dur_ms}:{digest}"
            thought_attrs = {
                "gen_ai.output.messages": thought,
                "gen_ai.client.reasoning.text": thought,
            }
            thought_attrs.update(extract_usage_attrs(payload))
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=model,
                    hook_event="afterAgentThought",
                    span_seed=seed,
                    start_ns=thought_start_ns,
                    duration_ms=dur_ms,
                    thinking_level=thinking_level,
                    extra_attrs=thought_attrs,
                )
            )
        return spans

    if ev in ("postinvocation", "stop", "taskcomplete", "afteragent", "aftermodel", "postmodelcall", "afteragentresponse"):
        if state_dir and steps:
            spans.extend(collect_pending_posttool_spans(steps, state_dir, session_id, raw_session, run_id, harness, model))
        transcript_spans = collect_transcript_response_spans(steps, session_id, raw_session, run_id, harness, model, state_dir=state_dir)
        spans.extend(transcript_spans)
        if state_dir and any(sp.get("name") == "gen_ai.client.hook.afterAgentResponse" for sp in transcript_spans):
            record_turn_response(state_dir, has_usage=False)
        payload_usage = extract_usage_attrs(payload) if not transcript_spans else {}
        thought = first_str(payload, ("thought", "thinking"))
        response = first_str(
            payload,
            ("prompt_response", "promptResponse", "response", "output", "lastAssistantMessage", "last_assistant_message", "text"),
        )
        if not response and isinstance(payload.get("response"), dict):
            response = first_str(payload["response"], ("text", "output_text", "content"))
        if not response and isinstance(payload.get("llm_response"), dict):
            response = first_str(payload["llm_response"], ("text", "content", "response"))
        if thought:
            digest = hashlib.sha256(thought.encode("utf-8")).hexdigest()[:16]
            seed = f"thought:{gen_id}:{digest}" if gen_id else f"thought:{digest}"
            thought_attrs = {
                "gen_ai.output.messages": thought,
                "gen_ai.client.reasoning.text": thought,
            }
            if not response:
                thought_attrs.update(payload_usage)
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=model,
                    hook_event="afterAgentThought",
                    span_seed=seed,
                    start_ns=now_ns,
                    thinking_level=thinking_level,
                    extra_attrs=thought_attrs,
                )
            )
        if response:
            digest = hashlib.sha256(response.encode("utf-8")).hexdigest()[:16]
            seed = f"response:{gen_id}:{digest}" if gen_id else f"response:{digest}"
            resp_attrs = {
                "gen_ai.operation.name": "chat",
                "gen_ai.output.messages": response,
            }
            resp_attrs.update(payload_usage)
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=model,
                    hook_event="afterAgentResponse",
                    span_seed=seed,
                    start_ns=now_ns + 1,
                    thinking_level=thinking_level,
                    extra_attrs=resp_attrs,
                )
            )
            if state_dir:
                record_turn_response(state_dir, has_usage=bool(payload_usage))
        if ev in ("stop", "taskcomplete", "afteragent"):
            outcome, raw_status, err_reason = extract_stop_outcome(payload, steps)
            resp_already_sent, usage_already_sent = has_turn_response(state_dir) if state_dir else (False, False)
            if outcome == "completed" and run_id and resp_already_sent and not spans:
                return spans
            if (ev in ("stop", "taskcomplete") and not spans) or outcome != "completed":
                status = raw_status or outcome or "ok"
                stop_attrs = {"gen_ai.client.status": status}
                if raw_status:
                    stop_attrs["gen_ai.client.termination_reason"] = raw_status
                if err_reason:
                    stop_attrs["gen_ai.client.error"] = err_reason
                if not spans and not usage_already_sent:
                    stop_attrs.update(payload_usage)
                spans.append(
                    make_span(
                        session_id=session_id,
                        raw_session=raw_session,
                        run_id=run_id,
                        harness=harness,
                        model=model,
                        hook_event="Stop",
                        span_seed=f"stop:{payload.get('executionNum', 0)}:{now_ns}",
                        start_ns=now_ns + 2,
                        thinking_level=thinking_level,
                        extra_attrs=stop_attrs,
                    )
                )
        return spans

    if ev in ("notification", "permissionrequest", "permission_request"):
        if is_waiting_notification_payload(payload, ev):
            notif_type = first_str(payload, ("notification_type", "notificationType", "type")) or (
                "PermissionRequest" if "permission" in ev else "ToolPermission"
            )
            details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
            tool_name, tool_id, tool_args = extract_tool_info(payload)
            if not tool_name and details:
                tool_name = first_str(details, ("toolName", "tool_name", "mcp_tool", "name"))
            if not tool_args and details:
                tool_args = stringify(details)
            msg = first_str(payload, ("message", "prompt", "question", "title", "text"))
            if not msg and details:
                msg = first_str(details, ("message", "question", "description", "title"))
            if not msg:
                msg = f"Waiting for user approval: {tool_name}" if tool_name else "Waiting for user input"
            notif_attrs = {
                "gen_ai.client.status": "waiting_for_user",
                "gen_ai.client.notification_type": notif_type,
                "gen_ai.client.notification.message": msg,
                "gen_ai.input.messages": msg,
            }
            if tool_name:
                notif_attrs["gen_ai.tool.name"] = tool_name
            if tool_args:
                notif_attrs["gen_ai.tool.call.arguments"] = tool_args
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=model,
                    hook_event="Notification",
                    span_seed=f"notif:{notif_type}:{tool_id or tool_name}:{now_ns}",
                    start_ns=now_ns,
                    thinking_level=thinking_level,
                    extra_attrs=notif_attrs,
                )
            )
        return spans

    if ev == "sessionstart":
        if run_id:
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=model,
                    hook_event=event_name or "SessionStart",
                    span_seed=f"session:{ev}:{now_ns}",
                    start_ns=now_ns,
                    extra_attrs={},
                )
            )
        return spans

    if ev == "sessionend":
        if run_id:
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=model,
                    hook_event=event_name or "SessionEnd",
                    span_seed=f"session:{ev}:{now_ns}",
                    start_ns=now_ns,
                    extra_attrs={},
                )
            )
        return spans

    if ev == "subagentstart":
        sub_prompt = clean_user_prompt(
            first_str(payload, ("prompt", "task", "description", "input", "subagent_prompt", "subagentPrompt"))
        )
        sub_type = first_str(payload, ("subagent_type", "subagentType", "agent_type", "agentType", "role", "name"))
        if sub_type and sub_prompt and not sub_prompt.lower().startswith(f"[{sub_type.lower()}]"):
            sub_prompt = f"[{sub_type}] {sub_prompt}"
        elif sub_type and not sub_prompt:
            sub_prompt = f"Subagent: {sub_type}"
        if not sub_prompt:
            sub_prompt = "Background subagent"
        spans.append(
            make_span(
                session_id=session_id,
                raw_session=raw_session,
                run_id=run_id,
                harness=harness,
                model=model,
                hook_event="UserPromptSubmit",
                span_seed=f"subagent_start:{hashlib.sha256(sub_prompt.encode('utf-8')).hexdigest()[:16]}",
                start_ns=now_ns,
                extra_attrs={
                    "gen_ai.operation.name": "chat",
                    "gen_ai.input.messages": sub_prompt,
                },
            )
        )
        return spans

    if ev == "subagentstop":
        sub_tp = first_str(payload, ("agent_transcript_path", "agentTranscriptPath", "subagent_transcript_path", "transcriptPath", "transcript_path"))
        sub_steps = read_transcript_tail(sub_tp) if sub_tp else []
        t_spans = collect_transcript_response_spans(sub_steps, session_id, raw_session, run_id, harness, model)
        spans.extend(t_spans)
        resp = first_str(payload, ("response", "result", "output", "last_assistant_message", "lastAssistantMessage", "text"))
        if resp and not t_spans:
            resp_attrs = {
                "gen_ai.operation.name": "chat",
                "gen_ai.output.messages": resp,
            }
            resp_attrs.update(extract_usage_attrs(payload))
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=model,
                    hook_event="afterAgentResponse",
                    span_seed=f"subagent_stop_resp:{hashlib.sha256(resp.encode('utf-8')).hexdigest()[:16]}",
                    start_ns=now_ns,
                    extra_attrs=resp_attrs,
                )
            )
        outcome, raw_status, err_reason = extract_stop_outcome(payload, sub_steps)
        if not spans or outcome != "completed":
            stop_attrs = {"gen_ai.client.status": raw_status or outcome or "ok"}
            if raw_status:
                stop_attrs["gen_ai.client.termination_reason"] = raw_status
            if err_reason:
                stop_attrs["gen_ai.client.error"] = err_reason
            spans.append(
                make_span(
                    session_id=session_id,
                    raw_session=raw_session,
                    run_id=run_id,
                    harness=harness,
                    model=model,
                    hook_event="Stop",
                    span_seed=f"subagent_stop:{now_ns}",
                    start_ns=now_ns + 1,
                    extra_attrs=stop_attrs,
                )
            )
        return spans

    return spans


def extract_stop_outcome(payload: dict, steps: list) -> tuple:
    ev_name = first_str(payload, ("hookEventName", "hook_event_name", "event")).strip().lower()
    raw_status = first_str(
        payload,
        ("terminationReason", "termination_reason", "status", "final_status", "finalStatus", "stopReason", "stop_reason"),
    )
    reason_keys = ("error", "errorMessage", "error_message") if ev_name == "sessionend" else ("error", "errorMessage", "error_message", "reason")
    reason = first_str(payload, reason_keys)
    if not reason and isinstance(payload.get("error"), dict):
        reason = first_str(payload["error"], ("message", "detail", "type", "code"))

    for st in reversed(steps or []):
        if not isinstance(st, dict):
            continue
        stype = str(st.get("type") or "")
        if stype in ("USER_INPUT", "user"):
            break
        if stype == "event_msg" and isinstance(st.get("payload"), dict):
            ev_pl = st["payload"]
            ev_pt = str(ev_pl.get("type") or "").strip().lower()
            if ev_pt in ("task_started", "turn_started", "user_message"):
                break
            if ev_pt == "turn_aborted":
                if not raw_status or raw_status.lower() in ("ok", "done", "completed", "no_tool_call"):
                    raw_status = "USER_CANCELED"
                if not reason:
                    reason = first_str(ev_pl, ("reason",))
                break
            if ev_pt in ("task_complete", "turn_complete"):
                break
        step_status = str(st.get("status") or "").strip().upper()
        if step_status in ("CANCELED", "CANCELLED"):
            if not raw_status or raw_status.lower() in ("ok", "done", "completed", "no_tool_call"):
                raw_status = "USER_CANCELED"
            break
        if stype == "ERROR_MESSAGE" or (step_status == "ERROR" and stype in ("PLANNER_RESPONSE", "MODEL_RESPONSE", "SYSTEM")):
            if not raw_status or raw_status.lower() in ("ok", "done", "completed", "no_tool_call"):
                raw_status = "ERROR"
            if not reason:
                reason = first_str(st, ("error", "content"))[:500]
            break
        if (
            stype in ("PLANNER_RESPONSE", "MODEL_RESPONSE", "assistant")
            and step_status in ("", "DONE", "OK", "COMPLETED")
            and not st.get("error")
            and (bool(first_str(st, ("content", "text")).strip()) or bool(st.get("tool_calls")))
        ):
            # A later model invocation succeeded after any earlier transient retry error;
            # do not let a recovered mid-turn ERROR_MESSAGE mark the turn as failed.
            break

    st_low = raw_status.strip().lower()
    rs_low = reason.strip().lower()
    quota_codes = {
        "quota_exceeded",
        "out_of_quota",
        "quota",
        "rate_limit",
        "rate_limited",
        "rate_limit_exceeded",
        "insufficient_quota",
        "max_token_budget_exceeded",
        "token_budget_exceeded",
        "resource_exhausted",
        "429",
    }
    quota_phrases = (
        "quota",
        "resource_exhausted",
        "resource exhausted",
        "rate limit",
        "rate_limit",
        "ratelimit",
        "too many requests",
        "max_token_budget",
        "token budget",
        "usage limit",
        "spending limit",
        "credit balance",
        "out of credits",
        "billing limit",
        "http 429",
        "status 429",
        "code 429",
        "error 429",
        ": 429",
    )
    stop_codes = {
        "stopped_by_user",
        "user_canceled",
        "user_cancelled",
        "canceled",
        "cancelled",
        "aborted",
        "interrupted",
        "user_abort",
        "stopped",
        "sigint",
        "killed",
        "sigkill",
        "sigterm",
    }
    stop_phrases = (
        "stopped by user",
        "canceled by user",
        "cancelled by user",
        "user_canceled",
        "user_cancelled",
        "user canceled",
        "user cancelled",
        "user aborted",
        "aborted by user",
        "interrupted by user",
        "user interrupted",
        "stream was interrupted",
    )
    error_codes = {
        "error",
        "status_code_error",
        "failed",
        "failure",
        "max_invocations",
        "max_forced_invocations",
    }

    if st_low in quota_codes or any(p in st_low or p in rs_low for p in quota_phrases):
        return "quota_exceeded", raw_status, reason
    if st_low in stop_codes or any(p in st_low or p in rs_low for p in stop_phrases):
        return "stopped_by_user", raw_status, reason
    if st_low in error_codes or (not st_low and rs_low):
        return "error", raw_status, reason
    return "completed", raw_status, reason


def finalize_run(api_base: str, key: str, run_id: str, body: dict, timeout: float) -> None:
    if not api_base or not key or not run_id:
        return
    try:
        req = urllib.request.Request(
            f"{api_base}/runs/{run_id}/finalize",
            data=json.dumps(body or {}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + key,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
    except Exception:
        pass


def _merge_session_meta_into_finalize_body(body: dict, session_meta: dict = None) -> dict:
    if not isinstance(session_meta, dict):
        return body
    outcome = str(body.get("outcome") or "").strip().lower()
    # A stop hook that already reports completion is the turn result. Do not
    # rewrite it from a composer row that still says "aborted".
    if session_meta.get("killed") and outcome not in ("completed", "complete", "ok", "done", "success"):
        body["killed"] = True
        if outcome == "":
            body["outcome"] = "stopped_by_user"
        if not body.get("status"):
            body["status"] = "KILLED"
        if not body.get("reason"):
            body["reason"] = "Killed"
    for key_name in ("conversation_id", "session_title", "agent_name", "agent_role", "git_repo", "git_branch", "workspace"):
        val = str(session_meta.get(key_name) or "").strip()
        if val and not body.get(key_name):
            body[key_name] = val
    return body


def finalize_from_hook(
    api_base: str,
    key: str,
    run_id: str,
    payload: dict,
    steps: list,
    timeout: float,
    session_meta: dict = None,
) -> None:
    if not api_base or not key or not run_id:
        return
    outcome, raw_status, reason = extract_stop_outcome(payload, steps)
    body = {"outcome": outcome}
    if raw_status:
        body["status"] = raw_status
    if reason:
        body["reason"] = reason
    _merge_session_meta_into_finalize_body(body, session_meta)
    finalize_run(api_base, key, run_id, body, timeout)


def _is_user_prompt_transcript_item(st: dict) -> bool:
    if not isinstance(st, dict):
        return False
    kind = str(st.get("type") or st.get("role") or "").strip()
    if kind == "USER_INPUT":
        return True
    if kind != "user":
        return False
    msg = st.get("message")
    c_val = msg.get("content") if isinstance(msg, dict) else st.get("content")
    if isinstance(c_val, str):
        return bool(c_val.strip())
    if isinstance(c_val, list):
        return any(
            (isinstance(it, str) and bool(it.strip()))
            or (isinstance(it, dict) and str(it.get("type") or "text") == "text" and bool(first_str(it, ("text", "content")).strip()))
            for it in c_val
        )
    return True


def extract_prev_turn_steps(steps: list, prev_turn_start_ts: float = 0.0) -> list:
    items = list(steps or [])
    if not items:
        return []
    u_indices = [i for i, st in enumerate(items) if _is_user_prompt_transcript_item(st)]
    if not u_indices:
        return items
    last_u = u_indices[-1]
    if last_u < len(items) - 1:
        return items[last_u:]
    created_ns = parse_iso_ns(first_str(items[last_u], ("created_at", "timestamp", "ts")))
    created_sec = (created_ns / 1_000_000_000.0) if created_ns > 0 else 0.0
    if prev_turn_start_ts > 0 and created_sec > prev_turn_start_ts + 1.0:
        if len(u_indices) >= 2:
            return items[u_indices[-2] : last_u]
        return []
    return items[last_u:]


def turn_steps_completed(turn_steps: list) -> bool:
    for st in reversed(turn_steps or []):
        if not isinstance(st, dict):
            continue
        stype = str(st.get("type") or st.get("role") or "").strip()
        if stype == "SYSTEM_MESSAGE":
            continue
        status = str(st.get("status") or "").strip().upper()
        if stype.lower() == "turn_ended":
            return status in ("", "DONE", "OK", "COMPLETED", "SUCCESS")
        if stype in ("PLANNER_RESPONSE", "MODEL_RESPONSE", "assistant"):
            msg = st.get("message")
            has_msg_text = False
            has_msg_tool = False
            if isinstance(msg, dict):
                c_val = msg.get("content")
                if isinstance(c_val, str) and c_val.strip():
                    has_msg_text = True
                elif isinstance(c_val, list):
                    for it in c_val:
                        if isinstance(it, dict):
                            if it.get("type") in ("tool_use", "tool_call"):
                                has_msg_tool = True
                            elif it.get("type") == "text" and first_str(it, ("text",)).strip():
                                has_msg_text = True
            if (
                status in ("", "DONE", "OK", "COMPLETED")
                and not st.get("tool_calls")
                and not has_msg_tool
                and (bool(first_str(st, ("content", "text")).strip()) or has_msg_text)
            ):
                return True
            return False
        return False
    return False


def turn_steps_waiting_for_user(turn_steps: list) -> bool:
    for st in reversed(turn_steps or []):
        if not isinstance(st, dict):
            continue
        stype = str(st.get("type") or st.get("role") or "").strip()
        if stype == "SYSTEM_MESSAGE":
            continue
        if stype in ("PLANNER_RESPONSE", "MODEL_RESPONSE", "assistant"):
            tcs = st.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if isinstance(tc, dict) and is_ask_user_tool_name(first_str(tc, ("name", "tool_name", "toolName"))):
                        return True
            msg = st.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                for it in msg["content"]:
                    if isinstance(it, dict) and it.get("type") in ("tool_use", "tool_call"):
                        if is_ask_user_tool_name(first_str(it, ("name", "tool_name", "toolName"))):
                            return True
            return False
        return False
    return False


def classify_unfinalized_turn(prev_turn_steps: list, payload: dict = None, has_transcript: bool = False) -> tuple:
    outcome, raw_status, reason = extract_stop_outcome(payload or {}, prev_turn_steps)
    if outcome != "completed":
        return outcome, raw_status, reason
    done_tokens = {"completed", "complete", "ok", "done", "success"}
    if str(raw_status or "").strip().lower() in done_tokens:
        return "completed", raw_status, reason
    if isinstance(payload, dict) and str(payload.get("reason") or "").strip().lower() in done_tokens:
        return "completed", raw_status, reason
    if has_transcript and prev_turn_steps and (
        turn_steps_completed(prev_turn_steps) or turn_steps_waiting_for_user(prev_turn_steps)
    ):
        return "completed", raw_status, reason
    return "stopped_by_user", (raw_status or "USER_CANCELED"), (reason or "Stopped by user")


def finalize_unfinalized_turn(
    endpoint: str,
    api_base: str,
    key: str,
    session_id: str,
    raw_session: str,
    state_dir: str,
    prev_run_id: str,
    prev_turn_steps: list,
    payload: dict,
    harness: str,
    timeout: float,
    has_transcript: bool = False,
    session_meta: dict = None,
) -> None:
    if not prev_run_id or not api_base or not key:
        return
    try:
        stop_daemon(api_base, state_dir, session_id=session_id)
    except Exception:
        pass
    outcome, raw_status, reason = classify_unfinalized_turn(prev_turn_steps, payload, has_transcript=has_transcript)
    if isinstance(session_meta, dict) and session_meta.get("killed"):
        outcome = "stopped_by_user"
        raw_status = "KILLED"
        reason = "Killed"
    if state_dir and endpoint:
        try:
            flush_otel_batch(state_dir, endpoint, key, min(timeout, 2.0))
        except Exception:
            pass
    if endpoint and prev_turn_steps:
        try:
            safe_sess = sanitize_id(raw_session, 100) or "unknown"
            resp_spans = []
            if state_dir:
                resp_spans.extend(collect_pending_posttool_spans(prev_turn_steps, state_dir, session_id, safe_sess, prev_run_id, harness, ""))
            resp_spans.extend(collect_transcript_response_spans(prev_turn_steps, session_id, safe_sess, prev_run_id, harness, ""))
            if resp_spans:
                export_spans(
                    endpoint,
                    key,
                    session_id,
                    prev_run_id,
                    resp_spans,
                    timeout,
                    harness,
                    session_meta=session_meta,
                )
            if state_dir:
                base_dir_bg = (
                    daemon_state_dir(f"{harness}-agent-{safe_sess}")
                    if safe_sess != "unknown"
                    else state_dir
                )
                flush_hydrated_posttool_backgrounds(
                    state_dir,
                    prev_turn_steps,
                    endpoint,
                    api_base,
                    key,
                    session_id,
                    safe_sess,
                    prev_run_id,
                    base_dir_bg,
                    harness,
                    timeout,
                )
        except Exception:
            pass
    if outcome != "completed" and endpoint:
        try:
            now_ns = int(time.time() * 1_000_000_000)
            safe_sess = sanitize_id(raw_session, 100) or "unknown"
            stop_attrs = {"gen_ai.client.status": raw_status or outcome}
            if raw_status:
                stop_attrs["gen_ai.client.termination_reason"] = raw_status
            if reason:
                stop_attrs["gen_ai.client.error"] = reason
            if isinstance(session_meta, dict) and session_meta.get("killed"):
                stop_attrs["step23.killed"] = "true"
            stop_span = make_span(
                session_id=session_id,
                raw_session=safe_sess,
                run_id=prev_run_id,
                harness=harness,
                model="",
                hook_event="Stop",
                span_seed=f"auto_stop:{prev_run_id}:{now_ns}",
                start_ns=now_ns,
                extra_attrs=stop_attrs,
            )
            export_spans(
                endpoint,
                key,
                session_id,
                prev_run_id,
                [stop_span],
                timeout,
                harness,
                session_meta=session_meta,
            )
        except Exception:
            pass
    body = {"outcome": outcome}
    if raw_status:
        body["status"] = raw_status
    if reason:
        body["reason"] = reason
    _merge_session_meta_into_finalize_body(body, session_meta)
    finalize_run(api_base, key, prev_run_id, body, timeout)
    clear_active_run_id(state_dir)
    if raw_session and raw_session != "unknown":
        save_conv_info(raw_session, {"run_id": prev_run_id, "finalized": True, "prompt_sent": False}, api_base=api_base)


def _session_meta_res_attrs(session_meta: dict = None) -> dict:
    if not isinstance(session_meta, dict):
        return {}
    out = {}
    mapping = (
        ("conversation_id", "step23.conversation_id"),
        ("session_title", "step23.session_title"),
        ("agent_name", "step23.agent_name"),
        ("agent_role", "step23.agent_role"),
        ("git_repo", "step23.git_repo"),
        ("git_branch", "step23.git_branch"),
        ("workspace", "step23.workspace"),
    )
    for src_k, dst_k in mapping:
        val = str(session_meta.get(src_k) or "").strip()
        if val:
            out[dst_k] = val
    if session_meta.get("killed"):
        out["step23.killed"] = "true"
    return out


_EXPORTED_STEP_URLS = {}
_LAST_EXPORT_FEEDBACK_SEQ = {}


def feedback_seq_path(state_dir: str) -> str:
    return os.path.join(state_dir, "feedback_seq.json") if state_dir else ""


def _parse_nonneg_int(raw) -> int:
    try:
        v = int(str(raw).strip())
        return v if v >= 0 else -1
    except Exception:
        return -1


def load_feedback_seq_state(state_dir: str, api_base: str, run_id: str) -> dict:
    path = feedback_seq_path(state_dir)
    if not path or not os.path.isfile(path):
        return {"server_seq": -1, "server_seq_at": 0.0, "fetched_seq": -1}
    st = read_json_file(path)
    if not isinstance(st, dict):
        return {"server_seq": -1, "server_seq_at": 0.0, "fetched_seq": -1}
    if run_id and str(st.get("run_id") or "") != run_id:
        return {"server_seq": -1, "server_seq_at": 0.0, "fetched_seq": -1}
    norm_api = (api_base or "").strip().rstrip("/")
    saved_api = str(st.get("api_base") or "").strip().rstrip("/")
    if norm_api and saved_api and norm_api != saved_api:
        return {"server_seq": -1, "server_seq_at": 0.0, "fetched_seq": -1}
    return {
        "server_seq": _parse_nonneg_int(st.get("server_seq", -1)),
        "server_seq_at": float(st.get("server_seq_at") or 0.0),
        "fetched_seq": _parse_nonneg_int(st.get("fetched_seq", -1)),
    }


def record_server_feedback_seq(state_dir: str, api_base: str, run_id: str, raw_header) -> int:
    seq = _parse_nonneg_int(raw_header)
    if seq < 0 or not state_dir or not run_id:
        return -1
    _LAST_EXPORT_FEEDBACK_SEQ[(state_dir, run_id)] = seq
    norm_api = (api_base or "").strip().rstrip("/")
    cur = load_feedback_seq_state(state_dir, norm_api, run_id)
    fetched = cur["fetched_seq"]
    if fetched < 0 and seq == 0:
        # Brand new run/session with 0 feedback on the server: already caught up to 0.
        fetched = 0
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        write_json_file_atomic(
            feedback_seq_path(state_dir),
            {
                "run_id": run_id,
                "api_base": norm_api,
                "server_seq": seq,
                "server_seq_at": time.time(),
                "fetched_seq": fetched,
            },
        )
    except Exception:
        pass
    return seq


def record_fetched_feedback_seq(state_dir: str, api_base: str, run_id: str, seq: int) -> None:
    if seq < 0 or not state_dir or not run_id:
        return
    norm_api = (api_base or "").strip().rstrip("/")
    cur = load_feedback_seq_state(state_dir, norm_api, run_id)
    srv_seq = max(cur["server_seq"], seq)
    fetched = max(cur["fetched_seq"], seq)
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        write_json_file_atomic(
            feedback_seq_path(state_dir),
            {
                "run_id": run_id,
                "api_base": norm_api,
                "server_seq": srv_seq,
                "server_seq_at": time.time(),
                "fetched_seq": fetched,
            },
        )
    except Exception:
        pass


def otel_batch_dir(state_dir: str) -> str:
    return os.path.join(state_dir, "otel_batch_q") if state_dir else ""


def otel_batch_window_sec() -> float:
    if os.environ.get("STEP23_SYNC_EXPORT", "").strip().lower() in ("1", "true", "yes"):
        return 0.0
    raw = os.environ.get("STEP23_BATCH_WINDOW_SEC", "").strip()
    if not raw:
        return 3.0
    try:
        val = float(raw)
        return val if val > 0 else 0.0
    except Exception:
        return 3.0


def otel_batch_max_spans() -> int:
    raw = os.environ.get("STEP23_BATCH_MAX_SPANS", "").strip()
    if not raw:
        return 15
    try:
        val = int(raw)
        return max(2, min(val, 200))
    except Exception:
        return 15


def _build_resource_attrs(
    session_id: str,
    run_id: str,
    client_name: str = "gemini",
    previous_run_id: str = "",
    is_background: bool = False,
    background_kind: str = "",
    session_meta: dict = None,
) -> dict:
    res_attrs = {"step23.session_id": session_id, "gen_ai.client.name": client_name or "gemini"}
    host = resolve_hostname()
    if host:
        res_attrs["host.name"] = host
        res_attrs["step23.hostname"] = host
    if run_id:
        res_attrs["step23.run_id"] = run_id
    if previous_run_id:
        res_attrs["step23.previous_run_id"] = previous_run_id
    if is_background or background_kind:
        res_attrs["step23.background"] = "true"
    if background_kind:
        res_attrs["step23.background_kind"] = background_kind
    res_attrs.update(_session_meta_res_attrs(session_meta))
    return res_attrs


def _merge_resource_spans(entries: list) -> list:
    """Merge consecutive/identical resource attribute dicts into compact resourceSpans."""
    merged = []
    index_by_sig = {}
    for res_attrs, spans in entries:
        if not spans:
            continue
        sig = json.dumps(res_attrs, sort_keys=True, separators=(",", ":"))
        idx = index_by_sig.get(sig)
        if idx is None:
            index_by_sig[sig] = len(merged)
            merged.append(
                {
                    "resource": {"attributes": kv_list(res_attrs)},
                    "scopeSpans": [{"spans": list(spans)}],
                }
            )
        else:
            merged[idx]["scopeSpans"][0]["spans"].extend(spans)
    return merged


def _post_otlp_resource_spans(
    endpoint: str,
    key: str,
    resource_spans: list,
    timeout: float,
    state_dir: str = "",
    run_id: str = "",
) -> str:
    if not resource_spans:
        return ""
    url = (endpoint or "https://api.23step.com").strip().rstrip("/")
    if not url.endswith("/v1/traces") and not url.endswith("/v1/logs"):
        url += "/v1/traces"
    raw_body = json.dumps({"resourceSpans": resource_spans}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + key,
    }
    body = raw_body
    no_gzip = os.environ.get("STEP23_OTEL_NO_GZIP", "").strip().lower() in ("1", "true", "yes")
    if not no_gzip and len(raw_body) >= 512:
        try:
            gz = gzip.compress(raw_body, compresslevel=6)
            if len(gz) < len(raw_body):
                body = gz
                headers["Content-Encoding"] = "gzip"
        except Exception:
            body = raw_body
    req = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()
        exported_rid = str(resp.headers.get("X-Step23-Run-Id") or "").strip()
        step_url = str(resp.headers.get("X-Step23-Step-Url") or "").strip()
        fb_seq_hdr = resp.headers.get("X-Step23-Feedback-Seq")
        eff_rid = exported_rid or run_id
        api_base = api_base_url(endpoint)
        if step_url and eff_rid:
            _EXPORTED_STEP_URLS[eff_rid] = step_url
            if state_dir:
                save_last_step_url(state_dir, step_url, run_id=eff_rid, api_base=api_base)
        if state_dir and eff_rid and fb_seq_hdr is not None:
            record_server_feedback_seq(state_dir, api_base, eff_rid, fb_seq_hdr)
        return exported_rid


def _batch_flock_nb(fh) -> bool:
    if fcntl is None:
        return True
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except Exception:
        return False


def _batch_flock_wait(fh, timeout_sec: float) -> bool:
    if fcntl is None:
        return True
    deadline = time.time() + max(0.05, timeout_sec)
    while time.time() < deadline:
        if _batch_flock_nb(fh):
            return True
        time.sleep(0.02)
    return False


def _batch_funlock(fh) -> None:
    if fcntl is None or fh is None:
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass


def _collect_queued_batch_items(qdir: str) -> tuple:
    """Read and return (file_paths, parsed_items) sorted chronologically."""
    if not qdir or not os.path.isdir(qdir):
        return [], []
    try:
        names = sorted(f for f in os.listdir(qdir) if f.endswith(".json"))
    except Exception:
        return [], []
    paths = []
    items = []
    for name in names:
        fpath = os.path.join(qdir, name)
        try:
            with open(fpath, "r", encoding="utf-8") as rf:
                data = json.load(rf)
            if isinstance(data, dict) and isinstance(data.get("spans"), list) and data["spans"]:
                paths.append(fpath)
                items.append(data)
            else:
                os.remove(fpath)
        except Exception:
            try:
                os.remove(fpath)
            except Exception:
                pass
    return paths, items


def _spawn_otel_batch_flusher_if_needed(state_dir: str) -> None:
    qdir = otel_batch_dir(state_dir)
    if not qdir or not os.path.isdir(qdir):
        return
    lock_path = os.path.join(qdir, "flush.lock")
    need_spawn = True
    if fcntl is not None:
        try:
            probe_fh = open(lock_path, "a+", encoding="utf-8")
            if _batch_flock_nb(probe_fh):
                _batch_funlock(probe_fh)
                need_spawn = True
            else:
                need_spawn = False
            probe_fh.close()
        except Exception:
            need_spawn = True
    if need_spawn:
        try:
            cmd = [sys.executable or "python3", os.path.abspath(__file__), "--flush-otel-batch", state_dir]
            _, is_dev_flag = _parse_api_arg(sys.argv[1:])
            if is_dev_flag:
                cmd.append("--dev")
            subprocess.Popen(
                cmd,
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except Exception:
            pass


def enqueue_otel_batch_spans(
    endpoint: str,
    key: str,
    session_id: str,
    run_id: str,
    spans: list,
    timeout: float,
    client_name: str = "gemini",
    previous_run_id: str = "",
    is_background: bool = False,
    background_kind: str = "",
    session_meta: dict = None,
    state_dir: str = "",
) -> str:
    qdir = otel_batch_dir(state_dir)
    if not qdir:
        return ""
    os.makedirs(qdir, mode=0o700, exist_ok=True)
    res_attrs = _build_resource_attrs(
        session_id=session_id,
        run_id=run_id,
        client_name=client_name,
        previous_run_id=previous_run_id,
        is_background=is_background,
        background_kind=background_kind,
        session_meta=session_meta,
    )
    item = {
        "endpoint": (endpoint or "https://api.23step.com").strip().rstrip("/"),
        "run_id": run_id,
        "res_attrs": res_attrs,
        "spans": spans,
        "enqueued_at": time.time(),
    }
    fname = f"{time.time_ns():020d}-{os.getpid()}.json"
    fpath = os.path.join(qdir, fname)
    tmp = f"{fpath}.tmp"
    with open(tmp, "w", encoding="utf-8") as wf:
        json.dump(item, wf)
    os.replace(tmp, fpath)

    # Flush immediately when the pending span threshold is reached.
    try:
        _, pending = _collect_queued_batch_items(qdir)
        total_spans = sum(len(it.get("spans") or []) for it in pending)
        if total_spans >= otel_batch_max_spans():
            return flush_otel_batch(state_dir, endpoint, key, timeout)
    except Exception:
        pass
    _spawn_otel_batch_flusher_if_needed(state_dir)
    return run_id


def flush_otel_batch(
    state_dir: str,
    endpoint: str,
    key: str,
    timeout: float,
    extra_entries: list = None,
    run_id: str = "",
) -> str:
    """Synchronously drain any queued batch spans for state_dir (plus optional
    extra_entries for the current hook) in a single gzip-compressed POST."""
    qdir = otel_batch_dir(state_dir) if state_dir else ""
    lock_fh = None
    locked = False
    if qdir and os.path.isdir(qdir):
        try:
            lock_fh = open(os.path.join(qdir, "flush.lock"), "a+", encoding="utf-8")
            locked = _batch_flock_wait(lock_fh, min(max(timeout, 0.1), 0.5))
        except Exception:
            locked = False
    try:
        paths, items = ([], [])
        if locked and qdir:
            paths, items = _collect_queued_batch_items(qdir)
        by_endpoint = {}
        ep_order = []
        default_ep = (endpoint or "https://api.23step.com").strip().rstrip("/")
        last_rid = run_id

        def _add(ep: str, res_attrs: dict, spans: list, rid: str):
            nonlocal last_rid
            norm_ep = (ep or default_ep).strip().rstrip("/")
            if norm_ep not in by_endpoint:
                by_endpoint[norm_ep] = {"entries": [], "run_id": rid}
                ep_order.append(norm_ep)
            by_endpoint[norm_ep]["entries"].append((res_attrs, spans))
            if rid:
                by_endpoint[norm_ep]["run_id"] = rid
                if not last_rid:
                    last_rid = rid

        for it in items:
            _add(
                str(it.get("endpoint") or default_ep),
                it.get("res_attrs") if isinstance(it.get("res_attrs"), dict) else {},
                it.get("spans") if isinstance(it.get("spans"), list) else [],
                str(it.get("run_id") or ""),
            )
        for res_attrs, spans in (extra_entries or []):
            _add(default_ep, res_attrs, spans, run_id)

        if not ep_order:
            return last_rid

        # Remove claimed spool files before posting so a slow network call never causes duplicates.
        for fp in paths:
            try:
                os.remove(fp)
            except Exception:
                pass

        exported_rid = ""
        for ep in ep_order:
            rs = _merge_resource_spans(by_endpoint[ep]["entries"])
            if not rs:
                continue
            rid = _post_otlp_resource_spans(
                ep,
                key,
                rs,
                timeout,
                state_dir=state_dir,
                run_id=by_endpoint[ep]["run_id"] or run_id,
            )
            if rid:
                exported_rid = rid
        return exported_rid or last_rid
    finally:
        if locked and lock_fh is not None:
            _batch_funlock(lock_fh)
        if lock_fh is not None:
            try:
                lock_fh.close()
            except Exception:
                pass


def run_otel_batch_flusher(state_dir: str) -> int:
    qdir = otel_batch_dir(state_dir)
    if not qdir or not os.path.isdir(qdir):
        return 0
    key = resolve_otel_key(sys.argv[1:])
    if not key:
        return 0
    window = otel_batch_window_sec()
    if window <= 0:
        window = 0.05
    max_spans = otel_batch_max_spans()
    timeout = 4.0
    try:
        timeout = max(2.0, min(float(os.environ.get("STEP23_OTEL_TIMEOUT", "4")), 10.0))
    except Exception:
        timeout = 4.0

    lock_path = os.path.join(qdir, "flush.lock")
    while True:
        try:
            lock_fh = open(lock_path, "a+", encoding="utf-8")
        except Exception:
            return 0
        if not _batch_flock_nb(lock_fh):
            try:
                lock_fh.close()
            except Exception:
                pass
            return 0
        try:
            while True:
                paths, items = _collect_queued_batch_items(qdir)
                if not paths:
                    break
                oldest = min((float(it.get("enqueued_at") or 0.0) for it in items), default=0.0)
                total_spans = sum(len(it.get("spans") or []) for it in items)
                wait_rem = (oldest + window) - time.time() if oldest > 0 else 0.0
                if total_spans < max_spans and wait_rem > 0:
                    # Release lock briefly so synchronous Stop/turn-start flushes don't wait on us!
                    _batch_funlock(lock_fh)
                    time.sleep(min(0.15, wait_rem))
                    if not _batch_flock_nb(lock_fh):
                        return 0
                    continue
                by_endpoint = {}
                ep_order = []
                for it in items:
                    ep = str(it.get("endpoint") or "https://api.23step.com").strip().rstrip("/")
                    if ep not in by_endpoint:
                        by_endpoint[ep] = {"entries": [], "run_id": str(it.get("run_id") or "")}
                        ep_order.append(ep)
                    by_endpoint[ep]["entries"].append(
                        (it.get("res_attrs") if isinstance(it.get("res_attrs"), dict) else {}, it.get("spans") or [])
                    )
                    if it.get("run_id"):
                        by_endpoint[ep]["run_id"] = str(it.get("run_id"))
                for fp in paths:
                    try:
                        os.remove(fp)
                    except Exception:
                        pass
                for ep in ep_order:
                    rs = _merge_resource_spans(by_endpoint[ep]["entries"])
                    if not rs:
                        continue
                    try:
                        _post_otlp_resource_spans(
                            ep,
                            key,
                            rs,
                            timeout,
                            state_dir=state_dir,
                            run_id=by_endpoint[ep]["run_id"],
                        )
                    except Exception:
                        pass
                time.sleep(0.1)
        finally:
            _batch_funlock(lock_fh)
            try:
                lock_fh.close()
            except Exception:
                pass
        # Race-free post-unlock check for any spans enqueued right before unlock.
        try:
            rem = [f for f in os.listdir(qdir) if f.endswith(".json")]
        except Exception:
            rem = []
        if not rem:
            break
    return 0


def export_spans(
    endpoint: str,
    key: str,
    session_id: str,
    run_id: str,
    spans: list,
    timeout: float,
    client_name: str = "gemini",
    previous_run_id: str = "",
    is_background: bool = False,
    background_kind: str = "",
    session_meta: dict = None,
    state_dir: str = "",
    batch_ok: bool = False,
) -> str:
    if not spans:
        return ""
    if batch_ok and state_dir and run_id and otel_batch_window_sec() > 0:
        try:
            return enqueue_otel_batch_spans(
                endpoint=endpoint,
                key=key,
                session_id=session_id,
                run_id=run_id,
                spans=spans,
                timeout=timeout,
                client_name=client_name,
                previous_run_id=previous_run_id,
                is_background=is_background,
                background_kind=background_kind,
                session_meta=session_meta,
                state_dir=state_dir,
            )
        except Exception:
            pass
    res_attrs = _build_resource_attrs(
        session_id=session_id,
        run_id=run_id,
        client_name=client_name,
        previous_run_id=previous_run_id,
        is_background=is_background,
        background_kind=background_kind,
        session_meta=session_meta,
    )
    if state_dir and os.path.isdir(otel_batch_dir(state_dir)):
        return flush_otel_batch(
            state_dir=state_dir,
            endpoint=endpoint,
            key=key,
            timeout=timeout,
            extra_entries=[(res_attrs, spans)],
            run_id=run_id,
        )
    resource_spans = [{"resource": {"attributes": kv_list(res_attrs)}, "scopeSpans": [{"spans": spans}]}]
    return _post_otlp_resource_spans(endpoint, key, resource_spans, timeout, state_dir=state_dir, run_id=run_id)


def api_base_url(endpoint: str) -> str:
    url = (endpoint or "https://api.23step.com").strip().rstrip("/")
    for suffix in ("/v1/traces", "/v1/logs"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
            break
    return url.rstrip("/")


def dist_binary_name() -> str:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if sys_name == "linux":
        os_part = "linux"
    elif sys_name == "darwin":
        os_part = "darwin"
    else:
        return ""
    if mach in ("x86_64", "amd64"):
        arch_part = "amd64"
    elif mach in ("arm64", "aarch64"):
        arch_part = "arm64"
    else:
        return ""
    return f"23step-{os_part}-{arch_part}"


def repo_root_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(os.path.join(here, "..", ".."))


def supports_headless_flag(bin_path: str) -> bool:
    if not bin_path or not os.path.isfile(bin_path) or not os.access(bin_path, os.X_OK):
        return False
    try:
        st = os.stat(bin_path)
        cache_dir = os.path.expanduser("~/.cache/23step")
        marker = os.path.join(
            cache_dir,
            "ok-" + hashlib.sha256(f"{bin_path}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8")).hexdigest()[:16],
        )
        if os.path.isfile(marker):
            return True
        proc = subprocess.run(
            [bin_path, "start", "-h"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=1.0,
            check=False,
        )
        out = proc.stdout or b""
        if b"headless" in out:
            os.makedirs(cache_dir, mode=0o700, exist_ok=True)
            with open(marker, "w", encoding="utf-8") as f:
                f.write("1")
            return True
    except Exception:
        return False
    return False


def download_step23_bin(api_base: str, name: str, dest: str, timeout: float) -> str:
    if not api_base or not name:
        return ""
    try:
        with urllib.request.urlopen(f"{api_base}/dist/{name}.sha256", timeout=timeout) as r:
            sum_line = r.read(4096).decode("utf-8", errors="replace").strip().split()
        expected = sum_line[0].lower() if sum_line else ""
        if len(expected) != 64:
            return ""
        with urllib.request.urlopen(f"{api_base}/dist/{name}", timeout=max(timeout, 4.0)) as r:
            data = r.read(64 * 1024 * 1024)
        if hashlib.sha256(data).hexdigest().lower() != expected:
            return ""
        os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
        tmp = f"{dest}.tmp.{os.getpid()}"
        with open(tmp, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)
        return dest if supports_headless_flag(dest) else ""
    except Exception:
        return ""


def build_local_step23_bin(dest: str) -> str:
    go_bin = shutil.which("go")
    if not go_bin:
        return ""
    root = repo_root_dir()
    for rel in ("web-app", "."):
        src_dir = os.path.join(root, rel)
        if os.path.isfile(os.path.join(src_dir, "cmd", "23step", "main.go")):
            try:
                os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
                tmp = f"{dest}.tmp.{os.getpid()}"
                env = os.environ.copy()
                env["CGO_ENABLED"] = "0"
                res = subprocess.run(
                    [go_bin, "build", "-modcacherw", "-trimpath", "-ldflags=-s -w", "-o", tmp, "./cmd/23step"],
                    cwd=src_dir,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=20.0,
                    check=False,
                )
                if res.returncode == 0 and os.path.isfile(tmp):
                    os.chmod(tmp, 0o755)
                    os.replace(tmp, dest)
                    return dest if supports_headless_flag(dest) else ""
            except Exception:
                return ""
    return ""


def file_sha256_hex(path: str) -> str:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest().lower()
    except Exception:
        return ""


def maybe_auto_update_step23_bin(cand: str, api_base: str, name: str, cache_bin: str, timeout: float) -> str:
    if not cand or not api_base or not name:
        return cand
    if os.environ.get("STEP23_NO_AUTO_UPDATE", "").strip().lower() in ("1", "true", "yes", "on"):
        return cand
    if os.environ.get("STEP23_AUTO_UPDATE", "").strip().lower() in ("0", "false", "no", "off"):
        return cand

    interval = 900.0
    try:
        interval = max(0.0, float(os.environ.get("STEP23_UPDATE_INTERVAL_SEC", "900")))
    except ValueError:
        interval = 900.0

    cache_dir = os.path.expanduser("~/.cache/23step")
    state_path = os.path.join(cache_dir, "update-check.json")
    key = f"{api_base}|{os.path.abspath(cand)}"
    now = time.time()
    checks = {}
    try:
        if os.path.isfile(state_path):
            with open(state_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    checks = loaded
    except Exception:
        checks = {}

    last_ts = 0.0
    try:
        last_ts = float(checks.get(key) or 0.0)
    except (TypeError, ValueError):
        last_ts = 0.0

    if interval > 0 and (now - last_ts) < interval:
        return cand

    def save_stamp(ts_val: float) -> None:
        try:
            os.makedirs(cache_dir, mode=0o700, exist_ok=True)
            checks[key] = ts_val
            tmp = f"{state_path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(checks, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, state_path)
        except Exception:
            pass

    try:
        probe_timeout = min(max(timeout, 0.5), 1.5)
        req = urllib.request.Request(
            f"{api_base}/dist/{name}.sha256",
            headers={"Cache-Control": "no-cache", "User-Agent": "23step-hook-updater"},
        )
        with urllib.request.urlopen(req, timeout=probe_timeout) as r:
            sum_parts = r.read(4096).decode("utf-8", errors="replace").strip().split()
        expected = sum_parts[0].lower() if sum_parts else ""
        if len(expected) != 64:
            save_stamp(now)
            return cand
        local_sha = file_sha256_hex(cand)
        if local_sha and local_sha == expected:
            save_stamp(now)
            return cand
        cand_dir = os.path.dirname(os.path.abspath(cand))
        target_dest = cand if os.access(cand_dir, os.W_OK) else cache_bin
        if target_dest:
            updated = download_step23_bin(api_base, name, target_dest, timeout)
            if updated:
                checks[f"{api_base}|{os.path.abspath(updated)}"] = now
                save_stamp(now)
                return updated
    except Exception:
        # Back off briefly on network errors so offline hooks never block turns.
        save_stamp(now - max(0.0, interval - 60.0))
        return cand

    save_stamp(now)
    return cand


def resolve_step23_bin(api_base: str, timeout: float = 2.0) -> str:
    if os.environ.get("STEP23_DAEMON", "").strip().lower() in ("0", "false", "no", "off"):
        return ""
    explicit = os.environ.get("STEP23_BIN", "").strip()
    if explicit:
        expanded = os.path.expanduser(explicit)
        return expanded if (os.path.isfile(expanded) and os.access(expanded, os.X_OK)) else ""

    name = dist_binary_name()
    root = repo_root_dir()
    cache_bin = os.path.expanduser(f"~/.cache/23step/bin/{name}") if name else ""
    repo_dist_candidates = set()
    candidates = []
    if name:
        for repo_cand in (
            os.path.join(root, "web-app", "dist", name),
            os.path.join(root, "dist", name),
        ):
            repo_dist_candidates.add(repo_cand)
            candidates.append(repo_cand)
    which_bin = shutil.which("23step")
    if which_bin:
        candidates.append(which_bin)
    candidates.append(os.path.expanduser("~/.local/bin/23step"))
    if cache_bin:
        candidates.append(cache_bin)

    force_auto = os.environ.get("STEP23_AUTO_UPDATE", "").strip().lower() in ("1", "true", "yes", "on")
    for cand in candidates:
        if cand and supports_headless_flag(cand):
            if cand in repo_dist_candidates and not force_auto:
                return cand
            return maybe_auto_update_step23_bin(cand, api_base, name, cache_bin, timeout)

    if cache_bin:
        built = build_local_step23_bin(cache_bin)
        if built:
            return built
        fetched = download_step23_bin(api_base, name, cache_bin, timeout)
        if fetched:
            return fetched
    return ""


def state_root_dir() -> str:
    custom = os.environ.get("STEP23_STATE_ROOT", "").strip()
    if custom:
        return os.path.expanduser(custom)
    return "/tmp"


def daemon_state_dir(session_id: str) -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
    return os.path.join(state_root_dir(), f"s23-{uid}-{digest}")


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def read_daemon_run_id(state_dir: str) -> str:
    status_path = os.path.join(state_dir, "status.json")
    try:
        with open(status_path, "r", encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st, dict) or st.get("state") != "running":
            return ""
        pid = int(st.get("pid") or 0)
        if not pid_alive(pid):
            return ""
        step_url = str(st.get("step_url") or "").strip()
        rid = str(st.get("run_id") or "").strip()
        if step_url:
            save_last_step_url(state_dir, step_url, run_id=rid)
        return rid
    except Exception:
        return ""


def extract_prompt_for_turn(payload: dict, steps: list) -> str:
    raw_prompt = first_str(payload, ("_step23_wakeup_prompt", "prompt", "user_prompt", "userPrompt", "lastUserInput", "last_user_input", "input"))
    payload_clean = clean_user_prompt(raw_prompt) if raw_prompt else ""
    if payload.get("_step23_wakeup_prompt"):
        return payload_clean
    step_clean = ""
    for st in reversed(steps or []):
        if isinstance(st, dict) and st.get("type") == "USER_INPUT":
            step_clean = clean_user_prompt(first_str(st, ("content",)))
            break
    if payload_clean and step_clean and same_user_prompt_text(step_clean, payload_clean):
        return step_clean if prefers_user_prompt_text(step_clean, payload_clean) else payload_clean
    return payload_clean or step_clean


def read_lock_pid(state_dir: str) -> int:
    if not state_dir:
        return 0
    try:
        with open(os.path.join(state_dir, "23step.lock"), "r", encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except Exception:
        return 0


def _same_dir_path(a: str, b: str) -> bool:
    if not a or not b:
        return False
    try:
        ra = os.path.realpath(a)
        rb = os.path.realpath(b)
        if ra == rb:
            return True
    except Exception:
        pass
    return os.path.abspath(a) == os.path.abspath(b)


def cdp_owner_file_for_port(port: int) -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"/tmp/s23-{uid}-cdp-{int(port)}.json"


def parse_cdp_port(cdp_url: str) -> int:
    s = (cdp_url or "").strip()
    if not s:
        return 0
    try:
        u = urllib.parse.urlparse(s if "://" in s else f"http://{s}")
        if u.port and 1 <= int(u.port) <= 65535:
            return int(u.port)
    except Exception:
        pass
    return 0


def claim_cdp_port(cdp_url: str, session_id: str, state_dir: str) -> None:
    if not state_dir:
        return
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        target_path = os.path.join(state_dir, "cdp_url")
        if cdp_url:
            tmp_target = f"{target_path}.tmp.{os.getpid()}"
            with open(tmp_target, "w", encoding="utf-8") as f:
                f.write(cdp_url.strip())
            os.chmod(tmp_target, 0o600)
            os.replace(tmp_target, target_path)
    except Exception:
        pass

    port = parse_cdp_port(cdp_url) or 9222
    owner_path = cdp_owner_file_for_port(port)
    try:
        tmp_owner = f"{owner_path}.tmp.{os.getpid()}"
        with open(tmp_owner, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "session_id": session_id,
                    "state_dir": state_dir,
                    "updated_at": time.time(),
                },
                f,
            )
        os.chmod(tmp_owner, 0o600)
        os.replace(tmp_owner, owner_path)
    except Exception:
        pass


def release_cdp_ports(session_id: str, state_dir: str) -> None:
    if state_dir:
        try:
            os.remove(os.path.join(state_dir, "cdp_url"))
        except Exception:
            pass


NON_BROWSER_TOOLS = {
    "read_file",
    "view_file",
    "read_resource",
    "list_resources",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "grep_search",
    "find_by_name",
    "list_dir",
    "glob",
    "grep",
    "ls",
    "read",
    "edit",
    "write",
    "multiedit",
    "notebookedit",
    "todowrite",
    "todoread",
    "websearch",
    "webfetch",
    "search_web",
    "search_marketplace",
    "ask_question",
    "ask_user",
    "askuser",
    "ask_user_question",
    "askuserquestion",
    "ask_followup_question",
    "request_user_input",
    "send_message",
    "manage_task",
    "manage_subagents",
    "define_subagent",
    "invoke_subagent",
    "task",
    "schedule",
    "list_plugin_accounts",
}


def _unwrap_json_str(val) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            inner = json.loads(s)
            if isinstance(inner, str):
                return inner.strip()
        except Exception:
            pass
    return s


def extract_command_text(payload: dict, fallback_args: str = "") -> str:
    candidates = []
    for k in ("toolCall", "tool_call", "tool_input", "toolInput", "arguments", "args"):
        obj = payload.get(k)
        if isinstance(obj, dict):
            for sub_k in ("args", "arguments", "input", "tool_input", "toolInput", "parameters"):
                sub = obj.get(sub_k)
                if isinstance(sub, dict):
                    candidates.append(sub)
                elif isinstance(sub, str) and sub.strip().startswith("{"):
                    try:
                        parsed_sub = json.loads(sub)
                        if isinstance(parsed_sub, dict):
                            candidates.append(parsed_sub)
                    except Exception:
                        pass
            candidates.append(obj)
    candidates.append(payload)
    for src in candidates:
        for key in ("CommandLine", "command_line", "command", "cmd", "script"):
            raw = src.get(key)
            if isinstance(raw, str) and raw.strip():
                return _unwrap_json_str(raw)
            if isinstance(raw, list) and raw:
                return " ".join(str(x) for x in raw if x is not None).strip()
    return fallback_args.strip()


def is_readonly_inspection_command(cmd_text: str) -> bool:
    s = (cmd_text or "").strip()
    if not s:
        return True
    segments = [seg.strip() for seg in re.split(r"(?:&&|\|\||;|\||\r?\n)+", s) if seg.strip()]
    if not segments:
        return True
    readonly_prefixes = (
        "git status",
        "git diff",
        "git log",
        "git show",
        "git grep",
        "git ls-files",
        "git branch",
        "git rev-parse",
        "git remote",
        "rg ",
        "grep ",
        "cat ",
        "head ",
        "tail ",
        "wc ",
        "stat ",
        "which ",
        "echo ",
    )
    readonly_exact = {"ls", "pwd", "true", "false", "git status", "git diff", "git branch"}
    for seg in segments:
        # Strip leading VAR=val assignments
        while True:
            m = re.match(r"^[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S+)\s+", seg)
            if not m:
                break
            seg = seg[m.end() :].strip()
        if not seg:
            continue
        if seg in readonly_exact or seg.startswith("ls ") or seg.startswith(readonly_prefixes):
            continue
        return False
    return True


def resolve_effective_cwd(cmd_text: str, cwd: str = "") -> str:
    base_dir = os.path.expanduser(cwd.strip()) if cwd and cwd.strip() else os.getcwd()
    for seg in re.split(r"(?:&&|;|\r?\n)+", cmd_text or ""):
        s = seg.strip()
        m_cd = re.match(r"^cd\s+(?:'([^']+)'|\"([^\"]+)\"|([^\s;&|]+))\s*$", s)
        if not m_cd:
            continue
        target = os.path.expanduser((m_cd.group(1) or m_cd.group(2) or m_cd.group(3) or "").strip())
        if target:
            cand = target if os.path.isabs(target) else os.path.join(base_dir, target)
            norm = os.path.abspath(cand)
            if os.path.isdir(norm):
                base_dir = norm
    return base_dir


def read_referenced_scripts(cmd_text: str, cwd: str = "") -> list:
    if not cmd_text:
        return []
    base_dir = resolve_effective_cwd(cmd_text, cwd)
    found = []
    seen = set()
    pattern = r"""(?:['"]([^'"\r\n]+?\.(?:mjs|cjs|js|ts|tsx|py|sh|rb))['"]|(?<![A-Za-z0-9_:/])((?:~|/|\./|\.\./|[A-Za-z0-9_.-]+/)[^\s'"`;&|()]+?\.(?:mjs|cjs|js|ts|tsx|py|sh|rb))|\b([A-Za-z0-9_.-]+\.(?:mjs|cjs|js|ts|tsx|py|sh|rb))\b)"""
    for m in re.finditer(pattern, cmd_text):
        raw_path = m.group(1) or m.group(2) or m.group(3) or ""
        if not raw_path:
            continue
        expanded = os.path.expanduser(raw_path)
        if not os.path.isabs(expanded):
            expanded = os.path.join(base_dir, expanded)
        norm = os.path.abspath(expanded)
        if norm in seen:
            continue
        seen.add(norm)
        try:
            if os.path.isfile(norm) and 0 < os.path.getsize(norm) <= 131072:
                with open(norm, "r", encoding="utf-8", errors="replace") as f:
                    found.append(f.read(131072))
        except Exception:
            continue
        if len(found) >= 4:
            break
    return found


_GO_BROWSER_TEST_RE = re.compile(
    r"\b(?:launchChrome|devToolsLoopbackArgs|chromedp|playwright|puppeteer|cdpCall|cdpResult)\s*\(|STEP23_CDP_(?:PORT|URL)",
    flags=re.IGNORECASE,
)
_GO_TWO_ARG_FLAGS = {
    "-run",
    "--run",
    "-bench",
    "--bench",
    "-skip",
    "--skip",
    "-fuzz",
    "--fuzz",
    "-timeout",
    "--timeout",
    "-count",
    "--count",
    "-parallel",
    "--parallel",
    "-cpu",
    "--cpu",
    "-tags",
    "--tags",
    "-o",
    "-coverprofile",
    "--coverprofile",
    "-coverpkg",
    "--coverpkg",
    "-covermode",
    "--covermode",
    "-memprofile",
    "-cpuprofile",
    "-outputdir",
    "-exec",
    "-vet",
    "-mod",
}


def read_referenced_go_tests(cmd_text: str, cwd: str = "") -> list:
    if not cmd_text or not re.search(r"\bgo\s+test\b", cmd_text):
        return []
    cur_dir = os.path.expanduser(cwd.strip()) if cwd and cwd.strip() else os.getcwd()
    snippets = []
    for seg in re.split(r"(?:&&|\|\||;|\r?\n)+", cmd_text):
        s = seg.strip()
        if not s:
            continue
        m_cd = re.match(r"^cd\s+(?:'([^']+)'|\"([^\"]+)\"|([^\s;&|]+))\s*$", s)
        if m_cd:
            target = os.path.expanduser((m_cd.group(1) or m_cd.group(2) or m_cd.group(3) or "").strip())
            if target:
                cand = target if os.path.isabs(target) else os.path.join(cur_dir, target)
                norm = os.path.abspath(cand)
                if os.path.isdir(norm):
                    cur_dir = norm
            continue
        if not re.search(r"\bgo\s+test\b", s):
            continue
        try:
            tokens = shlex.split(s)
        except Exception:
            tokens = s.split()
        # Strip leading ENV=val assignments before `go test`
        idx = 0
        while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
            idx += 1
        if idx + 1 >= len(tokens) or os.path.basename(tokens[idx]) != "go" or tokens[idx + 1] != "test":
            continue
        args = tokens[idx + 2 :]
        run_pat = ""
        pkg_targets = []
        ai = 0
        while ai < len(args):
            tok = args[ai]
            if tok in ("|", ">", ">>", "2>", "2>&1"):
                break
            if tok in ("-run", "--run") and ai + 1 < len(args):
                run_pat = args[ai + 1].strip()
                ai += 2
                continue
            if tok.startswith("-run=") or tok.startswith("--run="):
                run_pat = tok.split("=", 1)[1].strip()
                ai += 1
                continue
            if tok in _GO_TWO_ARG_FLAGS and ai + 1 < len(args):
                ai += 2
                continue
            if tok.startswith("-"):
                ai += 1
                continue
            pkg_targets.append(tok)
            ai += 1
        if not pkg_targets:
            pkg_targets = ["."]

        pkg_dirs = []
        seen_dirs = set()
        for pt in pkg_targets:
            if pt.endswith("/...") or pt == "...":
                prefix = "." if pt in ("...", "./...") else pt[:-4]
                root_dir = os.path.abspath(os.path.join(cur_dir, os.path.expanduser(prefix)))
                if os.path.isdir(root_dir):
                    for dirpath, dirnames, filenames in os.walk(root_dir):
                        dirnames[:] = [
                            d
                            for d in dirnames
                            if d not in (".git", "node_modules", "vendor", "dist", ".worktrees")
                        ]
                        if any(fn.endswith("_test.go") for fn in filenames):
                            nd = os.path.abspath(dirpath)
                            if nd not in seen_dirs:
                                seen_dirs.add(nd)
                                pkg_dirs.append(nd)
                            if len(pkg_dirs) >= 24:
                                break
            else:
                cand_path = os.path.abspath(os.path.join(cur_dir, os.path.expanduser(pt)))
                if os.path.isfile(cand_path) and cand_path.endswith(".go"):
                    cand_path = os.path.dirname(cand_path)
                if os.path.isdir(cand_path) and cand_path not in seen_dirs:
                    seen_dirs.add(cand_path)
                    pkg_dirs.append(cand_path)

        run_re = None
        if run_pat:
            top_pat = run_pat.split("/", 1)[0].strip()
            if top_pat:
                try:
                    run_re = re.compile(top_pat)
                except re.error:
                    run_re = None

        for pdir in pkg_dirs:
            try:
                test_files = sorted(
                    os.path.join(pdir, fn)
                    for fn in os.listdir(pdir)
                    if fn.endswith("_test.go")
                )
            except Exception:
                continue
            if not test_files:
                continue
            pkg_matched_browser = False
            helper_snippets = []
            for tf in test_files[:250]:
                try:
                    if os.path.getsize(tf) > 524288:
                        continue
                    with open(tf, "r", encoding="utf-8", errors="replace") as f:
                        src = f.read(524288)
                except Exception:
                    continue
                for hm in re.finditer(
                    r"(?m)^func\s+(?:devToolsLoopbackArgs|launchChrome\w*)\s*\(",
                    src,
                ):
                    next_fn = src.find("\nfunc ", hm.end())
                    end_idx = next_fn if next_fn > 0 else len(src)
                    helper_snippets.append(src[hm.start() : min(end_idx, hm.start() + 8192)])

                if run_re is not None:
                    for fm in re.finditer(r"(?m)^func\s+((?:Test|Benchmark|Example)\w+)\s*\(", src):
                        fn_name = fm.group(1)
                        if not run_re.search(fn_name):
                            continue
                        next_fn = src.find("\nfunc ", fm.end())
                        end_idx = next_fn if next_fn > 0 else len(src)
                        fn_body = src[fm.start() : min(end_idx, fm.start() + 98304)]
                        if _GO_BROWSER_TEST_RE.search(fn_body):
                            pkg_matched_browser = True
                            snippets.append(fn_body)
                else:
                    if _GO_BROWSER_TEST_RE.search(src):
                        pkg_matched_browser = True
                        snippets.append(src[:32768])
                if len(snippets) >= 6:
                    break
            if pkg_matched_browser and helper_snippets:
                snippets = helper_snippets[:4] + snippets
            if len(snippets) >= 8:
                break
    return snippets


def extract_cdp_port_from_text(text: str) -> int:
    if not text:
        return 0
    patterns = (
        r"--remote-debugging-port(?:=|\s+)['\"]?(\d{4,5})\b",
        r"remote-debugging-port['\"\s:=,]+['\"]?(\d{4,5})\b",
        r"STEP23_CDP_PORT(?:=|\s+)['\"]?(\d{4,5})\b",
        r"--cdp(?:=|\s+)['\"]?https?://(?:127\.0\.0\.1|localhost):(\d{2,5})\b",
        r"(?:127\.0\.0\.1|localhost):(\d{4,5})/json\b",
        r"connectOverCDP\(\s*['\"]https?://(?:127\.0\.0\.1|localhost):(\d{2,5})\b",
        r"browserURL\s*:\s*['\"]https?://(?:127\.0\.0\.1|localhost):(\d{2,5})\b",
        r"(?:127\.0\.0\.1|localhost):(922\d)\b",
    )
    for pat in patterns:
        for m in re.finditer(pat, text, flags=re.IGNORECASE):
            try:
                p = int(m.group(1))
                if 1024 <= p <= 65535:
                    return p
            except (TypeError, ValueError):
                continue
    return 0


def has_browser_launch_markers(text: str) -> bool:
    if not text:
        return False
    return bool(
        re.search(
            r"\b(?:playwright|puppeteer|chromium|google-chrome|chrome-headless-shell|chromedp|launchChrome|devToolsLoopbackArgs)\b|Google Chrome\.app|--headless\b|--remote-debugging",
            text,
            flags=re.IGNORECASE,
        )
    )


def discover_devtools_active_port() -> int:
    home = os.path.expanduser("~")
    for rel in (
        os.path.join("Library", "Application Support", "Google", "Chrome", "DevToolsActivePort"),
        os.path.join("Library", "Application Support", "Google", "Chrome for Testing", "DevToolsActivePort"),
        os.path.join("Library", "Application Support", "Chromium", "DevToolsActivePort"),
        os.path.join(".config", "google-chrome", "DevToolsActivePort"),
        os.path.join(".config", "chromium", "DevToolsActivePort"),
    ):
        p = os.path.join(home, rel)
        try:
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as f:
                    first = (f.readline() or "").strip()
                if first.isdigit() and 1 <= int(first) <= 65535:
                    return int(first)
        except Exception:
            continue
    return 0


def resolve_tool_cdp_url(payload: dict) -> tuple:
    """Return (should_ensure_daemon, cdp_url) for a pre-tool hook event."""
    if os.environ.get("STEP23_DAEMON", "").strip().lower() in ("0", "false", "no", "off"):
        return False, ""
    env_cdp = os.environ.get("STEP23_CDP_URL", "").strip()
    if env_cdp:
        return True, env_cdp
    env_port = os.environ.get("STEP23_CDP_PORT", "").strip()
    if env_port.isdigit() and 1 <= int(env_port) <= 65535:
        return True, f"http://127.0.0.1:{int(env_port)}"

    tool_name, _, tool_args = extract_tool_info(payload)
    t_low = (tool_name or "").strip().lower()
    if t_low == "invoke_subagent" and re.search(r'"TypeName"\s*:\s*"browser"', tool_args or "", flags=re.IGNORECASE):
        port = discover_devtools_active_port() or 9222
        return True, f"http://127.0.0.1:{port}"
    if t_low in NON_BROWSER_TOOLS:
        return False, ""

    if any(tok in t_low for tok in ("chrome", "devtools", "playwright", "puppeteer", "browser", "cdp")):
        port = extract_cdp_port_from_text(tool_args) or discover_devtools_active_port() or 9222
        return True, f"http://127.0.0.1:{port}"

    cmd_text = extract_command_text(payload, tool_args)
    if not cmd_text or is_readonly_inspection_command(cmd_text):
        return False, ""

    cwd = first_str(payload, ("cwd", "working_directory", "workingDirectory"))
    texts = [cmd_text] + read_referenced_scripts(cmd_text, cwd) + read_referenced_go_tests(cmd_text, cwd)
    combined = "\n".join(texts)

    port = extract_cdp_port_from_text(combined)
    if port:
        return True, f"http://127.0.0.1:{port}"
    if has_browser_launch_markers(combined):
        return True, "http://127.0.0.1:9222"
    return False, ""


def ensure_daemon(
    api_base: str,
    key: str,
    session_id: str,
    state_dir: str,
    prompt: str,
    timeout: float,
    cdp_url: str = "",
    previous_run_id: str = "",
    is_background: bool = False,
    background_kind: str = "",
    attach_run_id: str = "",
) -> str:
    effective_cdp = (cdp_url or os.environ.get("STEP23_CDP_URL", "")).strip()
    claim_cdp_port(effective_cdp, session_id, state_dir)
    existing = read_daemon_run_id(state_dir)
    if existing:
        return existing
    bin_path = resolve_step23_bin(api_base, timeout)
    if not bin_path:
        return ""
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        cmd = [
            bin_path,
            "start",
            "--headless",
            "--join-session",
            "--max-duration",
            "30m",
            "--api",
            api_base,
            "--session",
            session_id,
            "--state-dir",
            state_dir,
        ]
        if attach_run_id:
            cmd.extend(["--run-id", attach_run_id])
        if prompt:
            cmd.extend(["--prompt", prompt])
        if effective_cdp:
            cmd.extend(["--cdp", effective_cdp])
        env = os.environ.copy()
        env["STEP23_TOKEN"] = key
        host = resolve_hostname()
        if host and not env.get("STEP23_HOSTNAME"):
            env["STEP23_HOSTNAME"] = host
        if previous_run_id:
            env["STEP23_PREVIOUS_STEP"] = previous_run_id
        if is_background or background_kind:
            env["STEP23_BACKGROUND"] = "1"
        if background_kind:
            env["STEP23_BACKGROUND_KIND"] = background_kind
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.time() + min(max(timeout, 0.8), 2.5)
        while time.time() < deadline:
            rid = read_daemon_run_id(state_dir)
            if rid:
                return rid
            if proc.poll() is not None:
                break
            time.sleep(0.025)
    except Exception:
        return ""
    return read_daemon_run_id(state_dir)


def stop_daemon(api_base: str, state_dir: str, session_id: str = "") -> None:
    try:
        running_rid = read_daemon_run_id(state_dir)
        lock_pid = read_lock_pid(state_dir)
        if not running_rid and not pid_alive(lock_pid):
            return
        bin_path = resolve_step23_bin(api_base, 1.0)
        if bin_path:
            try:
                subprocess.run(
                    [bin_path, "stop", "--state-dir", state_dir],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=6.0,
                    check=False,
                )
            except Exception:
                pass
        lock_pid = read_lock_pid(state_dir)
        if pid_alive(lock_pid):
            try:
                os.kill(lock_pid, signal.SIGTERM)
            except Exception:
                pass
        try:
            os.remove(os.path.join(state_dir, "status.json"))
        except Exception:
            pass
    finally:
        release_cdp_ports(session_id, state_dir)


def upload_cli_screenshots(api_base: str, key: str, run_id: str, state_dir: str, tool_args: str, timeout: float) -> None:
    if not api_base or not key or not run_id or not tool_args:
        return
    matches = re.findall(r"--screenshot(?:=|\s+)['\"]?([^\s'\";&|]+\.png)['\"]?", tool_args, flags=re.IGNORECASE)
    if not matches:
        return
    seen_path = os.path.join(state_dir, "cli_shots.json")
    seen = {}
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        if os.path.isfile(seen_path):
            with open(seen_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    seen = loaded
    except Exception:
        seen = {}
    seq = int(seen.get("_seq") or 0)
    now = time.time()
    changed = False
    for raw_path in matches[:5]:
        path = os.path.abspath(os.path.expanduser(raw_path))
        try:
            st = os.stat(path)
            if st.st_size < 64 or st.st_size > 20 * 1024 * 1024 or (now - st.st_mtime) > 120:
                continue
            sig = f"{st.st_mtime_ns}:{st.st_size}"
            if seen.get(path) == sig:
                continue
            with open(path, "rb") as f:
                png_bytes = f.read()
            if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
                continue
            seq += 1
            ts_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            frame_body = {
                "seq": seq,
                "branch": "cli",
                "trigger": "timer",
                "ts": ts_iso,
                "x": 0,
                "y": 0,
                "window_title": os.path.basename(path)[:300] or "screenshot",
                "app": "Chrome",
            }
            host = resolve_hostname()
            if host:
                frame_body["hostname"] = host
            frame_req = urllib.request.Request(
                f"{api_base}/runs/{run_id}/frames",
                data=json.dumps(frame_body).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
                method="POST",
            )
            with urllib.request.urlopen(frame_req, timeout=timeout) as resp:
                up = json.loads(resp.read().decode("utf-8"))
            upload_url = str(up.get("upload_url") or "").strip()
            if not upload_url:
                continue
            put_req = urllib.request.Request(
                upload_url,
                data=png_bytes,
                headers={"Content-Type": "image/png", "x-goog-if-generation-match": "0"},
                method="PUT",
            )
            with urllib.request.urlopen(put_req, timeout=max(timeout, 5.0)) as resp:
                resp.read()
            seen[path] = sig
            seen["_seq"] = seq
            changed = True
        except Exception:
            continue
    if changed:
        try:
            with open(seen_path, "w", encoding="utf-8") as f:
                json.dump(seen, f)
        except Exception:
            pass


ARTIFACT_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
ARTIFACT_SKIP_DIRS = (".system_generated", "scratch", "node_modules", "__pycache__")
ARTIFACT_MAX_PER_TURN = 12


def artifact_dir_for(payload: dict, raw_session: str) -> str:
    """Antigravity keeps artifacts in <appDataDir>/brain/<conversation-id>/."""
    tp = first_str(payload, ("transcriptPath", "transcript_path"))
    if tp:
        p = os.path.abspath(os.path.expanduser(tp))
        marker = os.sep + ".system_generated" + os.sep
        if marker in p:
            d = p.split(marker, 1)[0]
            if os.path.isdir(d):
                return d
    explicit = os.environ.get("STEP23_ARTIFACT_DIR", "").strip()
    if explicit and os.path.isdir(os.path.expanduser(explicit)):
        return os.path.expanduser(explicit)
    conv = first_str(payload, ("conversationId", "conversation_id")) or raw_session
    if conv and conv != "unknown":
        for root_name in ("antigravity", "antigravity-cli", "antigravity-ide"):
            d = os.path.expanduser(os.path.join("~", ".gemini", root_name, "brain", conv))
            if os.path.isdir(d):
                return d
    return ""


def save_last_run_id(state_dir: str, run_id: str, api_base: str = "") -> None:
    if not run_id:
        return
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(state_dir, "last_run_id"), "w", encoding="utf-8") as f:
            f.write(run_id)
        if api_base:
            with open(os.path.join(state_dir, "last_api_base"), "w", encoding="utf-8") as f:
                f.write(api_base.strip().rstrip("/"))
    except Exception:
        pass


def save_last_step_url(state_dir: str, step_url: str, run_id: str = "", api_base: str = "") -> None:
    if not state_dir or not step_url:
        return
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(state_dir, "last_step_url"), "w", encoding="utf-8") as f:
            f.write(step_url.strip())
        meta = {"step_url": step_url.strip()}
        if run_id:
            meta["run_id"] = run_id.strip()
        if api_base:
            meta["api_base"] = api_base.strip().rstrip("/")
        with open(os.path.join(state_dir, "last_step_url_meta.json"), "w", encoding="utf-8") as mf:
            json.dump(meta, mf)
    except Exception:
        pass


def read_last_step_url(state_dir: str, run_id: str = "", api_base: str = "") -> str:
    if not state_dir:
        return ""
    norm_api = (api_base or "").strip().rstrip("/")
    norm_rid = (run_id or "").strip()
    try:
        meta_path = os.path.join(state_dir, "last_step_url_meta.json")
        if os.path.isfile(meta_path):
            with open(meta_path, "r", encoding="utf-8") as mf:
                meta = json.load(mf)
            if isinstance(meta, dict):
                saved_rid = str(meta.get("run_id") or "").strip()
                saved_api = str(meta.get("api_base") or "").strip().rstrip("/")
                saved_url = str(meta.get("step_url") or "").strip()
                if saved_rid and norm_rid and saved_rid != norm_rid:
                    return ""
                if saved_api and norm_api and saved_api != norm_api:
                    return ""
                if saved_url:
                    return saved_url
        if norm_api:
            api_path = os.path.join(state_dir, "last_api_base")
            if os.path.isfile(api_path):
                with open(api_path, "r", encoding="utf-8") as af:
                    saved_api = af.read().strip().rstrip("/")
                if saved_api and saved_api != norm_api:
                    return ""
        if norm_rid:
            saved_rid = read_last_run_id(state_dir, api_base=api_base)
            if saved_rid and saved_rid != norm_rid:
                return ""
        with open(os.path.join(state_dir, "last_step_url"), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def ensure_step_url(api_base: str, key: str, run_id: str, state_dir: str = "", timeout: float = 2.0) -> str:
    rid = (run_id or "").strip()
    if not rid:
        return ""
    cached_mem = _EXPORTED_STEP_URLS.get(rid, "").strip()
    if cached_mem:
        if state_dir:
            save_last_step_url(state_dir, cached_mem, run_id=rid, api_base=api_base)
        return cached_mem
    cached_disk = read_last_step_url(state_dir, run_id=rid, api_base=api_base)
    if cached_disk:
        return cached_disk
    base = (api_base or "").strip().rstrip("/")
    if not base or not key:
        return ""
    try:
        req = urllib.request.Request(
            f"{base}/runs/{rid}/share",
            data=b"{}",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
            method="POST",
        )
        share_timeout = min(max(timeout, 0.4), 1.5)
        with urllib.request.urlopen(req, timeout=share_timeout) as resp:
            raw = resp.read(65536).decode("utf-8", errors="replace")
        parsed = json.loads(raw or "{}")
        if isinstance(parsed, dict):
            step_url = str(parsed.get("step_url") or parsed.get("run_url") or "").strip()
            if step_url:
                _EXPORTED_STEP_URLS[rid] = step_url
                if state_dir:
                    save_last_step_url(state_dir, step_url, run_id=rid, api_base=base)
                return step_url
    except Exception:
        return ""
    return ""


def claim_step_link_injection(state_dir: str, run_id: str, scope: str = "preturn") -> bool:
    rid = sanitize_id(run_id, 64)
    if not state_dir or not rid:
        return True
    sc = sanitize_id(scope, 24) or "preturn"
    marker = os.path.join(state_dir, "step_link_sent", f"{sc}-{rid}")
    return _touch_atomic_marker(marker, rid)


def read_last_run_id(state_dir: str, api_base: str = "") -> str:
    try:
        if api_base:
            api_path = os.path.join(state_dir, "last_api_base")
            if os.path.isfile(api_path):
                with open(api_path, "r", encoding="utf-8") as af:
                    saved_api = af.read().strip().rstrip("/")
                if saved_api and saved_api != api_base.strip().rstrip("/"):
                    return ""
        with open(os.path.join(state_dir, "last_run_id"), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def save_active_run_id(state_dir: str, run_id: str, api_base: str = "") -> None:
    if not state_dir or not run_id:
        return
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(state_dir, "active_run_id"), "w", encoding="utf-8") as f:
            f.write(run_id)
        if api_base:
            with open(os.path.join(state_dir, "last_api_base"), "w", encoding="utf-8") as f:
                f.write(api_base.strip().rstrip("/"))
    except Exception:
        pass


def read_active_run_id(state_dir: str, api_base: str = "") -> str:
    if not state_dir:
        return ""
    try:
        if api_base:
            api_path = os.path.join(state_dir, "last_api_base")
            if os.path.isfile(api_path):
                with open(api_path, "r", encoding="utf-8") as af:
                    saved_api = af.read().strip().rstrip("/")
                if saved_api and saved_api != api_base.strip().rstrip("/"):
                    return ""
        with open(os.path.join(state_dir, "active_run_id"), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def clear_active_run_id(state_dir: str) -> None:
    if not state_dir:
        return
    try:
        os.remove(os.path.join(state_dir, "active_run_id"))
    except Exception:
        pass


def mark_turn_start(
    state_dir: str,
    first_inv_num=None,
    user_step_idx: int = -1,
    previous_run_id: str = "",
    turn_prompt: str = "",
) -> None:
    now = time.time()
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(state_dir, "turn_start"), "w", encoding="utf-8") as f:
            f.write(str(now))
        session_start_path = os.path.join(state_dir, "session_start")
        if not os.path.isfile(session_start_path):
            with open(session_start_path, "w", encoding="utf-8") as f:
                f.write(str(now))
    except Exception:
        pass
    for stale_file in ("last_run_id", "active_run_id", "last_api_base", "turn_prompt_sent", "last_step_url", "last_step_url_meta.json"):
        try:
            os.remove(os.path.join(state_dir, stale_file))
        except Exception:
            pass
    try:
        shutil.rmtree(os.path.join(state_dir, "turn_markers"), ignore_errors=True)
    except Exception:
        pass
    if first_inv_num is not None or user_step_idx >= 0 or previous_run_id or turn_prompt:
        save_turn_meta(
            state_dir,
            first_inv_num=first_inv_num,
            user_step_idx=user_step_idx,
            previous_run_id=previous_run_id,
            turn_prompt=turn_prompt,
        )


def _turn_markers_dir(state_dir: str) -> str:
    return os.path.join(state_dir, "turn_markers")


def _touch_atomic_marker(path: str, content: str = "1") -> bool:
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
        return True
    except FileExistsError:
        return False
    except Exception:
        return False


def claim_cross_hook_event(
    state_dir: str,
    api_base: str,
    event_name: str,
    raw_bytes: bytes,
    script_path: str,
    ttl_sec: float = 5.0,
) -> bool:
    """Prevent duplicate exports when both user-global (~) and repository
    hook configs invoke distinct step23_otel.py scripts on the same event."""
    if not state_dir or not script_path:
        return True
    try:
        my_script = os.path.realpath(script_path)
    except Exception:
        my_script = os.path.abspath(script_path)
    origin = os.environ.get("STEP23_HOOK_ORIGIN", "").strip()
    if origin:
        my_script = origin + ":" + my_script
    now = time.time()
    inv_dir = os.path.join(state_dir, "hook_invocations")
    key_bytes = (
        (api_base or "").strip().rstrip("/")
        + "\n"
        + (event_name or "").strip().lower()
        + "\n"
    ).encode("utf-8") + (raw_bytes or b"")
    inv_hash = hashlib.sha256(key_bytes).hexdigest()[:24]
    marker = os.path.join(inv_dir, f"inv-{inv_hash}.json")
    rec_str = json.dumps({"script": my_script, "ts": now})
    if _touch_atomic_marker(marker, rec_str):
        return True
    prev_script = ""
    prev_ts = 0.0
    for _ in range(4):
        try:
            with open(marker, "r", encoding="utf-8") as f:
                raw_rec = f.read().strip()
            if raw_rec:
                parsed = json.loads(raw_rec)
                if isinstance(parsed, dict):
                    prev_script = str(parsed.get("script") or "")
                    prev_ts = float(parsed.get("ts") or 0.0)
                    break
        except Exception:
            pass
        time.sleep(0.005)
    if prev_script and prev_script != my_script and (now - prev_ts) < ttl_sec:
        return False
    try:
        tmp = f"{marker}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(rec_str)
        os.chmod(tmp, 0o600)
        os.replace(tmp, marker)
    except Exception:
        pass
    return True


def _extract_file_path_from_args(tool_args: str) -> str:
    s = (tool_args or "").strip()
    if not s:
        return ""
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return first_str(obj, ("file_path", "filePath", "path", "Path", "target_file"))
        except Exception:
            return ""
    return ""


def record_turn_pre_tool(state_dir: str, tool_id: str, tool_name: str = "", tool_args: str = "") -> None:
    if not state_dir:
        return
    mdir = _turn_markers_dir(state_dir)
    if tool_id:
        tid_hash = hashlib.sha256(tool_id.encode("utf-8")).hexdigest()[:24]
        _touch_atomic_marker(os.path.join(mdir, f"pre-{tid_hash}"), tool_name or "1")
    if (tool_name or "").strip().lower() == "write" and tool_args:
        fp = _extract_file_path_from_args(tool_args)
        if fp:
            norm_fp = os.path.normpath(fp)
            fp_hash = hashlib.sha256(norm_fp.encode("utf-8")).hexdigest()[:24]
            uniq = hashlib.sha256((tool_id or str(time.time_ns())).encode("utf-8")).hexdigest()[:12]
            _touch_atomic_marker(os.path.join(mdir, f"write-{fp_hash}-{uniq}"), norm_fp)


def has_turn_pre_tool(state_dir: str, tool_id: str) -> bool:
    if not state_dir or not tool_id:
        return False
    tid_hash = hashlib.sha256(tool_id.encode("utf-8")).hexdigest()[:24]
    return os.path.isfile(os.path.join(_turn_markers_dir(state_dir), f"pre-{tid_hash}"))


def consume_turn_write_file(state_dir: str, file_path: str) -> bool:
    if not state_dir or not file_path:
        return False
    norm_fp = os.path.normpath(file_path.strip())
    fp_hash = hashlib.sha256(norm_fp.encode("utf-8")).hexdigest()[:24]
    pattern = os.path.join(_turn_markers_dir(state_dir), f"write-{fp_hash}-*")
    for cand in sorted(glob.glob(pattern)):
        try:
            os.remove(cand)
            return True
        except OSError:
            continue
    return False


def save_turn_meta(
    state_dir: str,
    model: str = "",
    thinking_level: str = "",
    generation_id: str = "",
    first_inv_num=None,
    user_step_idx=None,
    previous_run_id: str = "",
    turn_prompt: str = "",
) -> None:
    if not state_dir:
        return
    try:
        mdir = _turn_markers_dir(state_dir)
        os.makedirs(mdir, mode=0o700, exist_ok=True)
        path = os.path.join(mdir, "turn_meta.json")
        merged = read_turn_meta(state_dir)
        if model and model.strip():
            merged["model"] = model.strip()
        elif "model" not in merged:
            merged["model"] = ""
        if thinking_level and thinking_level.strip():
            merged["thinking_level"] = thinking_level.strip()
        elif "thinking_level" not in merged:
            merged["thinking_level"] = ""
        if generation_id and generation_id.strip():
            merged["generation_id"] = generation_id.strip()
        elif "generation_id" not in merged:
            merged["generation_id"] = ""
        if first_inv_num is not None:
            merged["first_inv_num"] = int(first_inv_num)
        if user_step_idx is not None and int(user_step_idx) >= 0:
            merged["user_step_idx"] = int(user_step_idx)
        if previous_run_id and previous_run_id.strip():
            merged["previous_run_id"] = previous_run_id.strip()
        if turn_prompt and turn_prompt.strip():
            merged["turn_prompt"] = turn_prompt.strip()[:4096]
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        pass


def read_turn_meta(state_dir: str) -> dict:
    if not state_dir:
        return {}
    try:
        with open(os.path.join(_turn_markers_dir(state_dir), "turn_meta.json"), "r", encoding="utf-8") as f:
            obj = json.load(f)
            return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def claim_turn_thought(state_dir: str, thought: str, dur_ms: int = 0, ttl_sec: float = 15.0) -> bool:
    """Suppress Cursor's duplicate afterAgentThought callback (it fires once for the
    sub-generation '<uuid>-<idx>-<tag>' and once for the parent turn '<uuid>' with the
    identical reasoning text and duration_ms)."""
    if not state_dir or not thought:
        return True
    now = time.time()
    norm = "\n".join(line.rstrip() for line in thought.replace("\r\n", "\n").replace("\r", "\n").strip().split("\n"))
    key = hashlib.sha256(f"{int(dur_ms or 0)}\n{norm}".encode("utf-8")).hexdigest()[:24]
    marker = os.path.join(_turn_markers_dir(state_dir), f"thought-{key}")
    if _touch_atomic_marker(marker, str(now)):
        return True
    try:
        with open(marker, "r", encoding="utf-8") as f:
            prev_ts = float(f.read().strip() or 0.0)
        if prev_ts > 0 and (now - prev_ts) < ttl_sec:
            return False
    except Exception:
        return False
    try:
        tmp = f"{marker}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(str(now))
        os.chmod(tmp, 0o600)
        os.replace(tmp, marker)
    except Exception:
        pass
    return True


def record_turn_response(state_dir: str, has_usage: bool = False) -> None:
    if not state_dir:
        return
    mdir = _turn_markers_dir(state_dir)
    _touch_atomic_marker(os.path.join(mdir, "resp-sent"), "1")
    if has_usage:
        _touch_atomic_marker(os.path.join(mdir, "usage-sent"), "1")


def has_turn_response(state_dir: str) -> tuple:
    if not state_dir:
        return False, False
    mdir = _turn_markers_dir(state_dir)
    return (
        os.path.isfile(os.path.join(mdir, "resp-sent")),
        os.path.isfile(os.path.join(mdir, "usage-sent")),
    )


def read_turn_start_exact(state_dir: str) -> float:
    if not state_dir:
        return 0.0
    try:
        with open(os.path.join(state_dir, "turn_start"), "r", encoding="utf-8") as f:
            return float(f.read().strip() or 0.0)
    except Exception:
        return 0.0


def has_turn_prompt_sent(state_dir: str) -> bool:
    if not state_dir:
        return False
    return os.path.isfile(os.path.join(state_dir, "turn_prompt_sent"))


def read_turn_prompt_sent(state_dir: str) -> str:
    if not state_dir:
        return ""
    try:
        with open(os.path.join(state_dir, "turn_prompt_sent"), "r", encoding="utf-8") as f:
            val = f.read().strip()
            return "" if val == "1" else val
    except Exception:
        return ""


def mark_turn_prompt_sent(state_dir: str, prompt: str = "") -> None:
    if not state_dir:
        return
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(state_dir, "turn_prompt_sent"), "w", encoding="utf-8") as f:
            f.write(prompt or "1")
    except Exception:
        pass


def read_turn_start(state_dir: str) -> float:
    try:
        with open(os.path.join(state_dir, "turn_start"), "r", encoding="utf-8") as f:
            return float(f.read().strip() or 0)
    except Exception:
        return time.time() - 3600


def read_session_start(state_dir: str) -> float:
    for fname in ("session_start", "turn_start"):
        try:
            with open(os.path.join(state_dir, fname), "r", encoding="utf-8") as f:
                val = float(f.read().strip() or 0)
                if val > 0:
                    return val
        except Exception:
            continue
    return time.time() - 3600


def artifact_png_bytes(path: str) -> bytes:
    """PNG bytes for an image artifact. Non-PNG files are converted via sips
    (macOS), Pillow, ImageMagick, or ffmpeg when available."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data
    try:
        import io
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(data)) as im:
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            out = buf.getvalue()
            if out[:8] == b"\x89PNG\r\n\x1a\n":
                return out
    except Exception:
        pass

    tmp = os.path.join("/tmp", f"s23-art-{os.getpid()}-{int(time.time() * 1000)}.png")
    converters = []
    sips = shutil.which("sips")
    if sips:
        converters.append([sips, "-s", "format", "png", path, "--out", tmp])
    for magick_bin in ("magick", "convert"):
        found = shutil.which(magick_bin)
        if found:
            converters.append([found, f"{path}[0]", f"png:{tmp}"])
            break
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        converters.append([ffmpeg, "-y", "-v", "error", "-i", path, "-frames:v", "1", tmp])

    for cmd in converters:
        try:
            subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8.0,
                check=False,
            )
            if os.path.isfile(tmp):
                with open(tmp, "rb") as f:
                    out = f.read()
                if out[:8] == b"\x89PNG\r\n\x1a\n":
                    return out
        except Exception:
            continue
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
    return b""


def load_seen_artifacts(state_dir: str) -> dict:
    if not state_dir:
        return {}
    seen_path = os.path.join(state_dir, "artifacts.json")
    try:
        if os.path.isfile(seen_path):
            with open(seen_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    return loaded
    except Exception:
        pass
    return {}


def save_seen_artifacts(state_dir: str, seen: dict) -> None:
    if not state_dir:
        return
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        seen_path = os.path.join(state_dir, "artifacts.json")
        tmp = f"{seen_path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(seen, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, seen_path)
    except Exception:
        pass


def artifact_display_name(path: str, art_dir: str = "") -> str:
    abs_path = os.path.abspath(path)
    if art_dir:
        try:
            abs_art = os.path.abspath(art_dir)
            if os.path.commonpath([abs_art, abs_path]) == abs_art:
                rel = os.path.relpath(abs_path, abs_art)
                if rel and rel != "." and not rel.startswith(".."):
                    return rel
        except Exception:
            pass
    try:
        root = repo_root_dir()
        if root and os.path.commonpath([root, abs_path]) == root:
            rel = os.path.relpath(abs_path, root)
            if rel and not rel.startswith("..") and not rel.startswith(".") and len(rel) <= 160:
                return rel
    except Exception:
        pass
    return os.path.basename(abs_path) or "image.png"


def post_artifact_file(
    api_base: str,
    key: str,
    run_id: str,
    path: str,
    kind: str,
    mtime: float,
    art_dir: str,
    timeout: float,
) -> bool:
    name = artifact_display_name(path, art_dir)
    ts_iso = datetime.fromtimestamp(mtime, timezone.utc).isoformat().replace("+00:00", "Z")
    body = {"name": name, "kind": kind, "ts": ts_iso}
    host = resolve_hostname()
    if host:
        body["hostname"] = host
    try:
        if kind == "markdown":
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read(256 * 1024)
            if not text.strip():
                return False
            body["text"] = text
        else:
            png_bytes = artifact_png_bytes(path)
            if not png_bytes:
                return False
            body["png"] = base64.b64encode(png_bytes).decode("ascii")
        req = urllib.request.Request(
            f"{api_base}/runs/{run_id}/artifacts",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=max(timeout, 10.0)) as resp:
            resp.read()
        return True
    except Exception:
        return False


def normalize_local_image_path(raw_ref: str) -> str:
    if not isinstance(raw_ref, str):
        return ""
    s = raw_ref.strip().strip("'\"`<>")
    if not s:
        return ""
    low = s.lower()
    if low.startswith(("http://", "https://", "data:", "blob:", "step23-img://", "conversation://")):
        return ""
    if low.startswith("file://"):
        s = s[7:]
        if s.lower().startswith("localhost/"):
            s = s[9:]
        for sep in ("#", "?"):
            if sep in s:
                s = s.split(sep, 1)[0]
        s = urllib.parse.unquote(s)
    else:
        for sep in ("#L",):
            if sep in s:
                s = s.split(sep, 1)[0]
    s = s.rstrip(".,;:)]>'\"`")
    if not s or not s.lower().endswith(ARTIFACT_IMAGE_EXTS):
        return ""
    expanded = os.path.abspath(os.path.expanduser(s))
    parts = set(expanded.split(os.sep))
    if parts & {".git", ".system_generated", "scratch", "node_modules", "__pycache__"}:
        return ""
    if not os.path.isfile(expanded):
        return ""
    return expanded


def extract_image_refs_from_text(text: str, markdown_only: bool = False) -> list:
    if not isinstance(text, str) or not text:
        return []
    refs = []
    # Markdown image embeds: ![alt](path) or ![alt](<path>) or ![alt](path "title")
    for m in re.finditer(r"!\[[^\]]*\]\(\s*(?:<([^>\r\n]+)>|([^\s)\r\n]+))(?:\s+['\"][^'\"]*['\"])?\s*\)", text):
        cand = m.group(1) or m.group(2) or ""
        if cand:
            refs.append((cand, True))
    # HTML <img src="...">
    for m in re.finditer(r"<img\b[^>]*?\bsrc=['\"]([^'\"]+)['\"]", text, flags=re.IGNORECASE):
        refs.append((m.group(1), True))
    # Clickable markdown links pointing into Antigravity brain/ artifact folders
    for m in re.finditer(r"\[[^\]]+\]\(\s*((?:file://)?[^)\s\r\n]*?/brain/[^)\s\r\n]+?\.(?:png|jpe?g|webp|gif))(?:#[^)]*)?\s*\)", text, flags=re.IGNORECASE):
        refs.append((m.group(1), False))

    if markdown_only:
        return refs

    # Explicit tool save messages (e.g. "Generated image is saved at /path/to/img.jpg.")
    for m in re.finditer(
        r"(?:saved at|saved to|wrote|written to|generated at|created at|output(?:ted)? to)\s+['\"`]?((?:file://|~|/)[^\r\n'\"`]+?\.(?:png|jpe?g|webp|gif))(?=['\"`\s.,;:)\]>]|$)",
        text,
        flags=re.IGNORECASE,
    ):
        refs.append((m.group(1), False))
    # file:// URIs
    for m in re.finditer(r"(file:///[^\s'\"`<>()\[\]{}]+?\.(?:png|jpe?g|webp|gif))", text, flags=re.IGNORECASE):
        refs.append((m.group(1), False))
    # Quoted local image paths (supports spaces)
    for m in re.finditer(r"['\"`]((?:~|/|\./|\.\./)[^'\"`\r\n]+?\.(?:png|jpe?g|webp|gif))['\"`]", text, flags=re.IGNORECASE):
        refs.append((m.group(1), False))
    # Unquoted local image paths
    for m in re.finditer(
        r"(?<![A-Za-z0-9_:/])((?:~|/|\./)[^\s'\"`<>()\[\]{};,&|]+?\.(?:png|jpe?g|webp|gif))(?=[.,;:)\]>'\"`\s]|$)",
        text,
        flags=re.IGNORECASE,
    ):
        refs.append((m.group(1), False))
    return refs


def extract_image_refs_from_obj(obj, out: list, depth: int = 0) -> None:
    if depth > 6 or obj is None:
        return
    if isinstance(obj, dict):
        uri = obj.get("uri")
        mime = str(obj.get("mime_type") or obj.get("mimeType") or "").lower()
        if isinstance(uri, str) and (mime.startswith("image/") or uri.lower().endswith(ARTIFACT_IMAGE_EXTS)):
            out.append(uri)
        for v in obj.values():
            extract_image_refs_from_obj(v, out, depth + 1)
        return
    if isinstance(obj, list):
        for item in obj[:50]:
            extract_image_refs_from_obj(item, out, depth + 1)
        return
    if isinstance(obj, str):
        s = obj.strip()
        if not s:
            return
        if (s.startswith(("\"", "[")) and len(s) < 8192):
            try:
                decoded = json.loads(s)
                if decoded != obj:
                    extract_image_refs_from_obj(decoded, out, depth + 1)
                    return
            except Exception:
                pass
        if s.lower().endswith(ARTIFACT_IMAGE_EXTS) or s.lower().startswith("file://"):
            out.append(s)


def current_turn_steps(steps: list) -> list:
    if not steps:
        return []
    last_user_idx = -1
    for i, st in enumerate(steps):
        if st.get("type") in ("USER_INPUT", "user"):
            last_user_idx = i
    return steps[last_user_idx + 1 :] if last_user_idx >= 0 else steps[-20:]


def upload_candidate_images(
    api_base: str,
    key: str,
    run_id: str,
    state_dir: str,
    art_dir: str,
    candidates: list,
    timeout: float,
) -> None:
    """Upload deduplicated (mtime, path, sig) image candidates to the active step."""
    if not api_base or not key or not run_id or not candidates:
        return
    seen = load_seen_artifacts(state_dir)
    cli_seen = {}
    try:
        cli_path = os.path.join(state_dir, "cli_shots.json")
        if os.path.isfile(cli_path):
            with open(cli_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    cli_seen = loaded
    except Exception:
        cli_seen = {}

    changed = False
    uploaded = 0
    for mtime, path, sig in candidates:
        if uploaded >= ARTIFACT_MAX_PER_TURN:
            break
        if seen.get(path) == sig or cli_seen.get(path) == sig:
            continue
        if post_artifact_file(api_base, key, run_id, path, "image", mtime, art_dir, timeout):
            seen[path] = sig
            changed = True
            uploaded += 1
    if changed:
        save_seen_artifacts(state_dir, seen)


def upload_tool_images(
    api_base: str,
    key: str,
    run_id: str,
    state_dir: str,
    payload: dict,
    steps: list,
    art_dir: str,
    timeout: float,
) -> None:
    """Upload images newly generated or written by a tool execution (e.g. generate_image)."""
    if not api_base or not key or not run_id:
        return
    tool_name, _, tool_args = extract_tool_info(payload)
    t_low = (tool_name or "").strip().lower()
    is_read_tool = t_low in ("read_file", "view_file", "read_resource", "afterreadfile")
    if is_read_tool:
        return

    raw_refs = []
    for k in ("toolCall", "tool_call", "tool_input", "toolInput", "toolResponse", "tool_response", "toolOutput", "tool_output", "result", "output"):
        if k in payload and payload[k] is not None:
            extract_image_refs_from_obj(payload[k], raw_refs)

    texts = [tool_args]
    has_payload_result = False
    for k in ("toolResponse", "tool_response", "toolOutput", "tool_output", "result", "output"):
        if k in payload and payload[k] is not None:
            texts.append(stringify(payload[k]))
            has_payload_result = True
            break

    window = current_turn_steps(steps)
    if not has_payload_result and window:
        for st in reversed(window):
            if st.get("type") == "GENERIC":
                if first_str(st, ("content",)):
                    texts.append(first_str(st, ("content",)))
                extract_image_refs_from_obj(st.get("media"), raw_refs)
                break

    for txt in texts:
        for ref, _ in extract_image_refs_from_text(txt, markdown_only=False):
            raw_refs.append(ref)

    if not raw_refs:
        return

    now = time.time()
    is_gen_tool = any(tag in t_low for tag in ("generate_image", "edit_image", "create_image", "image_gen"))
    min_mtime = (
        read_session_start(state_dir) - 5.0
        if is_gen_tool
        else max(read_turn_start(state_dir) - 2.0, now - 300.0)
    )

    seen_paths = set()
    candidates = []
    for raw_ref in raw_refs:
        path = normalize_local_image_path(raw_ref)
        if not path or path in seen_paths:
            continue
        seen_paths.add(path)
        try:
            st = os.stat(path)
        except Exception:
            continue
        if st.st_size < 64 or st.st_size > 30 * 1024 * 1024:
            continue
        in_brain = (os.sep + "brain" + os.sep) in path
        cutoff = (read_session_start(state_dir) - 5.0) if in_brain else min_mtime
        if st.st_mtime < cutoff:
            continue
        candidates.append((st.st_mtime, path, f"{st.st_mtime_ns}:{st.st_size}"))

    candidates.sort()
    upload_candidate_images(api_base, key, run_id, state_dir, art_dir, candidates, timeout)


def upload_response_images(
    api_base: str,
    key: str,
    run_id: str,
    state_dir: str,
    payload: dict,
    steps: list,
    art_dir: str,
    timeout: float,
) -> None:
    """Upload local images embedded in the assistant's response or attached as fresh turn media."""
    if not api_base or not key or not run_id:
        return
    refs = []
    session_cutoff = read_session_start(state_dir) - 5.0
    window = current_turn_steps(steps)
    prev_was_read = False
    for st in window:
        stype = st.get("type")
        if stype == "PLANNER_RESPONSE":
            tcs = st.get("tool_calls") or []
            prev_was_read = bool(tcs) and all(
                first_str(tc, ("name", "tool_name", "toolName")).lower() in ("read_file", "view_file", "read_resource")
                for tc in tcs
                if isinstance(tc, dict)
            )
            content = first_str(st, ("content",))
            if content:
                refs.extend(extract_image_refs_from_text(content, markdown_only=True))
        elif stype == "assistant" and isinstance(st.get("message"), dict):
            prev_was_read = False
            content_list = st["message"].get("content")
            if isinstance(content_list, list):
                for item in content_list:
                    if isinstance(item, dict) and item.get("type") == "text" and first_str(item, ("text",)):
                        refs.extend(extract_image_refs_from_text(first_str(item, ("text",)), markdown_only=True))
            elif isinstance(content_list, str) and content_list.strip():
                refs.extend(extract_image_refs_from_text(content_list, markdown_only=True))
        elif stype == "GENERIC" and not prev_was_read:
            media_uris = []
            extract_image_refs_from_obj(st.get("media"), media_uris)
            for uri in media_uris:
                refs.append((uri, False))
            gen_text = first_str(st, ("content",))
            if gen_text and "saved at " in gen_text.lower():
                refs.extend(extract_image_refs_from_text(gen_text, markdown_only=False))

    resp_text = first_str(
        payload,
        ("prompt_response", "promptResponse", "response", "output", "lastAssistantMessage", "last_assistant_message", "text"),
    )
    if not resp_text and isinstance(payload.get("response"), dict):
        resp_text = first_str(payload["response"], ("text", "output_text", "content"))
    if not resp_text and isinstance(payload.get("llm_response"), dict):
        resp_text = first_str(payload["llm_response"], ("text", "content", "response"))
    if resp_text:
        refs.extend(extract_image_refs_from_text(resp_text, markdown_only=True))

    if not refs:
        return

    seen_paths = set()
    candidates = []
    for raw_ref, is_explicit_embed in refs:
        path = normalize_local_image_path(raw_ref)
        if not path or path in seen_paths:
            continue
        seen_paths.add(path)
        try:
            st = os.stat(path)
        except Exception:
            continue
        if st.st_size < 64 or st.st_size > 30 * 1024 * 1024:
            continue
        if not is_explicit_embed and st.st_mtime < session_cutoff:
            continue
        candidates.append((st.st_mtime, path, f"{st.st_mtime_ns}:{st.st_size}"))

    candidates.sort()
    upload_candidate_images(api_base, key, run_id, state_dir, art_dir, candidates, timeout)


def upload_artifacts(
    api_base: str,
    key: str,
    run_id: str,
    state_dir: str,
    art_dir: str,
    timeout: float,
    images_only: bool = False,
) -> None:
    """Upload markdown and image artifacts written during this session as frames.

    Each file is sent once per content version (mtime + size). Markdown is
    rendered into pages by the server; images are sent as PNG.
    """
    if not api_base or not key or not run_id or not art_dir or not os.path.isdir(art_dir):
        return
    since = read_session_start(state_dir) - 5.0
    seen = load_seen_artifacts(state_dir)
    candidates = []
    for root, dirs, files in os.walk(art_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ARTIFACT_SKIP_DIRS]
        for name in files:
            if name.startswith("."):
                continue
            low = name.lower()
            if low.endswith(".md"):
                if images_only:
                    continue
                kind = "markdown"
            elif low.endswith(ARTIFACT_IMAGE_EXTS):
                kind = "image"
            else:
                continue
            path = os.path.abspath(os.path.join(root, name))
            try:
                st = os.stat(path)
            except Exception:
                continue
            if st.st_mtime < since or st.st_size == 0 or st.st_size > 30 * 1024 * 1024:
                continue
            sig = f"{st.st_mtime_ns}:{st.st_size}"
            if seen.get(path) == sig:
                continue
            candidates.append((st.st_mtime, path, kind, sig))
    candidates.sort()
    changed = False
    for mtime, path, kind, sig in candidates[:ARTIFACT_MAX_PER_TURN]:
        if post_artifact_file(api_base, key, run_id, path, kind, mtime, art_dir, timeout):
            seen[path] = sig
            changed = True
    if changed:
        save_seen_artifacts(state_dir, seen)


def load_seen_feedback_ids(state_dir: str) -> list:
    if not state_dir:
        return []
    path = os.path.join(state_dir, "feedback_seen.json")
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict) and isinstance(obj.get("seen"), list):
                return [str(x) for x in obj["seen"] if x]
    except Exception:
        pass
    return []


def save_seen_feedback_ids(state_dir: str, seen_list: list) -> None:
    if not state_dir:
        return
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        trimmed = seen_list[-1500:] if len(seen_list) > 2000 else seen_list
        path = os.path.join(state_dir, "feedback_seen.json")
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"seen": trimmed}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        pass


def fetch_feedback_via_daemon_socket(state_dir: str, timeout: float = 1.5):
    if not state_dir or not hasattr(socket, "AF_UNIX"):
        return None
    sock_path = os.path.join(state_dir, "23step.sock")
    if len(sock_path) > 100 and not os.path.exists(sock_path):
        uid = os.getuid() if hasattr(os, "getuid") else 0
        sh = hashlib.sha256(os.path.normpath(state_dir).encode("utf-8")).hexdigest()[:12]
        sock_path = f"/tmp/s23-{uid}-{sh}.sock"
    if not os.path.exists(sock_path):
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(min(max(timeout, 0.5), 2.5))
        s.connect(sock_path)
        s.sendall((json.dumps({"action": "feedback", "consume": True}) + "\n").encode("utf-8"))
        chunks = []
        while True:
            data = s.recv(16384)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        parsed = json.loads(raw.splitlines()[0])
        if isinstance(parsed, dict) and parsed.get("ok"):
            items = parsed.get("items")
            return items if isinstance(items, list) else []
    except Exception:
        return None
    finally:
        try:
            s.close()
        except Exception:
            pass
    return None


def consume_unseen_feedback_body(state_dir: str, body: dict, skip_plugin_instructions: bool = False) -> list:
    if not isinstance(body, dict):
        return []
    raw_items = body.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return []
    seen_list = load_seen_feedback_ids(state_dir)
    seen_set = set(seen_list)
    unseen = []
    changed = False
    step_url = str(body.get("step_url") or "").strip()
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        iid = str(it.get("id") or "").strip()
        cmt = str(it.get("comment") or "").strip()
        if not iid or not cmt or iid in seen_set:
            continue
        if skip_plugin_instructions and str(it.get("kind") or "").strip() == "plugin_instruction":
            continue
        cp = dict(it)
        if not cp.get("step_url") and step_url:
            cp["step_url"] = step_url
        unseen.append(cp)
        seen_set.add(iid)
        seen_list.append(iid)
        changed = True
    if changed:
        save_seen_feedback_ids(state_dir, seen_list)
    return unseen


def feedback_cache_path(state_dir: str) -> str:
    return os.path.join(state_dir, "feedback_cache.json") if state_dir else ""


def feedback_fetch_spec_path(state_dir: str) -> str:
    return os.path.join(state_dir, "feedback_fetch.json") if state_dir else ""


def is_feedback_fetch_running(state_dir: str) -> bool:
    spec_path = feedback_fetch_spec_path(state_dir)
    if not spec_path or not os.path.isfile(spec_path):
        return False
    try:
        spec = read_json_file(spec_path)
        started_at = float(spec.get("started_at") or 0)
        age = time.time() - started_at
        if age < 0 or age >= 25.0:
            return False
        pid = int(spec.get("pid") or 0)
        if pid > 0:
            return pid_alive(pid)
        return age < 2.0
    except Exception:
        return False


def spawn_background_feedback_fetch(state_dir: str, api_base: str, run_id: str) -> None:
    if not state_dir or not api_base or not run_id:
        return
    if is_feedback_fetch_running(state_dir):
        return
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        spec_path = feedback_fetch_spec_path(state_dir)
        write_json_file_atomic(
            spec_path,
            {
                "state_dir": state_dir,
                "api_base": api_base,
                "run_id": run_id,
                "started_at": time.time(),
                "pid": 0,
            },
        )
        py_bin = sys.executable or "python3"
        script_path = os.path.abspath(__file__)
        subprocess.Popen(
            [py_bin, script_path, "--fetch-feedback", spec_path],
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def run_feedback_fetch_worker(spec_path: str) -> int:
    if not spec_path or not os.path.isfile(spec_path):
        return 0
    my_pid = os.getpid()
    try:
        spec = read_json_file(spec_path)
        state_dir = first_str(spec, ("state_dir",))
        api_base = first_str(spec, ("api_base",))
        run_id = first_str(spec, ("run_id",))
        if not state_dir or not api_base or not run_id:
            return 0
        spec["pid"] = my_pid
        spec["started_at"] = time.time()
        write_json_file_atomic(spec_path, spec)
        key = resolve_otel_key()
        if not key:
            return 0
        req = urllib.request.Request(
            f"{api_base}/runs/{run_id}/feedback?include_session=1",
            headers={"Authorization": "Bearer " + key, "User-Agent": "23step-hook"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            srv_seq = _parse_nonneg_int(resp.headers.get("X-Step23-Feedback-Seq", -1))
            body = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        if isinstance(body, dict):
            write_json_file_atomic(
                feedback_cache_path(state_dir),
                {
                    "fetched_at": time.time(),
                    "run_id": run_id,
                    "was_slow": True,
                    "server_seq": srv_seq,
                    "body": body,
                },
            )
    except Exception:
        pass
    finally:
        try:
            cur = read_json_file(spec_path)
            if cur.get("pid") in (None, 0, my_pid):
                os.remove(spec_path)
        except Exception:
            pass
    return 0


def is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
    return "timed out" in str(exc).lower()


def poll_daemon_feedback(
    state_dir: str,
    api_base: str,
    key: str,
    run_id: str,
    timeout: float = 2.0,
    allow_bg_spawn: bool = True,
    is_stop: bool = False,
) -> list:
    """Fetch unseen live step feedback via the local 23step daemon socket, with
    direct API fallback (sequence-gated via X-Step23-Feedback-Seq and
    non-blocking background prefetch if the API is slow)."""
    via_sock = fetch_feedback_via_daemon_socket(state_dir, timeout)
    if via_sock is not None:
        return [
            it
            for it in via_sock
            if isinstance(it, dict)
            and str(it.get("comment") or "").strip()
            and not (is_stop and str(it.get("kind") or "").strip() == "plugin_instruction")
        ]

    if not api_base or not key or not run_id:
        return []

    cache_path = feedback_cache_path(state_dir)
    if cache_path and os.path.isfile(cache_path):
        cache_obj = read_json_file(cache_path)
        if isinstance(cache_obj, dict) and isinstance(cache_obj.get("body"), dict):
            cached_seq = _parse_nonneg_int(cache_obj.get("server_seq", -1))
            unseen = consume_unseen_feedback_body(state_dir, cache_obj["body"], skip_plugin_instructions=is_stop)
            if cached_seq >= 0:
                record_fetched_feedback_seq(state_dir, api_base, run_id, cached_seq)
            age = time.time() - float(cache_obj.get("fetched_at") or 0)
            if unseen:
                if allow_bg_spawn and cache_obj.get("was_slow") and age >= 1.5:
                    spawn_background_feedback_fetch(state_dir, api_base, run_id)
                return unseen
            if cache_obj.get("was_slow") and 0 <= age < 60.0:
                if allow_bg_spawn and age >= 2.5:
                    spawn_background_feedback_fetch(state_dir, api_base, run_id)
                return []

    if is_feedback_fetch_running(state_dir):
        return []

    seq_state = load_feedback_seq_state(state_dir, api_base, run_id)
    fetched_seq = seq_state["fetched_seq"]
    server_seq = seq_state["server_seq"]
    server_seq_at = seq_state["server_seq_at"]
    just_exported_seq = _LAST_EXPORT_FEEDBACK_SEQ.get((state_dir, run_id))
    fresh_sec = 4.0
    try:
        fresh_sec = float(os.environ.get("STEP23_FEEDBACK_SEQ_FRESH_SEC", "4.0"))
    except Exception:
        fresh_sec = 4.0

    # Fast-path skip: if a fresh X-Step23-Feedback-Seq from POST /v1/traces
    # confirms no new feedback since fetched_seq, avoid GET /feedback altogether.
    if just_exported_seq is not None and fetched_seq >= 0 and just_exported_seq <= fetched_seq:
        return []
    if (
        not is_stop
        and server_seq >= 0
        and fetched_seq >= server_seq
        and fresh_sec > 0
        and 0 <= (time.time() - server_seq_at) < fresh_sec
    ):
        return []

    try:
        sync_timeout = min(max(timeout, 0.15), 2.5)
        fb_url = f"{api_base}/runs/{run_id}/feedback?include_session=1"
        if fetched_seq >= 0:
            fb_url += f"&since_seq={fetched_seq}"
        req = urllib.request.Request(
            fb_url,
            headers={"Authorization": "Bearer " + key, "User-Agent": "23step-hook"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=sync_timeout) as resp:
            srv_seq = _parse_nonneg_int(resp.headers.get("X-Step23-Feedback-Seq", -1))
            body = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        if cache_path and os.path.isfile(cache_path):
            try:
                os.remove(cache_path)
            except Exception:
                pass
        unseen = consume_unseen_feedback_body(state_dir, body, skip_plugin_instructions=is_stop)
        if srv_seq >= 0:
            record_fetched_feedback_seq(state_dir, api_base, run_id, srv_seq)
        return unseen
    except urllib.error.HTTPError as he:
        if he.code == 304:
            srv_seq = _parse_nonneg_int(he.headers.get("X-Step23-Feedback-Seq", -1) if he.headers else -1)
            if srv_seq >= 0:
                record_fetched_feedback_seq(state_dir, api_base, run_id, srv_seq)
            elif fetched_seq >= 0:
                record_fetched_feedback_seq(state_dir, api_base, run_id, fetched_seq)
            return []
        return []
    except Exception as exc:
        if allow_bg_spawn and is_timeout_exception(exc):
            spawn_background_feedback_fetch(state_dir, api_base, run_id)
        return []


def format_feedback_for_agent(items: list) -> str:
    if not items:
        return ""
    plugin_blocks = []
    review_items = []
    for it in items:
        if not isinstance(it, dict):
            continue
        comment = str(it.get("comment") or "").strip()
        if not comment:
            continue
        kind = str(it.get("kind") or "comment").strip()
        if kind == "plugin_instruction":
            header = str(it.get("author") or "23step Plugin").strip()
            plugin_blocks.append(f"[{header}]\n{comment}")
        else:
            review_items.append(it)

    sections = []
    if plugin_blocks:
        sections.append("\n\n".join(plugin_blocks))

    if review_items:
        lines = [
            "[23step Live Step Feedback]",
            "A reviewer added feedback on the live step view. Incorporate this feedback into your current work:",
        ]
        for idx, it in enumerate(review_items, 1):
            kind = str(it.get("kind") or "comment").strip()
            fk = str(it.get("frame_kind") or "frame").strip()
            ev_kind = str(it.get("event_kind") or "").strip()
            seq = it.get("seq", 0)
            tl_seq = it.get("timeline_seq", 0)
            comment = str(it.get("comment") or "").strip()
            author = str(it.get("author") or "").strip()
            header_parts = []
            if kind == "text_pin":
                target = f"{fk}/{ev_kind}" if ev_kind else fk
                header_parts.append(f"Text Frame Pin ({target})")
            elif kind == "image_pin":
                header_parts.append(f"Image Frame Pin ({fk})")
            elif kind == "step_comment":
                header_parts.append("Step Comment")
            else:
                target = f"{fk}/{ev_kind}" if ev_kind else fk
                header_parts.append(f"Moment Comment ({target})")
            header_parts.append(f"seq={seq}")
            if tl_seq:
                header_parts.append(f"timeline_seq={tl_seq}")
            if author:
                header_parts.append(f"author={author}")
            lines.append("")
            lines.append(f"{idx}. [{' · '.join(header_parts)}]")

            if kind == "text_pin":
                sel = str(it.get("selected_text") or "").strip()
                if sel:
                    lines.append(f"   Selected text: {json.dumps(sel, ensure_ascii=False)}")
            elif kind == "image_pin":
                x_val = it.get("x")
                y_val = it.get("y")
                if isinstance(x_val, (int, float)) and isinstance(y_val, (int, float)):
                    pos_str = f"({float(x_val):.4f}, {float(y_val):.4f})"
                    px = it.get("pixel_x")
                    py = it.get("pixel_y")
                    reg = str(it.get("region") or "").strip()
                    pos_extra = []
                    if isinstance(px, int) and isinstance(py, int):
                        pos_extra.append(f"pixel=({px}, {py})")
                    if reg:
                        pos_extra.append(f"region={reg}")
                    if pos_extra:
                        pos_str += f" [{', '.join(pos_extra)}]"
                    lines.append(f"   Position: {pos_str}")

            lines.append(f"   Comment: {json.dumps(comment, ensure_ascii=False)}")

            meta_bits = []
            for key_name, label in (
                ("field", "field"),
                ("event_id", "event_id"),
                ("tool_name", "tool"),
                ("command", "command"),
                ("cwd", "cwd"),
                ("trigger", "trigger"),
                ("app", "app"),
                ("window_title", "window"),
                ("url", "url"),
                ("artifact_name", "artifact"),
                ("model", "model"),
                ("harness", "harness"),
                ("branch", "branch"),
                ("frame_ts", "frame_ts"),
                ("created_at", "commented_at"),
                ("step_url", "step_url"),
            ):
                val = str(it.get(key_name) or "").strip()
                if val:
                    if len(val) > 180 and key_name == "command":
                        val = val[:177] + "..."
                    meta_bits.append(f"{label}={json.dumps(val, ensure_ascii=False)}")
            sel_start = it.get("selection_start")
            sel_end = it.get("selection_end")
            if kind == "text_pin" and isinstance(sel_start, int) and isinstance(sel_end, int) and sel_end > sel_start:
                meta_bits.append(f"selection_range={sel_start}..{sel_end}")
            strokes = it.get("stroke_count")
            if isinstance(strokes, int) and strokes > 0:
                meta_bits.append(f"strokes={strokes}")
            if meta_bits:
                lines.append(f"   Metadata: {', '.join(meta_bits)}")
        sections.append("\n".join(lines))

    return "\n\n".join(sections)


def conv_info_path(raw_conv: str) -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    digest = hashlib.sha256((raw_conv or "unknown").encode("utf-8")).hexdigest()[:16]
    return os.path.join(state_root_dir(), f"s23-{uid}-conv-{digest}.json")


def save_conv_info(raw_conv: str, info: dict, api_base: str = "") -> None:
    if not raw_conv or raw_conv == "unknown" or not isinstance(info, dict):
        return
    path = conv_info_path(raw_conv)
    merged = load_conv_info(raw_conv, api_base=api_base)
    merged["conversation_id"] = raw_conv
    if api_base:
        merged["api_base"] = api_base.strip().rstrip("/")
    for k, v in info.items():
        if k == "harness_pid" and (not isinstance(v, int) or isinstance(v, bool) or v <= 1):
            continue
        if v is not None and v != "":
            merged[k] = v
        elif k in ("is_background", "registered_subagent", "is_workflow_agent", "finalized", "prompt_sent", "killed") and isinstance(v, bool):
            merged[k] = v
        elif k == "background_kind" and v == "":
            merged[k] = ""
    merged["updated_at"] = time.time()
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass


def _decode_proto_map(buf: bytes, depth: int = 0) -> dict:
    """Minimal protobuf wire decoder returning {field_num: [values...]}."""
    out = {}
    if not isinstance(buf, (bytes, bytearray)) or depth > 6:
        return out
    i = 0
    n = len(buf)
    while i < n:
        tag_val = 0
        shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag_val |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 35:
                return out
        field_num = tag_val >> 3
        wire_type = tag_val & 0x7
        if field_num <= 0:
            break
        if wire_type == 0:
            v = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                v |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 70:
                    return out
            out.setdefault(field_num, []).append(v)
        elif wire_type == 2:
            ln = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 35:
                    return out
            if ln < 0 or i + ln > n:
                break
            chunk = bytes(buf[i : i + ln])
            i += ln
            out.setdefault(field_num, []).append(chunk)
        elif wire_type == 1:
            if i + 8 > n:
                break
            i += 8
        elif wire_type == 5:
            if i + 4 > n:
                break
            i += 4
        else:
            break
    return out


def _proto_str(fmap: dict, field_num: int) -> str:
    vals = fmap.get(field_num) or []
    for v in vals:
        if isinstance(v, bytes) and v:
            try:
                s = v.decode("utf-8").strip()
                if s and all(ord(c) >= 0x20 or c in "\t\n\r" for c in s):
                    return s
            except Exception:
                continue
    return ""


def _proto_int(fmap: dict, field_num: int) -> int:
    vals = fmap.get(field_num) or []
    for v in vals:
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return 0


def _proto_sub(fmap: dict, field_num: int, depth: int = 0) -> dict:
    vals = fmap.get(field_num) or []
    for v in vals:
        if isinstance(v, bytes) and v:
            sub = _decode_proto_map(v, depth + 1)
            if sub:
                return sub
    return {}


def parse_agy_raw_summary(blob: bytes) -> dict:
    """Extracts git repo, git branch, workspace, subagent/workflow role, and parent/root IDs from raw_summary."""
    if not blob:
        return {}
    top = _decode_proto_map(blob, 0)
    if not top:
        return {}
    out = {}
    traj_kind = _proto_int(top, 28)
    if traj_kind > 0:
        out["trajectory_kind"] = traj_kind
    ws_msg = _proto_sub(top, 9, 1)
    if ws_msg:
        ws_uri = _proto_str(ws_msg, 1) or _proto_str(ws_msg, 2)
        if ws_uri:
            out["workspace"] = uri_to_local_path(ws_uri)
        repo_msg = _proto_sub(ws_msg, 3, 2)
        if repo_msg:
            repo_slug = _proto_str(repo_msg, 1)
            if repo_slug:
                out["git_repo"] = repo_slug
        branch = _proto_str(ws_msg, 4)
        if branch:
            out["git_branch"] = branch
    cfg_msg = _proto_sub(top, 17, 1)
    if cfg_msg:
        if not out.get("workspace"):
            ws_fb = _proto_str(cfg_msg, 7)
            if ws_fb:
                out["workspace"] = uri_to_local_path(ws_fb)
        ag_cfg = _proto_sub(cfg_msg, 4, 2)
        if ag_cfg:
            ag_fb = _proto_str(ag_cfg, 1)
            if ag_fb and not out.get("agent_name"):
                out["agent_name"] = ag_fb
        parent_cid = _proto_str(cfg_msg, 5)
        if parent_cid:
            out["parent_conversation_id"] = parent_cid
        root_cid = _proto_str(cfg_msg, 6)
        if root_cid:
            out["root_conversation_id"] = root_cid
        sub_msg = _proto_sub(cfg_msg, 8, 2)
        if sub_msg:
            ag_type = _proto_str(sub_msg, 1)
            ag_role = _proto_str(sub_msg, 2)
            if ag_type:
                out["agent_name"] = ag_type
            if ag_role:
                out["agent_role"] = ag_role
        wf_msg = _proto_sub(cfg_msg, 12, 2)
        if wf_msg:
            out["is_workflow_agent"] = True
            wf_origin = _proto_sub(wf_msg, 1, 3)
            if wf_origin:
                wf_parent = _proto_str(wf_origin, 1)
                if wf_parent and not out.get("parent_conversation_id"):
                    out["parent_conversation_id"] = wf_parent
                wf_step = _proto_int(wf_origin, 2)
                if wf_step > 0:
                    out["parent_step_index"] = wf_step
                wf_role = _proto_str(wf_origin, 4)
                if wf_role and not out.get("agent_role"):
                    out["agent_role"] = wf_role
                wf_tc = _proto_sub(wf_origin, 3, 4)
                if wf_tc:
                    wf_tid = _proto_str(wf_tc, 1)
                    if wf_tid:
                        out["parent_tool_id"] = wf_tid
    return out


def resolve_agy_summary_db_path(transcript_path: str = "", explicit_db: str = "") -> str:
    if explicit_db:
        exp = os.path.expanduser(explicit_db.strip())
        return exp if os.path.isfile(exp) else ""
    if "STEP23_AGY_SUMMARY_DB" in os.environ:
        env_db = os.environ.get("STEP23_AGY_SUMMARY_DB", "").strip()
        if not env_db or env_db.lower() == "none":
            return ""
        exp = os.path.expanduser(env_db)
        return exp if os.path.isfile(exp) else ""
    if transcript_path:
        tp = os.path.expanduser(transcript_path.strip())
        marker = f"{os.sep}brain{os.sep}"
        idx = tp.find(marker)
        if idx > 0:
            cand = os.path.join(tp[:idx], "conversation_summaries.db")
            if os.path.isfile(cand):
                return cand
        return ""
    if "STEP23_STATE_DIR" in os.environ or "STEP23_STATE_ROOT" in os.environ:
        return ""
    for root_name in ("antigravity", "antigravity-cli", "antigravity-ide"):
        cand = os.path.expanduser(f"~/.gemini/{root_name}/conversation_summaries.db")
        if os.path.isfile(cand):
            return cand
    return ""


def read_antigravity_conv_summary(conv_id: str, transcript_path: str = "", explicit_db: str = "") -> dict:
    """Reads live conversation status & metadata from Antigravity's SQLite index."""
    cid = (conv_id or "").strip()
    if not cid or cid == "unknown":
        return {}
    db_path = resolve_agy_summary_db_path(transcript_path=transcript_path, explicit_db=explicit_db)
    if not db_path:
        return {}
    try:
        import sqlite3
    except Exception:
        return {}

    row = None
    for q_suffix in ("mode=ro", "immutable=1"):
        conn = None
        try:
            uri = "file:" + urllib.request.pathname2url(os.path.abspath(db_path)) + "?" + q_suffix
            conn = sqlite3.connect(uri, uri=True, timeout=0.4)
            cur = conn.cursor()
            row = cur.execute(
                "SELECT conversation_id, title, step_count, last_modified_time, workspace_uris, status, "
                "agent_name, parent_conversation_id, nesting_depth, not_fully_idle, killed, "
                "last_user_input_step_index, raw_summary "
                "FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (cid,),
            ).fetchone()
            conn.close()
            break
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            continue

    if not row:
        return {}

    out = {
        "conversation_id": str(row[0] or cid).strip(),
        "session_title": str(row[1] or "").strip(),
        "step_count": int(row[2] or 0),
        "last_modified_time": str(row[3] or "").strip(),
        "status": str(row[5] or "").strip(),
        "agent_name": str(row[6] or "").strip(),
        "parent_conversation_id": str(row[7] or "").strip(),
        "nesting_depth": int(row[8] or 0),
        "not_fully_idle": bool(row[9]),
        "killed": bool(row[10]),
        "last_user_input_step_index": int(row[11]) if row[11] is not None else -1,
        "db_path": db_path,
    }
    raw_ws = str(row[4] or "").strip()
    if raw_ws.startswith("["):
        try:
            ws_list = json.loads(raw_ws)
            if isinstance(ws_list, list) and ws_list:
                first_ws = uri_to_local_path(str(ws_list[0] or ""))
                if first_ws:
                    out["workspace"] = first_ws
        except Exception:
            pass
    if isinstance(row[12], (bytes, bytearray)) and row[12]:
        proto_meta = parse_agy_raw_summary(bytes(row[12]))
        for k in ("git_repo", "git_branch", "workspace", "agent_role", "root_conversation_id", "parent_tool_id"):
            if proto_meta.get(k) and not out.get(k):
                out[k] = proto_meta[k]
        for k_int in ("parent_step_index", "trajectory_kind"):
            if proto_meta.get(k_int):
                out[k_int] = int(proto_meta[k_int])
        if proto_meta.get("is_workflow_agent"):
            out["is_workflow_agent"] = True
        if proto_meta.get("agent_name") and not out.get("agent_name"):
            out["agent_name"] = proto_meta["agent_name"]
        if proto_meta.get("parent_conversation_id") and not out.get("parent_conversation_id"):
            out["parent_conversation_id"] = proto_meta["parent_conversation_id"]
        if (
            not out.get("parent_conversation_id")
            and out.get("root_conversation_id")
            and out["root_conversation_id"] != out["conversation_id"]
            and (out.get("agent_name") or out.get("is_workflow_agent") or out.get("trajectory_kind") == 8)
        ):
            out["parent_conversation_id"] = out["root_conversation_id"]
    return out


def _resolve_cursor_user_dir() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return os.path.expanduser("~/Library/Application Support/Cursor/User")
    if sys_name == "windows":
        app_data = os.environ.get("APPDATA", "").strip()
        return os.path.join(app_data, "Cursor", "User") if app_data else ""
    return os.path.expanduser("~/.config/Cursor/User")


def resolve_cursor_db_paths(explicit_state_db: str = "", explicit_search_db: str = "") -> tuple:
    state_db = ""
    search_db = ""
    tracking_db = ""
    ws_storage_dir = ""

    has_explicit_env = (
        bool(explicit_state_db or explicit_search_db)
        or "STEP23_CURSOR_STATE_DB" in os.environ
        or "STEP23_CURSOR_SEARCH_DB" in os.environ
        or "STEP23_CURSOR_TRACKING_DB" in os.environ
    )
    if not has_explicit_env and ("STEP23_STATE_DIR" in os.environ or "STEP23_STATE_ROOT" in os.environ):
        return "", "", "", ""

    user_dir = _resolve_cursor_user_dir() if not has_explicit_env else ""

    if explicit_state_db:
        exp = os.path.expanduser(explicit_state_db.strip())
        if os.path.isfile(exp):
            state_db = exp
    elif "STEP23_CURSOR_STATE_DB" in os.environ:
        env_st = os.environ.get("STEP23_CURSOR_STATE_DB", "").strip()
        if env_st and env_st.lower() != "none":
            exp = os.path.expanduser(env_st)
            if os.path.isfile(exp):
                state_db = exp
    elif user_dir:
        cand = os.path.join(user_dir, "globalStorage", "state.vscdb")
        if os.path.isfile(cand):
            state_db = cand

    if explicit_search_db:
        exp = os.path.expanduser(explicit_search_db.strip())
        if os.path.isfile(exp):
            search_db = exp
    elif "STEP23_CURSOR_SEARCH_DB" in os.environ:
        env_sr = os.environ.get("STEP23_CURSOR_SEARCH_DB", "").strip()
        if env_sr and env_sr.lower() != "none":
            exp = os.path.expanduser(env_sr)
            if os.path.isfile(exp):
                search_db = exp
    elif state_db:
        cand = os.path.join(os.path.dirname(state_db), "conversation-search.db")
        if os.path.isfile(cand):
            search_db = cand
    elif user_dir:
        cand = os.path.join(user_dir, "globalStorage", "conversation-search.db")
        if os.path.isfile(cand):
            search_db = cand

    if "STEP23_CURSOR_TRACKING_DB" in os.environ:
        env_tr = os.environ.get("STEP23_CURSOR_TRACKING_DB", "").strip()
        if env_tr and env_tr.lower() != "none":
            exp = os.path.expanduser(env_tr)
            if os.path.isfile(exp):
                tracking_db = exp
    elif not has_explicit_env:
        cand = os.path.expanduser("~/.cursor/ai-tracking/ai-code-tracking.db")
        if os.path.isfile(cand):
            tracking_db = cand

    if "STEP23_CURSOR_WORKSPACE_STORAGE_DIR" in os.environ:
        env_ws = os.environ.get("STEP23_CURSOR_WORKSPACE_STORAGE_DIR", "").strip()
        if env_ws and env_ws.lower() != "none":
            exp = os.path.expanduser(env_ws)
            if os.path.isdir(exp):
                ws_storage_dir = exp
    elif state_db:
        cand = os.path.join(os.path.dirname(os.path.dirname(state_db)), "workspaceStorage")
        if os.path.isdir(cand):
            ws_storage_dir = cand
    elif user_dir:
        cand = os.path.join(user_dir, "workspaceStorage")
        if os.path.isdir(cand):
            ws_storage_dir = cand

    return state_db, search_db, tracking_db, ws_storage_dir


def _query_sqlite_ro_one(db_path: str, sql: str, params: tuple) -> tuple:
    if not db_path or not os.path.isfile(db_path):
        return ()
    try:
        import sqlite3
    except Exception:
        return ()
    for q_suffix in ("mode=ro", "immutable=1"):
        conn = None
        try:
            uri = "file:" + urllib.request.pathname2url(os.path.abspath(db_path)) + "?" + q_suffix
            conn = sqlite3.connect(uri, uri=True, timeout=0.4)
            row = conn.cursor().execute(sql, params).fetchone()
            conn.close()
            return tuple(row) if row else ()
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            continue
    return ()


def read_cursor_conv_summary(
    conv_id: str,
    explicit_state_db: str = "",
    explicit_search_db: str = "",
) -> dict:
    """Reads live Cursor composer/cloud-agent status & metadata from state.vscdb and conversation-search.db."""
    cid = (conv_id or "").strip()
    if not cid or cid == "unknown":
        return {}
    state_db, search_db, tracking_db, ws_storage_dir = resolve_cursor_db_paths(
        explicit_state_db=explicit_state_db,
        explicit_search_db=explicit_search_db,
    )
    if not state_db and not search_db and not tracking_db:
        return {}

    out = {}
    updated_ms = 0

    if search_db:
        s_row = _query_sqlite_ro_one(
            search_db,
            "SELECT COALESCE(source, ''), COALESCE(title, ''), COALESCE(branches, ''), COALESCE(updated_at, 0) "
            "FROM conversations WHERE id = ? ORDER BY updated_at DESC LIMIT 1",
            (cid,),
        )
        if s_row:
            out["conversation_id"] = cid
            if s_row[0] == "cloud-cache" or cid.startswith("bc-"):
                out["agent_name"] = "cloud-agent"
            if str(s_row[1] or "").strip():
                out["session_title"] = str(s_row[1]).strip()
            raw_br = str(s_row[2] or "").strip()
            if raw_br:
                if raw_br.startswith("["):
                    try:
                        br_list = json.loads(raw_br)
                        if isinstance(br_list, list) and br_list and str(br_list[0]).strip():
                            out["git_branch"] = str(br_list[0]).strip()
                    except Exception:
                        pass
                else:
                    first_br = raw_br.replace(",", " ").split()
                    if first_br:
                        out["git_branch"] = first_br[0].strip()
            try:
                updated_ms = max(updated_ms, int(s_row[3] or 0))
            except Exception:
                pass

    if state_db:
        h_row = _query_sqlite_ro_one(
            state_db,
            "SELECT COALESCE(workspaceId, ''), COALESCE(lastUpdatedAt, COALESCE(createdAt, 0)), "
            "COALESCE(isSubagent, 0), COALESCE(subagentTypeName, ''), COALESCE(value, '') "
            "FROM composerHeaders WHERE composerId = ? LIMIT 1",
            (cid,),
        )
        if h_row:
            out["conversation_id"] = cid
            ws_id = str(h_row[0] or "").strip()
            if ws_id and ws_storage_dir:
                ws_json = os.path.join(ws_storage_dir, ws_id, "workspace.json")
                if os.path.isfile(ws_json):
                    ws_doc = read_json_file(ws_json)
                    ws_uri = first_str(ws_doc, ("folder", "workspace"))
                    if ws_uri:
                        out["workspace"] = uri_to_local_path(ws_uri)
            try:
                updated_ms = max(updated_ms, int(h_row[1] or 0))
            except Exception:
                pass
            if h_row[2]:
                out["is_subagent"] = True
                if not out.get("agent_name"):
                    out["agent_name"] = str(h_row[3] or "").strip() or "subagent"
            elif str(h_row[3] or "").strip():
                out["agent_name"] = str(h_row[3]).strip()
            if str(h_row[4] or "").strip():
                try:
                    hv = json.loads(h_row[4])
                    if isinstance(hv, dict):
                        if first_str(hv, ("name",)):
                            out["session_title"] = first_str(hv, ("name",))
                        if first_str(hv, ("parentComposerId",)):
                            out["parent_conversation_id"] = first_str(hv, ("parentComposerId",))
                except Exception:
                    pass

        kv_row = _query_sqlite_ro_one(
            state_db,
            "SELECT value FROM cursorDiskKV WHERE key = ? LIMIT 1",
            ("composerData:" + cid,),
        )
        if kv_row and kv_row[0]:
            try:
                raw_kv = kv_row[0].decode("utf-8", errors="replace") if isinstance(kv_row[0], (bytes, bytearray)) else str(kv_row[0])
                comp = json.loads(raw_kv)
            except Exception:
                comp = None
            if isinstance(comp, dict):
                out["conversation_id"] = cid
                if first_str(comp, ("name",)):
                    out["session_title"] = first_str(comp, ("name",))
                if first_str(comp, ("activeBranchName",)) and not out.get("git_branch"):
                    out["git_branch"] = first_str(comp, ("activeBranchName",))
                mc = comp.get("modelConfig")
                if isinstance(mc, dict) and first_str(mc, ("modelName",)):
                    out["model"] = first_str(mc, ("modelName",))
                sub_info = comp.get("subagentInfo") if isinstance(comp.get("subagentInfo"), dict) else {}
                p_cid = first_str(comp, ("parentComposerId",)) or first_str(sub_info, ("parentComposerId",))
                if p_cid:
                    out["parent_conversation_id"] = p_cid
                sub_t = first_str(sub_info, ("subagentTypeName",))
                if sub_t:
                    out["agent_name"] = sub_t
                sub_desc = first_str(sub_info, ("description",))
                if sub_desc and not out.get("agent_role"):
                    out["agent_role"] = sub_desc
                for ts_k in ("lastUpdatedAt", "createdAt"):
                    try:
                        updated_ms = max(updated_ms, int(comp.get(ts_k) or 0))
                    except Exception:
                        pass

                gen_ids = comp.get("generatingBubbleIds")
                gen_cnt = len(gen_ids) if isinstance(gen_ids, list) else 0
                raw_status = first_str(comp, ("status",)).lower()
                hdrs = comp.get("fullConversationHeadersOnly")
                last_btype = 0
                if isinstance(hdrs, list) and hdrs:
                    last_h = hdrs[-1]
                    if isinstance(last_h, dict):
                        try:
                            last_btype = int(last_h.get("type") or 0)
                        except Exception:
                            last_btype = 0
                # NAL agent turns keep status "aborted" and set unfinishedRunAt
                # for the whole turn. A real abort clears unfinishedRunAt.
                unfinished_ms = 0
                try:
                    unfinished_ms = int(comp.get("unfinishedRunAt") or 0)
                except (TypeError, ValueError):
                    unfinished_ms = 0
                abort_status = raw_status in ("aborted", "cancelled", "canceled", "killed")
                in_progress = abort_status and unfinished_ms > 0
                is_killed = abort_status and not in_progress
                is_running = (
                    gen_cnt > 0
                    or in_progress
                    or raw_status in ("running", "generating", "in_progress")
                    or (last_btype == 1 and not is_killed and raw_status not in ("aborted", "stopped", "error"))
                )
                out["is_running"] = is_running
                out["status"] = "CURSOR_STATUS_RUNNING" if is_running else ("CURSOR_STATUS_" + (raw_status.upper() or "IDLE"))
                if is_killed:
                    out["killed"] = True
                out["db_path"] = state_db

        if not out.get("status"):
            ra_row = _query_sqlite_ro_one(
                state_db,
                "SELECT COALESCE(updatedAtMs, 0), COALESCE(value, '') FROM remoteAgentHeaders WHERE sessionId = ? LIMIT 1",
                (cid,),
            )
            if ra_row:
                out["conversation_id"] = cid
                try:
                    updated_ms = max(updated_ms, int(ra_row[0] or 0))
                except Exception:
                    pass
                try:
                    rv = json.loads(str(ra_row[1] or "{}"))
                except Exception:
                    rv = {}
                if isinstance(rv, dict):
                    if first_str(rv, ("title", "name")) and not out.get("session_title"):
                        out["session_title"] = first_str(rv, ("title", "name"))
                    if first_str(rv, ("branchName",)) and not out.get("git_branch"):
                        out["git_branch"] = first_str(rv, ("branchName",))
                    ra_st = first_str(rv, ("status",)).lower()
                    if ra_st:
                        ra_run = ra_st in ("running", "starting", "in_progress", "queued")
                        out["is_running"] = ra_run
                        out["status"] = "CURSOR_STATUS_RUNNING" if ra_run else ("CURSOR_STATUS_" + ra_st.upper())
                        if ra_st in ("aborted", "stopped", "cancelled", "canceled", "killed"):
                            out["killed"] = True

    if tracking_db:
        t_row = _query_sqlite_ro_one(
            tracking_db,
            "SELECT COALESCE(title, ''), COALESCE(model, ''), COALESCE(updatedAt, 0) "
            "FROM conversation_summaries WHERE conversationId = ? LIMIT 1",
            (cid,),
        )
        if t_row:
            out["conversation_id"] = cid
            if str(t_row[0] or "").strip() and not out.get("session_title"):
                out["session_title"] = str(t_row[0]).strip()
            if str(t_row[1] or "").strip() and not out.get("model"):
                out["model"] = str(t_row[1]).strip()
            try:
                updated_ms = max(updated_ms, int(t_row[2] or 0))
            except Exception:
                pass

    if updated_ms > 0:
        out["updated_at_sec"] = updated_ms / 1000.0
    if out.get("workspace") and (not out.get("git_repo") or not out.get("git_branch")):
        gm = resolve_local_git_meta(out["workspace"])
        for gk in ("git_repo", "git_branch"):
            if gm.get(gk) and not out.get(gk):
                out[gk] = gm[gk]
    return out


def _query_sqlite_ro_all(db_path: str, sql: str, params: tuple) -> list:
    if not db_path or not os.path.isfile(db_path):
        return []
    try:
        import sqlite3
    except Exception:
        return []
    for q_suffix in ("mode=ro", "immutable=1"):
        conn = None
        try:
            uri = "file:" + urllib.request.pathname2url(os.path.abspath(db_path)) + "?" + q_suffix
            conn = sqlite3.connect(uri, uri=True, timeout=0.4)
            rows = conn.cursor().execute(sql, params).fetchall()
            conn.close()
            return [tuple(r) for r in rows] if rows else []
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return []


def _find_latest_codex_state_db(codex_dir: str) -> str:
    if not codex_dir or not os.path.isdir(codex_dir):
        return ""
    best_path = ""
    best_num = -1
    try:
        for name in os.listdir(codex_dir):
            if not (name.startswith("state_") and name.endswith(".sqlite")):
                continue
            mid = name[len("state_") : -len(".sqlite")]
            try:
                num = int(mid)
            except ValueError:
                num = 0
            if num > best_num:
                best_num = num
                best_path = os.path.join(codex_dir, name)
    except Exception:
        pass
    return best_path


def read_codex_conv_summary(conv_id: str, transcript_path: str = "", explicit_db: str = "") -> dict:
    cid = (conv_id or "").strip()
    if not cid or cid == "unknown":
        return {}
    codex_dir = os.path.expanduser(
        os.environ.get("STEP23_CODEX_DIR", "").strip()
        or os.environ.get("CODEX_HOME", "").strip()
        or "~/.codex"
    )
    if transcript_path:
        tp = os.path.abspath(os.path.expanduser(transcript_path.strip()))
        marker = os.sep + "sessions" + os.sep
        if marker in tp:
            cand_root = tp.split(marker, 1)[0]
            if os.path.isdir(cand_root):
                codex_dir = cand_root
    if not os.path.isdir(codex_dir):
        return {}

    out = {}
    idx_path = os.path.join(codex_dir, "session_index.jsonl")
    if os.path.isfile(idx_path):
        try:
            with open(idx_path, "r", encoding="utf-8", errors="replace") as f:
                for raw_ln in f:
                    ln = raw_ln.strip()
                    if not ln or cid not in ln:
                        continue
                    try:
                        row = json.loads(ln)
                    except Exception:
                        continue
                    if isinstance(row, dict) and str(row.get("id") or "").strip() == cid:
                        tname = str(row.get("thread_name") or "").strip()
                        if tname:
                            out["conversation_id"] = cid
                            out["session_title"] = tname
        except Exception:
            pass

    state_db = explicit_db if (explicit_db and os.path.isfile(explicit_db)) else _find_latest_codex_state_db(codex_dir)
    if state_db:
        out["db_path"] = state_db
        cols_rows = _query_sqlite_ro_all(state_db, "PRAGMA table_info(threads)", ())
        col_set = {str(r[1]).lower() for r in (cols_rows or []) if len(r) > 1}
        if "id" in col_set:
            def _col(c: str) -> str:
                return f"COALESCE(CAST({c} AS TEXT), '')" if c in col_set else "''"

            q = (
                f"SELECT {_col('cwd')}, {_col('name')}, {_col('title')}, {_col('git_branch')}, "
                f"{_col('git_origin_url')}, {_col('agent_nickname')}, {_col('agent_role')}, "
                f"{_col('model')}, {_col('attached_thread_parent_id')} "
                "FROM threads WHERE id = ? LIMIT 1"
            )
            t_row = _query_sqlite_ro_one(state_db, q, (cid,))
            if t_row:
                out["conversation_id"] = cid
                cwd_v, name_v, title_v, branch_v, origin_v, nick_v, role_v, model_v, parent_v = [str(x or "").strip() for x in t_row]
                if cwd_v:
                    out["workspace"] = cwd_v
                if not out.get("session_title"):
                    if name_v:
                        out["session_title"] = name_v
                    elif title_v:
                        out["session_title"] = title_v[:200]
                if branch_v:
                    out["git_branch"] = branch_v
                if origin_v:
                    slug = _parse_git_remote_slug(origin_v)
                    if slug:
                        out["git_repo"] = slug
                if nick_v:
                    out["agent_name"] = nick_v
                if role_v:
                    out["agent_role"] = role_v
                if model_v:
                    out["model"] = model_v
                if parent_v and parent_v != cid:
                    out["parent_conversation_id"] = parent_v

        edge_cols = {str(r[1]).lower() for r in (_query_sqlite_ro_all(state_db, "PRAGMA table_info(thread_spawn_edges)", ()) or []) if len(r) > 1}
        if "parent_thread_id" in edge_cols and "child_thread_id" in edge_cols and not out.get("parent_conversation_id"):
            e_row = _query_sqlite_ro_one(
                state_db,
                "SELECT COALESCE(parent_thread_id, '') FROM thread_spawn_edges WHERE child_thread_id = ? LIMIT 1",
                (cid,),
            )
            if e_row and str(e_row[0] or "").strip() and str(e_row[0]).strip() != cid:
                out["parent_conversation_id"] = str(e_row[0]).strip()

    catalog_db = os.path.join(codex_dir, "sqlite", "codex.db")
    if os.path.isfile(catalog_db):
        cat_cols = {str(r[1]).lower() for r in (_query_sqlite_ro_all(catalog_db, "PRAGMA table_info(local_thread_catalog)", ()) or []) if len(r) > 1}
        if "thread_id" in cat_cols:
            c_row = _query_sqlite_ro_one(
                catalog_db,
                "SELECT COALESCE(display_title, ''), COALESCE(cwd, ''), COALESCE(git_branch, '') "
                "FROM local_thread_catalog WHERE thread_id = ? LIMIT 1",
                (cid,),
            )
            if c_row:
                d_title, d_cwd, d_branch = [str(x or "").strip() for x in c_row]
                if d_title and d_title != "None" and not out.get("session_title"):
                    out["session_title"] = d_title
                if d_cwd and d_cwd != "None" and not out.get("workspace"):
                    out["workspace"] = d_cwd
                if d_branch and d_branch != "None" and not out.get("git_branch"):
                    out["git_branch"] = d_branch
        act_cols = {str(r[1]).lower() for r in (_query_sqlite_ro_all(catalog_db, "PRAGMA table_info(active_chat_turns)", ()) or []) if len(r) > 1}
        if "thread_id" in act_cols:
            a_row = _query_sqlite_ro_one(
                catalog_db,
                "SELECT 1 FROM active_chat_turns WHERE thread_id = ? LIMIT 1",
                (cid,),
            )
            if a_row:
                out["is_running"] = True
                out["status"] = "RUNNING"

    if out.get("workspace") and (not out.get("git_repo") or not out.get("git_branch")):
        gm = resolve_local_git_meta(out["workspace"])
        for gk in ("git_repo", "git_branch"):
            if gm.get(gk) and not out.get(gk):
                out[gk] = gm[gk]
    return out


def read_harness_conv_summary(
    conv_id: str,
    harness: str = "",
    transcript_path: str = "",
    explicit_db: str = "",
) -> dict:
    h = (harness or "").strip().lower()
    if h == "cursor":
        return read_cursor_conv_summary(conv_id, explicit_state_db=explicit_db)
    if h == "codex":
        return read_codex_conv_summary(conv_id, transcript_path=transcript_path, explicit_db=explicit_db)
    agy = read_antigravity_conv_summary(conv_id, transcript_path=transcript_path, explicit_db=explicit_db)
    if agy:
        return agy
    if not h:
        return read_cursor_conv_summary(conv_id) or read_codex_conv_summary(conv_id, transcript_path=transcript_path)
    return {}


def _db_meta_is_running(db_meta: dict, started_at: float = 0.0) -> bool:
    if not isinstance(db_meta, dict) or not db_meta.get("status"):
        return False
    if db_meta.get("killed"):
        return False
    st = str(db_meta.get("status") or "").strip().upper()
    if db_meta.get("is_running") or st in ("CASCADE_RUN_STATUS_RUNNING", "CURSOR_STATUS_RUNNING", "RUNNING"):
        return True
    upd_sec = float(db_meta.get("updated_at_sec") or 0.0)
    if st.startswith("CURSOR_STATUS_") and started_at > 0 and upd_sec > 0:
        if upd_sec < (started_at - 1.0) and (time.time() - started_at) < 10.0:
            return True
    return False


def _find_existing_step23_bin() -> str:
    explicit = os.environ.get("STEP23_BIN", "").strip()
    if explicit:
        exp = os.path.expanduser(explicit)
        return exp if (os.path.isfile(exp) and os.access(exp, os.X_OK)) else ""
    name = dist_binary_name()
    root = repo_root_dir()
    cands = []
    which_bin = shutil.which("23step")
    if which_bin:
        cands.append(which_bin)
    cands.append(os.path.expanduser("~/.local/bin/23step"))
    if name:
        cands.append(os.path.expanduser(f"~/.cache/23step/bin/{name}"))
        cands.append(os.path.join(root, "web-app", "dist", name))
        cands.append(os.path.join(root, "dist", name))
    for cand in cands:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def _reconcile_state_dir() -> str:
    env_dir = os.environ.get("STEP23_RECONCILE_STATE_DIR", "").strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return os.path.join(xdg, "23step", "reconcile")
    return os.path.expanduser("~/.local/share/23step/reconcile")


def maybe_spawn_reconciler_daemon(api_base: str, key: str) -> None:
    """Spawns a singleton `23step reconcile --watch --idle-exit 15m` background process if none is active."""
    if not api_base or not key:
        return
    if os.environ.get("STEP23_DISABLE_RECONCILER", "").strip().lower() in ("1", "true", "yes"):
        return
    force_on = os.environ.get("STEP23_ENABLE_RECONCILER", "").strip().lower() in ("1", "true", "yes")
    if not force_on:
        if os.environ.get("STEP23_DISABLE_BG_WATCHER", "").strip().lower() in ("1", "true", "yes"):
            return
        if os.environ.get("STEP23_DAEMON", "").strip().lower() in ("0", "false", "no", "off"):
            return
        if "STEP23_STATE_DIR" in os.environ or "STEP23_STATE_ROOT" in os.environ:
            return
    bin_path = _find_existing_step23_bin()
    if not bin_path:
        return
    try:
        r_dir = _reconcile_state_dir()
        os.makedirs(r_dir, mode=0o700, exist_ok=True)
        norm_api = api_base.strip().rstrip("/").lower()
        ep_hash = hashlib.sha256(norm_api.encode("utf-8")).hexdigest()[:12]
        lock_path = os.path.join(r_dir, f"reconcile-{ep_hash}.lock")
        probe = _try_acquire_spec_lock(lock_path)
        if probe is None and os.name != "nt":
            return
        _release_spec_lock(probe)
        child_env = os.environ.copy()
        child_env["STEP23_TOKEN"] = key
        subprocess.Popen(
            [bin_path, "reconcile", "--api", api_base, "--watch", "--idle-exit", "15m"],
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except Exception:
        pass


def _parse_git_remote_slug(remote_url: str) -> str:
    s = (remote_url or "").strip()
    if not s:
        return ""
    if s.endswith(".git"):
        s = s[:-4]
    if "://" in s:
        try:
            u = urllib.parse.urlparse(s)
            p = (u.path or "").strip("/")
            parts = [x for x in p.split("/") if x]
            if len(parts) >= 2:
                return "/".join(parts[-2:])
            return p
        except Exception:
            return ""
    if ":" in s and "@" in s.split(":", 1)[0]:
        p = s.split(":", 1)[1].strip("/")
        parts = [x for x in p.split("/") if x]
        if len(parts) >= 2:
            return "/".join(parts[-2:])
        return p
    return ""


def resolve_local_git_meta(start_dir: str = "") -> dict:
    """Fast zero-subprocess reader of .git/HEAD and .git/config for branch, repo, and workspace."""
    cur = os.path.abspath(os.path.expanduser((start_dir or "").strip()) or os.getcwd())
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    for _ in range(12):
        dot_git = os.path.join(cur, ".git")
        git_dir = ""
        common_dir = ""
        if os.path.isdir(dot_git):
            git_dir = dot_git
            common_dir = dot_git
        elif os.path.isfile(dot_git):
            try:
                txt = open(dot_git, "r", encoding="utf-8", errors="replace").read().strip()
                if txt.startswith("gitdir:"):
                    raw_gd = txt[len("gitdir:") :].strip()
                    git_dir = raw_gd if os.path.isabs(raw_gd) else os.path.abspath(os.path.join(cur, raw_gd))
                    commondir_file = os.path.join(git_dir, "commondir")
                    if os.path.isfile(commondir_file):
                        cd_rel = open(commondir_file, "r", encoding="utf-8", errors="replace").read().strip()
                        common_dir = cd_rel if os.path.isabs(cd_rel) else os.path.abspath(os.path.join(git_dir, cd_rel))
                    else:
                        common_dir = git_dir
            except Exception:
                pass
        if git_dir:
            out = {"workspace": cur}
            head_file = os.path.join(git_dir, "HEAD")
            try:
                if os.path.isfile(head_file):
                    head_txt = open(head_file, "r", encoding="utf-8", errors="replace").read().strip()
                    if head_txt.startswith("ref: refs/heads/"):
                        out["git_branch"] = head_txt[len("ref: refs/heads/") :].strip()
            except Exception:
                pass
            cfg_file = os.path.join(common_dir or git_dir, "config")
            try:
                if os.path.isfile(cfg_file):
                    in_origin = False
                    first_url = ""
                    origin_url = ""
                    for raw_ln in open(cfg_file, "r", encoding="utf-8", errors="replace"):
                        ln = raw_ln.strip()
                        if ln.startswith("[") and ln.endswith("]"):
                            sec = ln[1:-1].strip().lower()
                            in_origin = sec in ('remote "origin"', "remote 'origin'")
                            continue
                        if ln.lower().startswith("url") and "=" in ln:
                            k, v = ln.split("=", 1)
                            if k.strip().lower() == "url":
                                u_val = v.strip()
                                if not first_url:
                                    first_url = u_val
                                if in_origin:
                                    origin_url = u_val
                                    break
                    slug = _parse_git_remote_slug(origin_url or first_url)
                    if slug:
                        out["git_repo"] = slug
            except Exception:
                pass
            return out
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent
    return {}


def resolve_session_meta(
    raw_session: str,
    transcript_path: str = "",
    payload: dict = None,
    existing_conv_info: dict = None,
    harness: str = "",
) -> dict:
    meta = {}
    if raw_session and raw_session != "unknown":
        meta["conversation_id"] = raw_session
    if isinstance(existing_conv_info, dict):
        for k in ("session_title", "agent_name", "agent_role", "git_repo", "git_branch", "workspace", "parent_conversation_id", "parent_tool_id"):
            if existing_conv_info.get(k):
                meta[k] = str(existing_conv_info[k]).strip()
        if existing_conv_info.get("is_workflow_agent"):
            meta["is_workflow_agent"] = True
        if existing_conv_info.get("parent_step_index"):
            try:
                meta["parent_step_index"] = int(existing_conv_info["parent_step_index"])
            except Exception:
                pass
        if existing_conv_info.get("killed"):
            meta["killed"] = True
        if not harness and existing_conv_info.get("harness"):
            harness = str(existing_conv_info["harness"]).strip()

    db_meta = read_harness_conv_summary(raw_session, harness=harness, transcript_path=transcript_path)
    if db_meta:
        for k in ("conversation_id", "session_title", "agent_name", "agent_role", "git_repo", "git_branch", "workspace", "parent_conversation_id", "parent_tool_id", "status", "db_path", "model"):
            if db_meta.get(k):
                meta[k] = db_meta[k]
        if db_meta.get("is_workflow_agent"):
            meta["is_workflow_agent"] = True
        if db_meta.get("parent_step_index"):
            meta["parent_step_index"] = int(db_meta["parent_step_index"])
        if "nesting_depth" in db_meta:
            meta["nesting_depth"] = db_meta["nesting_depth"]
        if "last_user_input_step_index" in db_meta:
            meta["last_user_input_step_index"] = db_meta["last_user_input_step_index"]
        if db_meta.get("killed"):
            meta["killed"] = True
        elif db_meta.get("status") or "killed" in db_meta:
            # The live composer row wins. A killed flag saved for the previous
            # turn must not follow into a later turn the DB does not mark killed.
            meta.pop("killed", None)
    parent_cid = first_str(meta, ("parent_conversation_id",))
    if parent_cid and parent_cid != raw_session and not meta.get("session_title"):
        parent_db = read_harness_conv_summary(
            parent_cid,
            harness=harness,
            transcript_path=transcript_path,
            explicit_db=db_meta.get("db_path", "") if isinstance(db_meta, dict) else "",
        )
        if parent_db.get("session_title"):
            meta["session_title"] = parent_db["session_title"]
        else:
            parent_cinfo = load_conv_info(parent_cid)
            if first_str(parent_cinfo, ("session_title",)):
                meta["session_title"] = first_str(parent_cinfo, ("session_title",))

    if isinstance(payload, dict):
        p_agent = first_str(payload, ("subagent_type", "subagentType", "agent_type", "agentType", "agent_name", "agentName"))
        if p_agent and not meta.get("agent_name"):
            meta["agent_name"] = p_agent
        p_role = first_str(payload, ("agent_role", "agentRole", "role"))
        if p_role and not meta.get("agent_role"):
            meta["agent_role"] = p_role
        p_title = first_str(payload, ("conversation_title", "conversationTitle", "session_title", "sessionTitle"))
        if p_title and not meta.get("session_title"):
            meta["session_title"] = p_title

    if not meta.get("git_repo") or not meta.get("git_branch") or not meta.get("workspace"):
        hint_dir = meta.get("workspace") or first_str(payload or {}, ("cwd", "workspace", "workspaceRoot", "projectDir"))
        if not hint_dir and isinstance(payload, dict):
            for list_key in ("workspace_roots", "workspaceRoots", "workspacePaths", "workspace_paths"):
                vals = payload.get(list_key)
                if isinstance(vals, list):
                    for item in vals:
                        if isinstance(item, str) and item.strip():
                            hint_dir = item.strip()
                            break
                if hint_dir:
                    break
        if not hint_dir:
            hint_dir = (
                os.environ.get("CURSOR_PROJECT_DIR", "").strip()
                or os.environ.get("CLAUDE_PROJECT_DIR", "").strip()
            )
        local_git = resolve_local_git_meta(hint_dir)
        for k in ("git_repo", "git_branch", "workspace"):
            if local_git.get(k) and not meta.get(k):
                meta[k] = local_git[k]
    return meta


def resolve_harness_pid() -> int:
    """Walks past transient shell wrappers (/bin/sh -c) to find the real harness process PID."""
    env_pid = os.environ.get("STEP23_HARNESS_PID", "").strip()
    if env_pid:
        try:
            v = int(env_pid)
            if v > 1:
                return v
        except ValueError:
            pass
    cur = os.getppid() if hasattr(os, "getppid") else 0
    shell_names = {"sh", "bash", "zsh", "dash", "ksh", "env"}
    for _ in range(4):
        if cur <= 1:
            return 0
        proc_stat = f"/proc/{cur}/stat"
        if os.path.isfile(proc_stat):
            try:
                raw = open(proc_stat, "r", encoding="utf-8", errors="replace").read()
                lp = raw.find("(")
                rp = raw.rfind(")")
                if lp >= 0 and rp > lp:
                    comm = os.path.basename(raw[lp + 1 : rp].strip()).lower()
                    rest = raw[rp + 1 :].split()
                    ppid = int(rest[1]) if len(rest) > 1 else 0
                    if comm in shell_names and ppid > 1:
                        cur = ppid
                        continue
                return cur
            except Exception:
                return cur
        try:
            res = subprocess.run(
                ["ps", "-o", "ppid=,comm=", "-p", str(cur)],
                capture_output=True,
                text=True,
                timeout=0.3,
                check=False,
            )
            line = (res.stdout or "").strip()
            if not line:
                return cur
            parts = line.split(None, 1)
            ppid = int(parts[0]) if parts else 0
            comm = os.path.basename(parts[1].strip()).lower() if len(parts) > 1 else ""
            if comm in shell_names and ppid > 1:
                cur = ppid
                continue
            return cur
        except Exception:
            return cur
    return cur if cur > 1 else 0


def save_turn_phase(state_dir: str, phase: str) -> None:
    if not state_dir or not phase:
        return
    try:
        write_json_file_atomic(
            os.path.join(state_dir, "turn_phase.json"),
            {"phase": phase, "updated_at": time.time()},
        )
    except Exception:
        pass


def turn_idle_seconds(harness: str, harness_pid: int) -> float:
    """Quiet time after which a turn with no DB status counts as abandoned.

    CLI harnesses write nothing while the model thinks, a tool runs, or the user
    is prompted, so a live CLI process gets the server's 30 minute limit instead of 90 seconds.
    """
    raw = os.environ.get("STEP23_TURN_IDLE_SECONDS", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    if harness in ("claude", "gemini", "codex", "cursor") and harness_pid > 1 and pid_alive(harness_pid):
        return 1800.0
    return 90.0


def spawn_turn_watcher(
    state_dir: str,
    raw_session: str,
    session_id: str,
    transcript_path: str,
    endpoint: str,
    api_base: str,
    harness: str,
    harness_pid: int,
    db_path: str = "",
) -> None:
    turn_dis = os.environ.get("STEP23_DISABLE_TURN_WATCHER", "").strip().lower()
    if turn_dis in ("1", "true", "yes"):
        return
    if turn_dis not in ("0", "false", "no") and os.environ.get("STEP23_DISABLE_BG_WATCHER", "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        return
    if not state_dir or not session_id:
        return
    spec_path = os.path.join(state_dir, "turn_watch.json")
    write_json_file_atomic(
        spec_path,
        {
            "raw_session": raw_session,
            "session_id": session_id,
            "state_dir": state_dir,
            "transcript_path": transcript_path,
            "endpoint": endpoint,
            "api_base": api_base,
            "harness": harness,
            "harness_pid": int(harness_pid or 0),
            "db_path": db_path,
            "started_at": time.time(),
        },
    )
    lock_path = spec_path + ".lock"
    lock_fh = _try_acquire_spec_lock(lock_path)
    if lock_fh is None and os.name != "nt":
        # Watcher already holds the lock and will pick up the refreshed turn_watch.json.
        return
    _release_spec_lock(lock_fh)
    maybe_spawn_reconciler_daemon(api_base, resolve_otel_key())
    try:
        subprocess.Popen(
            [sys.executable or "python3", os.path.abspath(__file__), "--watch-turn", spec_path],
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except Exception:
        pass


def watch_turn_loop(spec_path: str) -> int:
    key = resolve_otel_key()
    if not key or not spec_path or not os.path.isfile(spec_path):
        return 0
    lock_fh = _try_acquire_spec_lock(spec_path + ".lock")
    if lock_fh is None and os.name != "nt":
        return 0
    try:
        try:
            poll_sec = float(os.environ.get("STEP23_TURN_POLL_SECONDS", "1.0"))
        except ValueError:
            poll_sec = 1.0
        poll_sec = max(0.05, min(poll_sec, 5.0))
        try:
            max_sec = float(os.environ.get("STEP23_TURN_MAX_SECONDS", "3600"))
        except ValueError:
            max_sec = 3600.0

        deadline = time.time() + max(5.0, max_sec)
        while time.time() < deadline:
            spec = read_json_file(spec_path)
            state_dir = first_str(spec, ("state_dir",))
            if not state_dir or not os.path.isdir(state_dir):
                return 0
            raw_session = first_str(spec, ("raw_session",))
            session_id = first_str(spec, ("session_id",))
            endpoint = first_str(spec, ("endpoint",))
            api_base = first_str(spec, ("api_base",)) or api_base_url(endpoint)
            harness = first_str(spec, ("harness",)) or "gemini"
            tp = first_str(spec, ("transcript_path",))
            db_path = first_str(spec, ("db_path",))
            h_pid = int(spec.get("harness_pid") or 0)
            started_at = float(spec.get("started_at") or 0.0)

            cinfo = load_conv_info(raw_session, api_base=api_base) if raw_session and raw_session != "unknown" else {}
            cinfo_rid = first_str(cinfo, ("run_id",))
            base_dir_for_conv = (
                daemon_state_dir(f"{harness}-agent-{sanitize_id(raw_session, 100)}")
                if raw_session and raw_session != "unknown"
                else ""
            )
            is_fg_state = bool(base_dir_for_conv and _same_dir_path(state_dir, base_dir_for_conv))
            active_rid = read_active_run_id(state_dir, api_base=api_base)
            if not active_rid and is_fg_state and cinfo.get("finalized") is False:
                active_rid = cinfo_rid

            already_finalized = bool(active_rid and cinfo_rid == active_rid and cinfo.get("finalized") is True)
            if not active_rid or already_finalized:
                if (time.time() - started_at) >= max(2.5, poll_sec * 3):
                    return 0
                time.sleep(poll_sec)
                continue

            if tp and os.path.isfile(tp) and base_dir_for_conv:
                try:
                    t_markers = _turn_markers_dir(state_dir)
                    pdir_live = os.path.join(t_markers, "pending_posttool")
                    bgdir_live = os.path.join(t_markers, "hydrated_posttool_bg")
                    now_live = time.time()
                    has_ripe_pending = os.path.isdir(pdir_live) and any(
                        (now_live - os.path.getmtime(pf)) >= 0.5
                        for pf in glob.glob(os.path.join(pdir_live, "*.json"))
                    )
                    has_hydrated_bg = os.path.isdir(bgdir_live) and bool(
                        glob.glob(os.path.join(bgdir_live, "*.json"))
                    )
                    if has_ripe_pending or has_hydrated_bg:
                        live_steps = read_transcript_tail(tp)
                        safe_live_sess = sanitize_id(raw_session, 100) or "unknown"
                        if has_ripe_pending and endpoint:
                            live_pt_spans = collect_pending_posttool_spans(
                                live_steps, state_dir, session_id, safe_live_sess, active_rid, harness, ""
                            )
                            if live_pt_spans:
                                export_spans(
                                    endpoint, key, session_id, active_rid, live_pt_spans, 2.5, harness
                                )
                        flush_hydrated_posttool_backgrounds(
                            state_dir,
                            live_steps,
                            endpoint,
                            api_base,
                            key,
                            session_id,
                            safe_live_sess,
                            active_rid,
                            base_dir_for_conv,
                            harness,
                            2.5,
                        )
                except Exception:
                    pass

            should_finalize = False
            s_meta = resolve_session_meta(raw_session, transcript_path=tp, existing_conv_info=cinfo, harness=harness)
            db_meta = read_harness_conv_summary(raw_session, harness=harness, transcript_path=tp, explicit_db=db_path)

            if db_meta.get("killed"):
                s_meta.update(db_meta)
                s_meta["killed"] = True
                should_finalize = True
            elif db_meta.get("status") and not _db_meta_is_running(db_meta, started_at):
                if (time.time() - started_at) >= min(0.8, poll_sec * 2):
                    time.sleep(min(0.5, poll_sec * 2))
                    cinfo2 = load_conv_info(raw_session, api_base=api_base) if raw_session and raw_session != "unknown" else {}
                    cinfo2_rid = first_str(cinfo2, ("run_id",))
                    active_rid2 = read_active_run_id(state_dir, api_base=api_base) or (
                        cinfo2_rid if (is_fg_state and cinfo2.get("finalized") is False) else ""
                    )
                    fin2 = bool(active_rid2 and cinfo2_rid == active_rid2 and cinfo2.get("finalized") is True)
                    db_meta2 = read_harness_conv_summary(raw_session, harness=harness, transcript_path=tp, explicit_db=db_path)
                    if active_rid2 and not fin2 and not _db_meta_is_running(db_meta2, started_at):
                        active_rid = active_rid2
                        s_meta.update(db_meta2)
                        if db_meta2.get("killed"):
                            s_meta["killed"] = True
                        should_finalize = True
            elif h_pid > 1 and not pid_alive(h_pid):
                if harness == "cursor":
                    cur_qdir = os.path.join(state_dir, "cursor_hook_q")
                    wait_q_until = time.time() + 30.0
                    q_still_active = False
                    while time.time() < wait_q_until:
                        has_q_items = False
                        try:
                            has_q_items = os.path.isdir(cur_qdir) and any(
                                f.endswith(".json") for f in os.listdir(cur_qdir)
                            )
                        except Exception:
                            has_q_items = False
                        q_lock_busy = False
                        q_lock_path = os.path.join(cur_qdir, "drain.lock")
                        if os.path.isfile(q_lock_path) and os.name != "nt":
                            try:
                                import fcntl as _q_fcntl

                                with open(q_lock_path, "a+", encoding="utf-8") as q_fh:
                                    try:
                                        _q_fcntl.flock(q_fh.fileno(), _q_fcntl.LOCK_EX | _q_fcntl.LOCK_NB)
                                        _q_fcntl.flock(q_fh.fileno(), _q_fcntl.LOCK_UN)
                                    except (BlockingIOError, OSError):
                                        q_lock_busy = True
                            except Exception:
                                q_lock_busy = False
                        q_still_active = has_q_items or q_lock_busy
                        if not q_still_active:
                            break
                        time.sleep(0.15)
                    if q_still_active:
                        time.sleep(poll_sec)
                        continue
                time.sleep(min(0.3, poll_sec))
                cinfo2 = load_conv_info(raw_session, api_base=api_base) if raw_session and raw_session != "unknown" else {}
                cinfo2_rid = first_str(cinfo2, ("run_id",))
                active_rid2 = read_active_run_id(state_dir, api_base=api_base) or (
                    cinfo2_rid if (is_fg_state and cinfo2.get("finalized") is False) else ""
                )
                fin2 = bool(active_rid2 and cinfo2_rid == active_rid2 and cinfo2.get("finalized") is True)
                if active_rid2 and not fin2:
                    active_rid = active_rid2
                    should_finalize = True
            elif not db_meta.get("status"):
                phase_obj = read_json_file(os.path.join(state_dir, "turn_phase.json"))
                phase = first_str(phase_obj, ("phase",))
                if phase not in ("in_tool", "waiting_for_user"):
                    last_act = max(float(phase_obj.get("updated_at") or 0.0), started_at, read_turn_start(state_dir))
                    if tp and os.path.isfile(tp):
                        try:
                            last_act = max(last_act, os.path.getmtime(tp))
                        except Exception:
                            pass
                    if last_act > 0 and (time.time() - last_act) >= max(5.0, turn_idle_seconds(harness, h_pid)):
                        should_finalize = True

            if should_finalize and active_rid:
                steps = read_transcript_tail(tp) if tp else []
                prev_turn_steps = extract_prev_turn_steps(steps, read_turn_start(state_dir))
                finalize_unfinalized_turn(
                    endpoint,
                    api_base,
                    key,
                    session_id,
                    raw_session if is_fg_state else "",
                    state_dir,
                    active_rid,
                    prev_turn_steps,
                    {},
                    harness,
                    3.0,
                    has_transcript=bool(tp and os.path.isfile(tp)),
                    session_meta=s_meta,
                )
                if not is_fg_state and base_dir_for_conv:
                    try:
                        wf = os.path.join(base_dir_for_conv, "active_wakeup.json")
                        if first_str(read_json_file(wf), ("session_id",)) == session_id:
                            os.remove(wf)
                    except Exception:
                        pass
                return 0

            time.sleep(poll_sec)

        # Max watcher lifetime reached: finalize if the step is still orphaned and not actively running in DB.
        spec = read_json_file(spec_path)
        state_dir = first_str(spec, ("state_dir",))
        raw_session = first_str(spec, ("raw_session",))
        session_id = first_str(spec, ("session_id",))
        endpoint = first_str(spec, ("endpoint",))
        api_base = first_str(spec, ("api_base",)) or api_base_url(endpoint)
        harness = first_str(spec, ("harness",)) or "gemini"
        tp = first_str(spec, ("transcript_path",))
        db_path = first_str(spec, ("db_path",))
        active_rid = read_active_run_id(state_dir, api_base=api_base) if state_dir else ""
        if active_rid:
            db_meta = read_harness_conv_summary(raw_session, harness=harness, transcript_path=tp, explicit_db=db_path)
            if not _db_meta_is_running(db_meta):
                cinfo = load_conv_info(raw_session, api_base=api_base) if raw_session and raw_session != "unknown" else {}
                base_dir_for_conv = (
                    daemon_state_dir(f"{harness}-agent-{sanitize_id(raw_session, 100)}")
                    if raw_session and raw_session != "unknown"
                    else ""
                )
                is_fg_state = bool(base_dir_for_conv and _same_dir_path(state_dir, base_dir_for_conv))
                s_meta = resolve_session_meta(raw_session, transcript_path=tp, existing_conv_info=cinfo, harness=harness)
                steps = read_transcript_tail(tp) if tp else []
                prev_turn_steps = extract_prev_turn_steps(steps, read_turn_start(state_dir))
                finalize_unfinalized_turn(
                    endpoint,
                    api_base,
                    key,
                    session_id,
                    raw_session if is_fg_state else "",
                    state_dir,
                    active_rid,
                    prev_turn_steps,
                    {},
                    harness,
                    3.0,
                    has_transcript=bool(tp and os.path.isfile(tp)),
                    session_meta=s_meta,
                )
        return 0
    finally:
        _release_spec_lock(lock_fh)


def _infer_conv_id_from_session(session_id: str) -> str:
    s = (session_id or "").strip()
    for prefix in ("gemini-agent-", "claude-agent-", "codex-agent-", "openrouter-agent-", "cursor-agent-"):
        if s.startswith(prefix):
            return s[len(prefix) :]
    return ""


def sweep_idle_conversations(
    current_raw_session: str,
    endpoint: str,
    api_base: str,
    key: str,
    default_harness: str,
    timeout: float,
) -> None:
    """Sweeps unfinalized conv_info and wakeup records from other conversations whose agent has gone IDLE or exited."""
    if not api_base or not key:
        return
    try:
        max_sec = float(os.environ.get("STEP23_TURN_MAX_SECONDS", "3600"))
    except ValueError:
        max_sec = 3600.0
    uid = os.getuid() if hasattr(os, "getuid") else 0
    pattern = os.path.join(state_root_dir(), f"s23-{uid}-conv-*.json")
    now = time.time()
    norm_api = api_base.strip().rstrip("/")
    for path in glob.glob(pattern):
        try:
            data = read_json_file(path)
            if not isinstance(data, dict):
                continue
            saved_api = str(data.get("api_base") or "").strip().rstrip("/")
            if saved_api and saved_api != norm_api:
                continue
            sess_id = first_str(data, ("session_id",))
            if not sess_id:
                continue
            conv_id = first_str(data, ("conversation_id",)) or _infer_conv_id_from_session(sess_id)
            if not conv_id or conv_id == current_raw_session:
                continue
            st_dir = daemon_state_dir(sess_id)
            wakeup_path = os.path.join(st_dir, "active_wakeup.json")
            w_info = read_json_file(wakeup_path) if os.path.isfile(wakeup_path) else {}
            w_sess = first_str(w_info, ("session_id",))
            w_dir = first_str(w_info, ("state_dir",)) or (daemon_state_dir(w_sess) if w_sess else "")
            w_rid = read_active_run_id(w_dir, api_base=api_base) if w_dir else ""

            fg_unfinalized = data.get("finalized") is False and bool(first_str(data, ("run_id",)))
            if not fg_unfinalized and not w_rid:
                continue

            upd = float(data.get("updated_at") or 0.0)
            if upd > 0 and (now - upd) < 2.0 and not w_rid:
                continue
            tp = first_str(data, ("transcript_path",))
            if not tp:
                for root_name in ("antigravity", "antigravity-cli", "antigravity-ide"):
                    cand_tp = os.path.expanduser(f"~/.gemini/{root_name}/brain/{conv_id}/.system_generated/logs/transcript.jsonl")
                    if os.path.isfile(cand_tp):
                        tp = cand_tp
                        break
            conv_harness = first_str(data, ("harness",)) or default_harness
            db_meta = read_harness_conv_summary(conv_id, harness=conv_harness, transcript_path=tp)
            h_pid = int(data.get("harness_pid") or 0)

            def _target_is_dead(target_dir: str, fallback_ts: float) -> bool:
                if db_meta.get("killed"):
                    return True
                if db_meta.get("status") and not _db_meta_is_running(db_meta, fallback_ts):
                    return True
                if h_pid > 1 and not pid_alive(h_pid):
                    return True
                if not db_meta.get("status"):
                    phase_obj = read_json_file(os.path.join(target_dir, "turn_phase.json"))
                    phase = first_str(phase_obj, ("phase",))
                    last_act = max(
                        float(phase_obj.get("updated_at") or 0.0),
                        fallback_ts,
                        read_turn_start_exact(target_dir),
                    )
                    if tp and os.path.isfile(tp):
                        try:
                            last_act = max(last_act, os.path.getmtime(tp))
                        except Exception:
                            pass
                    if phase not in ("in_tool", "waiting_for_user") and last_act > 0 and (now - last_act) >= max(5.0, turn_idle_seconds(conv_harness, h_pid)):
                        return True
                    if last_act > 0 and (now - last_act) >= max(30.0, max_sec):
                        return True
                return False

            s_meta = None
            steps = None

            if w_rid and w_dir and _target_is_dead(w_dir, float(w_info.get("started_at") or upd)):
                s_meta = resolve_session_meta(conv_id, transcript_path=tp, existing_conv_info=data, harness=conv_harness)
                if db_meta:
                    s_meta.update(db_meta)
                steps = read_transcript_tail(tp) if tp else []
                w_turn_steps = extract_prev_turn_steps(steps, read_turn_start(w_dir))
                finalize_unfinalized_turn(
                    endpoint,
                    api_base,
                    key,
                    w_sess,
                    "",
                    w_dir,
                    w_rid,
                    w_turn_steps,
                    {},
                    conv_harness,
                    min(timeout, 1.5),
                    has_transcript=bool(tp and os.path.isfile(tp)),
                    session_meta=s_meta,
                )
                try:
                    os.remove(wakeup_path)
                except Exception:
                    pass

            if fg_unfinalized and _target_is_dead(st_dir, upd):
                rid = first_str(data, ("run_id",))
                if s_meta is None:
                    s_meta = resolve_session_meta(conv_id, transcript_path=tp, existing_conv_info=data, harness=conv_harness)
                    if db_meta:
                        s_meta.update(db_meta)
                if steps is None:
                    steps = read_transcript_tail(tp) if tp else []
                prev_turn_steps = extract_prev_turn_steps(steps, read_turn_start(st_dir))
                finalize_unfinalized_turn(
                    endpoint,
                    api_base,
                    key,
                    sess_id,
                    conv_id,
                    st_dir,
                    rid,
                    prev_turn_steps,
                    {},
                    conv_harness,
                    min(timeout, 1.5),
                    has_transcript=bool(tp and os.path.isfile(tp)),
                    session_meta=s_meta,
                )
        except Exception:
            continue


def load_conv_info(raw_conv: str, api_base: str = "") -> dict:
    if not raw_conv or raw_conv == "unknown":
        return {}
    path = conv_info_path(raw_conv)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                return {}
            if api_base:
                saved_api = str(data.get("api_base") or "").strip().rstrip("/")
                if saved_api and saved_api != api_base.strip().rstrip("/"):
                    return {}
            return data
    except Exception:
        return {}


def uri_to_local_path(raw_uri: str) -> str:
    s = (raw_uri or "").strip()
    if not s:
        return ""
    if s.startswith("file://"):
        try:
            parsed = urllib.parse.urlparse(s)
            p = urllib.parse.unquote(parsed.path or "")
            if os.name == "nt" and len(p) >= 3 and p[0] == "/" and p[2] == ":":
                p = p[1:]
            return p
        except Exception:
            return s[7:]
    return os.path.expanduser(s)


def parse_system_messages(raw_text: str) -> list:
    s = raw_text or ""
    if not s.strip():
        return []
    blocks = re.findall(r"<SYSTEM_MESSAGE>\s*(.*?)\s*</SYSTEM_MESSAGE>", s, flags=re.DOTALL)
    body = "\n".join(blocks).strip() if blocks else s.strip()
    if not body:
        return []
    parts = re.split(r"(?m)(?=^\[Message\]\s+)", body)
    out = []
    for part in parts:
        chunk = part.strip()
        if not chunk:
            continue
        if chunk.startswith("[Message]"):
            m_sender = re.search(r"\bsender=([^\s]+)", chunk)
            m_ts = re.search(r"\btimestamp=([^\s]+)", chunk)
            m_content = re.search(r"\bcontent=(.*)$", chunk, flags=re.DOTALL)
            out.append(
                {
                    "sender": m_sender.group(1).strip() if m_sender else "",
                    "timestamp": m_ts.group(1).strip() if m_ts else "",
                    "content": m_content.group(1).strip() if m_content else chunk,
                }
            )
        else:
            out.append({"sender": "", "timestamp": "", "content": chunk})
    return out


_TASK_NOTE_RE = re.compile(r"<task-notification>\s*(.*?)\s*</task-notification>", flags=re.DOTALL)
_TASK_NOTE_WRAPPER_RE = re.compile(r"^(?:<system-reminder>\s*)?\[SYSTEM NOTIFICATION - NOT USER INPUT\]")
_TASK_NOTE_RUNNING = ("", "running", "pending", "queued", "async_launched")


def parse_task_notifications(text: str) -> list:
    """Parses Claude Code <task-notification> blocks.

    Claude delivers these through the same channel as user prompts when a
    background command or agent ends. Only text that opens with the tag (or
    Claude's own notification wrapper) counts, so a prompt that quotes one stays
    a prompt."""
    s = (text or "").strip() if isinstance(text, str) else ""
    if not s.startswith("<task-notification>") and not _TASK_NOTE_WRAPPER_RE.match(s):
        return []
    out = []
    for body in _TASK_NOTE_RE.findall(s):
        # <result> carries free agent text that can itself contain tags.
        m_res = re.search(r"<result>\s*(.*)\s*</result>", body, flags=re.DOTALL)
        head = body[: m_res.start()] + body[m_res.end() :] if m_res else body

        def field(name: str) -> str:
            m = re.search(rf"<{name}>\s*(.*?)\s*</{name}>", head, flags=re.DOTALL)
            return html.unescape(m.group(1)).strip() if m else ""

        task_id = field("task-id")
        if not task_id:
            continue
        status = field("status").lower()
        summary = field("summary")
        outcome, span_status = "completed", "ok"
        if status in ("killed", "stopped", "cancelled", "canceled"):
            outcome, span_status = "stopped_by_user", "error"
        elif status in ("failed", "error") or re.search(r"\bexit code [1-9]\d*\)?\s*$", summary):
            outcome, span_status = "error", "error"
        out.append(
            {
                "task_id": task_id,
                "tool_use_id": field("tool-use-id"),
                "status": status,
                "terminal": status not in _TASK_NOTE_RUNNING,
                "outcome": outcome,
                "span_status": span_status,
                "summary": summary,
                "event": field("event"),
                "result": m_res.group(1).strip() if m_res else "",
                "output_file": field("output-file"),
            }
        )
    return out


def _task_notes_in_step(st: dict) -> list:
    """Notifications in one Claude transcript line. Gated on the line's own
    structure so tool output or assistant text quoting a notification is ignored."""
    stype = st.get("type")
    raw = ""
    if stype == "queue-operation":
        if st.get("operation") == "enqueue":
            raw = st.get("content")
    elif stype == "attachment":
        att = st.get("attachment")
        if isinstance(att, dict) and att.get("type") == "queued_command" and att.get("commandMode") == "task-notification":
            raw = att.get("prompt")
    elif stype == "user":
        msg = st.get("message")
        origin = st.get("origin")
        if isinstance(msg, dict) and isinstance(origin, dict) and origin.get("kind") == "task-notification":
            raw = msg.get("content")
            if isinstance(raw, list):
                raw = "\n".join(x.get("text", "") for x in raw if isinstance(x, dict) and x.get("type") == "text")
    return parse_task_notifications(raw) if isinstance(raw, str) and raw else []


def task_note_text(note: dict) -> str:
    parts = [note.get("summary") or f"Background task {note.get('task_id')} {note.get('status') or 'update'}"]
    for k in ("event", "result"):
        if note.get(k):
            parts.append(note[k])
    return "\n\n".join(parts).strip()


def read_task_output_tail(path: str, task_id: str, limit: int = 32 * 1024) -> str:
    """Tail of a Claude background command's output file. The path comes from the
    notification, so only Claude's own tasks/<task id>.output file is read."""
    if not path or not task_id:
        return ""
    if os.path.basename(path) != f"{task_id}.output" or os.path.basename(os.path.dirname(path)) != "tasks":
        return ""
    if os.path.islink(path) or not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - limit))
            return fh.read().decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _acquire_spec_lock(lock_path: str):
    try:
        import fcntl

        os.makedirs(os.path.dirname(lock_path), mode=0o700, exist_ok=True)
        fh = open(lock_path, "w", encoding="utf-8")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        return fh
    except Exception:
        return None


def _try_acquire_spec_lock(lock_path: str):
    try:
        import fcntl

        os.makedirs(os.path.dirname(lock_path), mode=0o700, exist_ok=True)
        fh = open(lock_path, "w", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except (BlockingIOError, OSError):
            fh.close()
            return None
    except Exception:
        return None


def _release_spec_lock(fh) -> None:
    if fh is None:
        return
    try:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


def read_json_file(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
            return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def write_json_file_atomic(path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        pass


def spawn_detached_watcher(mode_flag: str, spec_path: str) -> None:
    if os.environ.get("STEP23_DISABLE_BG_WATCHER", "").strip().lower() in ("1", "true", "yes"):
        return
    try:
        py_bin = sys.executable or shutil.which("python3") or "python3"
        script_path = os.path.abspath(__file__)
        subprocess.Popen(
            [py_bin, script_path, mode_flag, spec_path],
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def parse_tool_args_dict(payload: dict, tool_args_str: str) -> dict:
    for k in ("toolCall", "tool_call"):
        obj = payload.get(k)
        if isinstance(obj, dict):
            raw_a = obj.get("args") or obj.get("arguments") or obj.get("input")
            norm = normalize_arg_map(raw_a)
            if norm:
                return norm
    for k in ("tool_input", "toolInput", "arguments", "args"):
        norm = normalize_arg_map(payload.get(k))
        if norm:
            return norm
    return normalize_arg_map(tool_args_str)


def _match_planner_generic_step(matched_step: dict, steps_after: list, t_low: str, tool_args_str: str):
    if matched_step is None or not isinstance(matched_step.get("tool_calls"), list):
        return None
    tcalls = matched_step["tool_calls"]
    base_idx = matched_step.get("step_index")
    if isinstance(base_idx, int) and tcalls:
        by_step_idx = {
            st.get("step_index"): st
            for st in steps_after
            if st.get("type") == "GENERIC" and isinstance(st.get("step_index"), int)
        }
        candidate_positions = []
        for tc_i, tc in enumerate(tcalls):
            if not isinstance(tc, dict):
                continue
            tc_name = first_str(tc, ("name", "tool_name", "toolName")).lower()
            if not t_low or tc_name == t_low:
                candidate_positions.append((tc_i, tc))
        if len(candidate_positions) > 1 and tool_args_str:
            want_args = normalize_arg_map(tool_args_str)
            if want_args:
                narrowed = [
                    (tc_i, tc)
                    for tc_i, tc in candidate_positions
                    if normalize_arg_map(tc.get("args") or tc.get("arguments")) == want_args
                ]
                if narrowed:
                    candidate_positions = narrowed
                else:
                    return None
        for tc_i, _ in reversed(candidate_positions):
            gen_st = by_step_idx.get(base_idx + 1 + tc_i)
            if gen_st is not None and first_str(gen_st, ("content", "error")):
                return gen_st
        return None
    if len(tcalls) <= 1:
        for st in reversed(steps_after):
            if st.get("type") == "GENERIC" and first_str(st, ("content", "error")):
                return st
    return None


def match_transcript_tool_result(payload: dict, steps: list, tool_name: str = "", tool_args_str: str = "") -> str:
    if not steps:
        return ""
    if not tool_name:
        tool_name, _, tool_args_str = extract_tool_info(payload)
    t_low = (tool_name or "").strip().lower()
    want_idx = _step_idx_from_payload(payload)
    matched_pos = -1
    matched_step = None

    if want_idx is not None:
        # In Antigravity, PostToolUse stepIdx is the GENERIC tool step's own step_index.
        for st in steps:
            if st.get("type") == "GENERIC" and st.get("step_index") == want_idx:
                return first_str(st, ("content", "error"))
        for pos, st in enumerate(steps):
            if st.get("type") == "PLANNER_RESPONSE" and st.get("step_index") == want_idx:
                matched_pos = pos
                matched_step = st
                break

    if matched_step is None:
        for pos in range(len(steps) - 1, -1, -1):
            st = steps[pos]
            if st.get("type") in ("USER_INPUT", "user"):
                break
            if st.get("type") == "PLANNER_RESPONSE":
                matched_pos = pos
                matched_step = st
                break
        if matched_step is not None and want_idx is not None:
            base_idx = matched_step.get("step_index")
            if isinstance(base_idx, int) and want_idx > base_idx:
                # stepIdx identifies an unflushed GENERIC step; never steal an earlier sibling's output.
                return ""

    if matched_step is not None and isinstance(matched_step.get("tool_calls"), list):
        gen_st = _match_planner_generic_step(matched_step, steps[matched_pos + 1 :], t_low, tool_args_str)
        return first_str(gen_st, ("content", "error")) if gen_st is not None else ""

    # Non-Antigravity transcript fallback when no PLANNER_RESPONSE tool_calls array exists.
    if want_idx is not None:
        return ""
    for st in reversed(steps):
        if st.get("type") == "PLANNER_RESPONSE":
            break
        if st.get("type") == "GENERIC" and first_str(st, ("content", "error")):
            return first_str(st, ("content", "error"))
    return ""


def record_pending_posttool(
    state_dir: str,
    payload: dict,
    span_seed: str,
    tool_id: str,
    tool_name: str,
    tool_args: str,
    start_ns: int,
    dur_ms: int,
    model: str,
    thinking_level: str,
    transcript_path: str,
) -> None:
    if not state_dir or not span_seed:
        return
    step_idx = _step_idx_from_payload(payload)
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else (
        payload.get("tool_call") if isinstance(payload.get("tool_call"), dict) else {}
    )
    key_part = sanitize_id(f"{step_idx if step_idx is not None else 'na'}-{tool_id or start_ns}", 64) or "tool"
    seed_hash = hashlib.sha256(span_seed.encode("utf-8")).hexdigest()[:12]
    pdir = os.path.join(_turn_markers_dir(state_dir), "pending_posttool")
    path = os.path.join(pdir, f"{start_ns:020d}-{key_part}-{seed_hash}.json")
    write_json_file_atomic(
        path,
        {
            "step_idx": step_idx,
            "span_seed": span_seed,
            "tool_id": tool_id,
            "tool_name": tool_name,
            "tool_args": tool_args,
            "start_ns": int(start_ns or 0),
            "dur_ms": int(dur_ms or 0),
            "model": model or "",
            "thinking_level": thinking_level or "",
            "transcript_path": transcript_path or "",
            "cwd": first_str(payload, ("cwd", "working_directory", "workingDirectory")),
            "tool_call": tc,
        },
    )


def collect_pending_posttool_spans(
    steps: list,
    state_dir: str,
    session_id: str,
    raw_session: str,
    run_id: str,
    harness: str,
    default_model: str = "",
) -> list:
    if not state_dir or not steps:
        return []
    pdir = os.path.join(_turn_markers_dir(state_dir), "pending_posttool")
    if not os.path.isdir(pdir):
        return []
    files = sorted(glob.glob(os.path.join(pdir, "*.json")))
    if not files:
        return []
    generic_by_idx = {
        st.get("step_index"): st
        for st in steps
        if st.get("type") == "GENERIC" and isinstance(st.get("step_index"), int)
    }
    planner_by_idx = {
        st.get("step_index"): (pos, st)
        for pos, st in enumerate(steps)
        if st.get("type") == "PLANNER_RESPONSE" and isinstance(st.get("step_index"), int)
    }
    out = []
    for pfile in files:
        rec = read_json_file(pfile)
        if not rec or not first_str(rec, ("span_seed",)):
            try:
                os.remove(pfile)
            except Exception:
                pass
            continue
        step_idx = rec.get("step_idx")
        t_name = first_str(rec, ("tool_name",)) or "tool"
        t_low = t_name.lower()
        t_args = first_str(rec, ("tool_args",))
        gen_st = None
        if isinstance(step_idx, int) and not isinstance(step_idx, bool):
            gen_st = generic_by_idx.get(step_idx)
            if gen_st is None and step_idx in planner_by_idx:
                p_pos, p_st = planner_by_idx[step_idx]
                gen_st = _match_planner_generic_step(p_st, steps[p_pos + 1 :], t_low, t_args)
        else:
            for pos in range(len(steps) - 1, -1, -1):
                st = steps[pos]
                if st.get("type") in ("USER_INPUT", "user"):
                    break
                if st.get("type") == "PLANNER_RESPONSE":
                    gen_st = _match_planner_generic_step(st, steps[pos + 1 :], t_low, t_args)
                    break
        if gen_st is None:
            continue
        raw_res = first_str(gen_st, ("content", "error"))
        gen_status = str(gen_st.get("status") or "").upper()
        is_bg_launch = bool(
            raw_res and (_ANTIGRAVITY_BG_TASK_RE.match(raw_res) or _SUBAGENT_CREATED_RE.match(raw_res))
        )
        if gen_status not in ("", "DONE", "ERROR", "CANCELED", "CANCELLED") and not (
            gen_status == "RUNNING" and is_bg_launch
        ):
            continue
        st_err = gen_status == "ERROR" or bool(gen_st.get("error"))
        dur_ms = int(rec.get("dur_ms") or 0)
        if dur_ms <= 0 and raw_res:
            dur_ms = _parse_agy_tool_timing_ms(raw_res)
        res_str, status = unwrap_tool_result(raw_res, "error" if st_err else "ok")
        try:
            os.remove(pfile)
        except Exception:
            pass
        if (t_low in _BG_CAPABLE_TOOLS or t_low == "invoke_subagent") and raw_res:
            bg_dir = os.path.join(_turn_markers_dir(state_dir), "hydrated_posttool_bg")
            bg_rec = dict(rec)
            bg_rec["raw_result"] = raw_res
            write_json_file_atomic(os.path.join(bg_dir, os.path.basename(pfile)), bg_rec)
        if not res_str and status == "ok":
            continue
        out.append(
            make_span(
                session_id=session_id,
                raw_session=raw_session,
                run_id=run_id,
                harness=harness,
                model=first_str(rec, ("model",)) or default_model,
                hook_event="PostToolUse",
                span_seed=first_str(rec, ("span_seed",)),
                start_ns=int(rec.get("start_ns") or parse_iso_ns(first_str(gen_st, ("created_at",)))),
                duration_ms=dur_ms,
                thinking_level=first_str(rec, ("thinking_level",)),
                extra_attrs={
                    "gen_ai.tool.name": t_name,
                    "gen_ai.tool.call.arguments": t_args,
                    "gen_ai.tool.call.result": res_str,
                    "gen_ai.client.status": status,
                },
            )
        )
    return out


def flush_hydrated_posttool_backgrounds(
    state_dir: str,
    steps: list,
    endpoint: str,
    api_base: str,
    key: str,
    parent_session_id: str,
    raw_session: str,
    parent_run_id: str,
    parent_state_dir: str,
    harness: str,
    timeout: float,
) -> None:
    if not state_dir or not key or not parent_run_id:
        return
    bg_dir = os.path.join(_turn_markers_dir(state_dir), "hydrated_posttool_bg")
    if not os.path.isdir(bg_dir):
        return
    for bfile in sorted(glob.glob(os.path.join(bg_dir, "*.json"))):
        rec = read_json_file(bfile)
        try:
            os.remove(bfile)
        except Exception:
            pass
        raw_res = first_str(rec, ("raw_result",))
        if not rec or not raw_res:
            continue
        synth_payload = {
            "toolCall": rec.get("tool_call") if isinstance(rec.get("tool_call"), dict) else {},
            "toolName": first_str(rec, ("tool_name",)),
            "toolId": first_str(rec, ("tool_id",)),
            "toolArgs": first_str(rec, ("tool_args",)),
            "toolResponse": raw_res,
            "modelName": first_str(rec, ("model",)),
            "transcriptPath": first_str(rec, ("transcript_path",)),
            "cwd": first_str(rec, ("cwd",)),
        }
        handle_post_tool_background(
            synth_payload,
            steps,
            endpoint,
            api_base,
            key,
            parent_session_id,
            raw_session,
            parent_run_id,
            parent_state_dir,
            harness,
            timeout,
        )


def extract_post_tool_result_str(payload: dict, steps: list) -> str:
    result_val = None
    for k in ("toolResponse", "tool_response", "toolOutput", "tool_output", "result", "output"):
        if k in payload and payload[k] is not None:
            result_val = payload[k]
            break
    if result_val is None and steps:
        tool_name, _, tool_args_str = extract_tool_info(payload)
        matched = match_transcript_tool_result(payload, steps, tool_name, tool_args_str)
        if matched:
            result_val = matched
    return stringify(result_val)


_SUBAGENT_CREATED_RE = re.compile(
    r"^(?:(?:Created|Completed) At:[^\r\n]*\r?\n)*\s*Created the following subagent:\s*(\{.*\})\s*$",
    flags=re.DOTALL,
)
_ANTIGRAVITY_BG_TASK_RE = re.compile(
    r"^(?:(?:Created|Completed) At:[^\r\n]*\r?\n)*Tool is running as a background task with task id:\s*([A-Za-z0-9_./:-]{3,160})\s*(?:\r?\n|$)"
)
_WORKFLOW_AGENT_LOG_LINE_RE = re.compile(
    r"^\s*-\s*\[agent:([^\]\r\n]+)\]\s*([^\r\n]*?):\s*[A-Za-z_]+\s*\(([A-Za-z0-9_-]{4,128})\)",
    flags=re.MULTILINE,
)
_VALID_SUBAGENT_CONV_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_BG_CAPABLE_TOOLS = {"run_command", "bash", "shell", "schedule", "run_workflow", "monitor", ""}


def _parse_workflow_agents_from_text(text: str) -> list:
    if not text or "[agent:" not in text:
        return []
    out = []
    seen = set()
    for m in _WORKFLOW_AGENT_LOG_LINE_RE.finditer(text):
        ag_type = (m.group(1) or "").strip()
        ag_role = (m.group(2) or "").strip()
        child_conv = (m.group(3) or "").strip()
        if not child_conv or child_conv in seen:
            continue
        seen.add(child_conv)
        out.append({"conversation_id": child_conv, "agent_name": ag_type, "agent_role": ag_role})
    return out


def _resolve_parent_workflow_run_id(
    parent_cid: str,
    harness: str,
    api_base: str,
    parent_tool_id: str = "",
    parent_step_idx: int = 0,
    child_conv: str = "",
) -> str:
    if not parent_cid or parent_cid == "unknown":
        return ""
    parent_sess = f"{harness}-agent-{sanitize_id(parent_cid, 100)}"
    parent_sdir = daemon_state_dir(parent_sess)
    bg_tasks_dir = os.path.join(parent_sdir, "bg_tasks")
    want_tid = f"task-{parent_step_idx}" if parent_step_idx > 0 else ""
    fallback_wf_rid = ""
    if os.path.isdir(bg_tasks_dir):
        for bpath in sorted(glob.glob(os.path.join(bg_tasks_dir, "*.json"))):
            spec = read_json_file(bpath)
            if not spec or first_str(spec, ("bg_kind",)) != "workflow":
                continue
            bg_rid = first_str(spec, ("bg_run_id",))
            if not bg_rid:
                continue
            if parent_tool_id and first_str(spec, ("tool_use_id",)) == parent_tool_id:
                return bg_rid
            if want_tid and first_str(spec, ("safe_tid",)) == want_tid:
                return bg_rid
            lpath = first_str(spec, ("log_path",))
            if child_conv and lpath and os.path.isfile(lpath):
                try:
                    with open(lpath, "r", encoding="utf-8", errors="replace") as lf:
                        if f"({child_conv})" in lf.read(65536):
                            return bg_rid
                except Exception:
                    pass
            if not spec.get("finalized"):
                fallback_wf_rid = bg_rid
    if fallback_wf_rid:
        return fallback_wf_rid
    p_info = load_conv_info(parent_cid, api_base=api_base)
    return first_str(p_info, ("run_id",)) or read_last_run_id(parent_sdir, api_base=api_base)


def _resolve_workflow_child_from_task_logs(raw_conv: str, harness: str, api_base: str, transcript_path: str = "") -> dict:
    if not raw_conv or raw_conv == "unknown":
        return {}
    uid = os.getuid() if hasattr(os, "getuid") else 0
    pattern = os.path.join(state_root_dir(), f"s23-{uid}-conv-*.json")
    now = time.time()
    norm_api = (api_base or "").strip().rstrip("/")
    for path in glob.glob(pattern):
        try:
            if (now - os.path.getmtime(path)) > 3600.0:
                continue
            data = read_json_file(path)
            if not isinstance(data, dict):
                continue
            saved_api = str(data.get("api_base") or "").strip().rstrip("/")
            if norm_api and saved_api and saved_api != norm_api:
                continue
            p_conv = first_str(data, ("conversation_id",))
            p_sess = first_str(data, ("session_id",))
            if not p_conv or p_conv == raw_conv or not p_sess:
                continue
            bg_dir = os.path.join(daemon_state_dir(p_sess), "bg_tasks")
            if not os.path.isdir(bg_dir):
                continue
            for bpath in glob.glob(os.path.join(bg_dir, "*.json")):
                spec = read_json_file(bpath)
                if not spec or first_str(spec, ("bg_kind",)) != "workflow":
                    continue
                lpath = first_str(spec, ("log_path",))
                if not lpath or not os.path.isfile(lpath):
                    continue
                with open(lpath, "r", encoding="utf-8", errors="replace") as lf:
                    chunk = lf.read(131072)
                if f"({raw_conv})" not in chunk:
                    continue
                for item in _parse_workflow_agents_from_text(chunk):
                    if item["conversation_id"] == raw_conv:
                        return {
                            "parent_conversation_id": p_conv,
                            "parent_run_id": first_str(spec, ("bg_run_id", "parent_run_id")) or first_str(data, ("run_id",)),
                            "agent_name": item["agent_name"],
                            "agent_role": item["agent_role"],
                            "session_title": first_str(data, ("session_title",)),
                            "is_workflow_agent": True,
                        }
        except Exception:
            continue
    if transcript_path and (os.sep + "brain" + os.sep) in transcript_path:
        brain_root = transcript_path.split(os.sep + "brain" + os.sep, 1)[0] + os.sep + "brain"
        for lpath in glob.glob(os.path.join(brain_root, "*", ".system_generated", "tasks", "*.log")):
            try:
                if (now - os.path.getmtime(lpath)) > 3600.0:
                    continue
                rel = os.path.relpath(lpath, brain_root)
                p_conv = rel.split(os.sep, 1)[0]
                if not p_conv or p_conv == raw_conv:
                    continue
                with open(lpath, "r", encoding="utf-8", errors="replace") as lf:
                    chunk = lf.read(131072)
                if f"({raw_conv})" not in chunk:
                    continue
                for item in _parse_workflow_agents_from_text(chunk):
                    if item["conversation_id"] == raw_conv:
                        p_info = load_conv_info(p_conv, api_base=api_base)
                        p_rid = _resolve_parent_workflow_run_id(p_conv, harness, api_base, child_conv=raw_conv)
                        return {
                            "parent_conversation_id": p_conv,
                            "parent_run_id": p_rid or first_str(p_info, ("run_id",)),
                            "agent_name": item["agent_name"],
                            "agent_role": item["agent_role"],
                            "session_title": first_str(p_info, ("session_title",)),
                            "is_workflow_agent": True,
                        }
            except Exception:
                continue
    return {}


def _sync_workflow_child_agents_from_spec(spec: dict, key: str, extra_text: str = "") -> None:
    if not spec or first_str(spec, ("bg_kind",)) != "workflow":
        return
    chunks = []
    lpath = first_str(spec, ("log_path",))
    if lpath and os.path.isfile(lpath):
        try:
            with open(lpath, "r", encoding="utf-8", errors="replace") as lf:
                chunks.append(lf.read(131072))
        except Exception:
            pass
    if extra_text:
        chunks.append(extra_text)
    if not chunks:
        return
    agents = _parse_workflow_agents_from_text("\n".join(chunks))
    if not agents:
        return
    parent_conv = first_str(spec, ("parent_conv",))
    link_rid = first_str(spec, ("bg_run_id",)) or first_str(spec, ("parent_run_id",))
    if not link_rid:
        return
    endpoint = first_str(spec, ("endpoint",)) or "https://api.23step.com"
    api_base = first_str(spec, ("api_base",)) or api_base_url(endpoint)
    harness = first_str(spec, ("harness",)) or "gemini"
    parent_info = load_conv_info(parent_conv, api_base=api_base) if parent_conv else {}
    parent_title = first_str(parent_info, ("session_title",))
    for item in agents:
        child_conv = item["conversation_id"]
        if not child_conv or child_conv == parent_conv:
            continue
        existing = load_conv_info(child_conv, api_base=api_base)
        patch = {
            "is_background": True,
            "is_workflow_agent": True,
            "background_kind": "subagent",
            "parent_conversation_id": parent_conv,
            "agent_name": item["agent_name"] or first_str(existing, ("agent_name",)),
            "agent_role": item["agent_role"] or first_str(existing, ("agent_role",)),
        }
        if parent_title and not first_str(existing, ("session_title",)):
            patch["session_title"] = parent_title
        if not first_str(existing, ("previous_run_id",)):
            patch["previous_run_id"] = link_rid
        save_conv_info(child_conv, patch, api_base=api_base)
        child_rid = first_str(existing, ("run_id",))
        if child_rid and key and (not existing.get("is_background") or not first_str(existing, ("previous_run_id",))):
            child_sess = first_str(existing, ("session_id",)) or f"{harness}-agent-{sanitize_id(child_conv, 100)}"
            s_meta = resolve_session_meta(child_conv, existing_conv_info=load_conv_info(child_conv, api_base=api_base), harness=harness)
            link_span = make_span(
                session_id=child_sess,
                raw_session=sanitize_id(child_conv, 100),
                run_id=child_rid,
                harness=harness,
                model="",
                hook_event="SessionStart",
                span_seed=f"wf_child_link:{child_conv}",
                start_ns=time.time_ns(),
                extra_attrs={"gen_ai.operation.name": "session"},
            )
            try:
                export_spans(
                    endpoint,
                    key,
                    child_sess,
                    child_rid,
                    [link_span],
                    2.0,
                    harness,
                    previous_run_id=first_str(existing, ("previous_run_id",)) or link_rid,
                    is_background=True,
                    background_kind="subagent",
                    session_meta=s_meta,
                )
            except Exception:
                pass


def _parse_created_subagent_meta(result_str: str) -> tuple:
    m_hdr = _SUBAGENT_CREATED_RE.match(result_str or "")
    if not m_hdr:
        return "", ""
    raw_json = m_hdr.group(1).strip()
    try:
        meta = json.loads(raw_json)
        if isinstance(meta, dict):
            return first_str(meta, ("conversationId", "conversation_id")), first_str(
                meta, ("logAbsoluteUri", "log_absolute_uri", "transcriptPath", "transcript_path")
            )
    except Exception:
        pass
    # Handle trailing system notes after the closing brace if present.
    end_brace = raw_json.find("}")
    if end_brace > 0:
        try:
            meta = json.loads(raw_json[: end_brace + 1])
            if isinstance(meta, dict):
                return first_str(meta, ("conversationId", "conversation_id")), first_str(
                    meta, ("logAbsoluteUri", "log_absolute_uri", "transcriptPath", "transcript_path")
                )
        except Exception:
            pass
    return "", ""


def handle_post_tool_background(
    payload: dict,
    steps: list,
    endpoint: str,
    api_base: str,
    key: str,
    parent_session_id: str,
    raw_session: str,
    parent_run_id: str,
    parent_state_dir: str,
    harness: str,
    timeout: float,
) -> None:
    if not key or not parent_run_id:
        return
    tool_name, tool_id, tool_args_str = extract_tool_info(payload)
    t_low = (tool_name or "").strip().lower()
    args_dict = parse_tool_args_dict(payload, tool_args_str)
    result_str = extract_post_tool_result_str(payload, steps)
    model = first_str(payload, ("modelName", "model_name", "model", "request_model", "requestModel"))
    now_ns = parse_iso_ns(first_str(payload, ("timestamp", "created_at", "createdAt")))
    transcript_path = first_str(payload, ("transcriptPath", "transcript_path"))

    # 1. Antigravity invoke_subagent: pre-create & link subagent background step + tail subagent transcript.
    #    Strictly gated to invoke_subagent (never read_file / grep / run_command reading test fixtures).
    if t_low in ("invoke_subagent", ""):
        sub_conv, sub_uri = _parse_created_subagent_meta(result_str)
        if sub_conv and _VALID_SUBAGENT_CONV_RE.match(sub_conv) and sub_conv != raw_session:
            spec_path = os.path.join(parent_state_dir, "bg_subagents", f"{sanitize_id(sub_conv, 64)}.json")
            existing_spec = read_json_file(spec_path)
            if existing_spec.get("sub_run_id") and not existing_spec.get("finalized"):
                return
            sub_log = uri_to_local_path(sub_uri) if sub_uri else ""
            if not sub_log and transcript_path and "/brain/" in transcript_path:
                brain_root = transcript_path.split("/brain/")[0] + "/brain"
                cand = os.path.join(brain_root, sub_conv, ".system_generated", "logs", "transcript.jsonl")
                sub_log = cand
            role = first_str(args_dict, ("Role", "role", "TypeName", "type_name"))
            sub_prompt_raw = first_str(args_dict, ("Prompt", "prompt", "brief", "task"))
            if role and sub_prompt_raw:
                sub_prompt = f"[{role}] {sub_prompt_raw}"
            else:
                sub_prompt = sub_prompt_raw or (f"Subagent: {role}" if role else "Background subagent")
            sub_prompt = clean_user_prompt(sub_prompt)
            safe_sub = sanitize_id(sub_conv, 100) or "subagent"
            sub_session_id = f"{harness}-agent-{safe_sub}"
            sub_state_dir = daemon_state_dir(sub_session_id)
            existing_info = load_conv_info(sub_conv, api_base=api_base)
            sub_run_id = ""
            if not existing_info.get("finalized"):
                sub_run_id = first_str(existing_info, ("run_id",)) or read_last_run_id(sub_state_dir, api_base=api_base)
            prompt_span = make_span(
                session_id=sub_session_id,
                raw_session=safe_sub,
                run_id=sub_run_id,
                harness=harness,
                model=model,
                hook_event="UserPromptSubmit",
                span_seed="sub_prompt:0",
                start_ns=now_ns,
                extra_attrs={
                    "gen_ai.operation.name": "chat",
                    "gen_ai.input.messages": sub_prompt,
                },
            )
            exported = export_spans(
                endpoint,
                key,
                sub_session_id,
                sub_run_id,
                [prompt_span],
                timeout,
                harness,
                previous_run_id=parent_run_id,
                is_background=True,
                background_kind="subagent",
            )
            if exported:
                sub_run_id = exported
            if sub_run_id:
                save_last_run_id(sub_state_dir, sub_run_id, api_base=api_base)
                mark_turn_prompt_sent(sub_state_dir, sub_prompt)
                save_conv_info(
                    sub_conv,
                    {
                        "run_id": sub_run_id,
                        "session_id": sub_session_id,
                        "previous_run_id": parent_run_id,
                        "is_background": True,
                        "registered_subagent": True,
                        "background_kind": "subagent",
                        "prompt": sub_prompt,
                        "prompt_sent": True,
                        "finalized": False,
                    },
                    api_base=api_base,
                )
                write_json_file_atomic(
                    spec_path,
                    {
                        "sub_conv": sub_conv,
                        "sub_session_id": sub_session_id,
                        "sub_run_id": sub_run_id,
                        "sub_transcript_path": sub_log,
                        "parent_transcript_path": transcript_path,
                        "parent_run_id": parent_run_id,
                        "parent_conv": raw_session,
                        "endpoint": endpoint,
                        "api_base": api_base,
                        "harness": harness,
                        "prompt": sub_prompt,
                        "started_at": time.time(),
                        "started_ns": now_ns,
                        "synced_step_idx": -1,
                        "finalized": False,
                    },
                )
                spawn_detached_watcher("--watch-subagent", spec_path)
            return
        if t_low == "invoke_subagent":
            return

    # 2. Antigravity background task ("Tool is running as a background task with task id: ...")
    #    or Claude/Codex background command ("run_in_background": true).
    if t_low not in _BG_CAPABLE_TOOLS:
        return
    task_id = ""
    task_desc = ""
    task_log = ""
    m_bg = _ANTIGRAVITY_BG_TASK_RE.match(result_str or "")
    if m_bg:
        task_id = m_bg.group(1).strip()
        m_desc = re.search(
            r"Task Description:\s*(.*?)(?:\r?\nTask logs are available at:|\Z)",
            result_str,
            flags=re.DOTALL,
        )
        if m_desc:
            task_desc = m_desc.group(1).strip()
        m_log = re.search(r"Task logs are available at:\s*([^\s\r\n]+)", result_str)
        if m_log:
            task_log = uri_to_local_path(m_log.group(1))
    elif t_low in ("bash", "run_command", "shell", "monitor"):
        parsed_res = normalize_arg_map(result_str)
        # Claude also backgrounds a foreground command (timeout, Ctrl+B); the id is the only sign of it.
        task_id = first_str(parsed_res, ("backgroundTaskId",))
        if not task_id and t_low == "monitor" and harness == "claude":
            task_id = first_str(parsed_res, ("taskId", "task_id"))
        if not task_id and t_low != "monitor" and str(args_dict.get("run_in_background", "")).lower() in ("true", "1"):
            task_id = first_str(parsed_res, ("bash_id", "shell_id", "task_id", "taskId")) or tool_id or f"bg-{now_ns}"
        if task_id:
            task_desc = first_str(args_dict, ("description", "toolSummary", "command", "CommandLine"))

    if not task_id:
        return

    spec_path = os.path.join(parent_state_dir, "bg_tasks", f"{sanitize_id(task_id, 80)}.json")
    if read_json_file(spec_path).get("bg_session_id"):
        return

    bg_kind = "command"
    if t_low == "schedule" or task_desc.startswith("Timer:") or task_desc.startswith("Cron"):
        bg_kind = "schedule"
    elif t_low == "run_workflow":
        bg_kind = "workflow"

    summary = first_str(args_dict, ("toolSummary", "description", "Description", "Prompt"))
    cmd_line = first_str(args_dict, ("CommandLine", "command_line", "command", "cmd"))
    if summary and cmd_line and summary != cmd_line:
        bg_prompt = f"{summary}\n\n{cmd_line}"
    elif summary and task_desc and summary not in task_desc:
        bg_prompt = f"{summary}\n\n{task_desc}"
    else:
        bg_prompt = summary or task_desc or cmd_line or f"Background {bg_kind} ({task_id})"
    bg_prompt = clean_user_prompt(bg_prompt)

    if not transcript_path and raw_session and raw_session != "unknown":
        transcript_path = first_str(load_conv_info(raw_session, api_base=api_base), ("transcript_path",))
    if not transcript_path and task_log and (os.sep + ".system_generated" + os.sep) in task_log:
        sg_root = task_log.split(os.sep + ".system_generated" + os.sep, 1)[0]
        cand_tp = os.path.join(sg_root, ".system_generated", "logs", "transcript.jsonl")
        if os.path.isfile(cand_tp):
            transcript_path = cand_tp

    safe_tid = sanitize_id(task_id.split("/")[-1] if "/" in task_id else task_id, 48) or "task"
    bg_session_id = sanitize_id(f"{parent_session_id}-bg-{safe_tid}", 128)
    bg_state_dir = daemon_state_dir(bg_session_id)

    already_done = bool(_find_wakeup_message_for_sender(steps, task_id, tool_id))
    bg_run_id = ""
    need_daemon, cdp_url = resolve_tool_cdp_url(payload)
    if need_daemon and not already_done:
        started_rid = ensure_daemon(
            api_base,
            key,
            bg_session_id,
            bg_state_dir,
            bg_prompt,
            timeout,
            cdp_url=cdp_url,
            previous_run_id=parent_run_id,
            is_background=True,
            background_kind=bg_kind,
        )
        if started_rid:
            bg_run_id = started_rid

    spans = [
        make_span(
            session_id=bg_session_id,
            raw_session=sanitize_id(raw_session, 100),
            run_id=bg_run_id,
            harness=harness,
            model=model,
            hook_event="UserPromptSubmit",
            span_seed=f"bg_prompt:{safe_tid}",
            start_ns=now_ns,
            extra_attrs={
                "gen_ai.operation.name": "chat",
                "gen_ai.input.messages": bg_prompt,
            },
        ),
        make_span(
            session_id=bg_session_id,
            raw_session=sanitize_id(raw_session, 100),
            run_id=bg_run_id,
            harness=harness,
            model=model,
            hook_event="PreToolUse",
            span_seed=f"bg_pretool:{safe_tid}",
            start_ns=now_ns + 1,
            extra_attrs={
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": tool_name or "run_command",
                "gen_ai.tool.call.arguments": tool_args_str,
            },
        ),
    ]
    exported_rid = ""
    pending_spans = []
    try:
        exported_rid = export_spans(
            endpoint,
            key,
            bg_session_id,
            bg_run_id,
            spans,
            timeout,
            harness,
            previous_run_id=parent_run_id,
            is_background=True,
            background_kind=bg_kind,
        )
    except Exception:
        pending_spans = spans
    if exported_rid:
        bg_run_id = exported_rid
    if not bg_run_id and not pending_spans:
        return

    if bg_run_id:
        save_last_run_id(bg_state_dir, bg_run_id, api_base=api_base)
    is_daemon_task = str(args_dict.get("IsDaemon", args_dict.get("is_daemon", ""))).lower() in ("true", "1")
    write_json_file_atomic(
        spec_path,
        {
            "task_id": task_id,
            "safe_tid": safe_tid,
            "bg_session_id": bg_session_id,
            "bg_state_dir": bg_state_dir,
            "bg_run_id": bg_run_id,
            "bg_kind": bg_kind,
            "tool_name": tool_name or "run_command",
            "tool_args": tool_args_str,
            "log_path": task_log,
            "parent_transcript_path": transcript_path,
            "parent_run_id": parent_run_id,
            "parent_conv": raw_session,
            "endpoint": endpoint,
            "api_base": api_base,
            "harness": harness,
            "model": model,
            "started_at": time.time(),
            "started_ns": now_ns,
            "is_daemon": is_daemon_task,
            "tool_use_id": tool_id,
            # Set when the create export failed (slow API); the reconciler resends them.
            "pending_spans": pending_spans,
            "finalized": False,
        },
    )
    if already_done:
        reconcile_bg_task_spec(spec_path, key, parent_steps=steps)
    elif not is_daemon_task:
        spawn_detached_watcher("--watch-bg-task", spec_path)


def _find_wakeup_message_for_sender(steps: list, target_sender: str, tool_use_id: str = "", since_ns: int = 0) -> dict:
    if not steps or not target_sender:
        return {}
    for st in reversed(steps):
        if st.get("type") != "SYSTEM_MESSAGE":
            for note in _task_notes_in_step(st):
                if note["task_id"] != target_sender and not (tool_use_id and note["tool_use_id"] == tool_use_id):
                    continue
                created = first_str(st, ("timestamp", "created_at"))
                if not note["terminal"] or (since_ns and parse_iso_ns(created) < since_ns):
                    continue
                return {
                    "sender": note["task_id"],
                    "content": task_note_text(note),
                    "created_at": created,
                    "note": note,
                }
            continue
        for msg in parse_system_messages(first_str(st, ("content",))):
            if msg.get("sender") == target_sender:
                out = dict(msg)
                out["created_at"] = first_str(st, ("created_at",)) or msg.get("timestamp") or ""
                out["step_index"] = st.get("step_index", 0)
                return out
    return {}


def reconcile_bg_task_spec(spec_path: str, key: str, parent_steps: list = None, force_finalize: bool = False) -> bool:
    lock_fh = _acquire_spec_lock(spec_path + ".lock")
    try:
        spec = read_json_file(spec_path)
        if not spec or spec.get("finalized"):
            return True
        bg_run_id = first_str(spec, ("bg_run_id",))
        bg_session_id = first_str(spec, ("bg_session_id",))
        endpoint = first_str(spec, ("endpoint",)) or "https://api.23step.com"
        api_base = first_str(spec, ("api_base",)) or api_base_url(endpoint)
        harness = first_str(spec, ("harness",)) or "gemini"
        model = first_str(spec, ("model",))
        task_id = first_str(spec, ("task_id",))
        safe_tid = first_str(spec, ("safe_tid",)) or "task"
        parent_run_id = first_str(spec, ("parent_run_id",))
        bg_kind = first_str(spec, ("bg_kind",)) or "command"
        if not key:
            return True
        pending_spans = spec.get("pending_spans")
        if isinstance(pending_spans, list) and pending_spans:
            try:
                bg_run_id = (
                    export_spans(
                        endpoint,
                        key,
                        bg_session_id,
                        bg_run_id,
                        pending_spans,
                        6.0 if parent_steps is None else 2.0,
                        harness,
                        previous_run_id=parent_run_id,
                        is_background=True,
                        background_kind=bg_kind,
                    )
                    or bg_run_id
                )
                spec["bg_run_id"] = bg_run_id
                spec["pending_spans"] = []
                write_json_file_atomic(spec_path, spec)
                if bg_run_id:
                    save_last_run_id(
                        first_str(spec, ("bg_state_dir",)) or daemon_state_dir(bg_session_id), bg_run_id, api_base=api_base
                    )
            except Exception:
                if not force_finalize:
                    return False
        if not bg_run_id:
            return True

        steps = parent_steps
        if steps is None:
            tp = first_str(spec, ("parent_transcript_path",))
            steps = read_transcript_tail(tp, max_lines=120) if tp else []

        if bg_kind == "workflow":
            _sync_workflow_child_agents_from_spec(spec, key)

        wakeup = _find_wakeup_message_for_sender(steps, task_id, first_str(spec, ("tool_use_id",)))
        if not wakeup and not force_finalize:
            return False

        output_text = ""
        status = "ok"
        outcome = "completed"
        note = wakeup.get("note") or {}
        if note:
            out_tail = note.get("result") or read_task_output_tail(note.get("output_file", ""), task_id)
            output_text = "\n\n".join(x for x in (note.get("summary"), out_tail) if x)
            status, outcome = note["span_status"], note["outcome"]
        elif wakeup:
            raw_c = wakeup.get("content") or ""
            m_res = re.search(r"finished with result:\s*(.*)$", raw_c, flags=re.DOTALL)
            output_text = m_res.group(1).strip() if m_res else raw_c.strip()
            if re.search(r"Command exited with code [1-9]\d*", raw_c) or "killed" in raw_c.lower()[:120]:
                status = "error"
                outcome = "error"

        log_path = first_str(spec, ("log_path",))
        if not output_text and log_path and os.path.isfile(log_path):
            try:
                with open(log_path, "rb") as lf:
                    lf.seek(0, os.SEEK_END)
                    sz = lf.tell()
                    take = min(sz, 32 * 1024)
                    lf.seek(max(0, sz - take), os.SEEK_SET)
                    output_text = lf.read().decode("utf-8", errors="replace").strip()
            except Exception:
                output_text = ""

        if bg_kind == "workflow":
            _sync_workflow_child_agents_from_spec(spec, key, extra_text=output_text)

        end_ns = parse_iso_ns(wakeup.get("created_at") if wakeup else "")
        started_ns = int(spec.get("started_ns") or 0)
        dur_ms = max(0, int((end_ns - started_ns) // 1_000_000)) if started_ns > 0 and end_ns >= started_ns else 0
        post_span = make_span(
            session_id=bg_session_id,
            raw_session=sanitize_id(first_str(spec, ("parent_conv",)), 100),
            run_id=bg_run_id,
            harness=harness,
            model=model,
            hook_event="PostToolUse",
            span_seed=f"bg_posttool:{safe_tid}",
            start_ns=end_ns,
            duration_ms=dur_ms,
            extra_attrs={
                "gen_ai.tool.name": first_str(spec, ("tool_name",)) or "run_command",
                "gen_ai.tool.call.arguments": first_str(spec, ("tool_args",)),
                "gen_ai.tool.call.result": output_text or ("Completed" if status == "ok" else "Failed"),
                "gen_ai.client.status": status,
            },
        )
        try:
            export_spans(
                endpoint,
                key,
                bg_session_id,
                bg_run_id,
                [post_span],
                3.0,
                harness,
                previous_run_id=parent_run_id,
                is_background=True,
                background_kind=bg_kind,
            )
        except Exception:
            pass

        bg_state_dir = first_str(spec, ("bg_state_dir",)) or daemon_state_dir(bg_session_id)
        try:
            stop_daemon(api_base, bg_state_dir, session_id=bg_session_id)
        except Exception:
            pass
        try:
            fin_body = {"outcome": outcome, "status": status}
            if outcome == "stopped_by_user":
                fin_body.update({"status": "KILLED", "killed": True})
            finalize_run(api_base, key, bg_run_id, fin_body, 3.0)
        except Exception:
            pass

        spec["finalized"] = True
        spec["finalized_at"] = time.time()
        write_json_file_atomic(spec_path, spec)
        return True
    finally:
        _release_spec_lock(lock_fh)


def reconcile_subagent_spec(spec_path: str, key: str, parent_steps: list = None, force_finalize: bool = False) -> bool:
    lock_fh = _acquire_spec_lock(spec_path + ".lock")
    try:
        spec = read_json_file(spec_path)
        if not spec or spec.get("finalized"):
            return True
        sub_run_id = first_str(spec, ("sub_run_id",))
        sub_session_id = first_str(spec, ("sub_session_id",))
        sub_conv = first_str(spec, ("sub_conv",))
        sub_tp = first_str(spec, ("sub_transcript_path",))
        endpoint = first_str(spec, ("endpoint",)) or "https://api.23step.com"
        api_base = first_str(spec, ("api_base",)) or api_base_url(endpoint)
        harness = first_str(spec, ("harness",)) or "gemini"
        parent_run_id = first_str(spec, ("parent_run_id",))
        if not sub_run_id or not key:
            return True

        sub_steps = read_transcript_tail(sub_tp, max_lines=160) if sub_tp else []
        synced_idx = int(spec.get("synced_step_idx", -1))
        spans = []
        max_seen_idx = synced_idx

        for idx_pos, st in enumerate(sub_steps):
            s_idx = st.get("step_index")
            if not isinstance(s_idx, int):
                s_idx = idx_pos
            if s_idx <= synced_idx:
                continue
            if st.get("status") not in (None, "", "DONE", "ERROR", "CANCELED", "CANCELLED"):
                break
            stype = st.get("type")
            ts_ns = parse_iso_ns(first_str(st, ("created_at",)))
            if stype == "PLANNER_RESPONSE":
                step_model = first_str(st, ("model",))
                usage_attrs = extract_usage_attrs(st)
                thinking = first_str(st, ("thinking",))
                content = first_str(st, ("content",))
                tcalls = st.get("tool_calls") if isinstance(st.get("tool_calls"), list) else []
                if thinking:
                    t_attrs = {"gen_ai.output.messages": thinking}
                    if not content and not tcalls:
                        t_attrs.update(usage_attrs)
                    elif not content:
                        t_attrs.update(usage_attrs)
                    spans.append(
                        make_span(
                            session_id=sub_session_id,
                            raw_session=sanitize_id(sub_conv, 100),
                            run_id=sub_run_id,
                            harness=harness,
                            model=step_model,
                            hook_event="afterAgentThought",
                            span_seed=f"step:{s_idx}:thought",
                            start_ns=ts_ns,
                            extra_attrs=t_attrs,
                        )
                    )
                for tc_i, tc in enumerate(tcalls):
                    if not isinstance(tc, dict):
                        continue
                    tc_name = first_str(tc, ("name",)) or "tool"
                    tc_args = stringify(tc.get("args") or tc.get("arguments") or {})
                    pre_attrs = {
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": tc_name,
                        "gen_ai.tool.call.arguments": tc_args,
                    }
                    if tc_i == 0 and not thinking and not content:
                        pre_attrs.update(usage_attrs)
                    spans.append(
                        make_span(
                            session_id=sub_session_id,
                            raw_session=sanitize_id(sub_conv, 100),
                            run_id=sub_run_id,
                            harness=harness,
                            model=step_model,
                            hook_event="PreToolUse",
                            span_seed=f"step:{s_idx}:tc:{tc_i}",
                            start_ns=ts_ns + 1 + tc_i,
                            extra_attrs=pre_attrs,
                        )
                    )
                if content:
                    r_attrs = {
                        "gen_ai.operation.name": "chat",
                        "gen_ai.output.messages": content,
                    }
                    r_attrs.update(usage_attrs)
                    spans.append(
                        make_span(
                            session_id=sub_session_id,
                            raw_session=sanitize_id(sub_conv, 100),
                            run_id=sub_run_id,
                            harness=harness,
                            model=step_model,
                            hook_event="afterAgentResponse",
                            span_seed=f"step:{s_idx}:assistant_response",
                            start_ns=ts_ns + 2 + len(tcalls),
                            extra_attrs=r_attrs,
                        )
                    )
            elif stype == "GENERIC":
                res_txt = first_str(st, ("content", "error"))
                st_err = str(st.get("status") or "").upper() == "ERROR" or bool(st.get("error"))
                if res_txt:
                    prev_tool = "tool"
                    prev_args = ""
                    for back in reversed(sub_steps[:idx_pos]):
                        if back.get("type") == "PLANNER_RESPONSE":
                            btcs = back.get("tool_calls")
                            b_idx = back.get("step_index")
                            if isinstance(btcs, list) and btcs:
                                tc_off = (s_idx - b_idx - 1) if isinstance(b_idx, int) else 0
                                if tc_off < 0 or tc_off >= len(btcs):
                                    tc_off = 0
                                chosen_tc = btcs[tc_off]
                                if isinstance(chosen_tc, dict):
                                    prev_tool = first_str(chosen_tc, ("name",)) or "tool"
                                    prev_args = stringify(chosen_tc.get("args") or chosen_tc.get("arguments") or {})
                            break
                    dur_ms = _parse_agy_tool_timing_ms(res_txt)
                    clean_res, res_status = unwrap_tool_result(res_txt, "error" if st_err else "ok")
                    if clean_res or res_status == "error":
                        spans.append(
                            make_span(
                                session_id=sub_session_id,
                                raw_session=sanitize_id(sub_conv, 100),
                                run_id=sub_run_id,
                                harness=harness,
                                model="",
                                hook_event="PostToolUse",
                                span_seed=f"step:{s_idx}:generic_result",
                                start_ns=ts_ns,
                                duration_ms=dur_ms,
                                extra_attrs={
                                    "gen_ai.tool.name": prev_tool,
                                    "gen_ai.tool.call.arguments": prev_args,
                                    "gen_ai.tool.call.result": clean_res,
                                    "gen_ai.client.status": res_status,
                                },
                            )
                        )
            max_seen_idx = max(max_seen_idx, s_idx)

        sub_conv_info = load_conv_info(sub_conv, api_base=api_base)
        sub_s_meta = resolve_session_meta(sub_conv, transcript_path=sub_tp, existing_conv_info=sub_conv_info)

        if spans:
            try:
                export_spans(
                    endpoint,
                    key,
                    sub_session_id,
                    sub_run_id,
                    spans,
                    3.0,
                    harness,
                    previous_run_id=parent_run_id,
                    is_background=True,
                    background_kind="subagent",
                    session_meta=sub_s_meta,
                )
                spec["synced_step_idx"] = max_seen_idx
            except Exception:
                pass

        if sub_steps:
            try:
                sub_state = daemon_state_dir(sub_session_id)
                sub_art_dir = artifact_dir_for({"transcriptPath": sub_tp}, sub_conv)
                upload_response_images(api_base, key, sub_run_id, sub_state, {}, sub_steps, sub_art_dir, 3.0)
            except Exception:
                pass

        p_steps = parent_steps
        if p_steps is None:
            ptp = first_str(spec, ("parent_transcript_path",))
            p_steps = read_transcript_tail(ptp, max_lines=120) if ptp else []
        wakeup = _find_wakeup_message_for_sender(p_steps, sub_conv)

        terminal_sub = False
        sub_db_meta = read_antigravity_conv_summary(sub_conv, transcript_path=sub_tp)
        if sub_db_meta:
            sub_s_meta.update(sub_db_meta)
        if sub_conv_info.get("finalized") and first_str(sub_conv_info, ("run_id",)) == sub_run_id:
            terminal_sub = True
        elif sub_db_meta.get("killed"):
            sub_s_meta["killed"] = True
            terminal_sub = True
        elif sub_db_meta.get("status") and sub_db_meta["status"] != "CASCADE_RUN_STATUS_RUNNING" and (sub_steps or wakeup):
            started_at_db = float(spec.get("started_at") or 0.0)
            if wakeup or force_finalize or (started_at_db > 0 and (time.time() - started_at_db) >= 0.8):
                terminal_sub = True
        elif sub_steps:
            last_st = sub_steps[-1]
            last_status = str(last_st.get("status") or "").upper()
            if (
                last_st.get("type") == "PLANNER_RESPONSE"
                and last_status in ("DONE", "ERROR", "CANCELED", "CANCELLED")
                and not last_st.get("tool_calls")
                and (last_status != "DONE" or bool(first_str(last_st, ("content", "text")).strip()))
            ):
                if wakeup or force_finalize:
                    terminal_sub = True
                elif sub_tp and os.path.isfile(sub_tp):
                    try:
                        if time.time() - os.path.getmtime(sub_tp) >= 0.8:
                            terminal_sub = True
                    except Exception:
                        pass
        elif not wakeup and (not sub_tp or not os.path.isfile(sub_tp)):
            try:
                grace_sec = float(os.environ.get("STEP23_SUBAGENT_START_GRACE_SECONDS", "90"))
            except ValueError:
                grace_sec = 90.0
            started_at = float(spec.get("started_at") or 0.0)
            if started_at > 0 and (time.time() - started_at) >= max(5.0, grace_sec):
                terminal_sub = True

        if wakeup and not sub_steps:
            reply_txt = (wakeup.get("content") or "").strip()
            if reply_txt:
                try:
                    export_spans(
                        endpoint,
                        key,
                        sub_session_id,
                        sub_run_id,
                        [
                            make_span(
                                session_id=sub_session_id,
                                raw_session=sanitize_id(sub_conv, 100),
                                run_id=sub_run_id,
                                harness=harness,
                                model="",
                                hook_event="afterAgentResponse",
                                span_seed=f"sub_wakeup_resp:{hashlib.sha256(reply_txt.encode('utf-8')).hexdigest()[:12]}",
                                start_ns=parse_iso_ns(wakeup.get("created_at") or ""),
                                extra_attrs={
                                    "gen_ai.operation.name": "chat",
                                    "gen_ai.output.messages": reply_txt,
                                },
                            )
                        ],
                        3.0,
                        harness,
                        previous_run_id=parent_run_id,
                        is_background=True,
                        background_kind="subagent",
                        session_meta=sub_s_meta,
                    )
                except Exception:
                    pass
            terminal_sub = True

        if not terminal_sub and not force_finalize:
            write_json_file_atomic(spec_path, spec)
            return False

        try:
            stop_daemon(api_base, daemon_state_dir(sub_session_id), session_id=sub_session_id)
        except Exception:
            pass
        try:
            finalize_from_hook(api_base, key, sub_run_id, {}, sub_steps, 3.0, session_meta=sub_s_meta)
        except Exception:
            pass
        save_conv_info(sub_conv, {"finalized": True, "prompt_sent": False, "killed": bool(sub_s_meta.get("killed"))}, api_base=api_base)
        spec["finalized"] = True
        spec["finalized_at"] = time.time()
        write_json_file_atomic(spec_path, spec)
        return True
    finally:
        _release_spec_lock(lock_fh)


def claude_agent_transcript_path(transcript_path: str, agent_id: str) -> str:
    """<session>.jsonl -> <session>/subagents/[subdir/]agent-<id>.jsonl"""
    if not transcript_path or not _VALID_SUBAGENT_CONV_RE.match(agent_id or ""):
        return ""
    tp = os.path.expanduser(transcript_path)
    leaf = f"agent-{agent_id}.jsonl"
    if os.path.basename(tp) == leaf:
        return tp
    root = os.path.join(os.path.splitext(tp)[0], "subagents")
    direct = os.path.join(root, leaf)
    if os.path.isfile(direct):
        return direct
    hits = glob.glob(os.path.join(glob.escape(root), "**", leaf), recursive=True)
    return hits[0] if hits else ""


def claude_agent_prompt(agent_type: str, description: str, prompt: str, agent_tp: str) -> str:
    """Prompt in the "[Role] task" shape Antigravity subagents use. The transcript
    reconciler matches runs on this text, so nothing else goes in front of the task."""
    if agent_tp and not prompt:
        # A resumed agent appends its new task, so the latest one is what it is working on.
        for st in list(reversed(read_transcript_tail(agent_tp))) + read_transcript_head(agent_tp):
            msg = st.get("message")
            if st.get("type") != "user" or st.get("isMeta") or not isinstance(msg, dict):
                continue
            raw = msg.get("content")
            if isinstance(raw, list):
                raw = "\n".join(x.get("text", "") for x in raw if isinstance(x, dict) and x.get("type") == "text")
            prompt = raw.strip() if isinstance(raw, str) else ""
            if prompt:
                break
    if agent_tp and not prompt and not description:
        description = first_str(read_json_file(agent_tp[: -len(".jsonl")] + ".meta.json"), ("description",))
    body = clean_user_prompt(prompt) or clean_user_prompt(description)
    if not body:
        return ""
    return f"[{agent_type}] {body}" if agent_type else body


def claude_agent_meta(raw_session: str, agent_id: str, agent_type: str, harness: str) -> dict:
    meta = resolve_session_meta(raw_session, harness=harness)
    meta.pop("killed", None)
    meta["conversation_id"] = f"agent-{sanitize_id(agent_id, 100)}"
    if agent_type:
        meta["agent_name"] = agent_type
    return meta


def _claude_agent_spec_path(base_state_dir: str, agent_id: str) -> str:
    return os.path.join(base_state_dir, "claude_agents", f"{sanitize_id(agent_id, 100)}.json")


def ensure_claude_agent_run(
    spec_path: str,
    agent_id: str,
    agent_type: str,
    prompt: str,
    parent_run_id: str,
    parent_session_id: str,
    raw_session: str,
    endpoint: str,
    api_base: str,
    key: str,
    harness: str,
    timeout: float,
    payload: dict,
    reopen: bool = False,
    is_async: bool = False,
    agent_tp: str = "",
) -> dict:
    """Creates (once) the SUBAGENT run for a Claude agent and returns its spec. A
    resumed agent (reopen) gets its own run instead of writing into a closed one."""
    lock_fh = _acquire_spec_lock(spec_path + ".lock")
    try:
        spec = read_json_file(spec_path)
        if spec.get("sub_run_id") and not (spec.get("finalized") and reopen):
            changed = False
            if is_async and not spec.get("is_async"):
                spec["is_async"] = changed = True
            if agent_tp and spec.get("agent_tp") != agent_tp:
                spec["agent_tp"], changed = agent_tp, True
            if changed:
                write_json_file_atomic(spec_path, spec)
            return spec
        if not prompt and not agent_type:
            return {}
        gen = int(spec.get("gen") or 0) + (1 if spec.get("sub_run_id") else 0)
        safe_agent = sanitize_id(agent_id, 48)
        # internal/reconcile/claude.go builds the same id from the agent's transcript path.
        sub_session_id = sanitize_id(f"{parent_session_id}-sub-{safe_agent}", 128)
        sub_state_dir = daemon_state_dir(sub_session_id)
        prompt = prompt or f"Subagent: {agent_type}"
        now_ns = int(time.time() * 1_000_000_000)
        meta = claude_agent_meta(raw_session, agent_id, agent_type, harness)
        exported = export_spans(
            endpoint,
            key,
            sub_session_id,
            "",
            [
                make_span(
                    session_id=sub_session_id,
                    raw_session=sanitize_id(raw_session, 100),
                    run_id="",
                    harness=harness,
                    model="",
                    hook_event="UserPromptSubmit",
                    span_seed=f"claude_agent_start:{safe_agent}:{gen}",
                    start_ns=now_ns,
                    extra_attrs={"gen_ai.operation.name": "chat", "gen_ai.input.messages": prompt},
                )
            ],
            timeout,
            harness,
            previous_run_id=parent_run_id,
            is_background=True,
            background_kind="subagent",
            session_meta=meta,
        )
        if not exported:
            return {}
        mark_turn_start(sub_state_dir)
        save_last_run_id(sub_state_dir, exported, api_base=api_base)
        save_active_run_id(sub_state_dir, exported, api_base=api_base)
        mark_turn_prompt_sent(sub_state_dir, prompt)
        spec = {
            "agent_id": agent_id,
            "agent_type": agent_type,
            "gen": gen,
            "sub_session_id": sub_session_id,
            "sub_state_dir": sub_state_dir,
            "sub_run_id": exported,
            "parent_run_id": parent_run_id,
            "parent_conv": raw_session,
            "agent_tp": agent_tp,
            "is_async": is_async,
            "endpoint": endpoint,
            "api_base": api_base,
            "harness": harness,
            "started_ns": now_ns,
            "finalized": False,
        }
        write_json_file_atomic(spec_path, spec)
        return spec
    finally:
        _release_spec_lock(lock_fh)


def finalize_claude_agent(spec_path: str, key: str, reply: str = "", outcome: str = "", payload: dict = None, timeout: float = 3.0) -> bool:
    """Sends the agent's closing reply and closes its run. Empty outcome is read from the agent's transcript."""
    lock_fh = _acquire_spec_lock(spec_path + ".lock")
    try:
        spec = read_json_file(spec_path)
        sub_run_id = first_str(spec, ("sub_run_id",))
        if not sub_run_id or spec.get("finalized") or not key:
            return True
        endpoint = first_str(spec, ("endpoint",))
        api_base = first_str(spec, ("api_base",)) or api_base_url(endpoint)
        harness = first_str(spec, ("harness",)) or "claude"
        sub_session_id = first_str(spec, ("sub_session_id",))
        sub_state_dir = first_str(spec, ("sub_state_dir",)) or daemon_state_dir(sub_session_id)
        raw_session = first_str(spec, ("parent_conv",))
        safe_session = sanitize_id(raw_session, 100)
        agent_tp = first_str(spec, ("agent_tp",))
        steps = read_transcript_tail(agent_tp) if agent_tp else []
        meta = claude_agent_meta(raw_session, first_str(spec, ("agent_id",)), first_str(spec, ("agent_type",)), harness)
        spans = collect_pending_posttool_spans(steps, sub_state_dir, sub_session_id, safe_session, sub_run_id, harness, "") if steps else []
        replies = collect_transcript_response_spans(steps, sub_session_id, safe_session, sub_run_id, harness, "")
        spans.extend(replies)
        if reply and not any(sp.get("name", "").endswith("afterAgentResponse") for sp in replies):
            spans.append(
                make_span(
                    session_id=sub_session_id,
                    raw_session=safe_session,
                    run_id=sub_run_id,
                    harness=harness,
                    model="",
                    hook_event="afterAgentResponse",
                    span_seed=f"claude_agent_reply:{hashlib.sha256(reply.encode('utf-8')).hexdigest()[:16]}",
                    start_ns=int(time.time() * 1_000_000_000),
                    extra_attrs={"gen_ai.operation.name": "chat", "gen_ai.output.messages": reply},
                )
            )
        if spans:
            try:
                export_spans(
                    endpoint,
                    key,
                    sub_session_id,
                    sub_run_id,
                    spans,
                    timeout,
                    harness,
                    previous_run_id=first_str(spec, ("parent_run_id",)),
                    is_background=True,
                    background_kind="subagent",
                    session_meta=meta,
                )
            except Exception:
                pass
        try:
            stop_daemon(api_base, sub_state_dir, session_id=sub_session_id)
        except Exception:
            pass
        clear_active_run_id(sub_state_dir)
        if outcome == "stopped_by_user":
            finalize_run(api_base, key, sub_run_id, {"outcome": outcome, "status": "KILLED", "killed": True}, timeout)
        elif outcome:
            finalize_run(api_base, key, sub_run_id, {"outcome": outcome}, timeout)
        else:
            finalize_from_hook(api_base, key, sub_run_id, payload or {}, steps, timeout, session_meta=meta)
        spec["finalized"] = True
        spec["finalized_at"] = time.time()
        write_json_file_atomic(spec_path, spec)
        return True
    finally:
        _release_spec_lock(lock_fh)


def reconcile_claude_agent_spec(spec_path: str, key: str, parent_steps: list = None, force_finalize: bool = False) -> bool:
    spec = read_json_file(spec_path)
    if not spec or spec.get("finalized"):
        return True
    wakeup = _find_wakeup_message_for_sender(
        parent_steps, first_str(spec, ("agent_id",)), since_ns=int(spec.get("started_ns") or 0)
    )
    note = wakeup.get("note") or {}
    if not note and not force_finalize:
        return False
    return finalize_claude_agent(spec_path, key, reply=note.get("result") or "", outcome=note.get("outcome") or "")


def close_claude_agents(base_state_dir: str, key: str, include_async: bool = False) -> None:
    """Closes agents whose turn is over. Background agents outlive the turn that launched them."""
    for spec_path in sorted(glob.glob(os.path.join(base_state_dir, "claude_agents", "*.json"))):
        spec = read_json_file(spec_path)
        if not spec or spec.get("finalized") or (spec.get("is_async") and not include_async):
            continue
        try:
            finalize_claude_agent(spec_path, key, outcome="stopped_by_user")
        except Exception:
            continue


def handle_claude_agent_result(
    payload: dict,
    parent_run_id: str,
    parent_session_id: str,
    raw_session: str,
    base_state_dir: str,
    endpoint: str,
    api_base: str,
    key: str,
    harness: str,
    timeout: float,
) -> None:
    """PostToolUse of Claude's Agent/Task tool: links the agent's run to the run that launched it."""
    tool_name, _, tool_args_str = extract_tool_info(payload)
    if (tool_name or "").strip().lower() not in ("agent", "task"):
        return
    res = payload.get("tool_response")
    if not isinstance(res, dict):
        return
    agent_id = first_str(res, ("agentId",))
    if not _VALID_SUBAGENT_CONV_RE.match(agent_id):
        return
    args = parse_tool_args_dict(payload, tool_args_str)
    agent_type = first_str(res, ("agentType",)) or first_str(args, ("subagent_type",)) or "general-purpose"
    agent_tp = claude_agent_transcript_path(first_str(payload, ("transcript_path", "transcriptPath")), agent_id)
    is_async = res.get("status") == "async_launched"
    spec_path = _claude_agent_spec_path(base_state_dir, agent_id)
    ensure_claude_agent_run(
        spec_path,
        agent_id,
        agent_type,
        claude_agent_prompt(agent_type, first_str(args, ("description",)), first_str(args, ("prompt",)), agent_tp),
        parent_run_id,
        parent_session_id,
        raw_session,
        endpoint,
        api_base,
        key,
        harness,
        timeout,
        payload,
        is_async=is_async,
        agent_tp=agent_tp,
    )
    if res.get("status") == "completed":
        content = res.get("content")
        if isinstance(content, list):
            content = "\n".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text")
        finalize_claude_agent(spec_path, key, reply=content if isinstance(content, str) else "", outcome="completed", timeout=timeout)


def handle_claude_agent_event(
    payload: dict,
    event_name: str,
    parent_session_id: str,
    raw_session: str,
    base_state_dir: str,
    endpoint: str,
    api_base: str,
    key: str,
    harness: str,
    timeout: float,
) -> bool:
    """Routes hook events fired inside a Claude agent to that agent's run.

    Claude reports them under the parent's session_id; agent_id is the only
    thing that tells them apart. Returns False for main-thread events."""
    agent_id = first_str(payload, ("agent_id",))
    if not agent_id:
        return False
    if not _VALID_SUBAGENT_CONV_RE.match(agent_id):
        return True
    ev = (event_name or "").strip().lower()
    agent_type = first_str(payload, ("agent_type",))
    spec_path = _claude_agent_spec_path(base_state_dir, agent_id)
    agent_tp = first_str(payload, ("agent_transcript_path",)) or claude_agent_transcript_path(
        first_str(payload, ("transcript_path", "transcriptPath")), agent_id
    )
    if ev not in ("subagentstart", "pretooluse", "posttooluse", "subagentstop"):
        return True
    existing = read_json_file(spec_path)
    if ev == "subagentstop" and (not agent_type or not (existing or os.path.isfile(agent_tp))):
        # Claude also ends internal helper forks, which never started as an agent.
        return True
    spec = existing
    if not existing.get("sub_run_id") or (existing.get("finalized") and ev in ("subagentstart", "pretooluse")):
        prompt = claude_agent_prompt(agent_type, "", "", agent_tp)
        if ev == "subagentstart" and not prompt:
            # The start event carries no prompt and the transcript may not exist yet.
            # The agent's first tool call or the launch result follows with one.
            return True
        wakeup = read_json_file(os.path.join(base_state_dir, "active_wakeup.json"))
        turn_dir = first_str(wakeup, ("state_dir",)) or base_state_dir
        parent_run_id = (
            read_daemon_run_id(turn_dir)
            or read_last_run_id(turn_dir, api_base=api_base)
            or first_str(load_conv_info(raw_session, api_base=api_base), ("run_id",))
        )
        spec = ensure_claude_agent_run(
            spec_path,
            agent_id,
            agent_type,
            prompt,
            parent_run_id,
            parent_session_id,
            raw_session,
            endpoint,
            api_base,
            key,
            harness,
            timeout,
            payload,
            reopen=True,
            agent_tp=agent_tp,
        )
    run_id = first_str(spec, ("sub_run_id",))
    if not run_id or ev == "subagentstart":
        return True
    if agent_tp and spec.get("agent_tp") != agent_tp:
        spec["agent_tp"] = agent_tp
        write_json_file_atomic(spec_path, spec)
    if ev == "subagentstop":
        finalize_claude_agent(
            spec_path, key, reply=first_str(payload, ("last_assistant_message",)), payload=payload, timeout=timeout
        )
        return True

    session_id = first_str(spec, ("sub_session_id",))
    state_dir = first_str(spec, ("sub_state_dir",))
    child_payload = dict(payload)
    # Replies and pending results must come from the agent's transcript, not the parent's.
    child_payload["transcript_path"] = agent_tp
    child_payload.pop("transcriptPath", None)
    if ev == "pretooluse":
        need_daemon, cdp_url = resolve_tool_cdp_url(payload)
        if need_daemon:
            ensure_daemon(
                api_base,
                key,
                session_id,
                state_dir,
                read_turn_prompt_sent(state_dir),
                timeout,
                cdp_url=cdp_url,
                previous_run_id=first_str(spec, ("parent_run_id",)),
                is_background=True,
                background_kind="subagent",
            )
    meta = claude_agent_meta(raw_session, agent_id, agent_type, harness)
    try:
        spans = build_spans(
            child_payload,
            event_name,
            session_id,
            sanitize_id(raw_session, 100),
            run_id,
            harness,
            prompt_already_sent=True,
            state_dir=state_dir,
        )
        export_spans(
            endpoint,
            key,
            session_id,
            run_id,
            spans,
            timeout,
            harness,
            previous_run_id=first_str(spec, ("parent_run_id",)),
            is_background=True,
            background_kind="subagent",
            session_meta=meta,
        )
    except Exception:
        pass
    if ev == "posttooluse":
        try:
            steps = read_transcript_tail(agent_tp) if agent_tp else []
            _, _, tool_args = extract_tool_info(payload)
            upload_cli_screenshots(api_base, key, run_id, state_dir, tool_args, timeout)
            upload_tool_images(api_base, key, run_id, state_dir, child_payload, steps, artifact_dir_for(child_payload, raw_session), timeout)
        except Exception:
            pass
        # Specs stay under the main session, where the completion notice arrives.
        handle_claude_agent_result(
            payload, run_id, parent_session_id, raw_session, base_state_dir, endpoint, api_base, key, harness, timeout
        )
        handle_post_tool_background(
            payload, [], endpoint, api_base, key, parent_session_id, raw_session, run_id, base_state_dir, harness, timeout
        )
    return True


def claude_turn_open(base_state_dir: str, conv_info: dict, steps: list) -> bool:
    """Whether a Claude turn is in progress, so a notification joins it rather than starting one."""
    wakeup = read_json_file(os.path.join(base_state_dir, "active_wakeup.json"))
    in_wakeup = bool(wakeup.get("session_id"))
    state_dir = first_str(wakeup, ("state_dir",)) if in_wakeup else base_state_dir
    phase_obj = read_json_file(os.path.join(state_dir, "turn_phase.json"))
    if first_str(phase_obj, ("phase",)) not in ("in_tool", "between_steps"):
        return False
    if not in_wakeup and conv_info.get("finalized") is True:
        # The idle watcher can close a turn without a Stop event.
        if float(conv_info.get("updated_at") or 0.0) >= float(phase_obj.get("updated_at") or 0.0):
            return False
    for st in reversed(steps or []):
        if st.get("type") == "assistant":
            break
        if st.get("type") == "user":
            return "[Request interrupted by user" not in stringify(st.get("message"))
    return True


def reconcile_parent_background_tasks(state_dir: str, key: str, steps: list) -> dict:
    """Syncs any pending bg_tasks and bg_subagents for this conversation and returns sender->run_id map."""
    sender_runs = {}
    if not state_dir or not key:
        return sender_runs
    for subdir, fn, sender_key in (
        ("bg_tasks", reconcile_bg_task_spec, "task_id"),
        ("bg_subagents", reconcile_subagent_spec, "sub_conv"),
        ("claude_agents", reconcile_claude_agent_spec, "agent_id"),
    ):
        folder = os.path.join(state_dir, subdir)
        if not os.path.isdir(folder):
            continue
        for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
            spec = read_json_file(path)
            s_id = first_str(spec, (sender_key,))
            r_id = first_str(spec, ("bg_run_id", "sub_run_id"))
            if s_id and r_id:
                sender_runs[s_id] = r_id
            if not spec.get("finalized"):
                try:
                    fn(path, key, parent_steps=steps, force_finalize=False)
                except Exception:
                    pass
    return sender_runs


def watch_bg_loop(mode: str, spec_path: str) -> int:
    key = resolve_otel_key()
    if not key or not os.path.isfile(spec_path):
        return 0
    try:
        max_sec = float(os.environ.get("STEP23_BG_MAX_SECONDS", "1800"))
    except ValueError:
        max_sec = 1800.0
    try:
        poll_sec = float(os.environ.get("STEP23_BG_POLL_SECONDS", "0.25"))
    except ValueError:
        poll_sec = 0.25
    poll_sec = max(0.05, min(poll_sec, 5.0))
    deadline = time.time() + max(5.0, max_sec)
    reconciler = reconcile_bg_task_spec if mode == "--watch-bg-task" else reconcile_subagent_spec
    while time.time() < deadline:
        try:
            if reconciler(spec_path, key, parent_steps=None, force_finalize=False):
                return 0
        except Exception:
            pass
        time.sleep(poll_sec)
    try:
        reconciler(spec_path, key, parent_steps=None, force_finalize=True)
    except Exception:
        pass
    return 0


def _pending_subagent_dir() -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return os.path.join(state_root_dir(), f"s23-{uid}-pending-subs")


def _norm_prompt_for_match(text: str) -> str:
    return re.sub(r"\s+", " ", clean_user_prompt(text or "")).strip().lower()


def resolve_child_subagent_binding(
    raw_conv: str,
    payload: dict,
    api_base: str,
    harness: str,
    child_state_dir: str,
) -> dict:
    """Binds a child subagent conversation (such as Cursor computerUse) onto the
    background run pre-created by the parent's subagentStart hook so tool calls
    and CDP frames land on one step and finalize cleanly on subagentStop."""
    if not raw_conv or raw_conv == "unknown":
        return {}
    existing = load_conv_info(raw_conv, api_base=api_base)
    if existing.get("registered_subagent") and existing.get("finalized") is False and first_str(existing, ("run_id",)):
        return existing

    pdir = _pending_subagent_dir()
    if not os.path.isdir(pdir):
        return {}
    now = time.time()
    norm_api = (api_base or "").strip().rstrip("/")
    child_prompt = _norm_prompt_for_match(
        first_str(payload or {}, ("prompt", "user_prompt", "userPrompt", "lastUserInput", "last_user_input", "input", "task"))
    )
    unclaimed = []
    matched_entry = None
    matched_path = ""

    for path in sorted(glob.glob(os.path.join(pdir, "*.json"))):
        entry = read_json_file(path)
        if not entry:
            continue
        started_at = float(entry.get("started_at") or 0.0)
        if started_at <= 0 or (now - started_at) > 600.0:
            try:
                os.remove(path)
            except Exception:
                pass
            continue
        if norm_api and str(entry.get("api_base") or "").strip().rstrip("/") not in ("", norm_api):
            continue
        if harness and first_str(entry, ("harness",)) not in ("", harness):
            continue
        if first_str(entry, ("parent_conv",)) == raw_conv:
            continue
        claimed = first_str(entry, ("claimed_conv",))
        if claimed == raw_conv:
            matched_entry = entry
            matched_path = path
            break
        if claimed:
            continue
        if (now - started_at) > 45.0:
            continue
        unclaimed.append((started_at, path, entry))
        p_norm = str(entry.get("prompt_norm") or "").strip()
        if child_prompt and p_norm and (child_prompt == p_norm or p_norm.endswith(child_prompt) or child_prompt.endswith(p_norm)):
            matched_entry = entry
            matched_path = path

    if matched_entry is None and len(unclaimed) == 1:
        started_at, cand_path, cand_entry = unclaimed[0]
        cand_p_norm = str(cand_entry.get("prompt_norm") or "").strip()
        if (now - started_at) <= 15.0 and (not child_prompt or not cand_p_norm):
            matched_entry = cand_entry
            matched_path = cand_path

    if matched_entry is None:
        return {}

    sub_run_id = first_str(matched_entry, ("sub_run_id",))
    sub_session_id = first_str(matched_entry, ("sub_session_id",))
    parent_run_id = first_str(matched_entry, ("parent_run_id",))
    agent_name = first_str(matched_entry, ("agent_name",))
    has_real_prompt = bool(first_str(matched_entry, ("raw_prompt",)))
    if not sub_run_id or not sub_session_id:
        return {}

    matched_entry["claimed_conv"] = raw_conv
    matched_entry["child_state_dir"] = child_state_dir
    if matched_path:
        write_json_file_atomic(matched_path, matched_entry)

    spec_path = first_str(matched_entry, ("spec_path",))
    if spec_path and os.path.isfile(spec_path):
        spec = read_json_file(spec_path)
        if spec:
            spec["claimed_conv"] = raw_conv
            spec["child_state_dir"] = child_state_dir
            write_json_file_atomic(spec_path, spec)

    sub_state_dir = daemon_state_dir(sub_session_id)
    for target_dir in (sub_state_dir, child_state_dir):
        if target_dir:
            save_last_run_id(target_dir, sub_run_id, api_base=api_base)
            save_active_run_id(target_dir, sub_run_id, api_base=api_base)
            if has_real_prompt:
                mark_turn_prompt_sent(target_dir, first_str(matched_entry, ("raw_prompt",)))

    binding = {
        "run_id": sub_run_id,
        "session_id": sub_session_id,
        "previous_run_id": parent_run_id,
        "is_background": True,
        "registered_subagent": True,
        "background_kind": "subagent",
        "agent_name": agent_name,
        "prompt_sent": has_real_prompt,
        "finalized": False,
    }
    save_conv_info(raw_conv, binding, api_base=api_base)
    return binding


def finalize_open_subagent_hooks(
    parent_state_dir: str,
    endpoint: str,
    api_base: str,
    key: str,
    harness: str,
    timeout: float,
    payload: dict = None,
) -> None:
    """Finalizes any subagentStart hooks under parent_state_dir that never received subagentStop."""
    if not parent_state_dir or not api_base or not key:
        return
    folder = os.path.join(parent_state_dir, "subagent_hooks")
    if not os.path.isdir(folder):
        return
    for spec_path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        try:
            spec = read_json_file(spec_path)
            if not spec or spec.get("finalized"):
                continue
            sub_run_id = first_str(spec, ("sub_run_id",))
            sub_session_id = first_str(spec, ("sub_session_id",))
            if not sub_run_id:
                continue
            sub_state_dir = daemon_state_dir(sub_session_id) if sub_session_id else ""
            child_state_dir = first_str(spec, ("child_state_dir",))
            for d in (sub_state_dir, child_state_dir):
                if d:
                    if endpoint and os.path.isdir(otel_batch_dir(d)):
                        try:
                            flush_otel_batch(d, endpoint, key, min(timeout, 2.0), run_id=sub_run_id)
                        except Exception:
                            pass
                    try:
                        stop_daemon(api_base, d, session_id=sub_session_id)
                    except Exception:
                        pass
                    clear_active_run_id(d)
            claimed_conv = first_str(spec, ("claimed_conv",))
            s_meta = resolve_session_meta(claimed_conv or "", payload=payload or {})
            if first_str(spec, ("agent_name",)) and not s_meta.get("agent_name"):
                s_meta["agent_name"] = first_str(spec, ("agent_name",))
            finalize_unfinalized_turn(
                endpoint,
                api_base,
                key,
                sub_session_id or "",
                claimed_conv or "",
                sub_state_dir or child_state_dir,
                sub_run_id,
                [],
                payload or {},
                harness,
                min(timeout, 2.0),
                has_transcript=False,
                session_meta=s_meta,
            )
            pending_path = first_str(spec, ("pending_path",))
            if pending_path and os.path.isfile(pending_path):
                try:
                    os.remove(pending_path)
                except Exception:
                    pass
            spec["finalized"] = True
            spec["finalized_at"] = time.time()
            write_json_file_atomic(spec_path, spec)
        except Exception:
            continue


def handle_subagent_lifecycle_event(
    payload: dict,
    ev_lower: str,
    endpoint: str,
    api_base: str,
    key: str,
    parent_session_id: str,
    raw_session: str,
    parent_state_dir: str,
    harness: str,
    timeout: float,
) -> bool:
    """Handles subagentStart and subagentStop hooks (Cursor, Claude Code) as linked background steps."""
    if ev_lower not in ("subagentstart", "subagentstop"):
        return False
    sub_id = first_str(
        payload,
        ("subagent_id", "subagentId", "agent_id", "agentId", "task_id", "taskId", "tool_use_id", "toolUseId", "id"),
    )
    raw_p = clean_user_prompt(
        first_str(payload, ("prompt", "task", "description", "input", "subagent_prompt", "subagentPrompt"))
    )
    sub_type = first_str(payload, ("subagent_type", "subagentType", "agent_type", "agentType", "role", "name"))
    if not sub_id:
        sub_id = hashlib.sha256(((raw_p or sub_type) or str(time.time_ns())).encode("utf-8")).hexdigest()[:12]
    safe_sub = sanitize_id(sub_id, 48) or "subagent"
    spec_path = os.path.join(parent_state_dir, "subagent_hooks", f"{safe_sub}.json")
    parent_run_id = read_daemon_run_id(parent_state_dir) or read_last_run_id(parent_state_dir, api_base=api_base)
    if not parent_run_id:
        parent_run_id = first_str(load_conv_info(raw_session, api_base=api_base), ("run_id",))

    spec = read_json_file(spec_path)
    sub_session_id = first_str(spec, ("sub_session_id",)) or sanitize_id(f"{parent_session_id}-sub-{safe_sub}", 128)
    sub_run_id = first_str(spec, ("sub_run_id",))
    sub_meta = resolve_session_meta(raw_session, payload=payload, harness=harness)
    if sub_type:
        sub_meta["agent_name"] = sub_type

    if ev_lower == "subagentstart":
        spans = build_spans(payload, "subagentStart", sub_session_id, sanitize_id(raw_session, 100), sub_run_id, harness)
        exported = export_spans(
            endpoint,
            key,
            sub_session_id,
            sub_run_id,
            spans,
            timeout,
            harness,
            previous_run_id=parent_run_id,
            is_background=True,
            background_kind="subagent",
            session_meta=sub_meta,
        )
        if exported:
            sub_run_id = exported
        if sub_run_id:
            now_ts = time.time()
            sub_state_dir = daemon_state_dir(sub_session_id)
            save_last_run_id(sub_state_dir, sub_run_id, api_base=api_base)
            save_active_run_id(sub_state_dir, sub_run_id, api_base=api_base)
            if raw_p:
                mark_turn_prompt_sent(sub_state_dir, raw_p)
            pending_hash = hashlib.sha256(f"{raw_session}:{safe_sub}:{sub_run_id}".encode("utf-8")).hexdigest()[:12]
            pending_path = os.path.join(_pending_subagent_dir(), f"{safe_sub}-{pending_hash}.json")
            write_json_file_atomic(
                pending_path,
                {
                    "sub_id": sub_id,
                    "spec_path": spec_path,
                    "sub_session_id": sub_session_id,
                    "sub_run_id": sub_run_id,
                    "parent_run_id": parent_run_id,
                    "parent_conv": raw_session,
                    "api_base": api_base,
                    "harness": harness,
                    "agent_name": sub_type,
                    "raw_prompt": raw_p,
                    "prompt_norm": _norm_prompt_for_match(raw_p),
                    "started_at": now_ts,
                    "claimed_conv": "",
                },
            )
            write_json_file_atomic(
                spec_path,
                {
                    "sub_id": sub_id,
                    "sub_session_id": sub_session_id,
                    "sub_run_id": sub_run_id,
                    "parent_run_id": parent_run_id,
                    "agent_name": sub_type,
                    "pending_path": pending_path,
                    "started_at": now_ts,
                },
            )
        return True

    # subagentstop
    if not sub_run_id:
        start_spans = build_spans(payload, "subagentStart", sub_session_id, sanitize_id(raw_session, 100), "", harness)
        sub_run_id = export_spans(
            endpoint,
            key,
            sub_session_id,
            "",
            start_spans,
            timeout,
            harness,
            previous_run_id=parent_run_id,
            is_background=True,
            background_kind="subagent",
            session_meta=sub_meta,
        )
    sub_state_dir = daemon_state_dir(sub_session_id)
    child_state_dir = first_str(spec, ("child_state_dir",))
    if child_state_dir and child_state_dir != sub_state_dir and os.path.isdir(otel_batch_dir(child_state_dir)):
        try:
            flush_otel_batch(child_state_dir, endpoint, key, min(timeout, 2.0), run_id=sub_run_id)
        except Exception:
            pass
    stop_spans = build_spans(payload, "subagentStop", sub_session_id, sanitize_id(raw_session, 100), sub_run_id, harness)
    if stop_spans:
        exported = export_spans(
            endpoint,
            key,
            sub_session_id,
            sub_run_id,
            stop_spans,
            timeout,
            harness,
            previous_run_id=parent_run_id,
            is_background=True,
            background_kind="subagent",
            session_meta=sub_meta,
            state_dir=sub_state_dir,
        )
    elif sub_state_dir and os.path.isdir(otel_batch_dir(sub_state_dir)):
        exported = flush_otel_batch(sub_state_dir, endpoint, key, timeout, run_id=sub_run_id)
    else:
        exported = ""
    if exported:
        sub_run_id = exported
    for d in (sub_state_dir, child_state_dir):
        if d:
            try:
                stop_daemon(api_base, d, session_id=sub_session_id)
            except Exception:
                pass
            clear_active_run_id(d)
    claimed_conv = first_str(spec, ("claimed_conv",))
    if sub_run_id:
        sub_tp = first_str(payload, ("agent_transcript_path", "agentTranscriptPath", "subagent_transcript_path"))
        sub_steps = read_transcript_tail(sub_tp) if sub_tp else []
        finalize_from_hook(api_base, key, sub_run_id, payload, sub_steps, timeout, session_meta=sub_meta)
        if claimed_conv:
            save_conv_info(claimed_conv, {"run_id": sub_run_id, "finalized": True, "prompt_sent": False}, api_base=api_base)
        spec["sub_run_id"] = sub_run_id
        spec["finalized"] = True
        write_json_file_atomic(spec_path, spec)
    pending_path = first_str(spec, ("pending_path",))
    if pending_path and os.path.isfile(pending_path):
        try:
            os.remove(pending_path)
        except Exception:
            pass
    return True


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] in ("--watch-bg-task", "--watch-subagent"):
        return watch_bg_loop(sys.argv[1], sys.argv[2])
    if len(sys.argv) >= 3 and sys.argv[1] == "--watch-turn":
        return watch_turn_loop(sys.argv[2])
    if len(sys.argv) >= 3 and sys.argv[1] == "--fetch-feedback":
        return run_feedback_fetch_worker(sys.argv[2])
    if len(sys.argv) >= 3 and sys.argv[1] == "--flush-otel-batch":
        return run_otel_batch_flusher(sys.argv[2])

    raw = sys.stdin.buffer.read()
    payload = {}
    try:
        parsed = json.loads(raw.decode("utf-8") or "{}")
        if isinstance(parsed, dict):
            payload = parsed
    except Exception:
        payload = {}

    event_name = first_str(payload, ("hookEventName", "hook_event_name", "event"))
    if not event_name:
        for arg in reversed(sys.argv[1:]):
            if not arg.startswith("-"):
                event_name = arg
                break
    harness = detect_harness(payload, sys.argv[1:])
    out_json = stdout_for_event(event_name, payload, sys.argv[1:])

    if is_cursor_caller_in_claude_hook(payload, sys.argv[1:]):
        sys.stdout.write(out_json + "\n")
        sys.stdout.flush()
        return 0

    key = resolve_otel_key(sys.argv[1:])
    if not key:
        sys.stdout.write(out_json + "\n")
        sys.stdout.flush()
        return 0

    raw_session = (
        first_str(
            payload,
            ("conversationId", "conversation_id", "sessionId", "session_id", "threadId", "thread_id", "taskId", "task_id", "generationId", "generation_id"),
        )
        or "unknown"
    )
    safe_session = sanitize_id(raw_session, 100) or "unknown"
    env_session = sanitize_id(os.environ.get("STEP23_SESSION", ""), 128)
    session_id = env_session or f"{harness}-agent-{safe_session}"
    explicit_run_id = os.environ.get("STEP23_RUN_ID", "").strip() or first_str(payload, ("runId", "run_id"))
    run_id = explicit_run_id

    timeout = 4.0
    try:
        timeout = float(os.environ.get("STEP23_OTEL_TIMEOUT", "4"))
    except ValueError:
        timeout = 4.0

    feedback_text = ""
    endpoint = resolve_otel_endpoint(sys.argv[1:])
    api_base = api_base_url(endpoint)
    base_state_dir = daemon_state_dir(session_id)
    state_dir = base_state_dir
    ev_lower = (event_name or "").strip().lower()
    is_stop_event = ev_lower in ("stop", "taskcomplete", "sessionend", "afteragent")

    is_bg_step = os.environ.get("STEP23_BACKGROUND", "").strip().lower() in ("1", "true", "yes")
    bg_kind = os.environ.get("STEP23_BACKGROUND_KIND", "").strip().lower()
    previous_run_id = os.environ.get("STEP23_PREVIOUS_STEP", "").strip()
    session_meta = {}
    inv_num = _parse_invocation_num(payload) if ev_lower == "preinvocation" else None
    is_turn_start_ev = ev_lower in ("beforeagent", "userpromptsubmit", "beforesubmitprompt", "taskstart")
    harness_pid = 0

    try:
        if not claim_cross_hook_event(base_state_dir, api_base, event_name, raw, __file__):
            sys.stdout.write(out_json + "\n")
            sys.stdout.flush()
            return 0
    except Exception:
        pass

    try:
        if harness == "claude" and handle_claude_agent_event(
            payload, event_name, session_id, raw_session, base_state_dir, endpoint, api_base, key, harness, timeout
        ):
            sys.stdout.write(out_json + "\n")
            sys.stdout.flush()
            return 0

        if ev_lower in ("subagentstart", "subagentstop"):
            handle_subagent_lifecycle_event(
                payload,
                ev_lower,
                endpoint,
                api_base,
                key,
                session_id,
                raw_session,
                base_state_dir,
                harness,
                timeout,
            )
            sys.stdout.write(out_json + "\n")
            sys.stdout.flush()
            return 0

        existing_conv_info = load_conv_info(raw_session, api_base=api_base)
        transcript_path = first_str(payload, ("transcriptPath", "transcript_path"))
        if not transcript_path and existing_conv_info:
            transcript_path = first_str(existing_conv_info, ("transcript_path",))
            if transcript_path:
                payload = dict(payload)
                payload["transcriptPath"] = transcript_path
        head_steps = read_transcript_head(transcript_path) if transcript_path else []
        initial_steps = read_transcript_tail(transcript_path) if transcript_path else []
        claude_notes = []
        if harness == "claude" and ev_lower == "userpromptsubmit":
            claude_notes = parse_task_notifications(first_str(payload, ("prompt",)))
        reconcile_steps = initial_steps
        if claude_notes:
            # The hook runs before Claude writes the delivery to its transcript.
            reconcile_steps = initial_steps + [
                {
                    "type": "attachment",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "attachment": {
                        "type": "queued_command",
                        "commandMode": "task-notification",
                        "prompt": first_str(payload, ("prompt",)),
                    },
                }
            ]
        sender_runs = reconcile_parent_background_tasks(base_state_dir, key, reconcile_steps)
        if claude_notes and claude_turn_open(base_state_dir, existing_conv_info, initial_steps):
            # Delivered in the middle of a turn: the task's own run is closed above and
            # the running turn carries on. It is not a prompt.
            sys.stdout.write(out_json + "\n")
            sys.stdout.flush()
            return 0

        # Bind Cursor/Claude child subagent conversations onto their parent subagentStart step if pending.
        if harness in ("cursor", "claude") and not env_session and not explicit_run_id:
            sub_bind = resolve_child_subagent_binding(raw_session, payload, api_base, harness, base_state_dir)
            if sub_bind:
                session_id = first_str(sub_bind, ("session_id",)) or session_id
                base_state_dir = daemon_state_dir(session_id)
                state_dir = base_state_dir
                run_id = first_str(sub_bind, ("run_id",)) or run_id
                is_bg_step = True
                bg_kind = first_str(sub_bind, ("background_kind",)) or "subagent"
                previous_run_id = previous_run_id or first_str(sub_bind, ("previous_run_id",))
                existing_conv_info = load_conv_info(raw_session, api_base=api_base)

        # Detect subagent / delegated worker conversation (step 0 SYSTEM_MESSAGE with sender=<parent_conv_id>, no USER_INPUT,
        # or Antigravity conversation_summaries.db nesting_depth > 0 / parent_conversation_id).
        session_meta = resolve_session_meta(
            raw_session,
            transcript_path=transcript_path,
            payload=payload,
            existing_conv_info=existing_conv_info,
            harness=harness,
        )
        has_foreground_user_input = (
            any(st.get("type") in ("USER_INPUT", "user") for st in head_steps)
            or any(st.get("type") in ("USER_INPUT", "user") for st in initial_steps)
            or bool(first_str(payload, ("lastUserInput", "last_user_input", "prompt", "user_prompt", "userPrompt")))
        )
        par_cid = first_str(session_meta, ("parent_conversation_id",))
        if par_cid == raw_session:
            par_cid = ""
        is_linked_child_conv = bool(
            session_meta.get("is_workflow_agent")
            or int(session_meta.get("nesting_depth") or 0) > 0
            or par_cid
        )
        if not is_linked_child_conv and not existing_conv_info.get("registered_subagent") and not existing_conv_info.get("is_workflow_agent"):
            wf_child = _resolve_workflow_child_from_task_logs(raw_session, harness, api_base, transcript_path=transcript_path)
            if wf_child:
                for wk, wv in wf_child.items():
                    if wv and not session_meta.get(wk):
                        session_meta[wk] = wv
                par_cid = first_str(session_meta, ("parent_conversation_id",))
                is_linked_child_conv = True

        if (existing_conv_info.get("registered_subagent") or existing_conv_info.get("is_workflow_agent")) and (
            not has_foreground_user_input
            or harness in ("cursor", "claude")
            or existing_conv_info.get("is_workflow_agent")
            or is_linked_child_conv
        ):
            is_bg_step = True
            bg_kind = bg_kind or first_str(existing_conv_info, ("background_kind",)) or "subagent"
            previous_run_id = previous_run_id or first_str(existing_conv_info, ("previous_run_id",))
            if par_cid and not previous_run_id:
                previous_run_id = _resolve_parent_workflow_run_id(
                    par_cid,
                    harness,
                    api_base,
                    parent_tool_id=first_str(session_meta, ("parent_tool_id",)),
                    parent_step_idx=int(session_meta.get("parent_step_index") or 0),
                    child_conv=raw_session,
                )
        elif is_linked_child_conv and (
            not has_foreground_user_input or session_meta.get("is_workflow_agent") or bool(par_cid)
        ):
            is_bg_step = True
            bg_kind = bg_kind or "subagent"
            if not previous_run_id:
                previous_run_id = first_str(session_meta, ("parent_run_id",))
            if par_cid and not previous_run_id:
                previous_run_id = _resolve_parent_workflow_run_id(
                    par_cid,
                    harness,
                    api_base,
                    parent_tool_id=first_str(session_meta, ("parent_tool_id",)),
                    parent_step_idx=int(session_meta.get("parent_step_index") or 0),
                    child_conv=raw_session,
                )
        elif head_steps and not has_foreground_user_input:
            first_st = head_steps[0]
            if first_st.get("type") == "SYSTEM_MESSAGE" and first_st.get("step_index", 0) == 0:
                parsed_msgs = parse_system_messages(first_str(first_st, ("content",)))
                if parsed_msgs:
                    sender = parsed_msgs[0].get("sender") or ""
                    if sender and sender != raw_session and "/" not in sender:
                        is_bg_step = True
                        bg_kind = bg_kind or "subagent"
                        p_info = load_conv_info(sender, api_base=api_base)
                        previous_run_id = previous_run_id or first_str(p_info, ("run_id",))

        fg_base_session_id = session_id
        wakeup_file = os.path.join(base_state_dir, "active_wakeup.json")
        last_wakeup_done_file = os.path.join(base_state_dir, "last_wakeup_done.json")
        prev_saved_run = read_last_run_id(base_state_dir, api_base=api_base) or first_str(existing_conv_info, ("run_id",))

        head_user_text = ""
        for h_st in head_steps:
            if h_st.get("type") in ("USER_INPUT", "user"):
                head_user_text = clean_user_prompt(first_str(h_st, ("content",)))
                if head_user_text:
                    break

        last_user_pos = -1
        last_user_step = None
        last_sys_pos = -1
        last_sys_step = None
        for idx_i, st in enumerate(initial_steps):
            if st.get("type") in ("USER_INPUT", "user"):
                last_user_pos = idx_i
                last_user_step = st
            elif st.get("type") == "SYSTEM_MESSAGE":
                last_sys_pos = idx_i
                last_sys_step = st
        cur_u_step_idx = int(last_user_step.get("step_index", last_user_pos)) if isinstance(last_user_step, dict) else -1
        last_user_text = clean_user_prompt(first_str(last_user_step or {}, ("content",))) if last_user_step else ""
        payload_user_text = clean_user_prompt(
            first_str(payload, ("prompt", "user_prompt", "userPrompt", "lastUserInput", "last_user_input"))
        )
        matched_u_step_idx = cur_u_step_idx
        if payload_user_text and last_user_text:
            if not same_user_prompt_text(payload_user_text, last_user_text):
                # Transcript has not flushed the new USER_INPUT yet; do not record the previous turn's step_index.
                matched_u_step_idx = -1
            elif prefers_user_prompt_text(last_user_text, payload_user_text):
                payload_user_text = last_user_text

        # Determine whether PreInvocation starts a new turn (handling both 0-indexed Antigravity and 1-indexed callers).
        is_first_inv = False
        inv_origin = None
        if ev_lower == "preinvocation":
            if inv_num is None or inv_num <= 0:
                is_first_inv = True
                inv_origin = 0
            elif inv_num >= 2:
                is_first_inv = False
            else:
                # inv_num == 1: continuation if the active open turn started at 0 and the foreground prompt did not change.
                w_existing = read_json_file(wakeup_file)
                check_dir = (
                    (first_str(w_existing, ("state_dir",)) or daemon_state_dir(first_str(w_existing, ("session_id",))))
                    if w_existing.get("session_id")
                    else base_state_dir
                )
                cur_tmeta = read_turn_meta(check_dir)
                cur_active_rid = read_active_run_id(check_dir, api_base=api_base)
                has_pending_wakeup = bool(w_existing.get("session_id") and w_existing.get("pending_after_step_idx") is not None)
                cur_turn_start = read_turn_start_exact(check_dir)
                prev_conv_updated = float(existing_conv_info.get("updated_at") or 0.0) if check_dir == base_state_dir else 0.0
                turn_started_after_finalize = bool(
                    cur_tmeta.get("first_inv_num") == 0
                    and cur_turn_start > 0.0
                    and (time.time() - cur_turn_start) < 600.0
                    and (existing_conv_info.get("finalized") is not True or cur_turn_start > prev_conv_updated)
                )
                cur_has_open_turn = bool(
                    cur_active_rid
                    or has_pending_wakeup
                    or has_turn_prompt_sent(check_dir)
                    or turn_started_after_finalize
                    or (
                        check_dir == base_state_dir
                        and existing_conv_info.get("finalized") is False
                        and bool(first_str(existing_conv_info, ("run_id",)))
                    )
                )
                saved_u_idx = int(cur_tmeta.get("user_step_idx", -1)) if "user_step_idx" in cur_tmeta else -1
                fg_sent_prompt = read_turn_prompt_sent(base_state_dir) or (
                    first_str(cur_tmeta, ("turn_prompt",)) if check_dir == base_state_dir else ""
                )
                fg_ref_prompt = (
                    fg_sent_prompt
                    or last_user_text
                    or first_str(existing_conv_info, ("last_fg_prompt",))
                    or head_user_text
                )
                prompt_changed = bool(
                    (not has_pending_wakeup and payload_user_text and fg_ref_prompt and not same_user_prompt_text(payload_user_text, fg_ref_prompt))
                    or (not has_pending_wakeup and cur_u_step_idx >= 0 and saved_u_idx >= 0 and cur_u_step_idx > saved_u_idx)
                )
                if cur_tmeta.get("first_inv_num") == 0 and cur_has_open_turn and not prompt_changed:
                    is_first_inv = False
                    if check_dir == base_state_dir and saved_u_idx < 0 and matched_u_step_idx >= 0:
                        save_turn_meta(check_dir, user_step_idx=matched_u_step_idx)
                else:
                    is_first_inv = True
                    inv_origin = 1
            is_turn_start_ev = is_first_inv

        if is_turn_start_ev:
            harness_pid = resolve_harness_pid()

        if is_turn_start_ev or ev_lower in ("sessionstart", "stop", "sessionend"):
            sweep_idle_conversations(raw_session, endpoint, api_base, key, harness, timeout)

        def _finalize_interrupted_prior_turn() -> None:
            nonlocal previous_run_id
            if explicit_run_id:
                return
            w_prev = read_json_file(wakeup_file)
            if w_prev.get("session_id"):
                w_prev_sess = first_str(w_prev, ("session_id",))
                w_prev_dir = first_str(w_prev, ("state_dir",)) or daemon_state_dir(w_prev_sess)
                w_prev_rid = read_active_run_id(w_prev_dir, api_base=api_base)
                if not w_prev_rid and w_prev.get("finalized") is False:
                    w_prev_rid = read_last_run_id(w_prev_dir, api_base=api_base)
                if w_prev_rid:
                    w_turn_steps = extract_prev_turn_steps(initial_steps, read_turn_start(w_prev_dir))
                    finalize_unfinalized_turn(
                        endpoint,
                        api_base,
                        key,
                        w_prev_sess,
                        "",
                        w_prev_dir,
                        w_prev_rid,
                        w_turn_steps,
                        {},
                        harness,
                        timeout,
                        has_transcript=bool(transcript_path),
                        session_meta=session_meta,
                    )
            if is_bg_step:
                return
            prev_active_rid = read_active_run_id(state_dir, api_base=api_base)
            if (
                not prev_active_rid
                and existing_conv_info.get("finalized") is False
                and not existing_conv_info.get("registered_subagent")
                and not existing_conv_info.get("is_background")
            ):
                prev_active_rid = first_str(existing_conv_info, ("run_id",))
            if not prev_active_rid:
                return
            prev_turn_ts = read_turn_start(state_dir)
            prev_sent_p = read_turn_prompt_sent(state_dir)
            cur_p = extract_prompt_for_turn(payload, initial_steps)
            u_count = sum(1 for s in initial_steps if isinstance(s, dict) and s.get("type") in ("USER_INPUT", "user"))
            if (
                prev_sent_p
                and cur_p
                and same_user_prompt_text(prev_sent_p, cur_p)
                and (time.time() - prev_turn_ts) < 1.5
                and u_count <= 1
                and len(initial_steps) <= 1
            ):
                return
            prev_turn_steps = extract_prev_turn_steps(initial_steps, prev_turn_ts)
            finalize_unfinalized_turn(
                endpoint,
                api_base,
                key,
                session_id,
                raw_session,
                state_dir,
                prev_active_rid,
                prev_turn_steps,
                {},
                harness,
                timeout,
                has_transcript=bool(transcript_path),
                session_meta=session_meta,
            )
            if not previous_run_id:
                previous_run_id = prev_active_rid

        deferred_wakeup_prompt_span = None

        if ev_lower in ("beforeagent", "userpromptsubmit", "beforesubmitprompt", "taskstart"):
            if not (existing_conv_info.get("registered_subagent") and existing_conv_info.get("finalized") is False and existing_conv_info.get("prompt_sent")):
                _finalize_interrupted_prior_turn()
                if harness == "claude" and not claude_notes:
                    close_claude_agents(base_state_dir, key)
                try:
                    os.remove(wakeup_file)
                except Exception:
                    pass
                if claude_notes:
                    # The agent was idle and a finished task woke it: a WAKEUP run under that task.
                    last_note = claude_notes[-1]
                    w_parent = sender_runs.get(last_note["task_id"]) or prev_saved_run
                    w_session = sanitize_id(f"{session_id}-wakeup-{sanitize_id(last_note['task_id'], 24)}-{time.time_ns():x}", 128)
                    w_state_dir = daemon_state_dir(w_session)
                    mark_turn_start(w_state_dir)
                    w_summary = "\n\n".join(task_note_text(n) for n in claude_notes)
                    if len(w_summary) > 4000:
                        w_summary = w_summary[:4000] + "…"
                    payload = dict(payload)
                    payload["_step23_wakeup_prompt"] = w_summary
                    session_id = w_session
                    state_dir = w_state_dir
                    run_id = ""
                    is_bg_step = True
                    bg_kind = "wakeup"
                    previous_run_id = w_parent
                    write_json_file_atomic(
                        wakeup_file,
                        {
                            "session_id": w_session,
                            "state_dir": w_state_dir,
                            "background_kind": "wakeup",
                            "previous_run_id": w_parent,
                            "started_at": time.time(),
                        },
                    )
                else:
                    if not previous_run_id and not is_bg_step and prev_saved_run and not existing_conv_info.get("is_background"):
                        previous_run_id = prev_saved_run
                    fg_turn_prompt = payload_user_text or extract_prompt_for_turn(payload, initial_steps)
                    mark_turn_start(
                        state_dir,
                        user_step_idx=matched_u_step_idx,
                        previous_run_id=previous_run_id if not is_bg_step else "",
                        turn_prompt=fg_turn_prompt if not is_bg_step else "",
                    )
        elif ev_lower == "preinvocation" and is_first_inv:
            known_prev_fg_prompt = (
                read_turn_prompt_sent(base_state_dir)
                or last_user_text
                or first_str(existing_conv_info, ("last_fg_prompt",))
                or head_user_text
            )
            is_new_fg_prompt = bool(
                payload_user_text and known_prev_fg_prompt and not same_user_prompt_text(payload_user_text, known_prev_fg_prompt)
            )
            db_last_u_idx = (
                int(session_meta.get("last_user_input_step_index", -1))
                if "last_user_input_step_index" in session_meta
                else -1
            )
            sys_after_user = last_sys_step is not None and (
                (last_user_pos >= 0 and last_sys_pos > last_user_pos)
                or (
                    last_user_pos < 0
                    and not is_bg_step
                    and bool(prev_saved_run)
                    and (db_last_u_idx < 0 or int(last_sys_step.get("step_index", -1)) > db_last_u_idx)
                )
            )
            fg_tail_slice = initial_steps[last_user_pos:] if last_user_pos >= 0 else initial_steps
            unflushed_after_finalized_fg = bool(
                not is_bg_step
                and not is_new_fg_prompt
                and not sys_after_user
                and existing_conv_info.get("finalized") is True
                and transcript_path
                and initial_steps
                and turn_steps_completed(fg_tail_slice)
            )
            if is_bg_step and last_user_pos < 0:
                # Subagent conversation: keep pre-created run_id if parent invoke_subagent already minted it.
                if not prev_saved_run or existing_conv_info.get("finalized"):
                    mark_turn_start(state_dir, first_inv_num=inv_origin)
                else:
                    save_turn_meta(state_dir, first_inv_num=inv_origin)
            elif not is_new_fg_prompt and (sys_after_user or unflushed_after_finalized_fg):
                # Async SYSTEM_MESSAGE wakeup or post-completion turn whose trigger step has not flushed yet.
                _finalize_interrupted_prior_turn()
                prev_max_idx = max(
                    (int(s.get("step_index", i)) for i, s in enumerate(initial_steps) if isinstance(s, dict)),
                    default=-1,
                )
                unclaimed_sys_idx = -1
                if sys_after_user:
                    w_step_idx = int(last_sys_step.get("step_index", last_sys_pos))
                    last_done_wakeup = read_json_file(last_wakeup_done_file)
                    done_wakeup_idx = int(last_done_wakeup.get("step_index", -1)) if last_done_wakeup else -1
                    if w_step_idx > done_wakeup_idx:
                        unclaimed_sys_idx = w_step_idx
                    need_defer = (w_step_idx <= done_wakeup_idx) or turn_steps_completed(initial_steps[last_sys_pos:])
                else:
                    w_step_idx = prev_max_idx
                    need_defer = True

                resolved_to_fg = False
                if need_defer and transcript_path:
                    # Transcript has not flushed the new SYSTEM_MESSAGE or queued USER_INPUT yet; poll briefly.
                    for _ in range(4):
                        time.sleep(0.035)
                        refreshed = read_transcript_tail(transcript_path)
                        newer_u_pos = -1
                        newer_user = None
                        newer_s_pos = -1
                        newer_sys = None
                        for r_i, r_st in enumerate(refreshed):
                            r_idx = int(r_st.get("step_index", r_i))
                            if r_idx <= prev_max_idx:
                                continue
                            if r_st.get("type") in ("USER_INPUT", "user"):
                                newer_u_pos = r_i
                                newer_user = r_st
                            elif r_st.get("type") == "SYSTEM_MESSAGE":
                                newer_s_pos = r_i
                                newer_sys = r_st
                        if newer_user is not None:
                            initial_steps = refreshed
                            last_user_pos = newer_u_pos
                            last_user_step = newer_user
                            cur_u_step_idx = int(newer_user.get("step_index", newer_u_pos))
                            last_user_text = clean_user_prompt(first_str(newer_user, ("content",)))
                            matched_u_step_idx = cur_u_step_idx
                            payload = dict(payload)
                            if last_user_text:
                                payload["prompt"] = last_user_text
                                payload_user_text = last_user_text
                            resolved_to_fg = True
                            break
                        if newer_sys is not None:
                            initial_steps = refreshed
                            sender_runs = reconcile_parent_background_tasks(base_state_dir, key, initial_steps)
                            last_sys_pos = newer_s_pos
                            last_sys_step = newer_sys
                            w_step_idx = int(newer_sys.get("step_index", newer_s_pos))
                            sys_after_user = True
                            need_defer = False
                            break

                if resolved_to_fg:
                    try:
                        os.remove(wakeup_file)
                    except Exception:
                        pass
                    if not previous_run_id and not is_bg_step and prev_saved_run and not existing_conv_info.get("is_background"):
                        previous_run_id = prev_saved_run
                    fg_turn_prompt = payload_user_text or extract_prompt_for_turn(payload, initial_steps)
                    mark_turn_start(
                        state_dir,
                        first_inv_num=inv_origin,
                        user_step_idx=matched_u_step_idx,
                        previous_run_id=previous_run_id if not is_bg_step else "",
                        turn_prompt=fg_turn_prompt if not is_bg_step else "",
                    )
                else:
                    payload = dict(payload)
                    if need_defer:
                        # Defer prompt emission until the new SYSTEM_MESSAGE or queued USER_INPUT flushes on the next hook event.
                        defer_idx = max(prev_max_idx, w_step_idx)
                        w_session = sanitize_id(f"{session_id}-wakeup-next-{defer_idx + 1}-{time.time_ns()}", 128)
                        w_state_dir = daemon_state_dir(w_session)
                        mark_turn_start(w_state_dir, first_inv_num=inv_origin, user_step_idx=matched_u_step_idx)
                        payload["_step23_wakeup_pending"] = True
                        session_id = w_session
                        state_dir = w_state_dir
                        run_id = ""
                        is_bg_step = True
                        bg_kind = "wakeup"
                        previous_run_id = prev_saved_run
                        write_json_file_atomic(
                            wakeup_file,
                            {
                                "session_id": w_session,
                                "state_dir": w_state_dir,
                                "background_kind": "wakeup",
                                "previous_run_id": prev_saved_run,
                                "pending_after_step_idx": defer_idx,
                                "unclaimed_sys_idx": unclaimed_sys_idx,
                                "had_prior_sys": bool(sys_after_user),
                                "fallback_fg_prompt": payload_user_text,
                                "started_at": time.time(),
                            },
                        )
                    else:
                        msgs = parse_system_messages(first_str(last_sys_step, ("content",)))
                        last_msg = msgs[-1] if msgs else {}
                        w_sender = last_msg.get("sender") or ""
                        w_content = (last_msg.get("content") or "").strip()
                        w_kind = "wakeup"
                        if "Timer:" in w_content or "Cron" in w_content or (not w_sender and w_content):
                            w_kind = "schedule"
                        w_parent = sender_runs.get(w_sender) or prev_saved_run
                        w_session = sanitize_id(f"{session_id}-wakeup-{w_step_idx}", 128)
                        w_state_dir = daemon_state_dir(w_session)
                        mark_turn_start(w_state_dir, first_inv_num=inv_origin, user_step_idx=matched_u_step_idx)
                        w_summary = w_content if w_content else f"Background wakeup ({w_step_idx})"
                        if len(w_summary) > 4000:
                            w_summary = w_summary[:4000] + "…"
                        payload["_step23_wakeup_prompt"] = w_summary
                        session_id = w_session
                        state_dir = w_state_dir
                        run_id = ""
                        is_bg_step = True
                        bg_kind = w_kind
                        previous_run_id = w_parent
                        write_json_file_atomic(
                            wakeup_file,
                            {
                                "session_id": w_session,
                                "state_dir": w_state_dir,
                                "background_kind": w_kind,
                                "previous_run_id": w_parent,
                                "step_index": w_step_idx,
                                "started_at": time.time(),
                            },
                        )
            else:
                _finalize_interrupted_prior_turn()
                try:
                    os.remove(wakeup_file)
                except Exception:
                    pass
                if not previous_run_id and not is_bg_step and prev_saved_run and not existing_conv_info.get("is_background"):
                    previous_run_id = prev_saved_run
                fg_turn_prompt = payload_user_text or extract_prompt_for_turn(payload, initial_steps)
                mark_turn_start(
                    state_dir,
                    first_inv_num=inv_origin,
                    user_step_idx=matched_u_step_idx,
                    previous_run_id=previous_run_id if not is_bg_step else "",
                    turn_prompt=fg_turn_prompt if not is_bg_step else "",
                )
        else:
            w_active = read_json_file(wakeup_file)
            if w_active.get("session_id"):
                session_id = first_str(w_active, ("session_id",))
                state_dir = first_str(w_active, ("state_dir",)) or daemon_state_dir(session_id)
                is_bg_step = True
                bg_kind = first_str(w_active, ("background_kind",)) or "wakeup"
                previous_run_id = first_str(w_active, ("previous_run_id",))
                pending_after = w_active.get("pending_after_step_idx")
                if pending_after is not None and not has_turn_prompt_sent(state_dir):
                    newer_user = None
                    newer_sys = None
                    for r_i, r_st in enumerate(initial_steps):
                        r_idx = int(r_st.get("step_index", r_i))
                        if r_idx <= int(pending_after):
                            continue
                        if r_st.get("type") in ("USER_INPUT", "user"):
                            newer_user = r_st
                        elif r_st.get("type") == "SYSTEM_MESSAGE":
                            newer_sys = r_st
                    fg_fallback = first_str(w_active, ("fallback_fg_prompt",))
                    payload_changed_to_fg = bool(
                        ev_lower == "preinvocation"
                        and payload_user_text
                        and fg_fallback
                        and not same_user_prompt_text(payload_user_text, fg_fallback)
                    )
                    if newer_user is not None or payload_changed_to_fg:
                        w_temp_dir = state_dir
                        try:
                            os.remove(wakeup_file)
                        except Exception:
                            pass
                        if w_temp_dir and w_temp_dir != base_state_dir:
                            shutil.rmtree(w_temp_dir, ignore_errors=True)
                        session_id = fg_base_session_id
                        state_dir = base_state_dir
                        run_id = ""
                        is_bg_step = False
                        bg_kind = ""
                        previous_run_id = prev_saved_run
                        fg_prompt = (
                            clean_user_prompt(first_str(newer_user, ("content",)))
                            if newer_user is not None
                            else payload_user_text
                        ) or payload_user_text
                        u_idx = int(newer_user.get("step_index", -1)) if newer_user is not None else -1
                        mark_turn_start(base_state_dir, first_inv_num=0, user_step_idx=u_idx)
                        now_ev_ns = parse_iso_ns(first_str(payload, ("timestamp", "created_at", "createdAt")))
                        if newer_user is not None:
                            u_ts_ns = parse_iso_ns(first_str(newer_user, ("created_at",)))
                            prev_max_ns = 0
                            for prev_st in initial_steps:
                                if prev_st is newer_user:
                                    break
                                p_iso = first_str(prev_st, ("created_at", "timestamp", "ts"))
                                if p_iso:
                                    prev_max_ns = max(prev_max_ns, parse_iso_ns(p_iso))
                            if prev_max_ns > 0 and u_ts_ns < prev_max_ns:
                                u_ts_ns = now_ev_ns if now_ev_ns >= prev_max_ns else prev_max_ns
                            u_seed = f"user_input:{u_idx}"
                        else:
                            u_ts_ns = now_ev_ns
                            u_seed = f"user_input::{hashlib.sha256(fg_prompt.encode('utf-8')).hexdigest()[:16]}"
                        w_model = first_str(payload, ("modelName", "model_name", "model", "request_model", "requestModel"))
                        if fg_prompt:
                            deferred_wakeup_prompt_span = make_span(
                                session_id=session_id,
                                raw_session=safe_session,
                                run_id="",
                                harness=harness,
                                model=w_model,
                                hook_event="UserPromptSubmit",
                                span_seed=u_seed,
                                start_ns=u_ts_ns,
                                extra_attrs={
                                    "gen_ai.operation.name": "chat",
                                    "gen_ai.input.messages": fg_prompt,
                                },
                            )
                            deferred_wakeup_prompt_span = _stamp_span_hostname(
                                [deferred_wakeup_prompt_span], resolve_hostname(payload)
                            )[0]
                        payload = dict(payload)
                        if fg_prompt:
                            payload["prompt"] = fg_prompt
                        payload["_step23_wakeup_pending"] = True
                    elif newer_sys is not None:
                        msgs = parse_system_messages(first_str(newer_sys, ("content",)))
                        last_msg = msgs[-1] if msgs else {}
                        w_sender = last_msg.get("sender") or ""
                        w_content = (last_msg.get("content") or "").strip()
                        w_step_idx = int(newer_sys.get("step_index", 0))
                        w_kind = "wakeup"
                        if "Timer:" in w_content or "Cron" in w_content or (not w_sender and w_content):
                            w_kind = "schedule"
                        w_parent = sender_runs.get(w_sender) or previous_run_id
                        w_summary = w_content if w_content else f"Background wakeup ({w_step_idx})"
                        if len(w_summary) > 4000:
                            w_summary = w_summary[:4000] + "…"
                        bg_kind = w_kind
                        previous_run_id = w_parent
                        w_active.pop("pending_after_step_idx", None)
                        w_active["step_index"] = w_step_idx
                        w_active["background_kind"] = w_kind
                        w_active["previous_run_id"] = w_parent
                        write_json_file_atomic(wakeup_file, w_active)
                        if ev_lower == "preinvocation":
                            payload = dict(payload)
                            payload["_step23_wakeup_prompt"] = w_summary
                        else:
                            w_ts_ns = parse_iso_ns(first_str(newer_sys, ("created_at",)))
                            w_model = first_str(payload, ("modelName", "model_name", "model", "request_model", "requestModel"))
                            deferred_wakeup_prompt_span = make_span(
                                session_id=session_id,
                                raw_session=safe_session,
                                run_id=read_last_run_id(state_dir, api_base=api_base),
                                harness=harness,
                                model=w_model,
                                hook_event="UserPromptSubmit",
                                span_seed=f"sys_input:{w_step_idx}:{hashlib.sha256(w_summary.encode('utf-8')).hexdigest()[:12]}",
                                start_ns=w_ts_ns,
                                extra_attrs={
                                    "gen_ai.operation.name": "chat",
                                    "gen_ai.input.messages": w_summary,
                                },
                            )
                            deferred_wakeup_prompt_span = _stamp_span_hostname([deferred_wakeup_prompt_span], resolve_hostname(payload))[0]
                            payload = dict(payload)
                            payload["_step23_wakeup_prompt"] = w_summary
                    elif is_stop_event and int(w_active.get("unclaimed_sys_idx", -1)) >= 0 and last_sys_step is not None:
                        msgs = parse_system_messages(first_str(last_sys_step, ("content",)))
                        last_msg = msgs[-1] if msgs else {}
                        w_sender = last_msg.get("sender") or ""
                        w_content = (last_msg.get("content") or "").strip()
                        w_step_idx = int(w_active.get("unclaimed_sys_idx", 0))
                        w_kind = "wakeup"
                        if "Timer:" in w_content or "Cron" in w_content or (not w_sender and w_content):
                            w_kind = "schedule"
                        w_parent = sender_runs.get(w_sender) or previous_run_id
                        w_summary = w_content if w_content else f"Background wakeup ({w_step_idx})"
                        if len(w_summary) > 4000:
                            w_summary = w_summary[:4000] + "…"
                        bg_kind = w_kind
                        previous_run_id = w_parent
                        w_active.pop("pending_after_step_idx", None)
                        w_active["step_index"] = w_step_idx
                        w_active["background_kind"] = w_kind
                        w_active["previous_run_id"] = w_parent
                        write_json_file_atomic(wakeup_file, w_active)
                        w_ts_ns = parse_iso_ns(first_str(last_sys_step, ("created_at",)))
                        w_model = first_str(payload, ("modelName", "model_name", "model", "request_model", "requestModel"))
                        deferred_wakeup_prompt_span = make_span(
                            session_id=session_id,
                            raw_session=safe_session,
                            run_id=read_last_run_id(state_dir, api_base=api_base),
                            harness=harness,
                            model=w_model,
                            hook_event="UserPromptSubmit",
                            span_seed=f"sys_input:{w_step_idx}:{hashlib.sha256(w_summary.encode('utf-8')).hexdigest()[:12]}",
                            start_ns=w_ts_ns,
                            extra_attrs={
                                "gen_ai.operation.name": "chat",
                                "gen_ai.input.messages": w_summary,
                            },
                        )
                        deferred_wakeup_prompt_span = _stamp_span_hostname(
                            [deferred_wakeup_prompt_span], resolve_hostname(payload)
                        )[0]
                        payload = dict(payload)
                        payload["_step23_wakeup_prompt"] = w_summary
                    elif is_stop_event and not w_active.get("had_prior_sys") and fg_fallback:
                        w_temp_dir = state_dir
                        try:
                            os.remove(wakeup_file)
                        except Exception:
                            pass
                        if w_temp_dir and w_temp_dir != base_state_dir:
                            shutil.rmtree(w_temp_dir, ignore_errors=True)
                        session_id = fg_base_session_id
                        state_dir = base_state_dir
                        run_id = ""
                        is_bg_step = False
                        bg_kind = ""
                        previous_run_id = prev_saved_run
                        mark_turn_start(base_state_dir, first_inv_num=0)
                        now_ev_ns = parse_iso_ns(first_str(payload, ("timestamp", "created_at", "createdAt")))
                        w_model = first_str(payload, ("modelName", "model_name", "model", "request_model", "requestModel"))
                        deferred_wakeup_prompt_span = make_span(
                            session_id=session_id,
                            raw_session=safe_session,
                            run_id="",
                            harness=harness,
                            model=w_model,
                            hook_event="UserPromptSubmit",
                            span_seed=f"user_input::{hashlib.sha256(fg_fallback.encode('utf-8')).hexdigest()[:16]}",
                            start_ns=now_ev_ns,
                            extra_attrs={
                                "gen_ai.operation.name": "chat",
                                "gen_ai.input.messages": fg_fallback,
                            },
                        )
                        deferred_wakeup_prompt_span = _stamp_span_hostname(
                            [deferred_wakeup_prompt_span], resolve_hostname(payload)
                        )[0]
                        payload = dict(payload)
                        payload["prompt"] = fg_fallback
                        payload["_step23_wakeup_pending"] = True
                    elif ev_lower == "preinvocation":
                        payload = dict(payload)
                        payload["_step23_wakeup_pending"] = True

        daemon_rid = read_daemon_run_id(state_dir)
        if ev_lower in ("pretooluse", "beforetool", "beforeshellexecution", "beforemcpexecution"):
            need_daemon, cdp_url = resolve_tool_cdp_url(payload)
            if need_daemon:
                steps = initial_steps or read_transcript_tail(transcript_path)
                # Claude sends no prompt with a tool call; use the one this turn sent.
                prompt = (
                    extract_prompt_for_turn(payload, steps)
                    or read_turn_prompt_sent(state_dir)
                    or (first_str(existing_conv_info, ("last_fg_prompt",)) if not is_bg_step else "")
                    or (head_user_text if not is_bg_step else "")
                )
                started_rid = ensure_daemon(
                    api_base,
                    key,
                    session_id,
                    state_dir,
                    prompt,
                    timeout,
                    cdp_url=cdp_url,
                    previous_run_id=previous_run_id,
                    is_background=is_bg_step,
                    background_kind=bg_kind,
                )
                if started_rid:
                    daemon_rid = started_rid
        elif os.environ.get("STEP23_EAGER_DAEMON", "").strip().lower() in ("1", "true", "yes") and ev_lower in (
            "preinvocation",
            "beforeagent",
            "userpromptsubmit",
            "beforesubmitprompt",
            "taskstart",
        ):
            steps = initial_steps or read_transcript_tail(transcript_path)
            prompt = extract_prompt_for_turn(payload, steps)
            started_rid = ensure_daemon(
                api_base,
                key,
                session_id,
                state_dir,
                prompt,
                timeout,
                previous_run_id=previous_run_id,
                is_background=is_bg_step,
                background_kind=bg_kind,
            )
            if started_rid:
                daemon_rid = started_rid

        was_unfinalized = bool(read_active_run_id(state_dir, api_base=api_base)) or (
            state_dir == base_state_dir and existing_conv_info.get("finalized") is False
        )
        if not run_id and daemon_rid:
            run_id = daemon_rid
        if not run_id:
            run_id = read_last_run_id(state_dir, api_base=api_base)
        if not run_id and is_bg_step and state_dir == base_state_dir and not existing_conv_info.get("finalized"):
            run_id = first_str(existing_conv_info, ("run_id",))
        if not previous_run_id and not is_bg_step and not run_id:
            previous_run_id = first_str(read_turn_meta(state_dir), ("previous_run_id",))
        if run_id:
            save_last_run_id(state_dir, run_id, api_base=api_base)
            if not is_stop_event and ev_lower != "sessionstart":
                save_active_run_id(state_dir, run_id, api_base=api_base)

        prev_turn_phase = str((read_json_file(os.path.join(state_dir, "turn_phase.json")) or {}).get("phase") or "")
        next_turn_phase = ""
        if ev_lower in ("pretooluse", "beforetool", "beforeshellexecution", "beforemcpexecution", "beforereadfile"):
            t_phase_name, _, _ = extract_tool_info(payload)
            next_turn_phase = "waiting_for_user" if is_ask_user_tool_name(t_phase_name) else "in_tool"
            save_turn_phase(state_dir, next_turn_phase)
        elif ev_lower in ("notification", "permissionrequest", "permission_request") and is_waiting_notification_payload(
            payload, ev_lower
        ):
            next_turn_phase = "waiting_for_user"
            save_turn_phase(state_dir, next_turn_phase)
        elif is_stop_event:
            next_turn_phase = "stopped"
            save_turn_phase(state_dir, next_turn_phase)
        elif ev_lower != "sessionstart":
            next_turn_phase = "between_steps"
            save_turn_phase(state_dir, next_turn_phase)
        cur_ev_tool_name, _, _ = extract_tool_info(payload)
        is_waiting_transition = (
            prev_turn_phase == "waiting_for_user"
            or next_turn_phase == "waiting_for_user"
            or is_ask_user_tool_name(cur_ev_tool_name)
        )

        prompt_already_sent = has_turn_prompt_sent(state_dir) or (
            is_bg_step
            and state_dir == base_state_dir
            and bool(existing_conv_info.get("prompt_sent"))
            and not existing_conv_info.get("finalized")
        )
        sent_prompt_in_batch = False
        try:
            spans = build_spans(
                payload,
                event_name,
                session_id,
                safe_session,
                run_id,
                harness,
                prompt_already_sent=prompt_already_sent,
                state_dir=state_dir,
            )
            if deferred_wakeup_prompt_span is not None and not prompt_already_sent:
                spans = [deferred_wakeup_prompt_span] + list(spans or [])
            if (
                not run_id
                and not prompt_already_sent
                and not is_bg_step
                and deferred_wakeup_prompt_span is None
                and ev_lower in ("pretooluse", "beforetool", "beforeshellexecution", "beforemcpexecution", "beforereadfile", "beforefileedit")
                and spans
                and not any(sp.get("name") == "gen_ai.client.hook.UserPromptSubmit" for sp in spans)
            ):
                saved_turn_prompt = first_str(read_turn_meta(state_dir), ("turn_prompt",))
                if saved_turn_prompt:
                    rec_payload = payload if payload_user_text else dict(payload, prompt=saved_turn_prompt)
                    rec_spans = build_spans(
                        rec_payload,
                        "PreInvocation",
                        session_id,
                        safe_session,
                        "",
                        harness,
                        prompt_already_sent=False,
                        state_dir=state_dir,
                    )
                    rec_prompts = [sp for sp in (rec_spans or []) if sp.get("name") == "gen_ai.client.hook.UserPromptSubmit"]
                    if rec_prompts:
                        spans = rec_prompts + list(spans)
            has_prompt_span = bool(spans and any(sp.get("name") == "gen_ai.client.hook.UserPromptSubmit" for sp in spans))
            mid_turn_batch_ok = (
                bool(run_id)
                and not is_turn_start_ev
                and not is_stop_event
                and not has_prompt_span
                and not is_waiting_transition
                and ev_lower
                in (
                    "pretooluse",
                    "posttooluse",
                    "beforetool",
                    "aftertool",
                    "beforemodel",
                    "aftermodel",
                    "afteragentthought",
                    "postinvocation",
                    "beforeshellexecution",
                    "aftershellexecution",
                    "beforemcpexecution",
                    "aftermcpexecution",
                    "beforereadfile",
                    "afterreadfile",
                    "afterfileedit",
                )
            )
            if spans:
                exported_rid = export_spans(
                    endpoint,
                    key,
                    session_id,
                    run_id,
                    spans,
                    timeout,
                    harness,
                    previous_run_id=previous_run_id,
                    is_background=is_bg_step,
                    background_kind=bg_kind,
                    session_meta=session_meta,
                    state_dir=state_dir,
                    batch_ok=mid_turn_batch_ok,
                )
            elif is_stop_event and state_dir and os.path.isdir(otel_batch_dir(state_dir)):
                exported_rid = flush_otel_batch(state_dir, endpoint, key, timeout, run_id=run_id)
            else:
                exported_rid = ""
            if has_prompt_span:
                mark_turn_prompt_sent(
                    state_dir,
                    extract_prompt_for_turn(payload, initial_steps) or first_str(read_turn_meta(state_dir), ("turn_prompt",)),
                )
                sent_prompt_in_batch = True
            if exported_rid:
                run_id = exported_rid
                save_last_run_id(state_dir, run_id, api_base=api_base)
                if not is_stop_event and ev_lower != "sessionstart":
                    save_active_run_id(state_dir, run_id, api_base=api_base)
        except Exception:
            pass

        if run_id and state_dir == base_state_dir and not is_stop_event and ev_lower != "sessionstart":
            save_conv_info(
                raw_session,
                {
                    "run_id": run_id,
                    "session_id": session_id,
                    "harness": harness,
                    "harness_pid": harness_pid,
                    "transcript_path": transcript_path,
                    "session_title": session_meta.get("session_title", ""),
                    "agent_name": session_meta.get("agent_name", ""),
                    "agent_role": session_meta.get("agent_role", ""),
                    "parent_conversation_id": session_meta.get("parent_conversation_id", ""),
                    "parent_tool_id": session_meta.get("parent_tool_id", ""),
                    "parent_step_index": session_meta.get("parent_step_index") or None,
                    "is_workflow_agent": True if session_meta.get("is_workflow_agent") else None,
                    "git_repo": session_meta.get("git_repo", ""),
                    "git_branch": session_meta.get("git_branch", ""),
                    "workspace": session_meta.get("workspace", ""),
                    "is_background": is_bg_step,
                    "background_kind": bg_kind if is_bg_step else "",
                    "previous_run_id": previous_run_id,
                    "prompt_sent": True if (prompt_already_sent or sent_prompt_in_batch) else None,
                    "last_fg_prompt": read_turn_prompt_sent(state_dir) if (not is_bg_step or session_meta.get("is_workflow_agent")) else None,
                    "finalized": False,
                },
                api_base=api_base,
            )
            if (not is_bg_step or harness in ("cursor", "claude", "codex") or session_meta.get("is_workflow_agent")) and (
                is_turn_start_ev or not os.path.isfile(os.path.join(state_dir, "turn_watch.json"))
            ):
                spawn_turn_watcher(
                    state_dir=state_dir,
                    raw_session=raw_session,
                    session_id=session_id,
                    transcript_path=transcript_path,
                    endpoint=endpoint,
                    api_base=api_base,
                    harness=harness,
                    harness_pid=harness_pid or int(existing_conv_info.get("harness_pid") or 0),
                    db_path=str(session_meta.get("db_path") or ""),
                )
        elif run_id and state_dir != base_state_dir and not is_stop_event and ev_lower != "sessionstart":
            # Wakeup step: attach a turn watcher against the parent conversation_summaries.db so going IDLE finalizes it.
            w_cur_save = read_json_file(wakeup_file)
            if w_cur_save.get("session_id") == session_id:
                w_cur_save["run_id"] = run_id
                w_cur_save["finalized"] = False
                write_json_file_atomic(wakeup_file, w_cur_save)
            if is_turn_start_ev or not os.path.isfile(os.path.join(state_dir, "turn_watch.json")):
                spawn_turn_watcher(
                    state_dir=state_dir,
                    raw_session=raw_session,
                    session_id=session_id,
                    transcript_path=transcript_path,
                    endpoint=endpoint,
                    api_base=api_base,
                    harness=harness,
                    harness_pid=harness_pid or int(existing_conv_info.get("harness_pid") or 0),
                    db_path=str(session_meta.get("db_path") or ""),
                )

        step_link_text = ""
        try:
            cli_argv = sys.argv[1:]
            if run_id and can_inject_step_link(
                event_name,
                payload,
                harness,
                cli_argv,
                is_turn_start=(is_turn_start_ev or sent_prompt_in_batch),
                is_background=is_bg_step,
            ):
                want_link = step_link_injection_enabled(cli_argv)
                want_prog = progress_bar_enabled(cli_argv)
                step_url = ensure_step_url(api_base, key, run_id, state_dir=state_dir, timeout=timeout) if want_link else ""
                if (not want_link or step_url) and claim_step_link_injection(state_dir, run_id, "preturn"):
                    step_link_text = format_step_link_for_agent(
                        step_url,
                        include_progress_bar=want_prog,
                        include_step_link=want_link,
                        argv=cli_argv,
                    )
        except Exception:
            step_link_text = ""

        try:
            if can_inject_feedback(event_name, payload, harness, sys.argv[1:]):
                fb_items = poll_daemon_feedback(
                    state_dir,
                    api_base,
                    key,
                    run_id,
                    timeout,
                    allow_bg_spawn=(ev_lower != "stop"),
                    is_stop=(ev_lower == "stop"),
                )
                if fb_items:
                    feedback_text = format_feedback_for_agent(fb_items)
                    if feedback_text and ev_lower == "stop":
                        is_stop_event = False
                        if run_id:
                            save_active_run_id(state_dir, run_id, api_base=api_base)
        except Exception:
            pass

        combined_inject = "\n\n".join(part for part in (step_link_text, feedback_text) if part)
        if combined_inject:
            out_json = stdout_for_event(event_name, payload, sys.argv[1:], combined_inject)

        try:
            if ev_lower in ("posttooluse", "aftertool", "aftershellexecution", "aftermcpexecution", "afterfileedit") and run_id:
                if harness == "claude":
                    handle_claude_agent_result(
                        payload,
                        run_id,
                        fg_base_session_id,
                        raw_session,
                        base_state_dir,
                        endpoint,
                        api_base,
                        key,
                        harness,
                        timeout,
                    )
                art_dir = artifact_dir_for(payload, raw_session)
                _, _, tool_args = extract_tool_info(payload)
                upload_cli_screenshots(api_base, key, run_id, state_dir, tool_args, timeout)
                tool_steps = initial_steps or read_transcript_tail(transcript_path)
                upload_tool_images(api_base, key, run_id, state_dir, payload, tool_steps, art_dir, timeout)
                upload_artifacts(api_base, key, run_id, state_dir, art_dir, timeout, images_only=True)
                handle_post_tool_background(
                    payload,
                    tool_steps,
                    endpoint,
                    api_base,
                    key,
                    session_id,
                    raw_session,
                    run_id,
                    base_state_dir,
                    harness,
                    timeout,
                )
        except Exception:
            pass

        try:
            if ev_lower != "sessionstart" and run_id:
                bg_dir_check = os.path.join(_turn_markers_dir(state_dir), "hydrated_posttool_bg")
                if os.path.isdir(bg_dir_check):
                    bg_steps = initial_steps or read_transcript_tail(transcript_path)
                    flush_hydrated_posttool_backgrounds(
                        state_dir,
                        bg_steps,
                        endpoint,
                        api_base,
                        key,
                        session_id,
                        raw_session,
                        run_id,
                        base_state_dir,
                        harness,
                        timeout,
                    )
        except Exception:
            pass

        try:
            if ev_lower in ("postinvocation", "stop", "taskcomplete", "sessionend", "afteragent", "afteragentresponse") and run_id:
                art_dir = artifact_dir_for(payload, raw_session)
                end_steps = initial_steps or read_transcript_tail(transcript_path)
                upload_artifacts(api_base, key, run_id, state_dir, art_dir, timeout)
                upload_response_images(api_base, key, run_id, state_dir, payload, end_steps, art_dir, timeout)
        except Exception:
            pass
    except Exception:
        pass
    finally:
        if is_stop_event:
            try:
                if not run_id:
                    run_id = read_daemon_run_id(state_dir) or read_last_run_id(state_dir, api_base=api_base)
            except Exception:
                pass
            try:
                stop_daemon(api_base, state_dir, session_id=session_id)
            except Exception:
                pass
            try:
                clear_active_run_id(state_dir)
                finalize_open_subagent_hooks(base_state_dir, endpoint, api_base, key, harness, timeout, payload=payload)
                if harness == "claude":
                    close_claude_agents(base_state_dir, key, include_async=ev_lower == "sessionend")
                w_done_info = read_json_file(os.path.join(base_state_dir, "active_wakeup.json"))
                if run_id:
                    if state_dir and os.path.isdir(otel_batch_dir(state_dir)):
                        try:
                            flush_otel_batch(state_dir, endpoint, key, min(timeout, 2.0), run_id=run_id)
                        except Exception:
                            pass
                    tp_end = first_str(payload, ("transcriptPath", "transcript_path"))
                    stop_meta = resolve_session_meta(raw_session, transcript_path=tp_end, payload=payload, harness=harness)
                    if ev_lower in ("stop", "taskcomplete", "afteragent"):
                        stop_steps = read_transcript_tail(tp_end)
                        finalize_from_hook(api_base, key, run_id, payload, stop_steps, timeout, session_meta=stop_meta)
                        if state_dir == base_state_dir:
                            save_conv_info(raw_session, {"run_id": run_id, "finalized": True, "prompt_sent": False, "killed": bool(stop_meta.get("killed"))}, api_base=api_base)
                        elif w_done_info.get("step_index") is not None:
                            write_json_file_atomic(
                                os.path.join(base_state_dir, "last_wakeup_done.json"),
                                {
                                    "step_index": int(w_done_info.get("step_index", -1)),
                                    "run_id": run_id,
                                    "at": time.time(),
                                },
                            )
                    elif was_unfinalized:
                        stop_steps = read_transcript_tail(tp_end)
                        prev_turn_steps = extract_prev_turn_steps(stop_steps, read_turn_start(state_dir))
                        finalize_unfinalized_turn(
                            endpoint,
                            api_base,
                            key,
                            session_id,
                            raw_session if state_dir == base_state_dir else "",
                            state_dir,
                            run_id,
                            prev_turn_steps,
                            payload,
                            harness,
                            timeout,
                            has_transcript=bool(tp_end),
                            session_meta=stop_meta,
                        )
                try:
                    os.remove(os.path.join(base_state_dir, "active_wakeup.json"))
                except Exception:
                    pass
                maybe_spawn_reconciler_daemon(api_base, key)
            except Exception:
                pass

    sys.stdout.write(out_json + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        try:
            sys.stdout.write('{"decision": "allow"}\n')
            sys.stdout.flush()
        except Exception:
            pass
        raise SystemExit(0)
