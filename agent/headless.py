"""
A terminal-free UI for unattended runs (background jobs, the A2A server).

Every UI call becomes an event passed to `on_event`. Permission prompts are
answered by policy instead of a person: nobody is there to ask, so anything
that would need a prompt is declined with a message telling the agent to
leave it for the user. Run headless agents in "auto" mode, so ordinary
edits and commands don't need prompts; dangerous commands, outward actions
(push, PRs) and guardrail "ask" rules are then refused.
"""

from __future__ import annotations

import time

DECLINE = ("Running unattended, so this needs the user's approval and was not done. Continue without "
           "it and list it under 'Needs your approval' in your final answer.")


class HeadlessUI:
    verbose = False

    def __init__(self, on_event=None, approve_outward: bool = False):
        self.on_event = on_event or (lambda kind, data: None)
        self.approve_outward = approve_outward
        self.final_text = ""
        self._stream: list[str] = []

    def _emit(self, kind: str, **data):
        try:
            self.on_event(kind, {"time": time.time(), **data})
        except Exception:
            pass

    # streaming and replies
    def stream_start(self):
        self._stream = []

    def stream_chunk(self, text: str):
        self._stream.append(text)

    def stream_end(self):
        text = "".join(self._stream)
        self.final_text = text or self.final_text
        self._emit("assistant", text=text)

    def agent_response(self, text: str):
        self.final_text = text or self.final_text
        self._emit("assistant", text=text)

    # tools
    def tool_call(self, name: str, inputs: dict):
        self._emit("tool_call", name=name, inputs=inputs)

    def tool_result(self, result: str):
        self._emit("tool_result", result=str(result)[:4000])

    def show_change(self, change, max_lines: int = 20):
        self._emit("change", path=getattr(change, "path", ""))

    def ask_permission(self, title, detail=None, change=None, danger=False, always_label=None, question=None):
        self._emit("permission_declined", title=title, danger=danger)
        return "n", DECLINE

    # status
    def info(self, message: str):
        self._emit("info", message=message)

    def success(self, message: str):
        self._emit("info", message=message)

    def error(self, message: str):
        self._emit("error", message=message)

    def turn_end(self, stats: dict):
        self._emit("turn_end", stats=stats)

    def __getattr__(self, name):
        # thinking(), tool_running(), _stop_spinner(), memory_loaded(), print_plan(), ...
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *args, **kwargs: None
