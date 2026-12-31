"""ModelScope 初始化数据（魔搭 → 本地 QuantDB 覆盖）的单元测试。

网络全部用 fake httpx.Client 拦截：tree 枚举走 .get()，文件下载走 .stream()，
校验 sha256/size 后原子落盘并写同步状态库。
"""

import hashlib
import sqlite3
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.services.engine.data_platform import modelscope_dataset_sync as ms
from backend.shared.quantdb_datasets import DATASETS


# ---------------------------------------------------------------------------
# fake httpx
# ---------------------------------------------------------------------------
class _JsonResp:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _StreamResp:
    def __init__(self, content: bytes):
        self._content = content

    def raise_for_status(self):
        return None

    def iter_bytes(self, chunk_size=0):
        step = chunk_size or len(self._content) or 1
        for i in range(0, len(self._content), step):
            yield self._content[i : i + step]


class _StreamCtx:
    def __init__(self, resp):
        self._resp = resp

    def __enter__(self):
        return self._resp

    def __exit__(self, *exc):
        return False


class _FakeClient:
    tree_pages: list = []
    payloads: dict = {}
    stream_calls: int = 0

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None):
        page = int((params or {}).get("PageNumber", 1))
        return _JsonResp(self.tree_pages[page - 1])

    def stream(self, method, url):
        path = parse_qs(urlparse(url).query)["FilePath"][0]
        type(self).stream_calls += 1
        return _StreamCtx(_StreamResp(self.payloads[path]))


def _blob(path: str, content: bytes) -> dict:
    return {
        "Type": "blob",
        "Path": path,
        "Size": len(content),
        "Sha256": hashlib.sha256(content).hexdigest(),
    }


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------
def test_classify_maps_rel_dir_and_layout():
    assert ms._classify("1_kline_data/daily_forward/dt=20260101/data.parquet") == (
        "daily_forward",
        "v2_daily_partition",
    )
    assert ms._classify("3_financial_data/income/000001.SZ.parquet") == (
        "income",
        "v1_symbol",
    )
    assert ms._classify("README.md") == (None, "v2_manifest")
    assert ms._classify("1_kline_data/daily_forward") == (None, "v2_manifest")


def test_classify_covers_all_dataset_specs():
    for spec in DATASETS:
        dataset, layout = ms._classify(f"{spec.rel_dir}/x/data.parquet")
        assert dataset == spec.dataset
        expected = "v2_daily_partition" if spec.layout == "partition" else "v1_symbol"
        assert layout == expected


def test_target_path_rejects_traversal(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        ms._target_path(tmp_path, "../evil.parquet")
    with pytest.raises(ValueError):
        ms._target_path(tmp_path, "/etc/passwd")
    assert ms._target_path(tmp_path, "1_kline_data/a.parquet").is_relative_to(tmp_path)


def test_local_breakdown(tmp_path):
    content = b"x" * 32
    remote = ms.RemoteFile(
        path="1_kline_data/daily_forward/dt=20260101/data.parquet",
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        dataset="daily_forward",
        layout="v2_daily_partition",
    )
    missing = ms.RemoteFile(
        path="1_kline_data/daily_forward/dt=20260102/data.parquet",
        size=8,
        sha256="",
        dataset="daily_forward",
        layout="v2_daily_partition",
    )
    changed = ms.RemoteFile(
        path="1_kline_data/daily_forward/dt=20260103/data.parquet",
        size=16,
        sha256="",
        dataset="daily_forward",
        layout="v2_daily_partition",
    )
    # 未落地：全部计入 missing
    assert ms._local_breakdown(tmp_path, [remote, missing, changed]) == (
        0,
        32 + 8 + 16,
        0,
    )

    target = tmp_path / remote.path
    target.parent.mkdir(parents=True)
    target.write_bytes(content)  # size 一致 → present
    stale = tmp_path / changed.path
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"y")  # size 不同 → changed

    assert ms._local_breakdown(tmp_path, [remote, missing, changed]) == (32, 8, 16)


def test_scan_local_one_pass_matches_split_and_breakdown(tmp_path):
    content = b"x" * 32
    remote = ms.RemoteFile(
        path="1_kline_data/daily_forward/dt=20260101/data.parquet",
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        dataset="daily_forward",
        layout="v2_daily_partition",
    )
    changed = ms.RemoteFile(
        path="1_kline_data/daily_forward/dt=20260103/data.parquet",
        size=16,
        sha256="stale",
        dataset="daily_forward",
        layout="v2_daily_partition",
    )
    missing = ms.RemoteFile(
        path="1_kline_data/daily_forward/dt=20260102/data.parquet",
        size=8,
        sha256="",
        dataset="daily_forward",
        layout="v2_daily_partition",
    )
    target = tmp_path / remote.path
    target.parent.mkdir(parents=True)
    target.write_bytes(content)
    stale = tmp_path / changed.path
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"y")

    state = {remote.path: remote.sha256, changed.path: "stale"}
    skippable, present, missing_bytes, changed_bytes = ms._scan_local(
        tmp_path, [remote, changed, missing], state
    )
    assert [f.path for f in skippable] == [remote.path]
    assert (present, missing_bytes, changed_bytes) == (32, 8, 16)

    # 状态库 sha 不一致 → 即使本地 size 相同也不能跳过
    skippable, *_ = ms._scan_local(tmp_path, [remote], {remote.path: "other"})
    assert skippable == []


# ---------------------------------------------------------------------------
# list_remote_files
# ---------------------------------------------------------------------------
def test_list_remote_files_paginates_and_dedupes(monkeypatch):
    page1 = {
        "Code": 200,
        "Data": {
            "TotalCount": 3,
            "Files": [
                {"Type": "tree", "Path": "1_kline_data/daily_forward"},
                _blob("1_kline_data/daily_forward/dt=20260101/data.parquet", b"aa"),
            ],
        },
    }
    page2 = {
        "Code": 200,
        "Data": {
            "TotalCount": 3,
            "Files": [_blob("3_financial_data/income/000001.SZ.parquet", b"bb")],
        },
    }
    _FakeClient.tree_pages = [page1, page2]
    _FakeClient.payloads = {}
    monkeypatch.setattr(ms.httpx, "Client", _FakeClient)

    files = ms.list_remote_files(endpoint="https://example.test", repo_id="ns/repo")
    paths = sorted(f.path for f in files)
    assert paths == [
        "1_kline_data/daily_forward/dt=20260101/data.parquet",
        "3_financial_data/income/000001.SZ.parquet",
    ]
    assert files[0].dataset == "daily_forward"
    assert files[1].dataset == "income"


def test_list_remote_files_fetches_remaining_pages_concurrently(monkeypatch):
    """TotalCount > 单页大小时，首屏后其余页并发拉取且不丢条目。"""
    monkeypatch.setattr(ms, "TREE_PAGE_SIZE", 2)
    monkeypatch.setattr(ms, "TREE_WORKERS", 2)
    pages = [
        {
            "Code": 200,
            "Data": {
                "TotalCount": 5,
                "Files": [
                    _blob("1_kline_data/daily_forward/dt=20260101/data.parquet", b"a"),
                    {"Type": "tree", "Path": "1_kline_data/daily_forward"},
                ],
            },
        },
        {
            "Code": 200,
            "Data": {
                "TotalCount": 5,
                "Files": [
                    _blob("1_kline_data/daily_forward/dt=20260102/data.parquet", b"bb"),
                    _blob("3_financial_data/income/000001.SZ.parquet", b"ccc"),
                ],
            },
        },
        {
            "Code": 200,
            "Data": {
                "TotalCount": 5,
                "Files": [
                    _blob("6_ml_datasets/l1_factors/dt=20260101/data.parquet", b"dddd")
                ],
            },
        },
    ]
    _FakeClient.tree_pages = pages
    _FakeClient.payloads = {}
    monkeypatch.setattr(ms.httpx, "Client", _FakeClient)

    progress: list[tuple[int, int]] = []
    files = ms.list_remote_files(
        endpoint="https://example.test",
        repo_id="ns/repo",
        progress_cb=lambda _stage, done, total: progress.append((done, total)),
    )
    assert len(files) == 4
    assert progress[-1] == (5, 5)


def test_list_remote_files_splits_when_repo_total_hits_cap(monkeypatch):
    """全仓 TotalCount 触达上限时按顶层目录分片，靠后数据集（第六大类）不丢。"""
    monkeypatch.setattr(ms, "TREE_TOTAL_CAP", 3)
    whole = {
        "Code": 200,
        "Data": {
            "TotalCount": 3,
            "Files": [
                _blob("1_kline_data/daily_forward/dt=20260101/data.parquet", b"a")
            ],
        },
    }
    scoped = {
        "1_kline_data": [
            {
                "Code": 200,
                "Data": {
                    "TotalCount": 1,
                    "Files": [
                        _blob(
                            "1_kline_data/daily_forward/dt=20260101/data.parquet", b"a"
                        )
                    ],
                },
            }
        ],
        "2_base_sector": [
            {
                "Code": 200,
                "Data": {
                    "TotalCount": 1,
                    "Files": [
                        _blob("2_base_sector/trading_calendar/calendar.parquet", b"b")
                    ],
                },
            }
        ],
        "6_ml_datasets": [
            {
                "Code": 200,
                "Data": {
                    "TotalCount": 1,
                    "Files": [
                        _blob("6_ml_datasets/l1_factors/dt=20260101/data.parquet", b"c")
                    ],
                },
            }
        ],
    }

    class _ScopedClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url, params=None):
            params = params or {}
            root = params.get("Root")
            page = int(params.get("PageNumber", 1))
            if root is None:
                return _JsonResp(whole)
            pages = scoped.get(root) or []
            if page - 1 >= len(pages):
                return _JsonResp({"Code": 200, "Data": {"TotalCount": 0, "Files": []}})
            return _JsonResp(pages[page - 1])

    monkeypatch.setattr(ms.httpx, "Client", _ScopedClient)

    files = ms.list_remote_files(endpoint="https://example.test", repo_id="ns/repo")
    assert {f.dataset for f in files} == {
        "daily_forward",
        "trading_calendar",
        "l1_factors",
    }


# ---------------------------------------------------------------------------
# init_from_modelscope
# ---------------------------------------------------------------------------
def _make_remote():
    c1 = b"parquet-one" * 4
    c2 = b"parquet-two" * 8
    return (
        c1,
        c2,
        [
            ms.RemoteFile(
                path="1_kline_data/daily_forward/dt=20260101/data.parquet",
                size=len(c1),
                sha256=hashlib.sha256(c1).hexdigest(),
                dataset="daily_forward",
                layout="v2_daily_partition",
            ),
            ms.RemoteFile(
                path="1_kline_data/daily_forward/dt=20260102/data.parquet",
                size=len(c2),
                sha256=hashlib.sha256(c2).hexdigest(),
                dataset="daily_forward",
                layout="v2_daily_partition",
            ),
        ],
    )


def test_init_downloads_and_writes_state(tmp_path, monkeypatch):
    root = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MODELSCOPE_SYNC_WORKERS", "2")

    c1, c2, remote = _make_remote()
    _FakeClient.payloads = {remote[0].path: c1, remote[1].path: c2}
    _FakeClient.stream_calls = 0
    monkeypatch.setattr(ms.httpx, "Client", _FakeClient)
    monkeypatch.setattr(ms, "list_remote_files", lambda **kw: remote)

    summary = ms.init_from_modelscope(["daily_forward"])

    assert summary["downloaded"] == 2
    assert summary["errors"] == 0
    assert (root / remote[0].path).read_bytes() == c1
    assert (root / remote[1].path).read_bytes() == c2
    assert summary["state"]["status"] == "ok"

    from backend.scripts.quantdb_daily_sync import _state_path

    conn = sqlite3.connect(str(_state_path(root)))
    rows = conn.execute(
        "SELECT key, sha256, size FROM objects WHERE dataset='daily_forward' ORDER BY key"
    ).fetchall()
    conn.close()
    assert [r[0] for r in rows] == [remote[0].path, remote[1].path]
    assert rows[0][1] == remote[0].sha256
    assert rows[0][2] == remote[0].size


def test_init_redownloads_without_state(tmp_path, monkeypatch):
    """状态库无登记（或内容不符）时不跳过，重下并原地覆盖。"""
    root = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))

    c1, c2, remote = _make_remote()
    # 预先放好第一个文件，内容为旧数据（且状态库无登记）
    target = root / remote[0].path
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old-content")

    _FakeClient.payloads = {remote[0].path: c1, remote[1].path: c2}
    _FakeClient.stream_calls = 0
    monkeypatch.setattr(ms.httpx, "Client", _FakeClient)
    monkeypatch.setattr(ms, "list_remote_files", lambda **kw: remote)

    summary = ms.init_from_modelscope(["daily_forward"])

    assert summary["downloaded"] == 2
    assert summary["skipped"] == 0
    assert _FakeClient.stream_calls == 2
    assert target.read_bytes() == c1  # 已被魔搭内容覆盖


def test_init_resumes_skipping_completed_files(tmp_path, monkeypatch):
    """断点续传：size 一致且状态库 sha256 == 远端 sha256 的文件跳过。"""
    root = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))

    c1, c2, remote = _make_remote()
    # 文件 1 已完整下载：本地存在且 size 一致 + 状态库登记 sha256 与远端一致
    t1 = root / remote[0].path
    t1.parent.mkdir(parents=True)
    t1.write_bytes(c1)
    ms._upsert_state_rows(
        root,
        [
            (
                remote[0].path,
                remote[0].sha256,
                remote[0].sha256,
                remote[0].size,
                str(t1),
                remote[0].layout,
                "daily_forward",
            )
        ],
    )

    # 文件 2 缺失 → 需下载
    _FakeClient.payloads = {remote[1].path: c2}
    _FakeClient.stream_calls = 0
    monkeypatch.setattr(ms.httpx, "Client", _FakeClient)
    monkeypatch.setattr(ms, "list_remote_files", lambda **kw: remote)

    summary = ms.init_from_modelscope(["daily_forward"])

    assert summary["skipped"] == 1
    assert summary["downloaded"] == 1
    assert _FakeClient.stream_calls == 1
    assert summary["datasets"]["daily_forward"]["skipped"] == 1


def test_init_redownloads_when_state_sha_differs(tmp_path, monkeypatch):
    """状态库 sha256 与远端不一致 → 不跳过，重下覆盖。"""
    root = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))

    c1, c2, remote = _make_remote()
    t1 = root / remote[0].path
    t1.parent.mkdir(parents=True)
    t1.write_bytes(c1)
    # 状态库登记的是旧的 sha256（与远端不同）
    ms._upsert_state_rows(
        root,
        [
            (
                remote[0].path,
                "0" * 64,
                "0" * 64,
                remote[0].size,
                str(t1),
                remote[0].layout,
                "daily_forward",
            )
        ],
    )

    _FakeClient.payloads = {remote[0].path: c1, remote[1].path: c2}
    _FakeClient.stream_calls = 0
    monkeypatch.setattr(ms.httpx, "Client", _FakeClient)
    monkeypatch.setattr(ms, "list_remote_files", lambda **kw: remote)

    summary = ms.init_from_modelscope(["daily_forward"])

    assert summary["skipped"] == 0
    assert summary["downloaded"] == 2


def test_init_rejects_unknown_dataset(tmp_path, monkeypatch):
    import pytest

    root = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(ms, "list_remote_files", lambda **kw: [])

    with pytest.raises(ValueError):
        ms.init_from_modelscope(["not_a_dataset"])


def test_classify_per_share():
    assert ms._classify("3_financial_data/per_share/000001.SZ.parquet") == (
        "per_share",
        "v1_symbol",
    )


def test_preflight_orders_by_spec_and_has_repo_url(tmp_path, monkeypatch):
    root = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))

    # 故意乱序、跨类别，验证输出按 DATASETS 规格顺序（即 6 大类分组）
    remote = [
        ms.RemoteFile(
            path="5_technical_derived/valuation/dt=20260101/data.parquet",
            size=1,
            sha256="a",
            dataset="valuation",
            layout="v2_daily_partition",
        ),
        ms.RemoteFile(
            path="1_kline_data/daily_forward/dt=20260101/data.parquet",
            size=1,
            sha256="b",
            dataset="daily_forward",
            layout="v2_daily_partition",
        ),
        ms.RemoteFile(
            path="3_financial_data/per_share/000001.SZ.parquet",
            size=1,
            sha256="c",
            dataset="per_share",
            layout="v1_symbol",
        ),
        ms.RemoteFile(
            path="6_ml_datasets/l1_factors/dt=20260101/data.parquet",
            size=1,
            sha256="d",
            dataset="l1_factors",
            layout="v2_daily_partition",
        ),
    ]
    monkeypatch.setattr(ms, "list_remote_files", lambda **kw: remote)

    # 本地已存在 daily_forward 的 1 字节文件，且状态库登记了与远端一致的 sha256
    local = root / "1_kline_data" / "daily_forward" / "dt=20260101" / "data.parquet"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"x")
    ms._upsert_state_rows(
        root,
        [
            (
                "1_kline_data/daily_forward/dt=20260101/data.parquet",
                "b",
                "b",
                1,
                str(local),
                "v2_daily_partition",
                "daily_forward",
            )
        ],
    )

    pf = ms.preflight_modelscope()
    assert [d["dataset"] for d in pf["datasets"]] == [
        "daily_forward",
        "per_share",
        "valuation",
        "l1_factors",
    ]
    assert (
        pf["repo_url"]
        == "https://www.modelscope.cn/datasets/qusong0627/LightGBM_Alpha300"
    )
    assert pf["total_bytes"] == 4
    assert pf["skip_files"] == 1  # size 一致 + 状态库 sha256 一致
    assert pf["skip_bytes"] == 1
    assert pf["missing_bytes"] == 3
    assert pf["changed_bytes"] == 0


def test_preflight_minimal_filters_only_ml_recent_days(tmp_path, monkeypatch):
    root = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))

    remote = [
        # 非 ML 数据集：必须全部保留，不受 ml_recent_days 影响
        ms.RemoteFile(
            path="1_kline_data/daily_forward/dt=20250101/data.parquet",
            size=10,
            sha256="k1",
            dataset="daily_forward",
            layout="v2_daily_partition",
        ),
        ms.RemoteFile(
            path="1_kline_data/daily_forward/dt=20261220/data.parquet",
            size=10,
            sha256="k2",
            dataset="daily_forward",
            layout="v2_daily_partition",
        ),
        # ML 数据集：按自身最新分区日期 2026-12-20 往前裁剪 30 天（cutoff=2026-11-20）
        ms.RemoteFile(
            path="6_ml_datasets/l1_l2_factors/dt=20250101/data.parquet",
            size=100,
            sha256="m0",
            dataset="l1_l2_factors",
            layout="v2_daily_partition",
        ),
        ms.RemoteFile(
            path="6_ml_datasets/l1_l2_factors/dt=20261119/data.parquet",
            size=100,
            sha256="m1",
            dataset="l1_l2_factors",
            layout="v2_daily_partition",
        ),
        ms.RemoteFile(
            path="6_ml_datasets/l1_l2_factors/dt=20261120/data.parquet",
            size=50,
            sha256="m2",
            dataset="l1_l2_factors",
            layout="v2_daily_partition",
        ),
        ms.RemoteFile(
            path="6_ml_datasets/l1_l2_factors/dt=20261220/data.parquet",
            size=50,
            sha256="m3",
            dataset="l1_l2_factors",
            layout="v2_daily_partition",
        ),
        # 非分区快照文件：应保留
        ms.RemoteFile(
            path="6_ml_datasets/l1_l2_factors/schema.parquet",
            size=5,
            sha256="m4",
            dataset="l1_l2_factors",
            layout="v2_daily_partition",
        ),
        # features_daily 为回测历史 ST 状态必需源，必须完整保留，不得被裁剪
        ms.RemoteFile(
            path="6_ml_datasets/features_daily/dt=20251225/data.parquet",
            size=20,
            sha256="f1",
            dataset="features_daily",
            layout="v2_daily_partition",
        ),
        ms.RemoteFile(
            path="6_ml_datasets/features_daily/dt=20261220/data.parquet",
            size=20,
            sha256="f2",
            dataset="features_daily",
            layout="v2_daily_partition",
        ),
    ]
    monkeypatch.setattr(ms, "list_remote_files", lambda **kw: remote)

    pf = ms.preflight_modelscope(ml_recent_days=30)
    assert pf["profile"] == "minimal"
    assert pf["ml_recent_days"] == 30
    assert pf["total_bytes_unfiltered"] == 365
    assert pf["total_bytes"] == 165
    assert pf["saved_bytes"] == 200

    by_name = {d["dataset"]: d for d in pf["datasets"]}
    assert by_name["daily_forward"]["files"] == 2
    assert by_name["daily_forward"]["is_ml"] is False
    assert by_name["features_daily"]["files"] == 2
    assert by_name["features_daily"]["is_ml"] is False
    assert by_name["features_daily"]["cutoff_date"] is None
    assert by_name["l1_l2_factors"]["is_ml"] is True
    assert by_name["l1_l2_factors"]["files"] == 3
    assert by_name["l1_l2_factors"]["files_unfiltered"] == 5
    assert by_name["l1_l2_factors"]["latest_date"] == "2026-12-20"
    assert by_name["l1_l2_factors"]["cutoff_date"] == "2026-11-20"


def test_init_minimal_downloads_recent_ml_and_preserves_existing_state(
    tmp_path, monkeypatch
):
    import hashlib
    import sqlite3

    root = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))

    payload_old = b"old-ml"
    payload_new = b"new-ml"
    remote = [
        ms.RemoteFile(
            path="6_ml_datasets/factor_dictionary/dt=20250101/data.parquet",
            size=len(payload_old),
            sha256=hashlib.sha256(payload_old).hexdigest(),
            dataset="factor_dictionary",
            layout="v2_daily_partition",
        ),
        ms.RemoteFile(
            path="6_ml_datasets/factor_dictionary/dt=20261220/data.parquet",
            size=len(payload_new),
            sha256=hashlib.sha256(payload_new).hexdigest(),
            dataset="factor_dictionary",
            layout="v2_daily_partition",
        ),
    ]
    monkeypatch.setattr(ms, "list_remote_files", lambda **kw: remote)

    # 预先在状态库里登记一条历史分区记录，验证局部同步不会将其抹除
    old_key = "6_ml_datasets/factor_dictionary/dt=20240101/data.parquet"
    ms._upsert_state_rows(
        root,
        [
            (
                old_key,
                "legacy-sha",
                "legacy-sha",
                12,
                str(root / old_key),
                "v2_daily_partition",
                "factor_dictionary",
            )
        ],
    )

    downloaded_paths: list[str] = []

    def _fake_download(_client, _url, rf, target):
        downloaded_paths.append(rf.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload_new)
        return "downloaded"

    monkeypatch.setattr(ms, "_download_one", _fake_download)

    summary = ms.init_from_modelscope(ml_recent_days=30)
    assert summary["profile"] == "minimal"
    assert summary["ml_recent_days"] == 30
    assert downloaded_paths == [
        "6_ml_datasets/factor_dictionary/dt=20261220/data.parquet"
    ]
    assert summary["downloaded"] == 1

    db_path = ms._state_db_paths(root)[0]
    conn = sqlite3.connect(str(db_path))
    try:
        keys = {
            row[0]
            for row in conn.execute(
                "SELECT key FROM objects WHERE dataset='factor_dictionary'"
            ).fetchall()
        }
    finally:
        conn.close()
    assert old_key in keys
    assert "6_ml_datasets/factor_dictionary/dt=20261220/data.parquet" in keys

    from backend.shared.quantdb_sync_policy import read_sync_policy

    policy = read_sync_policy(root)
    assert policy["profile"] == "minimal"
    assert policy["ml_recent_days"] == 30


def test_partial_non_ml_init_preserves_minimal_sync_policy(tmp_path, monkeypatch):
    import hashlib

    from backend.shared.quantdb_sync_policy import read_sync_policy, write_sync_policy

    root = tmp_path / "quantdb"
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))

    write_sync_policy(root, profile="minimal", ml_recent_days=30, source="test")

    payload = b"kline"
    remote = [
        ms.RemoteFile(
            path="1_kline_data/daily_forward/dt=20261220/data.parquet",
            size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            dataset="daily_forward",
            layout="v2_daily_partition",
        )
    ]
    monkeypatch.setattr(ms, "list_remote_files", lambda **kw: remote)
    monkeypatch.setattr(
        ms,
        "_download_one",
        lambda _c, _u, _rf, target: (
            target.parent.mkdir(parents=True, exist_ok=True)
            or target.write_bytes(payload)
            or "downloaded"
        ),
    )

    ms.init_from_modelscope(datasets=["daily_forward"])
    policy = read_sync_policy(root)
    assert policy["profile"] == "minimal"
    assert policy["ml_recent_days"] == 30


def test_quantdb_daily_sync_respects_minimal_sync_policy(tmp_path, monkeypatch):
    import sqlite3

    from backend.scripts import quantdb_daily_sync as qsync
    from backend.shared.quantdb_sync_policy import write_sync_policy

    root = tmp_path / "quantdb"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(qsync, "QUANTDB_DATA_DIR", root)
    monkeypatch.setenv("QUANTDB_STATE_DIR", str(tmp_path / "state"))
    write_sync_policy(root, profile="minimal", ml_recent_days=30, source="test")

    class _FakeClient:
        def _get(self, _path, _params):
            return {
                "releases": [
                    {
                        "release_id": "20261220.1",
                        "objects": [
                            {
                                "key": f"6_ml_datasets/l1_l2_factors/dt={day}/data.parquet",
                                "relative_path": f"6_ml_datasets/l1_l2_factors/dt={day}/data.parquet",
                                "sha256": f"sha-{day}",
                                "size": 100,
                            }
                            for day in ("20250101", "20261119", "20261120", "20261220")
                        ],
                    }
                ]
            }

        def query_manifest(self, **_kw):
            return []

        @staticmethod
        def _normalise_release_key(key):
            return key

    downloaded: list[str] = []

    def _fake_download(_client, _ds, _cat, key, target, _layout, **_kw):
        downloaded.append(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * 100)
        return ("sha-ok", "md5-ok", 100)

    monkeypatch.setattr(qsync, "_download_object", _fake_download)

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE objects (key TEXT PRIMARY KEY, etag TEXT, sha256 TEXT, size INTEGER, path TEXT, layout TEXT, dataset TEXT)"
    )
    conn.execute(
        "CREATE TABLE releases (dataset TEXT PRIMARY KEY, release_id TEXT NOT NULL)"
    )
    try:
        # 1) 默认受 minimal 策略保护：只拉取最近 30 天（2026-11-20 与 2026-12-20）
        qsync._sync_v2_dataset(_FakeClient(), conn, "6", "l1_l2_factors", since=None)
        assert sorted(downloaded) == [
            "6_ml_datasets/l1_l2_factors/dt=20261120/data.parquet",
            "6_ml_datasets/l1_l2_factors/dt=20261220/data.parquet",
        ]

        # 2) 非 ML 数据集不受 ml_recent_days 限制
        downloaded.clear()

        class _FakeKlineClient:
            def _get(self, _path, _params):
                return {
                    "releases": [
                        {
                            "release_id": "20261220.1",
                            "objects": [
                                {
                                    "key": f"1_kline_data/daily_forward/dt={day}/data.parquet",
                                    "relative_path": f"1_kline_data/daily_forward/dt={day}/data.parquet",
                                    "sha256": f"sha-k-{day}",
                                    "size": 100,
                                }
                                for day in ("20250101", "20261220")
                            ],
                        }
                    ]
                }

            def query_manifest(self, **_kw):
                return []

            @staticmethod
            def _normalise_release_key(key):
                return key

        qsync._sync_v2_dataset(_FakeKlineClient(), conn, "1", "daily_forward", since=None)
        assert len(downloaded) == 2

        # 3) ignore_sync_policy=True 可显式拉取全部历史
        downloaded.clear()
        qsync._sync_v2_dataset(
            _FakeClient(),
            conn,
            "6",
            "l1_l2_factors",
            since=None,
            ignore_sync_policy=True,
        )
        assert "6_ml_datasets/l1_l2_factors/dt=20250101/data.parquet" in downloaded
        assert "6_ml_datasets/l1_l2_factors/dt=20261119/data.parquet" in downloaded
    finally:
        conn.close()
