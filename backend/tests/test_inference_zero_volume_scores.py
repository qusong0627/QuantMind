import json

import pandas as pd
import pytest

from backend.services.engine.inference.pred_merge import merge_signals_into_pred
from backend.services.engine.inference.zero_volume_scores import zero_volume_symbols


DATA_DAY = "2026-12-28"
NEXT_DAY = "2026-12-29"


@pytest.fixture
def model_dir(tmp_path, monkeypatch):
    quantdb = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(quantdb))
    monkeypatch.delenv("INFERENCE_EXCLUDE_ST", raising=False)
    listing = quantdb / "2_base_sector" / "instrument_detail"
    listing.mkdir(parents=True)
    pd.DataFrame(
        [
            ("002528.SZ", "*ST英飞", 0.0, 1),
            ("000001.SZ", "平安银行", 0.0, 0),
            ("000002.SZ", "已退市", 1.0, 0),
            ("000003.SZ", "状态未知", None, 0),
            ("000004.SZ", "有成交", 0.0, 0),
            ("000005.SZ", "成交量未知", 0.0, 0),
            ("000006.SZ", "行情冲突", 0.0, 0),
        ],
        columns=["Symbol", "Name", "IsQuitGP", "IsSTGP"],
    ).to_parquet(listing / "instrument_list.parquet", index=False)
    bars = pd.DataFrame(
        [
            ("SZ002528", 4.94, 0.0),
            ("000001.SZ", 10.0, 0.0),
            ("000002.SZ", 10.0, 0.0),
            ("000003.SZ", 10.0, 0.0),
            ("000004.SZ", 10.0, 100.0),
            ("000005.SZ", 10.0, None),
            ("000006.SZ", 10.0, 0.0),
            ("000006.SZ", 10.0, 100.0),
        ],
        columns=["symbol", "close", "volume"],
    )
    for day in (DATA_DAY, NEXT_DAY):
        partition = (
            quantdb / "1_kline_data" / "daily_unadjusted" / f"dt={day.replace('-', '')}"
        )
        partition.mkdir(parents=True)
        bars.to_parquet(partition / "data.parquet", index=False)

    model = tmp_path / "model"
    model.mkdir()
    (model / "metadata.json").write_text(
        json.dumps(
            {
                "data_source": "quantdb_factors",
                "context": {"market": "CN"},
                "factor_source": "l1_l2_factors",
            }
        ),
        encoding="utf-8",
    )
    return model


def test_zero_volume_scores_use_daily_bars_and_listing_status(model_dir, monkeypatch):
    assert zero_volume_symbols(model_dir, [DATA_DAY]) == {
        DATA_DAY: {"002528.SZ", "000001.SZ"}
    }
    monkeypatch.setenv("INFERENCE_EXCLUDE_ST", "true")
    assert zero_volume_symbols(model_dir, [DATA_DAY]) == {DATA_DAY: {"000001.SZ"}}


def test_existing_day_repair_fills_only_missing_zero_volume_scores(model_dir):
    pred_file = model_dir / "pred.parquet"
    pd.DataFrame(
        [{"symbol": "000001.SZ", "trade_date": pd.Timestamp(DATA_DAY), "pred": -0.125}]
    ).to_parquet(pred_file, index=False)

    assert (
        merge_signals_into_pred(pred_file, [], zero_volume_dates=[DATA_DAY, NEXT_DAY])
        == 1
    )
    pred = pd.read_parquet(pred_file)
    assert pred["trade_date"].unique().tolist() == [pd.Timestamp(DATA_DAY)]
    assert pred.set_index("symbol")["pred"].to_dict() == {
        "000001.SZ": -0.125,
        "002528.SZ": 0.0,
    }
    daily = model_dir / "pred_daily" / "dt=20261228" / "data.parquet"
    assert pd.read_parquet(daily).set_index("symbol")["score"]["002528.SZ"] == 0.0
    assert merge_signals_into_pred(pred_file, [], zero_volume_dates=[DATA_DAY]) == 0


def test_regular_merge_adds_zero_volume_scores_without_factor_rows(model_dir):
    path = model_dir / "pred.parquet"
    signals = [{"symbol": "000004.SZ", "score": -0.25}]
    assert (
        merge_signals_into_pred(path, [(DATA_DAY, signals)], create_if_missing=True)
        == 3
    )
    assert pd.read_parquet(path).set_index("symbol")["pred"].to_dict() == {
        "000001.SZ": 0.0,
        "000004.SZ": -0.25,
        "002528.SZ": 0.0,
    }
