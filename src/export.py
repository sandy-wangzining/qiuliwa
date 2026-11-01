"""导出本次已经查到的数据，不为下载重新扫描数仓。"""

import csv
import json
import logging
import re
import secrets
from pathlib import Path

from src.chart import prune_artifacts
from src.models import QueryResult

logger = logging.getLogger(__name__)
_NUMBER = re.compile(r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False, default=str)
    text = str(value)
    # 数值仍可参与表格计算，公式形态的字符串按文本打开。
    if not _NUMBER.fullmatch(text) and (
        text.startswith(("\t", "\r", "\n")) or text.lstrip().startswith(("=", "+", "-", "@"))
    ):
        return "'" + text
    return text


def write_csv(result: QueryResult, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"query-{secrets.token_hex(12)}.csv"
    temporary = path.with_suffix(".tmp")
    try:
        with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow([_cell(column) for column in result.columns])
            writer.writerows([_cell(value) for value in row] for row in result.rows)
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    try:
        prune_artifacts(directory, suffix=".csv")
    except OSError as error:
        logger.warning("清理历史 CSV 失败：%s", error)
    return path
