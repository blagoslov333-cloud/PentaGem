"""Colab Quota Telemetry, Measured Burn-Rate Registry, and 90-Day FIFO Expiry Pacing."""

from __future__ import annotations

import calendar
import json
import os
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pentagem.ports import ClockPort

DEFAULT_MONTHLY_GRANT_CU = 2000.0
DEFAULT_RESERVE_RATIO = 0.15
DEFAULT_EXPIRY_WINDOW_DAYS = 90
DEFAULT_BILLING_DAY = 16


@dataclass(frozen=True)
class ColabRateSpec:
    """Measured or reference CU/hr consumption rate for a Colab runtime spec."""

    tier: str
    variant: str
    accelerator: str
    shape: str
    cu_per_hour: float | None
    verified: bool
    source: str


# Live account measurements captured 2026-12-19 via GET /tun/m/ccu-info?authuser=0
# while holding each runtime briefly on SUBSCRIPTION_TIER_PRO_PLUS (Google AI Ultra 20x).
# Tiers marked verified=False were capacity-exhausted, timed out, or unprobed and MUST
# be surfaced as uncertain rather than treated as guaranteed billing rates.
MEASURED_CU_RATES: dict[str, ColabRateSpec] = {
    "CPU": ColabRateSpec(
        tier="CPU",
        variant="VARIANT_CPU",
        accelerator="NONE",
        shape="SHAPE_STANDARD",
        cu_per_hour=0.08,
        verified=True,
        source="live_ccu_info_2026-12-19",
    ),
    "CPU_HIGHMEM": ColabRateSpec(
        tier="CPU_HIGHMEM",
        variant="VARIANT_CPU",
        accelerator="NONE",
        shape="SHAPE_HIGHMEM",
        cu_per_hour=0.26,
        verified=True,
        source="live_ccu_info_2026-12-19",
    ),
    "T4": ColabRateSpec(
        tier="T4",
        variant="VARIANT_GPU",
        accelerator="T4",
        shape="SHAPE_STANDARD",
        cu_per_hour=1.32,
        verified=True,
        source="live_ccu_info_2026-12-19",
    ),
    "T4_HIGHMEM": ColabRateSpec(
        tier="T4_HIGHMEM",
        variant="VARIANT_GPU",
        accelerator="T4",
        shape="SHAPE_HIGHMEM",
        cu_per_hour=None,
        verified=False,
        source="unprobed_eligible_2026-12-19",
    ),
    "L4": ColabRateSpec(
        tier="L4",
        variant="VARIANT_GPU",
        accelerator="L4",
        shape="SHAPE_STANDARD",
        cu_per_hour=2.73,
        verified=True,
        source="live_ccu_info_2026-12-19",
    ),
    "A100": ColabRateSpec(
        tier="A100",
        variant="VARIANT_GPU",
        accelerator="A100",
        shape="SHAPE_STANDARD",
        cu_per_hour=9.59,
        verified=True,
        source="live_ccu_info_2026-12-19",
    ),
    "A100_HIGHMEM": ColabRateSpec(
        tier="A100_HIGHMEM",
        variant="VARIANT_GPU",
        accelerator="A100",
        shape="SHAPE_HIGHMEM",
        cu_per_hour=None,
        verified=False,
        source="unprobed_eligible_2026-12-19",
    ),
    "G4": ColabRateSpec(
        tier="G4",
        variant="VARIANT_GPU",
        accelerator="G4",
        shape="SHAPE_STANDARD",
        cu_per_hour=12.35,
        verified=True,
        source="live_ccu_info_2026-12-19",
    ),
    "H100": ColabRateSpec(
        tier="H100",
        variant="VARIANT_GPU",
        accelerator="H100",
        shape="SHAPE_STANDARD",
        cu_per_hour=17.92,
        verified=False,
        source="prior_reference_unverified_capacity_exhausted_2026-12-19",
    ),
    "V5E1": ColabRateSpec(
        tier="V5E1",
        variant="VARIANT_TPU",
        accelerator="V5E1",
        shape="SHAPE_STANDARD",
        cu_per_hour=None,
        verified=False,
        source="unprobed_eligible_2026-12-19",
    ),
    "V6E1": ColabRateSpec(
        tier="V6E1",
        variant="VARIANT_TPU",
        accelerator="V6E1",
        shape="SHAPE_STANDARD",
        cu_per_hour=None,
        verified=False,
        source="unprobed_eligible_2026-12-19",
    ),
}


@dataclass(frozen=True)
class ColabQuotaSnapshot:
    """Persisted real Colab account quota snapshot (never fabricated)."""

    balance_cu: float
    captured_at_utc: str
    subscription_tier: str
    source: str
    consumption_rate_hourly: float = 0.0
    assignments_count: int = 0
    eligible_gpus: tuple[str, ...] = ()
    eligible_tpus: tuple[str, ...] = ()
    billing_day_of_month: int = DEFAULT_BILLING_DAY
    monthly_grant_cu: float = DEFAULT_MONTHLY_GRANT_CU
    expiry_window_days: int = DEFAULT_EXPIRY_WINDOW_DAYS

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["eligible_gpus"] = list(self.eligible_gpus)
        d["eligible_tpus"] = list(self.eligible_tpus)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ColabQuotaSnapshot:
        return cls(
            balance_cu=float(data["balance_cu"]),
            captured_at_utc=str(data["captured_at_utc"]),
            subscription_tier=str(data.get("subscription_tier", "UNKNOWN")),
            source=str(data.get("source", "cached_snapshot")),
            consumption_rate_hourly=float(data.get("consumption_rate_hourly", 0.0)),
            assignments_count=int(data.get("assignments_count", 0)),
            eligible_gpus=tuple(str(x) for x in (data.get("eligible_gpus") or ())),
            eligible_tpus=tuple(str(x) for x in (data.get("eligible_tpus") or ())),
            billing_day_of_month=int(data.get("billing_day_of_month", DEFAULT_BILLING_DAY)),
            monthly_grant_cu=float(data.get("monthly_grant_cu", DEFAULT_MONTHLY_GRANT_CU)),
            expiry_window_days=int(data.get("expiry_window_days", DEFAULT_EXPIRY_WINDOW_DAYS)),
        )


@dataclass(frozen=True)
class ExpiryPacingPlan:
    """90-day FIFO rolling expiry pacing envelope derived from a real CU balance."""

    balance_cu: float
    monthly_grant_cu: float
    reserve_floor_cu: float
    spendable_cu: float
    estimated_expiring_tranche_cu: float
    days_to_next_renewal: int
    next_renewal_date: str
    steady_daily_cu_budget: float
    expiry_clearing_daily_cu_target: float
    recommended_daily_cu_budget: float
    expiry_risk: bool


def normalize_tier_name(tier: str) -> str:
    """Normalize a Colab accelerator/shape tier name to canonical uppercase."""
    clean = str(tier or "CPU").strip().upper().replace("-", "_")
    if clean in {"NONE", "DEFAULT", "CPU_STD", "CPU_STANDARD"}:
        return "CPU"
    if clean in {"T4_STD", "T4_STANDARD"}:
        return "T4"
    if clean in {"L4_STD", "L4_STANDARD"}:
        return "L4"
    if clean in {"G4_STD", "G4_STANDARD"}:
        return "G4"
    if clean in {"A100_STD", "A100_STANDARD"}:
        return "A100"
    if clean in {"H100_STD", "H100_STANDARD"}:
        return "H100"
    if clean in {"V5E1_STD", "V5E_1", "TPU_V5E1"}:
        return "V5E1"
    if clean in {"V6E1_STD", "V6E_1", "TPU_V6E1"}:
        return "V6E1"
    return clean


def estimate_cu_cost(tier: str, elapsed_sec: float) -> tuple[float, float | None, bool]:
    """Return (estimated_cu, cu_per_hour, rate_verified) for a runtime duration."""
    norm = normalize_tier_name(tier)
    spec = MEASURED_CU_RATES.get(norm)
    if spec is None or spec.cu_per_hour is None:
        return 0.0, None, False
    hours = max(0.0, float(elapsed_sec)) / 3600.0
    return round(hours * spec.cu_per_hour, 6), spec.cu_per_hour, spec.verified


def parse_ccu_info_payload(raw_text: str) -> dict[str, Any]:
    """Parse Google Colab /tun/m/ccu-info XSSI-prefixed JSPB array response."""
    text = raw_text.strip()
    if text.startswith(")]}'"):
        text = text.split("\n", 1)[1] if "\n" in text else text[4:]
    arr = json.loads(text)
    if not isinstance(arr, list) or len(arr) < 3:
        raise ValueError(f"Unexpected ccu-info payload shape: {type(arr).__name__}")
    balance = float(arr[0]) if arr[0] is not None else 0.0
    rate = float(arr[1]) if arr[1] is not None else 0.0
    assignments = int(arr[2]) if arr[2] is not None else 0
    eligible_gpus = tuple(str(x) for x in (arr[3] or ())) if len(arr) > 3 else ()
    ineligible_gpus = tuple(str(x) for x in (arr[4] or ())) if len(arr) > 4 else ()
    eligible_tpus = tuple(str(x) for x in (arr[6] or ())) if len(arr) > 6 else ()
    return {
        "balance_cu": balance,
        "consumption_rate_hourly": rate,
        "assignments_count": assignments,
        "eligible_gpus": eligible_gpus,
        "ineligible_gpus": ineligible_gpus,
        "eligible_tpus": eligible_tpus,
    }


def _next_renewal_date(today: date, billing_day: int) -> date:
    day = max(1, min(28, int(billing_day)))
    if today.day < day:
        return date(today.year, today.month, day)
    next_month = today.month + 1
    next_year = today.year
    if next_month > 12:
        next_month = 1
        next_year += 1
    max_day = calendar.monthrange(next_year, next_month)[1]
    return date(next_year, next_month, min(day, max_day))


def compute_expiry_pacing(
    *,
    balance_cu: float,
    now_utc: datetime,
    billing_day_of_month: int = DEFAULT_BILLING_DAY,
    monthly_grant_cu: float = DEFAULT_MONTHLY_GRANT_CU,
    reserve_ratio: float = DEFAULT_RESERVE_RATIO,
) -> ExpiryPacingPlan:
    """Compute a 90-day FIFO expiry-aware daily CU budget that respects the 15% floor.

    Under Colab's 90-day expiration policy, any balance exceeding ``2 * monthly_grant_cu``
    belongs to the oldest 30-day tranche and will expire at the next renewal boundary
    unless consumed first (FIFO).
    """
    renewal = _next_renewal_date(now_utc.date(), billing_day_of_month)
    days_left = max(1, (renewal - now_utc.date()).days)
    reserve_floor = round(monthly_grant_cu * reserve_ratio, 4)
    spendable = max(0.0, balance_cu - reserve_floor)
    # Units above two fresh monthly grants sit in the 61..90 day expiry tranche.
    expiring_tranche = max(0.0, balance_cu - (2.0 * monthly_grant_cu))
    steady_daily = round(spendable / float(days_left), 4)
    clearing_daily = round(expiring_tranche / float(days_left), 4)
    recommended_daily = round(max(clearing_daily, min(spendable, monthly_grant_cu) / 30.0), 4)
    if spendable <= 0.0:
        recommended_daily = 0.0
    return ExpiryPacingPlan(
        balance_cu=round(balance_cu, 4),
        monthly_grant_cu=monthly_grant_cu,
        reserve_floor_cu=reserve_floor,
        spendable_cu=round(spendable, 4),
        estimated_expiring_tranche_cu=round(expiring_tranche, 4),
        days_to_next_renewal=days_left,
        next_renewal_date=renewal.isoformat(),
        steady_daily_cu_budget=steady_daily,
        expiry_clearing_daily_cu_target=clearing_daily,
        recommended_daily_cu_budget=recommended_daily,
        expiry_risk=expiring_tranche > 0.0,
    )


def save_quota_snapshot(path: Path, snapshot: ColabQuotaSnapshot) -> Path:
    """Persist a ColabQuotaSnapshot atomically via os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(snapshot.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)
    return path


def load_quota_snapshot(path: Path) -> ColabQuotaSnapshot | None:
    """Load the persisted ColabQuotaSnapshot if present and valid, else None."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or "balance_cu" not in raw:
            return None
        return ColabQuotaSnapshot.from_dict(raw)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def fetch_live_ccu_info_via_cdp(
    cdp_client: Any,
    *,
    clock: ClockPort | None = None,
    subscription_tier: str = "SUBSCRIPTION_TIER_PRO_PLUS",
    billing_day_of_month: int = DEFAULT_BILLING_DAY,
    monthly_grant_cu: float = DEFAULT_MONTHLY_GRANT_CU,
) -> ColabQuotaSnapshot:
    """Fetch live Colab CU balance over zero-TCP CDP without creating any runtime."""
    import time

    from pentagem.adapters_cdp import _background_cdp_tab, _eval_cdp_js

    now = clock.now_utc() if clock is not None else datetime.now(UTC)
    with _background_cdp_tab(cdp_client, "https://colab.research.google.com/signup") as (
        _tid,
        sid,
    ):
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            ready = _eval_cdp_js(
                cdp_client,
                sid,
                '({ok: location.origin === "https://colab.research.google.com" '
                '&& document.readyState === "complete"})',
                timeout_sec=10.0,
            )
            if isinstance(ready, dict) and ready.get("ok"):
                break
            time.sleep(0.5)
        js = (
            "(async () => {"
            '  const url = "https://colab.research.google.com/tun/m/ccu-info?authuser=0";'
            '  const r = await fetch(url, {'
            '    method: "GET", credentials: "include", headers: {"X-Colab-Tunnel": "Google"}'
            "  });"
            "  return {status: r.status, text: await r.text()};"
            "})()"
        )
        raw_res = _eval_cdp_js(cdp_client, sid, js, timeout_sec=20.0)
        val = (
            raw_res["result"]["value"]
            if isinstance(raw_res, dict)
            and isinstance(raw_res.get("result"), dict)
            and "value" in raw_res["result"]
            else raw_res
        )
        if not isinstance(val, dict) or int(val.get("status", 0)) != 200:
            raise RuntimeError(f"Live Colab ccu-info fetch failed: {val!r}")
        parsed = parse_ccu_info_payload(str(val.get("text", "")))
        return ColabQuotaSnapshot(
            balance_cu=parsed["balance_cu"],
            captured_at_utc=now.isoformat(),
            subscription_tier=subscription_tier,
            source="live_ccu_info",
            consumption_rate_hourly=parsed["consumption_rate_hourly"],
            assignments_count=parsed["assignments_count"],
            eligible_gpus=parsed["eligible_gpus"],
            eligible_tpus=parsed["eligible_tpus"],
            billing_day_of_month=billing_day_of_month,
            monthly_grant_cu=monthly_grant_cu,
        )


def rates_table_dict() -> dict[str, dict[str, Any]]:
    """Return JSON-serializable measured/reference CU/hr rates for all known specs."""
    return {k: asdict(v) for k, v in MEASURED_CU_RATES.items()}
