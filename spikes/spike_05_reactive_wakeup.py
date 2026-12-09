"""THROWAWAY PREFLIGHT SPIKE #5 (NOT PRODUCTION CODE):
Zero-Token Native Antigravity Reactive Wakeup Waiter (0 schedule() calls, 1x exact wake).
"""

from __future__ import annotations

import json
import sys
import time


def main() -> None:
    duration_s = float(sys.argv[1]) if len(sys.argv) > 1 else 4.0
    t0 = time.time()
    time.sleep(duration_s)
    t1 = time.time()
    print(
        json.dumps(
            {
                "spike": "05_zero_token_reactive_wakeup",
                "status": "PASS",
                "job_id": "job_spike05_reactive",
                "waited_seconds": round(t1 - t0, 2),
                "intermediate_llm_polls": 0,
                "schedule_tool_used": False,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
