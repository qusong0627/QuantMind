"""T-P4-06 测试：体检三处接入（回测后自动体检 / 晋级门禁 / 月度复检）。

覆盖：
- 晋级门禁纯函数矩阵（A/B 放行、L/E/未体检拒绝、REAL 的 SIM 天数与跟踪误差门槛）；
- `evaluate_equity_curve` 四分类确定性夹具（A/B/L/E 各一 + 短曲线 None）；
- SIM 首启打点与交易日计数（含 NX 幂等与日历回退）；
- 月度复检纯函数（退化告警判定/执行窗口/环境开关）；
- **接线源守卫**（回测落库挂钩/启动端点门禁/worker 注册——漏接即红，防静默失效）；
- 真库 E2E：`attach_backtest_health` 全链（合成回测行 → result_json.health + 策略留档 → 清理）
  与 `latest_strategy_health` 回读。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import numpy as np
import pytest

_BACKEND = Path(__file__).resolve().parents[1]


def _curve_from_returns(rets: np.ndarray, start: float = 100.0) -> list[dict]:
    vals = [start]
    for r in rets:
        vals.append(vals[-1] * (1 + float(r)))
    return [
        {"date": f"2023-{i // 21 + 1:02d}-{i % 21 + 1:02d}", "value": v}
        for i, v in enumerate(vals)
    ]


def _alpha_curve_a() -> tuple[list[dict], list[float]]:
    """确定性 A 夹具（alpha 显著 + DSR 过 + 样本充分；种子固定可复现）。"""
    rng = np.random.default_rng(7)
    bench = rng.normal(0.0003, 0.006, 750)
    strat = 0.3 * bench + 0.002 + rng.normal(0, 0.004, 750)
    return _curve_from_returns(strat), list(np.cumprod(1 + bench) * 100)


# ── 晋级门禁（纯函数矩阵）───────────────────────────────────────────


@pytest.mark.unit
def test_promotion_gate_verdict_matrix():
    from backend.shared.backtest_health import promotion_gate

    ok, reason = promotion_gate(None)
    assert ok is False and "体检" in reason  # 未体检不得晋级

    ok, reason = promotion_gate({"verdict": "A", "confidence": 90, "policy": "strict"})
    assert ok is True and "A" in reason

    legacy_ok, legacy_reason = promotion_gate({"verdict": "A", "confidence": 90})
    assert legacy_ok is False and "strict" in legacy_reason

    ok, reason = promotion_gate(
        {
            "verdict": "B",
            "confidence": 70,
            "reasons": ["R²=0.9：收益可由基准解释"],
            "policy": "strict",
        }
    )
    assert ok is True
    assert "收益" in reason and "暴露" in reason  # B 放行但须标注收益来源

    for verdict in ("L", "E"):
        ok, reason = promotion_gate(
            {
                "verdict": verdict,
                "confidence": 40,
                "reasons": ["DSR 0.4 < 0.95"],
                "suggestions": ["延长样本"],
                "policy": "strict",
            }
        )
        assert ok is False, verdict
        assert verdict in reason and "DSR 0.4 < 0.95" in reason  # 拒绝理由带证据


@pytest.mark.unit
def test_promotion_gate_real_mode_thresholds():
    from backend.shared.backtest_health import promotion_gate

    health = {"verdict": "A", "confidence": 88, "policy": "strict"}
    # SIM 天数不足 → 拒绝
    ok, reason = promotion_gate(health, mode="REAL", sim_trading_days=5)
    assert ok is False and "20" in reason
    # 天数达标但跟踪误差超限 → 拒绝
    ok, reason = promotion_gate(
        health, mode="REAL", sim_trading_days=25, tracking_error=0.20
    )
    assert ok is False and "跟踪误差" in reason
    # 双双达标 → 放行
    ok, _ = promotion_gate(
        health, mode="REAL", sim_trading_days=25, tracking_error=0.05
    )
    assert ok is True
    # 无状态史/无影子数据 → v1 只提示不拦（数据条件未接线）
    ok, _ = promotion_gate(health, mode="REAL")
    assert ok is True


# ── 四分类确定性夹具（曲线 → 报告全链）──────────────────────────────


@pytest.mark.unit
def test_evaluate_equity_curve_four_verdicts():
    from backend.shared.backtest_health import evaluate_equity_curve

    # A：alpha 显著（t≈13）、DSR 过、样本充分
    curve_a, bench_a = _alpha_curve_a()
    nav = np.asarray([row["value"] for row in curve_a], dtype=float)
    rets_a = np.diff(nav) / nav[:-1]
    # 严格口径要求 PBO 矩阵（参数扫描）；构造「一强一弱」两列 → PBO 低
    rng_pbo = np.random.default_rng(3)
    matrix_a = np.column_stack(
        [
            rets_a + rng_pbo.normal(0, 1e-4, rets_a.size),
            rets_a * 0.3 + rng_pbo.normal(0, 2e-3, rets_a.size),
        ]
    )
    rep_a = evaluate_equity_curve(
        curve_a, benchmark_closes=bench_a, performance_matrix=matrix_a
    )
    assert rep_a is not None and rep_a["verdict"] == "A"
    assert rep_a["policy"] == "strict"
    assert rep_a["tests"]["factor_regression"]["alpha_significant"] is True
    assert 0 <= rep_a["confidence"] <= 100
    # 同一曲线无 PBO → 最高 B（严格口径不给 A）
    rep_a_no_pbo = evaluate_equity_curve(curve_a, benchmark_closes=bench_a)
    assert rep_a_no_pbo is not None and rep_a_no_pbo["verdict"] == "B"

    # B：与基准完全一致 → R²=1、alpha 退化守卫判 0 → beta 主导
    rng = np.random.default_rng(42)
    bench = rng.normal(0.0004, 0.01, 500)
    rep_b = evaluate_equity_curve(
        _curve_from_returns(bench), benchmark_closes=list(np.cumprod(1 + bench) * 100)
    )
    assert rep_b is not None
    assert rep_b["verdict"] in {"B", "E"}  # 1 年样本可先落 E 区（MinTRL 诚实）；R² 必高
    assert rep_b["tests"]["factor_regression"]["r2"] > 0.9

    # L：收益集中在单日（剔 Top5 后 alpha 消失）
    rets_l = np.zeros(500)
    rets_l[250] = 0.5
    rep_l = evaluate_equity_curve(_curve_from_returns(rets_l), benchmark_closes=bench_a)
    assert rep_l is not None and rep_l["verdict"] == "L"
    assert rep_l["tests"]["concentration"]["kills_alpha"] is True

    # 短曲线 → None（不产垃圾报告）
    assert evaluate_equity_curve(_curve_from_returns(np.zeros(20))) is None
    assert evaluate_equity_curve([]) is None

    # 纯浮点数组输入也支持
    rep_flat = evaluate_equity_curve(
        list(np.cumprod(1 + rets_l) * 100), benchmark_closes=bench_a
    )
    assert rep_flat is not None and rep_flat["verdict"] == "L"


# ── SIM 打点 / 交易日计数 / 环境开关 ────────────────────────────────


@pytest.mark.unit
def test_sim_stamp_and_trading_days():
    from backend.shared.backtest_health import (
        sim_start_key,
        sim_trading_days_since,
        stamp_sim_start,
        trading_days_between,
    )

    class _FakeRedis:
        def __init__(self):
            self.store: dict = {}

        def set(self, key, value, nx=False, ex=None):
            if nx and key in self.store:
                return None
            self.store[key] = value

        def get(self, key):
            return self.store.get(key)

    fake = _FakeRedis()
    assert sim_start_key("default", "1", "28") == "strategy:sim_start:default:1:28"
    stamp_sim_start(fake, "default", "1", "28")
    first = fake.store[sim_start_key("default", "1", "28")]
    stamp_sim_start(fake, "default", "1", "28")  # NX 幂等：不得刷新
    assert fake.store[sim_start_key("default", "1", "28")] == first

    # 同日起点 → 0 个交易日；区间为左开右闭
    assert trading_days_between("2026-09-16", "2026-09-16") == 0
    n = trading_days_between(
        "2030-01-01", "2030-01-31"
    )  # 未来区间无指数数据 → 工作日回退
    assert 18 <= n <= 23

    # 无打点 → None（门禁按"无数据只提示"）
    assert sim_trading_days_since(fake, "default", "1", "999") is None


@pytest.mark.unit
def test_health_env_switches_and_schedule_guard(monkeypatch):
    from backend.shared import backtest_health as bh

    monkeypatch.delenv("BACKTEST_HEALTH_ENABLED", raising=False)
    monkeypatch.delenv("HEALTH_GATE_ENABLED", raising=False)
    assert bh.health_enabled() is True and bh.gate_enabled() is True
    monkeypatch.setenv("BACKTEST_HEALTH_ENABLED", "0")
    monkeypatch.setenv("HEALTH_GATE_ENABLED", "false")
    assert bh.health_enabled() is False and bh.gate_enabled() is False

    # 关闭或空曲线 → 不调度（返回 False）
    monkeypatch.setenv("BACKTEST_HEALTH_ENABLED", "true")
    assert bh.schedule_health_check(backtest_id="x", equity_rows=None) is False
    monkeypatch.setenv("BACKTEST_HEALTH_ENABLED", "0")
    assert (
        bh.schedule_health_check(
            backtest_id="x", equity_rows=[{"date": "d", "value": 1}]
        )
        is False
    )


# ── 月度复检纯函数 + worker 配置 ────────────────────────────────────


@pytest.mark.unit
def test_recheck_pure_functions(monkeypatch):
    from backend.scripts.eval.health_recheck import should_alert
    from backend.services.trade.services import health_recheck_service as svc

    assert should_alert({"verdict": "A"}, {"verdict": "L"}) is True
    assert should_alert({"verdict": "B"}, {"verdict": "E"}) is True
    assert should_alert({"verdict": "E"}, {"verdict": "A"}) is False  # 改善不打扰
    assert should_alert(None, {"verdict": "L"}) is False  # 首检不算退化
    assert should_alert({"verdict": "A"}, {"verdict": "B"}) is False

    assert svc.in_recheck_window(1, 7) is True
    assert svc.in_recheck_window(7, 7) is True
    assert svc.in_recheck_window(8, 7) is False

    monkeypatch.setenv("HEALTH_RECHECK_ENABLED", "0")
    monkeypatch.setenv("HEALTH_RECHECK_WINDOW_DAYS", "99")
    monkeypatch.setenv("HEALTH_RECHECK_INTERVAL_SEC", "5")
    cfg = svc._config()
    assert cfg["enabled"] is False
    assert cfg["window_days"] == 28  # 钳制
    assert cfg["interval"] == 60  # 钳制


# ── 接线源守卫（漏接即红）───────────────────────────────────────────


@pytest.mark.unit
def test_three_integration_points_wired_in_source():
    persistence = (
        _BACKEND / "services/engine/qlib_app/services/backtest_persistence.py"
    ).read_text(encoding="utf-8")
    # 2026-09-16 修复：落库路径必须 **await** 体检（celery 的 run_until_complete 循环
    # 会在 save_run 返回后停转，fire-and-forget 的 create_task 永不执行 → 静默无体检）
    assert "await attach_backtest_health(" in persistence
    assert "schedule_health_check(" not in persistence
    assert 'status == "completed"' in persistence
    assert "strategy_id" in persistence  # 策略联动已透传

    runtime = (
        _BACKEND / "services/engine/qlib_app/services/backtest_service_runtime.py"
    ).read_text(encoding="utf-8")
    assert 'strategy_id=getattr(request, "strategy_id", None)' in runtime

    lifecycle = (
        _BACKEND / "services/live_trading/routers/real_trading_lifecycle.py"
    ).read_text(encoding="utf-8")
    assert "promotion_gate(" in lifecycle and "latest_strategy_health(" in lifecycle
    assert "stamp_sim_start(" in lifecycle  # SIM 首启打点（LIVE 门槛数据源）

    trade_main = (_BACKEND / "services/trade/main.py").read_text(encoding="utf-8")
    assert (
        "run_health_recheck_worker" in trade_main
        and "health-recheck-worker" in trade_main
    )

    schema = (_BACKEND / "services/engine/qlib_app/schemas/backtest.py").read_text(
        encoding="utf-8"
    )
    assert "health: dict[str, Any] | None = None" in schema  # 证据卡可经 API 下钻


# ── 参数扫描证据（N 去胀 + PBO 矩阵）────────────────────────────────


@pytest.mark.unit
def test_pbo_matrix_from_trials():
    from backend.shared.backtest_health import _pbo_matrix_from_trials

    def _trial(seed: int) -> dict:
        rng2 = np.random.default_rng(seed)
        rets = rng2.normal(0.0005, 0.01, 60)
        vals = list(np.cumprod(1 + rets) * 100)
        return {
            "params": {"k": seed},
            "metrics": {
                "equity_curve": [
                    {"date": f"2025-{(i // 21) + 1:02d}-{(i % 21) + 1:02d}", "value": v}
                    for i, v in enumerate(vals)
                ]
            },
        }

    mat = _pbo_matrix_from_trials([_trial(1), _trial(2), _trial(3)])
    assert mat is not None and mat.shape[1] == 3 and mat.shape[0] >= 20

    # 有效列 < 2 / 曲线过短 → None（PBO 如实缺省）
    assert _pbo_matrix_from_trials([_trial(1)]) is None
    assert _pbo_matrix_from_trials([{"metrics": {"equity_curve": []}}, _trial(2)]) is None
    assert _pbo_matrix_from_trials([]) is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_resolve_sweep_evidence_default_without_db():
    from backend.shared.backtest_health import resolve_sweep_evidence

    # 非数字 strategy_id → 直接缺省（不查库）
    n, matrix, source = await resolve_sweep_evidence(
        tenant_id="default", user_id="1", strategy_id="sys_template"
    )
    assert n == 1 and matrix is None and source == "default"
    n, _, source = await resolve_sweep_evidence(
        tenant_id="default", user_id="1", strategy_id=None
    )
    assert source == "default"


# ── 真库 E2E ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_attach_backtest_health_e2e_real_db():
    """合成回测行 → attach 全链（result_json.health + 策略留档）→ 回读 → 清理。"""
    try:
        from sqlalchemy import text

        from backend.shared.database_manager_v2 import get_session
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"依赖不可用: {exc}")
    try:
        async with get_session(read_only=True) as probe:
            await probe.execute(text("SELECT 1"))
    except Exception:
        # 跨事件循环池自愈：前序用例可能留下绑定旧循环的池（asyncpg 陷阱）——
        # 关池重试一次，避免整条真库 E2E 被环境抖动跳过（用后关池纪律的受害者侧补丁）。
        from backend.shared.database_manager_v2 import close_database

        await close_database()
        try:
            async with get_session(read_only=True) as probe:
                await probe.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"DB 连接抖动: {exc}")

    from backend.shared.backtest_health import (
        attach_backtest_health,
        latest_strategy_health,
    )

    backtest_id = f"pytest_tp406_{uuid.uuid4().hex[:10]}"
    strategy_id = f"99{uuid.uuid4().int % 10**6:06d}"  # 合成的数字策略 id（十进制合法）

    # 用真实交易日窗口造曲线（基准现取真库指数，窗口须在盘）
    curve_a, _ = _alpha_curve_a()
    rows = [
        {"date": f"2026-0{(i // 21) + 1}-{(i % 21) + 1:02d}", "value": row["value"]}
        for i, row in enumerate(curve_a[:120])
    ]

    try:
        async with get_session() as session:
            await session.execute(
                text(
                    "INSERT INTO qlib_backtest_runs (backtest_id, user_id, tenant_id, status, "
                    "created_at, completed_at) VALUES (:b, '00000001', 'default', 'completed', now(), now())"
                    " ON CONFLICT (backtest_id) DO NOTHING"
                ),
                {"b": backtest_id},
            )
            await session.commit()

        report = await attach_backtest_health(
            backtest_id=backtest_id,
            equity_rows=rows,
            tenant_id="default",
            user_id="00000001",
            strategy_id=strategy_id,
        )
        assert report is not None and report["verdict"] in {"A", "B", "L", "E"}
        assert report["inputs"]["window"]

        # result_json.health 落档核对
        async with get_session(read_only=True) as session:
            row = (
                await session.execute(
                    text(
                        "SELECT result_json->'health' FROM qlib_backtest_runs WHERE backtest_id=:b"
                    ),
                    {"b": backtest_id},
                )
            ).scalar()
        assert isinstance(row, dict) and row.get("verdict") == report["verdict"]

        # 策略留档回读（门禁数据源）
        latest = await latest_strategy_health(
            strategy_id, tenant_id="default", user_id="00000001"
        )
        assert latest is not None
        assert latest["verdict"] == report["verdict"]
        assert latest["backtest_id"] == backtest_id
        assert latest["evidence_source"] == "backtest"
    finally:
        from backend.shared.database_manager_v2 import get_session as _gs

        async with _gs() as session:
            await session.execute(
                text("DELETE FROM qlib_backtest_runs WHERE backtest_id=:b"),
                {"b": backtest_id},
            )
            await session.execute(
                text(
                    "DELETE FROM eval_scores WHERE object_type='strategy_health' AND object_id=:s"
                ),
                {"s": strategy_id},
            )
            await session.commit()
        from backend.shared.database_manager_v2 import close_database

        await close_database()


@pytest.mark.asyncio
async def test_sweep_evidence_and_attach_e2e_real_db():
    """参数扫描记录真库 E2E：合成 qlib_optimization_runs → N 去胀 + PBO 矩阵 →
    attach 体检读取 optimization_run 源 → 清理。"""
    try:
        from sqlalchemy import text

        from backend.shared.database_manager_v2 import get_session
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"依赖不可用: {exc}")
    try:
        async with get_session(read_only=True) as probe:
            await probe.execute(text("SELECT 1"))
    except Exception:
        # 跨事件循环池自愈：前序用例可能留下绑定旧循环的池（asyncpg 陷阱）——
        # 关池重试一次，避免整条真库 E2E 被环境抖动跳过（用后关池纪律的受害者侧补丁）。
        from backend.shared.database_manager_v2 import close_database

        await close_database()
        try:
            async with get_session(read_only=True) as probe:
                await probe.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"DB 连接抖动: {exc}")

    from backend.shared.backtest_health import (
        attach_backtest_health,
        resolve_sweep_evidence,
    )

    strategy_id = f"88{uuid.uuid4().int % 10**6:06d}"
    optimization_id = f"pytest_opt_{uuid.uuid4().hex[:10]}"
    backtest_id = f"pytest_swp_{uuid.uuid4().hex[:10]}"
    total_tasks = 40

    trials = []
    for seed in (1, 2, 3):
        rng2 = np.random.default_rng(seed)
        rets = rng2.normal(0.0005, 0.01, 60)
        vals = list(np.cumprod(1 + rets) * 100)
        trials.append(
            {
                "params": {"topk": seed * 10},
                "metrics": {
                    "equity_curve": [
                        {"date": f"2026-{(i // 21) + 1:02d}-{(i % 21) + 1:02d}", "value": v}
                        for i, v in enumerate(vals)
                    ]
                },
            }
        )

    try:
        async with get_session() as session:
            await session.execute(
                text(
                    "INSERT INTO qlib_optimization_runs (optimization_id, mode, user_id, tenant_id, "
                    "status, created_at, updated_at, base_request_json, optimization_target, "
                    "total_tasks, completed_count, all_results_json) VALUES "
                    "(:oid, 'grid', '00000001', 'default', 'completed', now(), now(), "
                    "CAST(:base AS jsonb), 'sharpe_ratio', :n, :n, CAST(:res AS jsonb))"
                ),
                {
                    "oid": optimization_id,
                    "base": json.dumps({"strategy_id": strategy_id}),
                    "n": total_tasks,
                    "res": json.dumps(trials, ensure_ascii=False),
                },
            )
            await session.execute(
                text(
                    "INSERT INTO qlib_backtest_runs (backtest_id, user_id, tenant_id, status, "
                    "created_at, completed_at) VALUES (:b, '00000001', 'default', 'completed', now(), now())"
                ),
                {"b": backtest_id},
            )
            await session.commit()

        n_trials, matrix, source = await resolve_sweep_evidence(
            tenant_id="default", user_id="00000001", strategy_id=strategy_id
        )
        assert n_trials == total_tasks and source == "optimization_run"
        assert matrix is not None and matrix.shape[1] == 3

        curve_a, _ = _alpha_curve_a()
        rows = [
            {"date": f"2026-0{(i // 21) + 1}-{(i % 21) + 1:02d}", "value": row["value"]}
            for i, row in enumerate(curve_a[:120])
        ]
        report = await attach_backtest_health(
            backtest_id=backtest_id,
            equity_rows=rows,
            tenant_id="default",
            user_id="00000001",
            strategy_id=strategy_id,
        )
        assert report is not None
        assert report["inputs"]["n_trials_source"] == "optimization_run"
        assert report["tests"]["dsr"].get("n_trials") == total_tasks
        assert report["tests"]["pbo"].get("sufficient") is True
    finally:
        from backend.shared.database_manager_v2 import get_session as _gs

        async with _gs() as session:
            await session.execute(
                text("DELETE FROM qlib_optimization_runs WHERE optimization_id=:o"),
                {"o": optimization_id},
            )
            await session.execute(
                text("DELETE FROM qlib_backtest_runs WHERE backtest_id=:b"), {"b": backtest_id}
            )
            await session.execute(
                text("DELETE FROM eval_scores WHERE object_type='strategy_health' AND object_id=:s"),
                {"s": strategy_id},
            )
            await session.commit()
        from backend.shared.database_manager_v2 import close_database

        await close_database()


@pytest.mark.asyncio
async def test_health_recheck_smoke_real_env():
    """月度复检在真环境可运行（无 SIM/LIVE 策略也应有合法汇总，不抛异常）。"""
    try:
        from sqlalchemy import text

        from backend.shared.database_manager_v2 import get_session
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"依赖不可用: {exc}")
    try:
        async with get_session(read_only=True) as probe:
            await probe.execute(text("SELECT 1"))
    except Exception:
        # 跨事件循环池自愈：前序用例可能留下绑定旧循环的池（asyncpg 陷阱）——
        # 关池重试一次，避免整条真库 E2E 被环境抖动跳过（用后关池纪律的受害者侧补丁）。
        from backend.shared.database_manager_v2 import close_database

        await close_database()
        try:
            async with get_session(read_only=True) as probe:
                await probe.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"DB 连接抖动: {exc}")

    from backend.scripts.eval.health_recheck import run_health_recheck

    try:
        summary = await run_health_recheck(save=False)
    finally:
        from backend.shared.database_manager_v2 import close_database

        await close_database()
    assert isinstance(summary, dict)
    assert (
        summary["n_strategies"] == len(summary["results"])
        or summary["n_strategies"] >= summary["ok"]
    )
    assert summary["errors"] == [] or all("strategy:" in e for e in summary["errors"])
    assert json.dumps(
        summary, ensure_ascii=False, default=str
    )  # 可序列化（告警/留档前置）


# ── 基准符号口径（2026-09-16 实证修复）────────────────────────────────


def test_benchmark_symbol_qlib_form_normalized_real_db():
    """回归守卫：qlib 式基准（sh000300，回测配置实际携带的形态）必须能取到指数序列。

    修复前：fetch_series 收到 sh000300 → QuantDB index_daily 为后缀式 → 取空 →
    因子回归缺证据 → 体检恒判 E（证据不足）——晋级门禁被静默锁死。
    """
    from backend.shared.backtest_health import load_index_closes_between

    suffix = load_index_closes_between("000300.SH", "2025-09-12", "2026-09-01")
    assert len(suffix) > 200, f"真库应覆盖该窗口（实际 {len(suffix)} 根）"
    qlib_form = load_index_closes_between("sh000300", "2025-09-12", "2026-09-01")
    assert qlib_form == suffix, "qlib 式基准必须与后缀式取到同一序列（StockCodeUtil 归一）"
    assert load_index_closes_between("sz399006", "2025-09-12", "2026-09-01"), "深市指数同样归一"


# ── T-P4-06 通知接线：退化告警进通知中心（2026-09-16）──────────────────


def test_health_alert_notification_wiring_source_guards():
    """接线守卫：类型白名单不得把 health 静默降级；退化分支必须发通知；收件人经 users 实查。"""
    pub = (Path(__file__).resolve().parents[1] / "shared/notification_publisher.py").read_text(
        encoding="utf-8"
    )
    # 白名单是多行集合字面量：取 `_ALLOWED_TYPES` 之后第一个 `}` 之前的整块，
    # 别钉死在紧跟等号的那一行（2026-10-08 多行化后旧写法假红过一次）。
    assert '"health"' in pub.split("_ALLOWED_TYPES", 1)[1].split("}", 1)[0]

    pref = (Path(__file__).resolve().parents[1] / "shared/notification_preference.py").read_text(
        encoding="utf-8"
    )
    assert '"health": "strategy_alerts"' in pref

    recheck = (
        Path(__file__).resolve().parents[1] / "scripts/eval/health_recheck.py"
    ).read_text(encoding="utf-8")
    assert "await _publish_degradation_notification(" in recheck
    assert "_resolve_notification_user_id" in recheck
    assert 'type="health"' in recheck


async def _ensure_pool_tp406():
    from sqlalchemy import text as _t

    from backend.shared.database_manager_v2 import close_database, get_session

    try:
        async with get_session(read_only=True) as probe:
            await probe.execute(_t("SELECT 1"))
        return
    except Exception:  # noqa: BLE001
        await close_database()
    async with get_session(read_only=True) as probe:
        await probe.execute(_t("SELECT 1"))


@pytest.mark.asyncio
async def test_degradation_notification_e2e_real_db(monkeypatch):
    """真库 E2E：策略 owner（int 形态）→ users 实查解析 → notifications 落行（type=health）→ 清理。

    覆盖两个静默风险：① 收件人 FK（策略 user_id=1 vs users.user_id=00000001）；
    ② publisher 白名单若漏 'health' 会被静默降级成 system。
    """
    await _ensure_pool_tp406()
    from sqlalchemy import text as sa_text

    from backend.scripts.eval.health_recheck import (
        _publish_degradation_notification,
        _resolve_notification_user_id,
    )
    from backend.shared.database_manager_v2 import close_database, get_session

    from backend.shared import qq_notify
    from backend.shared.admin_identity import ADMIN_USER_ID

    # 真库 E2E 只验 DB 链路（FK/白名单）；QQ 旁路另有单测，这里静音防推测试告警
    monkeypatch.setattr(qq_notify, "alert_async", lambda **kw: True)

    marker = "E2E体检策略（T-P4-06 接线验证）"
    resolved = await _resolve_notification_user_id("1")
    # admin 族别名 '1' → 规范 ID '10000001'（2026-09 身份口径改名；旧断言的
    # '00000001' 是退役形态——health_recheck 旧候选表漏跟这次改名，曾让本 E2E
    # 与生产通知同时静默失败）
    assert resolved == ADMIN_USER_ID, (
        f"策略 owner 1 应解析为 {ADMIN_USER_ID}，实际 {resolved!r}"
    )
    try:
        await _publish_degradation_notification(
            tenant_id="default",
            user_id="1",
            strategy_id="999999",
            strategy_name=marker,
            previous={"verdict": "A"},
            current={
                "verdict": "L",
                "confidence": 30,
                "reasons": ["剔 Top5 后 alpha 消失（集中度疑云）"],
            },
        )
        async with get_session(read_only=True) as session:
            row = (
                await session.execute(
                    sa_text(
                        "SELECT notification_type, level, action_url, title, content "
                        "FROM notifications WHERE user_id = :uid AND title LIKE :m "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"m": f"%{marker}%", "uid": ADMIN_USER_ID},
                )
            ).fetchone()
        assert row is not None, "退化告警未落到通知中心（FK/白名单静默失败）"
        assert str(row[0]) == "health", f"类型被降级为 {row[0]}（白名单漏登记）"
        assert str(row[1]) == "error"  # L 结论 = error 级
        assert str(row[2]) == "/strategy"
        assert "A" in str(row[3])
        assert "不可晋级" in str(row[4])
    finally:
        async with get_session(read_only=False) as session:
            await session.execute(
                sa_text("DELETE FROM notifications WHERE title LIKE :m"),
                {"m": f"%{marker}%"},
            )
        await close_database()


# ── 策略留档判定（2026-10-23）────────────────────────────────────────
# 背景：模板/构造器 key（StopLoss、standard_topk…）在 strategies 表没有行，
# `if sid.isdigit()` 静默跳过 → 证据卡有体检、门禁读不到、运维无从判断。
# 修复口径：跳过仍是设计（模板本来不能挂策略），但**必须留痕**——日志 + 证据卡
# `ledger` 标记，让「这份体检挂没挂到策略」一眼可判。


@pytest.mark.unit
def test_ledger_target_only_numeric_strategy_id_is_written():
    from backend.shared.backtest_health import ledger_target

    assert ledger_target("13") == (True, "")
    assert ledger_target(13) == (True, "")
    assert ledger_target("StopLoss") == (False, "non_numeric_strategy_id")
    assert ledger_target("standard_topk") == (False, "non_numeric_strategy_id")
    assert ledger_target(None) == (False, "no_strategy_id")
    assert ledger_target("  ") == (False, "no_strategy_id")


def _stub_health_deps(monkeypatch, *, record_calls: list[dict]) -> None:
    """把体检评估/证据卡/留档三处 IO 换成桩（判 ledger 分支，不碰真库）。"""
    import backend.shared.backtest_health as bh

    report = {"verdict": "A", "confidence": 88, "tests": {}, "inputs": {}}

    async def fake_evaluate(*args, **kwargs):
        return dict(report)

    async def fake_store(**kwargs):
        return True

    async def fake_record(**kwargs):
        record_calls.append(kwargs)
        return True

    monkeypatch.setattr(bh, "evaluate_for_window", fake_evaluate)
    monkeypatch.setattr(bh, "_store_on_run", fake_store)
    monkeypatch.setattr(bh, "record_strategy_health", fake_record)


@pytest.mark.asyncio
async def test_attach_health_marks_ledger_skipped_for_template_key(monkeypatch):
    """模板 key：证据卡照写，策略留档跳过，报告里留下 skip 原因（不再静默）。"""
    import backend.shared.backtest_health as bh

    calls: list[dict] = []
    _stub_health_deps(monkeypatch, record_calls=calls)
    rows = [{"date": "2024-01-01", "value": 1.0}] * bh.MIN_CURVE_DAYS

    out = await bh.attach_backtest_health(
        backtest_id="pytest_ledger_skip",
        equity_rows=rows,
        tenant_id="default",
        user_id="00000001",
        strategy_id="StopLoss",
        n_trials=1,
    )
    assert out is not None
    assert out["ledger"] == {"written": False, "reason": "non_numeric_strategy_id"}
    assert calls == []


@pytest.mark.asyncio
async def test_attach_health_writes_ledger_for_numeric_strategy_id(monkeypatch):
    import backend.shared.backtest_health as bh

    calls: list[dict] = []
    _stub_health_deps(monkeypatch, record_calls=calls)
    rows = [{"date": "2024-01-01", "value": 1.0}] * bh.MIN_CURVE_DAYS

    out = await bh.attach_backtest_health(
        backtest_id="pytest_ledger_write",
        equity_rows=rows,
        tenant_id="default",
        user_id="00000001",
        strategy_id="13",
        n_trials=1,
    )
    assert out is not None
    assert out["ledger"] == {"written": True}
    assert calls and calls[0]["strategy_id"] == "13"


@pytest.mark.unit
def test_health_ledger_skip_is_never_silent_in_source():
    src = (_BACKEND / "shared/backtest_health.py").read_text(encoding="utf-8")
    assert "体检已生成但未留档" in src
    assert 'report["ledger"]' in src
