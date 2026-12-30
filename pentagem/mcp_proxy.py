"""~60-line stateless stdio MCP proxy forwarding to \\\\.\\pipe\\pentagem_mcp."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any, TextIO

from pentagem.mcp_pipe import PIPE_NAME, connect_or_start_mcp_pipe


def _is_notification(line: str) -> bool:
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return False
    return isinstance(obj, dict) and isinstance(obj.get("method"), str) and "id" not in obj


def _reconfigure_utf8(stream: Any) -> None:
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", newline="\n")
        except (AttributeError, OSError):
            pass


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    pipe_opener: Callable[[str], Any] | None = None,
) -> int:
    """Forward newline-delimited JSON-RPC frames between stdio and Named Pipe."""
    _ = argv
    in_stream, out_stream = stdin or sys.stdin, stdout or sys.stdout
    if stdin is None:
        _reconfigure_utf8(in_stream)
    if stdout is None:
        _reconfigure_utf8(out_stream)
    opener = pipe_opener or connect_or_start_mcp_pipe
    pipe = opener(PIPE_NAME)
    try:
        for line in in_stream:
            if not line.strip():
                continue
            wire, is_notif, resp = (line if line.endswith("\n") else line + "\n"), _is_notification(line), ""
            for attempt in range(2):
                try:
                    pipe.write(wire); pipe.flush()
                    if is_notif: break
                    if (resp := pipe.readline()): break
                except OSError:
                    resp = ""
                if attempt == 0:
                    try: pipe.close()
                    except OSError: pass
                    pipe = opener(PIPE_NAME)
            if is_notif: continue
            if not resp: break
            out_stream.write(resp if resp.endswith("\n") else resp + "\n"); out_stream.flush()
    finally:
        pipe.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
