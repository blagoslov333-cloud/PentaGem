"""Antigravity lifecycle hook adapter (SessionStart, PreInvocation, PreToolUse)."""

from __future__ import annotations

import copy
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pentagem.attestation import sign_trusted_context
from pentagem.ports import ClockPort

_MAX_CONTINUATIONS = 12
_CAS_BUS_PATTERN = re.compile(r"g:[/\\]+_pentagem_cas_bus", re.IGNORECASE)


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)


def _contains_cas_bus_path(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_CAS_BUS_PATTERN.search(value))
    if isinstance(value, dict):
        return any(_contains_cas_bus_path(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_cas_bus_path(v) for v in value)
    return False


class HookDispatcher:
    """Dispatches Antigravity SessionStart, PreInvocation, and PreToolUse hooks."""

    def __init__(self, hmac_key: bytes, clock: ClockPort | None = None) -> None:
        if len(hmac_key) < 32:
            raise ValueError("hmac_key must be at least 32 bytes")
        self._hmac_key = hmac_key
        self._clock: ClockPort = clock or _SystemClock()

    def handle_session_start(self, event: dict[str, Any]) -> dict[str, Any]:
        """Initialize session correlation metadata without mutating host secret stores."""
        conversation_id = str(event.get("conversationId", ""))
        return {
            "status": "initialized",
            "conversationId": conversation_id,
        }

    def handle_pre_invocation(self, event: dict[str, Any]) -> dict[str, Any]:
        """Enforce hard autonomous continuation ceiling (<= 12)."""
        count = int(event.get("continuationCount", 0))
        if count > _MAX_CONTINUATIONS:
            return {
                "terminationBehavior": "terminate",
                "reason": f"autonomous continuation ceiling ({_MAX_CONTINUATIONS}) exceeded",
            }
        return {"terminationBehavior": "continue"}

    def handle_pre_tool_use(self, event: dict[str, Any]) -> dict[str, Any]:
        """Block G:\\_pentagem_cas_bus access and inject _trusted_ctx into PentaGem MCP calls."""
        args = event.get("Arguments") or {}
        if _contains_cas_bus_path(args):
            return {
                "decision": "deny",
                "reason": "Direct access to G:\\_pentagem_cas_bus is forbidden",
            }

        tool_name = str(event.get("toolName", ""))
        is_call_mcp = tool_name == "call_mcp_tool"
        is_eager_pentagem = tool_name.startswith(("mcp_pentagem_", "bridge_"))

        if not (is_call_mcp or is_eager_pentagem):
            return {"decision": "allow"}

        conversation_id = str(event.get("conversationId", ""))
        tool_call_id = str(event.get("toolCallId", ""))
        cwd = str(Path(str(event.get("cwd", "."))).resolve())
        timestamp_ms = int(self._clock.now_utc().timestamp() * 1000)

        ctx = sign_trusted_context(
            hmac_key=self._hmac_key,
            conversation_id=conversation_id,
            tool_call_id=tool_call_id,
            cwd=cwd,
            timestamp_ms=timestamp_ms,
        )

        reconstructed = copy.deepcopy(args) if isinstance(args, dict) else {}
        if is_call_mcp:
            inner = reconstructed.get("Arguments")
            inner_dict = copy.deepcopy(inner) if isinstance(inner, dict) else {}
            inner_dict["_trusted_ctx"] = ctx.__dict__
            reconstructed["Arguments"] = inner_dict
        else:
            reconstructed["_trusted_ctx"] = ctx.__dict__

        return {
            "decision": "allow",
            "overwrite": {"Arguments": reconstructed},
        }
