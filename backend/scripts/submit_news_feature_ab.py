#!/usr/bin/env python3
"""提交新闻特征正式训练 A/B（CN T+5，LightGBM）。

A：l1_factors 全量目录特征；
B：A + ``news_factors:*``（28 列，跨库 ``库:列``）。

窗口必须覆盖 news_factors 的 2026-06-17 起：
train 2026-06-17~2026-09-25 / valid 2026-10-09~2026-10-30 /
test 2026-11-09~2026-11-27（相邻段 ≥ horizon+1 天 embargo）。

认证走内部调用头（``INTERNAL_CALL_SECRET`` + ``X-User-Id``），不落默认口令。
用法（容器内）::

    python backend/scripts/submit_news_feature_ab.py --dry-run
    python backend/scripts/submit_news_feature_ab.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

BASE = os.getenv("QM_API_BASE", "http://127.0.0.1:8000").rstrip("/") + "/api/v1"
USER_ID = os.getenv("QM_INTERNAL_USER_ID", "10000001")
TENANT = os.getenv("QM_INTERNAL_TENANT_ID", "default")
TARGET = {"id": "cn_ret_5d_open_rank", "version": 1}


def _headers() -> dict[str, str]:
    secret = os.getenv("INTERNAL_CALL_SECRET", "").strip()
    if not secret:
        raise SystemExit("INTERNAL_CALL_SECRET 未设置（fail-closed）")
    return {
        "X-Internal-Call": secret,
        "X-User-Id": USER_ID,
        "X-Tenant-Id": TENANT,
        "Content-Type": "application/json",
    }


def _catalog_keys(client: httpx.Client, lib: str) -> tuple[str, list[str]]:
    r = client.get(
        f"{BASE}/models/feature-catalog",
        params={"market": "CN", "factor_source": lib},
        headers=_headers(),
        timeout=60,
    )
    if r.status_code != 200:
        raise SystemExit(f"拉目录失败 {lib}: {r.status_code} {r.text[:200]}")
    data = r.json()
    if data.get("catalog_status") != "ready":
        raise SystemExit(f"目录未就绪 {lib}: {data.get('catalog_status')}")
    keys: list[str] = []
    for cat in data.get("categories") or []:
        for feat in cat.get("features") or []:
            key = str(feat.get("key") or "").strip()
            if key and feat.get("enabled") is not False:
                keys.append(key)
    return str(data.get("version_id") or ""), keys


def _payload(
    *,
    name: str,
    features: list[str],
    l1_version: str,
    news_version: str | None,
    with_news: bool,
) -> dict:
    payload: dict = {
        "job_name": name,
        "display_name": f"新闻特征A/B · {'含新闻' if with_news else '基准'} · T+5_CN",
        "model_type": "lightgbm",
        "features": features,
        "train_start": "2026-06-17",
        "train_end": "2026-09-25",
        "valid_start": "2026-10-09",
        "valid_end": "2026-10-30",
        "test_start": "2026-11-09",
        "test_end": "2026-11-27",
        "pool_id": "pool:all_a_pit",
        "target_ref": TARGET,
        "label_formula": "",
        "label_transform": "rank",
        "execution_price": "open",
        "execution_cost_bps": 0,
        "preprocessing": {
            "enabled": True,
            "winsor": True,
            "winsor_quantiles": [0.025, 0.975],
            "standardize": "rank",
            "fill": "median",
        },
        "sample_weight": {
            "tradeable_mask": True,
            "st": True,
            "date_equal": True,
            "new_listing_days": 120,
            "time_decay_half_life_days": 730,
            "capacity": True,
            "capital_per_name": 50000,
            "max_participation": 0.1,
            "min_lot": 100,
        },
        "context": {
            "market": "CN",
            "benchmark": "SH000905",
            "deal_price": "open",
            "commission_rate": 0.00025,
            "slippage": 0.0005,
            "initial_capital": 1000000,
            "industry_as_feature": False,
        },
        "num_boost_round": 300,
        "early_stopping_rounds": 50,
        "lgb_params": {},
        "factor_selection": {"method": ""},
        "pause_others": False,
        "factor_source": "l1_factors",
        "factor_catalog_version": l1_version,
        "factor_catalog_versions": (
            {"news_factors": news_version} if with_news and news_version else {}
        ),
    }
    return payload


def _db_active_run() -> str | None:
    """全局单飞锁下的活跃训练任务（不论归属）。"""
    import psycopg2

    conn = psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "quantmind-db"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "quantmind"),
        password=os.getenv("POSTGRES_PASSWORD", "quantmind2026"),
        dbname=os.getenv("POSTGRES_DB", "quantmind"),
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM admin_training_jobs "
                "WHERE status IN ('pending','provisioning','running','waiting_callback') "
                "ORDER BY created_at DESC LIMIT 1"
            )
            row = cur.fetchone()
            return str(row[0]) if row else None
    finally:
        conn.close()


def _wait_active(client: httpx.Client, *, timeout_s: int = 10800) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        active = _db_active_run()
        if not active:
            return
        print(f"wait active training {active} ...", flush=True)
        time.sleep(30)
    raise SystemExit("等待活跃训练超时（仍被单飞锁占用）")


def _run_status(client: httpx.Client, run_id: str) -> str:
    r = client.get(f"{BASE}/models/training-runs/{run_id}", headers=_headers(), timeout=60)
    if r.status_code != 200:
        return f"http_{r.status_code}"
    body = r.json()
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    return str(data.get("status") or "unknown")


def _wait_run(client: httpx.Client, run_id: str, *, timeout_s: int = 10800) -> str:
    deadline = time.time() + timeout_s
    last = ""
    while time.time() < deadline:
        status = _run_status(client, run_id)
        if status != last:
            print(f"{run_id} status={status}", flush=True)
            last = status
        if status in {"completed", "failed", "cancelled"}:
            return status
        time.sleep(30)
    return "timeout"


def _wait_strict(client: httpx.Client, run_id: str, *, timeout_s: int = 900) -> dict | None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r = client.get(
            f"{BASE}/models/training-runs/{run_id}/strict-report",
            headers=_headers(),
            timeout=60,
        )
        if r.status_code == 200:
            body = r.json()
            return body.get("data") if isinstance(body.get("data"), dict) else body
        time.sleep(15)
    return None


def _submit(client: httpx.Client, payload: dict) -> str:
    while True:
        r = client.post(
            f"{BASE}/models/run-training",
            headers=_headers(),
            json=payload,
            timeout=120,
        )
        if r.status_code == 409:
            _wait_active(client)
            continue
        print(payload["job_name"], r.status_code)
        if r.status_code >= 300:
            print(r.text[:1000])
            raise SystemExit(1)
        data = r.json()
        print(
            " runId", data.get("runId"),
            "valid", data.get("validFeatureCount"),
            "missing", data.get("missingFeatureCount"),
            "missing_sample", data.get("missingFeatures", [])[:5],
        )
        return str(data.get("runId"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="提交新闻特征训练 A/B")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", choices=["a", "b", "both"], default="both")
    ap.add_argument("--wait", action="store_true", help="等待活跃任务并串行轮询/对比")
    args = ap.parse_args(argv)

    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from backend.shared.news_features import ALL_FEATURE_COLUMNS

    with httpx.Client() as client:
        l1_version, l1_keys = _catalog_keys(client, "l1_factors")
        news_version, news_keys = _catalog_keys(client, "news_factors")
    news_keys = [k for k in news_keys if k in set(ALL_FEATURE_COLUMNS)]
    print(f"l1 {l1_version} · {len(l1_keys)} 特征；news {news_version} · {len(news_keys)} 特征")
    if not news_keys:
        raise SystemExit("news_factors 目录没有可用的新闻特征")

    base = l1_keys
    with_news = [*base, *[f"news_factors:{k}" for k in news_keys]]
    jobs: list[dict] = []
    if args.only in ("a", "both"):
        jobs.append(
            _payload(
                name="news_ab_base_20261206",
                features=base,
                l1_version=l1_version,
                news_version=None,
                with_news=False,
            )
        )
    if args.only in ("b", "both"):
        jobs.append(
            _payload(
                name="news_ab_news_20261206",
                features=with_news,
                l1_version=l1_version,
                news_version=news_version,
                with_news=True,
            )
        )
    if args.dry_run:
        for p in jobs:
            print(p["job_name"], "features", len(p["features"]),
                  "versions", p["factor_catalog_versions"])
        return 0

    run_ids: list[str] = []
    with httpx.Client() as client:
        if args.wait:
            _wait_active(client)
        for p in jobs:
            rid = _submit(client, p)
            run_ids.append(rid)
            if args.wait:
                status = _wait_run(client, rid)
                print(f"{rid} terminal={status}", flush=True)
                if status != "completed":
                    return 1
        if args.wait and len(run_ids) == 2:
            reports = {}
            for rid in run_ids:
                reports[rid] = _wait_strict(client, rid)
            cmp_r = client.get(
                f"{BASE}/models/training-runs/compare",
                params={"ids": ",".join(run_ids)},
                headers=_headers(),
                timeout=120,
            )
            out_dir = Path("/data/news_eval/ab")
            out_dir.mkdir(parents=True, exist_ok=True)
            out = out_dir / f"training_ab_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
            out.write_text(
                json.dumps(
                    {
                        "run_ids": run_ids,
                        "strict_reports": reports,
                        "compare_status": cmp_r.status_code,
                        "compare": (
                            cmp_r.json()
                            if cmp_r.status_code == 200
                            else cmp_r.text[:2000]
                        ),
                    },
                    ensure_ascii=False,
                    indent=1,
                    default=str,
                ),
                encoding="utf-8",
            )
            print(f"→ {out}")
            if cmp_r.status_code == 200:
                body = cmp_r.json()
                print(json.dumps(body, ensure_ascii=False, indent=1)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
