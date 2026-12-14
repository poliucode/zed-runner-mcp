"""Read JSON with comments and trailing commas."""

import json
import re
from pathlib import Path
from typing import Any

_STRING = r'"(?:[^"\\]|\\.)*"'
_COMMENTS = re.compile(rf"{_STRING}|//[^\r\n]*|/\*.*?(?:\*/|\Z)", re.DOTALL)
_TRAILING_COMMAS = re.compile(rf"{_STRING}|,(?=[ \t\r\n]*[}}\]])")


def loads_jsonc(text: str) -> Any:
    """Parse JSONC while preserving string contents and error positions."""

    def remove_comment(match: re.Match[str]) -> str:
        token = match[0]
        if token.startswith('"'):
            return token
        if token.startswith("/*") and (len(token) < 4 or not token.endswith("*/")):
            raise json.JSONDecodeError("Unterminated block comment", text, match.start())
        return re.sub(r"[^\r\n]", " ", token)

    cleaned = _COMMENTS.sub(remove_comment, text)
    cleaned = _TRAILING_COMMAS.sub(lambda match: " " if match[0] == "," else match[0], cleaned)
    return json.loads(cleaned)


def load_jsonc_file(path: Path) -> Any:
    """Read a UTF-8 JSONC file, allowing an optional BOM."""
    return loads_jsonc(path.read_text(encoding="utf-8-sig"))
