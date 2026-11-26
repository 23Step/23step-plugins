#!/usr/bin/env python3
"""Sync shared assets/skills/scripts into all harness plugins and validate bundles.

Usage:
  python3 scripts/sync_and_validate.py --sync   # sync shared files, then validate
  python3 scripts/sync_and_validate.py --check  # validate only (default, used in CI)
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
SHARED_ASSETS = ROOT / "shared" / "assets"
SHARED_BRIDGE = ROOT / "shared" / "scripts" / "mcp_bridge.py"

SKILL_TARGETS = [
    ROOT / "skills",  # Root Gemini CLI extension auto-discovery
    ROOT / "plugins" / "claude" / "skills",
    ROOT / "plugins" / "cursor" / "skills",
    ROOT / "plugins" / "codex" / "skills",
    ROOT / "plugins" / "gemini" / "skills",
    ROOT / "plugins" / "antigravity" / "skills",
]

ASSET_TARGETS = [
    (ROOT / "plugins" / "claude" / "assets", [("logo.png", "icon.png")]),
    (ROOT / "plugins" / "cursor" / "assets", [("logo.svg", "logo.svg")]),
    (ROOT / "plugins" / "codex" / "assets", [("logo.svg", "logo.svg"), ("logo.png", "logo.png")]),
    (ROOT / "plugins" / "antigravity" / "assets", [("logo.svg", "logo.svg")]),
]

BRIDGE_TARGETS = [
    ROOT / "plugins" / "antigravity" / "scripts" / "mcp_bridge.py",
]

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
SECRET_PATTERN = re.compile(r"\bst_(?!REPLACE_WITH_YOUR_)[A-Za-z0-9_-]{16,}\b")
KEBAB_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def sync_all() -> None:
    for target in SKILL_TARGETS:
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(SHARED_SKILLS, target)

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

    for dst in BRIDGE_TARGETS:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SHARED_BRIDGE, dst)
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


def check_no_hooks(errors: list[str]) -> None:
    for p in ROOT.rglob("*"):
        if ".git" in p.parts:
            continue
        if p.name == "hooks.json" or p.name == "hooks":
            errors.append(f"Plugin hooks must not exist, found: {p.relative_to(ROOT)}")


def check_no_secrets_or_dev_urls(errors: list[str]) -> None:
    for p in ROOT.rglob("*"):
        if ".git" in p.parts or not p.is_file():
            continue
        if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".ico", ".pyc"):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if p != Path(__file__).resolve():
            if "dev.23step.com" in text:
                errors.append(f"Development URL found in {p.relative_to(ROOT)}")
            if SECRET_PATTERN.search(text):
                errors.append(f"Potential hardcoded API key found in {p.relative_to(ROOT)}")


def check_shared_sync(errors: list[str]) -> None:
    canonical_skills = sorted(p.relative_to(SHARED_SKILLS) for p in SHARED_SKILLS.rglob("*") if p.is_file())
    if not canonical_skills:
        errors.append("No shared skills found under shared/skills/")
        return

    for rel in canonical_skills:
        if rel.name == "SKILL.md":
            fm = parse_frontmatter((SHARED_SKILLS / rel).read_text(encoding="utf-8"))
            if not fm or not fm.get("name") or not fm.get("description"):
                errors.append(f"Invalid SKILL.md frontmatter in shared/skills/{rel}")
            elif fm["name"] != rel.parent.name:
                errors.append(
                    f"SKILL.md name '{fm['name']}' does not match directory '{rel.parent.name}'"
                )

    for target in SKILL_TARGETS:
        if not target.is_dir():
            errors.append(f"Missing synced skills directory: {target.relative_to(ROOT)}")
            continue
        target_files = sorted(p.relative_to(target) for p in target.rglob("*") if p.is_file())
        if target_files != canonical_skills:
            errors.append(f"Synced skills out of date in {target.relative_to(ROOT)} (run with --sync)")
            continue
        for rel in canonical_skills:
            if (SHARED_SKILLS / rel).read_bytes() != (target / rel).read_bytes():
                errors.append(f"Skill content drift in {(target / rel).relative_to(ROOT)} (run with --sync)")

    for target_dir, mappings in ASSET_TARGETS:
        for src_name, dst_name in mappings:
            dst = target_dir / dst_name
            if not dst.is_file():
                errors.append(f"Missing synced asset: {dst.relative_to(ROOT)}")
            elif dst.read_bytes() != (SHARED_ASSETS / src_name).read_bytes():
                errors.append(f"Asset drift in {dst.relative_to(ROOT)} (run with --sync)")

    for dst in BRIDGE_TARGETS:
        if not dst.is_file():
            errors.append(f"Missing synced bridge: {dst.relative_to(ROOT)}")
        else:
            if dst.read_bytes() != SHARED_BRIDGE.read_bytes():
                errors.append(f"Bridge drift in {dst.relative_to(ROOT)} (run with --sync)")
            mode = os.stat(dst).st_mode
            if not (mode & stat.S_IXUSR):
                errors.append(f"Bridge script is not executable: {dst.relative_to(ROOT)}")


def validate_marketplace(path: Path, expected_source: str, errors: list[str]) -> None:
    data = load_json(path, errors)
    if not isinstance(data, dict):
        return
    if not data.get("name") or not KEBAB_PATTERN.match(str(data["name"])):
        errors.append(f"Invalid marketplace name in {path.relative_to(ROOT)}")
    if not isinstance(data.get("owner"), dict) or not data["owner"].get("name"):
        errors.append(f"Missing owner.name in {path.relative_to(ROOT)}")
    plugins = data.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        errors.append(f"Missing plugins array in {path.relative_to(ROOT)}")
        return
    entry = plugins[0]
    if entry.get("name") != "23step":
        errors.append(f"Expected plugin name '23step' in {path.relative_to(ROOT)}")
    src = entry.get("source")
    if src != expected_source:
        errors.append(f"Expected source '{expected_source}' in {path.relative_to(ROOT)}, got '{src}'")
    elif not (ROOT / src).is_dir():
        errors.append(f"Marketplace source directory does not exist: {src}")


def validate_claude(errors: list[str]) -> None:
    validate_marketplace(ROOT / ".claude-plugin" / "marketplace.json", "./plugins/claude", errors)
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
            errors.append("Claude plugin.json must not declare hooks")
        icon = manifest.get("icon")
        if not icon or not (pdir / icon).is_file():
            errors.append(f"Claude plugin.json icon missing: {icon}")
        if not str(manifest.get("privacyPolicyUrl") or "").startswith("https://"):
            errors.append("Claude plugin.json must declare an https:// privacyPolicyUrl")
    mcp = load_json(pdir / ".mcp.json", errors)
    if isinstance(mcp, dict):
        srv = (mcp.get("mcpServers") or {}).get("23step") or {}
        if srv.get("type") != "http" or srv.get("url") != EXPECTED_MCP_URL:
            errors.append("Claude .mcp.json must declare type='http' and production url")


def validate_cursor(errors: list[str]) -> None:
    validate_marketplace(ROOT / ".cursor-plugin" / "marketplace.json", "./plugins/cursor", errors)
    pdir = ROOT / "plugins" / "cursor"
    manifest = load_json(pdir / ".cursor-plugin" / "plugin.json", errors)
    if isinstance(manifest, dict):
        if manifest.get("name") != "23step":
            errors.append("Invalid Cursor plugin.json name")
        if "hooks" in manifest:
            errors.append("Cursor plugin.json must not declare hooks")
        for key in ("logo", "mcpServers", "skills", "rules"):
            rel = manifest.get(key)
            if not rel or not (pdir / rel).exists():
                errors.append(f"Cursor manifest path '{key}' missing: {rel}")
    mcp = load_json(pdir / "mcp.json", errors)
    if isinstance(mcp, dict):
        srv = (mcp.get("mcpServers") or {}).get("23step") or {}
        if srv.get("url") != EXPECTED_MCP_URL:
            errors.append("Cursor mcp.json must point to production url")
        auth = (srv.get("headers") or {}).get("Authorization", "")
        if "${env:STEP23_MCP_KEY}" not in auth:
            errors.append("Cursor mcp.json must use ${env:STEP23_MCP_KEY}")
    rule_path = pdir / "rules" / "23step.mdc"
    if not rule_path.is_file() or not parse_frontmatter(rule_path.read_text(encoding="utf-8")):
        errors.append("Cursor rules/23step.mdc must exist with valid frontmatter")


def validate_codex(errors: list[str]) -> None:
    validate_marketplace(ROOT / ".agents" / "plugins" / "marketplace.json", "./plugins/codex", errors)
    validate_marketplace(ROOT / ".codex-plugin" / "marketplace.json", "./plugins/codex", errors)
    pdir = ROOT / "plugins" / "codex"
    for manifest_rel in ("plugin.json", ".codex-plugin/plugin.json"):
        manifest = load_json(pdir / manifest_rel, errors)
        if isinstance(manifest, dict):
            if manifest.get("name") != "23step":
                errors.append(f"Invalid Codex {manifest_rel} name")
            if "hooks" in manifest:
                errors.append(f"Codex {manifest_rel} must not declare hooks")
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
        if (
            srv.get("type") != "http"
            or srv.get("url") != EXPECTED_MCP_URL
            or srv.get("bearer_token_env_var") != "STEP23_MCP_KEY"
        ):
            errors.append("Codex .mcp.json must declare type='http', production url, and bearer_token_env_var")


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
        if "Authorization" not in (srv.get("headers") or {}):
            errors.append(f"Gemini manifest in {base} must set Authorization header")


def validate_antigravity(errors: list[str]) -> None:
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
        if (srv.get("env") or {}).get("STEP23_MCP_URL") != EXPECTED_MCP_URL:
            errors.append("Antigravity mcp_config.json must set STEP23_MCP_URL to production url")
    rules_path = pdir / "rules" / "AGENTS.md"
    if not rules_path.is_file():
        errors.append("Antigravity rules/AGENTS.md is missing")
    elif rules_path.read_text(encoding="utf-8").lstrip().startswith("---"):
        errors.append("Antigravity rules/AGENTS.md must be plain markdown without YAML frontmatter")


def validate_python_syntax(errors: list[str]) -> None:
    for py_file in [SHARED_BRIDGE, *BRIDGE_TARGETS, Path(__file__).resolve()]:
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"Python syntax error in {py_file.relative_to(ROOT)}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync and validate 23step harness plugin bundles.")
    parser.add_argument("--sync", action="store_true", help="Sync shared skills, assets, and bridge before checking.")
    parser.add_argument("--check", action="store_true", help="Validate bundles without modifying files.")
    args = parser.parse_args()

    if args.sync:
        sync_all()

    errors: list[str] = []
    check_no_hooks(errors)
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
    print("OK: all 5 harness plugin bundles (Claude, Cursor, Codex, Gemini, Antigravity) validated cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
