#!/usr/bin/env python3
"""Sync shared assets/skills/scripts into all harness plugins and validate bundles.

Maintains two separate official plugin lines across all 5 harnesses:
  1. `23step`          — Pure Streamable HTTP MCP + OAuth 2.1 inspection plugins (strictly 0 hooks)
  2. `23step-recorder` — Opt-in telemetry recording hook plugins + browser OAuth login CLI

Usage:
  python3 scripts/sync_and_validate.py --sync [--from-core ../23Step.com]
  python3 scripts/sync_and_validate.py --check
"""
import argparse
import json
import os
import py_compile
import re
import shutil
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHARED_SKILLS = ROOT / "shared" / "skills"
SHARED_RECORDER_SKILLS = ROOT / "shared" / "recorder-skills"
SHARED_ASSETS = ROOT / "shared" / "assets"
SHARED_BRIDGE = ROOT / "shared" / "scripts" / "mcp_bridge.py"
SHARED_OTEL = ROOT / "shared" / "scripts" / "step23_otel.py"
SHARED_CURSOR_OTEL = ROOT / "shared" / "scripts" / "cursor_step23_otel.py"
SHARED_LOGIN = ROOT / "shared" / "scripts" / "step23_login.py"

SKILL_TARGETS = [
    ROOT / "skills",  # Root Gemini CLI extension auto-discovery
    ROOT / "plugins" / "claude" / "skills",
    ROOT / "plugins" / "cursor" / "skills",
    ROOT / "plugins" / "codex" / "skills",
    ROOT / "plugins" / "gemini" / "skills",
    ROOT / "plugins" / "antigravity" / "skills",
]

RECORDER_SKILL_TARGETS = [
    ROOT / "plugins" / "claude-recorder" / "skills",
    ROOT / "plugins" / "cursor-recorder" / "skills",
    ROOT / "plugins" / "codex-recorder" / "skills",
    ROOT / "plugins" / "gemini-recorder" / "skills",
    ROOT / "plugins" / "antigravity-recorder" / "skills",
]

ASSET_TARGETS = [
    (ROOT / "plugins" / "claude" / "assets", [("logo.png", "icon.png")]),
    (ROOT / "plugins" / "cursor" / "assets", [("logo.svg", "logo.svg")]),
    (ROOT / "plugins" / "codex" / "assets", [("logo.svg", "logo.svg"), ("logo.png", "logo.png")]),
    (ROOT / "plugins" / "antigravity" / "assets", [("logo.svg", "logo.svg")]),
    (ROOT / "plugins" / "claude-recorder" / "assets", [("logo.png", "icon.png")]),
    (ROOT / "plugins" / "cursor-recorder" / "assets", [("logo.svg", "logo.svg")]),
    (ROOT / "plugins" / "codex-recorder" / "assets", [("logo.svg", "logo.svg"), ("logo.png", "logo.png")]),
    (ROOT / "plugins" / "antigravity-recorder" / "assets", [("logo.svg", "logo.svg")]),
]

RECORDER_SCRIPT_TARGETS = [
    (ROOT / "plugins" / "claude-recorder" / "scripts", [SHARED_OTEL, SHARED_LOGIN]),
    (ROOT / "plugins" / "cursor-recorder" / "scripts", [SHARED_OTEL, SHARED_CURSOR_OTEL, SHARED_LOGIN]),
    (ROOT / "plugins" / "codex-recorder" / "scripts", [SHARED_OTEL, SHARED_LOGIN]),
    (ROOT / "plugins" / "gemini-recorder" / "scripts", [SHARED_OTEL, SHARED_LOGIN]),
    (ROOT / "plugins" / "antigravity-recorder" / "scripts", [SHARED_OTEL, SHARED_LOGIN]),
]

PURE_MCP_PLUGIN_DIRS = [
    ROOT / "plugins" / "claude",
    ROOT / "plugins" / "cursor",
    ROOT / "plugins" / "codex",
    ROOT / "plugins" / "gemini",
    ROOT / "plugins" / "antigravity",
]

DEV_URL_ALLOWED_FILENAMES = {
    "step23_otel.py",
    "cursor_step23_otel.py",
    "step23_login.py",
    "sync_and_validate.py",
    "test_recorder_and_login.py",
}

ANTIGRAVITY_ALLOWED_FIELDS = {
    "name",
    "displayName",
    "version",
    "description",
    "logo",
    "suggestedPrompts",
    "author",
    "homepage",
    "repository",
    "disabled",
}

EXPECTED_MCP_URL = "https://mcp.23step.com/mcp"
SECRET_PATTERN = re.compile(r"\bst_(?!REPLACE_WITH_YOUR_|test_|mock_)[A-Za-z0-9_-]{16,}\b")
KEBAB_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def sync_from_core(core_root: Path) -> None:
    agent_src = core_root / ".agents" / "hooks" / "step23_otel.py"
    cursor_src = core_root / ".cursor" / "hooks" / "step23_otel.py"
    if not agent_src.is_file() or not cursor_src.is_file():
        raise SystemExit(
            f"ERROR: --from-core {core_root} must contain .agents/hooks/step23_otel.py and .cursor/hooks/step23_otel.py"
        )
    SHARED_OTEL.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent_src, SHARED_OTEL)
    shutil.copy2(cursor_src, SHARED_CURSOR_OTEL)
    os.chmod(SHARED_OTEL, 0o755)
    os.chmod(SHARED_CURSOR_OTEL, 0o755)


def sync_dir_tree(src: Path, targets: list[Path]) -> None:
    for target in targets:
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(src, target)


def sync_all() -> None:
    sync_dir_tree(SHARED_SKILLS, SKILL_TARGETS)
    sync_dir_tree(SHARED_RECORDER_SKILLS, RECORDER_SKILL_TARGETS)

    for target_dir, mappings in ASSET_TARGETS:
        target_dir.mkdir(parents=True, exist_ok=True)
        expected_names = {dst_name for _, dst_name in mappings}
        for existing in list(target_dir.iterdir()):
            if existing.name not in expected_names:
                if existing.is_dir():
                    shutil.rmtree(existing)
                else:
                    existing.unlink()
        for src_name, dst_name in mappings:
            shutil.copy2(SHARED_ASSETS / src_name, target_dir / dst_name)

    for target_dir, scripts in RECORDER_SCRIPT_TARGETS:
        target_dir.mkdir(parents=True, exist_ok=True)
        expected_names = {s.name for s in scripts}
        for existing in list(target_dir.iterdir()):
            if existing.name not in expected_names:
                if existing.is_dir():
                    shutil.rmtree(existing)
                else:
                    existing.unlink()
        for src in scripts:
            dst = target_dir / src.name
            shutil.copy2(src, dst)
            os.chmod(dst, 0o755)


def load_json(path: Path, errors: list[str]):
    if not path.is_file():
        errors.append(f"Missing required JSON file: {path.relative_to(ROOT)}")
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        errors.append(f"Invalid JSON in {path.relative_to(ROOT)}: {exc}")
        return None


def parse_frontmatter(md_text: str) -> dict[str, str] | None:
    lines = md_text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return None
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        if ":" in line:
            k, v = line.split(":", 1)
            fields[k.strip()] = v.strip()
    return None


def check_no_hooks_in_mcp_plugins(errors: list[str]) -> None:
    """Pure-MCP `23step` bundles and root Gemini extension must strictly stay hook-free."""
    for root_hook in (ROOT / "hooks", ROOT / "hooks.json"):
        if root_hook.exists():
            errors.append(f"Root MCP extension must not ship hooks, found: {root_hook.relative_to(ROOT)}")
    for pdir in PURE_MCP_PLUGIN_DIRS:
        for p in pdir.rglob("*"):
            if p.name in ("hooks", "hooks.json"):
                errors.append(f"Pure-MCP plugin must not ship hooks, found: {p.relative_to(ROOT)}")


def check_no_secrets_or_dev_urls(errors: list[str]) -> None:
    for p in ROOT.rglob("*"):
        if ".git" in p.parts or "__pycache__" in p.parts or not p.is_file():
            continue
        if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".ico", ".pyc"):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if p.name not in DEV_URL_ALLOWED_FILENAMES and "dev.23step.com" in text:
            errors.append(f"Development URL found in {p.relative_to(ROOT)}")
        if SECRET_PATTERN.search(text):
            errors.append(f"Potential hardcoded API key found in {p.relative_to(ROOT)}")


def _check_skill_sync(src_root: Path, targets: list[Path], label: str, errors: list[str]) -> None:
    canonical = sorted(p.relative_to(src_root) for p in src_root.rglob("*") if p.is_file())
    if not canonical:
        errors.append(f"No {label} found under {src_root.relative_to(ROOT)}")
        return

    for rel in canonical:
        if rel.name == "SKILL.md":
            fm = parse_frontmatter((src_root / rel).read_text(encoding="utf-8"))
            if not fm or not fm.get("name") or not fm.get("description"):
                errors.append(f"Invalid SKILL.md frontmatter in {(src_root / rel).relative_to(ROOT)}")
            elif fm["name"] != rel.parent.name:
                errors.append(
                    f"SKILL.md name '{fm['name']}' does not match directory '{rel.parent.name}'"
                )

    for target in targets:
        if not target.is_dir():
            errors.append(f"Missing synced {label} directory: {target.relative_to(ROOT)}")
            continue
        target_files = sorted(p.relative_to(target) for p in target.rglob("*") if p.is_file())
        if target_files != canonical:
            errors.append(f"Synced {label} out of date in {target.relative_to(ROOT)} (run with --sync)")
            continue
        for rel in canonical:
            if (src_root / rel).read_bytes() != (target / rel).read_bytes():
                errors.append(f"Skill content drift in {(target / rel).relative_to(ROOT)} (run with --sync)")


def check_shared_sync(errors: list[str]) -> None:
    _check_skill_sync(SHARED_SKILLS, SKILL_TARGETS, "MCP skills", errors)
    _check_skill_sync(SHARED_RECORDER_SKILLS, RECORDER_SKILL_TARGETS, "recorder skills", errors)

    for target_dir, mappings in ASSET_TARGETS:
        for src_name, dst_name in mappings:
            dst = target_dir / dst_name
            if not dst.is_file():
                errors.append(f"Missing synced asset: {dst.relative_to(ROOT)}")
            elif dst.read_bytes() != (SHARED_ASSETS / src_name).read_bytes():
                errors.append(f"Asset drift in {dst.relative_to(ROOT)} (run with --sync)")

    for src in (SHARED_OTEL, SHARED_CURSOR_OTEL, SHARED_LOGIN):
        if not src.is_file():
            errors.append(f"Missing canonical shared script: {src.relative_to(ROOT)}")

    for target_dir, scripts in RECORDER_SCRIPT_TARGETS:
        for src in scripts:
            dst = target_dir / src.name
            if not dst.is_file():
                errors.append(f"Missing synced recorder script: {dst.relative_to(ROOT)}")
                continue
            if src.is_file() and dst.read_bytes() != src.read_bytes():
                errors.append(f"Recorder script drift in {dst.relative_to(ROOT)} (run with --sync)")
            mode = os.stat(dst).st_mode
            if not (mode & stat.S_IXUSR):
                errors.append(f"Recorder script is not executable: {dst.relative_to(ROOT)}")


def validate_marketplace(path: Path, expected_entries: list[tuple[str, str]], errors: list[str]) -> None:
    data = load_json(path, errors)
    if not isinstance(data, dict):
        return
    if not data.get("name") or not KEBAB_PATTERN.match(str(data["name"])):
        errors.append(f"Invalid marketplace name in {path.relative_to(ROOT)}")
    if not isinstance(data.get("owner"), dict) or not data["owner"].get("name"):
        errors.append(f"Missing owner.name in {path.relative_to(ROOT)}")
    plugins = data.get("plugins")
    if not isinstance(plugins, list) or len(plugins) < len(expected_entries):
        errors.append(f"Missing expected plugins in {path.relative_to(ROOT)}")
        return
    by_name = {entry.get("name"): entry for entry in plugins if isinstance(entry, dict)}
    for name, expected_source in expected_entries:
        entry = by_name.get(name)
        if not entry:
            errors.append(f"Marketplace {path.relative_to(ROOT)} missing plugin '{name}'")
            continue
        src = entry.get("source")
        if src != expected_source:
            errors.append(f"Expected source '{expected_source}' for '{name}' in {path.relative_to(ROOT)}, got '{src}'")
        elif not (ROOT / src).is_dir():
            errors.append(f"Marketplace source directory does not exist: {src}")


def validate_claude(errors: list[str]) -> None:
    validate_marketplace(
        ROOT / ".claude-plugin" / "marketplace.json",
        [("23step", "./plugins/claude"), ("23step-recorder", "./plugins/claude-recorder")],
        errors,
    )
    # Pure-MCP 23step
    pdir = ROOT / "plugins" / "claude"
    cdir = pdir / ".claude-plugin"
    extra = [p.name for p in cdir.iterdir() if p.name != "plugin.json"]
    if extra:
        errors.append(f"Claude .claude-plugin/ must only contain plugin.json, found: {extra}")
    manifest = load_json(cdir / "plugin.json", errors)
    if isinstance(manifest, dict):
        if manifest.get("name") != "23step" or not KEBAB_PATTERN.match(manifest["name"]):
            errors.append("Invalid Claude plugin.json name")
        if "hooks" in manifest:
            errors.append("Claude MCP plugin.json must not declare hooks")
        icon = manifest.get("icon")
        if not icon or not (pdir / icon).is_file():
            errors.append(f"Claude plugin.json icon missing: {icon}")
        for url_field in ("privacyPolicyUrl", "termsOfServiceUrl", "documentationUrl", "supportUrl"):
            if not str(manifest.get(url_field) or "").startswith("https://"):
                errors.append(f"Claude plugin.json must declare an https:// {url_field}")
    mcp = load_json(pdir / ".mcp.json", errors)
    if isinstance(mcp, dict):
        srv = (mcp.get("mcpServers") or {}).get("23step") or {}
        if srv.get("type") != "http" or srv.get("url") != EXPECTED_MCP_URL:
            errors.append("Claude .mcp.json must declare type='http' and production url")

    # Telemetry recorder 23step-recorder
    rdir = ROOT / "plugins" / "claude-recorder"
    rcdir = rdir / ".claude-plugin"
    rextra = [p.name for p in rcdir.iterdir() if p.name != "plugin.json"]
    if rextra:
        errors.append(f"Claude recorder .claude-plugin/ must only contain plugin.json, found: {rextra}")
    rmanifest = load_json(rcdir / "plugin.json", errors)
    if isinstance(rmanifest, dict):
        if rmanifest.get("name") != "23step-recorder":
            errors.append("Invalid Claude recorder plugin.json name")
        icon = rmanifest.get("icon")
        if not icon or not (rdir / icon).is_file():
            errors.append(f"Claude recorder icon missing: {icon}")
        for url_field in ("privacyPolicyUrl", "termsOfServiceUrl", "documentationUrl", "supportUrl"):
            if not str(rmanifest.get(url_field) or "").startswith("https://"):
                errors.append(f"Claude recorder plugin.json must declare an https:// {url_field}")
    rhooks = load_json(rdir / "hooks" / "hooks.json", errors)
    if isinstance(rhooks, dict):
        hooks = rhooks.get("hooks") or {}
        for ev in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
            if ev not in hooks:
                errors.append(f"Claude recorder hooks.json missing event '{ev}'")
        raw = json.dumps(rhooks)
        if "${CLAUDE_PLUGIN_ROOT}/scripts/step23_otel.py" not in raw:
            errors.append("Claude recorder hooks.json must reference ${CLAUDE_PLUGIN_ROOT}/scripts/step23_otel.py")


def validate_cursor(errors: list[str]) -> None:
    validate_marketplace(
        ROOT / ".cursor-plugin" / "marketplace.json",
        [("23step", "./plugins/cursor"), ("23step-recorder", "./plugins/cursor-recorder")],
        errors,
    )
    pdir = ROOT / "plugins" / "cursor"
    manifest = load_json(pdir / ".cursor-plugin" / "plugin.json", errors)
    if isinstance(manifest, dict):
        if manifest.get("name") != "23step":
            errors.append("Invalid Cursor plugin.json name")
        if "hooks" in manifest:
            errors.append("Cursor MCP plugin.json must not declare hooks")
        for key in ("logo", "mcpServers", "skills", "rules"):
            rel = manifest.get(key)
            if not rel or not (pdir / rel).exists():
                errors.append(f"Cursor manifest path '{key}' missing: {rel}")
            elif str(rel).startswith("./"):
                errors.append(f"Cursor manifest path '{key}' must not start with './': {rel}")
    mcp = load_json(pdir / "mcp.json", errors)
    if isinstance(mcp, dict):
        srv = (mcp.get("mcpServers") or {}).get("23step") or {}
        if srv.get("url") != EXPECTED_MCP_URL:
            errors.append("Cursor mcp.json must point to production url")
        if "headers" in srv:
            errors.append("Cursor mcp.json should use native MCP OAuth 2.1 instead of static headers")
    rule_path = pdir / "rules" / "23step.mdc"
    if not rule_path.is_file() or not parse_frontmatter(rule_path.read_text(encoding="utf-8")):
        errors.append("Cursor rules/23step.mdc must exist with valid frontmatter")

    rdir = ROOT / "plugins" / "cursor-recorder"
    rmanifest = load_json(rdir / ".cursor-plugin" / "plugin.json", errors)
    if isinstance(rmanifest, dict):
        if rmanifest.get("name") != "23step-recorder":
            errors.append("Invalid Cursor recorder plugin.json name")
        for key in ("logo", "hooks", "skills", "rules"):
            rel = rmanifest.get(key)
            if not rel or not (rdir / rel).exists():
                errors.append(f"Cursor recorder manifest path '{key}' missing: {rel}")
            elif str(rel).startswith("./"):
                errors.append(f"Cursor recorder manifest path '{key}' must not start with './': {rel}")
    rhooks = load_json(rdir / "hooks" / "hooks.json", errors)
    if isinstance(rhooks, dict):
        if rhooks.get("version") != 1:
            errors.append("Cursor recorder hooks.json must set version=1")
        hooks = rhooks.get("hooks") or {}
        for ev in ("sessionStart", "beforeSubmitPrompt", "preToolUse", "postToolUse", "stop"):
            if ev not in hooks:
                errors.append(f"Cursor recorder hooks.json missing event '{ev}'")
        if "${CURSOR_PLUGIN_ROOT}/scripts/cursor_step23_otel.py" not in json.dumps(rhooks):
            errors.append("Cursor recorder hooks.json must reference ${CURSOR_PLUGIN_ROOT}/scripts/cursor_step23_otel.py")
    rrule = rdir / "rules" / "23step-recorder.mdc"
    if not rrule.is_file() or not parse_frontmatter(rrule.read_text(encoding="utf-8")):
        errors.append("Cursor recorder rules/23step-recorder.mdc must exist with valid frontmatter")


def validate_codex(errors: list[str]) -> None:
    expected = [("23step", "./plugins/codex"), ("23step-recorder", "./plugins/codex-recorder")]
    validate_marketplace(ROOT / ".agents" / "plugins" / "marketplace.json", expected, errors)
    validate_marketplace(ROOT / ".codex-plugin" / "marketplace.json", expected, errors)

    pdir = ROOT / "plugins" / "codex"
    for manifest_rel in ("plugin.json", ".codex-plugin/plugin.json"):
        manifest = load_json(pdir / manifest_rel, errors)
        if isinstance(manifest, dict):
            if manifest.get("name") != "23step":
                errors.append(f"Invalid Codex {manifest_rel} name")
            if "hooks" in manifest:
                errors.append(f"Codex MCP {manifest_rel} must not declare hooks")
            for key in ("skills", "mcpServers"):
                rel = manifest.get(key)
                if not rel or not (pdir / rel).exists():
                    errors.append(f"Codex {manifest_rel} path '{key}' missing: {rel}")
    root_manifest = load_json(pdir / "plugin.json", errors)
    if isinstance(root_manifest, dict):
        icon = (((root_manifest.get("extensions") or {}).get("com.openai") or {}).get("presentation") or {}).get("icon")
        if not icon or not (pdir / icon).is_file():
            errors.append(f"Codex presentation icon missing: {icon}")
    mcp = load_json(pdir / ".mcp.json", errors)
    if isinstance(mcp, dict):
        srv = (mcp.get("mcpServers") or {}).get("23step") or {}
        if srv.get("type") != "http" or srv.get("url") != EXPECTED_MCP_URL:
            errors.append("Codex .mcp.json must declare type='http' and production url")

    rdir = ROOT / "plugins" / "codex-recorder"
    for manifest_rel in ("plugin.json", ".codex-plugin/plugin.json"):
        manifest = load_json(rdir / manifest_rel, errors)
        if isinstance(manifest, dict):
            if manifest.get("name") != "23step-recorder":
                errors.append(f"Invalid Codex recorder {manifest_rel} name")
            for key in ("skills", "hooks"):
                rel = manifest.get(key)
                if not rel or not (rdir / rel).exists():
                    errors.append(f"Codex recorder {manifest_rel} path '{key}' missing: {rel}")
    r_root = load_json(rdir / "plugin.json", errors)
    if isinstance(r_root, dict):
        icon = (((r_root.get("extensions") or {}).get("com.openai") or {}).get("presentation") or {}).get("icon")
        if not icon or not (rdir / icon).is_file():
            errors.append(f"Codex recorder presentation icon missing: {icon}")
    rhooks = load_json(rdir / "hooks" / "hooks.json", errors)
    if isinstance(rhooks, dict):
        hooks = rhooks.get("hooks") or {}
        for ev in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
            if ev not in hooks:
                errors.append(f"Codex recorder hooks.json missing event '{ev}'")
        if "${CODEX_PLUGIN_ROOT}/scripts/step23_otel.py" not in json.dumps(rhooks):
            errors.append("Codex recorder hooks.json must reference ${CODEX_PLUGIN_ROOT}/scripts/step23_otel.py")


def validate_gemini(errors: list[str]) -> None:
    for base in (ROOT, ROOT / "plugins" / "gemini"):
        manifest = load_json(base / "gemini-extension.json", errors)
        if not isinstance(manifest, dict):
            continue
        if manifest.get("name") != "23step":
            errors.append(f"Invalid Gemini manifest name in {base}")
        ctx_file = manifest.get("contextFileName")
        if not ctx_file or not (base / ctx_file).is_file():
            errors.append(f"Gemini contextFileName missing in {base}: {ctx_file}")
        srv = (manifest.get("mcpServers") or {}).get("23step") or {}
        if srv.get("httpUrl") != EXPECTED_MCP_URL:
            errors.append(f"Gemini manifest in {base} must use httpUrl='{EXPECTED_MCP_URL}'")

    rdir = ROOT / "plugins" / "gemini-recorder"
    rmanifest = load_json(rdir / "gemini-extension.json", errors)
    if isinstance(rmanifest, dict):
        if rmanifest.get("name") != "23step-recorder":
            errors.append("Invalid Gemini recorder gemini-extension.json name")
        ctx_file = rmanifest.get("contextFileName")
        if not ctx_file or not (rdir / ctx_file).is_file():
            errors.append(f"Gemini recorder contextFileName missing: {ctx_file}")
    rhooks = load_json(rdir / "hooks" / "hooks.json", errors)
    if isinstance(rhooks, dict):
        hooks = rhooks.get("hooks") or {}
        for ev in ("SessionStart", "SessionEnd", "BeforeAgent", "AfterAgent", "BeforeTool", "AfterTool"):
            if ev not in hooks:
                errors.append(f"Gemini recorder hooks.json missing event '{ev}'")
        if "${extensionPath}/scripts/step23_otel.py" not in json.dumps(rhooks):
            errors.append("Gemini recorder hooks.json must reference ${extensionPath}/scripts/step23_otel.py")


def validate_antigravity(errors: list[str]) -> None:
    # Pure-MCP 23step
    pdir = ROOT / "plugins" / "antigravity"
    manifest = load_json(pdir / "plugin.json", errors)
    if isinstance(manifest, dict):
        unknown = sorted(set(manifest.keys()) - ANTIGRAVITY_ALLOWED_FIELDS)
        if unknown:
            errors.append(f"Antigravity plugin.json contains unsupported top-level fields: {unknown}")
        if manifest.get("name") != "23step" or not KEBAB_PATTERN.match(manifest["name"]):
            errors.append("Invalid Antigravity plugin.json name")
        logo = manifest.get("logo")
        if not logo or not (pdir / logo).is_file():
            errors.append(f"Antigravity logo missing: {logo}")
        prompts = manifest.get("suggestedPrompts")
        if not isinstance(prompts, list) or not (1 <= len(prompts) <= 3):
            errors.append("Antigravity suggestedPrompts should contain 1 to 3 entries")
    mcp = load_json(pdir / "mcp_config.json", errors)
    if isinstance(mcp, dict):
        srv = (mcp.get("mcpServers") or {}).get("23step") or {}
        if srv.get("url") != EXPECTED_MCP_URL:
            errors.append("Antigravity mcp_config.json must declare native Streamable HTTP url")
        if "command" in srv:
            errors.append("Antigravity mcp_config.json must use native Streamable HTTP + OAuth 2.1 rather than a stdio shim")
    rules_path = pdir / "rules" / "AGENTS.md"
    if not rules_path.is_file():
        errors.append("Antigravity rules/AGENTS.md is missing")
    elif rules_path.read_text(encoding="utf-8").lstrip().startswith("---"):
        errors.append("Antigravity rules/AGENTS.md must be plain markdown without YAML frontmatter")

    # Recorder 23step-recorder
    rdir = ROOT / "plugins" / "antigravity-recorder"
    rmanifest = load_json(rdir / "plugin.json", errors)
    if isinstance(rmanifest, dict):
        unknown = sorted(set(rmanifest.keys()) - ANTIGRAVITY_ALLOWED_FIELDS)
        if unknown:
            errors.append(f"Antigravity recorder plugin.json contains unsupported top-level fields: {unknown}")
        if rmanifest.get("name") != "23step-recorder" or not KEBAB_PATTERN.match(rmanifest["name"]):
            errors.append("Invalid Antigravity recorder plugin.json name")
        logo = rmanifest.get("logo")
        if not logo or not (rdir / logo).is_file():
            errors.append(f"Antigravity recorder logo missing: {logo}")
        prompts = rmanifest.get("suggestedPrompts")
        if not isinstance(prompts, list) or not (1 <= len(prompts) <= 3):
            errors.append("Antigravity recorder suggestedPrompts should contain 1 to 3 entries")
    rhooks = load_json(rdir / "hooks.json", errors)
    if isinstance(rhooks, dict):
        block = rhooks.get("step23-otel") or {}
        for ev in ("SessionStart", "PreInvocation", "PostInvocation", "PreToolUse", "PostToolUse", "Stop"):
            if ev not in block:
                errors.append(f"Antigravity recorder hooks.json missing event '{ev}'")
        if "./scripts/step23_otel.py" not in json.dumps(rhooks):
            errors.append("Antigravity recorder hooks.json must invoke ./scripts/step23_otel.py")
    rrules = rdir / "rules" / "AGENTS.md"
    if not rrules.is_file():
        errors.append("Antigravity recorder rules/AGENTS.md is missing")
    elif rrules.read_text(encoding="utf-8").lstrip().startswith("---"):
        errors.append("Antigravity recorder rules/AGENTS.md must be plain markdown without YAML frontmatter")


def validate_python_syntax(errors: list[str]) -> None:
    files: list[Path] = [SHARED_BRIDGE, SHARED_OTEL, SHARED_CURSOR_OTEL, SHARED_LOGIN, Path(__file__).resolve()]
    for target_dir, scripts in RECORDER_SCRIPT_TARGETS:
        for src in scripts:
            dst = target_dir / src.name
            if dst.is_file():
                files.append(dst)
    for py_file in files:
        if not py_file.is_file():
            continue
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"Python syntax error in {py_file.relative_to(ROOT)}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync and validate 23step harness plugin bundles.")
    parser.add_argument("--sync", action="store_true", help="Sync shared skills, assets, and scripts before checking.")
    parser.add_argument("--check", action="store_true", help="Validate bundles without modifying files.")
    parser.add_argument(
        "--from-core",
        default="",
        help="Optional path to a 23Step.com checkout to refresh shared/scripts/step23_otel.py and cursor_step23_otel.py.",
    )
    args = parser.parse_args()

    if args.from_core:
        sync_from_core(Path(args.from_core).expanduser().resolve())
    if args.sync:
        sync_all()

    errors: list[str] = []
    check_no_hooks_in_mcp_plugins(errors)
    check_no_secrets_or_dev_urls(errors)
    check_shared_sync(errors)
    validate_claude(errors)
    validate_cursor(errors)
    validate_codex(errors)
    validate_gemini(errors)
    validate_antigravity(errors)
    validate_python_syntax(errors)

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    print(
        "OK: all 5 MCP plugins (23step) and all 5 telemetry recorder plugins (23step-recorder) validated cleanly."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
