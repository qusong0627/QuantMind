"""事件回填的统一存储与断点。

目录布局（默认 <repo>/data/quantcustom/events，可用 QM_EVENT_STORE_DIR 覆盖）::

    events/
      lhb/dt=YYYYMMDD/data.parquet
      limit_up_events/dt=YYYYMMDD/data.parquet      # 日线派生
      limit_up_vendor/dt=YYYYMMDD/data.parquet      # zzshare 2019-04+
      limit_up_reason/dt=YYYYMMDD/data.parquet      # zzshare 涨停原因
      breadth/dt=YYYYMMDD/data.parquet              # 日线派生市场宽度
      plates_rank_vendor/dt=YYYYMMDD/data.parquet   # zzshare 2023+
      ths_members/boards.parquet / intervals.parquet
      sentiment/*.parquet
      _checkpoints.sqlite
      _manifest.json
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[3]
EVENT_DIR = Path(
    os.environ.get("QM_EVENT_STORE_DIR", REPO_ROOT / "data/quantcustom/events")
)
QUANTDB_DIR = Path(os.environ.get("QM_QUANTDB_DATA_DIR", REPO_ROOT / "data/quantdb"))


def event_dir() -> Path:
    EVENT_DIR.mkdir(parents=True, exist_ok=True)
    return EVENT_DIR


def _checkpoint_path() -> Path:
    return event_dir() / "_checkpoints.sqlite"


class Checkpoint:
    """按 (job, key) 记录回填进度，可断点续跑。"""

    def __init__(self, path: Path | None = None):
        self.path = path or _checkpoint_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS job_progress (
                job TEXT NOT NULL,
                key TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                extra TEXT,
                PRIMARY KEY (job, key)
            )
            """
        )
        self.conn.commit()

    def status(self, job: str, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT status FROM job_progress WHERE job=? AND key=?", (job, key)
        ).fetchone()
        return row[0] if row else None

    def mark(
        self, job: str, key: str, status: str = "done", extra: str | None = None
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO job_progress(job, key, status, updated_at, extra)
            VALUES(?,?,?,?,?)
            ON CONFLICT(job, key) DO UPDATE SET
                status=excluded.status, updated_at=excluded.updated_at, extra=excluded.extra
            """,
            (job, key, status, datetime.now(timezone.utc).isoformat(), extra),
        )
        self.conn.commit()

    def clear(self, job: str) -> int:
        cur = self.conn.execute("DELETE FROM job_progress WHERE job=?", (job,))
        self.conn.commit()
        return cur.rowcount

    def stats(self, job: str) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, count(*) FROM job_progress WHERE job=? GROUP BY status",
            (job,),
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def close(self) -> None:
        self.conn.close()


def write_partition(dataset: str, date_int: int, df: pd.DataFrame) -> Path:
    """写 ``<dataset>/dt=YYYYMMDD/data.parquet``（原子替换）。"""
    out = event_dir() / dataset / f"dt={int(date_int)}"
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "data.parquet.tmp"
    df.to_parquet(tmp, index=False)
    os.replace(tmp, out / "data.parquet")
    return out / "data.parquet"


def write_table(name: str, df: pd.DataFrame) -> Path:
    """写单文件数据集（如 ``ths_members/intervals.parquet``）。"""
    out = event_dir() / name
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, out)
    return out


def trading_days(start: int | None = None, end: int | None = None) -> list[int]:
    """交易日列表（YYYYMMDD int），来源 QuantDB 日线分区（2010 起）。"""
    root = QUANTDB_DIR / "1_kline_data" / "daily_unadjusted"
    days: list[int] = []
    if root.is_dir():
        for p in root.iterdir():
            name = p.name
            if name.startswith("dt=") and name[3:].isdigit():
                d = int(name[3:])
                if (start is None or d >= start) and (end is None or d <= end):
                    days.append(d)
    return sorted(days)


def iso(date_int: int) -> str:
    s = str(int(date_int))
    return f"{s[:4]}-{s[4:6]}-{s[6:]}"


def json_dumps(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def load_manifest() -> dict:
    p = event_dir() / "_manifest.json"
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — 损坏则重建
            return {}
    return {}


def update_manifest(section: str, payload: dict) -> Path:
    """合并写入清单（数据源/覆盖/口径说明）。"""
    data = load_manifest()
    data[section] = {**data.get(section, {}), **payload}
    data.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
    p = event_dir() / "_manifest.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return p
