import json
from pathlib import Path

import pytest

from zed_runner_mcp.jsonc import load_jsonc_file, loads_jsonc


def test_comments_and_trailing_commas_preserve_strings() -> None:
    value = loads_jsonc(r"""
        // Top-level comment
        {
          "url": "https://host/a/*literal*/",
          "escaped": "quote: \" slash: \\ //",
          "array": [1, /* next */ 2, // repeated punctuation
            {"literal": ",}",}, /* after comma */ ],
        }
    """)
    assert value == {
        "url": "https://host/a/*literal*/",
        "escaped": 'quote: " slash: \\ //',
        "array": [1, 2, {"literal": ",}"}],
    }


@pytest.mark.parametrize("text", ['{"a": 1} /* missing', "/*/", "[1, /* comment */ ,]", "1/*x*/2"])
def test_invalid_jsonc_raises(text: str) -> None:
    with pytest.raises(json.JSONDecodeError):
        loads_jsonc(text)


def test_file_accepts_bom(tmp_path: Path) -> None:
    path = tmp_path / "tasks.json"
    path.write_text('["你好",] // EOF comment', encoding="utf-8-sig")
    assert load_jsonc_file(path) == ["你好"]
