"""
Procedural memory: how-tos learned from past fixes.

Deimos's memory layers, by the standard names:

  episodic    what happened: past conversations and session summaries (Supabase)
  semantic    facts about the user and their projects (Supabase)
  procedural  how to do things here: steps that fixed a problem before (this file)

When a turn hit a problem (a failing check, a tool error) and then ended
with the problem solved, the fast model is asked whether there's a reusable
lesson and, if so, writes it as a trigger ("when X happens") and steps. On
later requests the procedures that match best are added to the turn's
context, so the agent starts from what worked instead of rediscovering it.

Stored locally in ~/.deimos/procedures.json (it works without an account),
scoped to the project it was learned in plus "global" for general lessons.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from auth.manager import write_private
from config import LOCAL_DIR
from memory.redact import redact

STORE_FILE = LOCAL_DIR / "procedures.json"
MAX_RECALL = 3
MIN_SCORE = 1.2
MAX_PROCEDURES = 500

_STOP = set("""a an and are as at be but by for from has have how i if in into is it its of on or so that the
their then there this to was we were what when where which while with you your use using do does did not
can could should would will just also than then them they file files code""".split())

EXTRACT_SYSTEM = ("You turn a coding agent's debugging episode into a reusable procedure for next time. "
                  "Only save lessons that would help on a future, different task in this project (or any "
                  "project): build/test quirks, environment fixes, conventions the checks enforce, root "
                  "causes that recur. Don't save one-off details. Respond with JSON only.")
EXTRACT_PROMPT = """The agent was asked:
{request}

Problems it hit along the way:
{failures}

Files it changed: {files}

How it ended:
{final}

Is there a reusable lesson? Respond with:
{{"save": true or false,
  "scope": "project" or "global",
  "trigger": "when this situation comes up (one sentence, concrete: error text, command, file)",
  "steps": ["what to do, in order (1-5 short steps)"]}}"""


def _tokens(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_.\-]{1,}", (text or "").lower())
    out = []
    for w in words:
        for part in re.split(r"[._\-]", w) + ([w] if "." in w or "_" in w else []):
            if len(part) > 2 and part not in _STOP:
                out.append(part)
    return out


@dataclass
class Procedure:
    id: str
    trigger: str
    steps: list[str]
    project: str             # project path, or "global"
    created: float = field(default_factory=time.time)
    uses: int = 0
    last_used: float = 0.0
    source: str = ""         # the request it was learned from

    def text(self) -> str:
        return self.trigger + " " + " ".join(self.steps)

    def render(self) -> str:
        steps = "\n".join(f"   {i}. {s}" for i, s in enumerate(self.steps, 1))
        return f"- When {self.trigger.rstrip('.')}:\n{steps}"


def _procedure(raw) -> Procedure | None:
    """A saved entry, ignoring fields this version doesn't know; None if it's damaged."""
    if not isinstance(raw, dict):
        return None
    known = {f.name for f in fields(Procedure)}
    try:
        p = Procedure(**{k: v for k, v in raw.items() if k in known})
    except TypeError:
        return None
    return p if isinstance(p.trigger, str) and isinstance(p.steps, list) else None


class ProceduralMemory:
    def __init__(self, path=None):
        self.path = str(path or STORE_FILE)
        self._lock = threading.Lock()
        self._items: list[Procedure] = []
        self._version = None  # the file's (mtime, size) when _items was read

    # ── storage ──────────────────────────────────────────────────────────────

    def _load(self) -> list[Procedure]:
        """The saved procedures, read again if another Deimos process changed the file."""
        try:
            version = self._stat()
        except FileNotFoundError:
            self._items, self._version = [], None
            return self._items
        if version != self._version:
            # An unreadable file raises: treating it as empty would erase it on the next save
            with open(self.path, encoding="utf-8") as f:
                try:
                    raw = json.load(f)
                except ValueError:
                    raw = None
            saved = raw.get("procedures") if isinstance(raw, dict) else None
            self._items = [p for p in map(_procedure, saved if isinstance(saved, list) else []) if p]
            self._version = version
        return self._items

    def _stat(self) -> tuple:
        info = os.stat(self.path)
        return info.st_mtime_ns, info.st_size

    def _save(self):
        write_private(Path(self.path), json.dumps(
            {"version": 1, "procedures": [asdict(p) for p in self._items]}, indent=1))
        self._version = self._stat()

    def all(self, project: str | None = None) -> list[Procedure]:
        with self._lock:
            items = list(self._load())
        if project is None:
            return items
        project = os.path.normcase(os.path.abspath(project))
        return [p for p in items if p.project in ("global", project)]

    def add(self, trigger: str, steps: list[str], project: str, source: str = "") -> Procedure:
        proc = Procedure(uuid.uuid4().hex[:8], redact(trigger.strip()),
                         [redact(s.strip()) for s in steps if s.strip()][:8],
                         project if project == "global" else os.path.normcase(os.path.abspath(project)),
                         source=redact(source)[:300])
        with self._lock:
            items = self._load()
            items.append(proc)
            del items[:-MAX_PROCEDURES]
            self._save()
        return proc

    def replace_all(self, items: list[Procedure], seen: set[str] | None = None):
        """Replace the procedures. With `seen`, ones added since those ids were read are kept."""
        with self._lock:
            added = [p for p in self._load() if seen is not None and p.id not in seen]
            self._items = list(items) + added
            self._save()

    def remove(self, proc_id: str) -> bool:
        with self._lock:
            items = self._load()
            before = len(items)
            self._items = [p for p in items if p.id != proc_id]
            if len(self._items) != before:
                self._save()
                return True
        return False

    # ── recall ───────────────────────────────────────────────────────────────

    def search(self, query: str, project: str, limit: int = MAX_RECALL) -> list[tuple[float, Procedure]]:
        """BM25-style ranking of procedures for this project (and global ones) against the query."""
        items = self.all(project)
        q = set(_tokens(query))
        if not items or not q:
            return []
        docs = [Counter(_tokens(p.text())) for p in items]
        avg = sum(sum(d.values()) for d in docs) / len(docs) or 1
        n = len(docs)
        scored = []
        for proc, doc in zip(items, docs):
            length = sum(doc.values()) or 1
            score, matched = 0.0, 0
            for term in q:
                tf = doc.get(term, 0)
                if not tf:
                    continue
                matched += 1
                df = sum(1 for d in docs if term in d)
                idf = math.log(1 + n / df)  # smoothed: stays useful with only a few procedures
                score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / avg))
            if matched >= 2 and score >= MIN_SCORE:
                scored.append((score, proc))
        scored.sort(key=lambda x: -x[0])
        return scored[:limit]

    def recall_block(self, query: str, project: str) -> str | None:
        hits = self.search(query, project)
        if not hits:
            return None
        now = time.time()
        with self._lock:
            used = {p.id for _, p in hits}
            try:
                for p in self._load():
                    if p.id in used:
                        p.uses += 1
                        p.last_used = now
                self._save()
            except OSError:
                pass
        return ("### Procedures that worked before (procedural memory)\n"
                "Steps that solved similar problems in earlier sessions. Use them if they fit; "
                "they may be out of date.\n" + "\n".join(p.render() for _, p in hits))

    # ── learning ─────────────────────────────────────────────────────────────

    def learn(self, llm, request: str, failures: list[str], files: list[str], final_text: str,
              project: str) -> Procedure | None:
        if not failures:
            return None
        prompt = EXTRACT_PROMPT.format(
            request=request[:1500], failures="\n".join(f"- {f[:600]}" for f in failures[-6:]),
            files=", ".join(files[:20]) or "(none)", final=(final_text or "")[:1200])
        data = llm.complete_json(system=EXTRACT_SYSTEM, messages=[{"role": "user", "content": prompt}],
                                 max_tokens=600)
        if not isinstance(data, dict) or not data.get("save") or not data.get("trigger") or not data.get("steps"):
            return None
        steps = data["steps"] if isinstance(data["steps"], list) else [str(data["steps"])]
        scope = "global" if data.get("scope") == "global" else project
        return self.add(str(data["trigger"]), [str(s) for s in steps], scope, source=request)

    def learn_async(self, llm, *args, **kwargs):
        """Learn on a background thread. `llm` may be a zero-argument factory, called on that thread."""
        def work():
            try:
                client = llm() if callable(llm) and not hasattr(llm, "complete_json") else llm
                self.learn(client, *args, **kwargs)
            except Exception:
                pass
        t = threading.Thread(target=work, daemon=True, name="deimos-procedural")
        t.start()
        return t


_stores: dict[str, ProceduralMemory] = {}


def get_store() -> ProceduralMemory:
    """The store under the current settings directory (tests and evals point it elsewhere)."""
    import settings
    path = str(settings.LOCAL_DIR / "procedures.json")
    if path not in _stores:
        _stores[path] = ProceduralMemory(path)
    return _stores[path]
