#!/usr/bin/env python3
"""ctm — Claude Terminal Manager.

A small GTK3 + VTE terminal manager for Claude Code sessions, organised in
workspaces. Every session's conversation id is recorded by a Claude Code hook
(ctm-hook.py) while you work, so all sessions can be resumed after a restart
or reboot, even if the app was not closed cleanly.

Usage:
    ctm                      start the app
    ctm --install-hooks      add ctm's hooks to ~/.claude/settings.json
    ctm --install-hooks --basic   same, without the newest hook events
    ctm --uninstall-hooks    remove ctm's hooks from ~/.claude/settings.json
"""
import contextlib
import glob
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from datetime import datetime

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Vte", "2.91")
from gi.repository import GLib  # noqa: E402

# Before Gtk is imported: importing it opens the display, which fixes the window's
# WM_CLASS from the program name. "ctm" matches StartupWMClass in the desktop entry,
# so the taskbar groups the window with its menu entry and icon.
GLib.set_prgname("ctm")
from gi.repository import Gdk, Gio, Gtk, Pango, Vte  # noqa: E402

# Reverse DNS of the GitHub repo owner; a part may not start with a digit, hence "_".
APP_ID = "io.github._2128506.ClaudeTerminalManager"
APP_NAME = "Claude Terminal Manager"
APP_SHORT = "ctm"

HERE = os.path.dirname(os.path.realpath(__file__))
HOOK_SCRIPT = os.path.join(HERE, "ctm-hook.py")
RX_SCRIPT = os.path.join(HERE, "ctm-rx.py")
ICON_FILE = os.path.join(HERE, "icons", APP_ID + ".svg")
FALLBACK_ICON = "utilities-terminal"


def _xdg(var, default):
    return os.environ.get(var) or os.path.expanduser(default)


STATE_DIR = os.path.join(_xdg("XDG_STATE_HOME", "~/.local/state"), "ctm")
PANE_DIR = os.path.join(STATE_DIR, "panes")
LAYOUT_FILE = os.path.join(STATE_DIR, "layout.json")
CONFIG_FILE = os.path.join(_xdg("XDG_CONFIG_HOME", "~/.config"), "ctm", "config.json")
CLAUDE_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
CLAUDE_SETTINGS = os.path.join(CLAUDE_DIR, "settings.json")
AUTOSTART_FILE = os.path.join(_xdg("XDG_CONFIG_HOME", "~/.config"), "autostart", APP_ID + ".desktop")


def desktop_entry():
    return ("[Desktop Entry]\n"
            "Type=Application\n"
            f"Name={APP_NAME}\n"
            "Comment=Workspaces and resumable sessions for Claude Code\n"
            f"Exec=python3 {shlex.quote(os.path.realpath(__file__))}\n"
            f"Icon={ICON_FILE if os.path.exists(ICON_FILE) else FALLBACK_ICON}\n"
            "Terminal=false\n"
            "Categories=Development;System;TerminalEmulator;\n"
            "StartupNotify=true\n"
            "StartupWMClass=ctm\n")


def autostart_enabled():
    return os.path.exists(AUTOSTART_FILE)


def set_autostart(enabled):
    if enabled:
        os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
        with open(AUTOSTART_FILE, "w", encoding="utf-8") as f:
            f.write(desktop_entry())
    elif os.path.exists(AUTOSTART_FILE):
        os.unlink(AUTOSTART_FILE)

# Conversations ended by the user (/exit, Ctrl+D, /logout) are not resumed.
USER_EXIT_REASONS = ("prompt_input_exit", "logout")

DEFAULT_CONFIG = {
    "claude_command": "claude",
    "claude_args": "",
    "font": "Monospace 11",
    "font_scale": 1.0,
    "scrollback": 10000,
    "color_scheme": "system",
    "restore": "all",
    "shift_enter_newline": True,
    "notify": True,
    "confirm_close": True,
}

TANGO_PALETTE = [
    "#2e3436", "#cc0000", "#4e9a06", "#c4a000", "#3465a4", "#75507b", "#06989a", "#d3d7cf",
    "#555753", "#ef2929", "#8ae234", "#fce94f", "#729fcf", "#ad7fa8", "#34e2e2", "#eeeeec",
]
SCHEMES = {
    "dark": ("#d3d7cf", "#1e1e1e"),
    "light": ("#2e3436", "#ffffff"),
}

GNOME_TERMINAL_PROFILES = "org.gnome.Terminal.ProfilesList"
GNOME_TERMINAL_PROFILE = "org.gnome.Terminal.Legacy.Profile"
GNOME_TERMINAL_PROFILE_PATH = "/org/gnome/terminal/legacy/profiles:/:{}/"


def _has_schema(schema_id):
    source = Gio.SettingsSchemaSource.get_default()
    return bool(source and source.lookup(schema_id, True))


def gnome_terminal_available():
    return _has_schema(GNOME_TERMINAL_PROFILES) and _has_schema(GNOME_TERMINAL_PROFILE)


def gnome_terminal_profile():
    """Return Gio.Settings for GNOME Terminal's default profile, or None."""
    if not gnome_terminal_available():
        return None
    uuid_ = Gio.Settings.new(GNOME_TERMINAL_PROFILES).get_string("default")
    if not uuid_:
        return None
    return Gio.Settings.new_with_path(GNOME_TERMINAL_PROFILE,
                                      GNOME_TERMINAL_PROFILE_PATH.format(uuid_))


TERMINAL_PADDING = 8  # px between the sidebar's edge and terminal text

URL_REGEX = r"\b(?:https?|ftp|file)://[\w\-.~:/?#\[\]@!$&'()*+,;=%]*[\w/#=&%~\-+]"
PCRE2_UTF = 0x00080000
PCRE2_MULTILINE = 0x00000400

DROP_URIS, DROP_TEXT = 1, 2  # drag target ids for terminals

SPINNER = "◐◓◑◒"
COLORS = {
    "working": "#3584e4",
    "blocked": "#e66100",
    "done": "#26a269",
    "idle": "#9a9996",
}


# --------------------------------------------------------------------------
# JSON helpers

def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def write_json_atomic(path, data, indent=None):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent)
            if indent:
                f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------
# Claude Code hook installation

CORE_EVENTS = [
    "SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse", "PostToolUse",
    "PermissionRequest", "Notification", "Stop", "SubagentStop",
]
EXTENDED_EVENTS = ["Interrupt", "StopFailure", "PostModelSwitch", "PreCompact", "PostCompact"]
HOOK_MARK = "ctm-hook.py"


def hook_command():
    # "|| true": never return exit code 2 (which Claude Code treats as "block"),
    # even if the script was moved or deleted.
    return '[ -z "$CTM_PANE" ] || python3 ' + shlex.quote(HOOK_SCRIPT) + ' || true'


def _is_ctm_hook(handler):
    return isinstance(handler, dict) and HOOK_MARK in str(handler.get("command", ""))


def _strip_ctm_hooks(hooks):
    """Remove ctm handlers from a hooks dict in place. Leaves other hooks untouched."""
    for event in list(hooks.keys()):
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            handlers = [h for h in group["hooks"] if not _is_ctm_hook(h)]
            if handlers or not group["hooks"]:
                group["hooks"] = handlers
                kept_groups.append(group)
            # else: the group only held ctm handlers; drop it
        if kept_groups:
            hooks[event] = kept_groups
        else:
            del hooks[event]


def _load_claude_settings():
    if not os.path.exists(CLAUDE_SETTINGS):
        return {}
    with open(CLAUDE_SETTINGS, encoding="utf-8") as f:
        text = f.read()
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("settings.json does not contain a JSON object")
    return data


BACKUP_SUFFIX = ".ctm-backup-"


def _save_claude_settings(settings):
    """Write settings.json, first backing up the current file. Only the newest
    backup is kept: older ones are removed once the new one exists."""
    if os.path.exists(CLAUDE_SETTINGS):
        backup = CLAUDE_SETTINGS + BACKUP_SUFFIX + time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(CLAUDE_SETTINGS, backup)
        for old in glob.glob(glob.escape(CLAUDE_SETTINGS + BACKUP_SUFFIX) + "*"):
            if old != backup:
                try:
                    os.unlink(old)
                except OSError:
                    pass
    write_json_atomic(CLAUDE_SETTINGS, settings, indent=2)


def install_hooks(extended=True):
    """Add ctm's hooks to Claude Code's user settings. Returns (ok, message)."""
    try:
        settings = _load_claude_settings()
    except (OSError, ValueError) as e:
        return False, f"Could not read {CLAUDE_SETTINGS}: {e}. Nothing was changed."
    hooks = settings.get("hooks")
    if hooks is None:
        hooks = settings["hooks"] = {}
    if not isinstance(hooks, dict):
        return False, f'"hooks" in {CLAUDE_SETTINGS} is not an object. Nothing was changed.'
    _strip_ctm_hooks(hooks)
    events = CORE_EVENTS + (EXTENDED_EVENTS if extended else [])
    for event in events:
        groups = hooks.setdefault(event, [])
        groups.append({"hooks": [{"type": "command", "command": hook_command(), "timeout": 10}]})
    try:
        _save_claude_settings(settings)
    except OSError as e:
        return False, f"Could not write {CLAUDE_SETTINGS}: {e}"
    return True, f"Installed ctm hooks for {len(events)} events in {CLAUDE_SETTINGS}."


def uninstall_hooks():
    try:
        settings = _load_claude_settings()
    except (OSError, ValueError) as e:
        return False, f"Could not read {CLAUDE_SETTINGS}: {e}. Nothing was changed."
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return True, "No ctm hooks were installed."
    _strip_ctm_hooks(hooks)
    if not hooks:
        del settings["hooks"]
    try:
        _save_claude_settings(settings)
    except OSError as e:
        return False, f"Could not write {CLAUDE_SETTINGS}: {e}"
    return True, f"Removed ctm hooks from {CLAUDE_SETTINGS}."


def hooks_status():
    """Return 'ok', 'missing' or 'outdated'."""
    try:
        hooks = _load_claude_settings().get("hooks") or {}
    except (OSError, ValueError):
        return "missing"
    found_any = False
    current = True
    for event in CORE_EVENTS:
        handlers = [h for g in hooks.get(event, []) if isinstance(g, dict)
                    for h in g.get("hooks", []) if _is_ctm_hook(h)]
        if handlers:
            found_any = True
            if not any(h.get("command") == hook_command() for h in handlers):
                current = False
        else:
            current = False
    if not found_any:
        return "missing"
    return "ok" if current else "outdated"


# --------------------------------------------------------------------------
# Model

class Session:
    def __init__(self, sid, name, cwd, auto_name=True):
        self.id = sid
        self.name = name
        self.cwd = cwd
        self.auto_name = auto_name  # follow the terminal title Claude Code sets
        self.record = {}
        self.terminal = None
        self.scroller = None
        self.pid = None
        self.alive = False
        self.spawned = False
        self.spawn_mode = None
        self.spawn_ts = 0.0
        self.seen = True

    def to_json(self):
        return {"id": self.id, "name": self.name, "cwd": self.cwd, "auto_name": self.auto_name}

    @property
    def display_name(self):
        """The name to show: empty until Claude titles a session that follows its title."""
        return self.name or PLACEHOLDER_NAME

    @property
    def conversation_id(self):
        return self.record.get("session_id") or ""

    @property
    def state(self):
        if not self.spawned:
            return "suspended"
        if not self.alive:
            return "closed"
        if self.record.get("ts", 0) < self.spawn_ts:
            return "shell" if self.spawn_mode == "shell" else "starting"
        state = self.record.get("state") or "idle"
        return "shell" if state == "ended" else state

    @property
    def background_agents(self):
        """Background agents Claude waits for (state "waiting"): [{"id", "description",
        "agent_type"}], from the hook."""
        if self.state != "waiting":
            return []
        agents = self.record.get("background")
        return [a for a in agents if isinstance(a, dict)] if isinstance(agents, list) else []

    @property
    def waiting_text(self):
        """e.g. "2 background agents"."""
        count = len(self.background_agents)
        if not count:
            return "background agents"
        return f"{count} background agent{'s' if count != 1 else ''}"

    @property
    def needs_attention(self):
        state = self.state
        return state == "blocked" or (state == "done" and not self.seen)

    @property
    def work_dir(self):
        """Where the conversation started: ctm resumes it there."""
        return self.record.get("cwd") or self.cwd

    @property
    def current_dir(self):
        """Claude Code's folder now: it can move into a worktree mid-session. Before the
        hook reports from this run, that is where the session starts."""
        if self.state in ("idle", "working", "waiting", "blocked", "done"):
            return self.record.get("current_cwd") or self.work_dir
        return self.work_dir

    @property
    def worktree(self):
        """(root, branch) of the git worktree the session works in, or None."""
        return git_worktree(self.current_dir)


class Workspace:
    def __init__(self, wid, name, cwd, expanded=True, remote=None):
        self.id = wid
        self.name = name
        self.cwd = cwd
        self.expanded = expanded
        # A remote workspace mirrors the git tree at cwd to a checkout on a UNIX
        # system over ssh, where rx builds and runs things: {"host", "path",
        # "setup" (None: rx's default), "platform" (from uname, once connected)}.
        self.remote = remote
        self.sessions = []
        # The workspace's own shell, shown when its row is selected; started on first show.
        self.terminal = None
        self.scroller = None
        self.alive = False

    @property
    def page(self):
        """Name of its terminal in the window's stack (session pages use the bare id)."""
        return "ws:" + self.id

    def to_json(self):
        data = {"id": self.id, "name": self.name, "cwd": self.cwd, "expanded": self.expanded,
                "sessions": [s.to_json() for s in self.sessions]}
        if self.remote:
            data["remote"] = self.remote
        return data


STATE_TEXT = {
    "suspended": "not started yet",
    "starting": "starting",
    "idle": "waiting for prompt",
    "working": "working",
    "waiting": "waiting for background agents",
    "blocked": "needs your input",
    "done": "finished",
    "shell": "shell (Claude not running)",
    "closed": "process exited",
}


def find_claude(command):
    if os.path.sep in command:
        return os.path.expanduser(command)
    found = shutil.which(command)
    if found:
        return found
    for candidate in ("~/.local/bin/" + command, "~/.claude/local/" + command,
                      "~/.npm-global/bin/" + command):
        path = os.path.expanduser(candidate)
        if os.access(path, os.X_OK):
            return path
    return command


def transcript_path(record):
    path = record.get("transcript_path")
    if path:
        return path
    sid = record.get("session_id")
    if not sid:
        return ""
    found = glob.glob(os.path.join(CLAUDE_DIR, "projects", "*", glob.escape(sid) + ".jsonl"))
    return found[0] if found else ""


def transcript_exists(record):
    path = transcript_path(record)
    return bool(path) and os.path.exists(path)


TRANSCRIPT_TAIL = 1024 * 1024
_model_cache = {}


def transcript_model(path):
    """Return (model id, effort, unix time) of the last reply in a Claude Code transcript.

    Each assistant entry in the JSONL transcript carries message.model and a
    top-level "effort". This is Claude Code's internal format, so anything
    missing simply yields "". Only the tail of the file is read, and results
    are cached by size and mtime.
    """
    try:
        st = os.stat(path)
    except (OSError, TypeError):
        return "", "", 0.0
    key = (st.st_size, st.st_mtime_ns)
    cached = _model_cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    result = ("", "", 0.0)
    try:
        with open(path, "rb") as f:
            f.seek(max(0, st.st_size - TRANSCRIPT_TAIL))
            lines = f.read().split(b"\n")
        for line in reversed(lines):
            if b'"assistant"' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            model = message.get("model") if isinstance(message, dict) else None
            if entry.get("type") != "assistant" or not isinstance(model, str) or model.startswith("<"):
                continue  # "<synthetic>" marks replies Claude Code made up itself
            effort = entry.get("effort")
            try:
                when = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
            except (KeyError, AttributeError, TypeError, ValueError):
                when = 0.0
            result = (model, effort if isinstance(effort, str) else "", when)
            break
    except OSError:
        pass
    _model_cache[path] = (key, result)
    return result


def git_repo_root(path):
    """The folder holding .git (a folder, or a file in a worktree) above path, or None."""
    directory = os.path.abspath(path) if path else ""
    while directory:
        if os.path.exists(os.path.join(directory, ".git")):
            return directory
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent
    return None


WORKTREE_TTL = 5.0
_worktree_cache = {}


def git_worktree(path):
    """Return (worktree root, branch) if path is inside a linked git worktree
    (`git worktree add`, `claude --worktree`, EnterWorktree), else None.

    A linked worktree's root holds a .git file "gitdir: <repo>/.git/worktrees/<name>";
    the main checkout has a .git folder, and a submodule's gitdir is under modules/.
    The branch comes from that gitdir's HEAD (a short commit id when detached).
    Results are cached for a few seconds, since the sidebar redraws often."""
    if not path:
        return None
    now = time.monotonic()
    cached = _worktree_cache.get(path)
    if cached and now - cached[0] < WORKTREE_TTL:
        return cached[1]
    result = None
    directory = os.path.abspath(path)
    while True:
        dotgit = os.path.join(directory, ".git")
        if os.path.isdir(dotgit):
            break
        if os.path.isfile(dotgit):
            try:
                with open(dotgit, encoding="utf-8") as f:
                    line = f.readline().strip()
                gitdir = os.path.join(directory, line[len("gitdir:"):].strip()) \
                    if line.startswith("gitdir:") else ""
                if os.path.basename(os.path.dirname(os.path.normpath(gitdir))) == "worktrees":
                    with open(os.path.join(gitdir, "HEAD"), encoding="utf-8") as f:
                        head = f.readline().strip()
                    branch = head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") \
                        else head[5:] if head.startswith("ref: ") else head[:8]
                    result = (directory, branch)
            except OSError:
                pass
            break
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    _worktree_cache[path] = (now, result)
    return result


_rx = None


def rx_module():
    """ctm-rx.py loaded as a module, for the ssh options and platform names it
    shares with ctm."""
    global _rx
    if _rx is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("ctm_rx", RX_SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _rx = module
    return _rx


def git_origin(path):
    """The origin URL of the repository at path, unless it is a local path (which
    a remote system can't clone)."""
    try:
        r = subprocess.run(["git", "-C", path, "remote", "get-url", "origin"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    url = r.stdout.decode(errors="replace").strip() if r.returncode == 0 else ""
    if not url or url.startswith(("/", ".", "~", "file:")):
        return None
    return url


# The workspace shell of a remote workspace reports the remote's uname through a
# terminal title starting with this, so ctm learns the platform without another
# connection.
UNAME_TITLE = "ctm-uname|"


def remote_shell_argv(remote, origin):
    """ssh into the remote checkout, as the shared connection rx uses (so a
    password typed here serves rx too). The remote command is a single line for
    /bin/sh -c, which a csh login shell passes on unchanged. It runs the setup
    line, reports uname, offers to clone the repository if the folder is missing,
    then becomes the user's login shell."""
    rx = rx_module()
    host, path = remote["host"], remote["path"]
    setup = remote.get("setup")
    q = shlex.quote
    steps = [rx.DEFAULT_SETUP if setup is None else setup] if setup != "" else []
    steps.append('printf "\\033]0;' + UNAME_TITLE + '%s|%s|%s|%s|%s\\007" "`uname -s`" '
                 '"`uname -r`" "`uname -v`" "`uname -m`" "`uname -p 2>/dev/null`"')
    missing = [f"echo {q(f'[ctm] {path} does not exist on {host}.')}"]
    if origin:
        missing += [f"printf {q(f'Clone {origin} there? [y/N] ')}", "read a",
                    f'case "$a" in [yY]*) git clone {q(origin)} {q(path)} && cd {q(path)};; esac']
    else:
        missing.append(f"echo {q('Clone the repository there to use this workspace.')}")
    steps.append(f"if cd {q(path)} 2>/dev/null; then :; else " + "; ".join(missing) + "; fi")
    steps.append('case "$SHELL" in *csh|*bash|*zsh) exec "$SHELL" -l;; '
                 '*) exec "${SHELL:-/bin/sh}";; esac')
    script = "; ".join(steps)
    return rx.ssh_command() + rx.ssh_options() + rx.MASTER_OPTIONS + \
        ["-t", host, "/bin/sh -c " + q(script)]


def rx_bin_dir():
    """A folder holding `rx`, a link to this copy's ctm-rx.py, for session PATHs."""
    folder = os.path.join(rx_module().runtime_dir(), "bin")
    link = os.path.join(folder, "rx")
    os.makedirs(folder, exist_ok=True)
    if not (os.path.islink(link) and os.readlink(link) == RX_SCRIPT):
        tmp = f"{link}.{os.getpid()}"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        os.symlink(RX_SCRIPT, tmp)
        os.replace(tmp, link)
    return folder


def remote_root(ws):
    """The local tree a remote workspace mirrors: the git tree of its folder."""
    return git_repo_root(ws.cwd) or ws.cwd


def remote_env(ws):
    """Environment entries that give a session in a remote workspace its rx."""
    remote = ws.remote
    env = [f"PATH={rx_bin_dir()}:{os.environ.get('PATH', '/usr/bin:/bin')}",
           f"CTM_REMOTE={remote['host']}:{remote['path']}",
           f"CTM_REMOTE_LOCAL={remote_root(ws)}"]
    if remote.get("setup") is not None:
        env.append(f"CTM_REMOTE_SETUP={remote['setup']}")
    return env


def remote_prompt(ws):
    """What Claude is told about a remote workspace (--append-system-prompt)."""
    remote = ws.remote
    system = remote.get("platform") or "a UNIX-like system"
    return (
        f"This project's working tree ({remote_root(ws)}) is mirrored to {remote['host']}:"
        f"{remote['path']} on {system}, where Claude Code can't run. Edit files here as "
        f"usual, but build, test, run and debug on {remote['host']} with the `rx` command: "
        "`rx <command>` first copies your changes there, then runs the command in the "
        "matching remote folder, and translates paths between the two trees both ways. "
        "Examples: `rx make -j8`, `rx 'make 2>&1 | tail -50'`, `rx ./tests/run.sh`. "
        "Don't configure or build in the local tree. Files that exist only on the remote "
        "(build output, logs, core dumps) can be read with `rx cat <file>`. Commands run "
        "without a terminal, so drive interactive tools (debuggers such as dbx or gdb) in "
        "batch mode with command files. `rx --status` shows what would be copied; "
        "`rx --help` explains the rest. If rx can't connect, ask the user to select the "
        "workspace in ctm, which opens a shell on the remote (and its connection).")


def model_display_name(model):
    """claude-opus-5-5 -> Opus 5.5, claude-sonnet-4-5-20250929 -> Sonnet 4.5."""
    parts = model.split("[")[0].split("-")
    if parts and parts[0] == "claude":
        parts = parts[1:]
    if parts and len(parts[-1]) == 8 and parts[-1].isdigit():
        parts = parts[:-1]
    names = [p for p in parts if not p.isdigit()]
    numbers = [p for p in parts if p.isdigit()]
    if len(names) != 1 or not numbers:
        return model
    return names[0].capitalize() + " " + ".".join(numbers)


GENERIC_TITLES = {"claude", "claude code"}
PLACEHOLDER_NAME = "New session"  # shown until Claude gives the session a title
MAX_TITLE = 60


def session_title_from_terminal(title):
    """Claude Code titles its terminal like "✳ Fix the login bug", the first
    character showing its status. Return the topic, or "" if there is none."""
    i = 0
    while i < len(title) and (title[i].isspace() or unicodedata.category(title[i])[0] not in "LN"):
        i += 1
    title = " ".join(title[i:].split())
    if title.lower() in GENERIC_TITLES:
        return ""
    return title if len(title) <= MAX_TITLE else title[:MAX_TITLE - 1].rstrip() + "…"


def claude_in_foreground(term):
    """True if Claude Code, not the shell, runs in the terminal's foreground process
    group, so a shell's own title ("user@host: ~/dir") does not rename the session.
    ctm starts Claude under /bin/sh, which leads that group, so check every member."""
    try:
        pgid = os.tcgetpgrp(term.get_pty().get_fd())
    except (OSError, AttributeError, GLib.Error):
        return False
    for stat_path in glob.glob("/proc/[0-9]*/stat"):
        try:
            with open(stat_path, "rb") as f:
                stat = f.read()
            # pid (comm) state ppid pgrp ...; comm may contain spaces and ")"
            if int(stat[stat.rindex(b")") + 2:].split()[2]) != pgid:
                continue
            comm = stat[stat.index(b"(") + 1:stat.rindex(b")")].decode("utf-8", "replace")
        except (OSError, ValueError, IndexError):
            continue
        if comm == "claude":
            return True
    return False


# --------------------------------------------------------------------------
# Small dialog helpers

def message_dialog(parent, kind, text, secondary=None, buttons=Gtk.ButtonsType.OK):
    dlg = Gtk.MessageDialog(transient_for=parent, modal=True, message_type=kind,
                            buttons=buttons, text=text)
    if secondary:
        dlg.format_secondary_text(secondary)
    response = dlg.run()
    dlg.destroy()
    return response


def confirm(parent, text, secondary=None, ok_label="_OK"):
    dlg = Gtk.MessageDialog(transient_for=parent, modal=True,
                            message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.NONE,
                            text=text)
    if secondary:
        dlg.format_secondary_text(secondary)
    dlg.add_button("_Cancel", Gtk.ResponseType.CANCEL)
    dlg.add_button(ok_label, Gtk.ResponseType.OK)
    dlg.set_default_response(Gtk.ResponseType.OK)
    response = dlg.run()
    dlg.destroy()
    return response == Gtk.ResponseType.OK


def form_dialog(parent, title, ok_label):
    dlg = Gtk.Dialog(title=title, transient_for=parent, modal=True)
    dlg.add_button("_Cancel", Gtk.ResponseType.CANCEL)
    dlg.add_button(ok_label, Gtk.ResponseType.OK)
    dlg.set_default_response(Gtk.ResponseType.OK)
    grid = Gtk.Grid(column_spacing=12, row_spacing=8, margin=12)
    dlg.get_content_area().add(grid)
    return dlg, grid


def toolbar_icon(names):
    image = Gtk.Image.new_from_gicon(Gio.ThemedIcon.new_from_names(list(names)),
                                     Gtk.IconSize.LARGE_TOOLBAR)
    image.show()
    return image


def grid_row(grid, row, label, widget):
    lbl = Gtk.Label(label=label, xalign=1.0, use_underline=True)
    lbl.set_mnemonic_widget(widget)
    grid.attach(lbl, 0, row, 1, 1)
    widget.set_hexpand(True)
    grid.attach(widget, 1, row, 1, 1)


def folder_button(path):
    button = Gtk.FileChooserButton(title="Choose folder", action=Gtk.FileChooserAction.SELECT_FOLDER)
    if path and os.path.isdir(path):
        button.set_filename(path)
    else:
        button.set_filename(os.path.expanduser("~"))
    return button


# --------------------------------------------------------------------------
# Main window

class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=APP_NAME)
        self.app = app
        self.config = dict(DEFAULT_CONFIG)
        self.config.update(read_json(CONFIG_FILE, {}))
        self.workspaces = []
        self.sessions = {}
        self.current_id = None
        self.selected_ws_id = None
        self.shown_ws_id = None  # workspace whose own terminal is showing, instead of a session
        self._restore_ws_id = None
        self.prev_quit_ts = 0.0
        self._rebuilding = False
        self._spin_source = None
        self._spin_frame = 0
        self._save_source = None
        self._pane_refresh = set()
        self._pane_source = None
        self._saved_geometry = (1200, 800)
        self._maximized = False
        self._destroyed = False
        self._sidebar_state = (240, True)

        self.set_window_icon()
        self._build_ui()
        self._load_layout()
        self._watch_panes()
        self._watch_gnome_terminal()
        self.apply_sidebar_colors()
        self._restore_sessions()

        self.connect("key-press-event", self.on_key_press)
        self.connect("delete-event", self.on_delete)
        self.connect("destroy", self.on_destroy)
        self.connect("configure-event", self.on_configure)
        self.connect("window-state-event", self.on_window_state)
        self.connect("focus-in-event", self.on_focus_in)

    def set_window_icon(self):
        """ctm's own icon for this window and its dialogs; the stock terminal icon
        only if the file is missing."""
        try:
            Gtk.Window.set_default_icon_from_file(ICON_FILE)
            self.set_icon_from_file(ICON_FILE)
        except GLib.Error:
            Gtk.Window.set_default_icon_name(FALLBACK_ICON)
            self.set_icon_name(FALLBACK_ICON)

    # ---- UI construction -------------------------------------------------

    def _build_ui(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(root)

        toolbar = Gtk.Toolbar()
        toolbar.set_style(Gtk.ToolbarStyle.BOTH_HORIZ)
        toolbar.get_style_context().add_class(Gtk.STYLE_CLASS_PRIMARY_TOOLBAR)

        def tool(icon, label, tip, cb):
            item = Gtk.ToolButton(icon_widget=toolbar_icon(icon), label=label)
            item.set_tooltip_text(tip)
            item.set_is_important(True)
            item.connect("clicked", lambda *_: cb())
            toolbar.insert(item, -1)
            return item

        self.sidebar_button = Gtk.ToggleToolButton(
            icon_widget=toolbar_icon(("sidebar-show-symbolic", "view-left-pane-symbolic",
                                      "view-sidebar-start-symbolic", "view-dual-symbolic")),
            label="Sidebar")
        self.sidebar_button.set_tooltip_text("Show or hide the sidebar (F9)")
        self.sidebar_button.set_active(True)
        self.sidebar_button.connect("toggled", self.on_sidebar_toggled)
        toolbar.insert(self.sidebar_button, -1)
        toolbar.insert(Gtk.SeparatorToolItem(), -1)

        tool(("folder-new", "folder-new-symbolic"), "New workspace", "New workspace (Ctrl+Shift+N)", self.new_workspace_dialog)
        tool(("list-add", "tab-new-symbolic", "list-add-symbolic"), "New session", "New Claude session (Ctrl+Shift+T)", self.new_session_dialog)
        toolbar.insert(Gtk.SeparatorToolItem(), -1)

        self.restart_button = Gtk.MenuToolButton(
            icon_widget=toolbar_icon(("view-refresh", "view-refresh-symbolic")), label="Resume")
        self.restart_button.set_tooltip_text("Restart this session, resuming its conversation")
        self.restart_button.set_arrow_tooltip_text("More restart options")
        self.restart_button.set_is_important(True)
        self.restart_button.connect("clicked", lambda *_: self.restart_current("resume"))
        self.restart_button.set_menu(self._restart_menu(lambda: self.current_session()))
        toolbar.insert(self.restart_button, -1)

        self.attention_button = tool(("go-jump", "mail-mark-important-symbolic"), "Next attention",
                                     "Jump to a session that needs you (Ctrl+Shift+J)",
                                     self.jump_to_attention)
        self.close_button = tool(("window-close", "window-close-symbolic"), "Close session", "Close session (Ctrl+Shift+W)",
                                 lambda: self.close_session(self.current_session()))

        spacer = Gtk.SeparatorToolItem()
        spacer.set_draw(False)
        spacer.set_expand(True)
        toolbar.insert(spacer, -1)
        tool(("preferences-system", "emblem-system-symbolic", "preferences-system-symbolic"), "Settings", "Settings (Ctrl+,)", self.settings_dialog)
        root.pack_start(toolbar, False, False, 0)

        self.infobar = Gtk.InfoBar(message_type=Gtk.MessageType.WARNING)
        self.infobar_label = Gtk.Label(xalign=0.0)
        self.infobar_label.set_line_wrap(True)
        self.infobar.get_content_area().add(self.infobar_label)
        self.infobar.add_button("_Install hooks", 1)
        self.infobar.connect("response", self.on_infobar_response)
        self.infobar.set_no_show_all(True)
        root.pack_start(self.infobar, False, False, 0)

        self.paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        root.pack_start(self.paned, True, True, 0)

        # Sidebar
        # kind ("ws" or "s"), id, text markup, tooltip, status dot markup (sessions only)
        self.store = Gtk.TreeStore(str, str, str, str, str)
        self.tree = Gtk.TreeView(model=self.store)
        self.tree.set_headers_visible(False)
        self.tree.set_tooltip_column(3)
        self.tree.set_enable_search(False)
        column = Gtk.TreeViewColumn("")
        # The dot has its own cell, so a row's second line lines up under the name.
        dot = Gtk.CellRendererText(yalign=0.0)
        column.pack_start(dot, False)
        column.add_attribute(dot, "markup", 4)
        column.set_cell_data_func(dot, lambda _col, cell, model, it, _data:
                                  cell.set_visible(model[it][0] == "s"))
        renderer = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
        column.pack_start(renderer, True)
        column.add_attribute(renderer, "markup", 2)
        self.tree.append_column(column)
        self.tree.get_selection().connect("changed", self.on_selection_changed)
        self.tree.connect("row-activated", self.on_row_activated)
        self.tree.connect("row-expanded", self.on_row_toggled, True)
        self.tree.connect("row-collapsed", self.on_row_toggled, False)
        self.tree.connect("button-press-event", self.on_tree_button_press)
        self.tree.connect("button-release-event", self.on_tree_button_release)
        side = Gtk.ScrolledWindow()
        side.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        side.add(self.tree)
        side.set_size_request(160, -1)
        self.sidebar = side
        # Colors for the sidebar and the line next to it, from apply_sidebar_colors().
        # Terminals get it too, in configure_terminal(), for their padding.
        self._colors_css = Gtk.CssProvider()
        self.tree.get_style_context().add_provider(self._colors_css,
                                                   Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.paned.get_style_context().add_provider(self._colors_css,
                                                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.paned.pack1(side, False, False)

        # Terminals
        self.stack = Gtk.Stack()
        placeholder = Gtk.Label()
        placeholder.set_markup(
            "<big>No session selected</big>\n\n"
            "Ctrl+Shift+T — new Claude session\n"
            "Ctrl+Shift+N — new workspace\n"
            "Ctrl+, — settings")
        placeholder.set_justify(Gtk.Justification.CENTER)
        placeholder.get_style_context().add_class("dim-label")
        self.stack.add_named(placeholder, "__placeholder__")
        self.paned.pack2(self.stack, True, False)

        self.status = Gtk.Label(xalign=0.0, margin_start=8, margin_end=8, margin_top=3, margin_bottom=3)
        self.status.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.status.set_selectable(True)
        self.status.set_can_focus(False)
        root.pack_start(Gtk.Separator(), False, False, 0)
        root.pack_start(self.status, False, False, 0)

    def _restart_menu(self, get_session):
        menu = Gtk.Menu()
        for label, mode in (("Resume conversation", "resume"),
                            ("Start a new conversation", "fresh"),
                            ("Pick a past conversation…", "pick"),
                            ("Shell only", "shell")):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _i, m=mode: self.restart(get_session(), m))
            menu.append(item)
        menu.show_all()
        return menu

    def check_hooks(self):
        status = hooks_status()
        if status == "ok":
            self.infobar.hide()
            return
        if status == "missing":
            text = ("Claude Code hooks for ctm are not installed, so session status and "
                    "conversation restore will not work.")
        else:
            text = ("ctm's Claude Code hooks are outdated or point to another location "
                    "(ctm was moved or updated).")
        self.infobar_label.set_text(text)
        self.infobar.show()
        self.infobar.get_content_area().show_all()

    def on_infobar_response(self, _bar, response):
        if response == 1:
            ok, msg = install_hooks()
            message_dialog(self, Gtk.MessageType.INFO if ok else Gtk.MessageType.ERROR,
                           "Hooks installed" if ok else "Could not install hooks", msg)
            self.check_hooks()

    # ---- Layout persistence ---------------------------------------------

    def _load_layout(self):
        layout = read_json(LAYOUT_FILE, {})
        for w in layout.get("workspaces", []):
            if not isinstance(w, dict) or not w.get("id"):
                continue
            remote = w.get("remote")
            if not (isinstance(remote, dict) and remote.get("host") and remote.get("path")):
                remote = None
            ws = Workspace(w["id"], w.get("name") or "Workspace",
                           w.get("cwd") or os.path.expanduser("~"), w.get("expanded", True),
                           remote)
            for s in w.get("sessions", []):
                if not isinstance(s, dict) or not s.get("id"):
                    continue
                auto_name = s.get("auto_name", True) is not False
                session = Session(s["id"], s.get("name") or ("" if auto_name else "session"),
                                  s.get("cwd") or ws.cwd, auto_name)
                session.record = read_json(os.path.join(PANE_DIR, session.id + ".json"), {})
                ws.sessions.append(session)
                self.sessions[session.id] = session
            self.workspaces.append(ws)
        if not self.workspaces:
            self.workspaces.append(Workspace(uuid.uuid4().hex, "Default", os.path.expanduser("~")))
        self.prev_quit_ts = float(layout.get("quit_ts") or 0)
        current = layout.get("current")
        self.current_id = current if current in self.sessions else None
        if not self.current_id and self.workspace_by_id(current):
            self._restore_ws_id = current

        win = layout.get("window", {})
        width, height = int(win.get("width", 1200)), int(win.get("height", 800))
        self.set_default_size(width, height)
        self._saved_geometry = (width, height)
        if win.get("maximized"):
            self.maximize()
        self.paned.set_position(int(layout.get("sidebar", 240)))
        if layout.get("sidebar_visible") is False:
            self.sidebar_button.set_active(False)
        self._cleanup_stale_panes()

    def save_layout(self, quitting=False):
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save_source = None
        # Once the window is destroyed (closed, then the app's shutdown saves again),
        # the sidebar reports itself hidden: keep what was saved while it was alive.
        if not self._destroyed:
            self._sidebar_state = (self.paned.get_position(), self.sidebar.get_visible())
        layout = {
            "version": 1,
            "workspaces": [w.to_json() for w in self.workspaces],
            "current": self.current_id or self.shown_ws_id,
            "window": {"width": self._saved_geometry[0], "height": self._saved_geometry[1],
                       "maximized": self._maximized},
            "sidebar": self._sidebar_state[0],
            "sidebar_visible": self._sidebar_state[1],
            "quit_ts": time.time() if quitting else self.prev_quit_ts,
        }
        try:
            write_json_atomic(LAYOUT_FILE, layout, indent=1)
        except OSError as e:
            print(f"ctm: could not save layout: {e}", file=sys.stderr)

    def schedule_save(self):
        if self._save_source:
            GLib.source_remove(self._save_source)
        self._save_source = GLib.timeout_add(800, self._scheduled_save)

    def _scheduled_save(self):
        self._save_source = None
        self.save_layout()
        return False

    def _cleanup_stale_panes(self):
        cutoff = time.time() - 30 * 86400
        for path in glob.glob(os.path.join(PANE_DIR, "*.json")):
            pid = os.path.basename(path)[:-5]
            try:
                if pid not in self.sessions and os.path.getmtime(path) < cutoff:
                    os.unlink(path)
            except OSError:
                pass

    def save_config(self):
        try:
            write_json_atomic(CONFIG_FILE, self.config, indent=2)
        except OSError as e:
            print(f"ctm: could not save settings: {e}", file=sys.stderr)

    # ---- Pane state watching ---------------------------------------------

    def _watch_panes(self):
        os.makedirs(PANE_DIR, exist_ok=True)
        self.monitor = Gio.File.new_for_path(PANE_DIR).monitor_directory(
            Gio.FileMonitorFlags.WATCH_MOVES, None)
        self.monitor.connect("changed", self.on_pane_file_changed)

    def on_pane_file_changed(self, _monitor, file, other, event):
        for f in (file, other):
            if f is None:
                continue
            name = f.get_basename() or ""
            if name.startswith(".") or not name.endswith(".json"):
                continue
            self._pane_refresh.add(name[:-5])
        if self._pane_refresh and not self._pane_source:
            self._pane_source = GLib.timeout_add(50, self._refresh_panes)

    def _refresh_panes(self):
        self._pane_source = None
        ids, self._pane_refresh = self._pane_refresh, set()
        for pid in ids:
            session = self.sessions.get(pid)
            if not session:
                continue
            record = read_json(os.path.join(PANE_DIR, pid + ".json"), {})
            if not record:
                continue
            self.on_session_record(session, record)
        return False

    def on_session_record(self, session, record):
        old_state = session.state
        session.record = record
        new_state = session.state
        if new_state != old_state:
            if new_state == "done":
                session.seen = self.is_watching(session)
                if not session.seen:
                    self.notify(session, f"{session.display_name}: Claude finished",
                                self.workspace_of(session).name)
            elif new_state == "blocked":
                if not self.is_watching(session):
                    self.notify(session, f"{session.display_name}: Claude needs your input",
                                record.get("message") or "")
        self.update_session_row(session)
        self.update_spinner()
        self.update_title()
        if session.id == self.current_id:
            self.update_status()

    def is_watching(self, session):
        return session.id == self.current_id and self.is_active()

    def notify(self, session, title, body):
        if self.config.get("notify"):
            note = Gio.Notification.new(title)
            if body:
                note.set_body(body)
            note.set_default_action_and_target("app.focus-session", GLib.Variant("s", session.id))
            self.app.send_notification("ctm-" + session.id, note)
        if not self.is_active():
            self.set_urgency_hint(True)

    # ---- Sessions: spawning -----------------------------------------------

    def _restore_sessions(self):
        self.rebuild_tree()
        if self.config.get("restore", "all") == "all":
            for ws in self.workspaces:
                for s in ws.sessions:
                    self.spawn(s, "auto")
        if self.current_id:
            self.show_session(self.sessions[self.current_id], focus=True)
        elif self._restore_ws_id:
            self.show_workspace(self.workspace_by_id(self._restore_ws_id), focus=True)
        self.update_title()
        self.update_status()

    def user_ended(self, record):
        if record.get("state") != "ended" or record.get("end_reason") not in USER_EXIT_REASONS:
            return False
        ts = record.get("ts", 0)
        # SessionEnd events caused by ctm itself closing are not the user's choice.
        if self.prev_quit_ts and self.prev_quit_ts - 2 <= ts <= self.prev_quit_ts + 30:
            return False
        return True

    def build_argv(self, session, mode, worktree=None):
        """worktree (fresh starts only): None, or a name for `claude --worktree`, ""
        letting Claude Code pick one."""
        record = session.record
        conversation = record.get("session_id")
        if mode == "auto":
            if conversation and self.user_ended(record):
                mode = "shell"
            elif conversation and transcript_exists(record):
                mode = "resume"
            else:
                mode = "fresh"
        if mode == "resume" and not (conversation and transcript_exists(record)):
            mode = "fresh"
        user_shell = os.environ.get("SHELL") or "/bin/bash"
        if mode == "shell":
            return [user_shell], mode
        cmd = [find_claude(self.config.get("claude_command") or "claude")]
        try:
            cmd += shlex.split(self.config.get("claude_args") or "")
        except ValueError:
            pass
        if mode == "resume":
            cmd += ["--resume", conversation]
        elif mode == "pick":
            cmd += ["--resume"]
        elif mode == "fresh" and worktree is not None:
            # "=" keeps a name starting with "-" from reading as an option.
            cmd += [f"--worktree={worktree}" if worktree else "--worktree"]
        ws = self.workspace_of(session)
        if ws and ws.remote:
            cmd += ["--append-system-prompt", remote_prompt(ws)]
        script = shlex.join(cmd) + "\nexec " + shlex.quote(user_shell)
        return ["/bin/sh", "-c", script], mode

    def spawn(self, session, mode, worktree=None):
        if session.terminal:
            self.destroy_terminal(session)
        if mode in ("fresh", "pick") and session.auto_name:
            session.name = ""  # another conversation: wait for its title
        term = Vte.Terminal()
        self.configure_terminal(term)
        term.connect("child-exited", self.on_child_exited, session)
        try:
            term.connect("window-title-changed", self.on_terminal_title, session)
        except TypeError:
            pass  # signal gone in a future VTE; sessions then keep their names
        term.connect("button-press-event", self.on_terminal_button_press)
        self.accept_drops(term)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.add(term)
        scroller.show_all()
        self.stack.add_named(scroller, session.id)
        session.terminal, session.scroller = term, scroller

        cwd = session.work_dir
        if not os.path.isdir(cwd):
            cwd = session.cwd if os.path.isdir(session.cwd) else os.path.expanduser("~")
            term.feed(f"\x1b[33m[ctm] Folder {session.work_dir} not found, using {cwd}]\x1b[0m\r\n"
                      .encode())
        argv, mode = self.build_argv(session, mode, worktree)
        session.spawn_mode = mode
        session.spawn_ts = time.time()
        session.spawned = True
        session.alive = True
        session.pid = None
        env = [f"CTM_PANE={session.id}", f"CTM_SESSION_NAME={session.display_name}"]
        ws = self.workspace_of(session)
        if ws and ws.remote:
            try:
                env += remote_env(ws)
            except (OSError, ImportError, SyntaxError) as e:
                term.feed(f"\x1b[31m[ctm] rx is not available: {e}\x1b[0m\r\n".encode())
        term.spawn_async(Vte.PtyFlags.DEFAULT, cwd, argv, env, GLib.SpawnFlags.DEFAULT,
                         None, None, -1, None, self.on_spawned, session)
        self.update_session_row(session)

    def on_spawned(self, term, pid, error, session):
        if error is not None or pid == -1:
            session.alive = False
            msg = error.message if error is not None else "unknown error"
            term.feed(f"\x1b[31m[ctm] Could not start: {msg}\x1b[0m\r\n".encode())
            self.update_session_row(session)
        else:
            session.pid = pid

    def on_terminal_title(self, term, session):
        """Name the session after the title Claude Code gives its terminal."""
        if session.terminal is not term or not session.auto_name:
            return
        title = session_title_from_terminal(term.get_window_title() or "")
        if not title or title == session.name or not claude_in_foreground(term):
            return
        session.name = title
        self.update_session_row(session)
        self.update_title()
        self.schedule_save()

    def on_child_exited(self, term, _status, session):
        if session.terminal is not term:
            return
        session.alive = False
        session.pid = None
        term.feed(b"\r\n\x1b[2m[ctm] Process exited. Press Enter to restart this session.\x1b[0m\r\n")
        self.update_session_row(session)
        self.update_spinner()
        self.update_title()
        if session.id == self.current_id:
            self.update_status()

    def destroy_terminal(self, session):
        if session.scroller:
            self.stack.remove(session.scroller)
            session.scroller.destroy()
        session.terminal = session.scroller = None
        session.alive = False
        session.pid = None

    def restart(self, session, mode):
        if not session:
            return
        self.spawn(session, mode)
        self.show_session(session, focus=True)

    def restart_current(self, mode):
        self.restart(self.current_session(), mode)

    def spawn_workspace_terminal(self, ws):
        """A plain shell in the workspace's folder, outside ctm's session tracking."""
        self.destroy_workspace_terminal(ws)
        term = Vte.Terminal()
        self.configure_terminal(term)
        term.connect("child-exited", self.on_workspace_child_exited, ws)
        term.connect("button-press-event", self.on_terminal_button_press)
        self.accept_drops(term)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.add(term)
        scroller.show_all()
        self.stack.add_named(scroller, ws.page)
        ws.terminal, ws.scroller = term, scroller

        cwd = ws.cwd
        if not os.path.isdir(cwd):
            cwd = os.path.expanduser("~")
            term.feed(f"\x1b[33m[ctm] Folder {ws.cwd} not found, using {cwd}]\x1b[0m\r\n".encode())
        if ws.remote:
            try:
                argv = remote_shell_argv(ws.remote, git_origin(ws.cwd))
            except (OSError, ImportError, SyntaxError) as e:
                term.feed(f"\x1b[31m[ctm] Can't load {RX_SCRIPT}: {e}\x1b[0m\r\n".encode())
                return
            try:
                term.connect("window-title-changed", self.on_workspace_title, ws)
            except TypeError:
                pass  # signal gone in a future VTE; the platform then stays unknown
            term.feed(f"\x1b[2m[ctm] Connecting to {ws.remote['host']}…\x1b[0m\r\n".encode())
        else:
            argv = [os.environ.get("SHELL") or "/bin/bash"]
        ws.alive = True
        # Empty CTM_PANE keeps the hook inert if ctm itself was started from a session.
        env = ["CTM_PANE=", "CTM_SESSION_NAME="]
        term.spawn_async(Vte.PtyFlags.DEFAULT, cwd, argv, env, GLib.SpawnFlags.DEFAULT,
                         None, None, -1, None, self.on_workspace_spawned, ws)

    def on_workspace_spawned(self, term, pid, error, ws):
        if error is not None or pid == -1:
            ws.alive = False
            msg = error.message if error is not None else "unknown error"
            term.feed(f"\x1b[31m[ctm] Could not start: {msg}\x1b[0m\r\n".encode())

    def on_workspace_title(self, term, ws):
        """Learn the remote's platform from the title its shell's first command sets."""
        title = term.get_window_title() or ""
        if ws.terminal is not term or not ws.remote or not title.startswith(UNAME_TITLE):
            return
        uname = title[len(UNAME_TITLE):].replace("|", "\n").encode()
        platform = rx_module().platform_name(uname)
        if platform and platform != ws.remote.get("platform"):
            ws.remote["platform"] = platform
            self.update_workspace_row(ws)
            if ws.id == self.shown_ws_id:
                self.update_status()
            self.schedule_save()

    def on_workspace_child_exited(self, term, _status, ws):
        if ws.terminal is not term:
            return
        ws.alive = False
        if ws.remote:
            term.feed(f"\r\n\x1b[2m[ctm] Disconnected from {ws.remote['host']}. "
                      "Press Enter to reconnect.\x1b[0m\r\n".encode())
        else:
            term.feed(b"\r\n\x1b[2m[ctm] Shell exited. Press Enter to start a new one.\x1b[0m\r\n")
        if ws.id == self.shown_ws_id:
            self.update_status()

    def destroy_workspace_terminal(self, ws):
        if ws.scroller:
            self.stack.remove(ws.scroller)
            ws.scroller.destroy()
        ws.terminal = ws.scroller = None
        ws.alive = False

    def all_terminals(self):
        for item in list(self.sessions.values()) + self.workspaces:
            if item.terminal:
                yield item.terminal

    def visible_terminal(self):
        """The terminal on show: the current session's, or a workspace's own."""
        if self.shown_ws_id:
            ws = self.workspace_by_id(self.shown_ws_id)
            return ws.terminal if ws else None
        cur = self.current_session()
        return cur.terminal if cur else None

    # ---- Terminal configuration -----------------------------------------

    def _watch_gnome_terminal(self):
        """Re-apply colors when GNOME Terminal's default profile or its colors change."""
        self._gt_profiles = self._gt_profile = None
        if not gnome_terminal_available():
            return
        self._gt_profiles = Gio.Settings.new(GNOME_TERMINAL_PROFILES)
        self._gt_profiles.connect("changed::default", self._on_gnome_terminal_changed)
        self._gt_profile = gnome_terminal_profile()
        if self._gt_profile:
            self._gt_profile.connect("changed", self._on_gnome_terminal_changed)

    def _on_gnome_terminal_changed(self, settings, _key):
        if settings is self._gt_profiles:
            self._gt_profile = gnome_terminal_profile()
            if self._gt_profile:
                self._gt_profile.connect("changed", self._on_gnome_terminal_changed)
        if self.config.get("color_scheme") == "gnome-terminal":
            self.apply_colors_everywhere()

    @staticmethod
    def _rgba(spec):
        rgba = Gdk.RGBA()
        return rgba if spec and rgba.parse(spec) else None

    def _gnome_terminal_colors(self):
        """GNOME Terminal's default profile colors as a terminal_colors() dict, or None."""
        profile = getattr(self, "_gt_profile", None) or gnome_terminal_profile()
        if not profile:
            return None
        if profile.get_boolean("use-theme-colors"):
            fg, bg = self._system_colors() or self._fixed_colors("dark")
        else:
            fg = self._rgba(profile.get_string("foreground-color"))
            bg = self._rgba(profile.get_string("background-color"))
        palette = [self._rgba(c) for c in profile.get_strv("palette")]
        if not (fg and bg) or len(palette) not in (8, 16, 232, 256) or None in palette:
            return None
        cursor = profile.get_boolean("cursor-colors-set")
        highlight = profile.get_boolean("highlight-colors-set")

        def color(key, enabled=True):
            return self._rgba(profile.get_string(key)) if enabled else None

        return {
            "fg": fg, "bg": bg, "palette": palette,
            "bold_is_bright": profile.get_boolean("bold-is-bright"),
            "bold": color("bold-color", not profile.get_boolean("bold-color-same-as-fg")),
            "cursor": color("cursor-background-color", cursor),
            "cursor_fg": color("cursor-foreground-color", cursor),
            "highlight": color("highlight-background-color", highlight),
            "highlight_fg": color("highlight-foreground-color", highlight),
        }

    def terminal_colors(self):
        """The colors terminals use with the current color setting."""
        if self.config.get("color_scheme") == "gnome-terminal":
            colors = self._gnome_terminal_colors()
            if colors:
                return colors
        fg, bg = self._scheme_colors()
        return {"fg": fg, "bg": bg, "palette": [self._rgba(c) for c in TANGO_PALETTE],
                "bold_is_bright": False, "bold": None, "cursor": None, "cursor_fg": None,
                "highlight": None, "highlight_fg": None}

    def apply_colors(self, term, colors=None):
        c = colors or self.terminal_colors()
        term.set_colors(c["fg"], c["bg"], c["palette"])
        term.set_bold_is_bright(c["bold_is_bright"])
        term.set_color_bold(c["bold"])
        term.set_color_cursor(c["cursor"])
        term.set_color_cursor_foreground(c["cursor_fg"])
        term.set_color_highlight(c["highlight"])
        term.set_color_highlight_foreground(c["highlight_fg"])

    def apply_colors_everywhere(self):
        colors = self.terminal_colors()
        for term in self.all_terminals():
            self.apply_colors(term, colors)
        self.apply_sidebar_colors(colors)

    def apply_sidebar_colors(self, colors=None):
        """Give the sidebar and the line between it and the terminal the terminal's
        colors, so they do not stand out; the selected row and the line are blends of
        text and background. Also sets the space between that line and terminal text."""
        c = colors or self.terminal_colors()
        fg, bg = c["fg"], c["bg"]

        def css(rgba):
            return f"rgb({round(rgba.red * 255)},{round(rgba.green * 255)},{round(rgba.blue * 255)})"

        def mix(a, b, t):
            out = Gdk.RGBA()
            out.red, out.green, out.blue = (x + (y - x) * t for x, y in
                                            ((a.red, b.red), (a.green, b.green), (a.blue, b.blue)))
            out.alpha = 1.0
            return out

        data = (f"treeview.view {{ background-color: {css(bg)}; color: {css(fg)}; }}\n"
                f"treeview.view:hover {{ background-color: {css(mix(bg, fg, 0.08))}; }}\n"
                f"treeview.view:selected, treeview.view:selected:focus {{ "
                f"background-color: {css(mix(bg, fg, 0.22))}; color: {css(fg)}; }}\n"
                f"paned > separator {{ background-color: {css(mix(bg, fg, 0.18))}; "
                f"background-image: none; }}\n"
                f"vte-terminal {{ padding: 0 0 0 {TERMINAL_PADDING}px; }}\n")
        self._colors_css.load_from_data(data.encode())

    def _system_colors(self):
        ctx = self.tree.get_style_context()
        ok_fg, fg = ctx.lookup_color("theme_text_color")
        ok_bg, bg = ctx.lookup_color("theme_base_color")
        return (fg, bg) if ok_fg and ok_bg else None

    @staticmethod
    def _fixed_colors(scheme):
        fg_s, bg_s = SCHEMES.get(scheme, SCHEMES["dark"])
        fg, bg = Gdk.RGBA(), Gdk.RGBA()
        fg.parse(fg_s)
        bg.parse(bg_s)
        return fg, bg

    def _scheme_colors(self):
        scheme = self.config.get("color_scheme", "system")
        if scheme not in SCHEMES:  # "system", or "gnome-terminal" when it is unavailable
            colors = self._system_colors()
            if colors:
                return colors
        return self._fixed_colors(scheme)

    def configure_terminal(self, term):
        term.set_font(Pango.FontDescription.from_string(self.config.get("font") or "Monospace 11"))
        term.set_font_scale(float(self.config.get("font_scale") or 1.0))
        term.set_scrollback_lines(int(self.config.get("scrollback") or 10000))
        term.set_audible_bell(False)
        term.set_mouse_autohide(True)
        term.set_allow_hyperlink(True)
        term.set_scroll_on_output(False)
        term.set_scroll_on_keystroke(True)
        term.set_cursor_blink_mode(Vte.CursorBlinkMode.SYSTEM)
        term.set_word_char_exceptions("-,./?%&#:_=+@~")
        term.get_style_context().add_provider(self._colors_css,
                                              Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.apply_colors(term)
        if not getattr(self, "_url_regex", None):
            try:
                self._url_regex = Vte.Regex.new_for_match(URL_REGEX, -1, PCRE2_UTF | PCRE2_MULTILINE)
            except GLib.Error:
                self._url_regex = False
        if self._url_regex:
            tag = term.match_add_regex(self._url_regex, 0)
            term.match_set_cursor_name(tag, "pointer")

    def accept_drops(self, term):
        """Paste dropped files as quoted paths and dropped text as is, like GNOME Terminal.

        Claude Code attaches an image when its path is pasted, so this is what makes
        dragging a screenshot into a session work.
        """
        targets = [Gtk.TargetEntry.new("text/uri-list", 0, DROP_URIS)]
        targets += [Gtk.TargetEntry.new(t, 0, DROP_TEXT)
                    for t in ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain")]
        term.drag_dest_set(Gtk.DestDefaults.ALL, targets, Gdk.DragAction.COPY)
        term.connect("drag-data-received", self.on_terminal_drop)

    def on_terminal_drop(self, term, _context, _x, _y, data, info, _time):
        if info == DROP_URIS:
            words = []
            for uri in data.get_uris() or []:
                try:
                    path = GLib.filename_from_uri(uri)[0]
                except GLib.Error:
                    path = uri  # not a local file: paste the URI itself
                words.append(GLib.shell_quote(path))
            text = " ".join(words) + " " if words else ""
        else:
            text = data.get_text() or ""
        if not text:
            return
        if hasattr(term, "paste_text"):
            term.paste_text(text)  # bracketed paste when the program asks for it
        else:
            term.feed_child(text.encode())
        term.grab_focus()

    def apply_config_to_terminals(self):
        for term in self.all_terminals():
            # Re-applying adds a second URL matcher; clear first.
            term.match_remove_all()
            self.configure_terminal(term)
        self.apply_sidebar_colors()

    def set_font_scale(self, scale):
        scale = max(0.5, min(3.0, scale))
        self.config["font_scale"] = round(scale, 2)
        for term in self.all_terminals():
            term.set_font_scale(scale)
        self.save_config()

    def on_terminal_button_press(self, term, event):
        uri = None
        if term.get_allow_hyperlink():
            uri = term.hyperlink_check_event(event)
        if not uri:
            match = term.match_check_event(event)
            uri = match[0] if match else None
        if event.button == 1 and event.state & Gdk.ModifierType.CONTROL_MASK and uri:
            self.open_uri(uri)
            return True
        if event.button == 3:
            self.terminal_menu(term, uri).popup_at_pointer(event)
            return True
        return False

    def terminal_menu(self, term, uri):
        menu = Gtk.Menu()

        def add(label, cb, sensitive=True):
            item = Gtk.MenuItem(label=label)
            item.set_sensitive(sensitive)
            item.connect("activate", lambda *_: cb())
            menu.append(item)

        if uri:
            add("Open link", lambda: self.open_uri(uri))
            add("Copy link", lambda: Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(uri, -1))
            menu.append(Gtk.SeparatorMenuItem())
        add("Copy", lambda: term.copy_clipboard_format(Vte.Format.TEXT), term.get_has_selection())
        add("Paste", term.paste_clipboard)
        add("Select all", term.select_all)
        menu.append(Gtk.SeparatorMenuItem())
        add("Zoom in", lambda: self.set_font_scale(self.config["font_scale"] + 0.1))
        add("Zoom out", lambda: self.set_font_scale(self.config["font_scale"] - 0.1))
        add("Normal size", lambda: self.set_font_scale(1.0))
        menu.show_all()
        menu.attach_to_widget(term, None)
        return menu

    def open_uri(self, uri):
        try:
            Gtk.show_uri_on_window(self, uri, Gdk.CURRENT_TIME)
        except GLib.Error as e:
            message_dialog(self, Gtk.MessageType.ERROR, "Could not open link", e.message)

    # ---- Sidebar ---------------------------------------------------------

    def workspace_of(self, session):
        for ws in self.workspaces:
            if session in ws.sessions:
                return ws
        return None

    def workspace_by_id(self, wid):
        for ws in self.workspaces:
            if ws.id == wid:
                return ws
        return None

    def current_session(self):
        return self.sessions.get(self.current_id) if self.current_id else None

    def session_markup(self, s):
        state = s.state
        name = GLib.markup_escape_text(s.display_name)
        if not s.name:
            name = f"<span alpha='60%'>{name}</span>"
        if state == "working":
            dot = f"<span foreground='{COLORS['working']}'>{SPINNER[self._spin_frame]}</span>"
        elif state == "waiting":
            dot = f"<span foreground='{COLORS['working']}'>◔</span>"
        elif state == "blocked":
            dot = f"<span foreground='{COLORS['blocked']}'>●</span>"
            name = f"<b>{name}</b>"
        elif state == "done" and not s.seen:
            dot = f"<span foreground='{COLORS['done']}'>●</span>"
            name = f"<b>{name}</b>"
        elif state in ("idle", "done"):
            dot = f"<span foreground='{COLORS['idle']}'>●</span>"
        elif state == "starting":
            dot = f"<span foreground='{COLORS['idle']}'>◌</span>"
        elif state == "shell":
            dot = f"<span foreground='{COLORS['idle']}'>▪</span>"
        elif state == "closed":
            dot = f"<span foreground='{COLORS['idle']}'>✕</span>"
            name = f"<span alpha='60%'>{name}</span>"
        else:  # suspended
            dot = f"<span foreground='{COLORS['idle']}'>○</span>"
            name = f"<i>{name}</i>"
        details = self.model_label(s, " · ")
        worktree = s.worktree
        if worktree:
            details = " · ".join(filter(None, [details, "⎇ " + os.path.basename(worktree[0])]))
        if state == "waiting":
            details = " · ".join(filter(None, [s.waiting_text, details]))
        if details:
            name += f"\n<small><span alpha='60%'>{GLib.markup_escape_text(details)}</span></small>"
        return dot, name

    def session_tooltip(self, s):
        lines = [s.display_name, s.current_dir, "Status: " + STATE_TEXT.get(s.state, s.state)]
        worktree = s.worktree
        if worktree:
            lines.append(f"Worktree: {os.path.basename(worktree[0])} (branch {worktree[1]})")
        if s.conversation_id:
            lines.append("Conversation: " + s.conversation_id)
        if s.state == "blocked" and s.record.get("message"):
            lines.append(s.record["message"])
        for agent in s.background_agents:
            lines.append("• " + (agent.get("description") or agent.get("agent_type") or "agent"))
        return GLib.markup_escape_text("\n".join(lines))

    def workspace_markup(self, ws):
        name = f"<b>{GLib.markup_escape_text(ws.name)}</b>"
        folder = ws.cwd.replace(os.path.expanduser("~"), "~", 1)
        if ws.remote:
            folder = " · ".join(filter(None, [f"⇄ {ws.remote['host']}",
                                              ws.remote.get("platform"), folder]))
        folder = GLib.markup_escape_text(folder)
        blocked = sum(1 for s in ws.sessions if s.state == "blocked")
        done = sum(1 for s in ws.sessions if s.state == "done" and not s.seen)
        badges = ""
        if blocked:
            badges += f"  <span foreground='{COLORS['blocked']}'>●{blocked}</span>"
        if done:
            badges += f"  <span foreground='{COLORS['done']}'>●{done}</span>"
        return f"{name}{badges}\n<small><span alpha='60%'>{folder}</span></small>"

    def workspace_tooltip(self, ws):
        lines = [ws.name, ws.cwd]
        if ws.remote:
            platform = ws.remote.get("platform")
            lines.append(f"Remote: {ws.remote['host']}:{ws.remote['path']}"
                         + (f" ({platform})" if platform else ""))
        return GLib.markup_escape_text("\n".join(lines))

    def update_workspace_row(self, ws):
        it = self.find_iter(ws.id)
        if it:
            self.store[it][2] = self.workspace_markup(ws)
            self.store[it][3] = self.workspace_tooltip(ws)

    def rebuild_tree(self):
        self._rebuilding = True
        self.store.clear()
        for ws in self.workspaces:
            it = self.store.append(None, ["ws", ws.id, self.workspace_markup(ws),
                                          self.workspace_tooltip(ws), ""])
            for s in ws.sessions:
                dot, text = self.session_markup(s)
                self.store.append(it, ["s", s.id, text, self.session_tooltip(s), dot])
            if ws.expanded:
                self.tree.expand_row(self.store.get_path(it), False)
        self._rebuilding = False
        self.select_row(self.current_id or self.selected_ws_id)

    def find_iter(self, item_id):
        it = self.store.get_iter_first()
        while it:
            if self.store[it][1] == item_id:
                return it
            child = self.store.iter_children(it)
            while child:
                if self.store[child][1] == item_id:
                    return child
                child = self.store.iter_next(child)
            it = self.store.iter_next(it)
        return None

    def select_row(self, item_id):
        it = self.find_iter(item_id) if item_id else None
        if not it:
            return
        selection = self.tree.get_selection()
        _model, current = selection.get_selected()
        if current and self.store[current][1] == item_id:
            return
        path = self.store.get_path(it)
        if path.get_depth() > 1:
            parent = path.copy()
            parent.up()
            self.tree.expand_row(parent, False)
        self._rebuilding = True
        selection.select_iter(it)
        self._rebuilding = False
        self.tree.scroll_to_cell(path, None, False, 0, 0)

    def update_session_row(self, session):
        it = self.find_iter(session.id)
        if it:
            self.store[it][4], self.store[it][2] = self.session_markup(session)
            self.store[it][3] = self.session_tooltip(session)
            parent = self.store.iter_parent(it)
            ws = self.workspace_of(session)
            if parent and ws:
                self.store[parent][2] = self.workspace_markup(ws)

    def update_spinner(self):
        working = any(s.state == "working" for s in self.sessions.values())
        if working and not self._spin_source:
            self._spin_source = GLib.timeout_add(250, self._spin_tick)
        elif not working and self._spin_source:
            GLib.source_remove(self._spin_source)
            self._spin_source = None

    def _spin_tick(self):
        self._spin_frame = (self._spin_frame + 1) % len(SPINNER)
        any_working = False
        for s in self.sessions.values():
            if s.state == "working":
                any_working = True
                it = self.find_iter(s.id)
                if it:
                    self.store[it][4] = self.session_markup(s)[0]
        if not any_working:
            self._spin_source = None
            return False
        return True

    def on_selection_changed(self, selection):
        if self._rebuilding:
            return
        model, it = selection.get_selected()
        if not it:
            return
        kind, item_id = model[it][0], model[it][1]
        if kind == "s":
            self.show_session(self.sessions[item_id], focus=False)
        else:
            self.show_workspace(self.workspace_by_id(item_id), focus=False)

    def on_row_activated(self, _tree, path, _column):
        it = self.store.get_iter(path)
        if self.store[it][0] == "s":
            self.show_session(self.sessions[self.store[it][1]], focus=True)
        elif self.tree.row_expanded(path):
            self.tree.collapse_row(path)
        else:
            self.tree.expand_row(path, False)

    def on_row_toggled(self, _tree, it, _path, expanded):
        if self._rebuilding:
            return
        ws = self.workspace_by_id(self.store[it][1])
        if ws:
            ws.expanded = expanded
            self.schedule_save()

    def on_tree_button_release(self, _tree, event):
        if event.button == 1:
            shown = self.shown_ws_id or self.current_id
            term = self.visible_terminal()
            _m, it = self.tree.get_selection().get_selected()
            if shown and it and self.store[it][1] == shown and term:
                GLib.idle_add(term.grab_focus)
        return False

    def on_tree_button_press(self, tree, event):
        if event.button != 3:
            return False
        hit = tree.get_path_at_pos(int(event.x), int(event.y))
        if not hit:
            menu = Gtk.Menu()
            item = Gtk.MenuItem(label="New workspace…")
            item.connect("activate", lambda *_: self.new_workspace_dialog())
            menu.append(item)
            menu.show_all()
            menu.attach_to_widget(tree, None)
            menu.popup_at_pointer(event)
            return True
        path = hit[0]
        tree.get_selection().select_path(path)
        it = self.store.get_iter(path)
        kind, item_id = self.store[it][0], self.store[it][1]
        menu = self.session_menu(self.sessions[item_id]) if kind == "s" \
            else self.workspace_menu(self.workspace_by_id(item_id))
        menu.attach_to_widget(tree, None)
        menu.popup_at_pointer(event)
        return True

    def session_menu(self, s):
        menu = Gtk.Menu()

        def add(label, cb, sensitive=True, parent=menu):
            item = Gtk.MenuItem(label=label)
            item.set_sensitive(sensitive)
            item.connect("activate", lambda *_: cb())
            parent.append(item)
            return item

        add("Rename…", lambda: self.rename_dialog(s))
        restart = Gtk.MenuItem(label="Restart")
        restart.set_submenu(self._restart_menu(lambda: s))
        menu.append(restart)
        menu.append(Gtk.SeparatorMenuItem())
        ws = self.workspace_of(s)
        idx = ws.sessions.index(s)
        add("Move up", lambda: self.move_session(s, -1), idx > 0)
        add("Move down", lambda: self.move_session(s, 1), idx < len(ws.sessions) - 1)
        others = [w for w in self.workspaces if w is not ws]
        move_to = Gtk.MenuItem(label="Move to workspace")
        move_to.set_sensitive(bool(others))
        sub = Gtk.Menu()
        for w in others:
            add(w.name, lambda w=w: self.move_session_to(s, w), parent=sub)
        move_to.set_submenu(sub)
        menu.append(move_to)
        menu.append(Gtk.SeparatorMenuItem())
        add("Copy conversation ID", lambda: Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            .set_text(s.conversation_id, -1), bool(s.conversation_id))
        add("Open folder", lambda: self.open_uri(GLib.filename_to_uri(s.work_dir, None)))
        menu.append(Gtk.SeparatorMenuItem())
        add("Close session", lambda: self.close_session(s))
        menu.show_all()
        return menu

    def workspace_menu(self, ws):
        menu = Gtk.Menu()

        def add(label, cb, sensitive=True):
            item = Gtk.MenuItem(label=label)
            item.set_sensitive(sensitive)
            item.connect("activate", lambda *_: cb())
            menu.append(item)

        idx = self.workspaces.index(ws)
        add("New session here…", lambda: self.new_session_dialog(ws))
        add("Edit workspace…", lambda: self.edit_workspace_dialog(ws))
        menu.append(Gtk.SeparatorMenuItem())
        add("Move up", lambda: self.move_workspace(ws, -1), idx > 0)
        add("Move down", lambda: self.move_workspace(ws, 1), idx < len(self.workspaces) - 1)
        menu.append(Gtk.SeparatorMenuItem())
        add("Close workspace", lambda: self.close_workspace(ws))
        menu.show_all()
        return menu

    # ---- Showing sessions ------------------------------------------------

    def show_session(self, session, focus=True):
        if not session.spawned:
            self.spawn(session, "auto")
        self.current_id = session.id
        self.shown_ws_id = None
        self.selected_ws_id = self.workspace_of(session).id
        self.stack.set_visible_child_name(session.id)
        if session.state == "done":
            session.seen = True
        self.app.withdraw_notification("ctm-" + session.id)
        self.select_row(session.id)
        self.update_session_row(session)
        self.update_title()
        self.update_status()
        if focus and session.terminal:
            GLib.idle_add(session.terminal.grab_focus)
        self.schedule_save()

    def show_workspace(self, ws, focus=True):
        """Show the workspace's own shell, starting it on first show."""
        if not ws.terminal:
            self.spawn_workspace_terminal(ws)
        self.current_id = None
        self.shown_ws_id = self.selected_ws_id = ws.id
        self.stack.set_visible_child_name(ws.page)
        self.select_row(ws.id)
        self.update_title()
        self.update_status()
        if focus:
            GLib.idle_add(ws.terminal.grab_focus)
        self.schedule_save()

    def ordered_sessions(self):
        return [s for ws in self.workspaces for s in ws.sessions]

    def cycle_session(self, step):
        order = self.ordered_sessions()
        if not order:
            return
        cur = self.current_session()
        if cur in order:
            idx = order.index(cur)
        elif self.shown_ws_id:
            # Between the workspace's sessions and those of the workspaces before it.
            before = 0
            for ws in self.workspaces:
                if ws.id == self.shown_ws_id:
                    break
                before += len(ws.sessions)
            idx = before - 1 if step > 0 else before
        else:
            idx = -step
        self.show_session(order[(idx + step) % len(order)], focus=True)

    def jump_to_attention(self):
        order = self.ordered_sessions()
        cur = self.current_session()
        start = order.index(cur) + 1 if cur in order else 0
        rotated = order[start:] + order[:start]
        for wanted in ("blocked", "done"):
            for s in rotated:
                if s is not cur and s.state == wanted and (wanted == "blocked" or not s.seen):
                    self.show_session(s, focus=True)
                    return

    def update_title(self):
        count = sum(1 for s in self.sessions.values() if s.needs_attention)
        cur = self.current_session()
        ws = self.workspace_by_id(self.shown_ws_id) if self.shown_ws_id else None
        title = f"{cur.display_name} — {APP_SHORT}" if cur else \
            f"{ws.name} — {APP_SHORT}" if ws else APP_NAME
        if count:
            title = f"({count}) {title}"
        self.set_title(title)
        self.attention_button.set_sensitive(count > 0)
        has_cur = cur is not None
        self.restart_button.set_sensitive(has_cur)
        self.close_button.set_sensitive(has_cur)

    @staticmethod
    def model_and_effort(session):
        """The hook records model (SessionStart, PostModelSwitch) and effort (tool use,
        Stop). The last reply in the transcript covers what it misses: a resumed
        session, or /model without the PostModelSwitch hook. The newer one wins."""
        record = session.record
        model, effort = record.get("model") or "", record.get("effort") or ""
        t_model, t_effort, t_when = transcript_model(transcript_path(record))
        if t_model and (not model or t_when > float(record.get("model_ts") or 0)):
            model = t_model
        return model, effort or t_effort

    def model_label(self, session, separator):
        """e.g. "Opus 5.5 · high effort", or "" if the model is not known yet."""
        model, effort = self.model_and_effort(session)
        if not model:
            return ""
        return model_display_name(model) + (f"{separator}{effort} effort" if effort else "")

    def update_status(self):
        cur = self.current_session()
        ws = self.workspace_by_id(self.shown_ws_id) if self.shown_ws_id else None
        if not cur and ws and ws.remote:
            self.status.set_text("   ·   ".join(filter(None, [
                f"{ws.remote['host']}:{ws.remote['path']}", ws.remote.get("platform"),
                "remote shell" if ws.alive else "disconnected"])))
            return
        if not cur and ws:
            self.status.set_text("   ·   ".join(
                [ws.cwd.replace(os.path.expanduser("~"), "~", 1),
                 "workspace shell" if ws.alive else "workspace shell exited"]))
            return
        if not cur:
            self.status.set_text("")
            return
        parts = [cur.current_dir.replace(os.path.expanduser("~"), "~", 1)]
        ws = self.workspace_of(cur)
        if ws and ws.remote:
            rel = os.path.relpath(cur.current_dir, remote_root(ws))
            where = ws.remote["path"] + ("" if rel == "." or rel.startswith("..") else "/" + rel)
            parts.append(f"⇄ {ws.remote['host']}:{where}")
        worktree = cur.worktree
        if worktree:
            parts.append(f"worktree {os.path.basename(worktree[0])} (branch {worktree[1]})")
        parts.append("waiting for " + cur.waiting_text if cur.state == "waiting"
                     else STATE_TEXT.get(cur.state, cur.state))
        label = self.model_label(cur, " · ")
        if label:
            parts.append(label)
        if cur.conversation_id:
            parts.append("conversation " + cur.conversation_id[:8])
        self.status.set_text("   ·   ".join(parts))

    # ---- Structural operations -------------------------------------------

    def target_workspace(self):
        cur = self.current_session()
        _m, it = self.tree.get_selection().get_selected()
        if it:
            if self.store[it][0] == "ws":
                return self.workspace_by_id(self.store[it][1])
            return self.workspace_of(self.sessions[self.store[it][1]])
        if cur:
            return self.workspace_of(cur)
        return self.workspaces[0] if self.workspaces else None

    def add_session(self, ws, name, cwd, mode, auto_name=True, worktree=None):
        session = Session(uuid.uuid4().hex, name, cwd, auto_name)
        ws.sessions.append(session)
        ws.expanded = True
        self.sessions[session.id] = session
        self.spawn(session, mode, worktree)
        self.current_id = session.id
        self.rebuild_tree()
        self.show_session(session, focus=True)
        self.save_layout()

    def close_session(self, session):
        if not session:
            return
        if self.config.get("confirm_close") and session.alive:
            if not confirm(self, f"Close session “{session.display_name}”?",
                           "The process is stopped. The conversation stays in Claude Code's "
                           "history and can be resumed later with claude --resume.",
                           "_Close"):
                return
        ws = self.workspace_of(session)
        order = self.ordered_sessions()
        idx = order.index(session)
        self.destroy_terminal(session)
        ws.sessions.remove(session)
        del self.sessions[session.id]
        self.app.withdraw_notification("ctm-" + session.id)
        try:
            os.unlink(os.path.join(PANE_DIR, session.id + ".json"))
        except OSError:
            pass
        if self.current_id == session.id:
            self.current_id = None
            rest = [s for s in order if s is not session]
            if rest:
                nxt = rest[min(idx, len(rest) - 1)]
                self.current_id = nxt.id
            self.selected_ws_id = ws.id
        self.rebuild_tree()
        if self.current_id:
            self.show_session(self.sessions[self.current_id], focus=True)
        elif not self.shown_ws_id:
            self.show_workspace(ws, focus=True)
        self.update_title()
        self.update_status()
        self.update_spinner()
        self.save_layout()

    def close_workspace(self, ws):
        if ws.sessions:
            if not confirm(self, f"Close workspace “{ws.name}” and its {len(ws.sessions)} session(s)?",
                           "Running sessions are stopped. Conversations stay in Claude Code's history.",
                           "_Close"):
                return
            saved = self.config.get("confirm_close")
            self.config["confirm_close"] = False
            for s in list(ws.sessions):
                self.close_session(s)
            self.config["confirm_close"] = saved
        idx = self.workspaces.index(ws)
        self.destroy_workspace_terminal(ws)
        self.workspaces.remove(ws)
        if not self.workspaces:
            self.workspaces.append(Workspace(uuid.uuid4().hex, "Default", os.path.expanduser("~")))
        if self.selected_ws_id == ws.id:
            self.selected_ws_id = None
        self.rebuild_tree()
        if self.shown_ws_id == ws.id:
            self.shown_ws_id = None
            self.show_workspace(self.workspaces[min(idx, len(self.workspaces) - 1)], focus=True)
        self.save_layout()

    def move_session(self, s, step):
        ws = self.workspace_of(s)
        i = ws.sessions.index(s)
        j = i + step
        if 0 <= j < len(ws.sessions):
            ws.sessions[i], ws.sessions[j] = ws.sessions[j], ws.sessions[i]
            self.rebuild_tree()
            self.save_layout()

    def move_session_to(self, s, target):
        self.workspace_of(s).sessions.remove(s)
        target.sessions.append(s)
        target.expanded = True
        self.rebuild_tree()
        self.save_layout()

    def move_workspace(self, ws, step):
        i = self.workspaces.index(ws)
        j = i + step
        if 0 <= j < len(self.workspaces):
            self.workspaces[i], self.workspaces[j] = self.workspaces[j], self.workspaces[i]
            self.rebuild_tree()
            self.save_layout()

    # ---- Dialogs ---------------------------------------------------------

    def workspace_dialog(self, title, ok_label, ws=None):
        """Ask for a workspace's name, folder and remote system; returns
        (name, folder, remote or None), or None if cancelled."""
        dlg, grid = form_dialog(self, title, ok_label)
        dlg.set_default_size(480, -1)
        name = Gtk.Entry(text=ws.name if ws else "", activates_default=True)
        folder = folder_button(ws.cwd if ws else os.path.expanduser("~"))
        grid_row(grid, 0, "_Name", name)
        grid_row(grid, 1, "Default _folder", folder)

        remote = (ws.remote if ws else None) or {}
        host = Gtk.Entry(text=remote.get("host", ""), activates_default=True)
        host.set_placeholder_text("none: build and run here")
        host.set_tooltip_text("An ssh host (as in ~/.ssh/config) with a checkout of the same "
                              "repository. Sessions edit the tree here and build, test and run "
                              "there with rx, which copies changed files over first.")
        path = Gtk.Entry(text=remote.get("path", ""), activates_default=True)
        path.set_placeholder_text("/home/you/project")
        path.set_tooltip_text("The checkout on the remote system. If it is missing, the "
                              "workspace shell offers to clone the repository there.")
        setup = Gtk.Entry(text=remote.get("setup") or "", activates_default=True)
        setup.set_placeholder_text("default: source ~/.profile")
        setup.set_tooltip_text("A shell line run on the remote before each command, to set up "
                               "PATH and compilers. Empty sources ~/.profile; : runs nothing.")
        sub = Gtk.Grid(column_spacing=12, row_spacing=8, margin_top=8)
        grid_row(sub, 0, "_Host", host)
        grid_row(sub, 1, "Remote f_older", path)
        grid_row(sub, 2, "_Setup", setup)
        expander = Gtk.Expander(label="_Remote system", use_underline=True,
                                expanded=bool(remote))
        expander.add(sub)
        grid.attach(expander, 0, 2, 2, 1)

        def update(*_):
            on = bool(host.get_text().strip())
            path.set_sensitive(on)
            setup.set_sensitive(on)
        host.connect("changed", update)
        update()
        dlg.show_all()
        result = None
        while dlg.run() == Gtk.ResponseType.OK:
            cwd = folder.get_filename() or (ws.cwd if ws else os.path.expanduser("~"))
            new_remote = None
            h = host.get_text().strip()
            if h:
                where = path.get_text().strip().rstrip("/")
                problem = None
                if any(c.isspace() for c in h) or ":" in h:
                    problem = "The host is an ssh host name: no spaces or colons."
                elif not where.startswith("/"):
                    problem = "The remote folder must be an absolute path."
                elif git_repo_root(cwd) is None:
                    problem = ("The default folder must be in a git working tree: that tree "
                               "is what gets mirrored to the remote system.")
                if problem:
                    message_dialog(dlg, Gtk.MessageType.ERROR, "Remote system", problem)
                    continue
                new_remote = {"host": h, "path": where, "setup": setup.get_text().strip() or None,
                              "platform": remote.get("platform") if remote.get("host") == h
                              else None}
            result = (name.get_text().strip(), cwd, new_remote)
            break
        dlg.destroy()
        return result

    def new_workspace_dialog(self):
        result = self.workspace_dialog("New workspace", "_Create")
        if result:
            name, cwd, remote = result
            ws = Workspace(uuid.uuid4().hex, name or "Workspace", cwd, remote=remote)
            self.workspaces.append(ws)
            self.rebuild_tree()
            self.show_workspace(ws, focus=True)
            self.save_layout()

    def edit_workspace_dialog(self, ws):
        result = self.workspace_dialog("Edit workspace", "_Save", ws)
        if not result:
            return
        name, cwd, remote = result
        key = lambda r: r and (r["host"], r["path"], r.get("setup"))
        reconnect = key(remote) != key(ws.remote)
        ws.name = name or ws.name
        ws.cwd = cwd
        ws.remote = remote
        # Its shell runs on the old system: start the right one.
        if reconnect and ws.terminal:
            self.destroy_workspace_terminal(ws)
            if ws.id == self.shown_ws_id:
                self.show_workspace(ws, focus=True)
        self.rebuild_tree()
        self.save_layout()

    def new_session_dialog(self, ws=None):
        ws = ws or self.target_workspace()
        if not ws:
            return
        cur = self.current_session()
        start_dir = cur.work_dir if cur and self.workspace_of(cur) is ws else ws.cwd
        dlg, grid = form_dialog(self, f"New session in {ws.name}", "_Start")
        folder = folder_button(start_dir)
        name = Gtk.Entry(activates_default=True)
        name.set_placeholder_text("Claude's title for the conversation")
        name.set_tooltip_text("Leave empty to name the session after the title Claude gives it. "
                              "A name you type here is kept.")
        start = Gtk.ComboBoxText()
        start.append("fresh", "New conversation")
        start.append("pick", "Pick a past conversation")
        start.append("shell", "Shell only")
        start.set_active_id("fresh")
        # claude --worktree makes <repo>/.claude/worktrees/<name> on branch worktree-<name>.
        use_worktree = Gtk.CheckButton(label="In a new git _worktree", use_underline=True)
        use_worktree.set_tooltip_text(
            "Start Claude with --worktree: an isolated checkout under .claude/worktrees/ "
            "in the repository, on a new branch worktree-<name>. Claude asks whether to "
            "keep or remove it when the session ends.")
        worktree_name = Gtk.Entry(activates_default=True, hexpand=True)
        worktree_name.set_placeholder_text("name (optional)")
        worktree_name.set_tooltip_text("Leave empty to let Claude pick a name. "
                                       "#1234 or a pull request URL checks out that pull request.")
        worktree_box = Gtk.Box(spacing=8)
        worktree_box.pack_start(use_worktree, False, False, 0)
        worktree_box.pack_start(worktree_name, True, True, 0)

        if ws.remote:
            use_worktree.set_tooltip_text("Not in a remote workspace: its tree is mirrored "
                                          "to one remote checkout.")

        def update_worktree(*_):
            possible = start.get_active_id() == "fresh" and not ws.remote and \
                git_repo_root(folder.get_filename() or start_dir) is not None
            use_worktree.set_sensitive(possible)
            worktree_name.set_sensitive(possible and use_worktree.get_active())
        folder.connect("selection-changed", update_worktree)
        start.connect("changed", update_worktree)
        use_worktree.connect("toggled", update_worktree)
        update_worktree()
        grid_row(grid, 0, "_Folder", folder)
        grid_row(grid, 1, "_Name", name)
        grid_row(grid, 2, "_Start with", start)
        grid.attach(worktree_box, 1, 3, 1, 1)
        dlg.show_all()
        name.grab_focus()
        if dlg.run() == Gtk.ResponseType.OK:
            path = folder.get_filename() or start_dir
            typed = name.get_text().strip()
            worktree = worktree_name.get_text().strip() \
                if use_worktree.get_sensitive() and use_worktree.get_active() else None
            self.add_session(ws, typed, path, start.get_active_id(), auto_name=not typed,
                             worktree=worktree)
        dlg.destroy()

    def rename_dialog(self, session):
        if not session:
            return
        dlg, grid = form_dialog(self, "Rename session", "_Rename")
        name = Gtk.Entry(text=session.name, activates_default=True)
        follow = Gtk.CheckButton(label="Use the title Claude gives this session")
        # Typing a name means keeping it; tick the box to follow Claude's title again.
        follow.set_active(session.auto_name)
        name.connect("changed", lambda *_: follow.set_active(False))
        grid_row(grid, 0, "_Name", name)
        grid.attach(follow, 1, 1, 1, 1)
        dlg.show_all()
        if dlg.run() == Gtk.ResponseType.OK and (name.get_text().strip() or follow.get_active()):
            session.auto_name = follow.get_active()
            session.name = name.get_text().strip()
            if session.auto_name and session.terminal:
                self.on_terminal_title(session.terminal, session)
            self.update_session_row(session)
            self.update_title()
            self.save_layout()
        dlg.destroy()

    def settings_dialog(self):
        dlg, grid = form_dialog(self, "Settings", "_Save")
        c = self.config
        command = Gtk.Entry(text=c.get("claude_command", "claude"))
        command.set_tooltip_text("Command or full path. Found in PATH or ~/.local/bin if not absolute.")
        args = Gtk.Entry(text=c.get("claude_args", ""))
        args.set_placeholder_text("e.g. --model opus")
        args.set_tooltip_text("Added to every claude start, including resumes.")
        font = Gtk.FontButton(font=c.get("font", "Monospace 11"))
        font.set_filter_func(lambda family, _face: family.is_monospace())
        scrollback = Gtk.SpinButton.new_with_range(1000, 1000000, 1000)
        scrollback.set_value(int(c.get("scrollback", 10000)))
        scheme = Gtk.ComboBoxText()
        scheme.append("system", "Follow system theme")
        scheme.append("dark", "Dark")
        scheme.append("light", "Light")
        if gnome_terminal_available() or c.get("color_scheme") == "gnome-terminal":
            scheme.append("gnome-terminal", "Same as GNOME Terminal")
        if not scheme.set_active_id(c.get("color_scheme", "system")):
            scheme.set_active_id("system")
        restore = Gtk.ComboBoxText()
        restore.append("all", "Start all sessions when ctm starts")
        restore.append("lazy", "Start each session when first opened")
        restore.set_active_id(c.get("restore", "all"))
        shift_enter = Gtk.CheckButton(label="Shift+Enter inserts a new line in Claude's prompt")
        shift_enter.set_active(bool(c.get("shift_enter_newline", True)))
        notify = Gtk.CheckButton(label="Desktop notifications when a session finishes or needs input")
        notify.set_active(bool(c.get("notify", True)))
        confirm_close = Gtk.CheckButton(label="Confirm before closing a running session")
        confirm_close.set_active(bool(c.get("confirm_close", True)))
        autostart = Gtk.CheckButton(label="Start ctm when I log in (sessions resume automatically)")
        autostart.set_active(autostart_enabled())

        grid_row(grid, 0, "Claude _command", command)
        grid_row(grid, 1, "Extra _arguments", args)
        grid_row(grid, 2, "_Font", font)
        grid_row(grid, 3, "_Scrollback lines", scrollback)
        grid_row(grid, 4, "C_olors", scheme)
        grid_row(grid, 5, "On _startup", restore)
        grid.attach(shift_enter, 1, 6, 1, 1)
        grid.attach(notify, 1, 7, 1, 1)
        grid.attach(confirm_close, 1, 8, 1, 1)
        grid.attach(autostart, 1, 9, 1, 1)

        hooks_box = Gtk.Box(spacing=8)
        hooks_label = Gtk.Label(xalign=0.0)
        install = Gtk.Button(label="Install")
        remove = Gtk.Button(label="Remove")

        def refresh_hooks():
            status = hooks_status()
            hooks_label.set_text({"ok": "Installed", "missing": "Not installed",
                                  "outdated": "Installed, but outdated or pointing to an old location"}[status])
            install.set_label("Reinstall" if status == "ok" else "Install")
            remove.set_sensitive(status != "missing")

        def do_install(*_):
            ok, msg = install_hooks()
            message_dialog(dlg, Gtk.MessageType.INFO if ok else Gtk.MessageType.ERROR, msg)
            refresh_hooks()
            self.check_hooks()

        def do_remove(*_):
            ok, msg = uninstall_hooks()
            message_dialog(dlg, Gtk.MessageType.INFO if ok else Gtk.MessageType.ERROR, msg)
            refresh_hooks()
            self.check_hooks()

        install.connect("clicked", do_install)
        remove.connect("clicked", do_remove)
        hooks_box.pack_start(hooks_label, True, True, 0)
        hooks_box.pack_start(install, False, False, 0)
        hooks_box.pack_start(remove, False, False, 0)
        refresh_hooks()
        grid_row(grid, 10, "Claude Code _hooks", hooks_box)
        hint = Gtk.Label(xalign=0.0)
        hint.set_markup(f"<small>Layout: {GLib.markup_escape_text(LAYOUT_FILE)}</small>")
        hint.get_style_context().add_class("dim-label")
        grid.attach(hint, 0, 11, 2, 1)

        dlg.show_all()
        if dlg.run() == Gtk.ResponseType.OK:
            c["claude_command"] = command.get_text().strip() or "claude"
            c["claude_args"] = args.get_text().strip()
            c["font"] = font.get_font()
            c["scrollback"] = int(scrollback.get_value())
            c["color_scheme"] = scheme.get_active_id()
            c["restore"] = restore.get_active_id()
            c["shift_enter_newline"] = shift_enter.get_active()
            c["notify"] = notify.get_active()
            c["confirm_close"] = confirm_close.get_active()
            try:
                set_autostart(autostart.get_active())
            except OSError as e:
                message_dialog(self, Gtk.MessageType.ERROR, "Could not change autostart", str(e))
            self.save_config()
            self.apply_config_to_terminals()
        dlg.destroy()

    # ---- Window events ---------------------------------------------------

    def on_key_press(self, _widget, event):
        state = event.state & Gtk.accelerator_get_default_mod_mask()
        ctrl = Gdk.ModifierType.CONTROL_MASK
        shift = Gdk.ModifierType.SHIFT_MASK
        key = Gdk.keyval_to_lower(event.keyval)
        cur = self.current_session()
        term = self.visible_terminal()
        term_focused = term is not None and term.has_focus()

        if state == ctrl | shift:
            if key == Gdk.KEY_c and term_focused:
                term.copy_clipboard_format(Vte.Format.TEXT)
                return True
            if key == Gdk.KEY_v and term_focused:
                term.paste_clipboard()
                return True
            actions = {
                Gdk.KEY_t: self.new_session_dialog,
                Gdk.KEY_n: self.new_workspace_dialog,
                Gdk.KEY_w: lambda: self.close_session(cur),
                Gdk.KEY_j: self.jump_to_attention,
                Gdk.KEY_r: lambda: self.restart_current("resume"),
            }
            if key in actions:
                actions[key]()
                return True
        if state == ctrl:
            if key == Gdk.KEY_Page_Down:
                self.cycle_session(1)
                return True
            if key == Gdk.KEY_Page_Up:
                self.cycle_session(-1)
                return True
            if key == Gdk.KEY_comma:
                self.settings_dialog()
                return True
            if key in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
                self.set_font_scale(self.config["font_scale"] + 0.1)
                return True
            if key in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
                self.set_font_scale(self.config["font_scale"] - 0.1)
                return True
            if key in (Gdk.KEY_0, Gdk.KEY_KP_0):
                self.set_font_scale(1.0)
                return True
        if state == ctrl | shift and key in (Gdk.KEY_plus, Gdk.KEY_equal):
            self.set_font_scale(self.config["font_scale"] + 0.1)
            return True
        if state == 0 and key == Gdk.KEY_F2 and cur:
            self.rename_dialog(cur)
            return True
        if state == 0 and key == Gdk.KEY_F9:
            self.sidebar_button.set_active(not self.sidebar_button.get_active())
            return True
        if term_focused and key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not cur:
            ws = self.workspace_by_id(self.shown_ws_id)
            if ws and not ws.alive:
                self.spawn_workspace_terminal(ws)
                self.show_workspace(ws)
                return True
        if term_focused and cur and key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if not cur.alive:
                self.restart(cur, "auto")
                return True
            if state == shift and self.config.get("shift_enter_newline", True) \
                    and cur.state not in ("shell", "closed"):
                term.feed_child(b"\x1b\r")
                return True
        return False

    def on_sidebar_toggled(self, button):
        visible = button.get_active()
        # no_show_all keeps a hidden sidebar hidden through the window's show_all(),
        # which then also skips the tree inside it: show_all() when it comes back.
        self.sidebar.set_no_show_all(not visible)
        if visible:
            self.sidebar.show_all()
        else:
            self.sidebar.hide()
        self.schedule_save()

    def on_delete(self, *_):
        self.save_layout(quitting=True)
        return False

    def on_destroy(self, *_):
        self._destroyed = True

    def on_configure(self, *_):
        if not self._maximized:
            self._saved_geometry = self.get_size()
        self.schedule_save()
        return False

    def on_window_state(self, _w, event):
        self._maximized = bool(event.new_window_state & Gdk.WindowState.MAXIMIZED)
        self.schedule_save()
        return False

    def on_focus_in(self, *_):
        self.set_urgency_hint(False)
        cur = self.current_session()
        if cur and cur.state == "done" and not cur.seen:
            cur.seen = True
            self.update_session_row(cur)
            self.update_title()
        return False


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.window = None

    def do_startup(self):
        Gtk.Application.do_startup(self)
        GLib.set_application_name(APP_NAME)
        action = Gio.SimpleAction.new("focus-session", GLib.VariantType.new("s"))
        action.connect("activate", self.on_focus_session)
        self.add_action(action)
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, signum, self.on_signal)

    def do_activate(self):
        if not self.window:
            self.window = MainWindow(self)
            self.window.show_all()
            self.window.check_hooks()
        self.window.present()

    def do_shutdown(self):
        if self.window:
            self.window.save_layout(quitting=True)
        Gtk.Application.do_shutdown(self)

    def on_focus_session(self, _action, param):
        if self.window:
            session = self.window.sessions.get(param.get_string())
            if session:
                self.window.show_session(session, focus=True)
            self.window.present()

    def on_signal(self):
        if self.window:
            self.window.save_layout(quitting=True)
        self.quit()
        return GLib.SOURCE_REMOVE


def main():
    args = sys.argv[1:]
    if "--install-hooks" in args:
        ok, msg = install_hooks(extended="--basic" not in args)
        print(msg)
        return 0 if ok else 1
    if "--uninstall-hooks" in args:
        ok, msg = uninstall_hooks()
        print(msg)
        return 0 if ok else 1
    if "--desktop-entry" in args:
        print(desktop_entry(), end="")
        return 0
    if "-h" in args or "--help" in args:
        print(__doc__.strip())
        return 0
    return App().run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())
