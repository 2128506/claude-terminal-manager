# Remote workspaces

Design for working on UNIX systems that Claude Code can't run on (AIX, Solaris,
FreeBSD, …) from a ctm session on Linux. Status: implemented (steps 1 to 3). User documentation is in README.md.

## Goal

The same repository (e.g. NetXMS) is checked out on Linux and on the remote
system. Platform-specific work (an AIX platform subagent, say) needs building,
running and debugging on the remote, but editing, searching and committing can
happen on Linux. Today that means ssh-ing in and editing there; the aim is to let
a local Claude session do the work without a commit/push/pull per change.

## Decisions

- Claude runs locally and edits a local working tree with its own tools.
- Commits happen on Linux. The remote checkout is a build mirror: it never needs
  a commit, push or pull of its own.
- Builds happen on the remote only; the local tree of a remote workspace is not
  configured or built locally.
- Any UNIX-like remote with `sh`, `git` and `tar` works; no rsync, Python or
  Claude Code needed there. Remote systems have git and can reach the
  repository's origin.
- One workspace binds one local tree to one remote checkout.

## Sync model

The remote's git describes cheaply what the remote has. ctm keeps its own index
there, `<git-dir>/ctm-index` (used through `GIT_INDEX_FILE`), recording what it
last synced with git's stat data; the user's index and HEAD on the remote are
never touched. Every `rx` call reconciles, keeping no state locally:

1. **Bootstrap.** If the remote folder doesn't exist, it is cloned there from the
   local tree's origin (in the workspace shell, step 2, so prompts are visible).
   On first contact `ctm-index` starts as a copy of the remote's own index.
2. **Reconcile.** One ssh round trip refreshes `ctm-index`'s stat data
   (`git update-index --refresh`, which rehashes only files whose stat data
   changed), then lists the files with their blob ids and modes:
   `git ls-files -s`, plus `git diff-files` for files that differ from it, which
   are hashed (`git hash-object`; symlinks are read from `ls -ld`, as there is
   no portable `readlink`). Locally the same is computed for tracked plus
   untracked, non-ignored files. Files whose blob id or mode differ are sent.
   A remote file that differs from `ctm-index` was changed on the remote since
   the last sync; if it is overwritten, rx says so.
3. **Transfer.** The files are sent as a ustar archive into
   `cd <root> && tar xmf -`. `m` gives them the remote's current time, so
   `make` rebuilds them whatever the clocks say. AIX tar keeps the old mode of
   a file it overwrites, so exec bits that changed are set with `chmod`
   afterwards (`p` would chmod every file, which is slow there).
4. **Record.** Files gone locally are removed remotely, along with folders that
   leaves empty, and `git update-index --add --remove --info-only` brings
   `ctm-index` up to date for every path touched. Only files in `ctm-index` are
   ever removed, so the remote's own untracked files are never touched.

Pulls, branch switches and rebases on Linux need nothing special: the next `rx`
sends what differs. The remote's HEAD goes stale and its `git status` is dirty,
which is harmless (`git checkout .` there resets it).

Measured against an AIX 7.1 POWER7 box over a link of about 6 MB/s, on the
NetXMS tree (7750 files): a call with nothing to sync about 0.8 s, a one-file
change about 1 s, a 750-file branch switch 8 to 10 s. The last is dominated by
that system's file creation cost (about 7 ms per file even for a local
Python loop), not by rx.

Tested on AIX 7.1 (git 2.20, AIX tar, `/bin/sh` ksh88), Solaris 11.4 (git 2.3
from OpenCSW found through `~/.profile`, GNU and native tar, `/bin/sh` ksh93),
FreeBSD 13.5 (bsdtar) and Linux, with bash and csh parsing the command lines.
Untested: Solaris 10's Bourne `/bin/sh`.

## The `rx` helper (step 1)

`ctm-rx.py`, stdlib Python, installed next to `ctm-hook.py`, put on the PATH of
sessions in a remote workspace as `rx`.

Binding, from the environment (or `--remote`):

- `CTM_REMOTE=host:/path` (host as in `~/.ssh/config`, may include `user@`)
- `CTM_REMOTE_LOCAL`: local root; defaults to the git top level of the cwd
- `CTM_REMOTE_SETUP`: shell line run before every remote command, to set up
  PATH and compilers; default sources `~/.profile` quietly. Set it empty to skip.

Usage:

- `rx <command…>`: sync, then run the command remotely in the folder matching
  the local cwd. A single argument is a shell command line (pipes work), several
  are quoted one by one. The command runs in bash if the remote has it, else
  ksh, else sh. Exit status passes through.
- `rx --sync`: sync only. `rx --status`: show what a sync would send and remove.
- `rx --no-sync <command…>`: run without syncing.
- `rx --raw <command…>`: no path translation (binary output).

Path translation: the local root is rewritten to the remote root in arguments,
and the remote root to the local root in stdout and stderr, so compiler errors
and backtraces point at files Claude can open.

Transport, chosen to work whatever the remote login shell is (csh included):
scripts are sent on ssh's stdin to `/bin/sh -s`, inside a `{ … }` group whose
first command is `exec </dev/null`, so the shell has parsed the whole script
before running it and commands get no stdin. The remote scripts stick to the
Bourne subset (Solaris 10's `/bin/sh`). The tar transfer is a plain
`cd '<root>' && tar xmf -` command line, valid in sh and csh alike.

Connection: one ControlMaster socket per host at
`$XDG_RUNTIME_DIR/ctm/ssh-%C`, `ControlPersist` 10 minutes, `BatchMode=yes`.
If no master runs, `rx` starts one; when that needs a password or host key
confirmation it fails at once and says to connect from the workspace shell.
A local lock per remote checkout serialises syncs (not commands) from
concurrent sessions.

Errors: `rx`'s own failures (unreachable host, folder missing, not a git
checkout's top level, the cwd's folder missing remotely) exit 125 with a `[rx]` message and don't run the command.
An interrupted transfer is repaired by the next reconcile. A dropped connection
may leave the remote command running (no tty).

## ctm integration (steps 2 and 3)

- `Workspace.remote = {"host", "path", "setup", "platform"}` in layout.json,
  edited in the "Remote system" part of the New/Edit workspace dialog (setup
  `None` means rx's default). The workspace folder must be in a git working
  tree. The worktree option is off in remote workspaces. Changing the binding
  restarts the workspace shell.
- The workspace shell becomes `ssh -t host` with rx's ssh options (it shares or
  becomes the ControlMaster). Passwords, OTPs and host keys are answered there;
  every `rx` reuses the connection. The remote command is one line for
  `/bin/sh -c` (so a csh login shell passes it on): the setup line, a terminal
  title `ctm-uname|<-s>|<-r>|<-v>|<-m>|<-p>` that ctm turns into the
  platform, `cd` to the checkout (if missing, an offer to `git clone` the local
  origin there, unless the origin is a local path), then the login shell. On
  exit: "Disconnected from host. Press Enter to reconnect".
- `platform` is shown on the workspace row (`⇄ power710 · AIX 7.1 powerpc ·
  folder`), its tooltip and the status bar, and given to Claude (step 3).
- Sessions get `rx` on PATH (a link in `$XDG_RUNTIME_DIR/ctm/bin` to the running
  copy's `ctm-rx.py`), the `CTM_REMOTE*` variables, and whenever Claude starts
  `--append-system-prompt` saying the tree is mirrored to the host (platform),
  to build/test/run with `rx`, and not to build locally.
- Status bar: the remote path of the session's folder. (The last sync time in
  the tooltip was dropped: rx would need to report back to ctm.)
- Local workspaces are unchanged.

## Testing

No test suite. `rx` is exercised standalone against a second clone, with
`CTM_RX_SSH` pointing at a fake `ssh` that runs the command locally: edit, add,
delete, chmod, symlink, branch switch, interrupted transfer, concurrent calls.
The UI with a fake `claude` under `dbus-run-session`. Finally on a real AIX and
one other platform.
