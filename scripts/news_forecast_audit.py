#!/usr/bin/env python3
"""新闻预测前瞻审计（P1/P2）：预测落账 → T+1/T+3/T+5 超额 → 校准与经验。

为什么需要它：`news_review.py` 用「当日涨跌」判定 hit/reverse，测的是**当天反应**，
不是预测能力。本脚本把 `data/news_brief/history.jsonl` 里的 `forecast`（主编 F 行）
与持仓前瞻字段（H 行的 horizon/p）按**未来** T+1/T+3/T+5 收益评分：

- 指数预测：direction 与实际指数收益方向（|ret|<0.3% 记 flat）；
  p_up 与「是否上涨」做 Brier 校准；
- 个股预测：verdict 方向与「个股超额（减上证）」方向；p 做 Brier；
- 全部按 `prompt_variant`（v1/v2）分 cohort → A/B 可比；
- 产出 `lessons_forward.json`（事件类型 × horizon 的兑现率），供 v2 提示词先验注入。

纪律：只用「预测之后」的数据评分；不回灌当天决策。预测日收盘为基准（盘中预测也
以当日收盘为起点，保守且可复现）。

用法：
    python3 scripts/news_forecast_audit.py --days 30
    python3 scripts/news_forecast_audit.py --days 30 --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from news_digest import _internal_headers  # noqa: E402

CN_TZ = timezone(timedelta(hours=8))
API = "http://127.0.0.1:8000/api/v1/market"
HISTORY = ROOT / "data" / "news_brief" / "history.jsonl"
LOG = ROOT / "data" / "news_brief" / "forecast_log.jsonl"
REPORT = ROOT / "data" / "news_brief" / "forecast_audit.json"
LESSONS = ROOT / "data" / "news_brief" / "lessons_forward.json"
INDEX = "000001.SH"
FLAT_BAND = 0.003          # |收益| < 0.3% 记 flat（方向不可判）
HORIZONS = (1, 3, 5)


def _get(path: str) -> dict:
    req = urllib.request.Request(API + path, headers=_internal_headers())
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.load(resp)


def _suffix(code: str) -> str:
    c = str(code or "").strip().upper()
    if "." in c:
        return c
    if c.startswith(("SH", "SZ", "BJ")) and len(c) > 2:
        return f"{c[2:]}.{c[:2]}"
    return c


def _series(items: list) -> list[tuple[str, float]]:
    out = []
    for it in items or []:
        try:
            out.append((str(it.get("date") or "")[:10], float(it.get("close"))))
        except (TypeError, ValueError):
            continue
    return [x for x in out if x[0] and x[1] > 0]


def index_series(days: int = 90) -> list[tuple[str, float]]:
    d = (_get(f"/index-kline?symbol={INDEX}&days={days}") or {}).get("data") or {}
    rows = d.get("items") or []
    if not rows and d.get("dates"):
        rows = [{"date": dt, "close": c}
                for dt, c in zip(d.get("dates") or [], d.get("close") or [])]
    return _series(rows)


def stock_series(code: str, days: int = 90) -> list[tuple[str, float]]:
    d = (_get(f"/kline?symbol={_suffix(code)}&market=A&days={days}&adjust=none")
         or {}).get("data") or {}
    return _series(d.get("items") or [])


def forward_ret(series: list[tuple[str, float]], day: str, n: int) -> float | None:
    """day（含）为基准收盘；n 个交易日后的收盘收益。数据不足 → None。"""
    base = None
    for i, (d, _c) in enumerate(series):
        if d <= day:
            base = i
        else:
            break
    if base is None or base + n >= len(series):
        return None
    return series[base + n][1] / series[base][1] - 1


def _horizon_n(raw: str) -> int | None:
    s = str(raw or "").upper().replace("T+", "").replace("T", "").strip()
    try:
        n = int(s)
    except ValueError:
        return None
    return n if n in HORIZONS else None


def _load_briefs(days: int) -> list[dict]:
    cutoff = (datetime.now(CN_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
    out = []
    try:
        for line in HISTORY.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if str(d.get("ts") or "")[:10] >= cutoff:
                out.append(d)
    except OSError:
        pass
    return out


def _mean(rows: list[float]) -> float | None:
    return round(sum(rows) / len(rows), 4) if rows else None


def audit(days: int = 30, dry_run: bool = False) -> dict:
    idx = index_series(120)
    if not idx:
        raise SystemExit("指数日线不可用（market API / index-kline）")
    latest_day = idx[-1][0]
    briefs = _load_briefs(days)

    # 同一 (日期, variant) 只取当天最后一版预测（盘中多轮不重复计权）
    by_key: dict[tuple[str, str], dict] = {}
    for b in briefs:
        day = str(b.get("ts") or "")[:10]
        var = str(b.get("prompt_variant") or "v1")
        if b.get("forecast"):
            by_key[(day, var)] = b

    scored: list[dict] = []
    index_stats: dict[str, dict] = {}
    holdings_stats: dict[str, dict] = {}
    by_event: dict[str, dict] = {}

    def _bucket(stats: dict, key: str) -> dict:
        return stats.setdefault(key, {
            "n": 0, "dir_n": 0, "dir_hit": 0, "flat": 0,
            "brier_n": 0, "brier_sum": 0.0, "ret_sum": 0.0,
        })

    def _record(stats: dict, key: str, ret: float, direction: float,
                p: float | None) -> None:
        b = _bucket(stats, key)
        b["n"] += 1
        b["ret_sum"] += ret
        if abs(ret) < FLAT_BAND:
            b["flat"] += 1
        else:
            b["dir_n"] += 1
            if (ret > 0 and direction > 0) or (ret < 0 and direction < 0):
                b["dir_hit"] += 1
        if p is not None:
            up = 1.0 if ret > 0 else 0.0
            b["brier_n"] += 1
            b["brier_sum"] += (float(p) - up) ** 2

    for (day, var), b in sorted(by_key.items()):
        fc = b.get("forecast") or {}
        n = _horizon_n(fc.get("horizon"))
        if not n:
            continue
        ret = forward_ret(idx, day, n)
        if ret is None:
            continue  # horizon 还没到
        direction = float(fc.get("direction") or 0)
        p_up = fc.get("p_up")
        _record(index_stats, f"{var}:T+{n}", ret, direction, p_up)
        scored.append({
            "ts": b.get("ts"), "variant": var, "kind": "index",
            "horizon": f"T+{n}", "day": day, "ret": round(ret, 6),
            "direction": direction, "p_up": p_up,
            "hit": None if abs(ret) < FLAT_BAND else int(
                (ret > 0 and direction > 0) or (ret < 0 and direction < 0)),
        })
        # 持仓前瞻（同日同 variant 的 H 行）
        for h in b.get("holdings") or []:
            code = _suffix(str(h.get("code") or ""))
            verdict = str(h.get("verdict") or "")
            hn = _horizon_n(h.get("horizon"))
            if not code or verdict not in ("利好", "利空") or not hn:
                continue
            sret = forward_ret(stock_series(code), day, hn)
            if sret is None:
                continue
            excess = sret - ret
            signed = 1.0 if verdict == "利好" else -1.0
            hp = h.get("p")
            _record(holdings_stats, f"{var}:T+{hn}", excess, signed,
                    float(hp) if isinstance(hp, (int, float)) else None)
            ev = str(h.get("event_type") or "其他")
            eb = by_event.setdefault(ev, {}).setdefault(
                f"T+{hn}", {"n": 0, "hit": 0, "reverse": 0, "flat": 0})
            eb["n"] += 1
            if abs(excess) < FLAT_BAND:
                eb["flat"] += 1
            elif (excess > 0 and signed > 0) or (excess < 0 and signed < 0):
                eb["hit"] += 1
            else:
                eb["reverse"] += 1
            scored.append({
                "ts": b.get("ts"), "variant": var, "kind": "holding",
                "code": code, "verdict": verdict, "horizon": f"T+{hn}",
                "day": day, "ret": round(sret, 6), "excess": round(excess, 6),
                "hit": None if abs(excess) < FLAT_BAND else int(
                    (excess > 0 and signed > 0) or (excess < 0 and signed < 0)),
            })

    def _finalize(stats: dict) -> dict:
        out = {}
        for k, v in stats.items():
            out[k] = {
                "n": v["n"],
                "dir_n": v["dir_n"],
                "dir_hit_rate": round(v["dir_hit"] / v["dir_n"], 4) if v["dir_n"] else None,
                "flat_rate": round(v["flat"] / v["n"], 4) if v["n"] else None,
                "brier": round(v["brier_sum"] / v["brier_n"], 4) if v["brier_n"] else None,
                "avg_ret": round(v["ret_sum"] / v["n"], 6) if v["n"] else None,
            }
        return out

    report = {
        "updated": datetime.now(CN_TZ).isoformat(timespec="seconds"),
        "latest_index_day": latest_day,
        "window_days": days,
        "index": _finalize(index_stats),
        "holdings": _finalize(holdings_stats),
        "by_event_horizon": by_event,
        "scored_rows": len(scored),
    }
    if not dry_run:
        forecast_lessons = {
            "updated": report["updated"],
            "by_event_horizon": by_event,
            "index": report["index"],
        }
        for path, data in ((REPORT, report), (LESSONS, forecast_lessons)):
            tmp = path.with_name(path.name + ".tmp")
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
        seen = set()
        try:
            for line in LOG.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                seen.add(f"{r.get('ts')}|{r.get('kind')}|{r.get('code')}|{r.get('horizon')}|{r.get('variant')}")
        except OSError:
            pass
        with LOG.open("a", encoding="utf-8") as f:
            for r in scored:
                key = f"{r.get('ts')}|{r.get('kind')}|{r.get('code')}|{r.get('horizon')}|{r.get('variant')}"
                if key in seen:
                    continue
                seen.add(key)
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="新闻预测前瞻审计（T+1/T+3/T+5 超额 + 校准）")
    ap.add_argument("--days", type=int, default=30, help="回看 history.jsonl 的自然日数")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不落盘")
    args = ap.parse_args()
    rep = audit(days=max(1, args.days), dry_run=args.dry_run)
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
