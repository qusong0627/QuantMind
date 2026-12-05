"""构建 PIT 股票宇宙（P1）。

用法：
  python backend/scripts/build_pit_universe.py \
    --quantdb-dir /data/quantdb \
    --liquid-amount20 5000 \
    --new-listing-days 120
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from backend.shared.training.pit_universe import build_pit_universe  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description="Build QuantMind PIT universe")
    ap.add_argument("--quantdb-dir", default="/data/quantdb")
    ap.add_argument("--out-dir", default="")
    ap.add_argument("--liquid-amount20", type=float, default=5000.0,
                    help="20日均成交额门槛，单位万元（daily_forward.amount 口径）")
    ap.add_argument("--new-listing-days", type=int, default=120)
    args = ap.parse_args()
    audit = build_pit_universe(
        args.quantdb_dir,
        args.out_dir or None,
        liquid_amount20=args.liquid_amount20,
        new_listing_days=args.new_listing_days,
    )
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
