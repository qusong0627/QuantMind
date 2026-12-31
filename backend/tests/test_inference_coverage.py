from datetime import date
import importlib.util
from pathlib import Path
import sys
import types

from backend.shared.inference_coverage import find_inference_gap_dates


def _load_gap_backfill():
    try:
        from backend.services.engine.inference import gap_backfill as mod

        return mod
    except ModuleNotFoundError:
        path = (
            Path(__file__).resolve().parents[1]
            / "services"
            / "engine"
            / "inference"
            / "gap_backfill.py"
        )
        spec = importlib.util.spec_from_file_location("_test_gap_backfill", path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


gap_backfill = _load_gap_backfill()


def test_find_inference_gap_dates_includes_historical_holes(monkeypatch):
    """最大日期已存在时，仍应找出中间漏跑的交易日。"""
    monkeypatch.setattr(
        "backend.shared.inference_coverage.trading_dates_between",
        lambda _start, _end: [
            "2026-08-24",
            "2026-08-25",
            "2026-08-26",
            "2026-08-27",
            "2026-08-28",
        ],
    )

    gaps = find_inference_gap_dates(["2026-08-24", "2026-08-28"], date(2026, 8, 28))

    assert gaps == ["2026-08-25", "2026-08-26", "2026-08-27"]


def test_find_inference_gap_dates_includes_tail_and_excludes_non_trading_days(
    monkeypatch,
):
    monkeypatch.setattr(
        "backend.shared.inference_coverage.trading_dates_between",
        lambda _start, _end: ["2026-08-24", "2026-08-25", "2026-08-28", "2026-08-31"],
    )

    gaps = find_inference_gap_dates(["2026-08-24", "2026-08-28"], "2026-08-31")

    assert gaps == ["2026-08-25", "2026-08-31"]


def test_compute_coverage_estimated_fallback_not_up_to_date_and_backfills_latest_day(
    tmp_path, monkeypatch
):
    """无 pred.parquet 走 QuantDB 预估时：is_up_to_date 必须为 False，且仅补最新可用交易日。"""
    model_dir = tmp_path / "model_a"
    model_dir.mkdir()
    qdir = tmp_path / "quantdb"
    qdir.mkdir()

    class _FakeReader:
        def __init__(self, _qdir, market="CN"):
            self.market = market

        def available_dates(self, _source):
            return ["2026-08-26", "2026-08-27", "2026-08-28"]

    monkeypatch.setattr(
        gap_backfill, "latest_trading_date", lambda: date(2026, 8, 28)
    )
    monkeypatch.setattr(
        gap_backfill, "quantdb_latest_factor_date", lambda _mkt="CN": date(2026, 8, 28)
    )
    fake_mod = types.ModuleType(
        "backend.services.engine.data_platform.quantdb_factor_reader"
    )
    fake_mod.market_data_dir = lambda _mkt: qdir
    fake_mod.QuantDBFactorReader = _FakeReader
    monkeypatch.setitem(
        sys.modules,
        "backend.services.engine.data_platform.quantdb_factor_reader",
        fake_mod,
    )

    cov = gap_backfill.compute_coverage(
        model_id="m1", storage_path=str(model_dir), metadata={}
    )

    assert cov["estimated"] is True
    assert cov["is_up_to_date"] is False
    assert cov["gap_dates"] == ["2026-08-28"]
    assert cov["factor_stale"] is False


def test_compute_coverage_factor_stale_uses_last_valid_date(tmp_path, monkeypatch):
    """因子源落后于日历最新交易日时，以最后有效日为准：截断后无缺口即视为已最新。"""
    model_dir = tmp_path / "model_b"
    model_dir.mkdir()
    (model_dir / "pred.parquet").write_bytes(b"placeholder")

    monkeypatch.setattr(
        gap_backfill, "latest_trading_date", lambda: date(2026, 8, 31)
    )
    monkeypatch.setattr(
        gap_backfill, "quantdb_latest_factor_date", lambda _mkt="CN": date(2026, 8, 28)
    )
    monkeypatch.setattr(
        gap_backfill,
        "read_pred_dates",
        lambda _p: ["2026-08-27", "2026-08-28"],
    )
    monkeypatch.setattr(
        "backend.shared.inference_coverage.trading_dates_between",
        lambda _start, _end: ["2026-08-27", "2026-08-28"],
    )

    cov = gap_backfill.compute_coverage(
        model_id="m2", storage_path=str(model_dir), metadata={}
    )

    assert cov["gap_dates"] == []
    assert cov["factor_stale"] is True
    assert cov["effective_latest_date"] == "2026-08-28"
    assert cov["is_up_to_date"] is True


def test_compute_coverage_empty_storage_or_empty_parquet_has_reason_and_not_up_to_date(
    tmp_path, monkeypatch
):
    """路径缺失或 parquet 无有效日期时，返回 reason 且 is_up_to_date=False。"""
    monkeypatch.setattr(
        gap_backfill, "latest_trading_date", lambda: date(2026, 8, 28)
    )
    monkeypatch.setattr(
        gap_backfill, "quantdb_latest_factor_date", lambda _mkt="CN": date(2026, 8, 28)
    )

    empty_path_cov = gap_backfill.compute_coverage(model_id="m3", storage_path="")
    assert empty_path_cov["is_up_to_date"] is False
    assert empty_path_cov.get("reason")

    model_dir = tmp_path / "model_c"
    model_dir.mkdir()
    (model_dir / "pred.parquet").write_bytes(b"placeholder")
    monkeypatch.setattr(gap_backfill, "read_pred_dates", lambda _p: [])

    empty_parquet_cov = gap_backfill.compute_coverage(
        model_id="m4", storage_path=str(model_dir)
    )
    assert empty_parquet_cov["is_up_to_date"] is False
    assert empty_parquet_cov.get("reason")


def test_compute_coverage_true_up_to_date_when_covered_and_factor_fresh(
    tmp_path, monkeypatch
):
    """有真实覆盖、无缺口且因子未落后时，才返回 is_up_to_date=True。"""
    model_dir = tmp_path / "model_d"
    model_dir.mkdir()
    (model_dir / "pred.parquet").write_bytes(b"placeholder")

    monkeypatch.setattr(
        gap_backfill, "latest_trading_date", lambda: date(2026, 8, 28)
    )
    monkeypatch.setattr(
        gap_backfill, "quantdb_latest_factor_date", lambda _mkt="CN": date(2026, 8, 28)
    )
    monkeypatch.setattr(
        gap_backfill,
        "read_pred_dates",
        lambda _p: ["2026-08-27", "2026-08-28"],
    )
    monkeypatch.setattr(
        "backend.shared.inference_coverage.trading_dates_between",
        lambda _start, _end: ["2026-08-27", "2026-08-28"],
    )

    cov = gap_backfill.compute_coverage(
        model_id="m5", storage_path=str(model_dir), metadata={}
    )

    assert cov["gap_dates"] == []
    assert cov["factor_stale"] is False
    assert cov["is_up_to_date"] is True
