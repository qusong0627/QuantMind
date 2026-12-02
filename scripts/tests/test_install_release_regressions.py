"""安装坑回归：发布断言 stamp 解析 + v1.1.0 迁移的 trade_time 回填。

2026-12-02 实测（新机 + master 离线包 + next 代码）：
1. ``deploy/release_lib.sh`` 的 stamp 解析用双引号 sed，``[^"]`` 提前闭合 →
   任何 shell 都是 ``Unterminated quoted string``（仅在 ``QM_PROD_OVERLAY_OK=true``
   的不可变发布模式才执行，开发机 bind-mount 模式不跑，所以长期没被发现）。
2. ``data/upgrade_v1.1.0.sql`` 无条件 ``UPDATE sim_trades SET executed_at=trade_time``；
   新离线包 schema 只有 ``executed_at`` → 整份迁移中止。
3. 断言在容器 recreate 后立即执行，stamp 尚未写入 → 需要就绪重试。

本文件是静态/纯函数回归，不连库、不碰 docker。
"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_release_lib_stamp_parse_is_shell_safe():
    lib = (ROOT / "deploy" / "release_lib.sh").read_text(encoding="utf-8")

    # 旧坏形态：双引号 sed 里的 \"commit\"；新实现用 python3 解析
    assert '\\"commit\\"' not in lib
    assert "deploy_stamp.json" in lib
    assert "python3 -c" in lib
    # 容器就绪重试（recreate 后 stamp 可能还没写）
    assert "seq 1 30" in lib


def test_release_lib_stamp_parse_python_one_liner(tmp_path: Path):
    """与 lib 内同一段 python3 解析命令：能取出 commit（含引号/转义安全）。"""
    stamp = tmp_path / "deploy_stamp.json"
    stamp.write_text(
        json.dumps({"commit": "abc123def", "branch": "next"}, ensure_ascii=False),
        encoding="utf-8",
    )
    # 与 lib 内同一解析表达式（容器里固定 /app 路径；测试换成 argv 路径）
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            'import json,sys; print(json.load(open(sys.argv[1])).get("commit") or "")',
            str(stamp),
        ],
        text=True,
    ).strip()
    assert out == "abc123def"


def test_upgrade_v110_trade_time_backfill_is_guarded():
    sql = (ROOT / "data" / "upgrade_v1.1.0.sql").read_text(encoding="utf-8")

    # 回填必须包在列存在性判断里（新 schema 无 trade_time）
    assert "column_name = 'trade_time'" in sql
    assert "IF EXISTS (" in sql
    assert "SET executed_at = trade_time" in sql
