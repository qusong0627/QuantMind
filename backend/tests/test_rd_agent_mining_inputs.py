"""RD-Agent 挖掘回归。无需连接 LLM、数据库或市场数据服务。"""

import importlib.util
import json
from io import BytesIO
import os
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from jinja2 import Template

from backend.services.engine.alpha_agent.launcher import (
    AlphaAgentLauncher,
    EvolutionTask,
)
from backend.services.engine.alpha_agent.mining_windows import ic_window_from_env
from backend.services.engine.rd_agent.mining_inputs import (
    configure_rdagent,
    resolve_symbols,
    scope_panel,
)
from scripts.alpha_agent.run_rd_agent import compute_factor_ic

RD = Path(__file__).resolve().parents[2] / "rd-agent/rdagent"
EXPERIMENT = RD / "scenarios/qlib/experiment"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith(("QLIB_FACTOR_", "QM_MINING_", "QM_VALIDATION_", "QM_QLIB_")):
            monkeypatch.delenv(key)


def load_module(path, name, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def panel():
    rng = np.random.default_rng(2026)
    returns = rng.uniform(-0.04, 0.04, (20, 10))
    close = np.vstack([np.ones(10), np.cumprod(1 + returns, axis=0)])
    index = pd.MultiIndex.from_product(
        [pd.date_range("2024-01-01", periods=21), [f"sh60000{i}" for i in range(10)]],
        names=["datetime", "instrument"],
    )
    return pd.DataFrame(
        {
            "$close": close.ravel(),
            "$turn_5": 1.0,
            "$rsi_14": 2.0,
            "signal": np.r_[returns.ravel(), np.zeros(10)],
        },
        index=index,
    )


class Workspace:
    def inject_code_from_folder(self, folder):
        self.file_dict = {
            p.name: p.read_text(encoding="utf8") for p in folder.glob("*.yaml")
        }

    def inject_files(self, **files):
        self.file_dict.update(files)


def test_installed_rd_intro_and_templates(tmp_path, monkeypatch):
    debug = tmp_path / "debug"
    debug.mkdir()
    panel().to_parquet(debug / "daily_pv.parquet")
    (debug / "refs.md").write_text("sample notes")
    cfg = SimpleNamespace(data_folder=tmp_path, data_folder_debug=debug)
    monkeypatch.setitem(
        sys.modules,
        "rdagent.components.coder.factor_coder.config",
        SimpleNamespace(FACTOR_COSTEER_SETTINGS=cfg),
    )
    monkeypatch.setitem(
        sys.modules, "rdagent.utils.env", SimpleNamespace(QTDockerEnv=None)
    )
    utils = load_module(EXPERIMENT / "utils.py", "experiment_utils", monkeypatch)
    configure_rdagent(Workspace, "all_a")
    configure_rdagent(Workspace, ["sh600000"])
    intro = utils.get_data_folder_intro(variable_mapping={"daily_pv": ["$close"]})
    assert "sample notes" in intro and "$close" in intro and "$rsi_14" not in intro
    assert "pd.read_parquet('daily_pv.parquet')" in intro
    assert "datetime, instrument" in intro

    task = EvolutionTask(
        "id",
        "user",
        universe="csi500",
        mining_start="2022-01-01",
        mining_end="2023-12-31",
        valid_start="2024-01-01",
        valid_end="2024-12-31",
    )
    env = AlphaAgentLauncher._build_subprocess_env(
        task=task, task_log_dir=tmp_path, provider_uri="unused"
    )
    assert ic_window_from_env(env) == ("2024-01-01", "2024-12-31", "validation")
    for k, v in env.items():
        if k.startswith("QLIB_FACTOR_"):
            monkeypatch.setenv(k, v)
    for name in (
        "rdagent.core.conf",
        "rdagent.components.workflow.conf",
        "rdagent.app.qlib_rd_loop.conf",
    ):
        mod = load_module(
            RD.parent / (name.replace(".", "/") + ".py"), name, monkeypatch
        )
    settings = mod.FactorBasePropSetting().model_dump()
    workspace = Workspace()
    workspace.inject_code_from_folder(EXPERIMENT / "factor_template")
    assert len(workspace.file_dict) == 3
    for template in workspace.file_dict.values():
        rendered = Template(template).render(
            **settings, feature_names=[], feature_expressions=[]
        )
        data = yaml.safe_load(rendered)
        assert data["data_handler_config"]["instruments"] == ["sh600000"]
        segments = data["task"]["dataset"]["kwargs"]["segments"]
        assert str(segments["train"][0]) == "2022-01-01"
        assert segments["train"][1] < segments["valid"][0]
        assert str(segments["valid"][1]) == "2023-12-31"
        assert list(map(str, segments["test"])) == ["2024-01-01", "2024-12-31"]


def test_default_and_test_windows(tmp_path):
    task = EvolutionTask("id", "user")

    def env():
        return AlphaAgentLauncher._build_subprocess_env(
            task=task, task_log_dir=tmp_path, provider_uri="unused"
        )

    config = env()
    assert (
        config["QLIB_FACTOR_TRAIN_START"]
        < config["QLIB_FACTOR_TRAIN_END"]
        < config["QLIB_FACTOR_VALID_START"]
    )
    assert ic_window_from_env(config) is None
    task.mining_start, task.mining_end = "2022-01-01", "2024-01-31"
    config = env()
    assert config["QLIB_FACTOR_VALID_END"] < config["QLIB_FACTOR_TEST_START"]
    assert ic_window_from_env(config) == (
        config["QLIB_FACTOR_TEST_START"],
        task.mining_end,
        "mining_test",
    )


def test_cache_must_cover_training_start(tmp_path, monkeypatch):
    from backend.services.engine.rd_agent.rd_loop_wrapper import RDLoopWrapper

    wrapper = RDLoopWrapper()
    monkeypatch.setattr(wrapper, "_latest_partition_mtime", lambda *_: 1)
    source = tmp_path / "cache.parquet"
    df = panel()
    df.to_parquet(source)
    assert not wrapper._panel_cache_fresh(str(tmp_path), str(source), date(2016, 1, 1))
    df.attrs["mining_start"] = "2016-01-01"
    df.to_parquet(source)
    assert wrapper._panel_cache_fresh(str(tmp_path), str(source), date(2016, 1, 1))
    assert not wrapper._panel_cache_fresh(str(tmp_path), str(source), date(2014, 1, 1))


def test_scoped_panels_do_not_overwrite_cache(tmp_path, monkeypatch):
    source = tmp_path / "cache.parquet"
    full, debug = tmp_path / "full.parquet", tmp_path / "debug.parquet"
    df = panel()
    df.to_parquet(source)
    os.link(source, full)
    os.link(source, debug)
    monkeypatch.setenv("QM_MINING_SYMBOLS", '["600003.SH", "SH600005"]')
    monkeypatch.setenv("QM_MINING_DATASETS", '["l1_factors"]')
    monkeypatch.setenv("QM_MINING_WINDOW_START", "2024-01-04")
    monkeypatch.setenv("QLIB_FACTOR_TEST_END", "2024-01-10")
    expected = ["sh600003", "sh600005"]
    assert scope_panel(full, debug, "csi500") == expected
    for p in (full, debug):
        subset = pd.read_parquet(p)
        assert subset.index.unique("instrument").tolist() == expected
        assert len(subset) == 14
        assert "$turn_5" in subset and "$rsi_14" not in subset
    pd.testing.assert_frame_equal(pd.read_parquet(source), df)
    monkeypatch.setenv("QM_MINING_SYMBOLS", "[]")
    with pytest.raises(ValueError):
        resolve_symbols("csi500")


@pytest.mark.parametrize("kind", ["parquet", "h5"])
def test_forward_ic_is_grouped_by_instrument(tmp_path, kind):
    path = tmp_path / "daily_pv.parquet"
    panel().sample(frac=1, random_state=1).to_parquet(path)
    code = "import pandas as pd\nf = pd.read_parquet('daily_pv.parquet')[['signal']]\n"
    code += (
        "f.to_parquet('result.parquet')"
        if kind == "parquet"
        else "f.to_hdf('result.h5', key='data')"
    )
    metrics = compute_factor_ic(code, str(path), "2024-01-02", "2024-01-20")
    assert metrics["ic"] == metrics["rank_ic"] == 1


@pytest.mark.asyncio
async def test_web_and_legacy_requests(monkeypatch):
    from backend.services.engine.routers import alpha_agent as api

    app = FastAPI()
    app.include_router(api.router)
    launcher = SimpleNamespace(
        count_running=lambda: {"by_user": {}, "global": 0},
        start_evolution=AsyncMock(return_value="task"),
    )
    monkeypatch.setattr(api, "get_authenticated_identity", lambda _: ("user", "tenant"))
    monkeypatch.setattr(api, "get_launcher", lambda: launcher)
    llm = SimpleNamespace(model="test", llm_env_overrides=lambda: {})
    monkeypatch.setattr(
        api, "_resolve_effective_llm_config", AsyncMock(return_value=(llm, "test"))
    )
    url = "/api/v1/alpha-agent/evolve"
    body = {
        "algorithm": "rdagent",
        "universe": "csi500",
        "loop_n": 2,
        "direction": "test",
        "mining_start": "2022-01-01",
        "mining_end": "2023-12-31",
        "valid_start": "2024-01-01",
        "valid_end": "2024-12-31",
    }
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.post(url, json=body)).status_code == 200
        assert all(
            launcher.start_evolution.call_args.kwargs[k] == v
            for k, v in body.items()
            if k != "algorithm"
        )
        assert (
            await client.post(url, params={"universe": "csi800"})
        ).status_code == 200
        assert launcher.start_evolution.call_args.kwargs["universe"] == "csi800"
        invalid = await client.post(url, json={**body, "valid_end": "2023-12-30"})
        assert invalid.status_code == 422


LEGACY_CODE = """
from __future__ import annotations
import pandas as pd
def calculate_signal(src="daily_pv.h5", dest="result.h5"):
    df = pd.read_hdf(src, key='data')
    df['signal'].to_hdf(dest, key='data', mode='w')
if __name__ == "__main__":
    calculate_signal()
"""
NATIVE_CODE = """
import pandas as pd
def calculate_signal():
    return pd.read_parquet("daily_pv.parquet")["signal"]
"""
CLASS_CODE = """
class SignalFactor:
    name = "signal"
    def compute(self, df):
        return df["signal"]
"""


@pytest.fixture
def no_legacy_io(tmp_path, monkeypatch):
    guard = tmp_path / "sitecustomize.py"
    guard.write_text(
        "import sys\nsys.modules['tables'] = None\nsys.modules['h5py'] = None\n"
        "import pandas as pd\n"
        "def fail(*a, **kw): raise AssertionError('legacy IO')\n"
        "pd.read_hdf = pd.Series.to_hdf = pd.DataFrame.to_hdf = fail\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("STRATEGY_LAB_TEMP_DIR", str(tmp_path))
    monkeypatch.setenv("STRATEGY_LAB_LOCAL_FALLBACK", "1")
    path = tmp_path / "panel.parquet"
    panel().to_parquet(path)
    return path


def test_legacy_source_is_migrated_before_execution(no_legacy_io):
    from backend.services.engine.alpha_agent.factor_source import parquet_factor_source

    converted = parquet_factor_source(LEGACY_CODE)
    assert "hdf" not in converted and ".h5" not in converted
    assert parquet_factor_source(converted) == converted
    assert parquet_factor_source(NATIVE_CODE) == NATIVE_CODE
    with pytest.raises(ValueError):
        parquet_factor_source("x.to_hdf('result.h5', key='data', append=True)")
    assert compute_factor_ic(LEGACY_CODE, str(no_legacy_io))["ic"] == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [LEGACY_CODE, NATIVE_CODE, CLASS_CODE])
async def test_router_parquet_roundtrip(no_legacy_io, code, monkeypatch):
    from backend.services.engine.routers import alpha_agent as api

    monkeypatch.setitem(api._PANEL_PATH_CANDIDATES, "a_share", [str(no_legacy_io)])
    save = AsyncMock()
    monkeypatch.setattr(api.persistence, "update_factor_metrics", save)
    monkeypatch.setattr(
        api, "_default_backtest_window", lambda _: ("2024-01-01", "2024-01-21")
    )
    await api._run_factor_backtest(
        "factor", code, universe="all_a", data_source="parquet"
    )
    kwargs = save.call_args.kwargs
    assert kwargs["status"] == "completed", kwargs
    assert kwargs["metadata"]["data_source"] == "parquet"
    assert kwargs["ic_value"] == pytest.approx(1.0)


def test_strategy_lab_series_and_metrics(no_legacy_io):
    from backend.services.engine.strategy_lab.runner.local_factor_runner import (
        run_local_factor_sandbox,
    )
    from backend.services.engine.strategy_lab.runner.container_runner import (
        run_factor_series,
    )

    df = panel()
    values = run_factor_series(CLASS_CODE, df, tenant_id="t1", user_id="u1")
    np.testing.assert_equal(values, df["signal"].values)
    payload = {
        "run_id": "test",
        "code": LEGACY_CODE,
        "_factor_data_path": str(no_legacy_io),
    }
    rc, outputs, logs = run_local_factor_sandbox(payload)
    assert rc == 0, logs
    assert json.loads(outputs["result.json"])["metrics"]["ic"] == 1
    payload.update(
        _factor_result_mode="functional_values",
        end_date="2024-01-10",
        _factor_universe_symbols=["sh600001"],
    )
    rc, outputs, logs = run_local_factor_sandbox(payload)
    assert rc == 0, logs
    assert pd.read_parquet(BytesIO(outputs["factor_values.parquet"])).shape == (10, 1)


def test_vendored_parquet_contract():
    code = (RD / "components/coder/factor_coder/factor.py").read_text(encoding="utf-8")
    prompts = (EXPERIMENT / "prompts.yaml").read_text(encoding="utf-8")
    for source in (code, prompts):
        assert "result.parquet" in source
        assert (
            ".read_hdf(" not in source
            and ".to_hdf(" not in source
            and ".h5" not in source
        )
    assert 'pd.read_parquet("daily_pv.parquet")' in prompts


def test_quarterly_panel_keeps_late_columns_and_index(tmp_path, monkeypatch):
    from backend.services.engine.rd_agent.rd_loop_wrapper import RDLoopWrapper

    wrapper = RDLoopWrapper()
    ranges = []

    def chunk(hub, symbols, start, end, debug):
        ranges.append((start, end))
        df = panel().iloc[:3].copy()
        df.index = pd.MultiIndex.from_product(
            [[pd.Timestamp(start)], ["sh600001", "sh600002", "sh600003"]],
            names=["datetime", "instrument"],
        )
        return df.drop(columns="$rsi_14") if start.year == 2023 else df

    monkeypatch.setattr(wrapper, "_panel_chunk", chunk)
    full = tmp_path / "full.parquet"
    start, end = date(2023, 12, 29), date(2024, 1, 4)
    wrapper._write_panel_chunks(full, None, [], start, end, False)
    assert ranges == [(start, date(2023, 12, 31)), (date(2024, 1, 1), end)]
    import pyarrow.parquet as pq

    metadata = pq.read_metadata(full)
    assert metadata.row_group(0).column(0).compression == "ZSTD"
    df = pd.read_parquet(full)
    assert len(df) == 6 and df.index.is_monotonic_increasing
    assert df["$rsi_14"].iloc[:3].isna().all()
    assert df["$rsi_14"].iloc[3:].notna().all()
    monkeypatch.setattr(wrapper, "_latest_partition_mtime", lambda *_: 1)
    assert wrapper._panel_cache_fresh(str(tmp_path), str(full), start)
