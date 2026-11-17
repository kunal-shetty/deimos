"""
Progressive tool disclosure: rarely used tools are listed here by name and
one-line purpose; the agent loads the ones it needs, and only then are their
full schemas sent. Keeps every request's tool list short.
"""

from .base import BaseTool

# Sent with every request. Everything else (git, web, documents, skills,
# MCP servers, browser, code mode, orchestration extras) is loaded on demand.
CORE_TOOLS = {
    "read_file", "write_file", "edit_file", "run_command", "sandbox_run", "list_directory",
    "search_codebase", "find_symbol", "delegate",
}


def _first_sentence(text: str) -> str:
    text = " ".join((text or "").split())
    for end in (". ", "? "):
        if end in text:
            return text[: text.index(end) + 1]
    return text[:160]


class LoadToolsTool(BaseTool):
    name = "load_tools"
    kind = "read"
    input_schema = {
        "type": "object",
        "properties": {
            "names": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                      "description": "Names of the tools to load, from the list in this tool's description."},
        },
        "required": ["names"],
    }

    def __init__(self, registry):
        self.registry = registry

    @property
    def description(self) -> str:
        lines = [f"- {t.name}: {_first_sentence(t.description)}" for t in self.registry.deferred()]
        return ("Load more tools by name so you can call them. Only the tools you load are available; "
                "load what the task needs (several at once is fine). Available:\n" + "\n".join(lines))

    def run(self, names: list) -> str:
        loaded, unknown = self.registry.load([str(n) for n in names or []])
        parts = []
        if loaded:
            parts.append(f"Loaded: {', '.join(loaded)}. You can call them from your next step.")
        if unknown:
            parts.append(f"Unknown tools: {', '.join(unknown)}.")
        return " ".join(parts) or "Nothing to load: those tools are already available."
