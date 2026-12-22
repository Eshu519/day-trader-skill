#!/usr/bin/env python3
"""Clear today's trading cache so you can test a new scenario from a fresh state.

Removes/resets:
  - trader/plan.json          (exit plan)
  - trader/orders.json        (proposed orders)
  - trader/state/traded_today.json  (same-day cooldown list)
  - trader/state/auto.json    (loop log)
  - trader/prices.json        (broker LTP cache)

Usage:
    python3 scripts/clear_today_cache.py
"""
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRADER = os.path.join(ROOT, "trader")
STATE = os.path.join(TRADER, "state")

FILES_TO_RESET = {
    os.path.join(TRADER, "plan.json"): {},
    os.path.join(TRADER, "orders.json"): {"orders": []},
    os.path.join(STATE, "traded_today.json"): {},
    os.path.join(STATE, "auto.json"): None,
    os.path.join(TRADER, "prices.json"): {},
}


def main():
    os.makedirs(STATE, exist_ok=True)
    for path, default in FILES_TO_RESET.items():
        if default is None:
            # Delete the file entirely
            if os.path.exists(path):
                os.remove(path)
                print(f"Removed {path}")
            else:
                print(f"Not present: {path}")
        else:
            # Reset to default content
            with open(path, "w") as f:
                json.dump(default, f, indent=2)
                f.write("\n")
            print(f"Reset {path} -> {json.dumps(default)}")

    print("\nCache cleared. You can start a fresh trading scenario.")


if __name__ == "__main__":
    main()
