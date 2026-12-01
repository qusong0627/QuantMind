"""QuantFutures canonical parquet 读取层。"""

from __future__ import annotations

import pandas as pd
import pytest

from backend.shared.futures_factors.panel import (
    DataPaths,
    load_contract_meta,
    load_contracts,
    load_inventory,
    load_main_continuous,
    load_member_positions,
    load_spot_basis,
    load_warehouse,
)


def _write_partition(path, dt: str, frame: pd.DataFrame) -> None:
    directory = path / f"dt={dt}"
    directory.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(directory / "data.parquet", index=False)


@pytest.fixture
def paths(tmp_path) -> DataPaths:
    root = tmp_path / "quantfutures"
    main = root / "1_kline_data" / "daily_forward"
    _write_partition(
        main,
        "20260105",
        pd.DataFrame(
            {
                "symbol": ["CU0.CN", "AL0.CN", "CL.FUT"],
                "time": ["2026-01-05"] * 3,
                "open": [100.0, 200.0, 70.0],
                "high": [101.0, 201.0, 71.0],
                "low": [99.0, 199.0, 69.0],
                "close": [100.0, 200.0, 70.0],
                "volume": [10, 20, 0],
                "amount": [1000.0, 4000.0, 0.0],
            }
        ),
    )
    _write_partition(
        main,
        "20260106",
        pd.DataFrame(
            {
                "symbol": ["CU0.CN", "AL0.CN"],
                "time": ["2026-01-06"] * 2,
                "open": [101.0, 201.0],
                "high": [102.0, 202.0],
                "low": [100.0, 200.0],
                "close": [101.0, 201.0],
                "volume": [11, 21],
                "amount": [1111.0, 4221.0],
            }
        ),
    )

    contracts = root / "2_base_sector" / "contracts_daily"
    contracts.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "symbol": ["CU2601.CN", "CU2601.CN"],
            "time": ["2026-01-05", "2026-01-06"],
            "open": [100.0, 101.0],
            "high": [101.0, 102.0],
            "low": [99.0, 100.0],
            "close": [100.0, 101.0],
            "volume": [10, 11],
            "amount": [1000.0, 1111.0],
            "open_interest": [500, 510],
            "settlement": [100.0, 101.0],
        }
    ).to_parquet(contracts / "CU2601.CN.parquet", index=False)

    basis = root / "2_base_sector" / "spot_basis"
    _write_partition(
        basis,
        "20260105",
        pd.DataFrame(
            {
                "symbol": ["cu", "al"],
                "time": ["2026-01-05", "2026-01-05"],
                "spot_price": [1000.0, 2000.0],
                "dom_basis": [10.0, 20.0],
                "near_basis": [5.0, 10.0],
                "dom_basis_rate": [0.01, 0.01],
                "near_basis_rate": [0.005, 0.005],
            }
        ),
    )

    inventory = root / "2_base_sector" / "inventory_em"
    inventory.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "symbol": ["CU", "CU"],
            "time": ["2026-01-05", "2026-01-06"],
            "inventory": [1000.0, None],
        }
    ).to_parquet(inventory / "CU.parquet", index=False)

    warehouse = root / "2_base_sector" / "warehouse_receipts"
    _write_partition(
        warehouse,
        "20260105",
        pd.DataFrame(
            {
                "trade_date": ["20260105", "20260105", "20260105"],
                "variety": ["CU", "CU", "AL"],
                "receipt_qty": [100.0, 50.0, 300.0],
            }
        ),
    )

    positions = root / "2_base_sector" / "member_rank_sina"
    _write_partition(
        positions,
        "20260105",
        pd.DataFrame(
            {
                "time": ["2026-01-05", "2026-01-05", "2026-01-05"],
                "variety": ["CU", "CU", "AL"],
                "side": ["Long", "SHORT", "long"],
                "rank": [1, 1, 1],
                "size": [100.0, 90.0, None],
            }
        ),
    )

    meta = root / "2_base_sector" / "contract_meta"
    _write_partition(
        meta,
        "20260105",
        pd.DataFrame(
            {
                "time": ["2026-01-05"],
                "symbol": ["CU2601.CN"],
                "expire_date": ["2026-01-15"],
                "last_trade_date": ["2026-01-15"],
            }
        ),
    )
    return DataPaths(root)


class TestDataPaths:
    def test_properties_point_at_canonical_layout(self, tmp_path):
        paths = DataPaths(tmp_path)
        assert paths.main_continuous == tmp_path / "1_kline_data" / "daily_forward"
        assert paths.contracts_daily == tmp_path / "2_base_sector" / "contracts_daily"
        assert paths.contract_meta == tmp_path / "2_base_sector" / "contract_meta"

    def test_from_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("QM_QUANTFUTURES_DATA_DIR", str(tmp_path))
        assert DataPaths.from_env().root == tmp_path


class TestLoadMainContinuous:
    def test_filters_domestic_and_adds_variety(self, paths):
        out = load_main_continuous(paths)
        assert set(out["symbol"]) == {"CU0.CN", "AL0.CN"}
        assert set(out["variety"]) == {"CU", "AL"}
        assert len(out) == 4

    def test_filters_requested_varieties(self, paths):
        out = load_main_continuous(paths, varieties=["cu"])
        assert set(out["variety"]) == {"CU"}
        assert len(out) == 2


class TestLoadContracts:
    def test_normalizes_and_dates(self, paths):
        out = load_contracts(paths)
        assert set(out["variety"]) == {"CU"}
        assert out["contract_year"].tolist() == [2026, 2026]
        assert out["contract_month"].tolist() == [1, 1]
        assert out["last_trade_date"].isna().all()

    def test_date_and_variety_filters(self, paths):
        out = load_contracts(paths, start="2026-01-06", end="2026-01-06")
        assert len(out) == 1
        assert out["time"].iloc[0] == pd.Timestamp("2026-01-06")
        assert load_contracts(paths, varieties=["AL"]).empty


class TestLoadAuxiliary:
    def test_spot_basis_uppercases_variety(self, paths):
        out = load_spot_basis(paths)
        assert set(out["variety"]) == {"CU", "AL"}
        assert out["dom_basis_rate"].notna().all()

    def test_inventory_drops_missing_rows(self, paths):
        out = load_inventory(paths)
        assert len(out) == 1
        assert out["inventory"].iloc[0] == pytest.approx(1000.0)

    def test_warehouse_parses_date_and_sums_receipts(self, paths):
        out = load_warehouse(paths)
        cu = out[out["variety"] == "CU"]
        assert len(cu) == 1
        assert cu["receipt_qty"].iloc[0] == pytest.approx(150.0)
        assert cu["time"].iloc[0] == pd.Timestamp("2026-01-05")

    def test_member_positions_normalizes_side(self, paths):
        out = load_member_positions(paths)
        assert set(out["side"]) == {"long", "short"}
        assert out["size"].notna().all()
        assert len(out) == 2

    def test_contract_meta_is_passthrough(self, paths):
        out = load_contract_meta(paths)
        assert set(out["symbol"]) == {"CU2601.CN"}


class TestMissingDirectories:
    def test_empty_aux_directories_return_empty_frames(self, tmp_path):
        paths = DataPaths(tmp_path / "missing")
        assert load_spot_basis(paths).empty
        assert load_inventory(paths).empty
        assert load_warehouse(paths).empty
        assert load_member_positions(paths).empty
        assert load_contract_meta(paths).empty
