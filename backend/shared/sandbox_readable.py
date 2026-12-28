"""补齐 other 读/执行位，让 uid 65534 的推理沙箱能读到属主产物。

推理 / 挖掘沙箱固定以 ``65534:65534`` 运行（见
``shared.user_code_sandbox.isolated_options``），根文件系统只读，模型与数据
目录都以 ``ro`` 挂载：沙箱既不是属主也不在属组，唯一能生效的就是 other 位。
产物落成 ``0600``（``tempfile.NamedTemporaryFile`` 的默认权限）时沙箱直接
EACCES，表现为 ``can't open file ... [Errno 13] Permission denied``
（2026-11 模型广场导入事故，见 backend/services/api/routers/hub_proxy.py）。

这里的函数只补位、不缩减属主与组已有的权限，可反复执行；符号链接与非普通
文件一律跳过。
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

DIR_OTHER_BITS = 0o005  # o+rx：目录必须可遍历
FILE_OTHER_BITS = 0o004  # o+r：文件必须可读


def _entry_mode(path: str | Path) -> int | None:
    """返回普通文件/目录的 lstat 模式位；符号链接与其他类型返回 None。"""
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return None
    if stat.S_ISLNK(mode):
        return None
    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
        return None
    return mode


def other_bits_for(mode: int) -> int:
    """目录要 o+rx，普通文件要 o+r。"""
    return DIR_OTHER_BITS if stat.S_ISDIR(mode) else FILE_OTHER_BITS


def plan_other_bits(path: str | Path) -> tuple[int, int] | None:
    """返回 ``(当前权限, 补齐后的权限)``；已满足或不可处理时返回 None。"""
    mode = _entry_mode(path)
    if mode is None:
        return None
    current = stat.S_IMODE(mode)
    need = other_bits_for(mode)
    if current & need == need:
        return None
    return current, current | need


def missing_other_bits(path: str | Path) -> bool:
    return plan_other_bits(path) is not None


def grant_other(path: str | Path, bits: int | None = None) -> bool:
    """补齐 other 位，返回是否实际修改。``bits`` 缺省按文件/目录自动选择。"""
    mode = _entry_mode(path)
    if mode is None:
        return False
    current = stat.S_IMODE(mode)
    need = other_bits_for(mode) if bits is None else bits
    if current & need == need:
        return False
    try:
        os.chmod(path, current | need)
    except OSError as exc:
        logger.warning("补齐 other 位失败 %s: %s", path, exc)
        return False
    return True


def seal_parent_chain(path: str | Path, *, levels: int = 8) -> int:
    """向上补齐目录链的 o+rx；任一层缺位都会让沙箱断链。"""
    changed = 0
    current = Path(path).absolute()
    for _ in range(max(levels, 0)):
        current = current.parent
        if current == current.parent:
            break
        if grant_other(current, DIR_OTHER_BITS):
            changed += 1
    return changed


def seal_sandbox_inputs(model_dir: str | Path) -> int:
    """补齐一个模型目录的沙箱可读位：上级链路 + 目录本身 + 顶层条目。

    只扫顶层，不递归产物子目录（``pred_daily`` 之类），避免在 CFS 上把每次
    推理都变成上千次 setattr；模型权重、metadata、inference.py 都在顶层。
    """
    root = Path(model_dir)
    changed = seal_parent_chain(root)
    if grant_other(root, DIR_OTHER_BITS):
        changed += 1
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        logger.warning("扫描模型目录失败 %s: %s", root, exc)
        return changed
    for entry in entries:
        if grant_other(entry):
            changed += 1
    return changed


def sandbox_can_read(path: str | Path, boundary: str | Path) -> bool:
    """uid 65534 能否打开 ``path``。

    ``boundary`` 是挂载根（模型目录），它以上的挂载点由 Docker 创建，不归
    业务管辖，因此只校验 boundary 以内的每一层目录 o+x 与目标文件 o+r。
    """
    target = Path(path)
    root = Path(boundary)
    if target != root and root not in target.parents:
        raise ValueError("权限检查边界必须是目标的上级目录")
    mode = _entry_mode(target)
    if mode is None or not stat.S_ISREG(mode):
        return False
    if stat.S_IMODE(mode) & FILE_OTHER_BITS != FILE_OTHER_BITS:
        return False
    current = target.parent
    while True:
        dir_mode = _entry_mode(current)
        if dir_mode is None or not stat.S_ISDIR(dir_mode):
            return False
        if stat.S_IMODE(dir_mode) & DIR_OTHER_BITS != DIR_OTHER_BITS:
            return False
        if current == root:
            return True
        if current == current.parent:
            raise ValueError("权限检查边界不在目标路径上")
        current = current.parent


def seal_tree(
    root: str | Path,
    *,
    dry_run: bool = False,
    on_change: Callable[[Path, int, int], None] | None = None,
) -> tuple[int, int]:
    """递归补齐目录树的 other 位，返回 ``(扫描项, 修补项)``。"""
    scanned = fixed = 0
    base = Path(root)
    scanned += 1
    fixed += _relax_tree_entry(base, dry_run=dry_run, on_change=on_change)
    for dirpath, _dirnames, filenames in os.walk(base, followlinks=False):
        current = Path(dirpath)
        scanned += 1
        fixed += _relax_tree_entry(current, dry_run=dry_run, on_change=on_change)
        for name in filenames:
            scanned += 1
            fixed += _relax_tree_entry(
                current / name, dry_run=dry_run, on_change=on_change
            )
    return scanned, fixed


def scan_tree(root: str | Path, *, max_samples: int = 20) -> dict[str, object]:
    """只读扫描目录树的 other 位漂移，不做任何修改。

    返回 ``{root, scanned, drifted, missing, samples}``；``samples`` 是最多
    ``max_samples`` 条待补位条目的 ``(path, mode)``。用于定时巡检与
    ``seal_readable_permissions.py --check``。
    """
    base = Path(root)
    report: dict[str, object] = {
        "root": str(base),
        "scanned": 0,
        "drifted": 0,
        "missing": not base.is_dir(),
        "samples": [],
    }
    if report["missing"]:
        return report
    samples: list[dict[str, object]] = []
    scanned = drifted = 0
    for dirpath, _dirnames, filenames in os.walk(base, followlinks=False):
        for entry in (Path(dirpath), *(Path(dirpath) / name for name in filenames)):
            scanned += 1
            plan = plan_other_bits(entry)
            if plan is None:
                continue
            drifted += 1
            if len(samples) < max(max_samples, 0):
                samples.append({"path": str(entry), "mode": oct(plan[0])})
    report["scanned"] = scanned
    report["drifted"] = drifted
    report["samples"] = samples
    return report


def _relax_tree_entry(
    path: Path,
    *,
    dry_run: bool,
    on_change: Callable[[Path, int, int], None] | None,
) -> int:
    plan = plan_other_bits(path)
    if plan is None:
        return 0
    current, fixed = plan
    if on_change is not None:
        on_change(path, current, fixed)
    if dry_run:
        return 1
    return 1 if grant_other(path) else 0
