"""
Workspace snapshots: roll back everything a command did, not only file edits.

Checkpoints (checkpoints.py) record files before edit tools touch them, which
misses what shell commands change. Snapshots cover the whole working tree:
a private "shadow" git repository under .deimos/shadow.git commits the
project's files before each risky step (sandbox and shell commands), without
touching the project's own git repo, index or branches.

Rolling back restores changed files, re-creates deleted ones and removes
files created since the snapshot. Files the project's .gitignore excludes
(node_modules, build output, .env) are neither saved nor removed. The state
before a rollback is saved as a snapshot too, so a rollback can be undone.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass

SHADOW_DIR = os.path.join(".deimos", "shadow.git")
KEEP = 200  # snapshots listed; older commits stay reachable until gc
STALE_LOCK_SECONDS = 600  # git commands here time out after 120
_SKIP_COUNT = {".git", ".deimos", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build"}


@dataclass
class Snapshot:
    id: str          # commit sha
    label: str
    created_at: float


class SnapshotError(Exception):
    pass


class WorkspaceSnapshots:
    def __init__(self, cwd: str | None = None):
        self.root = os.path.abspath(cwd or os.getcwd())
        self.git_dir = os.path.join(self.root, SHADOW_DIR)
        self._lock = threading.Lock()
        self._ready = False

    # ── git plumbing ──────────────────────────────────────────────────────────

    def _git(self, *args: str, check: bool = True, stdin: str | None = None) -> str:
        cmd = ["git", f"--git-dir={self.git_dir}", f"--work-tree={self.root}",
               "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.longpaths=true",
               "-c", "core.quotepath=false",
               "-c", "user.name=Deimos", "-c", "user.email=deimos@localhost", "-c", "commit.gpgsign=false",
               *args]
        proc = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=120, input=stdin, env=_clean_env())
        if check and proc.returncode != 0:
            raise SnapshotError(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()[-300:]}")
        return proc.stdout.strip()

    def available(self, max_files: int = 20000) -> bool:
        """git is installed and the directory is project-sized (not a home directory)."""
        try:
            subprocess.run(["git", "--version"], capture_output=True, timeout=10, check=True)
        except (OSError, subprocess.SubprocessError):
            return False
        count = 0
        for _, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_COUNT]
            count += len(filenames)
            if count > max_files:
                return False
        return True

    def _init(self):
        if self._ready:
            return
        if not os.path.isdir(self.git_dir):
            os.makedirs(os.path.dirname(self.git_dir), exist_ok=True)
            proc = subprocess.run(["git", "init", "--bare", "--quiet", self.git_dir],
                                  capture_output=True, text=True, timeout=60, env=_clean_env())
            if proc.returncode != 0:
                raise SnapshotError(f"could not create the snapshot repository: {proc.stderr.strip()}")
            self._git("config", "core.bare", "false")
        exclude = os.path.join(self.git_dir, "info", "exclude")
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        with open(exclude, "w", encoding="utf-8") as f:
            f.write("/.deimos/\n.git\n")
        # Store exact bytes: a project's "text=auto" or LFS attributes would change line
        # endings or contents when a file is restored. This file overrides .gitattributes.
        with open(os.path.join(self.git_dir, "info", "attributes"), "w", encoding="utf-8") as f:
            f.write("* -text -filter -ident -working-tree-encoding\n")
        self._ready = True

    def _stage(self):
        """Put the whole working tree in the shadow index."""
        lock = os.path.join(self.git_dir, "index.lock")
        try:
            if time.time() - os.path.getmtime(lock) > STALE_LOCK_SECONDS:
                os.remove(lock)  # left by a crash; it would block every later snapshot
        except OSError:
            pass
        exclude = self._stage_nested_repos()
        self._git("add", "-A", "--", ".", *(f":(exclude,literal){p}" for p in exclude))

    def _stage_nested_repos(self) -> list[str]:
        """
        git records a repository inside the project as a bare pointer (or fails
        if it has no commits), so its files wouldn't be saved. Once some of its
        files are in the index, "git add" treats it as a plain directory.
        Returns the repositories to leave out.
        """
        for path in self._gitlinks("ls-files", "-s", "-z"):  # from snapshots by older versions
            self._git("update-index", "--force-remove", "--", path)
        exclude: list[str] = []
        staged: set[str] = set()
        while True:
            listed = self._git("ls-files", "-o", "--exclude-standard", "-z").split("\0")
            nested = [p[:-1] for p in listed if p.endswith("/") and p[:-1] not in exclude]
            if not nested:
                return exclude
            for repo in nested:
                proc = subprocess.run(["git", "-C", os.path.join(self.root, repo), "ls-files", "-co",
                                       "--exclude-standard", "-z"], capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=120, env=_clean_env())
                files = [f"{repo}/{f}" for f in proc.stdout.split("\0") if f and not f.endswith("/")]
                files = [f for f in files if os.path.lexists(os.path.join(self.root, f))
                         and not os.path.isdir(os.path.join(self.root, f))]
                if files and repo not in staged:
                    staged.add(repo)
                    self._git("update-index", "--add", "-z", "--stdin", stdin="\0".join(files) + "\0")
                else:
                    exclude.append(repo)

    def _gitlinks(self, *listing: str) -> list[str]:
        return [entry.partition("\t")[2] for entry in self._git(*listing).split("\0") if entry.startswith("160000 ")]

    # ── public API ────────────────────────────────────────────────────────────

    def take(self, label: str) -> Snapshot:
        """Commit the working tree as it is now. Reuses the last snapshot if nothing changed."""
        with self._lock:
            return self._take(label)

    def _take(self, label: str) -> Snapshot:
        self._init()
        self._stage()
        tree = self._git("write-tree")
        head = self._git("rev-parse", "--verify", "-q", "HEAD", check=False)
        if head and self._git("rev-parse", f"{head}^{{tree}}") == tree:
            return self._describe(head)
        label = " ".join(label.split())[:120] or "(snapshot)"
        args = ["commit-tree", tree, "-m", label] + (["-p", head] if head else [])
        sha = self._git(*args)
        self._git("update-ref", "HEAD", sha)
        return Snapshot(sha, label, time.time())

    def restore(self, snapshot_id: str) -> list[str]:
        """Make the working tree match a snapshot. Returns the paths that changed."""
        with self._lock:
            self._take("before rollback")
            ignores = self._use_ignore_rules_of(snapshot_id)
            for path in self._gitlinks("ls-tree", "-r", "-z", snapshot_id):
                # An older version saved this repository as a pointer: its files aren't "new"
                self._git("rm", "-r", "--cached", "-q", "--ignore-unmatch", "--", f":(literal){path}")
            changed = sorted({*ignores, *self._changed(snapshot_id)})
            # read-tree -u -m on the full index both rewrites changed files and
            # deletes files that exist now but not in the snapshot
            self._git("read-tree", "-u", "--reset", snapshot_id)
            return changed

    def _changed(self, snapshot_id: str) -> list[str]:
        out = self._git("diff", "--cached", "--name-only", "--no-renames", "-z", snapshot_id)
        return [p for p in out.split("\0") if p]

    def _use_ignore_rules_of(self, snapshot_id: str) -> list[str]:
        """
        Put the snapshot's .gitignore files back first. If one was edited since,
        files it used to ignore (data, .env) look new and would be deleted.
        Returns the .gitignore files that changed.
        """
        ignores = [p for p in self._changed(snapshot_id) if p.rsplit("/", 1)[-1] == ".gitignore"]
        if not ignores:
            return []
        saved = set(self._git("ls-tree", "-r", "--name-only", "-z", snapshot_id).split("\0"))
        current = self._git("ls-files", "-z").split("\0")
        for path in ignores:
            if path in saved:
                self._git("checkout", "-f", snapshot_id, "--", f":(literal){path}")
            else:
                self._git("rm", "-f", "-q", "--", f":(literal){path}")
        # Forget files the snapshot didn't have; staging again adds only those not ignored
        new = [p for p in current if p and p not in saved]
        if new:
            self._git("update-index", "--force-remove", "-z", "--stdin", stdin="\0".join(new) + "\0")
        self._stage()
        return ignores

    def diff_stat(self, snapshot_id: str) -> str:
        with self._lock:
            self._init()
            self._stage()
            return self._git("diff", "--cached", "--stat", snapshot_id)

    def list(self, limit: int = 20) -> list[Snapshot]:
        if not os.path.isdir(self.git_dir):
            return []
        out = self._git("log", f"-{min(limit, KEEP)}", "--format=%H%x00%ct%x00%s", check=False)
        snaps = []
        for line in out.splitlines():
            parts = line.split("\x00")
            if len(parts) == 3:
                snaps.append(Snapshot(parts[0], parts[2], float(parts[1])))
        return snaps

    def resolve(self, ref: str) -> str:
        """A full sha from a prefix or a 1-based index into list() ("1" = newest)."""
        if ref.isdigit() and len(ref) < 4:
            snaps = self.list(int(ref))
            if len(snaps) < int(ref):
                raise SnapshotError(f"there are only {len(snaps)} snapshots")
            return snaps[int(ref) - 1].id
        return self._git("rev-parse", "--verify", f"{ref}^{{commit}}")

    def _describe(self, sha: str) -> Snapshot:
        out = self._git("log", "-1", "--format=%ct%x00%s", sha)
        ts, _, label = out.partition("\x00")
        return Snapshot(sha, label, float(ts or 0))


def _clean_env() -> dict[str, str]:
    """No GIT_DIR, GIT_INDEX_FILE etc. (set inside git hooks): they would point at the user's own repo."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
