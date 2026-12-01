"""模型 Tier0 产物/数据审计 + walk-forward 多 vintage（P1-2）。

Tier0 是**准入门**，不是评分维度：
- 训练/测试时间倒置、产物缺失/早于训练、特征为空、目标契约缺失、标签列混入特征
  → ``blocked=True``，模型卡总分封顶 59（D），不允许晋级；
- 非阻断项（数据源不可解析、测试窗口偏短）进 ``warnings``，参与评级封顶 B。

walk-forward：从 ``metadata.walkforward.folds`` / ``eval_report.by_split`` /
``yearly`` 三路取 vintage；≥3 个 vintage 且 ≥2/3 同号（回归 IC>0 / 分类 AUC>0.5）
才算通过。无 3 个 vintage → 不判 D，但最高 B（证据不足不给 A）。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

REQUIRED_META_FIELDS = ("model_type",)
EXTERNAL_SOURCES = {"hub", "import", "imported", "quantdb", "cloud"}
ARTIFACT_SUFFIXES = (".pkl", ".pickle", ".joblib", ".onnx", ".pt", ".pth", ".ckpt", ".bin", ".model")
LABEL_LEAK_TOKENS = ("label", "target_return", "future_return", "next_close", "forward_return")
MIN_TEST_DAYS = 20
MIN_VINTAGES = 3
MIN_PASS_RATE = 2.0 / 3.0


def _as_date(value: Any) -> str:
    text = str(value or "").replace("-", "").replace("/", "")[:8]
    return text if len(text) == 8 and text.isdigit() else ""


def _artifact_files(model_dir: Path) -> list[Path]:
    if not model_dir.is_dir():
        return []
    out: list[Path] = []
    for path in model_dir.rglob("*"):
        if path.is_file() and path.suffix.lower() in ARTIFACT_SUFFIXES:
            out.append(path)
    return sorted(out)


def audit_model_artifact(
    meta: dict[str, Any] | None, model_dir: Path | str | None
) -> dict[str, Any]:
    """metadata + 模型目录 → Tier0 审计（纯函数 + 文件 stat）。"""
    meta = meta or {}
    directory = Path(model_dir) if model_dir else None
    checks: list[dict[str, Any]] = []
    blocked = False
    warnings: list[str] = []

    missing = [k for k in REQUIRED_META_FIELDS if not meta.get(k)]
    run_id_missing = not meta.get("run_id")
    checks.append(
        {
            "id": "required_fields",
            "ok": not missing,
            "severity": "critical",
            "detail": f"缺字段：{missing}" if missing else "model_type 等必要字段齐全",
        }
    )
    blocked = blocked or bool(missing)
    if run_id_missing:
        warnings.append("缺 run_id（无法与训练日志对账）")

    train_end = _as_date(meta.get("train_end"))
    test_start = _as_date(meta.get("test_start"))
    test_end = _as_date(meta.get("test_end"))
    if not (train_end and test_start and test_end):
        window = meta.get("train_window") or []
        if isinstance(window, list | tuple) and len(window) >= 2:
            train_end = _as_date(window[1])
        test_window = meta.get("test_window") or []
        if isinstance(test_window, list | tuple) and len(test_window) >= 2:
            test_start = _as_date(test_window[0])
            test_end = _as_date(test_window[1])
    external = bool(
        meta.get("hub_name")
        or str(meta.get("source") or "").strip().lower() in EXTERNAL_SOURCES
    )
    order_ok = bool(train_end and test_start and test_end and train_end < test_start <= test_end)
    if not order_ok and external:
        checks.append(
            {
                "id": "time_order",
                "ok": True,
                "severity": "warning",
                "detail": "外部导入模型无训练窗口（provenance 不足，最高 B）",
            }
        )
        warnings.append("外部导入模型无训练/测试窗口：provenance 不足，最高 B")
    else:
        checks.append(
            {
                "id": "time_order",
                "ok": order_ok,
                "severity": "critical",
                "detail": (
                    f"train_end={train_end} test=[{test_start},{test_end}]"
                    if not order_ok
                    else "train_end < test_start ≤ test_end"
                ),
            }
        )
        blocked = blocked or not order_ok

    try:
        import pandas as _pd

        test_days = (
            len(_pd.date_range(_pd.Timestamp(test_start), _pd.Timestamp(test_end), freq="B"))
            if order_ok
            else 0
        )
    except Exception:  # noqa: BLE001 — 日期解析失败已在 time_order 判 critical
        test_days = 0
    test_ok = test_days >= MIN_TEST_DAYS
    checks.append(
        {
            "id": "test_window",
            "ok": test_ok,
            "severity": "warning",
            "detail": f"test 约 {test_days} 个工作日（门槛 {MIN_TEST_DAYS}）",
        }
    )
    if not test_ok:
        warnings.append(f"测试窗口约 {test_days} 个工作日 < {MIN_TEST_DAYS}")

    features = meta.get("features") or (meta.get("context") or {}).get("features") or []
    features_ok = isinstance(features, list) and len([f for f in features if f]) > 0
    checks.append(
        {
            "id": "features",
            "ok": features_ok or external,
            "severity": "warning" if external else "critical",
            "detail": (
                f"特征数 {len(features) if isinstance(features, list) else 'N/A'}"
                if features_ok
                else "特征清单缺失（外部导入模型允许，但最高 B）"
            ),
        }
    )
    blocked = blocked or (not features_ok and not external)
    if not features_ok:
        warnings.append("特征清单缺失：无法核对训练/推理特征一致性（最高 B）")

    leak = sorted(
        {
            str(f)
            for f in (features if isinstance(features, list) else [])
            if any(tok in str(f).lower() for tok in LABEL_LEAK_TOKENS)
        }
    )
    checks.append(
        {
            "id": "label_leak",
            "ok": not leak,
            "severity": "critical",
            "detail": f"特征含标签同名列：{leak}" if leak else "特征未见标签同名列",
        }
    )
    blocked = blocked or bool(leak)

    artifacts = _artifact_files(directory) if directory else []
    artifact_ok = bool(artifacts) and all(p.stat().st_size > 0 for p in artifacts)
    checks.append(
        {
            "id": "artifact_present",
            "ok": artifact_ok,
            "severity": "critical",
            "detail": (
                f"{len(artifacts)} 个产物文件"
                if artifacts
                else f"模型目录无模型产物（{directory}）"
            ),
        }
    )
    blocked = blocked or not artifact_ok

    stale: list[str] = []
    run_time = str(meta.get("run_started_at") or meta.get("created_at") or "")
    if artifacts and run_time:
        try:
            import pandas as _pd

            run_ts = _pd.Timestamp(run_time).timestamp()
            for path in artifacts:
                if path.stat().st_mtime < run_ts - 300:
                    stale.append(path.name)
        except Exception:  # noqa: BLE001 — 时间不可解析只记 warning
            warnings.append(f"run 时间不可解析：{run_time}")
    checks.append(
        {
            "id": "artifact_freshness",
            "ok": not stale,
            "severity": "warning",
            "detail": f"产物早于 run 时间 5 分钟以上：{stale}" if stale else "产物时间正常",
        }
    )
    if stale:
        warnings.append(f"产物早于 run 时间：{stale[:3]}")

    target_ok = isinstance(meta.get("target_spec"), dict) or bool(meta.get("target_mode"))
    checks.append(
        {
            "id": "target_contract",
            "ok": target_ok,
            "severity": "warning",
            "detail": "target_spec/target_mode 存在" if target_ok else "无目标契约（legacy 合成 targets）",
        }
    )
    if not target_ok:
        warnings.append("无 target_spec/target_mode（legacy 模型）")

    return {
        "blocked": bool(blocked),
        "checks": checks,
        "warnings": warnings,
        "critical_failed": [c["id"] for c in checks if not c["ok"] and c["severity"] == "critical"],
        "artifact_files": [str(p) for p in artifacts],
        "test_days": test_days,
        "note": (
            "Tier0 审计失败 → 总分封顶 59（D），不得晋级；warning 不阻断但参与评级封顶"
            if blocked
            else "Tier0 通过"
        ),
    }


def _fold_metric(value: Any, target_mode: str) -> bool | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return v > 0.5 if target_mode == "classification" else v > 0


def walkforward_stats(
    meta: dict[str, Any] | None, *, target_mode: str = "regression"
) -> dict[str, Any]:
    """walk-forward vintage 通过率（回归 IC>0 / 分类 AUC>0.5）。"""
    meta = meta or {}
    folds: dict[str, Any] = {}
    wf = meta.get("walkforward")
    if isinstance(wf, dict):
        raw = wf.get("folds") or wf.get("vintages") or {}
        if isinstance(raw, dict):
            folds.update({str(k): v for k, v in raw.items()})
        elif isinstance(raw, list):
            for i, row in enumerate(raw):
                folds[str(row.get("fold") or row.get("name") or i + 1)] = row
    report = meta.get("eval_report") or {}
    if isinstance(report, dict):
        for name, body in (report.get("by_split") or {}).items():
            if isinstance(body, dict):
                folds.setdefault(
                    str(name),
                    body.get("auc") if target_mode == "classification" else body.get("mean"),
                )
        for row in report.get("yearly") or []:
            if isinstance(row, dict) and row.get("year") is not None:
                folds.setdefault(
                    str(row["year"]),
                    row.get("auc") if target_mode == "classification" else row.get("mean"),
                )
    entries: list[dict[str, Any]] = []
    for name, body in folds.items():
        value = body
        if isinstance(body, dict):
            value = body.get("auc") if target_mode == "classification" else body.get("ic_mean", body.get("mean"))
        passed = _fold_metric(value, target_mode)
        if passed is None:
            continue
        entries.append(
            {
                "vintage": name,
                "metric": round(float(value), 6),
                "passed": bool(passed),
            }
        )
    n = len(entries)
    n_pass = sum(1 for e in entries if e["passed"])
    pass_rate = n_pass / n if n else None
    sufficient = n >= MIN_VINTAGES
    return {
        "sufficient": sufficient,
        "reason": None
        if sufficient
        else f"可用 vintage {n} < {MIN_VINTAGES}（不做 walk-forward 结论）",
        "n_vintages": n,
        "n_passed": n_pass,
        "pass_rate": round(pass_rate, 4) if pass_rate is not None else None,
        "passes": bool(sufficient and pass_rate >= MIN_PASS_RATE),
        "min_vintages": MIN_VINTAGES,
        "min_pass_rate": MIN_PASS_RATE,
        "vintages": entries,
        "target_mode": target_mode,
    }
