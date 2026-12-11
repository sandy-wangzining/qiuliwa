"""执行层：odps 那条路里**不需要网络就能测**的部分。

为什么值得单独测：整个 pytest 都跑在 fixture 数据源上，**odps 的代码路径一条测试都没有**。
而那段代码里有三件事直接关系到钱和排障：
  - 超时要真的传给 `wait_for_success`，超时后要**掐掉 MC 侧实例**（客户端放手了它照样跑、照样按扫描量计费）
  - 成本门控的 hints 有没有真的传下去（0 = 不限，不该塞一个空 hint）
  - **"分区查不出来"和"分区不存在"必须分开**：以前任何异常都当"没数据"，
    用户会一直等一个永远不会来的数，而真实原因（权限/网络）只在服务端日志里

这些用假 client / 假表就能验，不需要 AK，也不需要联网。
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from src import datasource
from src.config import get_settings
from src.partition import PartitionCheckUnavailable, PartitionNotReady


class _FakeReader:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def to_pandas(self) -> pd.DataFrame:
        return pd.DataFrame({"n": [1]})


class _FakeInstance:
    """假 MC 实例。

    `fail=True` 表示"**永远不结束**"——超时和取消这两条路都要靠它复现：
    客户端撒手之后，实例还在那边跑着按扫描量计费。

    等待是**轮询** `is_terminated()` 的（见 `OdpsDataSource.execute`），
    所以这里实现的是状态查询而不是 `wait_for_success`。
    """

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.stopped = False
        self.status = "Running" if fail else "Terminated"
        self.terminated_calls = 0

    def is_terminated(self) -> bool:
        self.terminated_calls += 1
        return not self.fail

    def is_successful(self) -> bool:
        return not self.fail

    def stop(self) -> None:
        self.stopped = True

    def open_reader(self) -> _FakeReader:
        return _FakeReader()


class _FakeClient:
    def __init__(self, instance: _FakeInstance) -> None:
        self.instance = instance
        self.hints: object = "没传"
        self.sql = ""

    def execute_sql(self, sql, hints=None):
        self.sql, self.hints = sql, hints
        return self.instance


def _ds_with_instance(instance: _FakeInstance) -> tuple[object, _FakeClient]:
    """绕开 `__init__`（它要 AK/SK），直接塞一个假 client。"""
    ds = datasource.OdpsDataSource.__new__(datasource.OdpsDataSource)
    fake = _FakeClient(instance)
    ds._client = fake
    ds._tables = {}
    ds._tables_lock = threading.Lock()
    return ds, fake


def test_执行时把成本门控传下去(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "odps_query_timeout_seconds", 42)
    monkeypatch.setattr(settings, "odps_max_scan_bytes", 50 * 1024**3)
    instance = _FakeInstance()
    ds, fake = _ds_with_instance(instance)

    df = ds.execute("SELECT 1")

    # MC 的该 hint 单位是 GB；50GiB 必须写成 "50"，不能写字节数。
    assert fake.hints == {"odps.sql.metering.value.max": "50"}
    assert len(df) == 1
    assert instance.stopped is False, "正常结束的查询不该被停"


def test_没配成本门控时不传_hints(monkeypatch):
    monkeypatch.setattr(get_settings(), "odps_max_scan_bytes", 0)
    instance = _FakeInstance()
    ds, fake = _ds_with_instance(instance)

    ds.execute("SELECT 1")

    assert fake.hints is None, "0 = 不限，不该塞一个空的 hints 过去"


def test_超时要掐掉_mc_实例(monkeypatch):
    """客户端放手了，MC 照样跑、照样按扫描量计费——必须显式停掉。"""
    monkeypatch.setattr(get_settings(), "odps_query_timeout_seconds", 1)
    monkeypatch.setattr(datasource.OdpsDataSource, "_POLL_SECONDS", 0.01)
    instance = _FakeInstance(fail=True)
    ds, _ = _ds_with_instance(instance)

    with pytest.raises(TimeoutError):
        ds.execute("SELECT 1")

    assert instance.stopped is True, "超时没停实例 = 继续烧钱"


def test_取消会掐掉_mc_实例(monkeypatch):
    """用户关页面之后，**飞行中**的查询必须被停掉。

    这是取消最容易漏的一段：等待查询返回的地方原来是一把阻塞到底的
    `wait_for_success(timeout=900)`，在它返回之前没有任何机会看一眼
    "人是不是已经走了"——那 15 分钟里实例照常计费、线程照常被占着。
    现在等待是轮询的，每一轮都问一次。
    """
    monkeypatch.setattr(get_settings(), "odps_query_timeout_seconds", 300)
    monkeypatch.setattr(datasource.OdpsDataSource, "_POLL_SECONDS", 0.01)
    instance = _FakeInstance(fail=True)  # 一直不结束，只能靠取消打断
    ds, _ = _ds_with_instance(instance)
    calls = {"n": 0}

    def cancelled() -> bool:
        calls["n"] += 1
        return calls["n"] > 1  # 第一次先不取消，让轮询真的转一轮

    with pytest.raises(datasource.QueryCancelled):
        ds.execute("SELECT 1", is_cancelled=cancelled)

    assert instance.stopped is True, "取消没停实例 = 继续烧钱"
    assert calls["n"] >= 2, "要在等待期间反复问，而不是只在开头查一次"


def test_取消不会变成一次重试(monkeypatch):
    """取消是 fatal，不是"执行报错"。

    当成普通异常的话，上层会带着**同一份参数**再提交一次查询——刚停掉的实例白停，
    扫描量再计一次，正好是"取消"想避免的事。
    """
    monkeypatch.setattr(get_settings(), "odps_query_timeout_seconds", 300)
    monkeypatch.setattr(datasource.OdpsDataSource, "_POLL_SECONDS", 0.01)
    instance = _FakeInstance(fail=True)
    ds, fake = _ds_with_instance(instance)

    with pytest.raises(datasource.QueryCancelled):
        ds.execute("SELECT 1", is_cancelled=lambda: True)

    assert fake.sql == "", "取消发生在提交前时，不应该创建计费实例"
    assert instance.stopped is False


class _FakeTable:
    def __init__(self, behaviour: object) -> None:
        self.behaviour = behaviour
        self.calls = 0

    def exist_partition(self, spec: str) -> object:
        self.calls += 1
        if isinstance(self.behaviour, Exception):
            raise self.behaviour
        return self.behaviour


def _ds_with_table(behaviour: object) -> tuple[object, _FakeTable]:
    ds = datasource.OdpsDataSource.__new__(datasource.OdpsDataSource)
    table = _FakeTable(behaviour)
    ds._tables = {"dwd_x": table}
    ds._tables_lock = threading.Lock()
    return ds, table


def test_分区存在就是_true():
    ds, _ = _ds_with_table(True)
    assert ds.partition_exists("dwd_x", "pt", "20260925") is True


def test_分区确实不存在才是_false():
    ds, table = _ds_with_table(False)
    assert ds.partition_exists("dwd_x", "pt", "20260925") is False
    assert table.calls == 1, "正常返回不该重试"


@pytest.mark.parametrize(
    "message",
    [
        "ODPS-0420095: Partition not found",
        "Table does not exist",
        "ObjectNotExists",
    ],
)
def test_报错说找不到分区时按未产出处理(message):
    """各版本 pyodps / MC 的措辞不一样，命中特征才当"未产出"。"""
    ds, table = _ds_with_table(RuntimeError(message))
    assert ds.partition_exists("dwd_x", "pt", "20260925") is False
    assert table.calls == 2, "网络抖动要重试一次"


def test_权限或网络问题要抛出来而不是谎报没数据():
    """以前任何异常都返回 False → 用户看到"分区还没有数据，请稍后再试"，
    然后一直等一个永远不会来的数，而真实原因只有服务端日志知道。"""
    ds, table = _ds_with_table(RuntimeError("AccessDenied: no permission to list partitions"))

    # 要抛**专门**的类型：和「分区未产出」分成两种，上层才能给两句不同的话
    # （那个等一等就有，这个等多久都没有，得去看权限/表名/网络）
    with pytest.raises(PartitionCheckUnavailable) as excinfo:
        ds.partition_exists("dwd_x", "pt", "20260925")

    assert not isinstance(excinfo.value, PartitionNotReady), "别混成「未产出」那一类"
    message = str(excinfo.value)
    assert "查不出分区状态" in message
    assert "list-partition" in message, "要指出该查什么权限"
    assert table.calls == 2, "先重试一次再放弃"


def test_fixture_数据源的分区声明照旧():
    """fixture 那条路（测试和本地开发都走它）不能被上面的改动影响。"""
    ds = datasource.FixtureDataSource()
    # 没有声明过的表按"数据都在"处理；声明过的按声明判
    assert ds.partition_exists("不存在的表", "pt", "20260925") is True


# ---------------------------------------------------------------------------
# A2 fixture 的除法语义要对齐 MaxCompute（int/int 不是截断除法）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SELECT 3/5 AS v", 0.6),
        ("SELECT 7/2 AS v", 3.5),
        ("SELECT CAST(3 AS INT)/CAST(5 AS INT) AS v", 0.6),
        ("SELECT 3.0/5 AS v", 0.6),
        # 运算优先级/结合性不能被改写破坏
        ("SELECT 1 + 3/5 AS v", 1.6),
        ("SELECT 3/5*2 AS v", 1.2),
        ("SELECT (1+2)/(1+3) AS v", 0.75),
    ],
)
def test_fixture_普通除法按_maxcompute_语义(sql, expected):
    ds = datasource.FixtureDataSource()
    value = ds.execute(sql).iloc[0, 0]
    assert value == pytest.approx(expected)


def test_fixture_除法改写不碰字符串字面量和注释():
    ds = datasource.FixtureDataSource()
    assert ds.execute("SELECT 'a/b' AS v").iloc[0, 0] == "a/b"
    assert ds.execute("SELECT 6/3 AS v -- 1/0 是注释").iloc[0, 0] == 2.0
    assert ds.execute("SELECT 6 /* 1/0 */ / 3 AS v").iloc[0, 0] == 2.0


def test_fixture_除法改写不碰双引号文本和反引号表头():
    """双引号字符串与反引号别名里的斜杠不是运算符。

    以前整条 SQL 只遮单引号和注释：`SELECT "a/b"` 被改成 `a * 1.0 /b`，
    ``SELECT 5/2 AS `rate/day` `` 的结果表头也被改成 `rate * 1.0 /day`——
    文本和表头都被静默改了，而数字看起来仍然正常。
    """
    ds = datasource.FixtureDataSource()
    quoted = ds.execute('SELECT "a/b" AS value')
    assert list(quoted.columns) == ["value"]
    assert quoted.iloc[0, 0] == "a/b"

    aliased = ds.execute("SELECT 5/2 AS `rate/day`")
    assert list(aliased.columns) == ["rate/day"], "反引号别名不能被改写"
    assert aliased.iloc[0, 0] == pytest.approx(2.5), "真正的除法仍按 MaxCompute 语义"


def test_fixture_分母为_0_仍是_null_而不是异常():
    ds = datasource.FixtureDataSource()
    assert ds.execute("SELECT 1/0 AS v").iloc[0, 0] is None


def test_fixture_真实样例表上的_int_int_比率不再是_0():
    """内置示例卡恰好显式乘过 1.0，所以这个差异一直没暴露；
    模型直接写 `sum(...)/count(1)` 时，本地验收曾经得到 0。"""
    ds = datasource.FixtureDataSource()
    rate = ds.execute(
        "SELECT sum(if(status='PAID',1,0))/count(1) AS rate "
        "FROM dwd_social_call_di WHERE pt = '20260925'"
    ).iloc[0, 0]
    assert rate == pytest.approx(0.5392670157, rel=1e-6)


@pytest.mark.parametrize(
    "message",
    [
        # 同一大类码下的**其它**语义错误，都不能当"分区不存在"，否则用户
        # 会一直等一个永远不会来的数
        "ODPS-0130071: Semantic analysis exception - expression not in GROUP BY key",
        "ODPS-0130071: Semantic analysis exception - full scan on partitioned table is disallowed",
        # 关键反例：这条含 `does not exist`，但它是列名语义错误、不是分区不存在。
        # 判据必须先看大类码、再看单独特征，否则会被 `does not exist` 误判。
        "ODPS-0130071: Semantic analysis exception - column 'pt' does not exist",
    ],
)
def test_odps_0130071_其它语义错误要抛出来而不是谎报没数据(message):
    """`ODPS-0130071` 是 MaxCompute 的 "Semantic analysis exception" 大类，
    同一码下只有 `partition not found` 才是"分区不存在"。整码命中就 return False，
    会把列名错、聚合违规全报成"分区还没有数据，请稍后再试"。"""
    ds, table = _ds_with_table(RuntimeError(message))

    with pytest.raises(PartitionCheckUnavailable):
        ds.partition_exists("dwd_x", "pt", "20260925")

    assert table.calls == 2, "先重试一次再放弃"


def test_odps_0130071_带_partition_not_found_才算未产出():
    """码 + 关键词**同时**命中才算"确实不存在"。"""
    ds, table = _ds_with_table(
        RuntimeError(
            "ODPS-0130071: Semantic analysis exception - partition not found: pt=20260925"
        )
    )

    assert ds.partition_exists("dwd_x", "pt", "20260925") is False
    assert table.calls == 2, "网络抖动要重试一次"


# ---------------------------------------------------------------------------
# fixture 的 _rewrite：本地端到端验证 CTE 护栏的唯一通道，必须是字面量/CTE 感知的
# ---------------------------------------------------------------------------


def _fixture_with_recorder(monkeypatch):
    """造一个 fixture 数据源，把 `_ensure_loaded` 换成记录器（避免真去读 CSV）。"""
    ds = datasource.FixtureDataSource()
    loaded: list[str] = []
    monkeypatch.setattr(ds, "_ensure_loaded", loaded.append)
    return ds, loaded


def test_rewrite_不改写字面量里的_from_join(monkeypatch):
    """`WHERE remark = 'from haven'` 里的 `from haven` 不是表——朴素正则会把
    它当表去加载，报一个和真正问题无关的 `样例数据里没有 haven`。"""
    ds, loaded = _fixture_with_recorder(monkeypatch)

    out = ds._rewrite(
        "SELECT x FROM sitindw.dwd_x WHERE remark = 'from haven' AND tag = 'join dwd_y'"
    )

    assert loaded == ["dwd_x"], f"字面量被当成表加载了：{loaded}"
    assert "FROM dwd_x" in out, "真表名仍要压成裸名"
    assert "'from haven'" in out and "'join dwd_y'" in out, "字面量必须原样保留"


def test_rewrite_不把_cte_名当表加载(monkeypatch):
    """`WITH daily AS (...) ... FROM daily` 里的 daily 是临时名字，不是表。"""
    ds, loaded = _fixture_with_recorder(monkeypatch)

    out = ds._rewrite("WITH daily AS (SELECT a FROM sitindw.dwd_x) SELECT a FROM daily")

    assert loaded == ["dwd_x"], f"CTE 名被当成表加载了：{loaded}"
    assert out == "WITH daily AS (SELECT a FROM dwd_x) SELECT a FROM daily"


def test_rewrite_正常表名压成裸名(monkeypatch):
    """回归：正常的 `FROM project.table` / `JOIN project.table` 仍要压成裸名并加载。"""
    ds, loaded = _fixture_with_recorder(monkeypatch)

    out = ds._rewrite("SELECT x FROM sitindw.dwd_x JOIN sitindw.dws_y ON 1=1")

    assert "FROM dwd_x" in out and "JOIN dws_y" in out
    assert loaded == ["dwd_x", "dws_y"]


def test_取消会打断分区检查(monkeypatch):
    """分区检查同样要认取消。

    一次时间跨度解析最多调到这里 4 次（回退一次、区间端点各一次），而每次内部
    还会重试一次 = 8 次网络往返。用户关掉页面之后，不该还替他把这些走完——
    归因那一轮更是每查一个切片就再来一遍。
    """
    ds, _ = _ds_with_instance(_FakeInstance())

    def _should_not_be_called(name: str):
        raise AssertionError("取消检查应该排在网络请求**之前**，不该走到这里")

    monkeypatch.setattr(ds, "_table", _should_not_be_called)

    with pytest.raises(datasource.QueryCancelled):
        ds.partition_exists("t", "pt", "20260925", is_cancelled=lambda: True)


def test_没取消时分区检查照常走(monkeypatch):
    """反向：加了取消检查不能把正常路径也挡掉。"""
    ds, _ = _ds_with_instance(_FakeInstance())
    fake = type("T", (), {"exist_partition": lambda self, spec: True})
    monkeypatch.setattr(ds, "_table", lambda name: fake())

    assert ds.partition_exists("t", "pt", "20260925", is_cancelled=lambda: False) is True


def test_实例结束但没成功要报错(monkeypatch):
    """`is_terminated()` 为真 **≠ 成功**——MC 侧的失败也是终态。

    不查 `is_successful()` 的话，会拿着一个失败实例去 `open_reader()`，
    报出来的错和真正的原因（SQL 语义错、资源不足、被限流）差着十万八千里——
    而错误信息是要回灌给模型当修复线索的。
    """
    monkeypatch.setattr(datasource.OdpsDataSource, "_POLL_SECONDS", 0.01)

    class _TerminatedButFailed(_FakeInstance):
        status = "Terminated"

        def is_terminated(self) -> bool:
            return True

        def is_successful(self) -> bool:
            return False

    ds, _ = _ds_with_instance(_TerminatedButFailed())

    with pytest.raises(RuntimeError, match="没有成功"):
        ds.execute("SELECT 1")


def test_下载前的取消会被拦住(monkeypatch):
    """查询跑完了、结果还没下载时人走了，也不该继续拉——大结果集的下载同样要时间。

    这条路径和轮询循环里的取消是两个检查点，只测一个会漏掉另一个。
    """
    monkeypatch.setattr(datasource.OdpsDataSource, "_POLL_SECONDS", 0.01)
    # 提交前还没取消；假实例随后直接结束，第二个检查点应在下载之前。
    ds, _ = _ds_with_instance(_FakeInstance())
    calls = {"n": 0}

    def cancelled() -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    with pytest.raises(datasource.QueryCancelled, match="不再下载"):
        ds.execute("SELECT 1", is_cancelled=cancelled)

    assert calls["n"] == 2, "除了提交前检查，还必须检查下载前的取消"


def test_mc_超时跟着这一轮的剩余预算走(monkeypatch):
    """循环的 `max_seconds`（默认 300）只在两次 think **之间**检查，而一次 MC 查询
    能阻塞到 `odps_query_timeout_seconds`（默认 900）——把 deadline 传下去压住它，
    预算才从「建议」变成「真约束」。
    """
    monkeypatch.setattr(get_settings(), "odps_query_timeout_seconds", 900)
    monkeypatch.setattr(datasource.OdpsDataSource, "_POLL_SECONDS", 0.01)
    ds, _ = _ds_with_instance(_FakeInstance(fail=True))   # 一直不结束

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        ds.execute("SELECT 1", deadline=time.monotonic() + 0.4)
    elapsed = time.monotonic() - started

    assert elapsed < 10, f"没用上 deadline（等了 {elapsed:.1f} 秒，配置是 900）"


def test_预算用完就别提交查询(monkeypatch):
    """deadline 已经过去 → 连提交都别提交，省一次扫描量。"""
    ds, fake = _ds_with_instance(_FakeInstance())

    with pytest.raises(TimeoutError, match="没有提交"):
        ds.execute("SELECT 1", deadline=time.monotonic() - 1)

    assert fake.sql == "", "预算已用完，查询不该被提交到 MC"


def test_没有_deadline_时按配置超时(monkeypatch):
    """反向：不传 deadline（飞书那条直接调 pipeline 的路）时行为不变。"""
    monkeypatch.setattr(get_settings(), "odps_query_timeout_seconds", 42)
    monkeypatch.setattr(datasource.OdpsDataSource, "_POLL_SECONDS", 0.01)
    ds, _ = _ds_with_instance(_FakeInstance())

    assert len(ds.execute("SELECT 1")) == 1, "不传 deadline 时照常执行"


# ---------------------------------------------------------------------------
# A1 分区清单：一次分页枚举、去重、缓存与取消
# ---------------------------------------------------------------------------


class _FakePartitions:
    def __init__(self, values, error=None):
        self.values = list(values)
        self.error = error
        self.iterations = 0

    def iterate_partitions(self):
        self.iterations += 1
        if self.error is not None:
            raise self.error
        for value in self.values:
            # pyodps 的 PartitionSpec 支持 items()；这里用 dict 模拟同样的形状
            yield SimpleNamespace(partition_spec={"pt": value})


class _PartitionTable:
    def __init__(self, values, error=None):
        self.partitions = _FakePartitions(values, error=error)


def _ds_with_partition_table(values, error=None):
    ds = datasource.OdpsDataSource.__new__(datasource.OdpsDataSource)
    table = _PartitionTable(values, error=error)
    ds._tables = {"dwd_x": table}
    ds._tables_lock = threading.Lock()
    ds._partition_cache = {}
    ds._partition_cache_lock = threading.Lock()
    return ds, table


def test_分区清单一次枚举并去重排序():
    ds, table = _ds_with_partition_table(["20260912", "20260910", "20260912"])
    assert ds.list_partitions("dwd_x", "pt") == ["20260910", "20260912"]
    assert table.partitions.iterations == 1

    # 短 TTL 内重复调用复用元数据（归因的多个切片不必反复翻页）
    ds.list_partitions("dwd_x", "pt")
    assert table.partitions.iterations == 1


def test_分区清单失败按查不出来报且原文净化():
    ds, table = _ds_with_partition_table(
        [],
        error=RuntimeError(
            "AccessDenied endpoint=http://service.internal token=secret123"
        ),
    )
    with pytest.raises(PartitionCheckUnavailable) as excinfo:
        ds.list_partitions("dwd_x", "pt")

    assert table.partitions.iterations == 2, "元数据抖动重试一次"
    message = str(excinfo.value)
    assert "查不出分区列表" in message
    assert "service.internal" not in message and "secret123" not in message


def test_分区清单要认取消():
    ds, table = _ds_with_partition_table(["20260925"])
    with pytest.raises(datasource.QueryCancelled):
        ds.list_partitions("dwd_x", "pt", is_cancelled=lambda: True)
    assert table.partitions.iterations == 0, "取消要排在网络请求之前"
