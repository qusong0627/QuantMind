#!/usr/bin/env python3
"""全市场集合竞价分析（QuantMind TDX 桥数据）——一次跑完竞价本体 + 盘中对照 +
昨日信号兑现。

数据：PG `tdx_auction_snapshot`（09:26 免费全A快照）、`tdx_pricevol_daily`
（前一日全日量）、`tdx_more_info_daily`（流通市值）、`tdx_stock_list_snapshot`
（名称）；Redis db3 `market:snapshot:*`（盘中实时）；db2
`qm:intraday:market:{day}`（广度/板块）、`qm:call_auction:status`（付费逐笔体检）。

口径见 SKILL.md。只读，不写库。
"""

from __future__ import annotations

import argparse
import json
import socket
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

try:
    import psycopg2
except ImportError:  # pragma: no cover
    psycopg2 = None

TZ = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parents[4]
ENV_FILE = ROOT / ".env"

#: 竞价涨幅分档（bucket_of 单源；报告各节必须共用，避免口径漂移）
BUCKET_LABELS = ("<=-5%", "-5~-2%", "-2~0%", "0", "0~2%", "2~5%", ">=5%")


# ── 基础设施 ─────────────────────────────────────────────────────────


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    if not ENV_FILE.is_file():
        return env
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def connect_db(env: dict[str, str]):
    if psycopg2 is None:
        raise SystemExit("缺少 psycopg2：pip3 install --user psycopg2-binary")
    hosts = ["127.0.0.1"]
    if env.get("DB_HOST") and env["DB_HOST"] not in hosts:
        hosts.append(env["DB_HOST"])
    last = None
    for host in hosts:
        try:
            return psycopg2.connect(
                host=host,
                port=int(env.get("DB_PORT", "5432")),
                dbname=env.get("DB_NAME", "quantmind"),
                user=env.get("DB_USER", "quantmind"),
                password=env.get("DB_PASSWORD") or None,
                connect_timeout=3,
            )
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise SystemExit(f"PG 连接失败：{last}")


class Redis:
    """裸 RESP 客户端（宿主无 redis 包时也能用）。"""

    def __init__(self, env: dict[str, str]):
        self.hosts = ["127.0.0.1"]
        if env.get("REDIS_HOST") and env["REDIS_HOST"] not in self.hosts:
            self.hosts.append(env["REDIS_HOST"])
        self.port = int(env.get("REDIS_PORT", "6379"))
        self.password = env.get("REDIS_PASSWORD") or None
        self.sock = None
        self.file = None
        self.db = None

    def select(self, db: int) -> Redis:
        if self.sock is not None and self.db == db:
            return self
        self.close()
        last = None
        for host in self.hosts:
            try:
                self.sock = socket.create_connection((host, self.port), timeout=5)
                self.file = self.sock.makefile("rwb")
                if self.password:
                    self._cmd("AUTH", self.password)
                self._cmd("SELECT", db)
                self.db = db
                return self
            except Exception as exc:  # noqa: BLE001
                last = exc
                self.close()
        raise RuntimeError(f"Redis 连接失败：{last}")

    def close(self) -> None:
        for obj in (self.file, self.sock):
            try:
                obj and obj.close()
            except Exception:  # noqa: BLE001
                pass
        self.sock = None
        self.file = None
        self.db = None

    def _cmd(self, *args):
        assert self.file is not None
        out = b"*%d\r\n" % len(args)
        for arg in args:
            raw = str(arg).encode()
            out += b"$%d\r\n%s\r\n" % (len(raw), raw)
        self.file.write(out)
        self.file.flush()
        return self._read()

    def _read(self):
        line = self.file.readline()
        kind, rest = line[:1], line[1:-2]
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise RuntimeError(rest.decode())
        if kind == b":":
            return int(rest)
        if kind == b"$":
            size = int(rest)
            if size == -1:
                return None
            data = self.file.read(size)
            self.file.read(2)
            return data.decode(errors="replace")
        if kind == b"*":
            size = int(rest)
            if size == -1:
                return None
            return [self._read() for _ in range(size)]
        raise RuntimeError(f"RESP 解析失败：{line!r}")

    def get(self, key: str):
        return self._cmd("GET", key)

    def hget(self, key: str, field: str):
        return self._cmd("HGET", key, field)

    def hlen(self, key: str) -> int:
        return self._cmd("HLEN", key)

    def hgetall_many(self, keys: list[str]) -> dict[str, dict]:
        """一次管道 HGETALL；不存在的键返回空 dict。"""
        assert self.file is not None
        buf = bytearray()
        for key in keys:
            raw = key.encode()
            buf += b"*2\r\n$7\r\nHGETALL\r\n$%d\r\n" % len(raw) + raw + b"\r\n"
        self.file.write(buf)
        self.file.flush()
        out: dict[str, dict] = {}
        for key in keys:
            reply = self._read()
            out[key] = dict(zip(reply[::2], reply[1::2], strict=False)) if reply else {}
        return out


# ── 口径纯函数 ───────────────────────────────────────────────────────


def q2(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def board_of(code: str) -> str:
    base, market = code.split(".")
    if market == "BJ":
        return "BJ"
    if base.startswith(("688", "689")):
        return "STAR"
    if base.startswith(("300", "301")):
        return "ChiNext"
    return "Main"


def limit_ratio(code: str, name: str, st_limit: float) -> float | None:
    """板别涨跌幅；新股（N/C 前缀）无固定限制 → None。"""
    if not name or name.startswith(("N", "C")):
        return None
    ratio = {"BJ": 0.30, "STAR": 0.20, "ChiNext": 0.20}.get(board_of(code), 0.10)
    if "ST" in name and ratio == 0.10:
        ratio = st_limit / 100.0
    return ratio


def limit_prices(row: dict, st_limit: float) -> tuple[float | None, float | None]:
    ratio = limit_ratio(row["code"], row["name"], st_limit)
    if ratio is None or not row["last_close"] or row["last_close"] <= 0:
        return None, None
    return (
        q2(row["last_close"] * (1 + ratio)),
        q2(row["last_close"] * (1 - ratio)),
    )


def snapshot_key(code: str, prefix: str = "market:snapshot:") -> str:
    base, market = code.split(".")
    return f"{prefix}{market.lower()}{base}"


def num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def pct(part: float, total: float) -> float:
    return round(part / total * 100.0, 1) if total else 0.0


def percentile(sorted_values: list[float], frac: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, max(0, int(len(sorted_values) * frac)))
    return sorted_values[idx]


def median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


# ── 数据装载 ─────────────────────────────────────────────────────────


def resolve_dates(cur, target: str | None) -> tuple[str, str | None]:
    """返回 (目标日, 前一交易日)；目标日无数据时回落到最新可用日。"""
    if target:
        cur.execute(
            "select count(*) from tdx_auction_snapshot where trade_date=%s", (target,)
        )
        if cur.fetchone()[0] == 0:
            raise SystemExit(f"{target} 没有竞价快照（tdx_auction_snapshot）")
        day = target
    else:
        today = datetime.now(TZ).strftime("%Y%m%d")
        cur.execute(
            "select count(*) from tdx_auction_snapshot where trade_date=%s", (today,)
        )
        if cur.fetchone()[0] > 0:
            day = today
        else:
            cur.execute("select max(trade_date) from tdx_auction_snapshot")
            day = cur.fetchone()[0]
            if not day:
                raise SystemExit("tdx_auction_snapshot 为空")
    cur.execute(
        "select max(trade_date) from tdx_auction_snapshot where trade_date < %s",
        (day,),
    )
    prior = cur.fetchone()[0]
    return day, prior


def load_names(cur, day: str) -> dict[str, str]:
    cur.execute(
        """select stock_code, name from tdx_stock_list_snapshot
           where market_key='5' and trade_date=(
             select max(trade_date) from tdx_stock_list_snapshot
             where market_key='5' and trade_date <= %s)""",
        (day,),
    )
    return dict(cur.fetchall())


def load_auction(cur, day: str) -> dict[str, dict]:
    cur.execute(
        """select stock_code, last_close, now_price, zaf, volume_hand, fetched_at
           from tdx_auction_snapshot where trade_date=%s""",
        (day,),
    )
    return {
        code: {
            "code": code,
            "last_close": last,
            "now": now,
            "zaf": zaf,
            "vol": vol,
            "fetched_at": fetched,
        }
        for code, last, now, zaf, vol, fetched in cur.fetchall()
    }


def load_dayvol(cur, day: str) -> dict[str, float]:
    cur.execute(
        "select stock_code, volume_hand from tdx_pricevol_daily where trade_date=%s",
        (day,),
    )
    return {code: vol for code, vol in cur.fetchall() if vol}


def load_ltsz(cur, day: str) -> dict[str, float]:
    cur.execute(
        """select stock_code, ltsz from tdx_more_info_daily
           where trade_date=(
             select max(trade_date) from tdx_more_info_daily where trade_date <= %s)""",
        (day,),
    )
    return {code: cap for code, cap in cur.fetchall() if cap}


def load_close(cur, day: str) -> dict[str, float]:
    """当天收盘（15:31 档的 Now）。"""
    cur.execute(
        "select stock_code, now_price from tdx_pricevol_daily where trade_date=%s",
        (day,),
    )
    return {code: price for code, price in cur.fetchall() if price and price > 0}


def load_live(
    redis: Redis | None, codes: list[str]
) -> tuple[dict[str, dict], str | None]:
    if redis is None:
        return {}, None
    try:
        client = redis.select(3)
        plain = {snapshot_key(c): c for c in codes}
        data = client.hgetall_many(list(plain))
        snaps: dict[str, dict] = {}
        for key, code in plain.items():
            if data.get(key):
                snaps[code] = data[key]
        missing = [c for c in codes if c not in snaps]
        if missing:
            prefixed = {snapshot_key(c, "market:snapshot:tdx:"): c for c in missing}
            data2 = client.hgetall_many(list(prefixed))
            for key, code in prefixed.items():
                if data2.get(key):
                    snaps[code] = data2[key]
        stamps = []
        for snap in snaps.values():
            ts = num(snap.get("timestamp"))
            if ts:
                stamps.append(ts)
        when = None
        if stamps:
            when = datetime.fromtimestamp(max(stamps), TZ).strftime("%H:%M:%S")
        return snaps, when
    except Exception as exc:  # noqa: BLE001
        print(f"> 盘中快照不可用（{exc}），跳过实时对照。\n", file=sys.stderr)
        return {}, None


# ── 组装 ─────────────────────────────────────────────────────────────


def build_rows(
    auction: dict[str, dict],
    names: dict[str, str],
    dayvol: dict[str, float],
    ltsz: dict[str, float],
    snaps: dict[str, dict],
    st_limit: float,
) -> list[dict]:
    rows = []
    for code, item in auction.items():
        name = names.get(code, "")
        now = item["now"]
        last = item["last_close"]
        snap = snaps.get(code, {})
        live_now = num(snap.get("Now"))
        live_pre = num(snap.get("PreClose"))
        rows.append(
            {
                "code": code,
                "name": name,
                "board": board_of(code),
                "st": "ST" in name,
                "last_close": last,
                "auction": now,
                "zaf": item["zaf"],
                "vol": item["vol"],
                "fetched_at": item.get("fetched_at"),
                "ratio": (item["vol"] / dayvol[code] * 100.0)
                if dayvol.get(code) and item["vol"] is not None
                else None,
                "cap": ltsz.get(code),
                "live_now": live_now,
                "live_zaf": (live_now / live_pre - 1) * 100.0
                if live_now and live_pre
                else None,
                "post": (live_now / now - 1) * 100.0
                if live_now and now and now > 0
                else None,
                "zt": None,
                "dt": None,
            }
        )
    for row in rows:
        row["zt"], row["dt"] = limit_prices(row, st_limit)
    return rows


def valid_rows(rows: list[dict]) -> list[dict]:
    return [
        r for r in rows if r["auction"] and r["auction"] > 0 and r["zaf"] is not None
    ]


# ── 报告 ─────────────────────────────────────────────────────────────


def fmt(value: float | None, digits: int = 2, signed: bool = False) -> str:
    if value is None:
        return "—"
    return f"{value:+.{digits}f}" if signed else f"{value:.{digits}f}"


def section_data_quality(rows, valid, day, prior, when):
    auction_vol = sum((r["vol"] or 0) for r in valid)
    print(f"# 集合竞价分析 · {day}")
    if prior:
        print(f"> 前一日：{prior}")
    print()
    print("## 0. 数据口径")
    stamps = [r["fetched_at"] for r in rows if r.get("fetched_at")]
    if stamps:
        print(f"- 快照写入：{min(stamps):%H:%M:%S} ~ {max(stamps):%H:%M:%S}")
    print(
        f"- 覆盖 {len(rows)} 只；有效（有撮合价）**{len(valid)}** 只；"
        f"无撮合 `now_price=0` {len(rows) - len(valid)} 只（按缺失处理）"
    )
    print(f"- 竞价总量：{auction_vol / 1e4:,.1f} 万手")
    if when:
        print(f"- 盘中对照时点：{when}")
    print()
    return auction_vol


def section_breadth(valid: list[dict]):
    up = sum(1 for r in valid if r["zaf"] > 0)
    down = sum(1 for r in valid if r["zaf"] < 0)
    flat = len(valid) - up - down
    zafs = [r["zaf"] for r in valid]
    vol = sum((r["vol"] or 0) for r in valid) or 1
    weighted = sum((r["vol"] or 0) * r["zaf"] for r in valid) / vol
    print("## 1. 竞价广度")
    print(f"- 涨 {up} / 跌 {down} / 平 {flat}（上涨占比 {pct(up, len(valid))}%）")
    print(
        f"- 平均 {fmt(statistics.mean(zafs), signed=True)}% · "
        f"中位 {fmt(median(zafs), signed=True)}% · "
        f"量加权 {fmt(weighted, signed=True)}%"
    )
    live = [r for r in valid if r["live_zaf"] is not None]
    if live:
        l_up = sum(1 for r in live if r["live_zaf"] > 0)
        l_dn = sum(1 for r in live if r["live_zaf"] < 0)
        l_fl = len(live) - l_up - l_dn
        down2up = sum(1 for r in live if r["zaf"] < 0 and r["live_zaf"] > 0)
        up2down = sum(1 for r in live if r["zaf"] > 0 and r["live_zaf"] < 0)
        print(
            f"- 现在：涨 {l_up} / 跌 {l_dn} / 平 {l_fl}"
            f"（上涨占比 {pct(l_up, len(live))}%），"
            f"中位 {fmt(median([r['live_zaf'] for r in live]), signed=True)}%"
        )
        print(f"- 低开翻红 **{down2up}** 只 · 高开走弱 **{up2down}** 只")
    print()


def bucket_of(zaf: float) -> str:
    if zaf <= -5:
        return "<=-5%"
    if zaf <= -2:
        return "-5~-2%"
    if zaf < 0:
        return "-2~0%"
    if zaf == 0:
        return "0"
    if zaf <= 2:
        return "0~2%"
    if zaf <= 5:
        return "2~5%"
    return ">=5%"


def section_signal(valid: list[dict]):
    live = [r for r in valid if r["post"] is not None]
    if not live:
        return
    print("## 2. 竞价信号兑现（竞价价 → 现在）")
    print("| 竞价涨幅 | 只数 | 中位收益 | 胜率 |")
    print("|---|---|---|---|")
    for label in BUCKET_LABELS:
        group = [r for r in live if bucket_of(r["zaf"]) == label]
        if not group:
            continue
        rets = [r["post"] for r in group]
        win = sum(1 for x in rets if x > 0)
        print(
            f"| {label} | {len(group)} | {fmt(median(rets), signed=True)}% | "
            f"{pct(win, len(group))}% |"
        )
    print()


def section_limits(valid: list[dict], top: int, live: bool):
    zt_rows = [r for r in valid if r["zt"] and abs(r["auction"] - r["zt"]) <= 0.001]
    dt_rows = [r for r in valid if r["dt"] and abs(r["auction"] - r["dt"]) <= 0.001]
    print("## 3. 竞价涨停 / 跌停")
    print(f"- 竞价涨停价 **{len(zt_rows)}** 只 · 竞价跌停价 **{len(dt_rows)}** 只")
    if zt_rows and live:
        sealed = [
            r
            for r in zt_rows
            if r["live_now"] and r["zt"] and abs(r["live_now"] - r["zt"]) <= 0.001
        ]
        print(
            f"- 现在仍封涨停 **{len(sealed)}** 只，开板 **{len(zt_rows) - len(sealed)}** 只"
        )
    if zt_rows:
        print()
        print("| 代码 | 名称 | 竞价涨幅 | 竞价量(手) | 现价 | 状态 |")
        print("|---|---|---|---|---|---|")
        for row in sorted(zt_rows, key=lambda z: -(z["vol"] or 0))[:top]:
            status = "—"
            if live and row["live_now"] is not None:
                sealed = row["zt"] and abs(row["live_now"] - row["zt"]) <= 0.001
                status = "仍封" if sealed else "开板"
            print(
                f"| {row['code']} | {row['name']} | {fmt(row['zaf'], signed=True)}% | "
                f"{(row['vol'] or 0):,.0f} | {fmt(row['live_now'])} | {status} |"
            )
    print()


def section_volume(valid: list[dict], top: int, min_vol: float, live: bool):
    rows = [r for r in valid if r["ratio"] is not None and (r["vol"] or 0) >= min_vol]
    if not rows:
        return
    ratios = sorted(r["ratio"] for r in rows)
    print("## 4. 竞价量能（竞价量 ÷ 前一日全日量）")
    print(
        f"- n={len(rows)}（竞价量 ≥ {min_vol:,.0f} 手）："
        f"中位 {percentile(ratios, 0.5):.2f}% · "
        f"p75 {percentile(ratios, 0.75):.2f}% · "
        f"p90 {percentile(ratios, 0.90):.2f}%"
    )
    print()
    print("| 代码 | 名称 | 量比 | 竞价涨幅 | 竞价量(手) | 现价状态 |")
    print("|---|---|---|---|---|---|")
    for row in sorted(rows, key=lambda z: -z["ratio"])[:top]:
        state = "—"
        if live and row["live_now"] is not None:
            state = f"{fmt(row['live_now'])}（{fmt(row['live_zaf'], signed=True)}%）"
        print(
            f"| {row['code']} | {row['name']} | {row['ratio']:.1f}% | "
            f"{fmt(row['zaf'], signed=True)}% | {(row['vol'] or 0):,.0f} | {state} |"
        )
    print()


def section_cap(valid: list[dict]):
    tiers = [
        (0, 30, "<30亿"),
        (30, 100, "30-100亿"),
        (100, 300, "100-300亿"),
        (300, 1000, "300-1000亿"),
        (1000, 1e18, ">1000亿"),
    ]
    total = sum((r["vol"] or 0) for r in valid) or 1
    print("## 5. 流通市值分档（前一日 Ltsz）")
    print("| 档位 | 只数 | 涨/跌 | 中位 | 竞价量份额 |")
    print("|---|---|---|---|---|")
    for lo, hi, label in tiers:
        group = [r for r in valid if r["cap"] is not None and lo <= r["cap"] < hi]
        if not group:
            continue
        up = sum(1 for r in group if r["zaf"] > 0)
        down = sum(1 for r in group if r["zaf"] < 0)
        share = pct(sum((r["vol"] or 0) for r in group), total)
        print(
            f"| {label} | {len(group)} | {up}/{down} | "
            f"{fmt(median([r['zaf'] for r in group]), signed=True)}% | {share}% |"
        )
    print()


def section_board(valid: list[dict]):
    print("## 6. 板块结构")
    print("| 板块 | 只数 | 涨/跌 | 中位 |")
    print("|---|---|---|---|")
    for board in ("Main", "ChiNext", "STAR", "BJ"):
        group = [r for r in valid if r["board"] == board]
        if not group:
            continue
        up = sum(1 for r in group if r["zaf"] > 0)
        down = sum(1 for r in group if r["zaf"] < 0)
        print(
            f"| {board} | {len(group)} | {up}/{down} | "
            f"{fmt(median([r['zaf'] for r in group]), signed=True)}% |"
        )
    st = [r for r in valid if r["st"]]
    if st:
        up = sum(1 for r in st if r["zaf"] > 0)
        down = sum(1 for r in st if r["zaf"] < 0)
        print(
            f"| ST | {len(st)} | {up}/{down} | "
            f"{fmt(median([r['zaf'] for r in st]), signed=True)}% |"
        )
    print()


def section_prior_signal(cur, prior: str | None):
    if not prior:
        return
    auction = load_auction(cur, prior)
    close = load_close(cur, prior)
    pairs = [
        (auction[c]["zaf"], close[c] / auction[c]["now"] * 100.0 - 100.0)
        for c in auction
        if c in close and auction[c]["now"] and auction[c]["now"] > 0
    ]
    if not pairs:
        return
    print(f"## 7. 前一日（{prior}）竞价信号兑现：竞价价 → 收盘")
    rets = [p[1] for p in pairs]
    print(
        f"- 全市场 n={len(pairs)}：中位 {fmt(median(rets), signed=True)}% · "
        f"胜率 {pct(sum(1 for x in rets if x > 0), len(rets))}%"
    )
    print("| 前日竞价涨幅 | 只数 | 收盘收益中位 | 胜率 |")
    print("|---|---|---|---|")
    for label in BUCKET_LABELS:
        group = [p[1] for p in pairs if bucket_of(p[0]) == label]
        if not group:
            continue
        print(
            f"| {label} | {len(group)} | {fmt(median(group), signed=True)}% | "
            f"{pct(sum(1 for x in group if x > 0), len(group))}% |"
        )
    print()


def section_prior_limitup(cur, prior: str | None, valid: list[dict], st_limit: float):
    if not prior:
        return
    prev = load_auction(cur, prior)
    prev_close = load_close(cur, prior)
    names = load_names(cur, prior)
    today = {r["code"]: r for r in valid}
    limit_codes = []
    for code, item in prev.items():
        close = prev_close.get(code)
        if not close or not item["last_close"]:
            continue
        zt = None
        ratio = limit_ratio(code, names.get(code, ""), st_limit)
        if ratio is not None:
            zt = q2(item["last_close"] * (1 + ratio))
        if zt and abs(close - zt) <= 0.011:
            limit_codes.append(code)
    if not limit_codes:
        return
    rows = [today[c] for c in limit_codes if c in today and today[c]["zaf"] is not None]
    if not rows:
        return
    zafs = [r["zaf"] for r in rows]
    still = [
        r
        for r in rows
        if r["zt"] and r["live_now"] and abs(r["live_now"] - r["zt"]) <= 0.001
    ]
    print(f"## 8. 前一日（{prior}）涨停股今日表现")
    print(
        f"- 前日自算涨停 {len(limit_codes)} 只（有今日竞价数据 {len(rows)} 只）："
        f"今日竞价中位 {fmt(median(zafs), signed=True)}%，"
        f"高开占比 {pct(sum(1 for z in zafs if z > 0), len(zafs))}%"
    )
    if any(r["live_now"] is not None for r in rows):
        print(f"- 现在仍涨停 {len(still)} 只")
    print()


def section_sectors(redis: Redis | None, day: str, top: int):
    if redis is None:
        return
    try:
        client = redis.select(2)
        raw = client.hget(f"qm:intraday:market:{day}", "doc")
        if not raw:
            return
        doc = json.loads(raw)
    except Exception:  # noqa: BLE001
        return
    sectors = [s for s in doc.get("sectors") or [] if (s.get("n") or 0) >= 10]
    if not sectors:
        return
    sectors.sort(
        key=lambda s: s.get("chg") if s.get("chg") is not None else -1e9,
        reverse=True,
    )
    ts = doc.get("ts")
    when = datetime.fromtimestamp(ts, TZ).strftime("%H:%M:%S") if ts else "?"
    lag = f"，滞后 {int(time.time() - ts)}s" if ts and time.time() - ts > 120 else ""
    print(f"## 9. 板块强弱（盘中 {when}{lag}，n≥10）")
    print("| 方向 | 板块 | 均涨 | 涨/跌 | 涨停数 |")
    print("|---|---|---|---|---|")
    for label, group in (("强", sectors[:top]), ("弱", sectors[-top:][::-1])):
        for s in group:
            print(
                f"| {label} | {s.get('name')} | {fmt(s.get('chg'), signed=True)}% | "
                f"{s.get('up')}/{s.get('down')} | {s.get('limit_up', 0)} |"
            )
    print()


def section_paid_feed(redis: Redis | None, day: str):
    if redis is None:
        return
    try:
        client = redis.select(2)
        raw = client.get("qm:call_auction:status")
        height = client.hlen(f"qm:call_auction:{day}")
    except Exception:  # noqa: BLE001
        return
    print("## 10. 付费逐笔竞价（call_auction_watch）")
    if not raw:
        print("- 无状态键：任务未运行或从未成功。")
    else:
        try:
            status = json.loads(raw)
        except (TypeError, ValueError):
            status = {"raw": raw}
        print(
            f"- 最近采样 {status.get('sample')} @ {status.get('at')}；"
            f"失败={status.get('failed')}；rows_total={status.get('rows_total')}"
        )
        if status.get("errors"):
            print(f"- errors: {status['errors']}")
    print(f"- `qm:call_auction:{day}` 行数：{height}（status 键为任务最新心跳）")
    print()


# ── main ─────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="全市场集合竞价分析")
    parser.add_argument("--date", help="交易日 YYYYMMDD（默认今天，无数据则取最新）")
    parser.add_argument("--live", action="store_true", help="接入盘中快照做对照")
    parser.add_argument("--sector", action="store_true", help="输出盘中板块强弱")
    parser.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    parser.add_argument("--top", type=int, default=10, help="各榜单行数（默认 10）")
    parser.add_argument(
        "--min-vol", type=float, default=2000, help="量比统计最小竞价量（手）"
    )
    parser.add_argument(
        "--st-limit",
        type=float,
        default=10.0,
        choices=[5.0, 10.0],
        help="ST 主板涨跌幅（实测 2026-12 为 10，默认 10）",
    )
    args = parser.parse_args()

    env = load_env()
    conn = connect_db(env)
    cur = conn.cursor()
    day, prior = resolve_dates(cur, args.date)
    names = load_names(cur, day)
    auction = load_auction(cur, day)
    dayvol = load_dayvol(cur, prior) if prior else {}
    ltsz = load_ltsz(cur, prior or day)
    redis = Redis(env)
    snaps, when = load_live(redis, list(auction)) if args.live else ({}, None)
    rows = build_rows(auction, names, dayvol, ltsz, snaps, args.st_limit)
    valid = valid_rows(rows)

    if args.json:
        summary = {
            "date": day,
            "prior": prior,
            "rows": len(rows),
            "valid": len(valid),
            "no_match": len(rows) - len(valid),
            "breadth": {
                "up": sum(1 for r in valid if r["zaf"] > 0),
                "down": sum(1 for r in valid if r["zaf"] < 0),
                "flat": sum(1 for r in valid if r["zaf"] == 0),
                "median_zaf": median([r["zaf"] for r in valid]),
            },
            "live": {
                "at": when,
                "up": sum(
                    1 for r in valid if r["live_zaf"] is not None and r["live_zaf"] > 0
                ),
                "down": sum(
                    1 for r in valid if r["live_zaf"] is not None and r["live_zaf"] < 0
                ),
            },
            "limit_up_at_auction": [
                {"code": r["code"], "name": r["name"], "vol": r["vol"]}
                for r in valid
                if r["zt"] and abs(r["auction"] - r["zt"]) <= 0.001
            ],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    section_data_quality(rows, valid, day, prior, when)
    section_breadth(valid)
    section_signal(valid)
    section_limits(valid, args.top, bool(snaps))
    section_volume(valid, args.top, args.min_vol, bool(snaps))
    section_cap(valid)
    section_board(valid)
    section_prior_signal(cur, prior)
    section_prior_limitup(cur, prior, valid, args.st_limit)
    if args.sector:
        section_sectors(redis, day, args.top)
    section_paid_feed(redis, day)
    redis.close()
    conn.close()


if __name__ == "__main__":
    main()
