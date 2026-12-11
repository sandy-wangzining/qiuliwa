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
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Protocol

import pandas as pd

from src.config import get_settings
from src.execution import run_bounded
from src.llm import public_error_text
from src.models import QueryResult
from src.partition import PartitionCheckUnavailable

logger = logging.getLogger(__name__)

# 只在 FROM / JOIN 的位置改写表名。不能对整条 SQL 做替换——
# 字符串字面量里也有点号（比如 pkg_name = 'com.companion.omigo.android'），
# 整条替换会把它当成 schema.table 去加载，报一个和真正问题无关的错。
_TABLE_REF = re.compile(r"\b(from|join)\s+([`\w.]+)", re.IGNORECASE)

# 字符串字面量与注释，一次扫完。与 src/guard.py 的 `_NOISE` 同源——datasource 这一份
# 是**有意重复**的：只为了不让 fixture 执行层反向依赖护栏模块（护栏改判据时不该动到取数）。
# 合成一条正则才按"最左优先"判定：分两趟替换的话，`'a--b'`（字面量里含 --）会被后一趟
# 当注释砍掉，`-- it's fine` 里的引号又会被前一趟当字面量开头。
_NOISE = re.compile(r"'(?:[^'\\]|\\.)*'|--[^\n]*|/\*.*?\*/", re.DOTALL)
# 除法改写**额外**要遮蔽双引号与反引号片段：它们不是除法运算符的一部分。
# `_NOISE` 不能直接加——`_rewrite` 靠反引号匹配表名（`` FROM `proj`.`tbl` ``），
# 把反引号一并遮掉会让 fixture 认不出表。两份掩码各管各的。
_DIVISION_NOISE = re.compile(
    r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`|--[^\n]*|/\*.*?\*/", re.DOTALL
)
# CTE 名（`WITH daily AS (...)` / `, daily AS (...)`）。这些是临时名字，不是真表，
# 不能被当成 FROM 的表去加载样例数据。
_CTE_NAME = re.compile(r"(?:\bwith\b|,)\s*([`\w]+)\s+as\s*\(", re.IGNORECASE)


def _mask_literals(sql: str) -> str:
    """把字面量和注释换成**等长**空白。

    与 `src/guard.py` 的 `_mask_literals` 同源（这里复制一份是为了不让 datasource
    依赖 guard）。必须等长：要在掩码文本上取匹配位置、再切片回原 SQL，偏移一旦错位
    就会改错位置——改错比不改更糟。
    """
    return _NOISE.sub(lambda m: " " * (m.end() - m.start()), sql)


class QueryCancelled(RuntimeError):
    """用户在查询飞行途中离开了（关页面 / 断连）。

    单独一个类型，是为了让上层能把"人走了"和"查询真的失败了"分开：
    前者不该被记成工具失败，也不该重试——重试只会再烧一次扫描量。
    """


def _maxcompute_division(sql: str) -> str:
    """把 SQL 里的 `/` 改写成 `* 1.0 /`，对齐 MaxCompute 的除法语义。

    SQLite 的整数除法是**截断**的：`sum(if(...))/count(1)` 在本地返回 0，
    而 MaxCompute 返回 0.5。内置示例卡恰好都显式乘过 1.0，所以这个差异一直没暴露；
    模型或用户直接写普通除法时，本地验收会得到一个看着"合理"的 0。

    只动真正的运算符：字符串字面量与注释先用等长掩码盖掉，再按位置改写原串。
    **双引号/反引号片段也一并遮蔽**：它们常被当字符串或标识符/别名用
    （`SELECT "a/b" AS value`、``SELECT 5/2 AS `rate/day` ``），里面的斜杠不是
    除法运算符——不改的话 SQL 文本和表头都会被静默改成 `a * 1.0 /b`。
    分母为 0 时 SQLite 返回 NULL（改写前后一致），既有浮点表达式也不受影响。
    """
    masked = _DIVISION_NOISE.sub(lambda m: " " * (m.end() - m.start()), sql)
    pieces: list[str] = []
    cursor = 0
    for match in re.finditer(r"/", masked):
        pieces.append(sql[cursor : match.start()])
        pieces.append("* 1.0 /")
        cursor = match.end()
    if not pieces:
        return sql
    pieces.append(sql[cursor:])
    return "".join(pieces)


class DataSource(Protocol):
    def execute(
        self,
        sql: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        deadline: float = 0.0,
    ) -> pd.DataFrame: ...

    def partition_exists(
        self,
        table: str,
        partition_key: str,
        value: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bool: ...


class BudgetedDataSource:
    """元数据、SQL 提交和结果下载都计入同一轮时间；超时后通知底层停查询。"""

    def __init__(self, source: DataSource, deadline: float, cancelled) -> None:
        self.source = source
        self.deadline = deadline
        self.cancelled = cancelled
        if isinstance(source, BudgetedDataSource):
            self.source = source.source
            self.deadline = min(deadline, source.deadline)

            def combined():
                return cancelled() or source.cancelled()

            self.cancelled = combined

    def execute(self, sql: str, *, is_cancelled=None, deadline: float = 0.0) -> pd.DataFrame:
        finish_by = min(self.deadline, deadline or self.deadline)
        stop = threading.Event()

        def abandoned():
            return self.cancelled() or (is_cancelled is not None and is_cancelled())

        def cancelled():
            return stop.is_set() or time.monotonic() >= finish_by or abandoned()

        try:
            return run_bounded(
                lambda: self.source.execute(sql, is_cancelled=cancelled, deadline=finish_by),
                finish_by, abandoned,
            )
        finally:
            stop.set()

    def partition_exists(self, table: str, partition_key: str, value: str, *, is_cancelled=None) -> bool:
        def abandoned():
            return self.cancelled() or (is_cancelled is not None and is_cancelled())

        def cancelled():
            return time.monotonic() >= self.deadline or abandoned()

        return run_bounded(
            lambda: self.source.partition_exists(table, partition_key, value, is_cancelled=cancelled),
            self.deadline, abandoned,
        )

    def list_partitions(
        self, table: str, partition_key: str, *, is_cancelled=None, deadline: float = 0.0
    ) -> list[str] | None:
        """批量分区元数据。**分页与取消/截止时间一起透传**给底层。

        区间完整性检查用它一次拿全表的分区清单；没有这个能力的数据源
        （旧桩 / 未声明分区表的 fixture）会抛 `NotImplementedError`，
        上层据此退回低成本的单点探测。
        """
        if not hasattr(self.source, "list_partitions"):
            raise NotImplementedError
        finish_by = min(self.deadline, deadline or self.deadline)
        stop = threading.Event()

        def abandoned():
            return self.cancelled() or (is_cancelled is not None and is_cancelled())

        def cancelled():
            return stop.is_set() or time.monotonic() >= finish_by or abandoned()

        try:
            return run_bounded(
                lambda: self.source.list_partitions(
                    table, partition_key, is_cancelled=cancelled, deadline=finish_by
                ),
                finish_by,
                abandoned,
            )
        finally:
            stop.set()


# ---------------------------------------------------------------------------
# 给 fixture 的 SQLite 补几个 MaxCompute 函数
#
# 只补时间粒度表达式用到的那几个。语义要和 MaxCompute 一致（尤其 weekofyear 用的是
# ISO 周号，不是"当年第几个自然周"）——不一致的话本地看到的数和生产不一样，
# 而那种差异在界面上完全看不出来。
# ---------------------------------------------------------------------------


def _sqlite_concat(*parts: object) -> str:
    return "".join("" if part is None else str(part) for part in parts)


def _sqlite_to_date(value: object, fmt: object = None) -> str:
    """`to_date('20260925', 'yyyymmdd')` → ISO 日期串，好让后面的函数能解析。"""
    text = str(value or "")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def _fixture_date(value: object) -> date:
    """把 fixture 里的日期取值解析成 `date`。

    **不能直接依赖 `date.fromisoformat`**：它认 8 位纯数字（`20260925`）是从
    Python 3.11 才开始的，而 `pyproject.toml` 声明支持 3.10——在那儿会抛
    `ValueError: Invalid isoformat string`。而且它只在"SQL 直接对分区列调
    weekofyear/quarter"这种形状下才触发（经 `to_date` 的那条路产出的是 ISO 格式），
    本地一路跑得好好的，换台 3.10 的机器才炸。
    """
    text = str(value or "").strip()
    if len(text) == 8 and text.isdigit():
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    return date.fromisoformat(text)


def _sqlite_weekofyear(value: object) -> int:
    """ISO 周号（周一起算、第 1 周含 1 月 4 日），与 MaxCompute 的 weekofyear 一致。"""
    return _fixture_date(value).isocalendar()[1]


def _sqlite_quarter(value: object) -> int:
    return (_fixture_date(value).month - 1) // 3 + 1


def _sqlite_year(value: object) -> int:
    return _fixture_date(value).year


def _sqlite_month(value: object) -> int:
    return _fixture_date(value).month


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
        # 时间粒度的表达式用了 MaxCompute 的函数，sqlite 没有——不补上的话
        # 「按周」「按季」在 fixture 模式下**直接执行失败**（本地开发和 CI 都跑不了），
        # 而且那两个表达式永远执行不到，等于没有测试覆盖。
        self._conn.create_function("concat", -1, _sqlite_concat)
        self._conn.create_function("to_date", 2, _sqlite_to_date)
        self._conn.create_function("weekofyear", 1, _sqlite_weekofyear)
        self._conn.create_function("quarter", 1, _sqlite_quarter)
        # `year` / `month` 是 ISO 周标签那个 `case when` 用的（见 `partition.time_grain_sql`）
        self._conn.create_function("year", 1, _sqlite_year)
        self._conn.create_function("month", 1, _sqlite_month)
        self._loaded: set[str] = set()
        self._partitions: dict[str, list[str]] = {}
        self._load_partitions()

    def _load_partitions(self) -> None:
        path = self.dir / "partitions.json"
        if path.exists():
            self._partitions = json.loads(path.read_text(encoding="utf-8"))

    def sample_date(self, tables: list[str]) -> str:
        """首页示例用所有来源表共有的最新分区，不把历史样例误当成昨天。"""
        dates = [set(self._partitions.get(table.split(".")[-1], [])) for table in tables]
        common = set.intersection(*dates) if dates else set()
        common = {value for value in common if len(value) == 8 and value.isdigit()}
        if not common:
            return ""
        value = max(common)
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"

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
        """把 `project.schema.table` / `schema.table` 压成裸表名，并加载对应的样例表。

        匹配位置从 `_mask_literals` 后的文本上取、替换回原 SQL 上做——直接对原 SQL
        匹配的话，`WHERE remark = 'from haven'` 会把字面量里的 `from haven` 当成表去
        加载（报一个和真正问题无关的 `样例数据里没有 haven`）。掩码是等长的，位置可直接用。

        CTE 名也不能加载：`WITH daily AS (...) SELECT x FROM daily` 里的 `daily` 是
        临时名字，按表去加载会报 `样例数据里没有 daily`。**护栏现在已经直接拒 CTE**
        （见 `guard.check_sql`），所以正常路径走不到这里；留着是因为 fixture 是"拿任意
        SQL 本地端到端跑"的通道，遇到存量脚本时应该报"样例数据里没有那张真表"，
        而不是一个和真问题无关的 CTE 名错误。
        """
        masked = _mask_literals(sql)
        cte_names = {m.group(1).strip("`").lower() for m in _CTE_NAME.finditer(masked)}

        pieces: list[str] = []
        cursor = 0
        for match in _TABLE_REF.finditer(masked):
            keyword, raw = match.group(1), match.group(2).strip("`")
            # **每段都去反引号**：`\`sitindw\`.\`dwd_x\`` 这种写法在 MaxCompute 里合法，
            # 只 strip 整串的话切出来的是 `` `dwd_x ``（前面挂着半个反引号），
            # 样例数据里当然没有这张"表"——fixture 模式整条跑不通，而报错指向的是
            # 一个不存在的表名，跟模板写错毫无关系。
            bare = raw.split(".")[-1].strip("`")
            if bare.lower() in cte_names:
                continue
            self._ensure_loaded(bare)
            pieces.append(sql[cursor:match.start()])
            pieces.append(f"{keyword} {bare}")
            cursor = match.end()
        if not pieces:
            return sql
        pieces.append(sql[cursor:])
        return "".join(pieces)

    def execute(
        self,
        sql: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        deadline: float = 0.0,
    ) -> pd.DataFrame:
        # fixture 在内存 SQLite 上跑，毫秒级返回——没有"飞行中"可言。参数留着
        # 只是为了和 odps 那条路对齐，调用方不必分数据源写两套。
        with self._lock:
            return pd.read_sql_query(
                _maxcompute_division(self._rewrite(sql)), self._conn
            )

    def partition_exists(
        self,
        table: str,
        partition_key: str,
        value: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        # fixture 查的是内存里的一个集合，没有"飞行中"可言——参数只为对齐接口。
        # 同样**每段都去反引号**：表名可能是模型写的（`` `proj`.`tbl` ``）。
        bare = table.split(".")[-1].strip("`")
        declared = self._partitions.get(bare)
        if declared is None:
            # 没有声明就按"数据都在"处理，避免 fixture 模式处处报未产出
            return True
        return value in declared

    def list_partitions(
        self,
        table: str,
        partition_key: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        deadline: float = 0.0,
    ) -> list[str] | None:
        """声明过的表返回完整分区清单；没声明的返回 None（= 没有元数据）。

        不能把「没声明」返回成空列表：那会让区间检查把一张有数据的表当成空表，
        fixture 模式下大量测试和本地开发场景会直接失败。
        """
        bare = table.split(".")[-1].strip("`")
        declared = self._partitions.get(bare)
        if declared is None:
            return None
        return sorted({str(value) for value in declared})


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
        # 分区清单缓存：归因一轮会为重叠窗口反复取同一张表的元数据，
        # 每次都翻页会白花 RPC。TTL 很短（见 `_PARTITION_CACHE_SECONDS`），
        # 只在同一轮取数内复用，不会把「刚产出的分区」长期挡在外面。
        self._partition_cache: dict[tuple[str, str], tuple[float, tuple[str, ...]]] = {}
        self._partition_cache_lock = threading.Lock()

    def _table(self, name: str):
        with self._tables_lock:
            if name not in self._tables:
                self._tables[name] = self._client.get_table(name)
            return self._tables[name]

    # 轮询间隔。1 秒就是 pyodps 自己 `wait_for_success` 的默认值——查得更密只是
    # 多打几次状态接口，并不会让查询更快完成。
    _POLL_SECONDS = 1.0

    def execute(
        self,
        sql: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        deadline: float = 0.0,
    ) -> pd.DataFrame:
        """提交并等待查询。**超时或被取消，都掐掉 MC 侧实例。**

        为什么要掐：MaxCompute 按扫描量计费，客户端放弃了查询它照样跑、照样计费；
        而一个挂住的查询还会一直占着工作线程。

        **等待是轮询的，不是 `wait_for_success(timeout=…)` 阻塞到底**：那种写法在
        返回之前没有任何机会看一眼"用户是不是已经走了"，于是一个关掉页面的查询会
        一直跑到超时（默认 900 秒）才停——那 15 分钟里它照常计费、照常占着线程，
        而归因那一轮最多会这样开 12 个窗口。
        """
        settings = get_settings()
        cancelled = is_cancelled or (lambda: False)
        if cancelled():
            raise QueryCancelled("这一轮已经取消，查询没有提交")
        # **MC 侧超时跟着这一轮的剩余预算走。** 循环的 `max_seconds`（默认 300）
        # 只在两次 think **之间**检查，而这里一次查询能阻塞到
        # `odps_query_timeout_seconds`（默认 900）——不压的话，"预算是建议、
        # 不是约束"。取两者较小值；预算已经用完就直接不提交（省一次扫描量）。
        timeout = float(settings.odps_query_timeout_seconds)
        if deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("这一轮的墙钟预算已经用完，查询没有提交")
            timeout = max(1.0, min(timeout, remaining))
        hints: dict[str, str] = {}
        if settings.odps_max_scan_bytes > 0:
            # 执行前的成本硬门控：预估扫描量超阈值时 MC 直接拒绝执行。
            # 配置按字节保存（便于和其它阈值统一），但 MC 的
            # `odps.sql.metering.value.max` 单位是 **GB**；直接写字节数会把
            # 50GB 变成约 537 亿 GB，门控等于没有。
            gib = 1024 ** 3
            max_scan_gb = max(1, (settings.odps_max_scan_bytes + gib - 1) // gib)
            hints["odps.sql.metering.value.max"] = str(max_scan_gb)
        instance = self._client.execute_sql(sql, hints=hints or None)
        finish_by = time.monotonic() + timeout
        try:
            while not instance.is_terminated():
                if cancelled():
                    raise QueryCancelled("这一轮已经取消（用户离开或换了问题），不再等这次查询")
                if time.monotonic() > finish_by:
                    raise TimeoutError(f"查询超过 {timeout:.0f} 秒仍未完成")
                time.sleep(self._POLL_SECONDS)
            if not instance.is_successful():
                raise RuntimeError(f"MaxCompute 查询没有成功（状态 {instance.status}）")
        except BaseException:
            # 取消 / 超时 / 任何异常：都把 MC 侧的实例停掉，别让它继续跑着烧钱。
            # 捕 `BaseException` 是故意的——Ctrl-C 也走这条路，客户端都撒手了，
            # 服务端不该还在按扫描量计费。
            try:
                instance.stop()
                logger.warning("已请求停止 MC 实例 sql_len=%s", len(sql))
            except Exception as stop_error:  # noqa: BLE001
                logger.warning("停止 MC 实例也失败了（查询可能还在跑）：%s", stop_error)
            raise
        if cancelled():  # 结果下载同样可能很慢，别为一个已经没人要的结果继续拉
            raise QueryCancelled("这一轮已经取消，结果不再下载")
        with instance.open_reader() as reader:
            return reader.to_pandas()

    def partition_exists(
        self,
        table: str,
        partition_key: str,
        value: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """分区是否已产出。

        **只有"确实不存在"才返回 False。** 以前这里是 `except Exception: return False`，
        于是 AK 缺 list-partition 权限、网络抖动、表名写错，用户看到的都是同一句
        "分区还没有数据，请稍后再试"——他会一直等一个永远不会来的数据，
        而真实原因只在服务端日志里。
        """
        spec = f"{partition_key}={value}"
        cancelled = is_cancelled or (lambda: False)
        last: Exception | None = None
        for attempt in range(2):  # 网络抖动重试一次
            # 取消检查放在**每次网络往返之前**：一次时间跨度解析最多调到这里 4 次，
            # 一次重试就是 8 次往返——用户关掉页面之后不该还替他把这些走完。
            if cancelled():
                raise QueryCancelled("这一轮已经取消，不再查分区产出")
            try:
                return bool(self._table(table).exist_partition(spec))
            except Exception as e:  # noqa: BLE001
                last = e
                if attempt == 0:
                    logger.info("分区检查失败，重试一次 table=%s value=%s err=%s", table, value, e)
        message = str(last)
        if _is_partition_missing(message):
            logger.info("分区不存在 table=%s value=%s", table, value)
            return False
        # **原始驱动详情只进日志**：这句话会进 SSE、会话历史和飞书群，而驱动的
        # 异常常带内网 endpoint 与凭证片段。用户需要的是「查不出来 + 该查什么权限」。
        logger.warning("分区检查失败 table=%s value=%s err=%s", table, value, message)
        raise PartitionCheckUnavailable(
            f"查不出分区状态（{table} {spec}）：{public_error_text(message)}。"
            f"这不是「没有数据」，更像是权限或网络问题——"
            f"检查 AK 是否有该表的 list-partition 权限、以及网络是否可达"
        ) from last

    #: 分区清单缓存时长。归因一轮有几秒到几十秒，重叠窗口会反复问同一张表；
    #: 30 秒足够复用，又不至于让「刚刚产出的分区」长期不可见（不可见只会让末端
    #: 回退并明确告知，不会静默查错）。
    _PARTITION_CACHE_SECONDS = 30.0

    def list_partitions(
        self,
        table: str,
        partition_key: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        deadline: float = 0.0,
    ) -> list[str]:
        """分页枚举一张表的分区值，供区间完整性检查使用。

        **只读元数据，不扫事实表。** pyodps 的 `iterate_partitions` 自带 marker
        翻页；它的 `PartitionSpecCondition` 只把**前缀等式**下推，日期不等式仍要
        取回页面后本地判定——所以这里不做「按区间过滤」的假设，直接取全表清单。
        取消与截止时间在**每页/每个分区之间**检查，用户离开后不会继续翻。
        """
        key = (table.replace("`", "").strip().lower(), partition_key)
        now = time.monotonic()
        with self._partition_cache_lock:
            cached = self._partition_cache.get(key)
            if cached is not None and now - cached[0] < self._PARTITION_CACHE_SECONDS:
                return list(cached[1])

        cancelled = is_cancelled or (lambda: False)
        finish_by = float(deadline or 0.0)

        def check() -> None:
            if cancelled():
                raise QueryCancelled("这一轮已经取消，不再枚举分区")
            if finish_by and time.monotonic() >= finish_by:
                raise TimeoutError("分区元数据枚举超出了本轮预算")

        last: Exception | None = None
        for attempt in range(2):  # 元数据抖动重试一次，和 partition_exists 一致
            check()
            try:
                values: list[str] = []
                for partition in self._table(table).partitions.iterate_partitions():
                    check()
                    spec = getattr(partition, "partition_spec", None)
                    if spec is None:
                        continue
                    value = str(dict(spec.items()).get(partition_key, "") or "")
                    if value:
                        values.append(value)
                result = sorted(set(values))
                with self._partition_cache_lock:
                    self._partition_cache[key] = (time.monotonic(), tuple(result))
                return result
            except (QueryCancelled, TimeoutError):
                raise
            except Exception as e:  # noqa: BLE001
                last = e
                if attempt == 0:
                    logger.info(
                        "分区枚举失败，重试一次 table=%s key=%s err=%s",
                        table, partition_key, str(e)[:200],
                    )
        logger.warning(
            "分区枚举失败 table=%s key=%s err=%s", table, partition_key, str(last)
        )
        raise PartitionCheckUnavailable(
            f"查不出分区列表（{table}）：{public_error_text(last)}。"
            f"这不是「没有数据」，更像是权限或网络问题——"
            f"检查 AK 是否有该表的 list-partition 权限、以及网络是否可达"
        ) from last


# "这个分区不存在"的报错特征（各版本 pyodps / MC 的措辞不完全一样，多收几个）。
# 命中才当"未产出"，其他一律当成"查不出来"往上抛——方向是**宁可报错也不谎报**。
#
# 分两层，因为**不能只看错误码**：`ODPS-0130071` 是 MaxCompute 的 "Semantic analysis
# exception" **大类**，同一码下至少含 `expression not in GROUP BY`、
# `full scan on partitioned table is disallowed`、`type is not enabled`、
# `Invalid column reference`、`column mismatch on insert`，以及 `partition not found`。
# 只有最后一个是"分区不存在"——整码命中就 `return False` 的话，任何语义错误都会被报成
# "分区还没有数据，请稍后再试"，用户会一直等一个永远不会来的数。
# （来源：阿里云 MaxCompute SQL 错误码页 <https://help.aliyun.com/en/maxcompute/sql-errors>）
#
# _ALONE_MARKERS: 出现即足以断定"不存在"。
_ALONE_MARKERS = (
    "not exist",
    "does not exist",
    "nosuchpartition",
    "objectnotexists",
    "tablenotfound",
    "odps-0420095",  # partition not found
)
# _PAIRED_MARKERS: (错误码, 关键词) 二元组——**两个都要命中**才算"不存在"。
# 命中码就先按码走：该码下没有这个关键词，一律当"查不出来"（即使它同时含
# `does not exist`，那也可能是 `column ... does not exist` 这种语义错误，不是分区）。
_PAIRED_MARKERS = (
    ("ODPS-0130071", "partition not found"),
)


def _is_partition_missing(message: str) -> bool:
    """把一段错误文本判成"分区确实不存在"。整体大小写不敏感。

    判据顺序是"先看大类码、再看单独充分特征"，不能反过来：`ODPS-0130071` 里那条
    `Invalid column reference` 之类的语义错误若走 _ALONE_MARKERS，会被
    `does not exist`（如 `column xxx does not exist`）误判成"分区不存在"。
    """
    lowered = message.lower()
    for code, keyword in _PAIRED_MARKERS:
        if code.lower() in lowered:
            return keyword in lowered
    return any(marker in lowered for marker in _ALONE_MARKERS)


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
