"""Verify .formal/invariants.lock SHA-256 parity and execute all 4 PVQ Triad specs."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK_PATH = ROOT / ".formal" / "invariants.lock"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _verify_spec(spec_rel: str) -> None:
    spec_path = ROOT / spec_rel
    mod_name = f"pvq_spec_{spec_path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, spec_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load spec module: {spec_rel}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)

    if hasattr(module, "pvq_solve"):
        ok, details = module.pvq_solve()
        if not ok:
            raise AssertionError(f"{spec_rel} pvq_solve failed: {details}")
        return

    if hasattr(module, "verify_triad"):
        module.verify_triad()
        return

    if hasattr(module, "non_vacuity_canary") and hasattr(module, "liveness_goals"):
        if not module.non_vacuity_canary():
            raise AssertionError(f"{spec_rel} non_vacuity_canary failed")
        if not module.liveness_goals():
            raise AssertionError(f"{spec_rel} liveness_goals failed")
        return

    raise RuntimeError(f"Unsupported PVQ spec entrypoint in {spec_rel}")


def main() -> int:
    if not LOCK_PATH.is_file():
        print(f"MISSING LOCKFILE: {LOCK_PATH}", file=sys.stderr)
        return 1

    lock_data = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    specs = lock_data.get("specs")
    if not isinstance(specs, dict) or not specs:
        print("EMPTY OR INVALID .formal/invariants.lock", file=sys.stderr)
        return 1

    for spec_rel, meta in sorted(specs.items()):
        spec_path = ROOT / spec_rel
        if not spec_path.is_file():
            print(f"MISSING SPEC: {spec_rel}", file=sys.stderr)
            return 1
        actual = _sha256_file(spec_path)
        expected = meta.get("sha256")
        if actual != expected:
            print(
                f"LOCK DRIFT: {spec_rel} expected={expected} actual={actual}",
                file=sys.stderr,
            )
            return 1
        _verify_spec(spec_rel)

    print(f"PVQ lock & Triad specs verified ({len(specs)}/4 PASS)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
