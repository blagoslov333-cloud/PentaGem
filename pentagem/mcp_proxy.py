"""~50-line stateless stdio MCP proxy forwarding to \\\\.\\pipe\\pentagem_mcp."""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable
from typing import Any, TextIO

PIPE_NAME = r"\\.\pipe\pentagem_mcp"


def _open_windows_pipe(pipe_name: str) -> Any:
    if sys.platform == "win32":
        ctypes.windll.kernel32.WaitNamedPipeW(pipe_name, 5000)
    return open(pipe_name, "r+", encoding="utf-8", buffering=1)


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
    opener = pipe_opener or _open_windows_pipe
    pipe = opener(PIPE_NAME)
    try:
        for line in in_stream:
            if not line.strip():
                continue
            pipe.write(line if line.endswith("\n") else line + "\n")
            pipe.flush()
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
