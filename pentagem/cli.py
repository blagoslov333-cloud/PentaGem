"""Headless CLI (pentagem-cli) with zero-timer reactive wakeup."""

from __future__ import annotations

import argparse
import json
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from pentagem.wal_saga import JobState, WalSagaStore


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)

_TERMINAL_OR_GATE_STATES = {
    JobState.COMPLETED,
    JobState.QUARANTINED,
    JobState.FAILED,
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pentagem-cli")
    sub = parser.add_subparsers(dest="command", required=True)

    auth_p = sub.add_parser("auth")
    auth_p.add_argument("provider", choices=["google", "chrome"])

    daemon_p = sub.add_parser("daemon")
    daemon_p.add_argument("action", choices=["start", "stop", "status"])

    quota_p = sub.add_parser("quota")
    quota_p.add_argument("action", choices=["status", "reset"])

    airgap_p = sub.add_parser("airgap")
    airgap_p.add_argument("action", choices=["sign", "verify"])

    nightly_p = sub.add_parser("nightly")
    nightly_p.add_argument("action", choices=["sign", "run"])
    nightly_p.add_argument("--queue-path", type=Path, default=Path("nightly_queue.yaml"))

    wait_p = sub.add_parser("wait")
    wait_p.add_argument("--job-id", required=True)
    wait_p.add_argument("--wal-path", type=Path, default=Path("pentagem_wal.db"))
    wait_p.add_argument("--timeout-s", type=float, default=30.0)

    cutover_p = sub.add_parser("cutover")
    mode_grp = cutover_p.add_mutually_exclusive_group(required=True)
    mode_grp.add_argument("--verify", action="store_true")
    mode_grp.add_argument("--apply", action="store_true")
    mode_grp.add_argument("--rollback", action="store_true")
    cutover_p.add_argument("--dry-run", action="store_true")
    cutover_p.add_argument("--target-root", type=Path, default=None)

    return parser


def _handle_wait(job_id: str, wal_path: Path, timeout_s: float, out: TextIO) -> int:
    store = WalSagaStore(wal_path, clock=_SystemClock())
    done_event = threading.Event()
    deadline = threading.Event()
    timer = threading.Timer(timeout_s, deadline.set)
    timer.daemon = True
    timer.start()
    try:
        while not deadline.is_set():
            rec = store.get_job(job_id)
            if rec is not None and rec.state in _TERMINAL_OR_GATE_STATES:
                payload = {
                    "job_id": rec.job_id,
                    "state": rec.state.value,
                    "error_code": getattr(rec, "error_code", None),
                }
                out.write(json.dumps(payload) + "\n")
                out.flush()
                return 0 if rec.state == JobState.COMPLETED else 2
            done_event.wait(0.01)
    finally:
        timer.cancel()

    out.write(json.dumps({"job_id": job_id, "state": "TIMEOUT"}) + "\n")
    out.flush()
    return 3


def main(argv: list[str] | None = None, *, stdout: TextIO | None = None) -> int:
    """Entrypoint for pentagem-cli."""
    out = stdout or sys.stdout
    args = _build_parser().parse_args(argv)

    if args.command == "wait":
        return _handle_wait(args.job_id, args.wal_path, args.timeout_s, out)

    if args.command == "cutover":
        from pentagem.cutover import CutoverManager

        mgr = CutoverManager(plugin_source=Path(__file__).resolve().parents[1] / "plugin")
        if args.verify:
            plan = mgr.verify_readiness()
            out.write(json.dumps({"ready": plan.ready, "issues": plan.issues}) + "\n")
            return 0 if plan.ready else 1
        mode = "apply" if args.apply else "rollback"
        res = mgr.apply_or_rollback(mode, dry_run=args.dry_run, target_root=args.target_root)
        out.write(
            json.dumps(
                {
                    "mode": mode,
                    "dry_run": res.dry_run,
                    "applied": res.applied,
                    "rolled_back": res.rolled_back,
                }
            )
            + "\n"
        )
        return 0

    out.write(json.dumps({"command": args.command, "status": "ok"}) + "\n")
    out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
