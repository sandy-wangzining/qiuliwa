"""查询审计：谁在什么时候问了什么、查到没有、花了多少。

为什么要落库而不是看日志：日志是滚动的（重启就没了、也没法按人按天查），而"上周那笔
数是谁查的"只有落库答得上来。审计还是上集群的硬前提，**而且不能补录**——今天不记，
今天这一批就永远没有。

这里钉四件事：①一问一行，快路径 / 循环 / 飞书三条路都记；②字段对得上（来源、终止
原因、轮数、工具次数、错误分桶、耗时）；③写失败**绝不影响取数**（审计是旁路）；
④不会无限长（按行数剪枝）。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from src.audit import AuditLog


@pytest.fixture
def log(tmp_path: Path) -> AuditLog:
    return AuditLog(tmp_path / "audit.db", keep=5)


def test_commit_failure_does_not_leave_audit_transaction_open(log):
    log._conn.execute("PRAGMA foreign_keys=ON")
    log._conn.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    log._conn.execute(
        "CREATE TABLE child (parent_id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)"
    )
    log._conn.execute(
        "CREATE TRIGGER fail_commit AFTER INSERT ON audit BEGIN INSERT INTO child VALUES (99); END"
    )
    log.record(question="提交失败")
    assert not log._conn.in_transaction
    assert log.count() == 0
    log._conn.execute("DROP TRIGGER fail_commit")
    log.record(question="恢复后")
    assert log.count() == 1


def test_audit_initialization_failure_does_not_escape(monkeypatch, caplog):
    from src import audit

    def fail():
        raise OSError("磁盘不可写")

    monkeypatch.setattr(audit, "default_log", fail)
    audit.record_turn(question="昨天的通话收入", result_metrics={}, ok=True)
    assert "审计" in caplog.text and "磁盘不可写" in caplog.text


def test_一问一行且字段对得上(log: AuditLog):
    log.record(
        question="昨天各渠道的投放花费",
        source="127.0.0.1",
        conversation_id="c1",
        ok=True,
        termination="final_answer",
        rounds=2,
        tool_calls=3,
        tool_errors={"timeout@query_metric": 1},
        elapsed_ms=1234,
    )
    rows = log.recent(10)
    assert len(rows) == 1
    row = rows[0]
    assert row["question"] == "昨天各渠道的投放花费"
    assert row["source"] == "127.0.0.1"
    assert row["conversation_id"] == "c1"
    assert row["ok"] == 1
    assert row["termination"] == "final_answer"
    assert (row["rounds"], row["tool_calls"], row["elapsed_ms"]) == (2, 3, 1234)
    assert json.loads(row["tool_errors"]) == {"timeout@query_metric": 1}


def test_失败的轮次也要记(log: AuditLog):
    """失败比成功更值得留痕：用户会回来问"上次怎么没成"，而日志早滚没了。"""
    log.record(question="查不到的问题", ok=False, termination="tool_failed")
    assert log.recent(1)[0]["ok"] == 0


def test_写失败绝不影响取数(tmp_path: Path, caplog):
    """审计是**旁路**：磁盘满、库被锁都只该留一条告警，不能让取数跟着挂。"""
    import logging

    log = AuditLog(tmp_path / "audit.db")
    caplog.set_level(logging.WARNING, logger="src.audit")
    log._conn.close()  # 造一个"写不进去"的状态
    log.record(question="随便问问", ok=True)  # 不抛就算通过
    assert "审计落库失败" in caplog.text, "静默吞异常也不行，要留一条告警"


def test_只留最近若干行(log: AuditLog):
    for i in range(12):
        log.record(question=f"第{i}问", ok=True)
    rows = log.recent(20)
    assert len(rows) == 5, "没剪枝：审计表会无限长"
    assert next(r["question"] for r in rows) == "第11问", "留下的应该是最新的那几行"


def test_并发写不会互相踩(tmp_path: Path):
    """网页那条路在工作线程里写。同一连接多线程写要串行，否则 sqlite 会抛。"""
    log = AuditLog(tmp_path / "audit.db")

    def worker(n: int) -> None:
        for i in range(5):
            log.record(question=f"{n}-{i}", ok=True)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert log.count() == 20


def test_不存_sql_与结果数据(log: AuditLog):
    """审计表只回答"谁查了什么"，不存 SQL 与结果——那是 history 的活，两处副本只会
    互相打架，还扩大泄露面。这条按**表结构**钉住（加了列就会红）。"""
    columns = {r[1] for r in log._conn.execute("PRAGMA table_info(audit)")}
    assert columns == {
        "id",
        "at",
        "source",
        "conversation_id",
        "question",
        "ok",
        "termination",
        "rounds",
        "tool_calls",
        "tool_errors",
        "elapsed_ms",
    }


def test_同一轮只记一次(tmp_path: Path, monkeypatch):
    """走完整 `agent.ask` 的路径：一问**恰好一行**（记重了审计就成了噪音）。"""
    from src import agent
    from src.audit import AuditLog as _Log
    from src.datasource import FixtureDataSource
    from src.kb import KnowledgeBase
    from tests.test_pipeline import TODAY, StubLLM  # 复用现成的桩

    log = _Log(tmp_path / "audit.db")
    monkeypatch.setattr("src.audit.default_log", lambda: log)

    # 用桩自带的默认 SQL / 意图（`dwd_social_call_di` 才有 `status` 列，
    # 样例库是按卡片的真实字段建的）
    llm = StubLLM()
    result = agent.ask(
        "查一下 sitin 昨天的通话收入",
        llm=llm,
        kb=KnowledgeBase(),
        datasource=FixtureDataSource(),
        today=TODAY,
        source="10.1.2.3",
    )
    assert result.ok, result.message
    assert log.count() == 1, "一轮问答在审计里应该恰好一行"
    assert log.recent(1)[0]["source"] == "10.1.2.3"
