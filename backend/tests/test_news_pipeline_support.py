"""P0–P3 支撑件：FinBERT 输入口径 / 迁移 / 传导 / 组合 overlay。"""

from __future__ import annotations

from pathlib import Path

from backend.shared.news_text import build_finbert_input
from backend.shared.news_outcome import build_outcome_records
from backend.shared.news_portfolio_overlay import apply_news_overlay, overlay_summary
from backend.shared.news_propagation import propagate_event

ROOT = Path(__file__).resolve().parents[1]


def test_finbert_input_defaults_to_title(monkeypatch):
    monkeypatch.delenv("NEWS_FINBERT_INPUT", raising=False)
    assert build_finbert_input("标题", "正文第一句。正文第二句。") == "标题"


def test_finbert_input_title_lead_strips_html_and_placeholder(monkeypatch):
    monkeypatch.setenv("NEWS_FINBERT_INPUT", "title_lead")
    out = build_finbert_input("标题", "<p>第一句。</p><p>第二句。</p>第三句。")
    assert out.startswith("标题\n")
    assert "第一句。" in out
    assert "第二句。" in out
    assert "第三句。" not in out
    assert build_finbert_input("标题", "[财联社] 点击标题查看详细内容") == "标题"


def test_migration_v140_is_idempotent_and_append_only():
    sql = (ROOT / "shared/db_migrations/upgrade_v1.4.0.sql").read_text(
        encoding="utf-8"
    )
    assert "CREATE TABLE IF NOT EXISTS news_event" in sql
    assert "CREATE TABLE IF NOT EXISTS news_decision_log" in sql
    assert "news_decision_log_append_only" in sql
    assert "BEFORE UPDATE OR DELETE ON news_decision_log" in sql
    assert "DROP TABLE" not in sql.upper()


def test_outcome_builder_deduplicates_and_labels():
    rows = [
        {
            "decision_id": "20261205-600519.SH-1",
            "code": "600519.SH",
            "decision": "P0",
            "ret1": -0.03,
            "ret5": 0.02,
        },
        {"decision_id": "20261205-600519.SH-1", "code": "600519.SH"},
        {"decision_id": "", "code": "600519.SH"},
    ]
    records = build_outcome_records(rows, "20261205")
    assert len(records) == 1
    record = records[0]
    assert record["instrument"] == "600519.SH"
    assert record["car_t1"] == -0.03
    assert record["car_t5"] == 0.02
    assert record["hit"] is True
    assert record["label"] == "P0"


def test_propagation_decays_with_hops():
    edges = [
        {"source": "600519.SH", "target": "000001.SZ", "relation": "peer", "weight": 0.8},
        {"source": "000001.SZ", "target": "600000.SH", "relation": "supplier", "weight": 0.6},
    ]
    event = {"entities": [{"instrument": "600519.SH"}]}
    out = propagate_event(event, edges, decay=0.5, max_hops=2, min_weight=0.1)
    by_code = {row["instrument"]: row for row in out}
    assert by_code["000001.SZ"]["hops"] == 1
    assert by_code["600000.SH"]["hops"] == 2
    assert by_code["000001.SZ"]["weight"] > by_code["600000.SH"]["weight"]


def test_portfolio_overlay_only_reduces_and_caps():
    positions = [
        {"instrument": "600519.SH", "weight": 0.10},
        {"instrument": "000001.SZ", "weight": 0.10},
    ]
    signals = [
        {"instrument": "600519.SH", "risk_score": 0.9},
        {"instrument": "000001.SZ", "risk_score": 0.1},
    ]
    out = apply_news_overlay(positions, signals, risk_threshold=0.6, max_reduce_ratio=0.3)
    by_code = {row["instrument"]: row for row in out}
    assert by_code["600519.SH"]["action"] == "reduce"
    assert by_code["600519.SH"]["reduce_ratio"] <= 0.3
    assert by_code["600519.SH"]["target_weight"] < 0.10
    assert by_code["000001.SZ"]["action"] == "hold"
    assert by_code["000001.SZ"]["target_weight"] == 0.10
    summary = overlay_summary(out)
    assert summary["n_reduce"] == 1
    assert summary["max_reduce_ratio"] <= 0.3
