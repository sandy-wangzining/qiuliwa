"""三处质量修复的回归测试（都是实测踩到的，不是假想）。

1. **思考模型把 token 预算全花在 reasoning 上** → 正文为空、finish_reason=length，
   上层只看到"模型没写出结论"。归因报告整轮报废（实测 deepseek-v4-pro + 4000 预算）。
2. **知识库模式的额外筛选没有护栏**：`intent.filters` 只拼进提示词，模型漏写就静默
   少条件（问"新用户"拿到全量），而 SQL 语法正确、数字看着正常。
3. **空结果的两种说法**：零行说"查不到数据"，一行 NULL 却显示"（空）"。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src import interpret, llm as llm_mod
from src.kb import KnowledgeBase
from src.tools.query_metric import _unapplied_extra_filters


def _spec(card, *, filters: list[str], sql_entity: dict | None = None):
    return SimpleNamespace(
        card=card,
        intent=SimpleNamespace(filters=filters),
        partition_key="pt",
        entity_filters=sql_entity or {},
    )


@pytest.fixture(scope="module")
def card():
    return KnowledgeBase().match_metric("payment_amount")


def test_筛选没落到_sql_时拦下(card):
    """模型漏写"新用户"→ SQL 只有分区和度量，必须拦住重试。"""
    sql = (
        "select sum(amount) AS payment_amount from sitindw.dwd_trade_payment_di "
        "where pt = '20261116' LIMIT 10000"
    )
    assert _unapplied_extra_filters(sql, _spec(card, filters=["新用户"])) == ["新用户"]


def test_筛选写进_where_时放过(card):
    sql = (
        "select sum(amount) AS payment_amount from sitindw.dwd_trade_payment_di "
        "where pt = '20261116' and is_new_user = 1 LIMIT 10000"
    )
    assert _unapplied_extra_filters(sql, _spec(card, filters=["新用户"])) == []


def test_筛选写进度量时也放过(card):
    """把条件做进度量（`sum(if(is_new_user = 1, amount, 0))`）同样是落实。

    只盯 WHERE 会把这种写法误判成漏写，然后白白重试三次——所以判据看整条 SQL。
    """
    sql = (
        "select sum(if(is_new_user = 1, amount, 0)) AS payment_amount "
        "from sitindw.dwd_trade_payment_di where pt = '20261116' LIMIT 10000"
    )
    assert _unapplied_extra_filters(sql, _spec(card, filters=["新用户"])) == []


def test_没有额外筛选时不检查(card):
    sql = "select sum(amount) from sitindw.dwd_trade_payment_di where pt = '20261116'"
    assert _unapplied_extra_filters(sql, _spec(card, filters=[])) == []


def test_实体过滤的列不算筛选落实(card):
    """SQL 里出现的 `app_name` 来自实体过滤，不能当成"筛选已经加过了"。"""
    sql = (
        "select sum(amount) AS payment_amount from sitindw.dwd_trade_payment_di "
        "where pt = '20261116' and app_name = 'haven' LIMIT 10000"
    )
    spec = _spec(card, filters=["平台为ios"], sql_entity={"app_name": "haven"})
    assert _unapplied_extra_filters(sql, spec) == ["平台为ios"]


def test_单行_null_说没有数据而不是空():
    """零行与"一行 NULL"必须说同一件事：没有数据，且不是 0。"""
    result = SimpleNamespace(
        row_count=1, columns=["payment_amount"], rows=[(None,)],
    )
    message = interpret.build_headline(result, "支付金额", "payment_amount")
    assert "没有数据" in message
    assert "不是 0" in message
    assert "（空）" not in message


def test_零行仍然说查不到数据():
    result = SimpleNamespace(row_count=0, columns=["payment_amount"], rows=[])
    assert "查不到数据" in interpret.build_headline(result, "支付金额", "payment_amount")


def test_思考吃满预算时放大重试一次(monkeypatch):
    """正文空 + finish_reason=length → 用两倍预算重试一次，拿到正文。"""
    client = llm_mod.OpenAICompatibleClient.__new__(llm_mod.OpenAICompatibleClient)
    client._no_required_tool_choice = False
    budgets: list[int] = []

    class Flaky:
        def create(self, **kwargs):
            budgets.append(kwargs.get("max_tokens"))
            if len(budgets) == 1:
                message = SimpleNamespace(content="", tool_calls=None)
                return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="length")])
            message = SimpleNamespace(content="报告正文", tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])

    client._client = SimpleNamespace(chat=SimpleNamespace(completions=Flaky()))
    reply = client.complete_with_tools(
        "sys", [{"role": "user", "content": "写报告"}], [], model="m", max_tokens=4000
    )
    assert budgets == [4000, 8000]
    assert reply.text == "报告正文"
    assert reply.finish_reason == "stop"
