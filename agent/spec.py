"""
Spec-driven development: agree on what to build before building it.

`/spec <task>` has the model write a short spec (goal, requirements,
acceptance criteria, files, test plan, out of scope, open questions) and
saves it as Markdown under .deimos/specs/. The user reviews it, edits the
file directly if they like, then `/spec approve` builds from the file as it
is on disk, so their edits count. The acceptance criteria become the
agent's definition of done: it must report on each one at the end.

Reviewing here is cheaper than reviewing a diff: a wrong requirement caught
in the spec never turns into code.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

SPEC_DIR = os.path.join(".deimos", "specs")

SPEC_SYSTEM = (
    "You write implementation specs for an autonomous coding agent. Be concrete and short. "
    "Acceptance criteria must be checkable (a test, a command, an observable behaviour), "
    "not vague goals. Only list files you have reason to believe exist or need creating. "
    "Respond with JSON only."
)
SPEC_PROMPT = """Write a spec for this task.

Task:
{task}

Project context:
{context}

Respond with a JSON object:
{{
  "title": "short title",
  "goal": "one or two sentences: what and why",
  "requirements": ["what the change must do"],
  "acceptance_criteria": ["checkable condition that means done"],
  "files": ["path: what changes there"],
  "test_plan": ["test to add or run"],
  "out_of_scope": ["what not to do"],
  "open_questions": ["anything the user should decide; empty if none"]
}}"""

SECTIONS = (
    ("requirements", "Requirements"),
    ("acceptance_criteria", "Acceptance criteria"),
    ("files", "Files"),
    ("test_plan", "Test plan"),
    ("out_of_scope", "Out of scope"),
    ("open_questions", "Open questions"),
)


@dataclass
class Spec:
    path: str
    task: str
    title: str

    def read(self) -> str:
        with open(self.path, encoding="utf-8") as f:
            return f.read()

    def set_status(self, status: str):
        text = self.read()
        text = re.sub(r"^Status: .*$", f"Status: {status}", text, count=1, flags=re.MULTILINE)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def acceptance_criteria(self) -> list[str]:
        return _section_items(self.read(), "Acceptance criteria")


def _section_items(markdown: str, heading: str) -> list[str]:
    m = re.search(rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)", markdown, re.MULTILINE | re.DOTALL)
    if not m:
        return []
    return [re.sub(r"^[-*]\s*(\[.\]\s*)?", "", l.strip()) for l in m.group(1).splitlines()
            if l.strip().startswith(("-", "*"))]


def render(data: dict, task: str) -> str:
    title = str(data.get("title") or task[:60]).strip()
    lines = [f"# Spec: {title}", "", "Status: draft", f"Created: {time.strftime('%Y-%m-%d %H:%M')}", "",
             "## Task", task.strip(), "", "## Goal", str(data.get("goal") or "").strip(), ""]
    for key, heading in SECTIONS:
        items = [str(i).strip() for i in data.get(key) or [] if str(i).strip()]
        if not items and key in ("open_questions", "out_of_scope"):
            continue
        lines.append(f"## {heading}")
        bullet = "- [ ] " if key == "acceptance_criteria" else "- "
        lines += [bullet + i for i in items] or ["- (none)"]
        lines.append("")
    lines += ["---", "Edit this file to change the spec, then run `/spec approve` to build it "
              "or `/spec reject` to drop it."]
    return "\n".join(lines) + "\n"


def write_spec(llm, task: str, context: str = "", cwd: str | None = None) -> Spec:
    data = llm.complete_json(system=SPEC_SYSTEM, messages=[{
        "role": "user", "content": SPEC_PROMPT.format(task=task, context=context or "(none)")}],
        max_tokens=2000)
    if not isinstance(data, dict) or ("error" in data and "requirements" not in data):
        data = {"title": task[:60], "goal": task, "acceptance_criteria": [task]}
    folder = os.path.join(cwd or os.getcwd(), SPEC_DIR)
    os.makedirs(folder, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", str(data.get("title") or task).lower()).strip("-")[:40] or "spec"
    path = os.path.join(folder, f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(render(data, task))
    return Spec(path=path, task=task, title=str(data.get("title") or task[:60]))


def list_specs(cwd: str | None = None) -> list[tuple[str, str, str]]:
    """(file name, title, status) for each spec, newest first."""
    folder = os.path.join(cwd or os.getcwd(), SPEC_DIR)
    if not os.path.isdir(folder):
        return []
    out = []
    for name in sorted(os.listdir(folder), reverse=True):
        if not name.endswith(".md"):
            continue
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                text = f.read(2000)
        except OSError:
            continue
        title = (re.search(r"^# Spec: (.*)$", text, re.MULTILINE) or [None, name])[1]
        status = (re.search(r"^Status: (.*)$", text, re.MULTILINE) or [None, "?"])[1]
        out.append((name, title, status))
    return out


def build_prompt(spec: Spec) -> str:
    return (
        f"Implement the approved spec below. It is the source of truth: if it conflicts with "
        f"anything else, follow the spec, and don't do anything it lists as out of scope.\n\n"
        f"{spec.read()}\n\n"
        "When you finish, end your answer with an 'Acceptance criteria' section listing every "
        "criterion with [met] or [not met] and the evidence (test name, command output)."
    )
