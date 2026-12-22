import os

from .base import BaseTool

MAX_WHOLE_FILE = 20_000_000  # bytes; larger files have to be read in parts


class ReadFileTool(BaseTool):
    kind = "read"
    name = "read_file"
    description = (
        "Read the contents of a file at the given path. "
        "Returns the file content as a string. For long files, pass offset "
        "(1-based start line) and limit (number of lines) to read part of it."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative or absolute path to the file to read.",
            },
            "offset": {
                "type": "integer",
                "description": "1-based line to start reading from (optional).",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of lines to return (optional).",
            },
        },
        "required": ["path"],
    }

    def run(self, path: str, offset: int | None = None, limit: int | None = None) -> str:
        whole = offset is None and limit is None
        start = max(1, int(offset or 1))
        last = None if limit is None else start - 1 + max(1, int(limit))
        try:
            if os.path.isdir(path):
                return f"Error: {path} is a directory; use list_directory"
            if whole and os.path.getsize(path) > MAX_WHOLE_FILE:
                return (f"Error: {path} is too large to read whole ({os.path.getsize(path):,} bytes). "
                        "Pass offset and limit, or use search_codebase to find the lines you need.")
            with open(path, "rb") as f:
                if b"\0" in f.read(8192):
                    return f"Error: {path} is a binary file, not UTF-8 text"
            with open(path, "r", encoding="utf-8") as f:
                if whole:
                    return f.read() or "(empty file)"
                # Only \n ends a line here, as in search results and editors
                lines, total = [], 0
                for total, line in enumerate(f, 1):
                    if total >= start and (last is None or total <= last):
                        lines.append(line)
        except FileNotFoundError:
            return f"Error: File not found: {path}"
        except PermissionError:
            return f"Error: Permission denied: {path}"
        except Exception as e:
            return f"Error reading file: {e}"

        if not total:
            return "(empty file)"
        if start > total:
            return f"Error: offset {start} is past the end of the file ({total} lines)"
        return f"[lines {start}-{start - 1 + len(lines)} of {total}]\n" + "".join(lines)
