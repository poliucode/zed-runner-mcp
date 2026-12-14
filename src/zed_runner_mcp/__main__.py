"""Module entry point for ``python -m zed_runner_mcp`` / ``pythonw -m zed_runner_mcp``."""

from .cli import main_mcp

if __name__ == "__main__":
    raise SystemExit(main_mcp())
