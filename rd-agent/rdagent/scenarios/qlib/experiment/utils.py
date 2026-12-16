import re
import shutil
from pathlib import Path

import pyarrow.parquet as pq

from rdagent.components.coder.factor_coder.config import FACTOR_COSTEER_SETTINGS
from rdagent.utils.env import QTDockerEnv


def generate_data_folder_from_qlib():
    template_path = Path(__file__).parent / "factor_data_template"
    qtde = QTDockerEnv()
    qtde.prepare()

    # Run the Qlib backtest
    execute_log = qtde.check_output(
        local_path=str(template_path),
        entry=f"python generate.py",
    )

    assert (Path(__file__).parent / "factor_data_template" / "daily_pv_all.parquet").exists(), (
        "daily_pv_all.parquet is not generated. It means rdagent/scenarios/qlib/experiment/factor_data_template/generate.py is not executed correctly. Please check the log: \n"
        + execute_log
    )
    assert (Path(__file__).parent / "factor_data_template" / "daily_pv_debug.parquet").exists(), (
        "daily_pv_debug.parquet is not generated. It means rdagent/scenarios/qlib/experiment/factor_data_template/generate.py is not executed correctly. Please check the log: \n"
        + execute_log
    )

    Path(FACTOR_COSTEER_SETTINGS.data_folder).mkdir(parents=True, exist_ok=True)
    shutil.copy(
        Path(__file__).parent / "factor_data_template" / "daily_pv_all.parquet",
        Path(FACTOR_COSTEER_SETTINGS.data_folder) / "daily_pv.parquet",
    )
    shutil.copy(
        Path(__file__).parent / "factor_data_template" / "README.md",
        Path(FACTOR_COSTEER_SETTINGS.data_folder) / "README.md",
    )

    Path(FACTOR_COSTEER_SETTINGS.data_folder_debug).mkdir(parents=True, exist_ok=True)
    shutil.copy(
        Path(__file__).parent / "factor_data_template" / "daily_pv_debug.parquet",
        Path(FACTOR_COSTEER_SETTINGS.data_folder_debug) / "daily_pv.parquet",
    )
    shutil.copy(
        Path(__file__).parent / "factor_data_template" / "README.md",
        Path(FACTOR_COSTEER_SETTINGS.data_folder_debug) / "README.md",
    )


def describe_panel(path: Path, variable_list=None) -> str:
    """只读 Parquet 元数据，避免在创建 Scenario 时重复加载整张面板。"""
    schema = pq.read_schema(path)
    columns = {
        f.name: str(f.type) for f in schema if f.name not in ("datetime", "instrument")
    }
    if not {"datetime", "instrument"}.issubset(schema.names) or not columns:
        raise ValueError(f"因子面板缺少双层索引或数据列: {path.name}")
    fields = ", ".join(
        f"{c}: {columns[c]}" for c in variable_list or columns if c in columns
    )
    return (
        f"# {path.name}\n\n## File Type\nParquet\n\n"
        f"Read with pd.read_parquet('{path.name}'). "
        "The index is a MultiIndex (datetime, instrument). "
        "Keep the original index and column names including the $ prefix.\n"
        f"## Columns\n{fields}\n"
    )


def get_file_desc(p: Path, variable_list=None) -> str:
    p = Path(p)
    if p.suffix == ".parquet":
        return describe_panel(p, variable_list)
    if p.suffix == ".md":
        return f"# {p.name}\n\n{p.read_text(encoding='utf-8')}"
    raise ValueError(f"Unknown factor data file: {p.name}")


def get_data_folder_intro(fname_reg: str = ".*", flags=0, variable_mapping=None) -> str:
    """
    Directly get the info of the data folder.
    It is for preparing prompting message.

    Parameters
    ----------
    fname_reg : str
        a regular expression to filter the file name.

    flags: str
        flags for re.match

    Returns
    -------
        str
            The description of the data folder.
    """

    if (
        not Path(FACTOR_COSTEER_SETTINGS.data_folder).exists()
        or not Path(FACTOR_COSTEER_SETTINGS.data_folder_debug).exists()
    ):
        raise FileNotFoundError("Missing full or debug factor input directory")
    content_l = []
    for p in Path(FACTOR_COSTEER_SETTINGS.data_folder_debug).iterdir():
        if p.suffix not in (".parquet", ".md") or not p.is_file():
            continue
        if re.match(fname_reg, p.name, flags) is not None:
            if variable_mapping:
                content_l.append(get_file_desc(p, variable_mapping.get(p.stem, [])))
            else:
                content_l.append(get_file_desc(p))
    return "\n----------------- file splitter -------------\n".join(content_l)
