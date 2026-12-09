"""Wiring agent-memory into Claude Code, Codex and Cursor, and taking it out again.

Every change is recorded in install-state.json so that uninstall reverts
exactly what install added, without rewriting files wholesale: the tools
keep writing their own state into these files while we are installed.
"""

import copy
import datetime as _dt
import difflib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

from . import config, gitsync
from .util import HOME, parse_time

STATE_FILE = config.CONFIG_DIR / "install-state.json"
BEGIN = "<!-- agent-memory:begin -->"
END = "<!-- agent-memory:end -->"
MISSING = "__missing__"

CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", HOME / ".claude"))
CODEX_DIR = Path(os.environ.get("CODEX_HOME", HOME / ".codex"))
CURSOR_DIR = Path(os.environ.get("CURSOR_CONFIG_DIR", HOME / ".cursor"))
LOCAL_BIN = HOME / ".local" / "bin" / "mem"

SH_BEGIN = "# >>> agent-memory >>>"
SH_END = "# <<< agent-memory <<<"
PATH_LINE = 'export PATH="$HOME/.local/bin:$PATH"'

HOOK_EVENTS = [
    ("SessionStart", "session-start", 15),
    ("UserPromptSubmit", "prompt", 10),
    ("Stop", "stop", 15),
    ("SessionEnd", "session-end", 3),
]  # Codex clamps SessionEnd to 3s
# Cursor's command-line agent, when it is not interactive, runs sessionStart and sessionEnd and nothing between,
# so the end of a chat has to commit too. Its IDE cannot run a hook while a window closes; there stop has done it.
# The IDE compacts a long chat, and what a message brought goes with it: preCompact has the next one bring it again.
CURSOR_EVENTS = [
    ("sessionStart", "session-start", 15),
    ("beforeSubmitPrompt", "prompt", 10),
    ("stop", "stop", 15),
    ("sessionEnd", "session-end", 15),
    ("preCompact", "compact", 10),
]


# ---------------------------------------------------------------- helpers


def hook_command(event, tool):
    command = " ".join(shlex.quote(a) for a in config.mem_command()) + f" hook {event} --tool {tool}"
    # A mem from before this event, or from before it knew Cursor, exits 2 on it. Exit 2 from UserPromptSubmit
    # blocks the prompt, and Cursor takes exit 2 from any hook as a refusal.
    return command + " || true" if event == "prompt" or tool == "cursor" else command


def _ours(handler):
    command = handler.get("command", "") if isinstance(handler, dict) else ""
    return ("agent-memory" in command or "agent_memory" in command) and " hook " in command


def _is_ours(group):
    """A Claude Code or Codex hook group of ours; Cursor lists handlers with no group around them."""
    return any(_ours(h) for h in group.get("hooks", []))


def _json_like(text, doc):
    """`doc` as JSON laid out like `text`, the file it was read from, so a file another tool keeps is not
    reformatted: one line stays one line, and an indent stays as it is."""
    if not text or not text.strip():
        return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    end = "\n" if text.endswith("\n") else ""
    if "\n" not in text.strip():
        compact = '": ' not in text
        return json.dumps(doc, ensure_ascii=False, separators=(",", ":") if compact else None) + end
    indent = re.search(r"\n([ \t]+)\S", text)
    return json.dumps(doc, indent=indent.group(1) if indent else 2, ensure_ascii=False) + end


def _home_rel(path):
    path = Path(path)
    try:
        return "~/" + path.relative_to(HOME).as_posix()
    except ValueError:
        return "/" + path.as_posix()  # Claude Code reads "//abs" as an absolute path


def _read(path):
    try:
        return Path(path).read_text("utf-8")
    except FileNotFoundError:
        return None


def _block(text, inner, begin=BEGIN, end_mark=END):
    """Insert or replace our marked block in a file's text."""
    text = text or ""
    block = f"{begin}\n{inner.rstrip()}\n{end_mark}\n"
    if begin in text and end_mark in text:
        start, end = text.index(begin), text.index(end_mark) + len(end_mark)
        return text[:start] + block.rstrip("\n") + text[end:]
    sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
    return text + sep + block


def _unblock(text, begin=BEGIN, end_mark=END):
    if not text or begin not in text or end_mark not in text:
        return text
    start, end = text.index(begin), text.index(end_mark) + len(end_mark)
    out = text[:start].rstrip("\n") + text[end:].lstrip("\n")
    out = out.strip("\n")
    return out + "\n" if out else ""


def _toml_section(text, section):
    """(start, end) line indexes of a [section] body, or None."""
    lines = text.split("\n")
    header = re.compile(r"^\s*\[" + re.escape(section) + r"\]\s*(#.*)?$")
    for i, line in enumerate(lines):
        if header.match(line):
            j = i + 1
            while j < len(lines) and not re.match(r"^\s*\[", lines[j]):
                j += 1
            return i, j
    return None


def toml_get(text, section, key):
    try:
        return tomllib.loads(text).get(section, {}).get(key, MISSING)
    except tomllib.TOMLDecodeError:
        return MISSING


def toml_set(text, section, key, literal):
    """Set `key = literal` in [section] (creating either) with minimal edits."""
    lines = text.split("\n")
    span = _toml_section(text, section)
    pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    if span:
        i, j = span
        for k in range(i + 1, j):
            if pattern.match(lines[k]):
                lines[k] = f"{key} = {literal}"
                return "\n".join(lines)
        lines.insert(i + 1, f"{key} = {literal}")
        return "\n".join(lines)
    if lines and lines[-1] == "":
        lines.pop()
    lines += ["", f"[{section}]", f"{key} = {literal}", ""]
    return "\n".join(lines)


def toml_unset(text, section, key):
    span = _toml_section(text, section)
    if not span:
        return text
    lines = text.split("\n")
    i, j = span
    pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    lines = [line for n, line in enumerate(lines) if not (i < n < j and pattern.match(line))]
    span = _toml_section("\n".join(lines), section)
    if span:  # drop the section if we emptied it
        i, j = span
        if all(not line.strip() for line in lines[i + 1 : j]):
            del lines[i:j]
    return "\n".join(lines)


def _toml_literal(value):
    return json.dumps(value) if not isinstance(value, bool) else ("true" if value else "false")


def _login_path():
    """PATH of a fresh login shell, unaffected by whatever launched us."""
    shell = os.environ.get("SHELL", "/bin/zsh")
    env = {"HOME": str(HOME), "USER": os.environ.get("USER", ""), "SHELL": shell, "TERM": "dumb"}
    try:
        r = subprocess.run(
            [shell, "-lic", 'printf "__P__%s__P__" "$PATH"'], env=env, capture_output=True, text=True, timeout=15
        )
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"__P__(.*?)__P__", r.stdout, re.S)
    return m.group(1).split(":") if m else None


def _rc_file():
    shell = os.path.basename(os.environ.get("SHELL", "zsh"))
    return HOME / (".bashrc" if shell == "bash" else ".zshrc")


def _path_plan(plan, state):
    """Make `mem` reachable from a new terminal when ~/.local/bin is not on PATH."""
    path = _login_path()
    if path is None or str(LOCAL_BIN.parent) in path:
        return
    rc = _rc_file()
    plan.edit(rc, _block(_read(rc), PATH_LINE, SH_BEGIN, SH_END))
    state["shell_rc"] = str(rc)


def _one_line_json(text):
    """What a JSON file kept on a single line holds; None for any other text."""
    if not text or "\n" in text.strip():
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    return doc if isinstance(doc, (dict, list)) else None


# ---------------------------------------------------------------- planning


class Plan:
    def __init__(self):
        self.files = {}  # path -> (old_text or None, new_text or None)
        self.state = {}

    def edit(self, path, new_text):
        path = Path(path)
        old = self.files[path][0] if path in self.files else _read(path)
        self.files[path] = (old, new_text)

    def text(self, path):
        """The file as this plan leaves it so far."""
        path = Path(path)
        return self.files[path][1] if path in self.files else _read(path)

    def show(self):
        for path, (old, new) in self.files.items():
            if old == new:
                continue
            label = "(new file)" if old is None else "(delete)" if new is None else ""
            context = 1
            docs = _one_line_json(old), _one_line_json(new)
            if None not in docs:
                # as it is, the diff would be two lines of a thousand characters, one of them the whole file
                old, new = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n" for doc in docs)
                label, context = "(shown indented; the file stays on one line)", 3
            a = (old or "").splitlines(keepends=True)
            b = (new or "").splitlines(keepends=True)
            print(f"=== {path} {label}")
            for line in difflib.unified_diff(a, b, "before", "after", n=context):
                sys.stdout.write(line if line.endswith("\n") else line + "\n")  # a last line with no newline
            print()

    def apply(self, backup_dir):
        backup_dir.mkdir(parents=True, exist_ok=True)
        for path, (old, new) in self.files.items():
            if old == new:
                continue
            if old is not None:
                dest = backup_dir / str(path).lstrip("/").replace("/", "__")
                dest.write_text(old, "utf-8")
            if new is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(new, "utf-8")


def _claude_plan(plan, data_dirs, state):
    settings_path = CLAUDE_DIR / "settings.json"
    text = _read(settings_path)
    settings = json.loads(text) if text else {}
    new = copy.deepcopy(settings)

    state.setdefault("claude.autoMemoryEnabled", settings.get("autoMemoryEnabled", MISSING))
    new["autoMemoryEnabled"] = False

    hooks = new.setdefault("hooks", {})
    for event, name, timeout in HOOK_EVENTS:
        groups = [g for g in hooks.get(event, []) if not _is_ours(g)]
        groups.append(
            {"hooks": [{"type": "command", "command": hook_command(name, "claude-code"), "timeout": timeout}]}
        )
        hooks[event] = groups

    rules = [
        f"Bash({config.BIN} search:*)",
        f"Bash({config.BIN} list:*)",
        f"Bash({config.BIN} show:*)",
        "Bash(mem search:*)",
        "Bash(mem list:*)",
        "Bash(mem show:*)",
    ]
    allow = new.setdefault("permissions", {}).setdefault("allow", [])
    added = [r for r in rules if r not in allow]
    allow.extend(added)
    state["claude.permissions"] = sorted(set(state.get("claude.permissions", [])) | set(added))
    plan.edit(settings_path, json.dumps(new, indent=2, ensure_ascii=False) + "\n")
    _claude_access(plan, data_dirs, state)

    # Import a copy in the config folder: its path stays the same whichever way the package is
    # installed or upgraded, and `mem install` refreshes it.
    plan.edit(config.PROTOCOL_COPY, config.PROTOCOL.read_text("utf-8"))
    claude_md = CLAUDE_DIR / "CLAUDE.md"
    plan.edit(claude_md, _block(_read(claude_md), f"@{config.PROTOCOL_COPY}"))


def _folder_rules(data_dirs):
    return [rule for d in data_dirs for rule in (f"Read({_home_rel(d)}/**)", f"Edit({_home_rel(d)}/**)")]


def _claude_access(plan, data_dirs, state):
    """Let Claude Code read and edit every profile's folder, and no longer one we added for a folder now gone."""
    settings_path = CLAUDE_DIR / "settings.json"
    settings = json.loads(plan.text(settings_path) or "{}")
    wanted = _folder_rules(data_dirs)
    ours = set(state.get("claude.permissions", []))
    stale = {r for r in ours if r.startswith(("Read(", "Edit(")) and r not in wanted}
    allow = settings.setdefault("permissions", {}).setdefault("allow", [])
    added = [r for r in wanted if r not in allow]
    allow[:] = [r for r in allow if r not in stale] + added
    state["claude.permissions"] = sorted((ours - stale) | set(added))
    plan.edit(settings_path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n")


def _codex_access(plan, data_dirs, state):
    """Add every profile's folder to Codex's writable roots, and drop one we added for a folder now gone."""
    toml_path = CODEX_DIR / "config.toml"
    toml = plan.text(toml_path) or ""
    roots = toml_get(toml, "sandbox_workspace_write", "writable_roots")
    roots = [] if roots == MISSING else list(roots)
    state.setdefault(
        "codex.writable_roots.had_key",
        toml_get(_read(toml_path) or "", "sandbox_workspace_write", "writable_roots") != MISSING,
    )
    ours = _codex_roots(state)
    wanted = [str(d) for d in data_dirs]
    stale = [r for r in ours if r not in wanted]
    added = [r for r in wanted if r not in roots]
    roots = [r for r in roots if r not in stale] + added
    state.pop("codex.writable_root", None)
    state["codex.writable_roots"] = list(dict.fromkeys([r for r in ours if r not in stale] + added))
    toml = toml_set(toml, "sandbox_workspace_write", "writable_roots", json.dumps(roots))
    tomllib.loads(toml)  # refuse to write a config Codex could not parse
    plan.edit(toml_path, toml)


def _cursor_access(plan, data_dirs, state):
    """Let Cursor's command-line agent write into every profile's folder, and no longer into one we added for a
    folder now gone. Without this it refuses the write when nobody is there to ask, and asks every time when
    somebody is. It has a config file only once it has run; Cursor's IDE has no such list, and asks."""
    path = CURSOR_DIR / "cli-config.json"
    text = plan.text(path)
    if not text or not text.strip():
        return
    doc = json.loads(text)
    state.setdefault("cursor.permissions.had_key", "permissions" in doc)
    wanted = [f"Write({d}/**)" for d in data_dirs]
    ours = set(state.get("cursor.permissions", []))
    stale = ours - set(wanted)
    perms = doc.setdefault("permissions", {})
    allow = perms.setdefault("allow", [])
    perms.setdefault("deny", [])  # the agent rejects permissions that have an allow list and no deny list
    added = [r for r in wanted if r not in allow]
    allow[:] = [r for r in allow if r not in stale] + added
    state["cursor.permissions"] = sorted((ours - stale) | set(added))
    plan.edit(path, _json_like(text, doc))


def _codex_roots(state):
    """The writable roots install added; older installs recorded one, as codex.writable_root."""
    one = state.get("codex.writable_root")
    return list(state.get("codex.writable_roots") or ([one] if one else []))


def _codex_plan(plan, data_dirs, state):
    hooks_path = CODEX_DIR / "hooks.json"
    text = _read(hooks_path)
    doc = json.loads(text) if text else {}
    new = copy.deepcopy(doc)
    hooks = new.setdefault("hooks", {})
    for event, name, timeout in HOOK_EVENTS:
        groups = [g for g in hooks.get(event, []) if not _is_ours(g)]
        handler = {"type": "command", "command": hook_command(name, "codex"), "timeout": timeout}
        if event == "SessionStart":
            handler["statusMessage"] = "Loading shared memory"
        if event in ("SessionStart", "UserPromptSubmit"):
            handler["additionalContextLimit"] = 0  # keep the index inline, never spill to disk
        groups.append({"hooks": [handler]})
        hooks[event] = groups
    plan.edit(hooks_path, json.dumps(new, indent=2, ensure_ascii=False) + "\n")

    toml_path = CODEX_DIR / "config.toml"
    toml = _read(toml_path) or ""
    for key in ("generate_memories", "use_memories"):
        state.setdefault(f"codex.memories.{key}", toml_get(toml, "memories", key))
        toml = toml_set(toml, "memories", key, "false")
    tomllib.loads(toml)  # refuse to write a config Codex could not parse
    plan.edit(toml_path, toml)
    _codex_access(plan, data_dirs, state)

    agents_md = CODEX_DIR / "AGENTS.md"
    protocol = config.PROTOCOL.read_text("utf-8")
    plan.edit(agents_md, _block(_read(agents_md), protocol))


def _cursor_plan(plan, data_dirs, state):
    hooks_path = CURSOR_DIR / "hooks.json"
    text = _read(hooks_path)
    state.setdefault("cursor.hooks_file", text is not None)  # whether to leave the file behind on uninstall
    new = json.loads(text) if text and text.strip() else {"version": 1}
    hooks = new.setdefault("hooks", {})
    for event, name, timeout in CURSOR_EVENTS:
        handlers = [h for h in hooks.get(event, []) if not _ours(h)]
        handlers.append({"command": hook_command(name, "cursor"), "timeout": timeout})
        hooks[event] = handlers
    plan.edit(hooks_path, _json_like(text, new))
    # Cursor has no file to hold the protocol, so the hooks give a digest that names this copy of the full text
    plan.edit(config.PROTOCOL_COPY, config.PROTOCOL.read_text("utf-8"))
    _cursor_access(plan, data_dirs, state)


# ---------------------------------------------------------------- commands


def _load_state():
    try:
        return json.loads(STATE_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", "utf-8")


def refresh_access():
    """After profiles change: let the tools reach every profile's folder, and only those we added.

    Only the permission entries change, so the hooks stay as they are and Codex does not ask to trust them
    again. Does nothing before `mem install`. Returns the tools updated.
    """
    from . import profiles

    state = _load_state()
    dirs = profiles.dirs()
    plan = Plan()
    if state.get("claude") and CLAUDE_DIR.is_dir():
        _claude_access(plan, dirs, state)
    if state.get("codex") and CODEX_DIR.is_dir():
        _codex_access(plan, dirs, state)
    if state.get("cursor") and CURSOR_DIR.is_dir():
        _cursor_access(plan, dirs, state)
    changed = [p for p, (old, new) in plan.files.items() if old != new]
    if changed:
        plan.apply(config.CONFIG_DIR / "backups" / _dt.datetime.now().strftime("access-%Y%m%d-%H%M%S"))
        _save_state(state)
    tools = (("Claude Code", CLAUDE_DIR), ("Codex", CODEX_DIR), ("Cursor", CURSOR_DIR))
    return [name for name, d in tools if any(d in p.parents for p in changed)]


DATA_README = (
    "# agent-memory data\n\n"
    "One Markdown file per memory under `memories/YYYY/MM/`, written by Claude Code, Codex\n"
    "and Cursor through the agent-memory hooks. Edit or delete files freely; every change\n"
    "is a git commit.\n"
)


def init_repo(data_dir):
    """Create a data repository in data_dir, or fill in what one there lacks. True if that made a commit."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "memories").mkdir(exist_ok=True)
    gi = data_dir / ".gitignore"
    if not gi.exists():
        gi.write_text("staging/\n.cache/\n.DS_Store\n", "utf-8")
    readme = data_dir / "README.md"
    if not readme.exists():
        readme.write_text(DATA_README, "utf-8")
    if not (data_dir / ".git").exists():
        gitsync.git(data_dir, "init", "-q", "-b", "main")
    gitsync.git(data_dir, "add", "-A")
    r = gitsync.git(
        data_dir, "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", "Initialize memory repository"
    )
    return r.returncode == 0


def init_data(data_dir):
    from . import profiles

    init_repo(data_dir)
    profiles.set_folder(data_dir)
    print(f"data repository ready at {data_dir}; config written to {config.CONFIG_FILE}")


def install(dry_run=False, claude=True, codex=True, cursor=True):
    data_dir = config.data_dir()
    if not data_dir or not (data_dir / ".git").exists():
        sys.exit("run `mem init <data-dir>` first")
    from . import profiles

    dirs = profiles.dirs()
    state = _load_state()
    plan = Plan()
    if claude and CLAUDE_DIR.is_dir():
        _claude_plan(plan, dirs, state)
    if codex and CODEX_DIR.is_dir():
        _codex_plan(plan, dirs, state)
    if cursor and CURSOR_DIR.is_dir():
        _cursor_plan(plan, dirs, state)
    _path_plan(plan, state)

    plan.show()
    if dry_run:
        print("dry run: nothing changed")
        return

    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    plan.apply(config.CONFIG_DIR / "backups" / stamp)
    state.pop("local_bin", None)  # `uv tool install` owns ~/.local/bin/mem now
    state["installed_at"] = stamp
    state["claude"] = state.get("claude") or (claude and CLAUDE_DIR.is_dir())
    state["codex"] = state.get("codex") or (codex and CODEX_DIR.is_dir())
    state["cursor"] = state.get("cursor") or (cursor and CURSOR_DIR.is_dir())
    _save_state(state)
    print(f"installed; backups in {config.CONFIG_DIR / 'backups' / stamp}")
    if state.get("codex"):
        names = ", ".join(event for event, _, _ in HOOK_EVENTS)
        print(f"Codex: open /hooks in Codex once and trust agent-memory's {len(HOOK_EVENTS)} hooks ({names}).")
    if state.get("cursor"):
        print(
            "Cursor: chats have the memory from their next message. Its IDE asks before an agent writes outside "
            "the workspace, so expect that question when a chat saves a memory."
        )


def uninstall(dry_run=False):
    state = _load_state()
    if not state:
        sys.exit("nothing to uninstall (no install-state.json)")
    plan = Plan()

    if state.get("claude"):
        path = CLAUDE_DIR / "settings.json"
        text = _read(path)
        if text:
            s = json.loads(text)
            prev = state.get("claude.autoMemoryEnabled", MISSING)
            if prev == MISSING:
                s.pop("autoMemoryEnabled", None)
            else:
                s["autoMemoryEnabled"] = prev
            for event, _, _ in HOOK_EVENTS:
                groups = [g for g in s.get("hooks", {}).get(event, []) if not _is_ours(g)]
                if groups:
                    s["hooks"][event] = groups
                else:
                    s.get("hooks", {}).pop(event, None)
            if "hooks" in s and not s["hooks"]:
                del s["hooks"]
            ours = set(state.get("claude.permissions", []))
            allow = s.get("permissions", {}).get("allow")
            if allow is not None:
                s["permissions"]["allow"] = [r for r in allow if r not in ours]
            plan.edit(path, json.dumps(s, indent=2, ensure_ascii=False) + "\n")
        md = CLAUDE_DIR / "CLAUDE.md"
        text = _read(md)
        if text is not None:
            out = _unblock(text)
            plan.edit(md, out if out else None)

    if state.get("codex"):
        path = CODEX_DIR / "hooks.json"
        text = _read(path)
        if text:
            doc = json.loads(text)
            for event, _, _ in HOOK_EVENTS:
                groups = [g for g in doc.get("hooks", {}).get(event, []) if not _is_ours(g)]
                if groups:
                    doc["hooks"][event] = groups
                else:
                    doc.get("hooks", {}).pop(event, None)
            plan.edit(path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
        path = CODEX_DIR / "config.toml"
        toml = _read(path) or ""
        for key in ("generate_memories", "use_memories"):
            prev = state.get(f"codex.memories.{key}", MISSING)
            toml = (
                toml_unset(toml, "memories", key)
                if prev == MISSING
                else toml_set(toml, "memories", key, _toml_literal(prev))
            )
        ours = _codex_roots(state)
        roots = toml_get(toml, "sandbox_workspace_write", "writable_roots")
        if ours and roots != MISSING:
            roots = [r for r in roots if r not in ours]
            if roots or state.get("codex.writable_roots.had_key"):
                toml = toml_set(toml, "sandbox_workspace_write", "writable_roots", json.dumps(roots))
            else:
                toml = toml_unset(toml, "sandbox_workspace_write", "writable_roots")
        tomllib.loads(toml)
        plan.edit(path, toml)
        md = CODEX_DIR / "AGENTS.md"
        text = _read(md)
        if text is not None:
            plan.edit(md, _unblock(text))  # keep the file: it existed (empty) before

    if state.get("cursor"):
        path = CURSOR_DIR / "hooks.json"
        text = _read(path)
        if text and text.strip():
            doc = json.loads(text)
            for event, _, _ in CURSOR_EVENTS:
                handlers = [h for h in doc.get("hooks", {}).get(event, []) if not _ours(h)]
                if handlers:
                    doc["hooks"][event] = handlers
                else:
                    doc.get("hooks", {}).pop(event, None)
            ours_alone = not doc.get("hooks") and not state.get("cursor.hooks_file", True)
            plan.edit(path, None if ours_alone else _json_like(text, doc))
        path = CURSOR_DIR / "cli-config.json"
        text = _read(path)
        ours = set(state.get("cursor.permissions", []))
        if text and text.strip() and ours:
            doc = json.loads(text)
            perms = doc.get("permissions")
            if isinstance(perms, dict):
                perms["allow"] = [r for r in perms.get("allow", []) if r not in ours]
                had_key = state.get("cursor.permissions.had_key", True)
                if not had_key and not perms["allow"] and not perms.get("deny"):
                    del doc["permissions"]
            plan.edit(path, _json_like(text, doc))

    if (state.get("claude") or state.get("cursor")) and config.PROTOCOL_COPY.exists():
        plan.edit(config.PROTOCOL_COPY, None)

    rc = state.get("shell_rc")
    if rc:
        text = _read(rc)
        if text is not None:
            plan.edit(Path(rc), _unblock(text, SH_BEGIN, SH_END))

    plan.show()
    # Older installs linked ~/.local/bin/mem to a checkout's bin/mem. Remove that link only once
    # it points nowhere; a live one now belongs to `uv tool install`.
    local = state.get("local_bin")
    local = local if local and Path(local).is_symlink() and not Path(local).exists() else None
    if local:
        print(f"=== remove dangling symlink {local}\n")
    if dry_run:
        print("dry run: nothing changed")
        return
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    plan.apply(config.CONFIG_DIR / "backups" / f"uninstall-{stamp}")
    if local:
        Path(local).unlink()
    STATE_FILE.rename(STATE_FILE.with_name(f"install-state.uninstalled-{stamp}.json"))
    print("uninstalled. Native memory settings restored; the data repository is untouched.")


ERROR_DAYS = 7
_ERROR_LINE = re.compile(r"^(\S+) ERROR in (hook [^:]*):", re.M)


def recent_hook_errors(log_text, now=None, days=ERROR_DAYS):
    """'<time> <where>' for each hook failure logged in the last `days` days, oldest first.

    Other entries, such as errors from the `mem ui` server, are not hook failures.
    """
    now = now or _dt.datetime.now().astimezone()
    out = []
    for stamp, where in _ERROR_LINE.findall(log_text):
        t = parse_time(stamp)
        if t and (now - t).days < days:
            out.append(f"{stamp} {where}")
    return out


def doctor_checks():
    """Every check as (passed, description), for `mem doctor` and the page's Health section."""
    results = []

    def check(cond, msg):
        results.append((bool(cond), msg))

    data = config.data_dir()
    check(data and (data / ".git").exists(), f"data repository: {data}")
    state = _load_state()
    check(bool(state), f"install state: {STATE_FILE}")
    if state.get("claude"):
        s = json.loads(_read(CLAUDE_DIR / "settings.json") or "{}")
        check(s.get("autoMemoryEnabled") is False, "Claude auto memory disabled")
        for event, _, _ in HOOK_EVENTS:
            check(any(_is_ours(g) for g in s.get("hooks", {}).get(event, [])), f"Claude {event} hook")
        check(
            f"@{config.PROTOCOL_COPY}" in (_read(CLAUDE_DIR / "CLAUDE.md") or ""),
            "Claude CLAUDE.md imports PROTOCOL.md",
        )
        check(
            _read(config.PROTOCOL_COPY) == config.PROTOCOL.read_text("utf-8"),
            "Claude's PROTOCOL.md copy is current (else run `mem install`)",
        )
    if state.get("codex"):
        doc = json.loads(_read(CODEX_DIR / "hooks.json") or "{}")
        for event, _, _ in HOOK_EVENTS:
            check(any(_is_ours(g) for g in doc.get("hooks", {}).get(event, [])), f"Codex {event} hook")
        toml = _read(CODEX_DIR / "config.toml") or ""
        check(toml_get(toml, "memories", "use_memories") is False, "Codex native memories disabled")
        check(
            config.PROTOCOL.read_text("utf-8").rstrip() in (_read(CODEX_DIR / "AGENTS.md") or ""),
            "Codex AGENTS.md has the current protocol (else run `mem install`)",
        )
    if state.get("cursor"):
        doc = json.loads(_read(CURSOR_DIR / "hooks.json") or "{}")
        for event, _, _ in CURSOR_EVENTS:
            check(any(_ours(h) for h in doc.get("hooks", {}).get(event, [])), f"Cursor {event} hook")
        if not state.get("claude"):  # the same copy, checked above when Claude Code has it too
            check(
                _read(config.PROTOCOL_COPY) == config.PROTOCOL.read_text("utf-8"),
                "Cursor's PROTOCOL.md copy is current (else run `mem install`)",
            )
        cli = _read(CURSOR_DIR / "cli-config.json")
        if cli and cli.strip() and data:  # its command-line agent has run here
            from . import profiles

            allow = json.loads(cli).get("permissions", {}).get("allow", [])
            check(
                all(f"Write({d}/**)" in allow for d in profiles.dirs()),
                "Cursor's command-line agent may write memories (else run `mem install`)",
            )
    path = _login_path()
    if path is not None:
        check(
            str(LOCAL_BIN.parent) in path or SH_BEGIN in (_read(_rc_file()) or ""),
            f"`mem` on a new terminal's PATH ({LOCAL_BIN.parent})",
        )
    if data:
        # a remote is optional: without one, memories are still committed and simply stay on this machine
        remote = gitsync.has_remote(data)
        check(True, "data repository has a remote" if remote else "no remote: memories stay on this machine")
        staged = list((data / "staging").glob("*/*.md")) if (data / "staging").exists() else []
        check(not staged, f"no stuck staged files ({len(staged)})")
        logf = data / ".cache" / "agent-memory.log"
        errors = recent_hook_errors(_read(logf) or "")
        latest = f"; latest: {errors[-1]} (details in {logf})" if errors else ""
        check(not errors, f"no hook errors in the last {ERROR_DAYS} days ({len(errors)}{latest})")
    return results


def doctor():
    results = doctor_checks()
    for passed, msg in results:
        print(("ok   " if passed else "FAIL ") + msg)
    return 0 if all(passed for passed, _ in results) else 1
