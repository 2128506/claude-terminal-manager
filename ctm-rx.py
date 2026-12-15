#!/usr/bin/env python3
"""rx: run a command on the remote checkout of a ctm remote workspace.

The local git working tree is mirrored to a checkout of the same repository on
a remote UNIX system (AIX, Solaris, FreeBSD, ...) that Claude Code can't run on.
Every call first brings the remote files in line with the local ones, then runs
the command there in the folder matching the local one, translating paths in
both directions. See docs/remote-workspaces.md for the design.

The remote needs only sh, git and tar. Remote scripts are sent on ssh's stdin
to /bin/sh, so the login shell may be anything (csh included), and they keep to
the Bourne subset that Solaris 10's /bin/sh understands.
"""
import contextlib
import fcntl
import hashlib
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

USAGE = """\
usage: rx [options] <command...>   sync, then run the command on the remote
       rx --sync                   sync only
       rx --status                 show what a sync would send and remove

A single argument is a shell command line (rx 'make 2>&1 | tail'); several are
quoted one by one (rx make -j8). The command runs in the remote folder matching
the current one, in bash if the remote has it, else ksh, else sh.

options:
  --remote HOST:/PATH   remote checkout (default: $CTM_REMOTE)
  --local DIR           local working tree (default: $CTM_REMOTE_LOCAL, else the
                        git top level of the current folder)
  --no-sync             run without syncing first
  --raw                 don't translate paths in the output

$CTM_REMOTE_SETUP is a shell line run on the remote before each command, to set
up PATH and compilers (default: source ~/.profile quietly; empty: nothing).
"""

EXIT_RX = 125  # rx itself failed; the command did not run
DEFAULT_SETUP = 'if [ -f "$HOME/.profile" ]; then . "$HOME/.profile"; fi'
CONTROL_PERSIST = "10m"
CHUNK = 200  # paths per rm command line


class RxError(Exception):
    pass


def say(msg):
    print(f"[rx] {msg}", file=sys.stderr, flush=True)


def q(s):
    """Quote for sh; the result is also read correctly by csh."""
    return shlex.quote(s)


def ssh_command():
    return shlex.split(os.environ.get("CTM_RX_SSH") or "ssh")


def ssh_options():
    """Options of every ssh to a remote, ctm's workspace shell included, so all
    share one connection per host."""
    return ["-o", "ControlPath=" + os.path.join(runtime_dir(), "ssh-%C"),
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]


# For a connection that may become the shared one: it stays up for a while after
# its last user, and compresses (source text over slow links).
MASTER_OPTIONS = ["-o", "ControlMaster=auto", "-o", "ControlPersist=" + CONTROL_PERSIST,
                  "-o", "Compression=yes"]


def runtime_dir():
    base = os.environ.get("XDG_RUNTIME_DIR") or os.path.join(
        tempfile.gettempdir(), f"ctm-{os.getuid()}")
    path = os.path.join(base, "ctm")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


@contextlib.contextmanager
def file_lock(name):
    fd = os.open(os.path.join(runtime_dir(), name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def parse_remote(spec):
    host, sep, path = spec.partition(":")
    if not sep or not host or not path.startswith("/"):
        raise RxError(f"the remote must be host:/absolute/path, not {spec!r}")
    path = path.rstrip("/")
    if not path:
        raise RxError("the remote folder can't be /")
    return host, path


def git_blob_id(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


# ---------------------------------------------------------------------------
# File lists: path -> (mode, blob id); None in either means unknown

def parse_ls_files(data):
    """`git ls-files -s -z` -> ({path: (mode, sha)} for stage 0, {unmerged paths})."""
    files, unmerged = {}, set()
    for rec in data.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        mode, sha, stage = meta.split(b" ")
        path = os.fsdecode(path)
        if stage == b"0":
            files[path] = (mode.decode(), sha.decode())
        else:
            unmerged.add(path)
    return files, unmerged


def parse_diff_files(data):
    """`git diff-files -z` -> {path: (status letter, work tree mode)}."""
    changes = {}
    fields = data.split(b"\0")
    i = 0
    while i + 1 < len(fields):
        meta = fields[i]
        if not meta.startswith(b":"):
            i += 1
            continue
        parts = meta[1:].split(b" ")
        changes[os.fsdecode(fields[i + 1])] = (parts[4][:1].decode(), parts[1].decode())
        i += 2
    return changes


def git(root, *args):
    try:
        r = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=root,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        raise RxError(f"can't run git: {e}")
    if r.returncode != 0:
        raise RxError(f"git {args[0]} failed in {root}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def local_files(root):
    """The local tree as the remote should have it: tracked files plus untracked,
    non-ignored ones, without submodules."""
    index, unmerged = parse_ls_files(git(root, "ls-files", "-s", "-z"))
    files = {p: v for p, v in index.items() if v[0] != "160000"}
    to_hash = set(unmerged)
    for path, (status, mode) in parse_diff_files(git(root, "diff-files", "-z")).items():
        if mode == "160000" or index.get(path, ("",))[0] == "160000":
            continue
        files.pop(path, None)
        if status != "D":
            to_hash.add(path)
    to_hash.update(os.fsdecode(p) for p in
                   git(root, "ls-files", "-o", "--exclude-standard", "-z").split(b"\0") if p)

    regular = []
    for path in sorted(to_hash):
        try:
            st = os.lstat(os.path.join(root, path))
        except OSError:
            continue
        if os.path.islink(os.path.join(root, path)):
            files[path] = ("120000", git_blob_id(os.fsencode(os.readlink(os.path.join(root, path)))))
        elif os.path.isfile(os.path.join(root, path)):
            mode = "100755" if st.st_mode & 0o111 else "100644"
            if "\n" in path:
                with open(os.path.join(root, path), "rb") as f:
                    files[path] = (mode, git_blob_id(f.read()))
            else:
                files[path] = (mode, None)
                regular.append(path)
    if regular:
        try:
            r = subprocess.run(["git", "hash-object", "--stdin-paths"], cwd=root,
                               input="\n".join(regular).encode() + b"\n",
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            raise RxError(f"can't run git: {e}")
        hashes = r.stdout.split()
        if r.returncode != 0 or len(hashes) != len(regular):
            raise RxError("a local file changed or vanished while it was read; try again")
        for path, sha in zip(regular, hashes):
            files[path] = (files[path][0], sha.decode())
    return files


# ---------------------------------------------------------------------------
# The remote side

class Remote:
    def __init__(self, host, root, setup):
        self.host, self.root, self.setup = host, root, setup
        self.ssh = ssh_command()
        self.key = hashlib.sha1(f"{host}:{root}".encode()).hexdigest()[:16]

    def ssh_argv(self, *args):
        return self.ssh + ssh_options() + [
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *args]

    def ensure_master(self):
        """Start the shared connection unless one runs. It must work without
        prompts; one that needs a password is opened from the workspace shell."""
        with file_lock("master-" + hashlib.sha1(self.host.encode()).hexdigest()[:16]):
            check = subprocess.run(self.ssh_argv("-O", "check", self.host),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
            if check.returncode == 0:
                return
            # A file, not a pipe: the backgrounded master may keep it open.
            with tempfile.TemporaryFile() as err:
                r = subprocess.run(
                    self.ssh_argv(*MASTER_OPTIONS, "-f", "-N", self.host),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
                if r.returncode != 0:
                    err.seek(0)
                    msg = err.read().decode(errors="replace").strip().splitlines()
                    raise RxError(
                        f"can't connect to {self.host}: {msg[-1] if msg else 'ssh failed'}. "
                        f"If it asks for a password or a host key confirmation, connect once "
                        f"from the workspace shell (or a terminal: ssh {self.host}).")

    def script(self, body, cd=None, cd_fail=None):
        """A remote sh script, parsed whole before it runs (the { } group), with no
        stdin for its commands, and the setup line run quietly first."""
        lines = ["{", "exec </dev/null"]
        if self.setup:
            # fd juggling rather than { } >/dev/null: old Bourne shells run a
            # redirected group in a subshell, which would lose its variables.
            lines += ["exec 3>&1 4>&2 >/dev/null 2>&1", self.setup, "exec 1>&3 2>&4 3>&- 4>&-"]
        if cd and cd_fail:
            # Not the shell's message: rx would translate the path in it to the
            # local one, which does exist.
            lines.append(f"cd {q(cd)} 2>/dev/null || {{ echo {q('[rx] ' + cd_fail)} >&2; "
                         f"exit {EXIT_RX}; }}")
        elif cd:
            lines.append(f"cd {q(cd)} || exit 3")
        lines += [body, "}"]
        return ("\n".join(lines) + "\n").encode()

    def sh_argv(self):
        return self.ssh_argv("-o", "ControlMaster=no", "-T", self.host, "/bin/sh -s")

    def run_script(self, body, cd=None):
        try:
            r = subprocess.run(self.sh_argv(), input=self.script(body, cd),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            raise RxError(f"can't run ssh: {e}")
        return r.returncode, r.stdout, r.stderr.decode(errors="replace").strip()

    def fail(self, rc, err, what):
        if rc == 255:
            raise RxError(f"lost the connection to {self.host} while {what}"
                          + (f": {err}" if err else ""))
        reasons = {3: f"the remote folder {self.root} doesn't exist",
                   4: f"{self.host}:{self.root} isn't a git checkout",
                   5: f"{self.host}:{self.root} isn't the top level of its git checkout",
                   6: f"can't create ctm's index in {self.host}:{self.root}",
                   7: f"can't update ctm's index in {self.host}:{self.root}"}
        raise RxError(reasons.get(rc) or f"remote script failed while {what} (exit {rc})"
                      + (f": {err}" if err else ""))

    # The remote work tree is compared against ctm's own index there
    # (<git-dir>/ctm-index), which records what ctm last synced with its stat
    # data: only files changed since then need hashing, and the user's git state
    # on the remote is left alone. It starts as a copy of the remote's own index.
    INDEX_SETUP = """\
G=`git rev-parse --git-dir` || exit 4
P=`git rev-parse --show-prefix` || exit 4
if [ -n "$P" ]; then exit 5; fi
G=`cd "$G" && pwd`
GIT_INDEX_FILE="$G/ctm-index"; export GIT_INDEX_FILE
"""

    def scan(self):
        """The remote tree: ({path: (mode, sha)}, {paths changed since the last
        sync}, platform)."""
        mark = secrets.token_hex(8)
        body = self.INDEX_SETUP + f"""\
rm -f "$GIT_INDEX_FILE.lock"
if [ ! -f "$GIT_INDEX_FILE" ]; then
  cp "$G/index" "$GIT_INDEX_FILE" 2>/dev/null || git read-tree HEAD || exit 6
fi
git update-index -q --refresh >/dev/null 2>&1
L="$G/ctm-hash-list"
echo "@@{mark} uname"; uname -s; uname -r; uname -v; uname -m; uname -p 2>/dev/null
echo "@@{mark} index"; git ls-files -s -z
echo "@@{mark} diff"; git diff-files -z
git -c core.quotepath=off diff-files --name-only --diff-filter=M | while IFS= read p; do
  if [ -h "$p" ]; then echo "$p" >&3
  elif [ -f "$p" ]; then echo "$p"; fi
done > "$L" 3> "$L.links"
echo "@@{mark} hashed"; cat "$L"
echo "@@{mark} hashes"; if [ -s "$L" ]; then git hash-object --stdin-paths < "$L"; fi
echo "@@{mark} links"; while IFS= read p; do ls -ld "./$p"; done < "$L.links"
rm -f "$L" "$L.links"
echo "@@{mark} end"
"""
        rc, out, err = self.run_script(body, cd=self.root)
        if rc != 0:
            self.fail(rc, err, "listing remote files")
        parts = re.split(rb"@@" + mark.encode() + rb" (\w+)\n", out)
        sec = {parts[i].decode(): parts[i + 1] for i in range(1, len(parts) - 1, 2)}
        if "end" not in sec:
            raise RxError(f"the remote script stopped early; check CTM_REMOTE_SETUP"
                          + (f": {err}" if err else ""))

        index, unmerged = parse_ls_files(sec["index"])
        hashed_paths = [os.fsdecode(p) for p in sec["hashed"].split(b"\n") if p]
        hashes = sec["hashes"].split()
        hashed = (dict(zip(hashed_paths, (h.decode() for h in hashes)))
                  if len(hashes) == len(hashed_paths) else {})
        # Symlinks: no readlink everywhere, but every ls -ld ends "./path -> target".
        for line in sec["links"].split(b"\n"):
            start = line.find(b" ./")
            if start >= 0:
                path, sep, target = line[start + 3:].partition(b" -> ")
                if sep:
                    hashed[os.fsdecode(path)] = git_blob_id(target)

        files = {p: v for p, v in index.items() if v[0] != "160000"}
        for path in unmerged:
            files[path] = (None, None)
        changed = set()
        for path, (status, mode) in parse_diff_files(sec["diff"]).items():
            if path not in files:
                continue
            changed.add(path)
            if status == "D":
                del files[path]
            else:
                files[path] = (None if mode == "000000" else mode, hashed.get(path))
        return files, changed, platform_name(sec["uname"])

    def send(self, local_root, paths, new_dirs):
        """Write the files into the remote tree as one ustar archive."""
        # m: files get the remote's current time, so make rebuilds them whatever
        # the clocks say. No p: AIX tar then keeps the old mode of a file it
        # overwrites, so record() fixes exec bits that changed; p would chmod every
        # file, and a chmod costs as much as writing the file on some systems.
        cmd = f"cd {q(self.root)} && tar xmf -"
        with tempfile.TemporaryFile() as err:
            try:
                proc = subprocess.Popen(
                    self.ssh_argv("-o", "ControlMaster=no", "-T", self.host, cmd),
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err)
            except OSError as e:
                raise RxError(f"can't run ssh: {e}")
            problem = None
            try:
                with tarfile.open(fileobj=proc.stdin, mode="w|",
                                  format=tarfile.USTAR_FORMAT) as tar:
                    now = int(time.time())
                    for d in new_dirs:
                        info = tarfile.TarInfo(d)
                        info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, now
                        tar.addfile(info)
                    for path in paths:
                        full = os.path.join(local_root, path)
                        info = tarfile.TarInfo(path)
                        info.mtime = now
                        try:
                            if os.path.islink(full):
                                info.type, info.linkname = tarfile.SYMTYPE, os.readlink(full)
                                tar.addfile(info)
                                continue
                            with open(full, "rb") as f:
                                st = os.fstat(f.fileno())
                                info.size = st.st_size
                                info.mode = 0o755 if st.st_mode & 0o111 else 0o644
                                tar.addfile(info, f)
                        except FileNotFoundError:
                            continue  # deleted since the scan: the next sync removes it
                        except ValueError as e:  # e.g. a path too long for ustar
                            problem = f"can't send {path}: {e}"
                            break
                        except BrokenPipeError:
                            raise
                        except OSError as e:
                            problem = f"can't send {path}: {e}"
                            break
            except BrokenPipeError:
                pass  # the remote side ended early: its error is in err
            except (OSError, tarfile.TarError) as e:
                problem = problem or f"sending files failed: {e}"
            with contextlib.suppress(OSError):
                proc.stdin.close()
            rc = proc.wait()
            err.seek(0)
            msg = err.read().decode(errors="replace").strip()
        if problem:
            raise RxError(problem + "; the remote may be partly updated, the next sync repairs it")
        if rc != 0:
            if rc == 255:
                self.fail(rc, msg, "sending files")
            raise RxError(f"remote tar failed (exit {rc})" + (f": {msg}" if msg else ""))

    def record(self, remove, update, exec_bits=None):
        """Delete files gone locally, set exec bits ({path: bool}), then bring
        ctm's index in line with the work tree for the given paths (updated, or
        removed when missing)."""
        mark = secrets.token_hex(8)
        lines = [self.INDEX_SETUP]
        rel = lambda p: q("./" + p)
        for i in range(0, len(remove), CHUNK):
            lines.append("rm -f " + " ".join(rel(p) for p in remove[i:i + CHUNK]))
        dirs = set()
        for p in remove:
            d = os.path.dirname(p)
            while d and d not in dirs:
                dirs.add(d)
                d = os.path.dirname(d)
        # Deepest first, so a folder the deletions emptied goes with its parents;
        # rmdir leaves the others, which aren't empty.
        dirs = sorted(dirs, key=lambda d: (-d.count("/"), d))
        for i in range(0, len(dirs), CHUNK):
            lines.append("rmdir " + " ".join(rel(d) for d in dirs[i:i + CHUNK]) + " 2>/dev/null")
        for flag in (True, False):
            todo = sorted(p for p, x in (exec_bits or {}).items() if x == flag)
            for i in range(0, len(todo), CHUNK):
                lines.append(f"chmod {'+x' if flag else '-x'} "
                             + " ".join(rel(p) for p in todo[i:i + CHUNK]))
        paths = sorted(p for p in set(update) | set(remove) if "\n" not in p)
        if paths:
            lines.append(f"git update-index --add --remove --info-only --stdin <<'CTM_{mark}' || exit 7")
            lines += paths
            lines.append(f"CTM_{mark}")
        lines.append("exit 0")
        rc, _, err = self.run_script("\n".join(lines), cd=self.root)
        if rc != 0:
            self.fail(rc, err, "recording the sync")

    def run(self, cwd, command, rewrite):
        """Run a command line remotely; returns its exit status."""
        body = f"""\
_ctm_sh=/bin/sh
_ctm_ifs=$IFS
IFS=:
for _ctm_n in bash ksh; do
  for _ctm_d in $PATH; do
    if [ "$_ctm_sh" = /bin/sh ] && [ -x "$_ctm_d/$_ctm_n" ]; then _ctm_sh=$_ctm_d/$_ctm_n; fi
  done
done
IFS=$_ctm_ifs
exec "$_ctm_sh" -c {q(command)}"""
        streams = subprocess.PIPE if rewrite else None
        try:
            proc = subprocess.Popen(self.sh_argv(), stdin=subprocess.PIPE,
                                    stdout=streams, stderr=streams)
        except OSError as e:
            raise RxError(f"can't run ssh: {e}")

        def forward(signum, _frame):
            proc.send_signal(signum)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, forward)
        # Ctrl+C reaches ssh through the process group; wait for it to end.
        signal.signal(signal.SIGINT, lambda *_: None)

        pumps = []
        if rewrite:
            for src, dst in ((proc.stdout, sys.stdout.buffer), (proc.stderr, sys.stderr.buffer)):
                t = threading.Thread(target=pump, args=(src, dst, rewrite), daemon=True)
                t.start()
                pumps.append(t)
        try:
            proc.stdin.write(self.script(
                body, cd=cwd, cd_fail=f"the current folder doesn't exist on {self.host}"))
            proc.stdin.close()
        except BrokenPipeError:
            pass
        rc = proc.wait()
        for t in pumps:
            t.join()
        if rc == 255:
            say(f"exit 255: the connection to {self.host} failed, or the command returned "
                "255 itself; a command whose connection dropped may still run on the remote")
        return rc


def pump(src, dst, rewrite):
    for line in iter(src.readline, b""):
        try:
            dst.write(rewrite(line))
            dst.flush()
        except (BrokenPipeError, ValueError):
            pass


def platform_name(uname):
    """'AIX 7.1 powerpc', 'FreeBSD 14.1-RELEASE amd64', ... from uname -s, -r, -v, -m, -p."""
    f = uname.decode(errors="replace").splitlines() + [""] * 5
    system, release, version, machine, processor = (x.strip() for x in f[:5])
    if system == "AIX":  # -r is the minor version, -m a machine id
        return f"AIX {version}.{release} {processor}".strip()
    if system == "SunOS" and release.startswith("5."):
        # SunOS 5.11 is Solaris 11; -v is 11.4.42.111.0 there, Generic_... on 10.
        minor = release[2:]
        parts = version.split(".")
        name = ".".join(parts[:2]) if parts[0] == minor and len(parts) > 1 else minor
        return f"Solaris {name} {processor or machine}".strip()
    return " ".join(x for x in (system, release, machine) if x)


def path_rewriter(pairs):
    """bytes -> bytes replacing whole path prefixes: /a/b matches /a/b and /a/b/c,
    not /a/bc or /x/a/b."""
    pairs = [(os.fsencode(a), os.fsencode(b)) for a, b in pairs if a != b and a != "/"]
    if not pairs:
        return lambda data: data
    tail = rb"(?![\w.+\-\x80-\xff])"
    head = rb"(?<![\w.+\-/\x80-\xff])"
    pattern = re.compile(head + b"(" + b"|".join(
        re.escape(a) for a, _ in sorted(pairs, key=lambda p: -len(p[0]))) + b")" + tail)
    table = dict(pairs)
    return lambda data: pattern.sub(lambda m: table[m.group(1)], data)


# ---------------------------------------------------------------------------
# Sync

def plan(local, remote, remote_dirs_from):
    send = sorted(p for p, (mode, sha) in local.items()
                  if (r := remote.get(p)) is None or r[1] is None or r[1] != sha
                  or (r[0] is not None and r[0] != mode))
    remove = sorted(p for p in remote if p not in local)
    known = set()
    for p in remote_dirs_from:
        d = os.path.dirname(p)
        while d and d not in known:
            known.add(d)
            d = os.path.dirname(d)
    new_dirs = set()
    for p in send:
        d = os.path.dirname(p)
        while d and d not in known and d not in new_dirs:
            new_dirs.add(d)
            d = os.path.dirname(d)
    return send, remove, sorted(new_dirs)


def sync(remote, local_root, status_only=False):
    with file_lock("sync-" + remote.key):
        remote_files, changed, platform = remote.scan()
        local = local_files(local_root)
        send, remove, new_dirs = plan(local, remote_files, list(remote_files))
        overwrite = [p for p in send if p in changed]
        if status_only:
            print(f"{remote.host}:{remote.root} ({platform or 'unknown system'})")
            for p in send:
                print(f"  send    {p}" + ("  (changed on the remote)" if p in changed else ""))
            for p in remove:
                print(f"  remove  {p}")
            print(f"{len(send)} to send, {len(remove)} to remove" if send or remove
                  else "in sync")
            return
        if overwrite:
            names = ", ".join(overwrite[:5]) + (", ..." if len(overwrite) > 5 else "")
            say(f"overwriting {len(overwrite)} file{'s' * (len(overwrite) != 1)} changed on "
                f"{remote.host} since the last sync: {names}")
        if send:
            remote.send(local_root, send, new_dirs)
        # Overwritten files keep their old mode on some systems (AIX).
        exec_bits = {p: local[p][0] == "100755" for p in send
                     if p in remote_files and local[p][0] != "120000"
                     and remote_files[p][0] not in (None, "120000", local[p][0])}
        if send or remove or changed:
            remote.record(remove, set(send) | changed, exec_bits)
        if send or remove:
            what = [f"synced {len(send)} file{'s' * (len(send) != 1)}"] if send else []
            if remove:
                what.append(f"removed {len(remove)}")
            say(", ".join(what))


# ---------------------------------------------------------------------------

def main(argv):
    opts = {"remote": os.environ.get("CTM_REMOTE", ""),
            "local": os.environ.get("CTM_REMOTE_LOCAL", "")}
    action, do_sync, raw = "run", True, False
    args = list(argv)
    while args and args[0].startswith("-"):
        a = args.pop(0)
        if a == "--":
            break
        if a in ("-h", "--help"):
            sys.stdout.write(USAGE)
            return 0
        if a in ("--remote", "--local"):
            if not args:
                raise RxError(f"{a} needs a value")
            opts[a[2:]] = args.pop(0)
        elif a.startswith(("--remote=", "--local=")):
            k, _, v = a[2:].partition("=")
            opts[k] = v
        elif a == "--sync":
            action = "sync"
        elif a == "--status":
            action = "status"
        elif a == "--no-sync":
            do_sync = False
        elif a == "--raw":
            raw = True
        else:
            raise RxError(f"unknown option {a} (see rx --help)")
    if action == "run" and not args:
        sys.stderr.write(USAGE)
        return 2
    if not opts["remote"]:
        raise RxError("no remote: set CTM_REMOTE=host:/path or pass --remote")
    host, root = parse_remote(opts["remote"])

    local_root = opts["local"]
    if not local_root:
        try:
            local_root = git(os.getcwd(), "rev-parse", "--show-toplevel").decode().strip()
        except RxError:
            raise RxError("not in a git working tree; set CTM_REMOTE_LOCAL or pass --local")
    local_root = os.path.abspath(local_root)
    real_root = os.path.realpath(local_root)
    if not os.path.isdir(local_root):
        raise RxError(f"the local tree {local_root} doesn't exist")

    setup = os.environ.get("CTM_REMOTE_SETUP")
    remote = Remote(host, root, DEFAULT_SETUP if setup is None else setup)
    remote.ensure_master()

    if action in ("sync", "status") or do_sync:
        sync(remote, local_root, status_only=(action == "status"))
    if action != "run":
        return 0

    rel = os.path.relpath(os.path.realpath(os.getcwd()), real_root)
    if rel == "." or rel.startswith(".."):
        if rel != ".":
            say(f"the current folder is outside {local_root}; running in {root}")
        remote_cwd = root
    else:
        remote_cwd = root + "/" + rel
    to_remote = path_rewriter([(local_root, root), (real_root, root)])
    command = args[0] if len(args) == 1 else shlex.join(args)
    command = os.fsdecode(to_remote(os.fsencode(command)))
    rewrite = None if raw else path_rewriter([(root, local_root)])
    return remote.run(remote_cwd, command, rewrite)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except RxError as e:
        say(str(e))
        sys.exit(EXIT_RX)
