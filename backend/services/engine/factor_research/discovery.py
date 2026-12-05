"""因子来源扫描 —— 从 ``<market_root>/6_ml_datasets`` 发现可用因子库（支持多市场）。

市场分层（2026-10-16）：全部函数带 ``market``（缺省 ``"CN"``，零行为变化），
根解析走 ``feature_source.resolve_market_root``（CN 即原 ``resolve_quantdb_dir()``）。
非 CN 两条口径差异：
- ``numeric_factor_names`` 额外剔除 10 个原始行情/估值列（``RAW_MARKET_COLS``，
  非 CN 的库首混入复权/换手/PE/市值列——它们是编码输入不是因子，名单唯一出处
  在 ``factor_report.datasets``，报告链同款）；
- ``kept``/``l1l2`` 两种来源为 A 股口径产物（七库筛选 / L2 逐笔），非 CN
  **诚实抛错**（不静默空集），本市场请用 ``auto`` 扫描。

**为什么单独成模块**：这套扫描有两个消费者，它们的口径必须**逐字一致**：

- ``backend/scripts/build_factor_panel_private.py``：重算快照时按它决定纳入哪些因子；
- ``GET /factor-research/scan``：扫描按钮按它回答「有什么新的」。

两边一旦分叉，扫描给出的就是**与重算不符的承诺** —— 按钮说「没有新因子」，
重算却算出别的东西（或反过来），而这个不一致没有任何一层会报错。故此处是
唯一实现，构建脚本只做转调。

扫描语义（``auto``）：
- 遍历 ``6_ml_datasets`` 下**含 ``dt=*/data.parquet`` 分区**的目录；
- 跳过 ``AUTO_SKIP``（标签集 / 冗余并集 / 参与方级原始流水）与 ``.``/``_`` 前缀目录
  （``_`` 是试跑目录的约定，且它的字典序在字母前，会抢在正式库前面赢下去重
  优先级，把正式库的长窗口数据换成短窗口 —— 见 test_factor_panel_private_scan）；
- 取每个库**最新分区**的数值列（只读 parquet schema，不读数据，故秒级）；
- 跨库重名按 ``AUTO_PRIORITY`` 先到先得。

本模块只读，绝不写盘、绝不触发计算。
"""

from __future__ import annotations

import json
from pathlib import Path

# 来源库（auto = 扫描 6_ml_datasets；l1l2 = L1/L2 因子数据；kept = 多库筛选保留清单）
L1L2_SOURCES = ("l1_factors", "l2_factors")
KEPT_LIB_SOURCES = ("alpha_library", "alpha360", "jq110", "tdxgs")
# auto 模式的优先序（重名列先到先得）；未列出的目录按字母序追加
AUTO_PRIORITY = (
    "l1_factors",
    "l2_factors",
    "alpha_library",
    "alpha360",
    "jq110",
    "tdxgs",
    "features_daily",
)
# auto 模式跳过的目录：标签集（非因子）、L1∪L2 冗余并集，以及
# ccass_participant_flows —— 它是**参与方级原始流水**（同一股票同日多行），
# 不是股票级因子库；auto 扫描按 symbol 对齐会因重复标签直接崩，且把参与方
# 列当股票因子没有语义。派生的股票级因子在 ccass_factors / ccass_factor_lab。
# futures_factors_labels 同理是**标签集**（fwd_ret_*/fwd_xs_*），不是因子：
# 它的数值列 ≥ MIN_FACTOR_COLUMNS，不显式跳过就会被当成因子选进因子轴，
# 等于把未来收益当预测变量（前视泄漏）。
AUTO_SKIP = {
    "alpha_library_labels",
    "l1_l2_factors",
    "ccass_participant_flows",
    "futures_factors_labels",
}
LIB_LABELS = {
    "l1_factors": "L1 因子",
    "l2_factors": "L2 因子",
    "alpha_library": "Alpha 因子库",
    "alpha360": "Alpha360 量价",
    "jq110": "聚宽 JQ110",
    "tdxgs": "通达信指标",
    "jkp_ashare_daily": "JKP A股因子（日频投影）",
    "features_daily": "每日特征（技术+估值）",
    # 多市场库（港股专属；市场由扫描根决定，与标签表无冲突）
    "ccass_factors": "CCASS 中央结算持股因子",
    "south_factors": "港股通南向持股因子",
    "factor_research": "经典因子（demo 复刻）",
    "gap_mined": "空档挖掘因子",  # GAP_MINED_MARK
    "rd_mined": "RD-Agent 挖掘因子",  # RD_MINED_MARK：缺条目时分类直接显示原始目录名
    "cand_factors": "候选因子池",
    "fused189": "融合189 快照",
    "fused146": "融合146 快照",
    "news_factors": "新闻因子（日频，短历史）",
}

#: CUSTOM 市场的 fused* 派生快照前缀（训练时物化，不作为挖掘源）。
CUSTOM_SNAPSHOT_PREFIX = "fused"

# 数值因子列少于这个数的目录视为记录/元数据目录，跳过（不是因子库）
MIN_FACTOR_COLUMNS = 5

# 目录条目里记着「来源库目录名」的字段前缀（factors.json 的 wind_source）。
# 「消失」项要在扫描结果里找不到自己了，唯一还能查到库名的地方就是这个字段；
# 构建侧也必须用它拼（见 build_factor_panel_private），否则两边字符串对不上，
# 差异里的来源库标签会集体变空 —— 不报错，只是悄悄少一列信息。
SOURCE_PREFIX = "QuantDB 6_ml_datasets/"

# 非因子列（标识与行情列不入库；date 为分区日期的冗余列）
DROP_COLS = {
    "symbol",
    "time",
    "dt",
    "date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
}


def lib_label(lib: str) -> str:
    """库的中文标签；未登记的库回退成目录名。

    `auto` 的语义是「扫描 6_ml_datasets 全部因子数据集」，所以必须容忍没登记过的
    库：直接下标取字典的话，新增一个因子库就会在**跑完各库、落盘前**抛裸
    `KeyError`，几分钟算力白费且报错点离原因几百行。全仓只此一处取标签。
    """
    return LIB_LABELS.get(lib, lib)


def source_of(wind_source: str) -> str:
    """目录条目的 ``wind_source`` → 来源库目录名；非 6_ml_datasets 来源返回 ``""``。"""
    ws = wind_source or ""
    return ws[len(SOURCE_PREFIX) :] if ws.startswith(SOURCE_PREFIX) else ""


def numeric_factor_names(path: Path, market: str = "CN") -> list[str]:
    """分区内的数值型因子列（排除标识/行情列、市场原始列与字符串列）。"""
    import pyarrow as pa
    import pyarrow.parquet as pq

    drop = DROP_COLS
    if _market_key(market) != "CN":
        # 非 CN 库首混入的原始行情/估值列（复权/换手/PE/PB/市值…）不是因子：
        # 不剔除会让「市值本身」进因子轴，把真因子全压出榜单。名单唯一出处在
        # factor_report.datasets（报告链同款），此处只做引用。
        from backend.services.engine.factor_report.datasets import RAW_MARKET_COLS

        drop = DROP_COLS | set(RAW_MARKET_COLS)

    out = []
    for field in pq.ParquetFile(path).schema_arrow:
        if field.name in drop:
            continue
        if pa.types.is_integer(field.type) or pa.types.is_floating(field.type):
            out.append(field.name)
    return out


def _market_key(market: str) -> str:
    from backend.shared.feature_source import validate_market

    return validate_market(market)


def load_kept(market: str = "CN") -> tuple[dict[str, list[dict]], list[dict]]:
    """五库联合筛选保留清单 → (外部库分组, factor_research 组)。"""
    from backend.shared.feature_source import resolve_market_root

    mk = _market_key(market)
    if mk != "CN":
        raise FileNotFoundError(
            f"联合筛选保留清单为 A 股口径产物（七库筛选），{mk} 市场不供给；"
            "本市场请用 --source auto（扫描 6_ml_datasets）"
        )
    p = (
        resolve_market_root(mk)
        / "factor_research"
        / "screening"
        / "factor_selection.json"
    )
    if not p.exists():
        raise FileNotFoundError(f"筛选清单缺失（先跑 screen_factors.py）: {p}")
    sel = json.loads(p.read_text(encoding="utf-8"))
    external: dict[str, list[dict]] = {}
    fr_kept: list[dict] = []
    for k in sel.get("kept", []):
        if not k.get("name"):
            continue
        if k["library"] in KEPT_LIB_SOURCES:
            external.setdefault(k["library"], []).append(k)
        elif k["library"] == "factor_research":
            fr_kept.append(k)
    return external, fr_kept


def load_l1l2(
    qroot: Path, market: str = "CN"
) -> tuple[dict[str, list[dict]], list[dict]]:
    """本地 L1/L2 因子数据的因子列清单 → (L1/L2 分组, 空)。"""
    mk = _market_key(market)
    if mk != "CN":
        raise FileNotFoundError(
            f"L1/L2 联合因子源为 A 股口径（L2 逐笔微观结构仅 A 股供给），"
            f"{mk} 市场不供给；本市场请用 --source auto（含本市场 l1_factors）"
        )
    external: dict[str, list[dict]] = {}
    for ds in L1L2_SOURCES:
        root = qroot / "6_ml_datasets" / ds
        parts = sorted(root.glob("dt=*/data.parquet"))
        if not parts:
            raise FileNotFoundError(
                f"{ds} 数据集缺失（先运行特征管线生成 {ds}）: {root}"
            )
        names = numeric_factor_names(parts[-1], mk)
        external[ds] = [{"name": c, "display_name": c} for c in names]
    return external, []


def load_auto(
    qroot: Path, market: str = "CN"
) -> tuple[dict[str, list[dict]], list[dict]]:
    """自动扫描 6_ml_datasets：全部含分区的因子数据集（按优先序去重）。"""
    mk = _market_key(market)
    root = qroot / "6_ml_datasets"
    if not root.exists():
        raise FileNotFoundError(f"6_ml_datasets 目录缺失: {root}")
    found = set()
    for d_ in root.iterdir():
        # 跳过：约定名、点目录、以及**下划线前缀**（临时/试跑目录的约定）。
        # 下划线必须排除，不只是为了整洁：`_`(0x5F) 字典序在字母前，试跑目录会排在
        # 正式库前面先占住列名，正式库的同名列随即被 seen 过滤掉 —— 因子还在，但
        # 用的是试跑那份（通常窗口短得多）的数据，且全程不报错。
        if not d_.is_dir() or d_.name in AUTO_SKIP or d_.name.startswith((".", "_")):
            continue
        parts = sorted(d_.glob("dt=*/data.parquet"))
        if parts:
            found.add(d_.name)
    order = [x for x in AUTO_PRIORITY if x in found] + sorted(
        found - set(AUTO_PRIORITY)
    )
    external: dict[str, list[dict]] = {}
    seen: set[str] = set()
    for ds in order:
        parts = sorted((root / ds).glob("dt=*/data.parquet"))
        names = [c for c in numeric_factor_names(parts[-1], mk) if c not in seen]
        if len(names) < MIN_FACTOR_COLUMNS:  # 非因子目录（记录/元数据）跳过
            continue
        seen.update(names)
        external[ds] = [{"name": c, "display_name": c} for c in names]
    return external, []


def load_sources(
    source: str, qroot: Path, market: str = "CN"
) -> tuple[dict[str, list[dict]], list[dict]]:
    if source == "kept":
        return load_kept(market)
    if source == "l1l2":
        return load_l1l2(qroot, market)
    return load_auto(qroot, market)


def scan_libraries(
    qroot: Path | None = None, market: str = "CN"
) -> dict[str, list[str]]:
    """``auto`` 扫描 → 有序 ``{库: [因子名]}``（已跨库去重）。

    只读 parquet schema（每库仅取最新一个分区），秒级返回。
    """
    mk = _market_key(market)
    if qroot is None:
        from backend.shared.feature_source import resolve_market_root

        qroot = resolve_market_root(mk)
    external, _ = load_auto(qroot, mk)
    return {lib: [it["name"] for it in items] for lib, items in external.items()}


def custom_snapshot_rows(market: str = "CN") -> list[dict]:
    """CUSTOM 市场 ``fused*`` 派生快照的新鲜度行（只展示，不进入 auto 因子源）。

    融合快照是训练时按特征清单物化的派生产物，不是原始因子库；把它塞进
    ``load_auto`` 会让「市值/派生列」进因子轴，也会让跨库去重把真因子顶掉。
    但用户需要在「因子研究」看到它的最新日与缺列侧车（推理会因缺列拒绝）。
    """
    if _market_key(market) != "CN":
        return []
    from backend.shared.feature_source import resolve_market_root

    try:
        root = resolve_market_root("CUSTOM") / "6_ml_datasets"
    except Exception:  # noqa: BLE001 - 自定义市场未配置时只缺展示行
        return []
    if not root.is_dir():
        return []
    rows: list[dict] = []
    for lib_dir in sorted(root.iterdir()):
        if not lib_dir.is_dir() or not lib_dir.name.startswith(CUSTOM_SNAPSHOT_PREFIX):
            continue
        parts = sorted(lib_dir.glob("dt=*/data.parquet"))
        if not parts:
            continue
        latest = parts[-1].parent.name.split("=", 1)[1]
        try:
            names = numeric_factor_names(parts[-1], "CN")
        except Exception:  # noqa: BLE001 - 事实层失败只降级该库
            names = []
        missing_count = 0
        sidecar = parts[-1].parent / "_missing_features.json"
        if sidecar.is_file():
            try:
                payload = json.loads(sidecar.read_text(encoding="utf-8"))
                missing_count = len(payload.get("missing_features") or ())
            except Exception:  # noqa: BLE001 - 侧车损坏按无标记处理
                missing_count = 0
        rows.append(
            {
                "library": lib_dir.name,
                "label": lib_label(lib_dir.name),
                "latest_dt": latest,
                "factor_count": len(names),
                "missing_count": missing_count,
                "derived": True,
            }
        )
    return rows


def library_freshness(
    qroot: Path | None = None,
    market: str = "CN",
    discovered: dict[str, list[str]] | None = None,
) -> list[dict]:
    """扫描到的每个库的最新分区日（「因子研究」最新时间列）。

    ``discovered`` 由调用方传入刚扫出的 ``{库: [因子名]}`` 时不再重复读 schema；
    只补一次分区目录名（``dt=YYYYMMDD``）——这是**数据新鲜度**，不是快照构建时间。
    排序沿用 ``AUTO_PRIORITY``，未登记库按字母序；前端据此做列顺序。
    """
    mk = _market_key(market)
    if qroot is None:
        from backend.shared.feature_source import resolve_market_root

        qroot = resolve_market_root(mk)
    libs = discovered if discovered is not None else scan_libraries(qroot, mk)
    root = qroot / "6_ml_datasets"
    rows: list[dict] = []
    for lib, names in libs.items():
        parts = sorted((root / lib).glob("dt=*/data.parquet"))
        latest = parts[-1].parent.name.split("=", 1)[1] if parts else None
        missing_count = 0
        if parts:
            sidecar = parts[-1].parent / "_missing_features.json"
            if sidecar.is_file():
                try:
                    payload = json.loads(sidecar.read_text(encoding="utf-8"))
                    missing_count = len(payload.get("missing_features") or ())
                except Exception:  # noqa: BLE001 - 侧车损坏按无标记处理
                    missing_count = 0
        rows.append(
            {
                "library": lib,
                "label": lib_label(lib),
                "latest_dt": latest,
                "factor_count": len(names),
                "missing_count": missing_count,
            }
        )
    order = {name: idx for idx, name in enumerate(AUTO_PRIORITY)}
    rows.sort(key=lambda row: (order.get(row["library"], len(order)), row["library"]))
    rows.extend(custom_snapshot_rows(mk))
    return rows


def diff_catalog(
    discovered: dict[str, list[str]],
    catalog: set[str],
    *,
    catalog_library: dict[str, str] | None = None,
) -> dict:
    """扫描结果 × 目录 → 新增 / 消失 / 未变。

    纯函数：不读盘、不写盘，便于锁口径。``catalog_library`` 是目录侧记的来源库
    （用于给「消失」项标注它当初来自哪个库 —— 扫描里已经没有它了）。
    """
    catalog_library = catalog_library or {}
    seen: dict[str, str] = {}
    for lib, names in discovered.items():
        for n in names:
            seen.setdefault(n, lib)

    new_items = [
        {
            "code": code,
            "library": seen[code],
            "library_label": lib_label(seen[code]),
        }
        for code in sorted(set(seen) - catalog)
    ]
    missing_items = [
        {
            "code": code,
            "library": catalog_library.get(code, ""),
            "library_label": lib_label(catalog_library.get(code, "")),
        }
        for code in sorted(catalog - set(seen))
    ]

    new_by_library: dict[str, int] = {}
    for it in new_items:
        new_by_library[it["library"]] = new_by_library.get(it["library"], 0) + 1

    return {
        "new": new_items,
        "missing": missing_items,
        "new_by_library": new_by_library,
        "unchanged_count": len(catalog & set(seen)),
        "discovered_count": len(seen),
        "catalog_count": len(catalog),
    }
