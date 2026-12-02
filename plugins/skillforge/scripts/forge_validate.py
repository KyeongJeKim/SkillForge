#!/usr/bin/env python3
"""Validate artifacts produced by SkillForge before handing them over.

Usage:
    python3 forge_validate.py skill <skill-dir>
    python3 forge_validate.py plugin <plugin-dir>
    python3 forge_validate.py marketplace <repo-dir>
    python3 forge_validate.py mcp <server-dir-or-file>
    python3 forge_validate.py spec <forge-spec.md or its folder>

Exit code 0 when there are no errors (warnings are allowed), 1 otherwise.
Standard library only (PyYAML is used when installed), Python 3.9+.

When the `claude` CLI is available, also run `claude plugin validate <dir>`;
it is the authority on what Claude Code accepts. This script adds checks the
CLI does not do: unfilled SkillForge placeholders, broken links, missing hook
and server files, hard-coded secrets and weak trigger descriptions.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SKILL_NAME_MAX = 64
SKILL_DESC_MAX = 1024
SKILL_BODY_MAX_LINES = 500
RESERVED_PLUGIN_PREFIXES = ("claude-", "anthropic-", "anthropics-", "cc-plugin-")
RESERVED_PLUGIN_NAMES = {"claude", "anthropic", "claude-code", "claude-mods"}
HOOK_EVENTS = {
    "SessionStart", "Setup", "UserPromptSubmit", "UserPromptExpansion", "PreToolUse",
    "PermissionRequest", "PermissionDenied", "PostToolUse", "PostToolUseFailure",
    "PostToolBatch", "Notification", "MessageDisplay", "SubagentStart", "SubagentStop",
    "TaskCreated", "TaskCompleted", "Stop", "StopFailure", "TeammateIdle",
    "InstructionsLoaded", "ConfigChange", "CwdChanged", "DirectoryAdded", "FileChanged",
    "WorktreeCreate", "WorktreeRemove", "PreCompact", "PostCompact", "PreModelSwitch",
    "PostModelSwitch", "Elicitation", "ElicitationResult", "SessionEnd",
}
HOOK_TYPES = {"command", "http", "mcp_tool", "prompt", "agent"}
# SkillForge templates mark every blank as {{SF: ...}}; other {{...}} (merge fields) are allowed.
PLACEHOLDER_RE = re.compile(r"\{\{\s*SF\s*:[^}]*\}\}")
# Trigger clauses that tell Claude when to load a skill, in English or Korean.
TRIGGER_HINTS = ("use when", "use after", "use for", "use this when", "use it when", "할 때", "때 사용", "경우", "사용하세요", "사용합니다")
SECRET_RE = re.compile(
    r"(api[_-]?key|token|secret|password|passwd)\s*[=:]\s*['\"][^'\"\s$]{8,}['\"]"
    r"|['\"]Bearer\s+[A-Za-z0-9._\-]{12,}['\"]"
    r"|['\"](sk|pk|ghp|xox[bp])[-_][A-Za-z0-9_\-]{12,}['\"]",
    re.I,
)
PLUGIN_ROOT_RE = re.compile(r"\$\{CLAUDE_PLUGIN_ROOT\}/([^\s\"'`]+)")
# Path and repository stand-ins that a generated README must not hand to a teammate (2026-11-21:
# reviewers kept flagging `/abs/path`, `/절대경로/` and `<owner>/<repo>` in hand-over READMEs; a
# non-developer cannot fill them). A line that says [확인 필요 ...] is an announced blank and is allowed.
README_STANDIN_RE = re.compile(
    r"/abs(?:olute)?/path|[/\\]path[/\\]to[/\\]|[/\\]절대\s*경로|절대경로[/\\]|"
    r"<\s*(?:owner|org|organization|user(?:name)?|repo(?:sitory)?|path|folder|dir(?:ectory)?|"
    r"소유자|조직|사용자|저장소|절대\s*경로|경로|폴더)(?:\s*(?:이름|주소|경로|위치))?\s*>|"
    r"<[^<>\n]{0,20}(?:경로|폴더|저장소|절대)[^<>\n]{0,10}>|"
    r"\byour[-_](?:org|user(?:name)?|repo|name|folder|path)\b",
    re.I,
)


# An unknown-value marker glued to an ID or file name, e.g. `FS-POS-[확인 필요]_기능명.md` or
# `TC-[확인 필요]-001` (2026-11-29/30: 2 of 4 generated spec skills defined their file-name rule this
# way, copied from the interview spec). A teammate's documents would then be saved and numbered with
# a literal bracket in the name, and the series never counts up. Markers belong in the body text.
_MARK = r"\[(?:확인\s*필요|TBD|TODO|미정|NEEDS[ _]CLARIFICATION)[^\]\n]{0,40}\]"
ID_MARKER_RE = re.compile(
    rf"[A-Za-z0-9가-힣]+[-_]{_MARK}|{_MARK}[-_][A-Za-z0-9가-힣]"
    rf"|{_MARK}\.(?:md|docx|xlsx|pptx|hwpx?|html|csv|txt|json)\b",
    re.I,
)
# Folders whose files are the team's own documents or trial output, not rules the skill defines.
SKILL_CONTENT_SKIP_DIRS = {"examples", "skillforge-trial"}


class Report:
    """Collects errors and warnings with the file they refer to."""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, where: Path | str, msg: str) -> None:
        self.errors.append(f"{where}: {msg}")

    def warn(self, where: Path | str, msg: str) -> None:
        self.warnings.append(f"{where}: {msg}")

    @property
    def ok(self) -> bool:
        return not self.errors

    def print(self) -> None:
        for e in self.errors:
            print(f"ERROR   {e}")
        for w in self.warnings:
            print(f"WARNING {w}")
        status = "passed" if self.ok else "failed"
        extra = " with warnings" if self.ok and self.warnings else ""
        print(f"Validation {status}{extra} ({len(self.errors)} errors, {len(self.warnings)} warnings)")


# ---------------------------------------------------------------- frontmatter

class Frontmatter:
    """Parsed frontmatter: data (dict or None when unusable), body, and parser notes."""

    def __init__(self, data: dict | None, body: str, notes: list[str] | None = None) -> None:
        self.data = data
        self.body = body
        self.notes = notes or []


def parse_frontmatter(text: str) -> Frontmatter:
    """Split a Markdown file into frontmatter and body.

    data is None when the file does not start with '---', the block is not
    closed, or the YAML is unusable. Strict PyYAML errors that a lenient
    parser can still read (e.g. an unquoted colon inside a description) are
    reported as notes, not as a missing frontmatter.
    """
    text = text.lstrip("﻿")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return Frontmatter(None, text)
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return Frontmatter(None, text, ["frontmatter has no closing '---'"])
    raw = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1:])
    flat, flat_problem = _parse_flat_yaml(raw)
    try:
        import yaml  # type: ignore
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            data = yaml.safe_load(raw) or {}
        except Exception as exc:  # yaml.YAMLError
            if flat_problem or not flat:
                return Frontmatter(None, body, [f"YAML does not parse: {str(exc).splitlines()[0]}"])
            return Frontmatter(flat, body, ["strict YAML parsers reject this frontmatter; "
                                            "wrap the description in double quotes"])
        if not isinstance(data, dict):
            return Frontmatter(None, body, ["frontmatter is not a mapping"])
        return Frontmatter(data, body)
    if flat_problem:
        return Frontmatter(None, body, [flat_problem])
    return Frontmatter(flat, body)


def _parse_flat_yaml(raw: str) -> tuple[dict, str]:
    """Lenient parser for flat 'key: value' frontmatter.

    Supports quoted values, '>' / '|' block scalars and simple '- item' lists.
    Returns (data, problem); problem is non-empty when a value cannot be valid YAML,
    e.g. it starts with a quote that closes before the end of the value.
    """
    data: dict = {}
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^([A-Za-z0-9_-]+):(?:\s+(.*)|\s*)$", line)
        if not m:
            i += 1
            continue
        key, value = m.group(1), (m.group(2) or "").strip()
        if value in (">", ">-", "|", "|-", ""):
            block = []
            i += 1
            while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                block.append(lines[i].strip())
                i += 1
            items = [b for b in block if b]
            if value == "" and items and all(b.startswith("- ") for b in items):
                data[key] = [b[2:].strip() for b in items]
            else:
                joiner = "\n" if value.startswith("|") else " "
                data[key] = joiner.join(items).strip()
            continue
        if value[:1] in ("'", '"'):
            q = value[0]
            if len(value) < 2 or not value.endswith(q):
                return data, f"'{key}' starts with a quote that does not close at the end of the line"
            value = value[1:-1]
        else:
            value = re.sub(r"\s+#.*$", "", value)  # YAML comment
        data[key] = value
        i += 1
    return data, ""


def _strip_code(md: str) -> str:
    """Remove fenced code blocks and inline code so their contents are not checked as links."""
    md = re.sub(r"^(```|~~~).*?^\1\s*$", "", md, flags=re.S | re.M)
    return re.sub(r"`[^`\n]*`", "", md)


def _check_links(md: str, base: Path, where: Path, rep: Report) -> None:
    for target in re.findall(r"\]\(\s*<?([^)>\s]+)>?(?:\s+\"[^\"]*\")?\s*\)", _strip_code(md)):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith(("#", "${")):
            continue  # URL, mailto:, in-page anchor, or a runtime variable
        path = target.split("#", 1)[0]
        if path and not (base / path).exists():
            rep.error(where, f"linked file '{path}' does not exist")


# ---------------------------------------------------------------- checkers

SKILL_DIR_REF_RE = re.compile(r"\$\{CLAUDE_SKILL_DIR\}/([^\s\"'`)]+)")


def _check_script_refs(text: str, skill_dir: Path, skill_md: Path, rep: Report, in_plugin: bool) -> None:
    """Files the skill runs must travel with it (checked inside code blocks too, where commands live)."""
    for rel in sorted(set(SKILL_DIR_REF_RE.findall(text))):
        if "<" in rel or "{" in rel:
            continue  # a pattern such as scripts/<name>.py, not a real file
        if not (skill_dir / rel).exists():
            rep.error(skill_md, f"runs ${{CLAUDE_SKILL_DIR}}/{rel}, but that file is not in the skill folder")
    if not in_plugin and "${CLAUDE_PLUGIN_ROOT}" in text:
        # A project or personal skill has no plugin root: the path would point nowhere for a teammate
        # (2026-11-11: a generated spec skill could not read the team's .docx/.hwpx examples).
        rep.error(skill_md, "uses ${CLAUDE_PLUGIN_ROOT}, which a standalone skill does not have; copy the "
                            "script into this skill's scripts/ and run it as ${CLAUDE_SKILL_DIR}/scripts/<file>")


def _check_corrections(body: str, skill_dir: Path, skill_md: Path, rep: Report, in_plugin: bool) -> None:
    """A standalone skill that learns from corrections must ship its corrections.md.

    2026-11-16: reviewers flagged 7 generated skills whose SKILL.md says to read and keep rules in
    corrections.md while the folder had none, so the person could not see where corrections go.
    Skills inside a plugin are not checked: their folder is usually a read-only install.
    """
    if in_plugin:
        return
    if "corrections.md" in body:
        if not (skill_dir / "corrections.md").is_file():
            rep.error(skill_md, "keeps the person's rules in corrections.md, but the file is missing; copy "
                                "forge-skill's templates/corrections.md into this skill's folder")
    else:
        rep.warn(skill_md, "has no 'When the person corrects a result' section (corrections.md); "
                           "the skill will not remember what the person corrects")


def _check_marker_ids(skill_dir: Path, rep: Report) -> None:
    """IDs and file names the skill defines must not carry a [확인 필요]-style marker."""
    for f in sorted(skill_dir.rglob("*.md")):
        rel = f.relative_to(skill_dir)
        if SKILL_CONTENT_SKIP_DIRS & set(rel.parts[:-1]):
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        found = sorted(set(m.group(0) for m in ID_MARKER_RE.finditer(text)))
        if found:
            rep.error(f, f"an ID or file name holds a marker ({', '.join(found[:3])}); documents would be "
                         "saved and numbered with a literal bracket. Write the rule instead: the next number "
                         "(next_number.py) for a counter, 'xxx' for a number a person assigns, and keep "
                         "[확인 필요] in the document body")


def _inside_plugin(skill_dir: Path) -> bool:
    """True when the skill sits in <plugin>/skills/<name>/, where ${CLAUDE_PLUGIN_ROOT} is set."""
    parent = skill_dir.resolve().parent
    return parent.name == "skills" and (parent.parent / ".claude-plugin" / "plugin.json").is_file()


def check_skill(skill_dir: Path, rep: Report, in_plugin: bool | None = None) -> None:
    if in_plugin is None:
        in_plugin = _inside_plugin(skill_dir)
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        rep.error(skill_dir, "missing SKILL.md")
        return
    text = skill_md.read_text(encoding="utf-8")
    fm = parse_frontmatter(text)
    for note in fm.notes:
        (rep.warn if fm.data is not None else rep.error)(skill_md, note)
    if fm.data is None:
        if not fm.notes:
            rep.error(skill_md, "frontmatter must start on line 1 with '---'")
        return
    data, body = fm.data, fm.body
    name = str(data.get("name") or skill_dir.name)
    if not NAME_RE.match(name):
        rep.error(skill_md, f"name '{name}' must be lowercase letters, digits and hyphens")
    if len(name) > SKILL_NAME_MAX:
        rep.error(skill_md, f"name is longer than {SKILL_NAME_MAX} characters")
    if data.get("name") and data["name"] != skill_dir.name:
        rep.warn(skill_md, f"name '{data['name']}' differs from folder '{skill_dir.name}'")
    desc = data.get("description")
    if desc is None or (isinstance(desc, str) and not desc.strip()):
        rep.error(skill_md, "description is missing; Claude uses it to decide when to load the skill")
    elif not isinstance(desc, str):
        rep.error(skill_md, f"description must be a string, not {type(desc).__name__}")
    else:
        if len(desc) > SKILL_DESC_MAX:
            rep.error(skill_md, f"description is {len(desc)} characters (max {SKILL_DESC_MAX})")
        if "<" in desc or ">" in desc:
            rep.error(skill_md, "description must not contain '<' or '>'")
        if not any(h in desc.lower() for h in TRIGGER_HINTS):
            rep.warn(skill_md, "description says what the skill does but not when to use it "
                               "('Use when ...' / '... 할 때 사용'); natural-language triggering may be weak")
    # Placeholders quoted inside code are documentation, not blanks.
    if PLACEHOLDER_RE.search(_strip_code(text)):
        rep.error(skill_md, "unfilled {{SF: ...}} placeholder left in SKILL.md")
    n_lines = len(body.splitlines())
    if n_lines > SKILL_BODY_MAX_LINES:
        rep.warn(skill_md, f"body has {n_lines} lines; move detail into supporting files (aim < {SKILL_BODY_MAX_LINES})")
    if not body.strip():
        rep.error(skill_md, "body is empty")
    _check_links(body, skill_dir, skill_md, rep)
    _check_script_refs(body, skill_dir, skill_md, rep, in_plugin)
    _check_corrections(body, skill_dir, skill_md, rep, in_plugin)
    _check_marker_ids(skill_dir, rep)
    for f in skill_dir.rglob("*"):
        # Files named *.template.* are SkillForge's own blanks and are expected to hold placeholders.
        if f.is_file() and f.suffix in {".md", ".py", ".json", ".txt", ".html"} and f != skill_md \
                and ".template." not in f.name:
            try:
                if PLACEHOLDER_RE.search(f.read_text(encoding="utf-8")):
                    rep.error(f, "unfilled {{SF: ...}} placeholder")
            except UnicodeDecodeError:
                pass


def check_agent(agent_md: Path, rep: Report) -> None:
    text = agent_md.read_text(encoding="utf-8")
    fm = parse_frontmatter(text)
    for note in fm.notes:
        (rep.warn if fm.data is not None else rep.error)(agent_md, note)
    if fm.data is None:
        if not fm.notes:
            rep.error(agent_md, "frontmatter must start on line 1 with '---'")
        return
    name = str(fm.data.get("name") or "")
    if not name:
        rep.error(agent_md, "agent 'name' is required")
    elif ":" in name or len(name) > 256:
        rep.error(agent_md, "agent 'name' must not contain ':' and must be at most 256 characters")
    desc = fm.data.get("description")
    if not isinstance(desc, str) or not desc.strip():
        rep.error(agent_md, "agent 'description' is required and must be a string")
    for ignored in ("hooks", "mcpServers", "permissionMode"):
        if ignored in fm.data:
            rep.warn(agent_md, f"'{ignored}' is ignored for plugin subagents")
    if not fm.body.strip():
        rep.error(agent_md, "agent body (system prompt) is empty")
    if PLACEHOLDER_RE.search(text):
        rep.error(agent_md, "unfilled {{SF: ...}} placeholder left in agent file")


def _check_plugin_paths(values: list[str], plugin_dir: Path | None, where: Path, rep: Report) -> None:
    """Every ${CLAUDE_PLUGIN_ROOT}/... referenced by a hook or server must exist in the plugin."""
    if plugin_dir is None:
        return
    for v in values:
        for rel in PLUGIN_ROOT_RE.findall(str(v)):
            if not (plugin_dir / rel).exists():
                rep.error(where, f"'${{CLAUDE_PLUGIN_ROOT}}/{rel}' does not exist in the plugin")


def check_hooks(hooks_json: Path, rep: Report, plugin_dir: Path | None = None) -> None:
    data = _load_json(hooks_json, rep)
    if data is None:
        return
    events = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(events, dict):
        rep.error(hooks_json, "must have a top-level 'hooks' object mapping events to matcher groups")
        return
    for event, groups in events.items():
        if event not in HOOK_EVENTS:
            rep.error(hooks_json, f"unknown hook event '{event}'")
        if not isinstance(groups, list):
            rep.error(hooks_json, f"'{event}' must be a list of matcher groups")
            continue
        for g in groups:
            handlers = g.get("hooks") if isinstance(g, dict) else None
            if not isinstance(handlers, list) or not handlers:
                rep.error(hooks_json, f"'{event}' group needs a non-empty 'hooks' list")
                continue
            for h in handlers:
                htype = h.get("type") if isinstance(h, dict) else None
                if htype not in HOOK_TYPES:
                    rep.error(hooks_json, f"'{event}' handler has invalid type '{htype}'")
                    continue
                if htype != "command":
                    continue
                cmd, args = h.get("command"), h.get("args") or []
                if not cmd:
                    rep.error(hooks_json, f"'{event}' command handler needs 'command'")
                    continue
                if "${user_config." in str(cmd) and not args:
                    rep.error(hooks_json, f"'{event}': shell-form commands can't use ${{user_config.*}}; "
                                          "use exec form (command + args) or $CLAUDE_PLUGIN_OPTION_<KEY>")
                _check_plugin_paths([cmd, *args], plugin_dir, hooks_json, rep)


def check_mcp_json(mcp_json: Path, rep: Report, plugin_dir: Path | None = None) -> None:
    data = _load_json(mcp_json, rep)
    if data is None:
        return
    servers = data.get("mcpServers", data) if isinstance(data, dict) else None
    if not isinstance(servers, dict) or not servers:
        rep.error(mcp_json, "must map server names to configs (under 'mcpServers')")
        return
    for name, cfg in servers.items():
        if not isinstance(cfg, dict) or not (cfg.get("command") or cfg.get("url")):
            rep.error(mcp_json, f"server '{name}' needs 'command' (stdio) or 'url' (http)")
            continue
        _check_plugin_paths([cfg.get("command", ""), *(cfg.get("args") or [])], plugin_dir, mcp_json, rep)
        for k, v in (cfg.get("env") or {}).items():
            if isinstance(v, str) and v and "${" not in v and re.search(r"token|key|secret|password", k, re.I):
                rep.error(mcp_json, f"server '{name}' env '{k}' looks like a hard-coded secret; "
                                    "use ${user_config.<key>} with a sensitive userConfig entry")


def check_plugin(plugin_dir: Path, rep: Report) -> None:
    manifest = plugin_dir / ".claude-plugin" / "plugin.json"
    data = None
    if manifest.is_file():
        data = _load_json(manifest, rep)
        if isinstance(data, dict):
            name = str(data.get("name") or "")
            if not name:
                rep.error(manifest, "'name' is required")
            else:
                _check_plugin_name(name, manifest, rep)
            for field in ("version", "description", "author"):
                if field not in data:
                    rep.warn(manifest, f"'{field}' is recommended")
            author = data.get("author")
            if author is not None and not (isinstance(author, dict) and author.get("name")):
                rep.error(manifest, "'author' must be an object with 'name'")
            homepage = data.get("homepage")
            if homepage and not re.match(r"^https?://", str(homepage)):
                rep.error(manifest, "'homepage' must be a URL")
            if PLACEHOLDER_RE.search(manifest.read_text(encoding="utf-8")):
                rep.error(manifest, "unfilled {{SF: ...}} placeholder left in plugin.json")
            _check_user_config(data.get("userConfig"), manifest, rep)
            inline = data.get("mcpServers")
            if isinstance(inline, dict):
                tmp = Report()
                fake = plugin_dir / ".claude-plugin" / "plugin.json#mcpServers"
                for n, cfg in inline.items():
                    if isinstance(cfg, dict):
                        _check_plugin_paths([cfg.get("command", ""), *(cfg.get("args") or [])],
                                            plugin_dir, fake, tmp)
                rep.errors += tmp.errors
    else:
        rep.warn(plugin_dir, "no .claude-plugin/plugin.json; name will come from the folder or marketplace")
    mdir = plugin_dir / ".claude-plugin"
    for p in (mdir.iterdir() if mdir.is_dir() else []):
        if p.name not in ("plugin.json", "marketplace.json", "icon.png"):
            rep.error(mdir, f"'{p.name}' should be at the plugin root, not in .claude-plugin/")
    if (plugin_dir / "CLAUDE.md").exists():
        rep.warn(plugin_dir / "CLAUDE.md", "a plugin-root CLAUDE.md is not loaded; put instructions in a skill")

    skills_dir = plugin_dir / "skills"
    for sd in sorted(p for p in skills_dir.iterdir() if p.is_dir()) if skills_dir.is_dir() else []:
        if (sd / "SKILL.md").is_file():
            check_skill(sd, rep, in_plugin=True)
        else:
            rep.warn(sd, "folder under skills/ has no SKILL.md and will be ignored")
    agents_dir = plugin_dir / "agents"
    for agent_md in sorted(agents_dir.glob("*.md")) if agents_dir.is_dir() else []:
        check_agent(agent_md, rep)
    if (plugin_dir / "hooks" / "hooks.json").is_file():
        check_hooks(plugin_dir / "hooks" / "hooks.json", rep, plugin_dir)
    if (plugin_dir / ".mcp.json").is_file():
        check_mcp_json(plugin_dir / ".mcp.json", rep, plugin_dir)
    components = [skills_dir, agents_dir, plugin_dir / "commands", plugin_dir / "hooks", plugin_dir / ".mcp.json"]
    has_inline = isinstance(data, dict) and any(k in data for k in ("mcpServers", "hooks", "skills", "agents", "commands"))
    if not any(c.exists() for c in components) and not has_inline:
        rep.error(plugin_dir, "plugin has no components (skills/, agents/, commands/, hooks/ or .mcp.json)")


def _check_user_config(cfg, where: Path, rep: Report) -> None:
    if cfg is None:
        return
    if not isinstance(cfg, dict):
        rep.error(where, "'userConfig' must be an object")
        return
    allowed = {"type", "title", "description", "required", "default", "options", "multiple", "sensitive", "min", "max"}
    for key, spec in cfg.items():
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            rep.error(where, f"userConfig key '{key}' must be letters, digits and '_' and not start with a digit")
        if not isinstance(spec, dict):
            rep.error(where, f"userConfig '{key}' must be an object")
            continue
        for req in ("type", "title", "description"):
            if req not in spec:
                rep.error(where, f"userConfig '{key}' needs '{req}'")
        if spec.get("type") not in (None, "string", "number", "boolean", "directory", "file"):
            rep.error(where, f"userConfig '{key}' has invalid type '{spec.get('type')}'")
        for extra in set(spec) - allowed:
            rep.error(where, f"userConfig '{key}' has unknown field '{extra}'")


def check_marketplace(repo_dir: Path, rep: Report) -> None:
    mp = repo_dir / ".claude-plugin" / "marketplace.json"
    if not mp.is_file():
        rep.error(repo_dir, "missing .claude-plugin/marketplace.json")
        return
    data = _load_json(mp, rep)
    if not isinstance(data, dict):
        return
    name = str(data.get("name") or "")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", name) or ".." in name:
        rep.error(mp, "'name' must start with a letter or digit and use letters, digits, '.', '_' or '-'")
    owner = data.get("owner")
    if not (isinstance(owner, dict) and owner.get("name")):
        rep.error(mp, "'owner.name' is required")
    if PLACEHOLDER_RE.search(mp.read_text(encoding="utf-8")):
        rep.error(mp, "unfilled {{SF: ...}} placeholder left in marketplace.json")
    plugins = data.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        rep.error(mp, "'plugins' must be a non-empty list")
        return
    seen: set[str] = set()
    for entry in plugins:
        pname = str(entry.get("name") or "") if isinstance(entry, dict) else ""
        if not pname:
            rep.error(mp, "each plugin entry needs 'name'")
            continue
        if pname in seen:
            rep.error(mp, f"duplicate plugin name '{pname}'")
        seen.add(pname)
        source = entry.get("source")
        if isinstance(source, str):
            if not source.startswith("./") or ".." in source:
                rep.error(mp, f"'{pname}' relative source must start with './' and not contain '..'")
                continue
            pdir = (repo_dir / source).resolve()
            if not pdir.is_dir():
                rep.error(mp, f"'{pname}' source '{source}' does not exist")
                continue
            check_plugin(pdir, rep)
            manifest = pdir / ".claude-plugin" / "plugin.json"
            if manifest.is_file():
                mdata = _load_json(manifest, Report())
                if isinstance(mdata, dict) and mdata.get("name") and mdata["name"] != pname:
                    rep.error(mp, f"entry '{pname}' does not match plugin.json name '{mdata['name']}'")
        elif isinstance(source, dict):
            if not source.get("source"):
                rep.error(mp, f"'{pname}' source object needs a 'source' type")
        else:
            rep.error(mp, f"'{pname}' needs a 'source'")


# 2026-11-21: the held-out reviewer said a generated POS sales server's read-only setting would not
# hold once autocommit started new transactions. A server that talks to a database must make the
# connection itself refuse writes (forge-mcp templates/python/db_readonly.py).
DB_DRIVER_RE = re.compile(
    r"^\s*(?:import|from)\s+(psycopg2?|asyncpg|pymysql|MySQLdb|mysql\.connector|aiomysql|sqlite3|aiosqlite|"
    r"pyodbc|pymssql|oracledb|cx_Oracle|snowflake\.connector|sqlalchemy)\b", re.M)
# Drivers with a per-connection switch that makes the database itself refuse writes.
DB_SESSION_RO = {"psycopg", "psycopg2", "asyncpg", "pymysql", "MySQLdb", "mysql.connector", "aiomysql",
                 "sqlite3", "aiosqlite"}
DB_RO_MARKERS = re.compile(
    # `SET TRANSACTION READ ONLY` without SESSION covers only the next transaction, so it is not enough.
    r"default_transaction_read_only|SESSION\s+(?:CHARACTERISTICS\s+AS\s+)?TRANSACTION\s+READ\s+ONLY|"
    r"mode=ro|query_only|read_?only\s*=\s*True|"
    r"set_session\([^)]*readonly|connect_(?:postgres|mysql|sqlite)\(", re.I)
# A write tool's docstring must say it changes data (forge-mcp step 3); only then is a writable
# connection expected.
WRITE_DOC_RE = re.compile(r"\bchanges?\s+(?:real\s+|the\s+)?data|\bwrites?\s+to\b|"
                          r"(?:수정|변경|삭제|등록|저장)합니다|데이터를\s*(?:바꿉|바꾸|변경|수정)", re.I)

# Built-in exceptions whose text MCP SDK 2.x does not pass to the client (only ToolError's is shown).
HIDDEN_ERRORS = {
    "Exception", "RuntimeError", "ValueError", "KeyError", "LookupError", "TypeError",
    "PermissionError", "FileNotFoundError", "OSError", "NotImplementedError", "ConnectionError",
}


def _raised_name(exc: ast.expr) -> str:
    """Name of the exception class in `raise X(...)` or `raise X`."""
    node = exc.func if isinstance(exc, ast.Call) else exc
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def check_mcp_server(target: Path, rep: Report) -> None:
    server = target / "server.py" if target.is_dir() else target
    if not server.is_file():
        rep.error(target, "no server.py found")
        return
    text = server.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text, filename=str(server))
    except SyntaxError as exc:
        rep.error(server, f"syntax error: {exc}")
        return
    if PLACEHOLDER_RE.search(text):
        rep.error(server, "unfilled {{SF: ...}} placeholder left in server.py")
    if not ("mcp.server" in text and ("MCPServer" in text or "FastMCP" in text)):
        rep.error(server, "does not create an MCP server (expected mcp.server.mcpserver.MCPServer, or FastMCP on mcp<2)")
    tools = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any("tool" in ast.unparse(d) for d in node.decorator_list)
    ]
    if not tools:
        rep.error(server, "defines no tools (expected functions decorated with @mcp.tool())")
    for node in tools:
        if not ast.get_docstring(node):
            rep.warn(server, f"tool '{node.name}' has no docstring; Claude uses it to choose tools")
    has_run = any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "run"
        for n in ast.walk(tree)
    )
    if not has_run:
        rep.error(server, "never calls .run(); the server would exit immediately (add mcp.run() under __main__)")
    if SECRET_RE.search(text):
        rep.error(server, "looks like a hard-coded secret; read it from an environment variable")
    _check_db_read_only(server, tools, rep)
    if "MCPServer" in text:
        hidden = sorted({
            name for n in ast.walk(tree) if isinstance(n, ast.Raise) and n.exc is not None
            for name in [_raised_name(n.exc)] if name in HIDDEN_ERRORS
        })
        if hidden:
            rep.warn(server, f"raises {', '.join(hidden)}; MCP SDK 2.x hides that message from Claude "
                             "(it sees only 'Error executing tool'). Raise ToolError from "
                             "mcp.server.mcpserver.exceptions for expected failures")
    if "corrections.md" in text:
        if not (server.parent / "corrections.md").is_file():
            rep.error(server, "keeps the person's rules in corrections.md, but the file is missing; copy "
                              "forge-mcp's templates/python/corrections.md next to server.py")
    else:
        # 2026-11-17: reviewers flagged MCP folders with no place for the person's corrections.
        rep.warn(server, "has no corrections.md rules in its instructions; the server will not remember "
                         "what the person corrects (see forge-mcp's server template _instructions())")
    req = server.parent / "requirements.txt"
    if not req.is_file():
        rep.warn(server.parent, "no requirements.txt (expected 'mcp>=2,<3')")
    readme = server.parent / "README.md"
    if not readme.is_file():
        rep.warn(server.parent, "no README.md with tools, env vars and the registration command")
    _check_readme_standins(readme, rep)
    _check_register(server, tree, rep)


# ---------------------------------------------------------------- helpers

# db_readonly.connect_*("POS") reads POS_HOST, POS_DB, ... (PORT has a default, so it is optional).
DB_CONNECT_ENVS = {
    "connect_postgres": ("HOST", "DB", "USER", "PASSWORD"),
    "connect_mysql": ("HOST", "DB", "USER", "PASSWORD"),
    "connect_sqlite": ("PATH",),
}


def _required_env_names(tree: ast.AST) -> set[str]:
    """Environment variables server.py reads: os.environ[...], os.environ.get/os.getenv without a
    default (names held in module constants are resolved), and db_readonly.connect_*("PREFIX")."""
    consts = {
        t.id: n.value.value for n in ast.walk(tree) if isinstance(n, ast.Assign)
        and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
        for t in n.targets if isinstance(t, ast.Name)
    }

    def value(node: ast.expr | None) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return consts.get(node.id)
        return None

    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Subscript) and ast.unparse(n.value) == "os.environ":
            names.add(value(n.slice) or "")
        elif isinstance(n, ast.Call):
            func = ast.unparse(n.func)
            if func in ("os.environ.get", "os.getenv") and n.args and len(n.args) == 1:
                names.add(value(n.args[0]) or "")
            short = func.rsplit(".", 1)[-1]
            if short in DB_CONNECT_ENVS and n.args and value(n.args[0]):
                names.update(f"{value(n.args[0])}_{suffix}" for suffix in DB_CONNECT_ENVS[short])
    return {x for x in names if re.fullmatch(r"[A-Z][A-Z0-9_]*", x)}


def _check_register(server: Path, tree: ast.AST, rep: Report) -> None:
    """A standalone server that needs env vars ships register.py (forge-mcp step 5): one command that
    asks for every value without showing it and registers the server (2026-11-24: reviewers kept
    marking 'how do I set the env var / the long claude mcp add command' for non-developers).
    Servers inside a plugin get their values from userConfig instead."""
    if any((p / ".claude-plugin" / "plugin.json").is_file() for p in list(server.resolve().parents)[:4]):
        return
    needed = _required_env_names(tree)
    register = server.parent / "register.py"
    if not needed:
        return
    if not register.is_file():
        rep.error(server.parent, f"reads {', '.join(sorted(needed))} but has no register.py. Copy forge-mcp's "
                                 "templates/python/register.template.py to register.py and fill it, so the person "
                                 "registers with one command that asks for each value without showing it")
        return
    text = register.read_text(encoding="utf-8")
    if PLACEHOLDER_RE.search(text):
        rep.error(register, "unfilled {{SF: ...}} placeholder left in register.py")
    missing = sorted(n for n in needed if not re.search(rf"[\"']{n}[\"']", text))
    if missing:
        rep.error(register, f"SETTINGS does not ask for {', '.join(missing)}, which server.py reads; the server "
                            "would start registered but fail on its first call")
    if SECRET_RE.search(text):
        rep.error(register, "looks like a hard-coded secret; register.py must ask for it, not contain it")

def _check_db_read_only(server: Path, tools: list, rep: Report) -> None:
    """A server that opens a database connection must open it read-only (unless it has write tools)."""
    code = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in sorted(server.parent.glob("*.py")))
    drivers = {m.group(1) for m in DB_DRIVER_RE.finditer(code)}
    if not drivers:
        return
    writes = [t.name for t in tools if WRITE_DOC_RE.search(ast.get_docstring(t) or "")]
    if writes:  # the spec asked for write tools; their docstrings say so (forge-mcp step 3)
        return
    if drivers & DB_SESSION_RO and not DB_RO_MARKERS.search(code):
        rep.error(server, f"connects to a database ({', '.join(sorted(drivers))}) but the connection is not "
                          "read-only, so one wrong query can change real data. Open it with the matching "
                          "connect_* function from forge-mcp's templates/python/db_readonly.py (PostgreSQL "
                          "default_transaction_read_only, MySQL SET SESSION TRANSACTION READ ONLY with "
                          "autocommit on, SQLite mode=ro)")
    elif not drivers & DB_SESSION_RO and "check_sql" not in code:
        rep.warn(server, f"connects to a database ({', '.join(sorted(drivers))}) with no per-connection read-only "
                         "switch; keep db_readonly.check_sql() in front and say in the README that it needs a "
                         "SELECT-only account ([확인 필요: 조회 전용 계정 - DB 담당자])")


def _check_readme_standins(readme: Path, rep: Report) -> None:
    """Fail an MCP server README that still says /abs/path, /절대경로/ or <이 폴더 경로>."""
    seen = rep.__dict__.setdefault("_readmes", set())
    if not readme.is_file() or readme.resolve() in seen:
        return
    seen.add(readme.resolve())
    for no, line in enumerate(readme.read_text(encoding="utf-8").splitlines(), 1):
        if "확인 필요" in line:
            continue
        m = README_STANDIN_RE.search(line)
        if m:
            rep.error(f"{readme}:{no}", f"stand-in '{m.group(0)}' left for the reader to fill. Write a command that "
                      "works as is: 'cd' into the server's folder, then \"$(pwd)/.venv/bin/python\" "
                      "\"$(pwd)/server.py\". If a value truly is not known yet, say so on that line with "
                      "[확인 필요: what - who has it]")


def _check_plugin_name(name: str, where: Path, rep: Report) -> None:
    if not NAME_RE.match(name):
        rep.error(where, f"plugin name '{name}' must be kebab-case")
    if name in RESERVED_PLUGIN_NAMES or name.startswith(RESERVED_PLUGIN_PREFIXES):
        rep.error(where, f"plugin name '{name}' is reserved")


def _load_json(path: Path, rep: Report):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        rep.error(path, f"invalid JSON: {exc}")
        return None


# The blanks of forge-intake's spec template (forge-intake/SKILL.md, step 4). One left in the spec means
# the interview never settled it, and the generator would build around a stand-in.
SPEC_TEMPLATE_BLANKS = (
    "<name>", "<kebab-case-name>", "<one sentence", "<who, how technical", "<what people will say>",
    "<what, in what form", "<form, file type", "<... or 없음>", "<path to style guide",
    "<what a great result", "<case>", "<what to do>", "<...>", "<each (기본값)",
)
SPEC_TYPES = ("skill", "mcp", "plugin", "harness", "스킬", "플러그인", "하네스")
SPEC_SECTIONS = {
    "품질 기준 / Quality bar": ("품질 기준", "quality bar"),
    "예외 처리 / Edge cases": ("예외 처리", "edge cases"),
    "금지·승인 / Never do": ("금지", "never do"),
}
def _spec_field(text: str, *keys: str) -> str | None:
    """Value of a spec field written as a list line (`- 유형 (Type): skill`) or a table row
    (`| 유형 | skill |`), found by its Korean or English label."""
    for key in keys:  # the template's English label first, so "파일 이름: ..." can't stand in for 이름
        value = _spec_field_one(text, key)
        if value is not None:
            return value
    return None


def _spec_field_one(text: str, key: str) -> str | None:
    label = re.escape(key)
    for pat in (rf"^\s*[-*]?\s*(?:\*\*)?[^:|\n]*(?:{label})[^:|\n]*?(?:\*\*)?\s*:\s*(.*)$",
                rf"^\s*\|\s*(?:\*\*)?[^|\n]*(?:{label})[^|\n]*\|\s*([^|\n]*?)\s*\|"):
        m = re.search(pat, text, re.I | re.M)
        if m:
            return m.group(1).strip()
    return None


def check_spec(target: Path, rep: Report) -> None:
    """Check a forge-spec.md written by forge-intake before a generator builds from it.

    2026-12-01: the marker in a generated skill's file-name rule (`FS-POS-[확인 필요]_기능명.md`,
    `TC-[확인 필요]-001`) was first written in the interview spec and copied from there. Catching it
    in the spec fixes it where the person reads it, for every type (skill, mcp, plugin, harness).
    """
    spec = target / "forge-spec.md" if target.is_dir() else target
    if not spec.is_file():
        rep.error(target, "no forge-spec.md found")
        return
    try:
        text = spec.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        rep.error(spec, "is not UTF-8 text")
        return
    found = sorted(set(m.group(0) for m in ID_MARKER_RE.finditer(text)))
    if found:
        rep.error(spec, f"an ID or file name holds a marker ({', '.join(found[:3])}); the built tool would "
                        "save and number documents with a literal bracket. Write the rule instead: the next "
                        "number for a counter, 'xxx' for a number a person assigns; keep [확인 필요] for "
                        "values, under 가정과 열린 질문")
    blanks = [b for b in SPEC_TEMPLATE_BLANKS if b in text]
    if blanks:
        rep.error(spec, f"template blanks are still in the spec ({', '.join(blanks[:3])}); fill them from "
                        "the interview, or write 없음 / [확인 필요: ...] where nothing was decided")
    if re.search(r"\bD\s*/\s*N/?A\b", text):
        rep.error(spec, "holds the interview board (D / N/A scores); the spec keeps only what was decided")
    if SECRET_RE.search(text):
        rep.error(spec, "looks like it holds a secret (key, token or password); write only the "
                        "environment variable name")
    kind = _spec_field(text, "Type", "유형")
    if kind is None:
        rep.error(spec, "has no '유형 (Type)' line; the generator needs skill, mcp, plugin or harness")
    elif re.search(r"skill\s*\|\s*mcp", kind, re.I) or not any(t in kind.lower() for t in SPEC_TYPES):
        rep.error(spec, f"type '{kind}' must name the chosen type: skill, mcp, plugin or harness")
    name = _spec_field(text, "Name", "이름")
    if name is None:
        rep.error(spec, "has no '이름 (Name)' line")
    else:
        name = name.strip("`*\"' ").split()[0] if name.strip("`*\"' ") else ""
        if not NAME_RE.match(name):
            rep.error(spec, f"name '{name}' must be kebab-case English (lowercase letters, digits, hyphens)")
    low = text.lower()
    for label, keys in SPEC_SECTIONS.items():
        if not any(re.search(rf"^#+\s.*{re.escape(k)}", low, re.M) for k in keys):
            rep.warn(spec, f"has no '{label}' section; the generator carries it into the artifact")


CHECKS = {
    "skill": check_skill,
    "plugin": check_plugin,
    "marketplace": check_marketplace,
    "mcp": check_mcp_server,
    "spec": check_spec,
}


def main(argv: list[str]) -> int:
    # Windows consoles often use a legacy code page; never crash printing Korean paths or messages.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if len(argv) != 3 or argv[1] not in CHECKS:
        print(__doc__)
        return 1
    target = Path(argv[2]).expanduser()
    if not target.exists():
        print(f"ERROR   {target}: does not exist")
        return 1
    rep = Report()
    CHECKS[argv[1]](target, rep)
    rep.print()
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
