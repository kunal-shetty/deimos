from .base import BaseTool, FileChange, main_newline, read_raw, to_lf, write_raw


class EditFileTool(BaseTool):
    name = "edit_file"
    kind = "edit"
    description = (
        "Make a targeted edit to an existing file by replacing an exact text "
        "match with new text. Use this instead of write_file when changing "
        "part of a file — it's cheaper and safer because it doesn't touch the "
        "rest of the file. The 'old_text' must match the file content exactly "
        "(including whitespace/indentation) and must be unique within the file. "
        "Read the file first if you're not sure of its exact current content."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the file to edit.",
            },
            "old_text": {
                "type": "string",
                "description": "The exact text to find. Must appear exactly once in the file.",
            },
            "new_text": {
                "type": "string",
                "description": "The text to replace it with. Can be empty to delete old_text.",
            },
        },
        "required": ["path", "old_text", "new_text"],
    }

    def target_paths(self, path: str = "", **kwargs) -> list[str]:
        return [path] if path else []

    def preview(self, path: str = "", old_text: str = "", new_text: str = "", **kwargs) -> FileChange | str:
        result = self._apply(path, old_text, new_text)
        if isinstance(result, str):
            return result
        content, new_content = result
        return FileChange(path, to_lf(content), to_lf(new_content))

    def run(self, path: str, old_text: str, new_text: str = "") -> str:
        result = self._apply(path, old_text, new_text)
        if isinstance(result, str):
            return result
        _, new_content = result

        try:
            write_raw(path, new_content)
        except PermissionError:
            return f"Error: Permission denied: {path}"
        except Exception as e:
            return f"Error writing file: {e}"

        old_lines = old_text.count("\n") + 1
        new_lines = new_text.count("\n") + 1
        return f"Edited: {path} ({old_lines} line(s) -> {new_lines} line(s))"

    def _apply(self, path: str, old_text: str, new_text: str) -> tuple[str, str] | str:
        """
        Return (current content, edited content), or an error string. Matching
        ignores the kind of line ending; text outside the edit is left as it is.
        """
        try:
            raw = read_raw(path)
        except FileNotFoundError:
            return f"Error: File not found: {path}"
        except PermissionError:
            return f"Error: Permission denied: {path}"
        except Exception as e:
            return f"Error reading file: {e}"

        content, old_text = to_lf(raw), to_lf(old_text)
        start = content.find(old_text)
        count = content.count(old_text)
        if count == 1 and content.find(old_text, start + 1) != -1:
            count = 2  # overlapping matches are just as ambiguous

        if count == 0:
            return (
                f"Error: old_text not found in {path}. "
                "Make sure it matches the file exactly, including whitespace/indentation. "
                "Read the file first to confirm its current content."
            )

        if count > 1:
            return (
                f"Error: old_text appears {count} times in {path}, but must be unique. "
                "Include more surrounding context to make the match unique."
            )

        begin, end = _raw_offset(raw, start), _raw_offset(raw, start + len(old_text))
        new_text = new_text.replace("\r\n", "\n").replace("\n", main_newline(raw))
        return raw, raw[:begin] + new_text + raw[end:]


def _raw_offset(raw: str, offset: int) -> int:
    """Where an offset into to_lf(raw) falls in raw: every CRLF before it adds one."""
    pos = raw.find("\r\n")
    while pos != -1 and pos < offset:
        offset += 1
        pos = raw.find("\r\n", pos + 2)
    return offset

