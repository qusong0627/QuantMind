"""QMT 直调 CLI：``http`` / ``rpc`` 两条通道，JSON 入 JSON 出。

    python -m backend.scripts.qmt_api.cli http get_full_tick '{"codes":["600519.SH"]}'
    python -m backend.scripts.qmt_api.cli rpc  get_divid_factors '{"stock_code":"600519.SH"}'
"""

from __future__ import annotations

import argparse
import json
import sys

from .client import QmtError, client
from .probe import _describe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QMT 数据面直调")
    parser.add_argument("transport", choices=("http", "rpc"))
    parser.add_argument("method")
    parser.add_argument("params", nargs="?", default="{}", help="JSON 字符串")
    parser.add_argument("--timeout", type=float, default=0)
    parser.add_argument("--raw", action="store_true", help="原样打印 result（不摘要）")
    args = parser.parse_args(argv)

    try:
        params = json.loads(args.params)
    except json.JSONDecodeError as exc:
        print(f"params 不是合法 JSON: {exc}", file=sys.stderr)
        return 2
    try:
        transport = client(args.transport, timeout=args.timeout or None)
        result = transport.call(args.method, params)
    except QmtError as exc:
        print(f"[{exc.code}] {exc}", file=sys.stderr)
        return 1

    if args.raw:
        print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    else:
        print(json.dumps(_describe(result), ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
