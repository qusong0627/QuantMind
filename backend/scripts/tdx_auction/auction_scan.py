"""Today's call-auction scan via the TDX bridge (free get_pricevol).

Usage (inside quantmind container):
    python /app/backend/scripts/tdx_auction/auction_scan.py

Read-only. No orders.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

import pandas as pd

BRIDGE_URL = (os.environ.get("QM_BRIDGE_URL") or "http://192.168.31.250:8550").rstrip(
    "/"
)
DETAIL = "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet"
INDEX_CODES = [
    "000001.SH",
    "399001.SZ",
    "399006.SZ",
    "000300.SH",
    "000905.SH",
    "000852.SH",
    "000688.SH",
]
HOLDINGS = ["001312.SZ", "603237.SH"]


def _token() -> str:
    for key in ("QM_BRIDGE_TOKEN", "TDX_BRIDGE_TOKEN"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    raise RuntimeError("缺少 QM_BRIDGE_TOKEN / TDX_BRIDGE_TOKEN")


def _request(
    method: str, path: str, payload: dict | None = None, timeout: float = 60.0
) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Authorization": "Bearer " + _token()}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        BRIDGE_URL + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return json.loads(body)
        except Exception:  # noqa: BLE001
            raise RuntimeError(f"HTTP {exc.code}: {body[:300]!r}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"桥不可达（{BRIDGE_URL}）：{exc.reason}") from None


def tdx(method: str, params: dict, timeout: float = 60.0) -> dict:
    res = _request(
        "POST",
        "/api/v1/tdx/call",
        payload={"method": method, "params": params},
        timeout=timeout,
    )
    if isinstance(res, dict) and res.get("success") is False:
        raise RuntimeError(f"{method}: {res}")
    return res


def load_universe() -> dict[str, str]:
    res = tdx("get_stock_list", {"market": 5, "list_type": 1})
    rows = (res.get("result") or {}).get("Value") or []
    return {str(r.get("Code")): str(r.get("Name") or "") for r in rows if r.get("Code")}


def pricevol(codes: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(codes), 1500):
        chunk = codes[i : i + 1500]
        res = tdx("get_pricevol", {"stock_list": chunk}, timeout=90)
        val = (res.get("result") or {}).get("Value") or {}
        if isinstance(val, dict):
            out.update(val)
    return out


def limit_pct(code: str, name: str) -> float:
    if "ST" in name.upper():
        return 5.0
    c = code.split(".")[0]
    if c.startswith(("300", "301", "688")):
        return 20.0
    if c.startswith(("8", "4", "92")):
        return 30.0
    return 10.0


def main() -> None:
    print(f"bridge={BRIDGE_URL}  time={datetime.now():%Y-%m-%d %H:%M:%S}")
    names = load_universe()
    codes = list(names)
    print(f"universe={len(codes)}")

    pv = pricevol(codes)
    print(f"pricevol={len(pv)}")

    rows = []
    for code, q in pv.items():
        try:
            last = float(q.get("LastClose") or 0)
            now = float(q.get("Now") or 0)
            vol = float(q.get("Volume") or 0)
            zaf = float(q.get("Zaf") or 0)
        except (TypeError, ValueError):
            continue
        if last <= 0:
            continue
        rows.append(
            {
                "symbol": code,
                "name": names.get(code, ""),
                "last": last,
                "now": now,
                "volume": vol,
                "zaf": zaf,
                "amount": now * vol * 100 if now > 0 else 0,
                "traded": now > 0 and vol > 0,
            }
        )
    df = pd.DataFrame(rows)
    if df.empty:
        print("no data")
        return
    df["limit"] = [limit_pct(s, n) for s, n in zip(df.symbol, df.name, strict=True)]
    df["limit_up"] = df.zaf >= df.limit - 0.15
    df["limit_down"] = df.zaf <= -df.limit + 0.15
    df["is_st"] = df.name.str.contains("ST", case=False, na=False)

    traded = df[df.traded]
    print("\n=== overall ===")
    print(
        f"traded={len(traded)}/{len(df)}  up={int((traded.zaf > 0).sum())}  "
        f"down={int((traded.zaf < 0).sum())}  flat={int((traded.zaf == 0).sum())}"
    )
    print(
        f"median={traded.zaf.median():.3f}%  mean={traded.zaf.mean():.3f}%  "
        f"p10={traded.zaf.quantile(0.10):.2f}%  p90={traded.zaf.quantile(0.90):.2f}%"
    )
    print(
        f"auction_volume={traded.volume.sum():,.0f} 手  "
        f"auction_amount≈{traded.amount.sum() / 1e8:,.1f} 亿"
    )
    print(
        f"limit_up={int(traded.limit_up.sum())}  limit_down={int(traded.limit_down.sum())}  "
        f"ST_traded={int(traded.is_st.sum())}"
    )

    buckets = [
        ("<=-9%", -100, -9),
        ("-9~-5%", -9, -5),
        ("-5~-2%", -5, -2),
        ("-2~0%", -2, 0),
        ("0~2%", 0, 2),
        ("2~5%", 2, 5),
        ("5~9%", 5, 9),
        (">=9%", 9, 100),
    ]
    print("\n=== distribution ===")
    for label, lo, hi in buckets:
        n = int(((traded.zaf > lo) & (traded.zaf <= hi)).sum())
        print(f"{label:8s} {n:5d}  {n / len(traded) * 100:5.1f}%")

    print("\n=== top gainers ===")
    cols = ["symbol", "name", "now", "zaf", "volume", "limit_up"]
    print(
        traded.sort_values("zaf", ascending=False)[cols].head(15).to_string(index=False)
    )
    print("\n=== top losers ===")
    print(traded.sort_values("zaf")[cols].head(15).to_string(index=False))

    print("\n=== indices ===")
    ipv = pricevol(INDEX_CODES)
    for code in INDEX_CODES:
        q = ipv.get(code)
        if q:
            print(code, q)

    print("\n=== holdings ===")
    hpv = pricevol(HOLDINGS)
    for code in HOLDINGS:
        q = hpv.get(code)
        print(code, names.get(code, ""), q)

    # industry median (local instrument detail)
    if os.path.exists(DETAIL):
        det = pd.read_parquet(DETAIL, columns=["Symbol", "rs_hyname"])
        det = det.rename(columns={"Symbol": "symbol"})
        m = traded.merge(det, on="symbol", how="left")
        ind = (
            m.dropna(subset=["rs_hyname"])
            .groupby("rs_hyname")
            .agg(
                n=("zaf", "size"),
                median=("zaf", "median"),
                up=("zaf", lambda s: (s > 0).mean()),
            )
        )
        ind = ind[ind.n >= 8].sort_values("median")
        print("\n=== industries weakest ===")
        print(ind.head(10).round(3).to_string())
        print("\n=== industries strongest ===")
        print(ind.tail(10).round(3).to_string())

    df.to_parquet("/data/tdx_risk_screen_out/auction_20261130.parquet", index=False)
    print("\nsaved /data/tdx_risk_screen_out/auction_20261130.parquet")


if __name__ == "__main__":
    main()
