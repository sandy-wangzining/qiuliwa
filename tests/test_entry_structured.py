"""入口默认生产线：CLI / 飞书 / 旧 `/api/ask` 走受限参数编译，`QIULIWA_LEGACY_SQL` 回退。

R-P0-01 的核心风险是**两条 SQL 生产线**并存：网页编译受限参数，其余入口把原话交给
模型写 SQL。模型在旧路径上自行加 `platform='ios'` 或额外 `GROUP BY`，查询照样
`ok=True`、照样交付一个另一个问题的数（复现：890.55 vs 全量 2617.86）。

这里钉住三件事：
1. 三条入口默认传 `structured=True`，网页 `/api/query` 不受开关影响；
2. `legacy_sql=True` 时三条入口回退到模型写 SQL（旧路径代码保留）；
3. 编译路径上的已声明筛选/聚合筛选照常执行，**未声明**的筛选 fail-closed。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from datetime import date
from types import SimpleNamespace

import pytest

from src import agent, cli, lark, pipeline, web
from src.config import Settings
from src.conversation import Conversation
from src.kb import KnowledgeBase
from tests.test_llm_first import CountingFixture, EntryStub, _data

TODAY = date(2026, 9, 26)
QUESTION = "2026-09-25 支付金额合计"


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------


def test_legacy_sql_默认关闭(monkeypatch):
    monkeypatch.delenv("QIULIWA_LEGACY_SQL", raising=False)
    assert Settings(_env_file=None).legacy_sql is False


@pytest.mark.parametrize("value", ["1", "true", "True", "TRUE"])
def test_legacy_sql_真值解析(monkeypatch, value):
    monkeypatch.setenv("QIULIWA_LEGACY_SQL", value)
    assert Settings(_env_file=None).legacy_sql is True


@pytest.mark.parametrize("value", ["0", "false", "False"])
def test_legacy_sql_假值解析(monkeypatch, value):
    monkeypatch.setenv("QIULIWA_LEGACY_SQL", value)
    assert Settings(_env_file=None).legacy_sql is False


# ---------------------------------------------------------------------------
# 入口把 structured 传下去了
# ---------------------------------------------------------------------------


def _cli_settings(legacy: bool) -> SimpleNamespace:
    return SimpleNamespace(legacy_sql=legacy, datasource="fixture")


def _spy_cli(monkeypatch, legacy: bool) -> list[dict]:
    calls: list[dict] = []

    def fake_ask(question, **kwargs):
        calls.append({"question": question, **kwargs})
        return SimpleNamespace(ok=True, message="ok", raw=None)

    monkeypatch.setattr(cli, "load_settings", lambda: _cli_settings(legacy))
    monkeypatch.setattr(cli, "build_datasource", lambda: object())
    monkeypatch.setattr(cli, "KnowledgeBase", lambda: object())
    monkeypatch.setattr(cli.agent, "ask", fake_ask)
    monkeypatch.setattr(cli.notify, "flush", lambda: None)
    return calls


@pytest.mark.parametrize(("legacy", "expected"), [(False, True), (True, False)])
def test_cli_一次性模式按开关传_structured(monkeypatch, legacy, expected):
    calls = _spy_cli(monkeypatch, legacy)
    assert cli.main([QUESTION, "--yes"]) == 0
    assert calls and calls[0]["structured"] is expected


@pytest.mark.parametrize(("legacy", "expected"), [(False, True), (True, False)])
def test_cli_交互模式按开关传_structured(monkeypatch, legacy, expected):
    calls = _spy_cli(monkeypatch, legacy)
    questions = iter([QUESTION, "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(questions))
    assert cli.main([]) == 0
    assert calls and calls[0]["structured"] is expected


def _spy_lark(monkeypatch, legacy: bool) -> list[dict]:
    calls: list[dict] = []

    class FakeStore:
        def lock_for(self, conversation_id):
            return contextlib.nullcontext()

        def get_or_create(self, conversation_id, owner_id=""):
            return Conversation()

        def save(self, conversation):
            return None

    class FakeResult:
        ok = True
        message = "通话收入：42"
        card = None
        result = None
        sql = "SELECT 1"
        html_path = None

    def fake_run(question, **kwargs):
        calls.append({"question": question, **kwargs})
        return FakeResult()

    monkeypatch.setattr(lark, "get_settings", lambda: SimpleNamespace(legacy_sql=legacy))
    monkeypatch.setattr(lark, "_resources", lambda: (object(), object()))
    monkeypatch.setattr(lark, "_history_store", lambda: FakeStore())
    monkeypatch.setattr(lark, "send_card", lambda chat_id, card: "om_1")
    monkeypatch.setattr(lark, "update_card", lambda card_id, card: True)
    monkeypatch.setattr(lark, "answer_card", lambda result, img_key="": {})
    monkeypatch.setattr(lark, "_chart_png", lambda result: None)
    monkeypatch.setattr(lark.notify, "flush", lambda: None)
    monkeypatch.setattr(lark.pipeline, "run", fake_run)
    return calls


@pytest.mark.parametrize(("legacy", "expected"), [(False, True), (True, False)])
def test_飞书入口按开关传_structured(monkeypatch, legacy, expected):
    calls = _spy_lark(monkeypatch, legacy)
    lark.handle_question(QUESTION, "chat-structured")
    assert calls and calls[0]["structured"] is expected


@pytest.mark.parametrize(("legacy", "expected"), [(False, True), (True, False)])
def test_旧_api_ask_按开关传_structured(monkeypatch, legacy, expected):
    seen: dict = {}

    def fake_start(req, request, *, conversation_id, owner_id="local", structured=False):
        seen["structured"] = structured
        return object()

    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(legacy_sql=legacy))
    monkeypatch.setattr(web, "_start_ask", fake_start)
    monkeypatch.setattr(web, "_ask_slots", threading.Semaphore(8))
    monkeypatch.setattr(web, "_owner_slots", {})
    asyncio.run(web.ask(web.AskRequest(question=QUESTION), object(), owner_id="local"))
    assert seen["structured"] is expected


def test_旧_api_ask_兼容没有开关字段的测试替身(monkeypatch):
    """测试替身是 `SimpleNamespace`，没有 `legacy_sql`：按默认（编译路径）处理。"""
    seen: dict = {}

    def fake_start(req, request, *, conversation_id, owner_id="local", structured=False):
        seen["structured"] = structured
        return object()

    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(datasource="fixture"))
    monkeypatch.setattr(web, "_start_ask", fake_start)
    monkeypatch.setattr(web, "_ask_slots", threading.Semaphore(8))
    monkeypatch.setattr(web, "_owner_slots", {})
    asyncio.run(web.ask(web.AskRequest(question=QUESTION), object(), owner_id="local"))
    assert seen["structured"] is True


@pytest.mark.parametrize("legacy", [False, True])
def test_网页_query_不受开关影响(monkeypatch, legacy):
    seen: dict = {}

    def fake_start(req, request, *, conversation_id, owner_id="local", structured=False):
        seen["structured"] = structured
        return object()

    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(legacy_sql=legacy))
    monkeypatch.setattr(web, "_start_ask", fake_start)
    monkeypatch.setattr(web, "_ask_slots", threading.Semaphore(8))
    monkeypatch.setattr(web, "_owner_slots", {})
    asyncio.run(web.query(web.AskRequest(question=QUESTION), object(), owner_id="local"))
    assert seen["structured"] is True


# ---------------------------------------------------------------------------
# 编译路径的回归：已声明筛选照常执行、未声明筛选 fail-closed
# ---------------------------------------------------------------------------


def _ask(monkeypatch, question: str, answers: dict, plans: dict, tmp_path):
    stub = EntryStub(answers, plans=plans)
    monkeypatch.setattr(agent, "build_llm", lambda: stub)
    source = CountingFixture()
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        datasource=source,
        today=TODAY,
        output_dir=tmp_path,
        structured=True,
    )
    return result, stub, source


def test_默认编译路径执行已声明的聚合筛选(monkeypatch, tmp_path):
    """「支付金额大于1」→ HAVING sum(amount) > 1，返回全量 2617.86。"""
    question = "2026-09-25 支付金额大于1的金额合计"
    answers = {
        question: {
            **_data("payment_amount", "2026-09-25", [], status="explicit", fragment="2026-09-25"),
            "filters": ["金额大于1"],
        }
    }
    result, stub, source = _ask(
        monkeypatch, question, answers, {question: {"having": [{"op": ">", "value": 1}]}}, tmp_path,
    )

    assert result.ok, result.message
    assert "HAVING sum(amount) > 1" in result.raw.sql, result.raw.sql
    assert source.execute_calls == 1
    assert result.raw.result.rows == [[pytest.approx(2617.86)]]
    assert stub.sql_calls == 0, "编译路径不该让模型写 SQL"


def test_未声明筛选被编译路径拒绝且不执行(monkeypatch, tmp_path):
    """模型自行加 `platform='ios'`：原话没有这个筛选，必须 fail-closed。"""
    answers = {
        QUESTION: _data("payment_amount", "2026-09-25", [], status="explicit", fragment="2026-09-25")
    }
    plans = {QUESTION: {"filters": [{"column": "platform", "op": "=", "value": "ios"}]}}
    result, _stub, source = _ask(monkeypatch, QUESTION, answers, plans, tmp_path)

    assert not result.ok
    assert result.raw is None or result.raw.result is None
    assert "未声明" in result.message, result.message
    assert source.execute_calls == 0, "未声明的筛选不能落到业务 SQL"


def test_回退开关下旧路径仍可执行(monkeypatch, tmp_path):
    """`QIULIWA_LEGACY_SQL=1` 恢复模型写 SQL——旧路径保留，不删代码。"""

    class LegacyStub:
        def complete(self, system, user, *, model, max_tokens=2000):
            if "解析器" in system:
                return json.dumps(
                    {
                        "metric": "payment_amount",
                        "entity": None,
                        "time": {"expr": "2026-09-25"},
                        "dimensions": [],
                        "filters": [],
                    },
                    ensure_ascii=False,
                )
            if "数据分析师" in system:
                return "一句话解读。"
            if "可视化专家" in system:
                return "{}"
            return (
                "```sql\nSELECT sum(amount) AS payment_amount "
                "FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925' AND platform = 'ios'\n```"
            )

    source = CountingFixture()
    result = pipeline.run(
        QUESTION,
        llm=LegacyStub(),
        kb=KnowledgeBase(),
        datasource=source,
        today=TODAY,
        output_dir=tmp_path,
        structured=False,
    )

    assert result.ok
    assert "AND platform = 'ios'" in result.sql
    assert source.execute_calls == 1
    assert result.result.rows == [[pytest.approx(890.55)]]


def test_函数默认值不随入口切换而改变():
    """`pipeline.run` / `agent.ask` 的默认值保持 False，内部调用方与既有测试不被改变。"""
    import inspect

    assert inspect.signature(pipeline.run).parameters["structured"].default is False
    assert inspect.signature(agent.ask).parameters["structured"].default is False
