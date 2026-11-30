"""Intraday snapshot ~10:07 CST vs the 09:25 auction snapshot, via TDX bridge.

Read-only. Saves live_20261130_1007.parquet.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime

import pandas as pd

BRIDGE_URL = (os.environ.get("QM_BRIDGE_URL") or "http://192.168.31.250:8550").rstrip(
    "/"
)
DETAIL = "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet"
AUCTION = "/data/tdx_risk_screen_out/auction_20261130.parquet"
OUT = "/data/tdx_risk_screen_out/live_20261130_1007.parquet"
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
AUCTION_INDEX = {
    "000001.SH": ("上证指数", 3600.54),
    "399001.SZ": ("深证成指", 10853.29),
    "399006.SZ": ("创业板指", 2442.59),
    "000300.SH": ("沪深300", 4051.88),
    "000905.SH": ("中证500", 6366.08),
    "000852.SH": ("中证1000", 6035.92),
    "000688.SH": ("科创50", 1353.14),
}


def _token() -> str:
    for key in ("QM_BRIDGE_TOKEN", "TDX_BRIDGE_TOKEN"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    raise RuntimeError("missing bridge token")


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
        raise RuntimeError(f"bridge unreachable: {exc.reason}") from None


def tdx(method: str, params: dict, timeout: float = 90.0) -> dict:
    res = _request(
        "POST",
        "/api/v1/tdx/call",
        {"method": method, "params": params},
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
    out = {}
    for i in range(0, len(codes), 1500):
        res = tdx("get_pricevol", {"stock_list": codes[i : i + 1500]})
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
    print(f"bridge={BRIDGE_URL} time={datetime.now():%Y-%m-%d %H:%M:%S}")
    names = load_universe()
    pv = pricevol(list(names))
    print("universe", len(names), "pricevol", len(pv))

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
    df["limit"] = [limit_pct(s, n) for s, n in zip(df.symbol, df.name, strict=True)]
    df["is_st"] = df.name.str.contains("ST", case=False, na=False)
    df["limit_up"] = df.zaf >= df.limit - 0.15
    df["limit_down"] = df.zaf <= -df.limit + 0.15
    traded = df[df.traded].copy()

    print("\n=== now ===")
    print(
        f"traded={len(traded)} up={int((traded.zaf > 0).sum())} down={int((traded.zaf < 0).sum())} "
        f"flat={int((traded.zaf == 0).sum())}"
    )
    print(
        f"median={traded.zaf.median():.3f}% mean={traded.zaf.mean():.3f}% "
        f"p10={traded.zaf.quantile(0.1):.2f}% p90={traded.zaf.quantile(0.9):.2f}%"
    )
    print(
        f"amount={traded.amount.sum() / 1e8:,.1f}亿  nonST_limit_up={int(traded[~traded.is_st].limit_up.sum())} "
        f"nonST_limit_down={int(traded[~traded.is_st].limit_down.sum())}"
    )

    # compare with auction
    auc = pd.read_parquet(AUCTION)[["symbol", "zaf"]].rename(
        columns={"zaf": "zaf_auction"}
    )
    m = traded.merge(auc, on="symbol", how="inner")
    m["delta"] = m.zaf - m.zaf_auction
    print("\n=== vs auction ===")
    print(
        f"auction median={m.zaf_auction.median():.3f}% now median={m.zaf.median():.3f}% "
        f"delta median={m.delta.median():.3f}%"
    )
    print(f"delta up={int((m.delta > 0).sum())} down={int((m.delta < 0).sum())}")

    print("\n=== biggest post-auction gainers (delta) ===")
    cols = ["symbol", "name", "zaf_auction", "zaf", "delta", "now"]
    print(
        m.sort_values("delta", ascending=False)[cols]
        .head(15)
        .round(3)
        .to_string(index=False)
    )
    print("\n=== biggest post-auction losers (delta) ===")
    print(m.sort_values("delta")[cols].head(15).round(3).to_string(index=False))

    print("\n=== top gainers now ===")
    print(
        traded.sort_values("zaf", ascending=False)[
            ["symbol", "name", "now", "zaf", "volume"]
        ]
        .head(15)
        .to_string(index=False)
    )
    print("\n=== top losers now ===")
    print(
        traded.sort_values("zaf")[["symbol", "name", "now", "zaf", "volume"]]
        .head(15)
        .to_string(index=False)
    )

    print("\n=== indices now vs auction ===")
    ipv = pricevol(INDEX_CODES)
    for code in INDEX_CODES:
        q = ipv.get(code)
        if not q:
            continue
        now = float(q.get("Now") or 0)
        zaf = float(q.get("Zaf") or 0)
        label, auction = AUCTION_INDEX.get(code, (code, 0))
        delta = now - auction if auction else 0
        print(
            f"{label:8s} now={now:10.2f} zaf={zaf:+6.2f}% auction={auction:10.2f} "
            f"vs_auction={delta:+8.2f} ({(now / auction - 1) * 100 if auction else 0:+.2f}%)"
        )

    print("\n=== holdings ===")
    hpv = pricevol(HOLDINGS)
    for code in HOLDINGS:
        print(code, hpv.get(code))

    # industry medians now vs auction
    if os.path.exists(DETAIL):
        det = pd.read_parquet(DETAIL, columns=["Symbol", "rs_hyname"]).rename(
            columns={"Symbol": "symbol"}
        )
        both = m.merge(det, on="symbol", how="left")
        ind = (
            both.dropna(subset=["rs_hyname"])
            .groupby("rs_hyname")
            .agg(
                n=("zaf", "size"),
                now=("zaf", "median"),
                auction=("zaf_auction", "median"),
                delta=("delta", "median"),
            )
        )
        ind = ind[ind.n >= 8].sort_values("now")
        print("\n=== industries weakest now ===")
        print(ind.head(10).round(3).to_string())
        print("\n=== industries strongest now ===")
        print(ind.tail(10).round(3).to_string())

    df.to_parquet(OUT, index=False)
    print("\nsaved", OUT)


if __name__ == "__main__":
    main()
