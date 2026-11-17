"""
Workspace snapshots: roll back everything a command did, not only file edits.

Checkpoints (checkpoints.py) record files before edit tools touch them, which
misses what shell commands change. Snapshots cover the whole working tree:
a private "shadow" git repository under .deimos/shadow.git commits the
project's files before each risky step (sandbox and shell commands), without
touching the project's own git repo, index or branches.

Rolling back restores changed files, re-creates deleted ones and removes
files created since the snapshot. Files the project's .gitignore excludes
(node_modules, build output, .env) are neither saved nor removed.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass

SHADOW_DIR = os.path.join(".deimos", "shadow.git")
KEEP = 200  # snapshots listed; older commits stay reachable until gc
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

    def _git(self, *args: str, check: bool = True, env: dict | None = None) -> str:
        cmd = ["git", f"--git-dir={self.git_dir}", f"--work-tree={self.root}",
               "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.longpaths=true",
               "-c", "user.name=Deimos", "-c", "user.email=deimos@localhost", "-c", "commit.gpgsign=false",
               *args]
        proc = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=120, env={**os.environ, **(env or {})})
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
                                  capture_output=True, text=True, timeout=60)
            if proc.returncode != 0:
                raise SnapshotError(f"could not create the snapshot repository: {proc.stderr.strip()}")
            self._git("config", "core.bare", "false")
        exclude = os.path.join(self.git_dir, "info", "exclude")
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        with open(exclude, "w", encoding="utf-8") as f:
            f.write("/.deimos/\n.git\n")
        self._ready = True

    # ── public API ────────────────────────────────────────────────────────────

    def take(self, label: str) -> Snapshot:
        """Commit the working tree as it is now. Reuses the last snapshot if nothing changed."""
        with self._lock:
            self._init()
            self._git("add", "-A", "--", ".")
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
            self._init()
            self._git("add", "-A", "--", ".")
            changed = self._git("diff", "--cached", "--name-only", "--no-renames", snapshot_id).splitlines()
            # read-tree -u -m on the full index both rewrites changed files and
            # deletes files that exist now but not in the snapshot
            self._git("read-tree", "-u", "--reset", snapshot_id)
            return changed

    def diff_stat(self, snapshot_id: str) -> str:
        with self._lock:
            self._init()
            self._git("add", "-A", "--", ".")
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
