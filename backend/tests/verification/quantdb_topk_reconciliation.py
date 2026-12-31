"""Run the isolated OSS TopK reconciliation against real QuantDB Parquet."""

from __future__ import annotations

import argparse
import json
import os
import time
from contextvars import ContextVar
from datetime import date, timedelta
from math import isclose
from pathlib import Path

import httpx
import numpy as np

from backend.shared.quantdb_reader import QDB
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.strategy_runtime.quantdb_topk import (
    QuantDBTopKSpec,
    load_topk_scores,
)

OUTPUT = Path(os.getenv("QM_TOPK_AUDIT_OUTPUT", "/audit"))
CACHE = Path(os.getenv("QLIB_PROVIDER_URI", "/app/db/qlib-reference"))
SYMBOLS = [
    "000001.SZ",
    "000002.SZ",
    "000333.SZ",
    "000858.SZ",
    "600000.SH",
    "600036.SH",
    "600519.SH",
    "601318.SH",
]
BENCHMARK = "000300.SH"
START = date(2026, 8, 3)
END = date(2026, 8, 18)
CAPITAL = 1_000_000


def write_json(name, value):
    path = OUTPUT / name
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(name):
    return json.loads((OUTPUT / name).read_text(encoding="utf-8"))


def prepare():
    """Build a Qlib binary cache from the same Parquet used by the sandbox."""
    warmup = START - timedelta(days=14)
    tail = END + timedelta(days=5)
    calendar = QDB.trading_days(warmup, tail)
    days = [day for day in calendar if START <= day <= END]
    if len(days) < 2 or calendar[0] >= START or calendar[-1] <= END:
        raise ValueError("QuantDB 日历缺少对账区间或相邻交易日")

    fields = ["open", "high", "low", "close", "volume"]
    raw = QDB.range("kline", warmup, tail, SYMBOLS, adjust="none", columns=fields)
    adjusted = QDB.range(
        "kline", warmup, tail, SYMBOLS, adjust="hfq", columns=["close"]
    )
    index = QDB.range("index_kline", warmup, tail, [BENCHMARK], columns=fields)
    (CACHE / "calendars").mkdir(parents=True)
    (CACHE / "instruments").mkdir()
    (CACHE / "calendars/day.txt").write_text(
        "\n".join(map(str, calendar)) + "\n", encoding="utf-8"
    )
    instruments = []
    factors = {}
    closes = {}
    for symbol in [*SYMBOLS, BENCHMARK]:
        market_data = index if symbol == BENCHMARK else raw
        frame = market_data.loc[market_data.symbol.eq(symbol)]
        frame = frame.set_index(frame.trade_date.dt.date).reindex(calendar)
        if not np.isfinite(frame[fields]).all().all() or (frame["close"] <= 0).any():
            raise ValueError(f"{symbol} 缺少可用的 Parquet 行情")
        if symbol == BENCHMARK:
            factor = np.ones(len(calendar))
        else:
            hfq = adjusted.loc[adjusted.symbol.eq(symbol)]
            ratio = (
                hfq.set_index(hfq.trade_date.dt.date)["close"].reindex(calendar)
                / frame["close"]
            )
            factor = ratio / ratio.iloc[0]
            if not np.isfinite(factor).all() or not (factor > 0).all():
                raise ValueError(f"{symbol} 缺少可用的复权因子")
        factors[symbol] = dict(zip(map(str, calendar), map(float, factor), strict=True))
        closes[symbol] = {str(day): float(frame.at[day, "close"]) for day in days}
        code = StockCodeUtil.to_qlib(symbol)
        instruments.append(f"{code}\t{calendar[0]}\t{calendar[-1]}")
        feature_dir = CACHE / "features" / code
        feature_dir.mkdir(parents=True)
        values = {key: frame[key] * factor for key in fields if key != "volume"}
        values.update(volume=frame["volume"] / factor, factor=factor)
        for field, data in values.items():
            np.r_[0, data].astype("<f4").tofile(feature_dir / f"{field}.day.bin")
    (CACHE / "instruments/all.txt").write_text(
        "\n".join(instruments) + "\n", encoding="utf-8"
    )
    scores = load_topk_scores(
        QuantDBTopKSpec(factor="turn_5", symbols=SYMBOLS), START, END
    )
    if scores.days != days:
        raise ValueError("QuantDB 行情和因子日历不一致")
    write_json(
        "input.json",
        {
            "days": list(map(str, days)),
            "factors": factors,
            "raw_closes": closes,
            "signal_digest": scores.digest,
            "scores": {str(day): values for day, values in scores.scores.items()},
        },
    )


def worker():
    """Observe Qlib's actual decisions and daily account without changing execution."""
    from celery.signals import task_prerun

    from backend.services.engine.qlib_app import tasks
    from backend.services.engine.qlib_app.services import backtest_service_runtime
    from backend.services.engine.qlib_app.utils import recording_strategy

    factors = read_json("input.json")["factors"]
    generate = recording_strategy.RedisRecordingStrategy.generate_trade_decision
    backtest = backtest_service_runtime.backtest
    decisions = []
    current_audit_task = ContextVar("audit_task_id")

    @task_prerun.connect(weak=False)
    def remember_task(task_id: str, **_):
        current_audit_task.set(task_id)

    def capture_decision(strategy, *args, **kwargs):
        decision = generate(strategy, *args, **kwargs)
        step = strategy.trade_calendar.get_trade_step()
        if step > 0 and step % strategy.rebalance_days == 0:
            day, _ = strategy.trade_calendar.get_step_time(step)
            prior, prior_end = strategy.trade_calendar.get_step_time(step, shift=1)
            scores = strategy.signal.get_signal(start_time=prior, end_time=prior_end)
            ranked = sorted(
                scores.items(),
                key=lambda item: (-item[1], StockCodeUtil.to_suffix(item[0])),
            )
            orders = decision.get_decision()
            decisions.append(
                {
                    "date": day.date().isoformat(),
                    "signal_date": prior.date().isoformat(),
                    "ranked": [StockCodeUtil.to_suffix(code) for code, _ in ranked],
                    "sell": [
                        StockCodeUtil.to_suffix(o.stock_id)
                        for o in orders
                        if not o.direction
                    ],
                    "buy": [
                        StockCodeUtil.to_suffix(o.stock_id)
                        for o in orders
                        if o.direction
                    ],
                }
            )
        return decision

    def capture_account(*args, **kwargs):
        audit_id = current_audit_task.get()
        decisions.clear()
        portfolio, indicators = backtest(*args, **kwargs)
        report, holdings = portfolio["1day"]
        account = []
        for stamp, row in report.iterrows():
            day = stamp.date().isoformat()
            position = holdings[stamp]
            assets = {
                StockCodeUtil.to_suffix(code): [
                    float(position.get_stock_amount(code)),
                    float(position.get_stock_price(code)),
                ]
                for code in position.get_stock_list()
            }
            account.append(
                {
                    "date": day,
                    "cash": float(row["cash"]),
                    "equity": float(row["account"]),
                    "adjusted_assets": assets,
                    "positions": {
                        symbol: quantity * factors[symbol][day]
                        for symbol, (quantity, _) in assets.items()
                    },
                }
            )
        write_json(
            f"qlib-ledger-{audit_id}.json", {"decisions": decisions, "account": account}
        )
        return portfolio, indicators

    recording_strategy.RedisRecordingStrategy.generate_trade_decision = capture_decision
    backtest_service_runtime.backtest = capture_account
    tasks.celery_app.worker_main(
        ["worker", "--pool=solo", "--loglevel=INFO", "-Q", "qlib_backtest_srv"]
    )


def http_json(response):
    if not response.is_success:
        raise RuntimeError(
            f"HTTP {response.status_code} {response.url.path}: {response.text}"
        )
    return response.json()


def completed_run(client, request):
    result = http_json(
        client.post(
            "/api/v1/qlib/backtest", params={"async_mode": "true"}, json=request
        )
    )
    backtest_id = result["backtest_id"]
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        status = http_json(client.get(f"/api/v1/qlib/backtest/{backtest_id}/status"))
        if status["status"] == "completed":
            return http_json(client.get(f"/api/v1/qlib/results/{backtest_id}"))
        if status["status"] in {"failed", "cancelled", "not_found"}:
            detail = client.get(f"/api/v1/qlib/results/{backtest_id}")
            error = detail.json().get("error_message") if detail.is_success else None
            raise RuntimeError(f"{request['engine']} {backtest_id}: {error or status}")
        time.sleep(1)
    raise TimeoutError(f"{request['engine']} {backtest_id} 未在验收时限内完成")


def persisted_runs(results):
    from sqlalchemy import create_engine, text
    from backend.shared.utils import normalize_user_id

    uri = os.environ["DATABASE_URL"].replace("+asyncpg", "+psycopg2")
    engine = create_engine(uri)
    try:
        with engine.connect() as conn:
            for result in results:
                actual = conn.execute(
                    text(
                        "SELECT status, engine, user_id, tenant_id FROM qlib_backtest_runs "
                        "WHERE backtest_id = :id"
                    ),
                    {"id": result["backtest_id"]},
                ).one()
                assert tuple(actual) == (
                    "completed",
                    result["engine"],
                    normalize_user_id("1"),
                    "default",
                ), actual
    finally:
        engine.dispose()


def reconcile(pandas, qlib, qlib_ledger, inputs):
    expected_digest = inputs["signal_digest"]
    for result in [pandas, qlib]:
        assert result["config"]["signal_meta"]["signal_digest"] == expected_digest
    assert pandas["config"]["topk_decisions"] == qlib_ledger["decisions"]
    assert not [row for row in pandas["order_results"] if row["status"] == "rejected"]
    assert sum(len(d["sell"]) + len(d["buy"]) for d in qlib_ledger["decisions"]) == len(
        qlib["trades"]
    )

    def trade_key(row):
        return tuple(row[key] for key in ("date", "symbol", "action", "quantity"))

    trade_diffs = []
    cash_diffs = {}
    for left, right in zip(
        sorted(pandas["trades"], key=trade_key),
        sorted(qlib["trades"], key=trade_key),
        strict=True,
    ):
        assert trade_key(left) == trade_key(right), (left, right)
        price_delta = right["price"] - left["price"]
        fee_delta = right["commission"] - left["commission"]
        amount_delta = right["totalAmount"] - left["totalAmount"]
        assert abs(price_delta) < 0.0002 and abs(fee_delta) < 0.01, (left, right)
        sign = -1 if left["action"] == "buy" else 1
        day = left["date"]
        cash_diffs[day] = cash_diffs.get(day, 0.0) + sign * amount_delta - fee_delta
        trade_diffs.append(
            {
                "trade": trade_key(left),
                "price_delta": price_delta,
                "fee_delta": fee_delta,
                "amount_delta": amount_delta,
            }
        )
    assert trade_diffs, "空交易样本无法验证撮合"

    daily = []
    explained_cash = 0.0
    equity = {row["date"]: row["value"] for row in pandas["equity_curve"]}
    for day, left, right in zip(
        inputs["days"], pandas["account_curve"], qlib_ledger["account"], strict=True
    ):
        assert day == left["date"] == right["date"]
        assert left["positions"].keys() == right["positions"].keys()
        for symbol, qty in left["positions"].items():
            assert isclose(qty, right["positions"][symbol], rel_tol=0, abs_tol=0.01)
        explained_cash += cash_diffs.get(day, 0.0)
        cash_delta = right["cash"] - left["cash"]
        mark_delta = sum(
            quantity * price
            - left["positions"][symbol] * inputs["raw_closes"][symbol][day]
            for symbol, (quantity, price) in right["adjusted_assets"].items()
        )
        equity_delta = right["equity"] - equity[day]
        assert isclose(cash_delta, explained_cash, rel_tol=0, abs_tol=1e-6)
        assert isclose(
            equity_delta, explained_cash + mark_delta, rel_tol=0, abs_tol=1e-6
        )
        assert abs(cash_delta) < 0.10 and abs(equity_delta) < 0.10
        daily.append(
            {
                "date": day,
                "cash_delta": cash_delta,
                "mark_delta": mark_delta,
                "equity_delta": equity_delta,
                "pandas_equity": equity[day],
                "qlib_equity": right["equity"],
            }
        )
    return {"signal_digest": expected_digest, "trades": trade_diffs, "daily": daily}


def run():
    inputs = read_json("input.json")
    request = {
        "user_id": "1",
        "tenant_id": "default",
        "strategy_type": "TopkDropout",
        "strategy_params": {"topk": 5, "n_drop": 1, "rebalance_days": 1},
        "quantdb_topk": {
            "symbols": SYMBOLS,
            "factor": "turn_5",
            "expected_signal_digest": inputs["signal_digest"],
        },
        "start_date": str(START),
        "end_date": str(END),
        "benchmark": BENCHMARK,
        "use_vectorized": False,
        "signal_lag_days": 1,
        "deal_price": "open",
        "initial_capital": CAPITAL,
        "commission": 0.0003,
        "min_commission": 5,
        "stamp_duty": 0.0005,
        "transfer_fee": 0.00001,
        "transfer_fee_all_markets": True,
        "min_transfer_fee": 0,
        "impact_cost_coefficient": 0,
        "execution_slippage_bps": 0,
    }
    write_json("request.json", request)
    headers = {"X-Internal-Call": os.environ["INTERNAL_CALL_SECRET"], "X-User-Id": "1"}
    with httpx.Client(
        base_url="http://engine:8001", headers=headers, timeout=15, trust_env=False
    ) as client:
        pandas = completed_run(client, dict(request, engine="pandas"))
        write_json("pandas.json", pandas)
        qlib = completed_run(client, dict(request, engine="qlib"))
        write_json("qlib.json", qlib)
        for result in (pandas, qlib):
            denied = client.get(
                f"/api/v1/qlib/results/{result['backtest_id']}",
                headers={"X-User-Id": "2"},
            )
            assert denied.status_code == 404, denied.status_code
    persisted_runs((pandas, qlib))
    ledger = read_json(f"qlib-ledger-{qlib['backtest_id']}.json")
    report = reconcile(pandas, qlib, ledger, inputs)
    write_json("reconciliation.json", report)
    print(
        f"Pandas/Qlib 对账通过，{len(report['trades'])} 笔成交，{len(report['daily'])} 个交易日"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("prepare", "worker", "run"))
    {"prepare": prepare, "worker": worker, "run": run}[parser.parse_args().step]()
