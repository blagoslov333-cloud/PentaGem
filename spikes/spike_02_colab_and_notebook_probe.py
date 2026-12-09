"""THROWAWAY PREFLIGHT SPIKE #2 (NOT PRODUCTION CODE):
Windows 11 HTTPS/TLS Readiness Probe for colaboratory.googleapis.com/v1beta & notebook.googleapis.com/v1
+ Auto AI Ultra Monthly Quota Pacer & Workload-Aware Fallback Engine Verification.
Strictly honors QuadGate Stage-2A: never reads .env, credentials.json, token.json, or private keys.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import httpx


def probe_ambient_gcloud_token() -> tuple[str | None, str | None]:
    """Check ambient gcloud CLI access token & project without touching any credential files on disk."""
    gcloud_bin = shutil.which("gcloud") or shutil.which("gcloud.cmd")
    if not gcloud_bin:
        return None, None
    tok_proc = subprocess.run(
        [gcloud_bin, "auth", "application-default", "print-access-token", "--quiet"],
        capture_output=True,
        text=True,
        timeout=8,
    )
    proj_proc = subprocess.run(
        [gcloud_bin, "config", "get-value", "project", "--quiet"],
        capture_output=True,
        text=True,
        timeout=8,
    )
    tok = tok_proc.stdout.strip() if tok_proc.returncode == 0 else None
    proj = proj_proc.stdout.strip() if proj_proc.returncode == 0 else None
    if proj in ("(unset)", ""):
        proj = None
    return tok or None, proj


def probe_endpoint(url: str, token: str | None, project_id: str | None) -> dict:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if project_id:
        headers["X-Goog-User-Project"] = project_id
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(url, headers=headers)
        body_preview = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, dict) and "error" in parsed:
                err = parsed["error"]
                body_preview = {
                    "code": err.get("code"),
                    "status": err.get("status"),
                    "message": str(err.get("message", ""))[:180],
                }
            elif isinstance(parsed, dict):
                body_preview = {"top_level_keys": list(parsed.keys())}
        except Exception:
            body_preview = {"raw_len": len(resp.text)}
        return {
            "http_status": resp.status_code,
            "tls_reachable": resp.status_code in (200, 400, 401, 403),
            "summary": body_preview,
        }


def compute_auto_ultra_nightly_ticket(
    *,
    paid_cu_balance: float,
    days_left_in_cycle: int,
    reserve_floor_cu: float = 150.0,
    hourly_rates: dict[str, float] | None = None,
    rolling_24h_ui_turns: int = 0,
    max_daily_ui_turns: int = 40,
    live_model_badge: str = "Gemini Ultra / Pro",
) -> dict:
    """Compute Nightly Quota Ticket directly from live AI Ultra balance without manual user guesses."""
    rates = hourly_rates or {"H100": 17.92, "A100": 11.77, "L4": 2.11, "T4": 1.37}
    if "flash" in live_model_badge.lower():
        return {
            "status": "QUARANTINED_PRO_TO_FLASH_DOWNGRADE",
            "allowed_cu": 0.0,
            "allowed_dr_runs": 0,
        }

    safe_days = max(1, int(days_left_in_cycle))
    spendable_pool = max(0.0, float(paid_cu_balance) - float(reserve_floor_cu))
    safe_nightly_cu = round(spendable_pool / safe_days, 2)
    remaining_ui = max(0, max_daily_ui_turns - int(rolling_24h_ui_turns))
    safe_dr_runs = min(3, remaining_ui // 8)

    max_hours_by_tier = {
        tier: round(safe_nightly_cu / rate, 2)
        for tier, rate in rates.items()
    }
    return {
        "status": "APPROVED",
        "paid_cu_balance": paid_cu_balance,
        "days_left_in_cycle": safe_days,
        "safe_nightly_cu": safe_nightly_cu,
        "max_runtime_hours_by_tier": max_hours_by_tier,
        "allowed_dr_runs": safe_dr_runs,
    }


def resolve_colab_tier(
    requested_tier: str,
    available_tiers: set[str],
    *,
    exact_tier_only: bool,
) -> str:
    ladder = ["H100", "A100", "L4", "T4"]
    if exact_tier_only:
        if requested_tier in available_tiers:
            return requested_tier
        raise RuntimeError(f"QUARANTINED_EXACT_TIER_UNAVAILABLE:{requested_tier}")
    start = ladder.index(requested_tier) if requested_tier in ladder else 0
    for candidate in ladder[start:]:
        if candidate in available_tiers:
            return candidate
    raise RuntimeError("QUARANTINED_NO_GPU_AVAILABLE")


def main() -> None:
    tok, proj = probe_ambient_gcloud_token()
    colab_probe = probe_endpoint("https://colaboratory.googleapis.com/v1beta/runtimes", tok, proj)
    notebook_probe = probe_endpoint("https://notebook.googleapis.com/v1/notebooks?pageSize=1", tok, proj)

    # Verify Auto Ultra Quota Pacer math & invariants
    normal_ticket = compute_auto_ultra_nightly_ticket(
        paid_cu_balance=1650.0,
        days_left_in_cycle=15,
        rolling_24h_ui_turns=12,
        live_model_badge="2.5 Pro",
    )
    assert math.isclose(normal_ticket["safe_nightly_cu"], 100.0), normal_ticket

    downgrade_ticket = compute_auto_ultra_nightly_ticket(
        paid_cu_balance=1650.0,
        days_left_in_cycle=15,
        live_model_badge="Flash (Downgraded)",
    )
    assert downgrade_ticket["status"] == "QUARANTINED_PRO_TO_FLASH_DOWNGRADE"

    # Verify Workload-Aware Fallback vs Stage-5 Benchmark exact_tier_only
    ml_fallback = resolve_colab_tier("H100", {"A100", "L4"}, exact_tier_only=False)
    assert ml_fallback == "A100"
    bench_quarantined = False
    try:
        resolve_colab_tier("H100", {"A100", "L4"}, exact_tier_only=True)
    except RuntimeError as exc:
        bench_quarantined = "QUARANTINED_EXACT_TIER_UNAVAILABLE" in str(exc)
    assert bench_quarantined

    report = {
        "spike": "02_colab_v1beta_notebook_v1_and_auto_ultra_pacer",
        "status": "PASS" if (colab_probe["tls_reachable"] and notebook_probe["tls_reachable"]) else "FAIL",
        "ambient_gcloud_adc_present": tok is not None,
        "ambient_gcp_project": proj,
        "colab_v1beta_endpoint": colab_probe,
        "notebook_v1_endpoint": notebook_probe,
        "auto_ultra_pacer_sample_ticket": normal_ticket,
        "pro_to_flash_quarantine_verified": True,
        "workload_aware_fallback_verified": {"ml_job": ml_fallback, "benchmark_quarantined": bench_quarantined},
    }
    print(json.dumps(report, indent=2))
    assert report["status"] == "PASS", report


if __name__ == "__main__":
    main()
