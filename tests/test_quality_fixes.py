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

from src import interpret, llm as llm_mod, pipeline
from src.datasource import FixtureDataSource
from src.kb import KnowledgeBase
from src.tools.query_metric import _unapplied_extra_filters
from tests.test_pipeline import CALL_SQL, TODAY, StubLLM


def _spec(card, *, filters: list[str], sql_entity: dict | None = None):
    return SimpleNamespace(
        card=card,
        intent=SimpleNamespace(filters=filters),
        partition_key="pt",
        partition_clause="pt = '20261116'",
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


def test_按维度拆时漏筛照样拦下(card):
    """**曾经拦不住的那一类**：只要 SQL 带 GROUP BY，`app_name` 作为投影出现，
    就被当成"新增了一列"、判定为已落实。实测第一版就是这样，「按 app 拆 + 新用户」
    漏掉筛选会静默返回全量拆分。

    判据必须是"某个列被**加了条件**"，不是"某个列名出现了"。
    """
    sql = (
        "select app_name, sum(amount) AS payment_amount from sitindw.dwd_trade_payment_di "
        "where pt = '20261116' group by app_name LIMIT 10000"
    )
    assert _unapplied_extra_filters(sql, _spec(card, filters=["新用户"])) == ["新用户"]


def test_按筛选列本身分组不算落实(card):
    """`group by is_new_user` 是拆分，不是筛选——两行结果和"只看新用户"不是一回事。"""
    sql = (
        "select is_new_user, sum(amount) AS payment_amount from sitindw.dwd_trade_payment_di "
        "where pt = '20261116' group by is_new_user LIMIT 10000"
    )
    assert _unapplied_extra_filters(sql, _spec(card, filters=["平台为ios"])) == ["平台为ios"]


def test_按度量列过滤不算漏筛(card):
    """「金额大于 50 的部分」是拿度量列做条件，那是真加了筛选，不能因为
    `amount` 也出现在度量表达式里就判成没加（会白重试三轮）。"""
    sql = (
        "select sum(amount) AS payment_amount from sitindw.dwd_trade_payment_di "
        "where pt = '20261116' and amount > 50 LIMIT 10000"
    )
    assert _unapplied_extra_filters(sql, _spec(card, filters=["金额大于50"])) == []


def test_in_过滤也算落实(card):
    sql = (
        "select sum(amount) AS payment_amount from sitindw.dwd_trade_payment_di "
        "where pt = '20261116' and platform in ('ios', 'android') LIMIT 10000"
    )
    assert _unapplied_extra_filters(sql, _spec(card, filters=["平台为ios"])) == []


def test_实体过滤的列不算筛选落实(card):
    """SQL 里出现的 `app_name` 来自实体过滤，不能当成"筛选已经加过了"。"""
    sql = (
        "select sum(amount) AS payment_amount from sitindw.dwd_trade_payment_di "
        "where pt = '20261116' and app_name = 'haven' LIMIT 10000"
    )
    spec = _spec(card, filters=["平台为ios"], sql_entity={"app_name": "haven"})
    assert _unapplied_extra_filters(sql, spec) == ["平台为ios"]


@pytest.mark.parametrize("field", ["t.pt", "`t`.`pt`", "dwd_trade_payment_di.pt"])
def test_带限定符的分区不算额外筛选(card, field):
    sql = (
        "select sum(amount) AS payment_amount from sitindw.dwd_trade_payment_di t "
        f"where {field} = '20261116' LIMIT 10000"
    )
    assert _unapplied_extra_filters(sql, _spec(card, filters=["新用户"])) == ["新用户"]


@pytest.mark.parametrize("extra", ["", " AND t.order_type = 'VIDEO_CALL'"])
def test_按具体谓词区分固定口径与同列追加筛选(extra):
    card = KnowledgeBase().match_metric("call_revenue")
    sql = (
        "select sum(t.amount) AS call_revenue from sitindw.dwd_social_call_di t "
        "where t.pt = '20261116' AND (t.status IN ('PAID') "
        "AND t.order_type IN ('MOCK_VIDEO', 'VOICE_CALL', 'VIDEO_CALL'))" + extra
    )
    assert _unapplied_extra_filters(sql, _spec(card, filters=["仅视频通话"])) == (
        [] if extra else ["仅视频通话"]
    )


def test_带别名的漏筛在执行前拦下(tmp_path):
    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError("缺少新用户筛选时不能执行全量查询")

    datasource.execute = forbidden
    result = pipeline.run(
        "昨天新用户的支付金额", llm=StubLLM(
            sql="SELECT sum(t.amount) AS payment_amount FROM sitindw.dwd_trade_payment_di t "
                "WHERE t.pt='20260925'",
            intent={"metric": "payment_amount", "time": {"expr": "昨天"}, "filters": ["新用户"]},
        ), kb=KnowledgeBase(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and result.result is None
    assert "拦下：额外筛选没有落实到 SQL" in result.steps


def test_同列追加视频筛选能执行并返回正确金额(tmp_path):
    datasource = FixtureDataSource()
    sql = CALL_SQL + " AND order_type='VIDEO_CALL'"
    result = pipeline.run(
        "昨天通话收入，只看视频通话", llm=StubLLM(
            sql=sql,
            intent={"metric": "call_revenue", "time": {"expr": "昨天"}, "filters": ["仅视频通话"]},
        ), kb=KnowledgeBase(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert result.result.rows[0][0] == pytest.approx(datasource.execute(sql).iloc[0, 0])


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
    client._required_rejected_models = set()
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


def test_无工具路径也会在思考吃满预算时放大重试():
    """`complete()` 跑的是 **SQL 生成 / 出图 / 解读**，静默返回空串比报错更难查：
    上层只会看到"解析失败"或干脆没有解读。同一条坑必须一起兜住。
    """
    client = llm_mod.OpenAICompatibleClient.__new__(llm_mod.OpenAICompatibleClient)
    client._required_rejected_models = set()
    budgets: list[int] = []

    class Flaky:
        def create(self, **kwargs):
            budgets.append(kwargs.get("max_tokens"))
            if len(budgets) == 1:
                message = SimpleNamespace(content="", tool_calls=None)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=message, finish_reason="length")]
                )
            message = SimpleNamespace(content="select 1", tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])

    client._client = SimpleNamespace(chat=SimpleNamespace(completions=Flaky()))
    text = client.complete("sys", "生成 SQL", model="m", max_tokens=3000)
    assert budgets == [3000, 6000]
    assert text == "select 1"


def test_有正文的截断不乱重试():
    """正文写了一半被切（finish_reason=length 但 content 非空）不许重试：
    那可能是本来就该更长的问题，重试会把真实的超长掩盖成"再要一次就好"。"""
    client = llm_mod.OpenAICompatibleClient.__new__(llm_mod.OpenAICompatibleClient)
    client._required_rejected_models = set()
    calls: list[int] = []

    class Truncated:
        def create(self, **kwargs):
            calls.append(kwargs.get("max_tokens"))
            message = SimpleNamespace(content="select 1 fro", tool_calls=None)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=message, finish_reason="length")]
            )

    client._client = SimpleNamespace(chat=SimpleNamespace(completions=Truncated()))
    assert client.complete("sys", "q", model="m", max_tokens=3000) == "select 1 fro"
    assert calls == [3000]
