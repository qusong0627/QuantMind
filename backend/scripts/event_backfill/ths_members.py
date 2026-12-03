"""同花顺行业/概念成员历史回填（zzshare）。

一次 ``ths_board_members(history=True, date=最新快照日)`` 即可拿到该板块全部
调入调出区间；948 个板块约 950 次请求。区间语义 ``[time_in, time_out)``。

覆盖：源端成员总覆盖自 2008-05-28 起，各板块 ``membership_coverage_start``
不同；覆盖起点之前无法补。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pandas as pd

from . import store

MIN_INTERVAL = 0.6
_last_call = [0.0]


def _throttle() -> None:
    wait = MIN_INTERVAL - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()


def _api():
    from zzshare.client import DataApi

    token = (
        os.environ.get("ZZSHARE_TOKEN")
        or Path(os.path.expanduser("~/.config/zzshare/token"))
        .read_text(encoding="utf-8")
        .strip()
    )
    return DataApi(token=token, timeout=(5, 30), max_retries=2)


def _symbol(code: str) -> str:
    code = str(code).zfill(6) if str(code).isdigit() else str(code)
    if code.startswith("6"):
        return f"{code}.SH"
    if code.startswith(("4", "8")):
        return f"{code}.BJ"
    return f"{code}.SZ"


def fetch_boards(api) -> tuple[pd.DataFrame, str]:
    rows: list[dict] = []
    snapshot = ""
    for kind in ("industry", "concept"):
        resp = api.ths_boards(kind=kind, date=None)
        snapshot = max(snapshot, str(resp.get("date") or ""))
        for b in resp.get("items") or []:
            rows.append(
                {
                    "plate_code": b.get("plate_code"),
                    "plate_name": b.get("plate_name"),
                    "kind": kind,
                    "plate_type": b.get("plate_type"),
                    "industry_level": b.get("industry_level"),
                    "date_in": b.get("date_in"),
                    "date_out": b.get("date_out"),
                    "parent_plate_code": b.get("parent_plate_code"),
                    "membership_coverage_start": b.get("membership_coverage_start"),
                }
            )
    df = pd.DataFrame(rows).drop_duplicates("plate_code")
    return df, snapshot


def run_ths_members(resume: bool = True) -> dict:
    api = _api()
    cp = store.Checkpoint()
    boards, snapshot = fetch_boards(api)
    store.write_table("ths_members/boards.parquet", boards)
    by_board = store.event_dir() / "ths_members" / "by_board"
    by_board.mkdir(parents=True, exist_ok=True)

    done = skipped = uncovered = failed = intervals_total = 0
    try:
        for b in boards.itertuples(index=False):
            code = str(b.plate_code)
            if resume and cp.status("ths_board", code) == "done":
                skipped += 1
                continue
            try:
                _throttle()
                resp = api.ths_board_members(
                    kind=b.kind, code=code, date=snapshot, history=True
                )
                items = resp.get("items") or []
                rows = [
                    {
                        "plate_code": code,
                        "plate_name": b.plate_name,
                        "kind": b.kind,
                        "plate_type": b.plate_type,
                        "stock_code": str(it.get("stock_code")).zfill(6),
                        "symbol": _symbol(it.get("stock_code")),
                        "stock_name": it.get("stock_name"),
                        "time_in": it.get("time_in"),
                        "time_out": it.get("time_out"),
                        "membership_coverage_start": b.membership_coverage_start,
                    }
                    for it in items
                ]
                df = pd.DataFrame(rows)
                out = by_board / f"{code}.parquet"
                tmp = out.with_suffix(".parquet.tmp")
                df.to_parquet(tmp, index=False)
                os.replace(tmp, out)
                intervals_total += len(df)
                done += 1
                cp.mark("ths_board", code, "done", f"items={len(df)}")
            except Exception as exc:  # noqa: BLE001 — 板块级失败不阻塞全量
                msg = str(exc)
                if "not covered" in msg.lower() or "coverage" in msg.lower():
                    uncovered += 1
                    cp.mark("ths_board", code, "uncovered", msg[:300])
                else:
                    failed += 1
                    cp.mark("ths_board", code, "error", msg[:300])
            if (done + uncovered + failed) % 100 == 0:
                print(
                    f"[ths] {code} done={done} uncovered={uncovered} failed={failed}",
                    flush=True,
                )
    finally:
        try:
            api.close()
        finally:
            cp.close()

    files = sorted(by_board.glob("*.parquet"))
    if files:
        frames = [pd.read_parquet(f) for f in files]
        intervals = pd.concat(frames, ignore_index=True).drop_duplicates(
            ["plate_code", "stock_code", "time_in"]
        )
    else:
        intervals = pd.DataFrame()
    store.write_table("ths_members/intervals.parquet", intervals)

    stats = {
        "job": "ths_members",
        "snapshot": snapshot,
        "boards": len(boards),
        "boards_done": done,
        "boards_skipped": skipped,
        "uncovered": uncovered,
        "failed": failed,
        "intervals": int(len(intervals)),
    }
    store.update_manifest(
        "ths_members",
        {
            "source": "zzshare ths_board_members(history=True)",
            "snapshot": snapshot,
            "boards": len(boards),
            "intervals": int(len(intervals)),
            "caveats": [
                "区间语义 [time_in, time_out)；time_out=None 表示截至快照日仍有效",
                "成员总覆盖自 2008-05-28 起，各板块 membership_coverage_start 不同",
                "覆盖起点之前无法回填；板块列表 2010 年起逐步扩充",
            ],
            "stats": stats,
        },
    )
    return stats
