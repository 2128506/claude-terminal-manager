# ctm — Claude Terminal Manager

> ctm is an independent project. It is not affiliated with, endorsed by or sponsored by Anthropic. Claude and Claude Code are trademarks of Anthropic, PBC.

A small terminal manager for Claude Code on Linux (GTK3 + VTE, Python):

- **Workspaces and sessions** in a sidebar tree, one terminal per session. Workspaces show their folder below the name, sessions the model and effort level, and `⎇ <name>` while the session works in a git worktree.
- **Session status** from Claude Code hooks: a spinning blue dot while working, a still blue ◔ while Claude's turn is over but background agents it started are still running (it takes up their results when they report back; the sidebar shows how many, the tooltip what they do), an orange dot when Claude needs input or permission, a green, bold dot when it finished while you were elsewhere. Workspaces show counts. The window title shows how many sessions need you, and the taskbar entry flashes.
- **Resume after restart or reboot.** Each session reopens in its own conversation (`claude --resume <id>`) in its own folder. This works even after a crash, power loss or forced logout, because the hook records the conversation id while you work, not when the app quits.
- **Session names follow Claude.** A session takes the title Claude Code gives its terminal (the conversation's topic), and shows as *New session* until there is one. Rename it (F2) to keep your own name; the rename dialog can switch following back on. A name you type when creating a session is kept too.
- **Workspace shell.** Selecting a workspace in the sidebar shows its own plain terminal, opened in the workspace's folder, for git, builds and the like. It starts the first time you select the workspace; after `exit`, press Enter for a new one. It isn't tracked as a Claude session.
- **Worktrees.** A session working in a linked git worktree (started with `claude --worktree`, moved there with Claude's EnterWorktree, or simply opened in one) shows the worktree's name in the sidebar and its name and branch in the status bar and tooltip. ctm reads this from the folder Claude Code reports in each hook event, so it follows Claude in and out of a worktree mid-session. A resumed session reopens in the folder its conversation started in. To start a session in a new worktree, tick *In a new git worktree* in the New session dialog (offered for a new conversation in a git folder) and optionally give it a name; ctm runs `claude --worktree[=<name>]`, which creates `.claude/worktrees/<name>` on a branch `worktree-<name>`.
- **Remote systems.** A workspace can be tied to a checkout of the same repository on a UNIX system Claude Code can't run on (AIX, Solaris, FreeBSD, ...). Claude edits the local tree and builds, tests and debugs there with `rx`, which copies your changes over ssh first. See [Remote workspaces](#remote-workspaces).
- **Status bar** for the selected session: folder, worktree, model and effort level (e.g. `Opus 5.5 (high effort)`), and conversation id.
- **Native window frame** (Cinnamon/Muffin draws it), a toolbar below it, and a **Settings** button.

## Install (Linux Mint 22 / Ubuntu 24.04)

```sh
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-vte-2.91   # usually already present on Mint
./install.sh
```

This copies ctm to `~/.local/share/ctm`, adds `~/.local/bin/ctm` and a menu entry, and adds ctm's hooks to `~/.claude/settings.json`. Existing settings and hooks are kept, and a timestamped backup of the file is made first (only the latest one is kept).

Then, in **Settings**, turn on **Start ctm when I log in** if you want everything back automatically after a reboot.

Uninstall: `./install.sh --uninstall` (removes only ctm's hooks; your other hooks stay).

## How it works

Every session's terminal runs with `CTM_PANE=<id>` in its environment. The hook (`ctm-hook.py`) runs on Claude Code events, but only does anything when `CTM_PANE` is set, so Claude runs outside ctm are unaffected. It writes `~/.local/state/ctm/panes/<id>.json` with the conversation id, folder and state. ctm watches that folder. The layout (workspaces, session names, folders, window size) is in `~/.local/state/ctm/layout.json`.

When ctm starts, each session:

| Last known state | Starts as |
|---|---|
| Conversation recorded, transcript exists | `claude --resume <id>` |
| You ended Claude yourself (`/exit`, Ctrl+D, `/logout`) | your shell in that folder |
| Nothing recorded, or transcript gone | a new `claude` |

When Claude exits inside a session you get your shell back in the same terminal. Running `claude` there again is tracked like any other session. **Resume** in the toolbar (Ctrl+Shift+R) restarts the session in its conversation. The arrow next to it offers a new conversation, the `claude --resume` picker, or a plain shell.

## Remote workspaces

For platform-specific work on a system where Claude Code doesn't run, such as an AIX or Solaris build machine. The same repository is checked out on your Linux box and on the remote system. Claude works in the Linux tree and you commit there; the remote checkout becomes a build mirror that `rx` keeps in step, so there is no commit, push and pull for every change.

Set it up in **New workspace** or **Edit workspace** under **Remote system**:

- **Host**: an ssh host as in `~/.ssh/config`. Key authentication is easiest; a password works too (see below).
- **Remote folder**: the checkout on that system. The workspace's own folder must be in the local git tree.
- **Setup** (optional): a shell line run on the remote before each command, to set up PATH and compilers. Empty sources `~/.profile`; `:` runs nothing.

Selecting the workspace then opens its shell on the remote system, in that folder. If the folder is missing, it offers to clone your repository's origin there. The workspace row shows the host and the system (e.g. `⇄ power710 · AIX 7.1 powerpc`). That shell's ssh connection is shared with `rx`, so if the host asks for a password or a one-time code, type it there once and every `rx` call uses the open connection (it stays open ten minutes after the last use). Sessions in the workspace can't use the worktree option, since the tree maps to one remote checkout.

Sessions in a remote workspace have `rx` on their PATH, and Claude is told about the remote system and to use `rx` for building and running. You can use it yourself in a session's shell, too:

```sh
rx make -j8                  # copy changed files over, then run make in the matching remote folder
rx 'make 2>&1 | tail -50'    # one argument is a shell command line
rx --status                  # what would be copied or removed
rx --sync                    # copy only
rx --help
```

`rx` copies changed, added and deleted files (tracked, and untracked ones that aren't ignored), with their exec bits and symlinks, as one tar stream. Copied files get the remote's current time, so `make` rebuilds them. Paths in the output are translated to the local tree, so compiler errors point at files Claude can open. The remote needs only `sh`, `git` and `tar`. ctm keeps its own index in the remote checkout (`.git/ctm-index`) and never touches your git state or untracked files there. If a file was changed on the remote since the last copy, `rx` overwrites it with the local version and says so.

To skip permission prompts for every build, allow `Bash(rx:*)` in Claude Code's permissions.

## Keys

| Key | Action |
|---|---|
| Ctrl+Shift+T / Ctrl+Shift+N | New session / new workspace |
| Ctrl+PageDown / Ctrl+PageUp | Next / previous session |
| Ctrl+Shift+J | Jump to a session that needs you (permission requests first) |
| Ctrl+Shift+R | Restart the session in its conversation |
| Ctrl+Shift+W | Close session (the conversation stays in Claude's history) |
| Ctrl+Shift+C / Ctrl+Shift+V | Copy / paste |
| Shift+Enter | New line in Claude's prompt (sends Esc+Enter; can be turned off) |
| Ctrl+= / Ctrl+- / Ctrl+0 | Zoom in / out / reset |
| F2 | Rename session (keeps your name instead of Claude's title) |
| F9 | Show / hide sidebar (also the first toolbar button) |
| Ctrl+, | Settings |
| Ctrl+click | Open link |

Dropping files on a terminal pastes their paths, so dragging an image into a session attaches it to Claude's prompt, as in GNOME Terminal. Dropped text is pasted as is.

Right-click a session or workspace for rename, move up/down, move to another workspace, copy the conversation id, open the folder, or close.

## Settings

Claude command and extra arguments (e.g. `--model opus`, used for every start and resume), font, scrollback, colors (follow the system theme, dark, light, or the same as GNOME Terminal's default profile, which also follows later changes made there), start all sessions at launch or each one when first opened, Shift+Enter behaviour, desktop notifications, close confirmation, autostart, and hook install/remove.

## Notes

- Hooks are registered for SessionStart, SessionEnd, UserPromptSubmit, PreToolUse, PostToolUse, PermissionRequest, Notification, Stop, SubagentStop, Interrupt, StopFailure, PostModelSwitch, PreCompact and PostCompact. If an older Claude Code version complains about an unknown hook event, reinstall with `ctm --install-hooks --basic` (leaves out the last five). Without Interrupt, a session you interrupt with Esc shows "working" until Claude's idle notification arrives. Without PostModelSwitch, a model change with `/model` shows in the status bar after Claude's next reply. Without PreCompact and PostCompact, a session running `/compact` does not show as working.
- If you move the ctm folder, Settings shows that the hooks point to the old location. Click **Reinstall**.
- Only one ctm window runs at a time. Starting it again brings the existing window forward.

## License

MIT, see [LICENSE](LICENSE).
