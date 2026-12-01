#!/usr/bin/env python3
"""券商对账单（通达信「对帐单查询」导出）→ 平台 ``trades`` 表回灌。

背景（2026-12-01）：PG 卷被删，``trades`` 只剩当日；券商对账单文件在 NAS 上完整。
本脚本把对账单成交行回灌进 ``trades``（账户级；``orders.agent`` 无法从对账单恢复，
agent 归属字段留空，成交归属查询依赖后续补录）。

格式：GBK 编码、制表符分隔、每格 ``="..."`` 包裹（通达信导出标准形）。
幂等：``exchange_trade_id = "stmt-<流水号>"``，已存在则跳过（可重跑）。
非成交行（红利转入等）自动跳过。

用法（容器内）::

    docker exec quantmind python3 backend/scripts/import_statement_trades.py \\
        --file /data/import_stmt1.xls            # dry-run，只打印
    docker exec quantmind python3 backend/scripts/import_statement_trades.py \\
        --file /data/import_stmt1.xls --apply    # 写库

退出码: 0 成功；2 参数/文件错误。
"""
from __future__ import annotations

import argparse
import sys
import uuid
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SIDE_MAP = {"买入": "buy", "卖出": "sell"}
ACTION_MAP = {"buy": "OPEN", "sell": "CLOSE"}
_EXPORT_PREFIX = "stmt-"


def _cells(line: str) -> list[str]:
    return [c.replace('="', "").replace('"', "").strip() for c in line.split("\t")]


def parse_statement(path: Path) -> tuple[list[str], list[dict]]:
    """→ (header, rows)。rows 只保留买入/卖出成交行。"""
    text = path.read_bytes().decode("gbk", "replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise SystemExit(f"空文件: {path}")
    header = _cells(lines[0])
    idx = {name: i for i, name in enumerate(header)}
    need = ("流水号", "成交日期", "成交时间", "证券代码", "证券名称", "业务名称",
            "成交价格", "成交数量", "成交金额", "手续费", "委托编号")
    missing = [k for k in need if k not in idx]
    if missing:
        raise SystemExit(f"缺少列: {missing}；表头={header}")

    out: list[dict] = []
    for ln in lines[1:]:
        c = _cells(ln)
        if len(c) <= idx["备注"]:
            continue
        biz = c[idx["业务名称"]]
        side = SIDE_MAP.get(biz)
        if not side:
            continue  # 红利转入/分红等非成交行
        try:
            ts = datetime.strptime(
                f"{c[idx['成交日期']]} {c[idx['成交时间']].zfill(6)}", "%Y%m%d %H%M%S")
            price = float(c[idx["成交价格"]])
            qty = float(c[idx["成交数量"]])
        except (ValueError, IndexError):
            continue
        fee = float(c[idx["手续费"]] or 0)
        amount = float(c[idx["成交金额"]] or 0) or price * qty
        out.append({
            "seq": c[idx["流水号"]],
            "ts": ts,
            "code": c[idx["证券代码"]],
            "name": c[idx["证券名称"]],
            "side": side,
            "price": price,
            "qty": qty,
            "amount": amount,
            "fee": fee,
            "order_no": c[idx["委托编号"]],
        })
    return header, out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="对账单成交回灌 trades（幂等）")
    ap.add_argument("--file", required=True, help="对账单 .xls（GBK TSV）路径")
    ap.add_argument("--apply", action="store_true", help="实际写库（默认 dry-run）")
    args = ap.parse_args(argv)

    path = Path(args.file)
    if not path.is_file():
        raise SystemExit(f"文件不存在: {path}")
    _, rows = parse_statement(path)
    if not rows:
        raise SystemExit("没有识别到成交行（业务名称需为 买入/卖出）")

    from backend.shared.stock_utils import StockCodeUtil

    import os

    import psycopg2
    conn = psycopg2.connect(
        host=os.getenv("DB_HOST", "db"),
        port=int(os.getenv("DB_PORT", "5432")),
        user=os.getenv("DB_USER", "quantmind"),
        password=os.getenv("DB_PASSWORD", ""),
        dbname=os.getenv("DB_NAME", "quantmind"),
    )
    user_id = os.getenv("QM_DECISION_ACCOUNT_USER_ID", "") or "10000001"
    if user_id in ("00000001", ""):
        user_id = "10000001"

    dates = sorted({r["ts"].date().isoformat() for r in rows})
    print(f"[解析] {path.name}: {len(rows)} 条成交，{dates[0]} → {dates[-1]}，"
          f"买 {sum(1 for r in rows if r['side']=='buy')} / "
          f"卖 {sum(1 for r in rows if r['side']=='sell')}")
    # 按委托编号聚合：对账单一行 = 一笔成交（可能是同一委托的部分成交），
    # orders 表按委托建一行（quantity=各笔合计，average_price=成交额加权）。
    groups: dict[str, list[dict]] = {}
    for r in rows:
        key = r["order_no"] or f"fill-{r['seq']}"
        groups.setdefault(key, []).append(r)

    def _sym(code: str) -> str:
        return StockCodeUtil.to_suffix(code) if "." not in code else code

    orders_new = trades_new = trades_skip = 0
    try:
        with conn, conn.cursor() as cur:
            for order_no, items in groups.items():
                first = items[0]
                sym = _sym(first["code"])
                qty = sum(i["qty"] for i in items)
                amt = sum(i["amount"] for i in items)
                fee = sum(i["fee"] for i in items)
                avg = (amt / qty) if qty else first["price"]
                ts0, ts1 = min(i["ts"] for i in items), max(i["ts"] for i in items)
                oid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"stmt-order-{order_no}"))
                cur.execute(
                    "select 1 from orders where exchange_order_id = %s "
                    "and remarks = '对账单回灌(20261201)' limit 1", (order_no,))
                if not cur.fetchone():
                    orders_new += 1
                    if args.apply:
                        cur.execute(
                            """
                            insert into orders (order_id, tenant_id, user_id, portfolio_id,
                                symbol, symbol_name, side, trade_action, position_side,
                                is_margin_trade, order_type, trading_mode, status,
                                quantity, filled_quantity, price, average_price,
                                order_value, filled_value, commission,
                                submitted_at, filled_at, exchange_order_id, agent,
                                remarks, version)
                            values (%s, 'default', %s, 0, %s, %s, %s, %s, 'LONG',
                                false, 'limit', 'REAL', 'filled',
                                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '',
                                '对账单回灌(20261201)', 1)
                            """,
                            (oid, user_id, sym, first["name"], first["side"],
                             ACTION_MAP[first["side"]], qty, qty, avg, avg, amt, amt,
                             fee, ts0, ts1, order_no),
                        )
                for r in items:
                    ext = f"{_EXPORT_PREFIX}{r['seq']}"
                    cur.execute(
                        "select 1 from trades where exchange_trade_id = %s limit 1", (ext,))
                    if cur.fetchone():
                        trades_skip += 1
                        continue
                    trades_new += 1
                    if not args.apply:
                        continue
                    cur.execute(
                        """
                        insert into trades (trade_id, order_id, tenant_id, user_id, portfolio_id,
                            symbol, symbol_name, side, trade_action, position_side, is_margin_trade,
                            trading_mode, quantity, price, trade_value, commission, stamp_duty,
                            transfer_fee, total_fee, executed_at, exchange_trade_id, exchange_name,
                            remarks)
                        values (%s, %s, 'default', %s, 0, %s, %s, %s, %s, 'LONG', false,
                            'REAL', %s, %s, %s, %s, 0, 0, %s, %s, %s, 'tdx_bridge', %s)
                        """,
                        (str(uuid.uuid5(uuid.NAMESPACE_URL, ext)), oid, user_id, sym,
                         r["name"], r["side"], ACTION_MAP[r["side"]], r["qty"], r["price"],
                         r["amount"], r["fee"], r["fee"], r["ts"], ext, "对账单回灌(20261201)"),
                    )
            if args.apply:
                conn.commit()
    finally:
        conn.close()
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] 委托 {len(groups)} 组（新增 {orders_new}），"
          f"成交新增 {trades_new} 条，跳过(已存在) {trades_skip} 条")
    if not args.apply:
        print("确认无误后加 --apply 写库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
