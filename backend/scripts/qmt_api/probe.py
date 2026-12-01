"""QMT 接口探测矩阵：逐方法打真实调用，核对字段是否与文档一致。

用法（容器内）：

    python -m backend.scripts.qmt_api.probe --transport both --out /data/exports/qmt_probe.json

报告结构：每个用例记 {id, transport, status, type, fields, sample, error}。
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass, field
from typing import Any

from .client import QmtError, client


@dataclass(frozen=True)
class Case:
    """一个探测用例。``required`` 为期望存在的键（dict/DataFrame 列）。"""

    id: str
    transport: str          # http / rpc
    method: str
    params: dict = field(default_factory=dict)
    required: tuple[str, ...] = ()
    expect: str = "ok"      # ok / error
    note: str = ""


CASES: tuple[Case, ...] = (
    # --- HTTP 通道（只读白名单） ---
    Case("http.market_data", "http", "get_market_data",
         {"stock_list": ["600519.SH"], "period": "1d", "count": 2},
         ("stime", "close", "volume"), note="列名实际为 settelementPrice"),
    Case("http.market_data_ex", "http", "get_market_data_ex",
         {"stock_list": ["600519.SH"], "period": "1d", "count": 2}, ("stime", "close")),
    Case("http.full_tick", "http", "get_full_tick", {"codes": ["600519.SH"]},
         ("lastPrice", "bidPrice", "askPrice", "openInt")),
    Case("http.trading_dates", "http", "get_trading_dates",
         {"market": "SH", "start_time": "20261101", "end_time": "20261117"}),
    Case("http.instrument_detail", "http", "get_instrument_detail", {"code": "600519.SH"},
         ("InstrumentName", "UpStopPrice", "DownStopPrice", "FloatVolumn")),
    Case("http.whitelist_deny", "http", "get_divid_factors", {"stock_code": "600519.SH"},
         expect="error", note="HTTP 只读白名单应 403"),
    # --- Redis RPC 通道（扩展数据） ---
    Case("rpc.market_data_ex", "rpc", "get_market_data_ex",
         {"stock_list": ["600519.SH"], "period": "1d", "count": 2}, ("stime", "close")),
    Case("rpc.trading_dates", "rpc", "get_trading_dates",
         {"market": "SH", "start_time": "20261101", "end_time": "20261117"}),
    Case("rpc.holidays", "rpc", "get_holidays"),
    Case("rpc.markets", "rpc", "get_markets"),
    Case("rpc.last_trade_date", "rpc", "get_market_last_trade_date", {"market": "SH"}),
    Case("rpc.instrument", "rpc", "get_instrument", {"code": "600519.SH"},
         ("InstrumentName", "PreClose")),
    Case("rpc.instrument_type", "rpc", "get_instrument_type", {"code": "600519.SH"}),
    Case("rpc.sector_list", "rpc", "get_sector_list", {"allow_fallback": True},
         note="默认会抛 NotImplementedError，必须 allow_fallback"),
    Case("rpc.sector_members", "rpc", "get_stock_list_in_sector", {"sector_name": "沪深A股"}),
    Case("rpc.divid_factors", "rpc", "get_divid_factors",
         {"stock_code": "600519.SH", "start_time": "20250101", "end_time": "20261231"}),
    Case("rpc.financial_balance", "rpc", "get_financial_data",
         {"stock_list": ["600519.SH"], "table_list": ["ASHAREBALANCESHEET"],
          "start_time": "20250101", "end_time": "20261231"}, ("m_timetag", "total_equity")),
    Case("rpc.financial_income", "rpc", "get_financial_data",
         {"stock_list": ["600519.SH"], "table_list": ["ASHAREINCOME"],
          "start_time": "20250101", "end_time": "20261231"}, ("revenue",)),
    Case("rpc.financial_cashflow", "rpc", "get_financial_data",
         {"stock_list": ["600519.SH"], "table_list": ["ASHARECASHFLOW"],
          "start_time": "20250101", "end_time": "20261231"}),
    Case("rpc.financial_indicator", "rpc", "get_financial_data",
         {"stock_list": ["600519.SH"], "table_list": ["PERSHAREINDEX"],
          "start_time": "20250101", "end_time": "20261231"}, ("s_fa_eps_basic",)),
    Case("rpc.holder_num", "rpc", "get_holder_num",
         {"stock_list": ["600519.SH"], "start_time": "20250101", "end_time": "20261231"},
         ("holdNum",)),
    Case("rpc.weight_in_index", "rpc", "get_weight_in_index",
         {"mtkindexcode": "000300.SH", "stockcode": "600519.SH"}),
    Case("rpc.total_share", "rpc", "get_total_share", {"stockcode": "600519.SH"}),
    Case("rpc.stock_name", "rpc", "get_stock_name", {"stock": "600519.SH"}),
    Case("rpc.hkt_statistics", "rpc", "get_hkt_statistics", {"stock_code": "600519.SH"}),
    Case("rpc.option_list", "rpc", "get_option_list",
         {"undl_code": "510300.SH", "dedate": "20261117"}),
    Case("rpc.bsm_price", "rpc", "bsm_price",
         {"opt_type": "C", "target_price": 4.0, "strike_price": 4.0,
          "risk_free": 0.02, "sigma": 0.2, "days": 30}),
    Case("rpc.index_weight", "rpc", "get_index_weight", {"index_code": "000300.SH"},
         expect="error", note="需 native xtdata，本终端不可用"),
    Case("rpc.call_formula", "rpc", "call_formula",
         {"formula_name": "MACD", "stock_code": "600519.SH", "period": "1d", "count": 5},
         expect="error"),
)


def _describe(result: Any) -> dict:
    """提取类型/字段/样本，便于跨次对比。"""
    if hasattr(result, "columns"):  # pandas DataFrame
        return {
            "type": "DataFrame",
            "shape": [int(result.shape[0]), int(result.shape[1])],
            "fields": [str(c) for c in result.columns],
            "sample": result.head(2).to_dict("records"),
        }
    if isinstance(result, dict):
        code_map = _code_map_fields(result)
        if code_map is not None:
            return code_map
        fields = sorted(str(k) for k in result.keys())
        return {"type": "dict", "fields": fields, "sample": _truncate(result)}
    if isinstance(result, list):
        return {"type": "list", "size": len(result), "sample": result[:3]}
    return {"type": type(result).__name__, "sample": _truncate(result)}


def _looks_like_code(key: Any) -> bool:
    text = str(key)
    return "." in text and text.split(".")[-1] in {"SH", "SZ", "BJ", "HK", "SHO", "SZO"}


def _code_map_fields(result: dict) -> dict | None:
    """``{代码: 数据}`` 形态（get_market_data / get_full_tick）单独描述。"""
    if not result or not all(_looks_like_code(k) for k in result.keys()):
        return None
    first = next(iter(result.values()))
    if hasattr(first, "columns"):  # RPC 通道：{代码: DataFrame}
        return {
            "type": "code_map(DataFrame)",
            "codes": list(result)[:5],
            "fields": [str(c) for c in first.columns],
            "shape": [int(first.shape[0]), int(first.shape[1])],
            "sample": first.head(2).to_dict("records"),
        }
    if isinstance(first, dict) and "records" in first:
        records = first.get("records") or {}
        return {
            "type": "code_map(records)",
            "codes": list(result)[:5],
            "fields": sorted(str(k) for k in records.keys()),
            "sample": _truncate({k: (v[:2] if isinstance(v, list) else v) for k, v in records.items()}),
        }
    if isinstance(first, dict):
        return {
            "type": "code_map",
            "codes": list(result)[:5],
            "fields": sorted(str(k) for k in first.keys()),
            "sample": _truncate(first),
        }
    return {"type": "code_map(series)", "codes": list(result)[:5], "sample": _truncate(result)}


def _truncate(value: Any, limit: int = 800) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return value if len(text) <= limit else text[:limit] + "…"


def run_case(transport_client, case: Case) -> dict:
    started = time.time()
    record = {"id": case.id, "transport": case.transport, "method": case.method, "params": case.params}
    try:
        result = transport_client.call(case.method, case.params)
        record.update(_describe(result))
        record["elapsed_ms"] = round((time.time() - started) * 1000, 1)
        if case.expect == "error":
            record["status"] = "UNEXPECTED_OK"
            return record
        missing = [f for f in case.required if f not in (record.get("fields") or [])]
        record["missing_fields"] = missing
        record["status"] = "OK" if not missing else "FIELD_MISMATCH"
    except QmtError as exc:
        record["elapsed_ms"] = round((time.time() - started) * 1000, 1)
        record["error"] = {"code": exc.code, "message": str(exc)[:300]}
        record["status"] = "OK_EXPECTED_ERROR" if case.expect == "error" else "FAIL"
    return record


def run(transports: tuple[str, ...], quick: bool = False) -> list[dict]:
    clients: dict[str, Any] = {}
    results: list[dict] = []
    for case in CASES:
        if case.transport not in transports:
            continue
        if quick and case.id not in QUICK_IDS:
            continue
        if case.transport not in clients:
            try:
                clients[case.transport] = client(case.transport)
            except QmtError as exc:
                results.append({"id": case.id, "transport": case.transport, "status": "SKIP",
                                "error": {"code": exc.code, "message": str(exc)}})
                continue
        results.append(run_case(clients[case.transport], case))
        print(_format_line(results[-1]), flush=True)
    return results


def _format_line(record: dict) -> str:
    status = record.get("status")
    extra = ""
    if record.get("missing_fields"):
        extra = f" missing={record['missing_fields']}"
    elif record.get("error"):
        extra = f" {record['error']['code']}: {record['error']['message'][:80]}"
    elif record.get("type") == "DataFrame":
        extra = f" shape={record.get('shape')}"
    return f"[{status}] {record['id']:<26} {record['method']}{extra}"


QUICK_IDS = {
    "http.market_data", "http.full_tick", "http.instrument_detail",
    "rpc.divid_factors", "rpc.financial_balance", "rpc.sector_members",
}


def to_markdown(results: list[dict]) -> str:
    lines = ["| 用例 | 通道 | 方法 | 状态 | 字段/形状 |", "|---|---|---|---|---|"]
    for r in results:
        fields = r.get("fields") or r.get("shape") or ""
        if isinstance(fields, list):
            fields = ", ".join(fields[:8]) + ("…" if len(fields) > 8 else "")
        lines.append(f"| {r['id']} | {r['transport']} | {r['method']} | {r.get('status')} | {fields} |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="QMT 接口字段探测")
    parser.add_argument("--transport", default="both", choices=("http", "rpc", "both"))
    parser.add_argument("--quick", action="store_true", help="只跑核心用例")
    parser.add_argument("--out", default="/data/exports/qmt_api_probe.json")
    parser.add_argument("--md", default="", help="同时输出 markdown 报告路径")
    args = parser.parse_args()

    transports = ("http", "rpc") if args.transport == "both" else (args.transport,)
    results = run(transports, quick=args.quick)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=1, default=str)
    print(f"saved {args.out}")
    if args.md:
        with open(args.md, "w", encoding="utf-8") as fh:
            fh.write(to_markdown(results))
        print(f"saved {args.md}")
    failed = [r for r in results if r.get("status") in ("FAIL", "FIELD_MISMATCH", "UNEXPECTED_OK")]
    print(f"cases={len(results)} failed={len(failed)}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
