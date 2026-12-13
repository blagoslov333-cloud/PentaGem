"""Antigravity lifecycle hook adapter (SessionStart, PreInvocation, PreToolUse)."""

from __future__ import annotations

import argparse
import copy
import json
import re
import secrets
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from pentagem.attestation import sign_trusted_context
from pentagem.dpapi import DpapiSecretStore
from pentagem.ports import ClockPort

_MAX_CONTINUATIONS = 12
_CAS_BUS_PATTERN = re.compile(r"g:[/\\]+_pentagem_cas_bus", re.IGNORECASE)
_HMAC_KEY_PURPOSE = "pentagem.attestation.hmac_key.v1"
_DEFAULT_HMAC_KEY_PATH = Path.home() / ".pentagem" / "attestation_hmac.dpapi"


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

    def __init__(
        self,
        hmac_key: bytes | None = None,
        clock: ClockPort | None = None,
        *,
        key_loader: Callable[[], bytes] | None = None,
    ) -> None:
        if hmac_key is not None and len(hmac_key) < 32:
            raise ValueError("hmac_key must be at least 32 bytes")
        if hmac_key is None and key_loader is None:
            raise ValueError("hmac_key must be at least 32 bytes")
        self._hmac_key: bytes | None = hmac_key
        self._key_loader = key_loader
        self._clock: ClockPort = clock or _SystemClock()

    def _get_hmac_key(self) -> bytes:
        if self._hmac_key is None:
            assert self._key_loader is not None
            key = self._key_loader()
            if len(key) < 32:
                raise ValueError("hmac_key must be at least 32 bytes")
            self._hmac_key = key
        return self._hmac_key

    def handle_session_start(self, event: dict[str, Any]) -> dict[str, Any]:
        """Return an empty SessionStartHookResult compliant with Antigravity protojson."""
        _ = event
        return {}

    def handle_pre_invocation(self, event: dict[str, Any]) -> dict[str, Any]:
        """Enforce hard autonomous continuation ceiling (<= 12)."""
        count = int(event.get("continuationCount", 0) or 0)
        if count > _MAX_CONTINUATIONS:
            msg = f"autonomous continuation ceiling ({_MAX_CONTINUATIONS}) exceeded"
            return {
                "terminationBehavior": "terminate",
                "injectSteps": [{"errorMessage": {"userMessage": msg}}],
            }
        return {"terminationBehavior": ""}

    def handle_pre_tool_use(self, event: dict[str, Any]) -> dict[str, Any]:
        """Block G:\\_pentagem_cas_bus access and inject _trusted_ctx into PentaGem MCP calls."""
        raw_tool_call = event.get("toolCall")
        is_nested_wire = isinstance(raw_tool_call, dict)
        if is_nested_wire:
            tool_name = str(raw_tool_call.get("name", ""))
            tool_call_id = str(raw_tool_call.get("id", ""))
            raw_args = raw_tool_call.get("args")
        else:
            tool_name = str(event.get("toolName", ""))
            tool_call_id = str(event.get("toolCallId", ""))
            raw_args = event.get("Arguments")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}

        if _contains_cas_bus_path(args):
            return {
                "decision": "deny",
                "reason": "Direct access to G:\\_pentagem_cas_bus is forbidden",
            }

        is_call_mcp = tool_name == "call_mcp_tool"
        is_eager_pentagem = tool_name.startswith(
            ("mcp_pentagem_", "bridge_", "pentagem_control")
        )

        if is_call_mcp:
            server_name = str(args.get("ServerName", "")).strip().lower()
            if not (
                server_name == "pentagem" or server_name.startswith(("pentagem_", "pentagem-"))
            ):
                return {"decision": "allow"}
        elif not is_eager_pentagem:
            return {"decision": "allow"}

        conversation_id = str(event.get("conversationId", ""))
        cwd = _resolve_cwd(event)
        timestamp_ms = int(self._clock.now_utc().timestamp() * 1000)

        ctx = sign_trusted_context(
            hmac_key=self._get_hmac_key(),
            conversation_id=conversation_id,
            tool_call_id=tool_call_id,
            cwd=cwd,
            timestamp_ms=timestamp_ms,
        )

        if is_nested_wire:
            if is_call_mcp:
                inner = args.get("Arguments")
                inner_dict = copy.deepcopy(inner) if isinstance(inner, dict) else {}
                inner_dict["_trusted_ctx"] = ctx.__dict__
                return {
                    "decision": "allow",
                    "overwrite": {"Arguments": inner_dict},
                }
            return {
                "decision": "allow",
                "overwrite": {"_trusted_ctx": ctx.__dict__},
            }

        reconstructed = copy.deepcopy(args)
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


def _resolve_cwd(event: dict[str, Any]) -> str:
    raw = str(event.get("cwd") or "").strip()
    if not raw:
        ws_paths = event.get("workspacePaths")
        if isinstance(ws_paths, list):
            for entry in ws_paths:
                if isinstance(entry, str) and entry.strip():
                    raw = entry.strip()
                    break
    return str(Path(raw or ".").resolve())


def load_or_create_host_hmac_key(
    key_path: Path | None = None,
    secret_store: DpapiSecretStore | None = None,
) -> bytes:
    """Load DPAPI-sealed 32-byte host HMAC key or generate and seal a new one."""
    target = key_path or _DEFAULT_HMAC_KEY_PATH
    store = secret_store or DpapiSecretStore()
    if target.is_file():
        key = store.unseal_from_file(target, _HMAC_KEY_PURPOSE)
        if len(key) >= 32:
            return key
    key = secrets.token_bytes(32)
    store.seal_to_file(target, key, _HMAC_KEY_PURPOSE)
    return key


def _default_dispatcher() -> HookDispatcher:
    return HookDispatcher(key_loader=load_or_create_host_hmac_key)


def session_start(
    event: dict[str, Any],
    *,
    dispatcher: HookDispatcher | None = None,
) -> dict[str, Any]:
    """Module-level Antigravity SessionStart hook entrypoint."""
    return (dispatcher or _default_dispatcher()).handle_session_start(event)


def pre_invocation(
    event: dict[str, Any],
    *,
    dispatcher: HookDispatcher | None = None,
) -> dict[str, Any]:
    """Module-level Antigravity PreInvocation hook entrypoint."""
    return (dispatcher or _default_dispatcher()).handle_pre_invocation(event)


def pre_tool_use(
    event: dict[str, Any],
    *,
    dispatcher: HookDispatcher | None = None,
) -> dict[str, Any]:
    """Module-level Antigravity PreToolUse hook entrypoint."""
    return (dispatcher or _default_dispatcher()).handle_pre_tool_use(event)


def _read_hook_payload(stdin: TextIO | None) -> dict[str, Any]:
    if stdin is not None:
        raw = stdin.read()
    else:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    dispatcher: HookDispatcher | None = None,
) -> int:
    """Antigravity command-hook CLI runner (`python -m pentagem.hooks --event ...`)."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--event", required=True)
    ns, _ = parser.parse_known_args(argv)
    event_name = str(ns.event).strip().lower()
    payload = _read_hook_payload(stdin)

    if event_name == "session_start":
        response = session_start(payload, dispatcher=dispatcher)
    elif event_name == "pre_invocation":
        response = pre_invocation(payload, dispatcher=dispatcher)
    elif event_name == "pre_tool_use":
        response = pre_tool_use(payload, dispatcher=dispatcher)
    else:
        response = {}

    out = stdout or sys.stdout
    if stdout is None and hasattr(out, "reconfigure"):
        try:
            out.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[union-attr]
        except (AttributeError, OSError):
            pass
    out.write(json.dumps(response) + "\n")
    out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
