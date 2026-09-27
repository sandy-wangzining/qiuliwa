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
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.stopped = False
        self.timeout: object = "没传"

    def wait_for_success(self, timeout=None):
        self.timeout = timeout
        if self.fail:
            raise RuntimeError("TimeoutError: instance is still running")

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


def test_执行时把超时和成本门控传下去(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "odps_query_timeout_seconds", 42)
    monkeypatch.setattr(settings, "odps_max_scan_bytes", 50 * 1024**3)
    instance = _FakeInstance()
    ds, fake = _ds_with_instance(instance)

    df = ds.execute("SELECT 1")

    assert instance.timeout == 42, "超时必须真的传给 wait_for_success"
    assert fake.hints == {"odps.sql.metering.value.max": str(50 * 1024**3)}
    assert len(df) == 1


def test_没配成本门控时不传_hints(monkeypatch):
    monkeypatch.setattr(get_settings(), "odps_max_scan_bytes", 0)
    instance = _FakeInstance()
    ds, fake = _ds_with_instance(instance)

    ds.execute("SELECT 1")

    assert fake.hints is None, "0 = 不限，不该塞一个空的 hints 过去"


def test_超时要掐掉_mc_实例(monkeypatch):
    """客户端放手了，MC 照样跑、照样按扫描量计费——必须显式停掉。"""
    monkeypatch.setattr(get_settings(), "odps_query_timeout_seconds", 1)
    instance = _FakeInstance(fail=True)
    ds, _ = _ds_with_instance(instance)

    with pytest.raises(RuntimeError):
        ds.execute("SELECT 1")

    assert instance.stopped is True, "超时没停实例 = 继续烧钱"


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
