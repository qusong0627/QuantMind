"""在执行副本上迁移历史因子源码。只转换语法，不打开旧文件或改写版本记录。"""

import ast
import re

_LEGACY = re.compile(
    r"\b(?:read_hdf|to_hdf|HDFStore|h5py)\b|\.h(?:5|df5?)\b|(?:import|from)\s+tables\b",
    re.I,
)
_NAMES = {
    "daily_pv.h5": "daily_pv.parquet",
    "daily_pv_debug.h5": "daily_pv_debug.parquet",
    "result.h5": "result.parquet",
}


class _ParquetSource(ast.NodeTransformer):
    def visit_Constant(self, node):
        if isinstance(node.value, str):
            for old, new in _NAMES.items():
                if node.value in (old, "./" + old):
                    node.value = new
        return node

    def visit_Call(self, node):
        self.generic_visit(node)
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in (
            "read_hdf",
            "to_hdf",
        ):
            return node
        # 仅迁移单表整读整写，不猜测 where、append、多个 key 等语义。
        kwargs = {kw.arg: kw.value for kw in node.keywords}
        if (
            len(node.args) > 2
            or set(kwargs) - {"key", "mode", "path_or_buf", "format"}
            or (
                "mode" in kwargs
                and getattr(kwargs["mode"], "value", None) not in ("r", "w")
            )
        ):
            raise ValueError("复杂的历史因子读写无法自动转换，请改用单表 Parquet")
        path = node.args[0] if node.args else kwargs.get("path_or_buf")
        if path is None:
            raise ValueError("历史因子缺少输入或输出路径")
        node.args = [path]
        node.keywords = []
        if func.attr == "read_hdf":
            func.attr = "read_parquet"
        else:
            # 历史结果既有 Series 也有 DataFrame。
            func.value = ast.Call(ast.Name("_qm_frame", ast.Load()), [func.value], [])
            func.attr = "to_parquet"
        return node


def parquet_factor_source(code: str) -> str:
    """Parquet 原生代码保持原样，历史 pandas 代码只做一次 AST 迁移。"""
    if not _LEGACY.search(code):
        return code
    tree = _ParquetSource().visit(ast.parse(code))
    for node in ast.walk(tree):
        if isinstance(node, (ast.ImportFrom, ast.alias)):
            module = node.module if isinstance(node, ast.ImportFrom) else node.name
            if (module or "").split(".")[0] in {"h5py", "tables"}:
                raise ValueError("请使用单表 Parquet 文件接口")
        if isinstance(node, (ast.Name, ast.Attribute, ast.alias)):
            name = getattr(node, "id", None) or getattr(node, "attr", None) or node.name
            if _LEGACY.search(name):
                raise ValueError("该历史因子的文件接口无法迁移，请使用 Parquet")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if re.search(r"\.h(?:5|df5?)$", node.value, re.I):
                raise ValueError(
                    "无法识别历史面板文件名，请使用 daily_pv.parquet 和 result.parquet"
                )
    pos = 0
    for i, stmt in enumerate(tree.body):
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            pos = i + 1
    tree.body.insert(
        pos, ast.parse("from pandas import DataFrame as _qm_frame").body[0]
    )
    return ast.unparse(ast.fix_missing_locations(tree))
