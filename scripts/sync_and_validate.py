#!/usr/bin/env python3
"""Sync shared assets and skills into all 5 harness MCP plugins and validate bundles.

Maintains the official pure-MCP `23step` extension across all 5 harnesses
(strictly 0 lifecycle hooks, 0 bundled local binaries):
  - Claude Code  (`plugins/claude`)
  - Cursor       (`plugins/cursor`)
  - OpenAI Codex (`plugins/codex`)
  - Gemini CLI   (`plugins/gemini` + repo root `gemini-extension.json`)
  - Antigravity  (`plugins/antigravity`)

Usage:
  python3 scripts/sync_and_validate.py --sync
  python3 scripts/sync_and_validate.py --check
"""
import argparse
import json
import py_compile
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHARED_SKILLS = ROOT / "shared" / "skills"
SHARED_ASSETS = ROOT / "shared" / "assets"
SHARED_BRIDGE = ROOT / "shared" / "scripts" / "mcp_bridge.py"

SKILL_TARGETS = [
    ROOT / "skills",  # Root Gemini CLI extension auto-discovery
    ROOT / "plugins" / "claude" / "skills",
    ROOT / "plugins" / "copilot" / "skills",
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

PURE_MCP_PLUGIN_DIRS = [
    ROOT / "plugins" / "claude",
    ROOT / "plugins" / "copilot",
    ROOT / "plugins" / "cursor",
    ROOT / "plugins" / "codex",
    ROOT / "plugins" / "gemini",
    ROOT / "plugins" / "antigravity",
]

DEV_URL_ALLOWED_FILENAMES = {
    "sync_and_validate.py",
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


def sync_dir_tree(src: Path, targets: list[Path]) -> None:
    for target in targets:
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(src, target)


def sync_all() -> None:
    sync_dir_tree(SHARED_SKILLS, SKILL_TARGETS)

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


def check_no_hooks_anywhere(errors: list[str]) -> None:
    """Pure-MCP `23step` bundles and root extension must strictly stay hook-free."""
    for root_hook in (ROOT / "hooks", ROOT / "hooks.json"):
        if root_hook.exists():
            errors.append(f"Root MCP extension must not ship hooks, found: {root_hook.relative_to(ROOT)}")
    plugins_dir = ROOT / "plugins"
    if plugins_dir.is_dir():
        for child in plugins_dir.iterdir():
            if child.name.endswith("-recorder"):
                errors.append(f"Deprecated recorder bundle must not exist: {child.relative_to(ROOT)}")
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

    for target_dir, mappings in ASSET_TARGETS:
        for src_name, dst_name in mappings:
            dst = target_dir / dst_name
            if not dst.is_file():
                errors.append(f"Missing synced asset: {dst.relative_to(ROOT)}")
            elif dst.read_bytes() != (SHARED_ASSETS / src_name).read_bytes():
                errors.append(f"Asset drift in {dst.relative_to(ROOT)} (run with --sync)")


def validate_marketplace(path: Path, expected_entries: list[tuple[str, str]], errors: list[str]) -> None:
    data = load_json(path, errors)
    if not isinstance(data, dict):
        return
    if not data.get("name") or not KEBAB_PATTERN.match(str(data["name"])):
        errors.append(f"Invalid marketplace name in {path.relative_to(ROOT)}")
    if not isinstance(data.get("owner"), dict) or not data["owner"].get("name"):
        errors.append(f"Missing owner.name in {path.relative_to(ROOT)}")
    plugins = data.get("plugins")
    if not isinstance(plugins, list) or len(plugins) != len(expected_entries):
        errors.append(f"Expected {len(expected_entries)} plugin(s) in {path.relative_to(ROOT)}")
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
        [("23step", "./plugins/claude")],
        errors,
    )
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


def validate_copilot(errors: list[str]) -> None:
    validate_marketplace(
        ROOT / ".github" / "plugin" / "marketplace.json",
        [("23step", "./plugins/copilot")],
        errors,
    )
    pdir = ROOT / "plugins" / "copilot"
    manifest = load_json(pdir / "plugin.json", errors)
    if isinstance(manifest, dict):
        if manifest.get("name") != "23step" or not KEBAB_PATTERN.match(manifest["name"]):
            errors.append("Invalid Copilot plugin.json name")
        if "hooks" in manifest:
            errors.append("Copilot MCP plugin.json must not declare hooks")
        if manifest.get("$schema") != "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json":
            errors.append("Copilot plugin.json must declare Agent Plugins 1.0 $schema")
    if (pdir / "com.github.copilot").exists():
        errors.append("Copilot pure-MCP plugin must not ship com.github.copilot hooks")
    mcp = load_json(pdir / "mcp.json", errors)
    if isinstance(mcp, dict):
        srv = (mcp.get("mcpServers") or {}).get("23step") or {}
        if srv.get("type") != "http" or srv.get("url") != EXPECTED_MCP_URL:
            errors.append("Copilot mcp.json must declare type='http' and production url")
        if srv.get("tools") != ["*"]:
            errors.append("Copilot mcp.json must declare tools: ['*']")


def validate_cursor(errors: list[str]) -> None:
    validate_marketplace(
        ROOT / ".cursor-plugin" / "marketplace.json",
        [("23step", "./plugins/cursor")],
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


def validate_codex(errors: list[str]) -> None:
    expected = [("23step", "./plugins/codex")]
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
        if srv.get("url") != EXPECTED_MCP_URL:
            errors.append("Antigravity mcp_config.json must declare native Streamable HTTP url")
        if "command" in srv:
            errors.append("Antigravity mcp_config.json must use native Streamable HTTP + OAuth 2.1 rather than a stdio shim")
    rules_path = pdir / "rules" / "AGENTS.md"
    if not rules_path.is_file():
        errors.append("Antigravity rules/AGENTS.md is missing")
    elif rules_path.read_text(encoding="utf-8").lstrip().startswith("---"):
        errors.append("Antigravity rules/AGENTS.md must be plain markdown without YAML frontmatter")


def validate_python_syntax(errors: list[str]) -> None:
    for py_file in (SHARED_BRIDGE, Path(__file__).resolve()):
        if not py_file.is_file():
            continue
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"Python syntax error in {py_file.relative_to(ROOT)}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync and validate 23step pure-MCP harness plugins.")
    parser.add_argument("--sync", action="store_true", help="Sync shared skills and assets before checking.")
    parser.add_argument("--check", action="store_true", help="Validate bundles without modifying files.")
    args = parser.parse_args()

    if args.sync:
        sync_all()

    errors: list[str] = []
    check_no_hooks_anywhere(errors)
    check_no_secrets_or_dev_urls(errors)
    check_shared_sync(errors)
    validate_claude(errors)
    validate_copilot(errors)
    validate_cursor(errors)
    validate_codex(errors)
    validate_gemini(errors)
    validate_antigravity(errors)
    validate_python_syntax(errors)

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    print("OK: all 6 pure-MCP plugins (23step) validated cleanly with 0 hooks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
