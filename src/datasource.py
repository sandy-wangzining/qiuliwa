"""执行层：把 SQL 送进数据源，拿回 DataFrame。

两种实现：
  FixtureDataSource —— 本地样例数据（SQLite 承载）。开发和测试走它，不依赖网络与 AK。
  OdpsDataSource    —— 真实 MaxCompute（pyodps）。

fixture 不是"假的"：它把样例 CSV 灌进内存 SQLite，**真实执行**模型生成的 SQL。
这样端到端测试能真正验证 SQL 正确性，而不只是验证我们以为它会生成什么。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from pathlib import Path
from typing import Protocol

import pandas as pd

from src.config import get_settings
from src.models import QueryResult

logger = logging.getLogger(__name__)

# 只在 FROM / JOIN 的位置改写表名。不能对整条 SQL 做替换——
# 字符串字面量里也有点号（比如 pkg_name = 'com.companion.omigo.android'），
# 整条替换会把它当成 schema.table 去加载，报一个和真正问题无关的错。
_TABLE_REF = re.compile(r"\b(from|join)\s+([`\w.]+)", re.IGNORECASE)


class DataSource(Protocol):
    def execute(self, sql: str) -> pd.DataFrame: ...

    def partition_exists(self, table: str, partition_key: str, value: str) -> bool: ...


class FixtureDataSource:
    """本地样例数据。CSV 按表名命名（裸表名，如 dws_user_login.csv）。

    分区存在性由 fixtures/partitions.json 声明，用来测试"分区未产出"的分支——
    这个分支必须能被测到，否则线上第一次遇到 T-1 没跑完就会报 0。
    """

    def __init__(self, fixture_dir: Path | None = None) -> None:
        settings = get_settings()
        self.dir = Path(fixture_dir or settings.fixture_dir)
        # check_same_thread=False：网页入口把取数放在工作线程里跑，而连接是模块导入时
        # 在主线程建的。不加这个参数，fixture 模式下网页每次取数都会抛
        # "SQLite objects created in a thread can only be used in that same thread"，
        # 白烧三次 LLM 调用后回一句"重试仍未成功"。加锁保证并发安全。
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.create_function("if", 3, lambda cond, a, b: a if cond else b)
        self._loaded: set[str] = set()
        self._partitions: dict[str, list[str]] = {}
        self._load_partitions()

    def _load_partitions(self) -> None:
        path = self.dir / "partitions.json"
        if path.exists():
            self._partitions = json.loads(path.read_text(encoding="utf-8"))

    def _ensure_loaded(self, bare_name: str) -> None:
        if bare_name in self._loaded:
            return
        path = self.dir / f"{bare_name}.csv"
        if not path.exists():
            raise FileNotFoundError(
                f"样例数据里没有 {bare_name}。fixture 模式下只有 {self.dir} 下的表可用"
            )
        pd.read_csv(path).to_sql(bare_name, self._conn, if_exists="replace", index=False)
        self._loaded.add(bare_name)
        logger.debug("已加载样例表 %s", bare_name)

    def _rewrite(self, sql: str) -> str:
        """把 `project.schema.table` / `schema.table` 压成裸表名，并加载对应的样例表。"""

        def _replace(match: re.Match[str]) -> str:
            keyword, raw = match.group(1), match.group(2).strip("`")
            bare = raw.split(".")[-1]
            self._ensure_loaded(bare)
            return f"{keyword} {bare}"

        return _TABLE_REF.sub(_replace, sql)

    def execute(self, sql: str) -> pd.DataFrame:
        with self._lock:
            return pd.read_sql_query(self._rewrite(sql), self._conn)

    def partition_exists(self, table: str, partition_key: str, value: str) -> bool:
        bare = table.split(".")[-1]
        declared = self._partitions.get(bare)
        if declared is None:
            # 没有声明就按"数据都在"处理，避免 fixture 模式处处报未产出
            return True
        return value in declared


class OdpsDataSource:
    """真实 MaxCompute。

    AK/SK 只从环境变量取；RAM 子账号权限只给 Select，这是账号层的兜底。
    """

    def __init__(self, project: str = "", endpoint: str = "") -> None:
        import os

        from odps import ODPS

        ak_id = os.environ.get("ALIYUN_AK_ID", "")
        ak_secret = os.environ.get("ALIYUN_AK_SECRET", "")
        project = project or os.environ.get("MC_PROJECT", "")
        endpoint = endpoint or os.environ.get("MC_ENDPOINT", "")
        missing = [
            name
            for name, value in (
                ("ALIYUN_AK_ID", ak_id),
                ("ALIYUN_AK_SECRET", ak_secret),
                ("MC_PROJECT", project),
                ("MC_ENDPOINT", endpoint),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                f"MaxCompute 配置缺失：{', '.join(missing)}。"
                f"复制 .env.example 为 .env 并填好这几项（AK 必须挂只读的 RAM 子账号）"
            )

        self._client = ODPS(
            access_id=ak_id, secret_access_key=ak_secret, project=project, endpoint=endpoint
        )
        self._tables: dict[str, object] = {}
        # 懒加载的表句柄。网页入口会把取数丢进线程池，两个请求同时第一次
        # 取同一张表时会一起写这个 dict——加锁，代价可以忽略
        self._tables_lock = threading.Lock()

    def _table(self, name: str):
        with self._tables_lock:
            if name not in self._tables:
                self._tables[name] = self._client.get_table(name)
            return self._tables[name]

    def execute(self, sql: str) -> pd.DataFrame:
        with self._client.execute_sql(sql).open_reader() as reader:
            return reader.to_pandas()

    def partition_exists(self, table: str, partition_key: str, value: str) -> bool:
        try:
            return bool(self._table(table).exist_partition(f"{partition_key}={value}"))
        # 拿不到分区信息时按"未产出"处理，宁可让用户重试也不要冒险查一个空分区
        except Exception as e:  # noqa: BLE001
            logger.warning("分区检查失败 table=%s value=%s err=%s", table, value, e)
            return False


def build_datasource(name: str | None = None) -> DataSource:
    settings = get_settings()
    mode = (name or settings.datasource).lower()
    if mode == "odps":
        return OdpsDataSource()
    if mode == "fixture":
        return FixtureDataSource()
    raise ValueError(f"未知的数据源模式：{mode}（可选 fixture / odps）")


def to_query_result(df: pd.DataFrame, sql: str, table: str, partition: str) -> QueryResult:
    def _clean(value: object) -> object:
        """NaN → None，但**嵌套值原样留着**。

        `pd.isna()` 对 list/array 会返回一个数组，`if` 一下就是
        "The truth value of an array is ambiguous" —— MaxCompute 的 array/map
        列经 pandas 过来就是这种形状，而它和取值本身没关系。
        """
        if value is None or isinstance(value, (list, tuple, dict, set)):
            return value
        try:
            return None if pd.isna(value) else value
        except (TypeError, ValueError):
            return value

    return QueryResult(
        sql=sql,
        table=table,
        partition=partition,
        columns=[str(c) for c in df.columns],
        rows=[[_clean(v) for v in row] for row in df.itertuples(index=False)],
        row_count=len(df),
    )
