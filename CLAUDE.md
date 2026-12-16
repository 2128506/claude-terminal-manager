# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

ctm (Claude Terminal Manager) is a GTK3 + VTE terminal manager for Claude Code sessions on Linux, written in Python with no third-party dependencies beyond the system `python3-gi`, `gir1.2-gtk-3.0` and `gir1.2-vte-2.91` packages. There is no build step, no test suite and no package metadata. README.md documents the user-facing behaviour (keys, settings, resume rules) and should be kept in sync with changes to it.

## Files

- `ctm.py`: the whole app (hook installer, model, GTK window, CLI flags). Sections are separated by `# ----` banner comments.
- `ctm-hook.py`: the Claude Code hook. Stdlib only, runs in a separate process for every hook event.
- `ctm-rx.py`: `rx`, which syncs a local git tree to a checkout on a remote UNIX system over ssh and runs commands there, for remote workspaces. Stdlib only; ctm links it as `rx` in `$XDG_RUNTIME_DIR/ctm/bin` (`rx_bin_dir()`), which goes on the PATH of sessions in remote workspaces. Design and status in `docs/remote-workspaces.md`.
- `icons/io.github._2128506.ClaudeTerminalManager.svg`: the app icon (see Desktop integration).
- `install.sh`: copies both scripts and the icon to `~/.local/share/ctm`, links `~/.local/bin/ctm`, writes the desktop entry, and runs `ctm.py --install-hooks`. `--uninstall` reverses it. Both also remove the menu entry, autostart entry and icon of earlier app ids.

## Repository

- Private GitHub repository `2128506/claude-terminal-manager`, default branch `main`; MIT license (`LICENSE`).
- The README opens with a notice that ctm is not affiliated with, endorsed by or sponsored by Anthropic, and that Claude and Claude Code are Anthropic's trademarks. Keep it there; the name uses "Claude", so the notice matters if the repository is ever made public.

## Desktop integration

- `APP_ID` is `io.github._2128506.ClaudeTerminalManager`: the reverse DNS of the GitHub owner, with `_` because a part of an application id may not start with a digit (check with `Gio.Application.id_is_valid()`). It is the GApplication id that makes ctm single-instance, and it names the desktop entry, the autostart entry and the icon file. To change it, set it in both `ctm.py` and `install.sh`, rename the icon, and add the old id to `OLD_APP_IDS` in `install.sh` so installs clean up the old files. A ctm still running under an old id does not see a new one, so two copies could open the same sessions: quit ctm before installing.
- `GLib.set_prgname("ctm")` runs before Gtk is imported, because importing Gtk opens the display and fixes the window's `WM_CLASS` from the program name. Set later, the class becomes `Ctm.py` and no longer matches `StartupWMClass=ctm` in the desktop entry, so the taskbar can't tie the window to its launcher and icon.
- The icon is a white `>_` prompt with four-pointed sparkles on a violet-to-blue rounded tile. It is an original design: keep it clear of Claude's and Anthropic's branding (no orange, no radiating burst like Claude's logo). The window loads it from the folder next to `ctm.py` (falling back to `utilities-terminal` if missing), and the desktop entry points at it by absolute path, so it needs no icon theme install. Check changes at panel sizes with `inkscape <svg> -w 24 -h 24 -o out.png` (also 32, 48, 128). When only the file's contents change, Cinnamon may keep showing a cached copy until it is restarted (Alt+F2, `r`).

## Commands

```sh
python3 ctm.py                       # run from the source tree
python3 -m py_compile ctm.py ctm-hook.py   # quick syntax check
python3 ctm.py --install-hooks [--basic]  # (re)write ctm's hooks in ~/.claude/settings.json
python3 ctm.py --uninstall-hooks
python3 ctm.py --desktop-entry       # print the .desktop file
./install.sh                         # install/update the installed copy
```

Exercise the hook without Claude Code, isolated from real state:

```sh
echo '{"hook_event_name":"Stop","session_id":"abc","cwd":"/tmp"}' \
  | CTM_PANE=test XDG_STATE_HOME=/tmp/ctm-test python3 ctm-hook.py
cat /tmp/ctm-test/ctm/panes/test.json
```

Exercise `rx` without a remote host: point `CTM_RX_SSH` at a fake `ssh` script that skips options (exiting 0 for `-O` and `-N`), drops the host and runs the rest with `sh -c "$*"`, and use a second clone as the remote, e.g. `CTM_RX_SSH=/path/fake-ssh CTM_REMOTE=box:/tmp/remote-clone CTM_REMOTE_SETUP= ./ctm-rx.py --status` from inside the local clone. It reads the local tree only through git, so pointing it at a real checkout is safe.

Things to know when running a dev copy:
- The app is single-instance by its GApplication id (`APP_ID`) on the D-Bus session bus. If the installed ctm is running, `python3 ctm.py` only raises that window and exits. To run the dev copy beside it, give it its own bus: `dbus-run-session -- env GTK_USE_PORTAL=0 GIO_USE_VFS=local python3 ctm.py` (without those two variables GTK spends many seconds starting portal services on the new bus).
- The hook command written to settings.json embeds the absolute path of the `ctm-hook.py` next to the running `ctm.py`. Running `--install-hooks` from the source tree repoints the user's real hooks at the source tree; `hooks_status()` reports "outdated" (and the app shows an infobar) when the path doesn't match the running copy.
- All paths honour `XDG_STATE_HOME`, `XDG_CONFIG_HOME` and `CLAUDE_CONFIG_DIR`; set them to scratch locations to avoid touching the user's real layout, config and `settings.json`. A scratch `XDG_CONFIG_HOME` also hides the dconf database, so the "Same as GNOME Terminal" colors fall back to defaults; symlink `~/.config/dconf` into it to test those.
- To test without spending Claude usage, point `claude_command` in the scratch config at a fake script named `claude` (the name matters, see session names below) that prints terminal titles with `printf '\033]0;%s\007'`. A session whose pane record has `state: ended`, `end_reason: prompt_input_exit` restores as a plain shell.
- Driving the window with xdotool: `xdotool key --window` sends synthetic events that GTK ignores, so activate the window and send plain `xdotool key`; `xdotool windowclose` destroys the window without a delete event, so close with `wmctrl -i -c <id>` to exercise the real close path. `import -window <id>` takes screenshots.
- Edits to the source tree don't affect the installed copy until `./install.sh` is rerun.

## Architecture

The app and Claude Code communicate only through files:

1. `MainWindow.spawn()` starts each session's VTE terminal with `CTM_PANE=<session id>` (and `CTM_SESSION_NAME`) in its environment. The child is `/bin/sh -c "<claude argv>\nexec $SHELL"`, so the user gets a shell back in the same terminal when Claude exits. `build_argv()` resolves mode `auto` into `resume` / `fresh` / `shell` (see the table in README.md); `pick` runs `claude --resume` with no id.
2. `ctm-hook.py` is registered for every event in `CORE_EVENTS` (+ `EXTENDED_EVENTS` unless `--basic`). It exits immediately unless `CTM_PANE` is set, ignores subagent events (`agent_id` present), maps the event to a state (`idle`, `working`, `waiting`, `blocked`, `done`, `ended`; a turn that would end `done` or `idle` while `background_tasks` (in `Stop`, and `SubagentStop`) lists running subagents is `waiting`, with those agents in `background`; background shells don't count, since one may run for good; `SubagentStop` is the one `agent_id` event it handles, updating that list and dropping to `idle` when it empties, until the task notification's `UserPromptSubmit` makes it `working`; a manual compaction is `working` from `PreCompact` to `PostCompact`, an automatic one leaves the state alone since an idle compaction is followed by no turn, and the `SessionStart` with `source: compact` keeps the state) and atomically writes `$XDG_STATE_HOME/ctm/panes/<pane>.json` (conversation id, transcript path, cwd where the conversation started, `current_cwd` from every event, state, message, end reason, timestamp, plus `model`/`model_ts` from `SessionStart.model` and `PostModelSwitch.to_model`, and `effort` from the `effort.level` that tool events and `Stop` carry). It must never print or exit non-zero: the hook command also ends in `|| true` so a missing script can't return exit code 2 (which Claude Code treats as "block").
3. ctm watches the panes directory with a `Gio.FileMonitor` (ignoring dot-prefixed temp files), debounces, and calls `on_session_record()`, which updates sidebar dots, title, notifications and urgency hints.

Because the conversation id is recorded continuously by the hook rather than at app exit, resume works after crashes and reboots.

Key model details in `ctm.py`:
- `Session.state` is derived, not stored: `suspended` (never spawned), `closed` (process exited), `starting`/`shell` (no hook record newer than `spawn_ts`, so a stale record from a previous run is ignored), else the hook state (`ended` shows as `shell`).
- `user_ended()` decides whether a `SessionEnd` was the user's choice (`/exit`, Ctrl+D, `/logout`) and so should reopen as a plain shell. `SessionEnd` events within a window around the previous quit (`quit_ts` in layout.json) are treated as caused by ctm closing, not the user.
- Layout (workspaces, sessions, window geometry, `quit_ts`) is `$XDG_STATE_HOME/ctm/layout.json`; settings are `$XDG_CONFIG_HOME/ctm/config.json` (defaults in `DEFAULT_CONFIG`). Both are written with `write_json_atomic`, layout saves are debounced via `schedule_save()`. Pane files of deleted sessions are cleaned up after 30 days.
- Hook install/uninstall edits `settings.json` in place: it identifies ctm's handlers by `ctm-hook.py` in the command string, strips only those, keeps all other hooks, and makes a timestamped `.ctm-backup-*` copy before writing, then deletes older ctm backups so only the newest remains. `EXTENDED_EVENTS` (`Interrupt`, `StopFailure`, `PostModelSwitch`, `PreCompact`, `PostCompact`) are the ones `--basic` leaves out for older Claude Code versions; `hooks_status()` checks only `CORE_EVENTS`.

Model and effort (sidebar second line and status bar, both via `model_label()`):
- `model_and_effort()` prefers the hook's values but falls back to `transcript_model()`, which reads the tail of the session's transcript JSONL: assistant entries carry `message.model`, a top-level `effort` and a `timestamp`. That format is Claude Code's undocumented internal one, so the fallback must fail soft. The model whose timestamp is newer wins: the transcript covers resumed sessions (`SessionStart` may omit `model`) and `/model` without the `PostModelSwitch` hook. Results are cached by file size and mtime.

Worktrees:
- `Session.work_dir` (the record's `cwd`, from `SessionStart`) is where ctm spawns and resumes; `Session.current_dir` (the record's `current_cwd` while Claude is live, else `work_dir`) is what's shown, since EnterWorktree moves Claude mid-session without changing where its transcript lives. `git_worktree()` decides from the files alone (a `.git` file whose gitdir is under `.git/worktrees/`) whether a folder is in a linked worktree and reads its branch from the gitdir's `HEAD`, cached for a few seconds because the spinner redraws rows often. The New session dialog's worktree option passes a name (or `""` for Claude's own) through `add_session()` and `spawn()` to `build_argv()`, which adds `--worktree[=name]` to fresh starts only; it isn't stored, because once Claude reports the worktree as the conversation's `cwd`, resume reopens there. Don't register the `WorktreeCreate` hook to observe worktrees: a handler for it replaces git's worktree creation.

Session names:
- Sessions with `auto_name` (saved in layout.json, default true) are named after the terminal title Claude Code sets, via VTE's `window-title-changed`. `session_title_from_terminal()` strips the leading status glyph (✳, ✶, …) and ignores the generic "Claude Code" title.
- `claude_in_foreground()` keeps the shell's own title from renaming a session. ctm starts Claude under `/bin/sh -c`, which leads the foreground process group, so it scans every member of that group for `comm == "claude"` rather than checking only the leader.
- An empty name shows as `PLACEHOLDER_NAME` ("New session") through `Session.display_name`; use `display_name` wherever a name is shown. Spawning with mode `fresh` or `pick` clears a followed name. Renaming (F2) or typing a name in the New session dialog sets `auto_name` false.

Workspace shells:
- Each `Workspace` has its own terminal (a plain `$SHELL` in `ws.cwd`, with `CTM_PANE` set empty so the hook stays inert), shown by `show_workspace()` when its row is selected and started on first show. Its stack page is `ws.page` (`ws:<id>`). While one is showing, `shown_ws_id` is set and `current_id` is None, so the session actions (restart, close, F2) are disabled. `visible_terminal()` gives whichever terminal is showing, and `all_terminals()` covers both kinds for colors, font and config. layout.json's `current` holds the workspace id when a workspace shell was showing, so it is shown again at start.

Remote workspaces (design and status in `docs/remote-workspaces.md`):
- A `Workspace` with `remote` (`{"host", "path", "setup", "platform"}`) mirrors the git tree at its folder to a checkout on a UNIX system where Claude Code can't run; `rx` (`ctm-rx.py`) syncs and runs commands there. ctm loads `ctm-rx.py` as a module (`rx_module()`) to share its ssh options (`ssh_options()`, `MASTER_OPTIONS`, so the workspace shell and `rx` use one connection) and `platform_name()`.
- Sessions in it get `remote_env()` (`rx` on PATH, `CTM_REMOTE`, `CTM_REMOTE_LOCAL`, `CTM_REMOTE_SETUP`) and, whenever Claude starts, `--append-system-prompt` with `remote_prompt()`, which tells Claude to build and run there with `rx`. `remote_root()` is the local tree: the git top level of the workspace folder.
- Its workspace shell is `remote_shell_argv()`: ssh into the checkout, offering to clone it if missing. The remote reports `uname` through a terminal title starting with `UNAME_TITLE`, which `on_workspace_title()` turns into `remote["platform"]`.
- Test against remote hosts in a private X server (`Xvfb :99`, `DISPLAY=:99` for ctm and xdotool), not on the user's display: a new window takes focus, and keystrokes meant for other windows would run as commands on the remote.

Sidebar and colors:
- The tree store's columns are kind (`ws`/`s`), id, text markup, tooltip and status-dot markup. The dot has its own cell renderer (sessions only) so a row's second line aligns under the name. `rebuild_tree()` is for structural changes; `update_session_row()` refreshes one session and its workspace row, and the spinner tick rewrites only the dot column.
- `terminal_colors()` is the single source of terminal colors for every setting (system, dark, light, or GNOME Terminal's default profile read live through `Gio.Settings` on the relocatable `org.gnome.Terminal.Legacy.Profile` schema; profile changes re-apply via `apply_colors_everywhere()`). `apply_sidebar_colors()` derives the sidebar, its selection, the paned separator and the terminal padding from those colors into one `CssProvider` (`_colors_css`) that is attached to the tree, the paned and each terminal.
- Sidebar visibility goes through the toolbar toggle `sidebar_button` (F9 flips it). A hidden sidebar has `no_show_all` set, which also keeps the window's `show_all()` from showing the tree inside it, so showing it calls `show_all()` on it.
- `save_layout()` caches the sidebar position and visibility while the window is alive: the app's shutdown saves again after the window is destroyed, and by then the sidebar reports itself hidden.
