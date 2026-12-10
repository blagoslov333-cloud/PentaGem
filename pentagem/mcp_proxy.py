"""~50-line stateless stdio MCP proxy forwarding to \\\\.\\pipe\\pentagem_mcp."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any, TextIO

from pentagem.mcp_pipe import PIPE_NAME, open_windows_named_pipe


def _is_notification(line: str) -> bool:
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return False
    return isinstance(obj, dict) and isinstance(obj.get("method"), str) and "id" not in obj


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    pipe_opener: Callable[[str], Any] | None = None,
) -> int:
    """Forward newline-delimited JSON-RPC frames between stdio and Named Pipe."""
    _ = argv
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    opener = pipe_opener or open_windows_named_pipe
    pipe = opener(PIPE_NAME)
    try:
        for line in in_stream:
            if not line.strip():
                continue
            pipe.write(line if line.endswith("\n") else line + "\n")
            pipe.flush()
            if _is_notification(line):
                continue
            resp = pipe.readline()
            if not resp:
                break
            out_stream.write(resp if resp.endswith("\n") else resp + "\n")
            out_stream.flush()
    finally:
        pipe.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
