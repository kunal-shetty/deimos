"""
Sleep-time memory consolidation: tidy memory between sessions.

Runs when a session starts (on a background thread, at most once a day) or
on demand with `deimos consolidate` / `/consolidate`:

  - merges near-duplicate procedures (same lesson learned twice), keeping
    the more-used one and folding in steps the other had
  - asks the fast model to condense procedures with many steps
  - forgets procedures that were never used after 60 days, or unused for
    180 days

Episodic and semantic memory live in Supabase and are already condensed
when written (session summaries; facts merged by key), so this pass covers
the local procedural layer.
"""

from __future__ import annotations

import json
import time

from config import LOCAL_DIR
from memory.procedural import ProceduralMemory, Procedure, _tokens, get_store

STAMP_FILE = LOCAL_DIR / "consolidated_at"
DAY = 86400
SIMILAR = 0.6
CONDENSE_OVER = 6


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def _merge(keep: Procedure, other: Procedure) -> Procedure:
    seen = {s.lower() for s in keep.steps}
    keep.steps += [s for s in other.steps if s.lower() not in seen]
    keep.uses += other.uses
    keep.last_used = max(keep.last_used, other.last_used)
    keep.created = min(keep.created, other.created)
    return keep


def consolidate(store: ProceduralMemory | None = None, llm=None, now: float | None = None) -> dict:
    store = store or get_store()
    now = now or time.time()
    items = store.all()
    report = {"before": len(items), "merged": 0, "forgotten": 0, "condensed": 0}

    kept = []
    for p in items:
        stale = (p.uses == 0 and now - p.created > 60 * DAY) or \
                (p.uses > 0 and now - max(p.last_used, p.created) > 180 * DAY)
        if stale:
            report["forgotten"] += 1
        else:
            kept.append(p)

    merged: list[Procedure] = []
    for p in sorted(kept, key=lambda x: (-x.uses, x.created)):
        tokens = set(_tokens(p.text()))
        for q in merged:
            if q.project == p.project and _jaccard(tokens, set(_tokens(q.text()))) >= SIMILAR:
                _merge(q, p)
                report["merged"] += 1
                break
        else:
            merged.append(p)

    if llm is not None:
        for p in merged:
            if len(p.steps) <= CONDENSE_OVER:
                continue
            try:
                data = llm.complete_json(
                    system="Condense a procedure for a coding agent. Keep every distinct action; drop repeats. JSON only.",
                    messages=[{"role": "user", "content": json.dumps({"trigger": p.trigger, "steps": p.steps})
                               + '\nRespond with {"trigger": "...", "steps": ["at most 5 steps"]}'}],
                    max_tokens=500)
            except Exception:
                continue
            if isinstance(data, dict) and isinstance(data.get("steps"), list) and data["steps"]:
                p.steps = [str(s) for s in data["steps"]][:5]
                p.trigger = str(data.get("trigger") or p.trigger)
                report["condensed"] += 1

    store.replace_all(merged, seen={p.id for p in items})  # keep any learned in the meantime
    report["after"] = len(merged)
    try:
        STAMP_FILE.parent.mkdir(parents=True, exist_ok=True)
        STAMP_FILE.write_text(str(now), encoding="utf-8")
    except OSError:
        pass
    return report


def due(interval: float = DAY) -> bool:
    try:
        return time.time() - float(STAMP_FILE.read_text(encoding="utf-8").strip()) > interval
    except (OSError, ValueError):
        return True


def consolidate_in_background(llm=None):
    import threading
    if not due():
        return None
    t = threading.Thread(target=lambda: _quiet(consolidate, llm=llm), daemon=True, name="deimos-consolidate")
    t.start()
    return t


def _quiet(fn, **kwargs):
    try:
        fn(**kwargs)
    except Exception:
        pass
