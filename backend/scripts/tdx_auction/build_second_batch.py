"""Build the second paper batch: T+5 30 + T+10 30, 6M, open buy.

Excludes the CN trade blacklist, ST, and limit-up names (auction or current),
then backfills from the next model ranks. Read-only w.r.t. trading; writes only
the order CSV under /data for the tracker.
"""

from __future__ import annotations

import csv
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date

import pandas as pd

sys.path.insert(0, "/app")
from backend.shared.exclusion_list import load_exclusion_list  # noqa: E402

T5_MODEL = "mdl_cn_train_20261123074451_caca88d1_fb1bd4c0"
T10_MODEL = "mdl_cust_train_20261124082024_31938a2e_79a3578d"
ROOT = "/app/models/users/default/10000001"
PRED_DATE = "20261127"
DETAIL = "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet"
LIVE = "/data/tdx_risk_screen_out/live_20261130_1007.parquet"
AUCTION = "/data/tdx_risk_screen_out/auction_20261130.parquet"
OUT_CSV = "/data/tdx_risk_screen_out/second_batch_orders.csv"
OUT_JSON = "/data/tdx_risk_screen_out/second_batch_orders.json"
BRIDGE_URL = (os.environ.get("QM_BRIDGE_URL") or "http://192.168.31.250:8550").rstrip(
    "/"
)
CAPITAL = 6_000_000.0
PER_STOCK = 100_000.0
N = 30


def token() -> str:
    for key in ("QM_BRIDGE_TOKEN", "TDX_BRIDGE_TOKEN"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    raise RuntimeError("missing token")


def bridge_call(method: str, params: dict) -> dict:
    data = json.dumps({"method": method, "params": params}).encode()
    req = urllib.request.Request(
        BRIDGE_URL + "/api/v1/tdx/call",
        data=data,
        headers={
            "Authorization": "Bearer " + token(),
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        out = json.loads(resp.read())
    if out.get("success") is False:
        raise RuntimeError(f"{method}: {out}")
    return out


def to_suffix(code: str) -> str:
    code = str(code).strip().upper()
    if "." in code:
        return code
    if code.startswith(("SH", "SZ", "BJ")):
        return f"{code[2:]}.{code[:2]}"
    return code


def to_prefix(code: str) -> str:
    code = str(code).strip().upper()
    if "." in code:
        num, mkt = code.split(".", 1)
        return f"{mkt}{num}"
    return code


def limit_pct(code: str, name: str) -> float:
    if "ST" in str(name).upper():
        return 5.0
    c = code.split(".")[0]
    if c.startswith(("300", "301", "688")):
        return 20.0
    if c.startswith(("8", "4", "92")):
        return 30.0
    return 10.0


def load_pred(model: str) -> pd.DataFrame:
    p = f"{ROOT}/{model}/pred_daily/dt={PRED_DATE}/data.parquet"
    df = pd.read_parquet(p)
    df["symbol"] = df["symbol"].map(to_suffix)
    return (
        df.dropna(subset=["score"])
        .sort_values("score", ascending=False)
        .reset_index(drop=True)
    )


def main() -> None:
    ex = load_exclusion_list("CN")
    if ex is None:
        raise SystemExit("blacklist not imported")
    blacklist = ex.symbols(today=date.today().isoformat())
    print("blacklist", len(blacklist))

    detail = pd.read_parquet(DETAIL).rename(columns={"Symbol": "symbol"})
    detail = detail[["symbol", "Name", "rs_hyname"]]
    live = pd.read_parquet(LIVE)[["symbol", "name", "zaf", "now", "volume", "traded"]]
    live = live.rename(
        columns={
            "zaf": "zaf_now",
            "now": "now_live",
            "volume": "volume_live",
            "traded": "traded_live",
        }
    )
    auc = pd.read_parquet(AUCTION)[["symbol", "zaf"]].rename(
        columns={"zaf": "zaf_auction"}
    )
    market = live.merge(auc, on="symbol", how="left").merge(
        detail[["symbol", "rs_hyname"]], on="symbol", how="left"
    )

    orders = []
    summary = {}
    chosen_lists: dict[str, list[dict]] = {}
    seen: set[str] = set()
    for label, model in [("T5", T5_MODEL), ("T10", T10_MODEL)]:
        pred = load_pred(model)
        merged = pred.merge(market, on="symbol", how="left")
        chosen = []
        examined = 0
        for _, r in merged.iterrows():
            examined += 1
            sym = r["symbol"]
            if sym in seen:
                continue
            if sym in blacklist:
                continue
            if not bool(r.get("traded_live")):
                continue
            name = str(r.get("Name") or r.get("name") or "")
            if "ST" in name.upper():
                continue
            lim = limit_pct(sym, name)
            if float(r.get("zaf_now") or 0) >= lim - 0.15:
                continue
            if float(r.get("zaf_auction") or 0) >= lim - 0.15:
                continue
            snap = (
                bridge_call("get_market_snapshot", {"stock_code": sym}).get("result")
                or {}
            )
            try:
                op = float(snap.get("Open") or 0)
                now = float(snap.get("Now") or 0)
                zt = float(snap.get("ZTPrice") or 0)
            except (TypeError, ValueError):
                continue
            if op <= 0 or now <= 0:
                continue
            if zt > 0 and (op >= zt - 0.001 or now >= zt - 0.001):
                continue
            ind = str(r.get("rs_hyname") or "").strip()
            if not ind or ind.lower() == "nan":
                ind = "新股"
            chosen.append(
                {
                    "symbol": sym,
                    "name": name,
                    "industry": ind,
                    "score": float(r["score"]),
                    "open": op,
                    "now": now,
                    "zaf_now": float(r.get("zaf_now") or 0),
                }
            )
            if len(chosen) >= N:
                break
        if len(chosen) < N:
            raise SystemExit(
                f"{label}: only {len(chosen)} after filters (examined {examined})"
            )
        sleeve_capital = CAPITAL / 2
        for c in chosen:
            qty = int(PER_STOCK / c["open"] / 100) * 100
            if qty <= 0:
                qty = 100
            c["qty"] = qty
            c["amount"] = round(qty * c["open"], 2)
            c["weight_pct"] = round(c["amount"] / CAPITAL * 100, 4)
        chosen_lists[label] = chosen
        seen.update(c["symbol"] for c in chosen)
        summary[label] = {
            "model": model,
            "n": len(chosen),
            "examined": examined,
            "sleeve_capital": sleeve_capital,
            "sum_amount": round(sum(c["amount"] for c in chosen), 2),
            "median_open": round(pd.Series([c["open"] for c in chosen]).median(), 2),
            "median_zaf_now": round(
                pd.Series([c["zaf_now"] for c in chosen]).median(), 3
            ),
        }

    rank = 0
    for label in ("T5", "T10"):
        for c in chosen_lists[label]:
            rank += 1
            orders.append(
                {
                    "rank": rank,
                    "symbol": to_prefix(c["symbol"]),
                    "name": c["name"],
                    "industry": f"{label}·{c['industry']}" if c["industry"] else label,
                    "price": round(c["open"], 3),
                    "qty": c["qty"],
                    "amount": c["amount"],
                    "weight_pct": c["weight_pct"],
                    "partic_pct": 0.0,
                    "score": round(c["score"], 6),
                }
            )

    fieldnames = [
        "rank",
        "symbol",
        "name",
        "industry",
        "price",
        "qty",
        "amount",
        "weight_pct",
        "partic_pct",
        "score",
    ]
    with open(OUT_CSV, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(orders)
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "capital": CAPITAL,
                "per_stock": PER_STOCK,
                "summary": summary,
                "orders": orders,
            },
            fh,
            ensure_ascii=False,
            indent=2,
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("wrote", OUT_CSV, len(orders), "rows")
    print(pd.DataFrame(orders).to_string(index=False))


if __name__ == "__main__":
    main()
