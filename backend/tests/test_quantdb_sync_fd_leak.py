"""QuantDB 同步下载连接释放与任务恢复回归测试。

背景：2026-12-21 历史同步 index_weights 时，上游对数千个历史分区返回 404；
_download_stream(stream=True) 的响应未关闭，且 Future 一直保留异常 traceback，
socket 累积到 ulimit 1024 触发 Errno 24，API 被看门狗重启后内存任务丢失，
前端误显示成已完成的 Qlib 任务并停止轮询。
"""

import asyncio
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.scripts import quantdb_daily_sync as sync


class ClosingResponse:
    def __init__(self, content: bytes = b"", status_code: int = 200):
        self.content = content
        self.status_code = status_code
        self.closed = False

    def iter_content(self, chunk_size: int):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def close(self):
        self.closed = True


class StatusClient:
    def __init__(self, responses: dict[str, ClosingResponse]):
        self.responses = responses
        self.created: list[ClosingResponse] = []
        self.params: list[dict] = []

    def _get(self, path, params):
        return {"releases": []}

    def query_manifest(self, category_id=None, sub_category=None, layout=None):
        self.manifest_layout = layout
        return self.manifest

    def _normalise_release_key(self, key):
        return key

    def _download_stream(self, params):
        self.params.append(dict(params))
        key = params.get("object_key") or params.get("symbol") or ""
        resp = self.responses[key]
        self.created.append(resp)
        return resp


def _state(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "state.sqlite")
    conn.execute(
        "CREATE TABLE objects (key TEXT PRIMARY KEY, etag TEXT, sha256 TEXT,"
        " size INTEGER, path TEXT, layout TEXT, dataset TEXT)"
    )
    conn.execute(
        "CREATE TABLE releases (dataset TEXT PRIMARY KEY, release_id TEXT NOT NULL)"
    )
    return conn


def test_v1_404_response_is_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "QUANTDB_DATA_DIR", tmp_path)
    key = "2_base_sector/index_weights/dt=20160601/data.parquet"
    resp = ClosingResponse(status_code=404)
    client = StatusClient({key: resp})
    client.manifest = [{"key": key, "symbol": key, "etag": '"abc"'}]
    state = _state(tmp_path)

    done, errors = sync._sync_v1_dataset(client, state, "2", "index_weights")

    assert (done, errors) == (0, 1)
    assert resp.closed is True
    # dt=... 分区必须走 v2 object_key，不能只用 layout=v1&symbol=data
    assert client.params[0]["layout"] == "v2"
    assert client.params[0]["object_key"] == key
    assert client.manifest_layout == "v2"


def test_v1_success_response_is_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "QUANTDB_DATA_DIR", tmp_path)
    key = "2_base_sector/index_weights/dt=20261201/data.parquet"
    resp = ClosingResponse(content=b"payload")
    client = StatusClient({key: resp})
    client.manifest = [{"key": key, "symbol": key, "etag": ""}]
    state = _state(tmp_path)

    done, errors = sync._sync_v1_dataset(client, state, "2", "index_weights")

    assert (done, errors) == (1, 0)
    assert resp.closed is True
    assert (tmp_path / key).read_bytes() == b"payload"


def test_v2_download_object_closes_response_on_404(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "QUANTDB_DATA_DIR", tmp_path)
    key = "6_ml_datasets/features_daily/dt=20261204/data.parquet"
    resp = ClosingResponse(status_code=404)
    client = StatusClient({key: resp})
    state = _state(tmp_path)
    client.objects = {key: {"key": key, "sha256": "x", "size": 1}}
    client.manifest = []
    client._get = lambda path, params: {
        "releases": [{"release_id": "r1", "objects": [client.objects[key]]}]
    }

    done, errors = sync._sync_v2_dataset(client, state, "6", "features_daily")

    assert (done, errors) == (0, 1)
    assert resp.closed is True


def test_iter_completed_limits_inflight_and_releases_futures():
    import threading
    import time

    lock = threading.Lock()
    active = 0
    peak = 0

    def work(item):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.005)
        with lock:
            active -= 1
        if item % 2:
            raise RuntimeError(f"boom {item}")
        return item

    pending = list(range(40))
    seen = []
    for item, fut in sync._iter_completed(pending, work, max_workers=2):
        try:
            seen.append(fut.result())
        except RuntimeError:
            seen.append(item)
        # 已完成 Future 不应再被辅助函数持有
        assert fut.done()

    assert sorted(seen) == pending
    # 在途（运行 + 排队）最多 2 * max_workers
    assert peak <= 4


def test_quantdb_console_filters_qlib_job_and_reclaims_orphan(monkeypatch):
    # 直接按文件加载，避免 admin 包 __init__ 拉起其它重型依赖（如 exchange_calendars）。
    import importlib.util

    module_path = (
        Path(__file__).resolve().parents[1]
        / "services"
        / "api"
        / "routers"
        / "admin"
        / "quantdb_console.py"
    )
    spec = importlib.util.spec_from_file_location("quantdb_console_under_test", module_path)
    console = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(console)
    monkeypatch.setattr(console, "_jobs", {})

    upserted = {}

    def fake_upsert(job_id, **fields):
        upserted.setdefault(job_id, {}).update(fields)

    monkeypatch.setattr(console.quantdb_sync_jobs, "upsert_job", fake_upsert)
    qlib_job = {
        "job_id": "qlib-sdk_update-20261221-194852",
        "status": "completed",
        "started_at": "2026-12-21T19:48:52",
    }
    orphan_job = {
        "job_id": "qdb-20261221-195132-1",
        "status": "running",
        "started_by": "admin",
        "owner_token": "old-pid-token",
        "started_at": "2026-12-21T19:51:32",
    }
    celery_job = {
        "job_id": "qdb-celery-20261221-195200",
        "status": "running",
        "started_by": "celery-scheduler",
        "started_at": "2026-12-21T19:52:00",
    }
    monkeypatch.setattr(
        console.quantdb_sync_jobs,
        "list_jobs",
        lambda: [qlib_job, orphan_job, celery_job],
    )

    resp = asyncio.run(console.list_sync_jobs({}))
    jobs = resp["data"]["jobs"]
    ids = {j["job_id"] for j in jobs}

    assert "qlib-sdk_update-20261221-194852" not in ids
    assert "qdb-celery-20261221-195200" in ids
    orphan = next(j for j in jobs if j["job_id"] == "qdb-20261221-195132-1")
    assert orphan["status"] == "failed"
    assert orphan["stage"] == "orphaned"
    assert upserted[orphan_job["job_id"]]["status"] == "failed"
    assert celery_job["status"] == "running"
    # 所有 job_id 唯一
    assert len(ids) == len(jobs)


def _fake_parquet(body: bytes = b"payload") -> bytes:
    """构造能通过 _is_valid_parquet 校验的最小字节串。"""
    footer_len = len(body)
    return b"PAR1" + body + footer_len.to_bytes(4, "little") + b"PAR1"


def test_v2_valid_parquet_accepted_when_upstream_metadata_stale(tmp_path, monkeypatch):
    """上游 manifest/release 元数据滞后于 CDN 实际对象时，有效 parquet 应被接受并记住对账指纹。"""
    import hashlib

    monkeypatch.setattr(sync, "QUANTDB_DATA_DIR", tmp_path)
    key = "6_ml_datasets/features_daily/dt=20261204/data.parquet"
    content = _fake_parquet(b"newer-object-from-cdn")
    # 声明 size/sha 都指向另一个旧版本
    obj = {
        "key": key,
        "sha256": hashlib.sha256(b"stale-metadata").hexdigest(),
        "size": 123,
        "etag": "",
    }
    state = _state(tmp_path)
    client = StatusClient({key: ClosingResponse(content=content)})
    client.manifest = []
    client._get = lambda path, params: {
        "releases": [{"release_id": "r1", "objects": [obj]}]
    }

    done, errors = sync._sync_v2_dataset(client, state, "6", "features_daily")

    assert (done, errors) == (1, 0)
    assert (tmp_path / key).read_bytes() == content
    assert len(client.params) == 1

    # 第二次同步：同一份上游声明不应重复下载
    client2 = StatusClient({key: ClosingResponse(content=content)})
    client2.manifest = []
    client2._get = lambda path, params: {
        "releases": [{"release_id": "r1", "objects": [obj]}]
    }
    done2, errors2 = sync._sync_v2_dataset(client2, state, "6", "features_daily")
    assert (done2, errors2) == (0, 0)
    assert client2.params == []
