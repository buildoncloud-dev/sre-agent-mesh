#!/usr/bin/env python
"""CLI for the fault injector.

    python scripts/fault.py inject --scenario oom-kill
    python scripts/fault.py wait   --scenario oom-kill
    python scripts/fault.py reset
    python scripts/fault.py status
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mesh import faults  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="inject or clear a fault in the kind cluster")
    parser.add_argument("action", choices=["inject", "reset", "wait", "status"])
    parser.add_argument("--scenario", default="oom-kill", choices=faults.SCENARIO_KINDS)
    parser.add_argument("--value", type=int, default=None, help="override the fault magnitude")
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()

    if args.action == "inject":
        print(json.dumps(faults.inject(args.scenario, args.value), indent=2))
    elif args.action == "wait":
        print(json.dumps(faults.wait_for_symptom(args.scenario, args.timeout), indent=2, default=str))
    elif args.action == "reset":
        faults.reset()
        baseline = faults.wait_healthy(args.timeout)
        print(json.dumps({"reset": True, "baseline": baseline}, indent=2, default=str))
    else:
        print(json.dumps({"pods": faults.pod_snapshot()}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
