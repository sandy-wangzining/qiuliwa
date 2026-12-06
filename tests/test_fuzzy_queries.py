"""口语取数实测复现的问题：追问保留筛选、多对象查字典、模糊维度不乱猜。"""

from __future__ import annotations

import json
from datetime import date

import pytest

from src import agent, generate, pipeline
from src.conversation import Conversation, Turn
from src.datasource import FixtureDataSource
from src.entity import filter_fragments, resolve_entity
from src.guard import check_sql
from src.history import SqliteConversationStore
from src.kb import KnowledgeBase, KnowledgeBaseError
from src.models import EntitySlot, Intent, TimeSlot
from src.parse import parse_followup, parse_intent
from src.partition import resolve_time, to_partition_literals
from src.retrieve import build_context, resolve_dimensions

TODAY = date(2026, 9, 26)


class ParseReply:
    def __init__(self, payload):
        self.payload = payload
        self.prompts = []

    def complete(self, system, user, **kwargs):
        self.prompts.append(user)
        return json.dumps(self.payload, ensure_ascii=False)


@pytest.fixture(scope="module")
def kb():
    return KnowledgeBase()


def test_followup_keeps_extra_filters_and_dimensions_when_unchanged(kb):
    previous = Intent(
        metric="payment_amount", entity=EntitySlot(type="app", value="haven"),
        time=TimeSlot(expr="昨天"), dimensions=["产品"], filters=["新用户"],
    )
    llm = ParseReply({"is_followup": True, "time": {"expr": "近7天"}, "filters": None})
    intent, followup = parse_followup("近7天呢", previous, llm, "stub", kb.cards, today=TODAY)
    assert followup and intent.filters == ["新用户"]
    assert intent.dimensions == ["产品"]
    assert intent.time.expr == "近7天"
    assert intent.entity.value == "haven"
    assert '"filters": ["新用户"]' in llm.prompts[0]

    card = kb.match_metric("payment_amount")
    prompt = generate.build_prompt(
        "近7天呢", build_context(card, ["app_name"], kb), intent,
        "pt >= '20260919' AND pt <= '20260925'", {"app_name": "haven"}, 10000,
    )
    assert "本轮额外筛选，必须完整落实】新用户" in prompt


@pytest.mark.parametrize("question", ["把新老用户都算上", "所有用户一起看", "不分系统了"])
def test_removing_user_or_platform_filter_preserves_product(kb, question):
    previous = Intent(
        metric="payment_amount", entity=EntitySlot(type="app", value="haven"),
        time=TimeSlot(expr="近7天"), filters=["新用户"],
    )
    llm = ParseReply({"is_followup": True, "entity": None, "filters": []})
    intent, _ = parse_followup(question, previous, llm, "stub", kb.cards)
    assert intent.filters == []
    assert intent.entity.value == "haven"
    assert intent.time.expr == "近7天"


def test_total_amount_followup_keeps_previous_entity(kb):
    """「总额」是金额口径，不是「全平台」；不能因此丢掉上一轮的产品实体。"""
    previous = Intent(
        metric="payment_amount", entity=EntitySlot(type="app", value="haven"),
        time=TimeSlot(expr="昨天"),
    )
    llm = ParseReply({"is_followup": True, "entity": None, "time": {"expr": "昨天"}})
    intent, _ = parse_followup("那总额呢", previous, llm, "stub", kb.cards)
    assert intent.entity.value == "haven"


def test_仅清分组不丢实体也不丢无关筛选(kb):
    """「那不分产品了」说的是不要分组，不是不要 haven 这个实体。

    以前「不分」在 `_NO_ENTITY_MARKERS` 里，模型把 entity 留空时会被当成"用户不要
    实体"——用户从「haven 各产品」退到「haven 合计」，拿到的却是全平台合计。
    """
    previous = Intent(
        metric="payment_amount", entity=EntitySlot(type="app", value="haven"),
        time=TimeSlot(expr="近7天"), dimensions=["产品"], filters=["新用户"],
    )
    llm = ParseReply(
        {
            "is_followup": True,
            "metric": "payment_amount",
            "entity": None,
            "time": {"expr": ""},
            "dimensions": [],
            "filters": None,
        }
    )
    intent, followup = parse_followup("那不分产品了", previous, llm, "stub", kb.cards)

    assert followup
    assert intent.entity is not None and intent.entity.value == "haven"
    assert intent.dimensions == []
    assert intent.filters == ["新用户"], "无关筛选要继续继承"
    assert intent.time.expr == "近7天"


def test_明确全平台时才清掉上一轮实体(kb):
    previous = Intent(
        metric="payment_amount", entity=EntitySlot(type="app", value="haven"),
        time=TimeSlot(expr="近7天"), dimensions=["产品"],
    )
    for question in ("那全平台呢", "所有产品合起来呢", "全部应用一起看"):
        llm = ParseReply(
            {"is_followup": True, "entity": None, "dimensions": [], "time": {"expr": ""}}
        )
        intent, _ = parse_followup(question, previous, llm, "stub", kb.cards)
        assert intent.entity is None, question


@pytest.mark.parametrize("question", ["合起来呢", "这两个产品合起来呢"])
def test_combining_groups_keeps_selected_products(kb, question):
    previous = Intent(
        metric="payment_amount", entity=EntitySlot(type="app", value=["haven", "sitin"]),
        time=TimeSlot(expr="昨天"), dimensions=["产品"],
    )
    llm = ParseReply({"is_followup": True, "entity": None, "dimensions": []})
    intent, followup = parse_followup(question, previous, llm, "stub", kb.cards)
    assert followup and intent.entity.value == ["haven", "sitin"]
    assert intent.dimensions == [] and intent.time.expr == "昨天"


def test_combining_all_products_clears_selected_products(kb):
    previous = Intent(
        metric="payment_amount", entity=EntitySlot(type="app", value=["haven", "sitin"]),
        time=TimeSlot(expr="昨天"), dimensions=["产品"],
    )
    llm = ParseReply({"is_followup": True, "entity": None, "dimensions": []})
    intent, _ = parse_followup("所有产品合起来呢", previous, llm, "stub", kb.cards)
    assert intent.entity is None and intent.dimensions == []


def test_new_topic_does_not_inherit_filters_or_entity(kb):
    previous = Intent(
        metric="ug_spend", entity=EntitySlot(type="channel", value="Facebook"),
        time=TimeSlot(expr="近7天"), filters=["某个账户"],
    )
    llm = ParseReply({"is_followup": False, "metric": "payment_amount", "time": {"expr": "昨天"}})
    intent, followup = parse_followup("换成昨天的充值总额", previous, llm, "stub", kb.cards)
    assert not followup and intent.filters == [] and intent.entity is None


def test_首问和追问共用同一套相对时间归一化规则():
    """口语相对时间先由模型归一成代码支持的写法，两个解析 prompt 必须一致。

    首问 prompt 以前只说"原样抄"，于是「最近一个月」原封不动落到
    `resolve_time`，用户看到"没看懂时间"。现在两处 prompt 都引用同一份
    `_TIME_GUIDANCE`，模型把等价说法归一成「近1个月」「近2个月」这类代码认识的表达式。
    """
    from src.parse import FOLLOWUP_SYSTEM, SYSTEM

    for prompt in (SYSTEM, FOLLOWUP_SYSTEM):
        assert "近N个月" in prompt
        assert "最近一个月" in prompt and "近1个月" in prompt
        assert "往前数俩月" in prompt and "近2个月" in prompt
        assert "最近半年" in prompt and "近6个月" in prompt
        assert "具体日期和写明起止的区间" in prompt and "保留原话" in prompt


def test_parser_receives_actual_date_and_preserves_all_named_entities(kb):
    llm = ParseReply({
        "metric": "payment_amount", "entity": {"type": "app", "value": ["HAVEN", "sitin"]},
        "time": {"expr": "九月二十五号"},
    })
    intent = parse_intent("九月二十五号haven和sitin的流水", llm, "stub", kb.cards, today=TODAY)
    assert "2026-09-26" in llm.prompts[0]
    assert intent.time.expr == "九月二十五号"
    assert resolve_entity(intent.entity, kb) == {"app_name": ["haven", "sitin"]}


def test_every_named_entity_must_exist_in_dictionary(kb):
    with pytest.raises(KnowledgeBaseError):
        resolve_entity(EntitySlot(type="app", value=["haven", "fake_app_123"]), kb)


def test_multiple_entities_remain_a_required_sql_filter(kb):
    fragments = filter_fragments({"app_name": ["haven", "sitin"]})
    sql = (
        "SELECT app_name, sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
        "WHERE pt='20260925' AND app_name IN ('haven','sitin') GROUP BY app_name"
    )
    kwargs = {
        "required_filters": fragments, "partition_range": ("20260925", "20260925"),
        "required_measure": "sum(amount) AS payment_amount",
    }
    assert check_sql(sql, kb.allowed_table_names(), **kwargs).ok
    assert not check_sql(
        sql.replace("app_name IN ('haven','sitin')", "app_name = 'haven'"),
        kb.allowed_table_names(), **kwargs,
    ).ok
    assert filter_fragments({"channel": ["Facebook", "Google"]}) == [
        "lower(channel) IN ('facebook', 'google')"
    ]
    assert filter_fragments({"app_name": ["a'b", "sitin"]}) == ["app_name IN ('a''b', 'sitin')"]


@pytest.mark.parametrize(
    "dimension, column", [("系统", "platform"), ("手机系统", "platform"), ("新老客", "is_new_user")],
)
def test_colloquial_dimensions_only_resolve_to_declared_columns(kb, dimension, column):
    card = kb.match_metric("payment_amount")
    assert resolve_dimensions(card, [dimension], kb).columns == [column]
    with pytest.raises(KnowledgeBaseError):
        resolve_dimensions(kb.match_metric("call_revenue"), [dimension], kb)


def test_ambiguous_dimension_asks_user_to_choose(kb):
    with pytest.raises(KnowledgeBaseError, match="多个含义") as error:
        resolve_dimensions(kb.match_metric("payment_amount"), ["支付"], kb)
    assert "pay_method" in str(error.value) and "channel" in str(error.value)


@pytest.mark.parametrize("question", ["按天给我看看", "把新老用户都算上", "不分系统了", "合起来呢"])
def test_elliptical_data_followups_keep_the_existing_context(question):
    conversation = Conversation()
    conversation.add(Turn(
        question="昨天的支付金额", metric="payment_amount", intent=Intent(metric="payment_amount"),
    ))
    assert not agent._needs_loop(question, conversation)
    assert agent._needs_loop("能按什么拆", conversation)


@pytest.mark.parametrize(
    "text, start, end",
    [
        ("九月二十五号", "20260925", "20260925"),
        ("二〇二六年九月二十五号", "20260925", "20260925"),
        ("九月二十号到二十五号", "20260920", "20260925"),
        ("近一周", "20260919", "20260925"),
        ("过去两星期", "20260912", "20260925"),
        ("上个礼拜", "20260914", "20260920"),
    ],
)
def test_colloquial_dates_are_resolved_by_code(text, start, end):
    assert to_partition_literals(resolve_time(text, today=TODAY)) == (start, end)


def test_追问没改时间时继承上一轮已归一化的表达式(kb):
    """上一轮是「近1个月」，这一句只换分组——代码继承的必须是归一化后的表达式。"""
    previous = Intent(
        metric="payment_amount", time=TimeSlot(expr="近1个月"), dimensions=["产品"],
    )
    llm = ParseReply({"is_followup": True, "dimensions": None, "filters": None})
    intent, followup = parse_followup("那按渠道拆呢", previous, llm, "stub", kb.cards, today=TODAY)
    assert followup and intent.time.expr == "近1个月"


def test_截图原句按归一化后的滚动月窗口查产品收入(kb, tmp_path):
    """「最近一个月各app的收入情况」：模型归一化 → 结构化编译 → fixture 真执行。

    「各app」是产品维度，「收入」命中 payment_amount 的别名。分区必须是
    20260826 ~ 20260925（基准日 2026-09-26 的滚动月窗口），结果按 app_name 分组。
    """
    from tests.test_ossie import SemanticStub

    source = FixtureDataSource()
    result = pipeline.run(
        "最近一个月各app的收入情况",
        structured=True,
        llm=SemanticStub({
            "metric": "payment_amount",
            "time": {"expr": "近1个月"},
            "dimensions": ["各app"],
        }),
        kb=kb,
        datasource=source,
        today=TODAY,
        output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert result.intent.dimensions == ["各app"]
    # 样例数据从 20260912 起，请求的滚动月窗口被裁到历史起点并说明；
    # 独立对账仍按请求窗口算——样例里没有更早的分区，两者结果必须一致。
    assert "pt >= '20260912'" in result.sql and "pt <= '20260925'" in result.sql
    assert "早于" in result.partition_note and "历史起点" in result.partition_note
    assert "GROUP BY app_name" in result.sql
    expected = source.execute(
        "SELECT app_name, sum(amount) AS payment_amount FROM dwd_trade_payment_di "
        "WHERE pt >= '20260826' AND pt <= '20260925' GROUP BY app_name"
    )
    assert {str(row[0]): float(row[1]) for row in result.result.rows} == {
        str(row[0]): float(row[1]) for row in expected.itertuples(index=False, name=None)
    }


def test_unsupported_dimension_keeps_metric_for_next_followup(kb, tmp_path):
    conversation = Conversation()
    result = pipeline.run(
        "昨天支付金额按月球分", llm=ParseReply({
            "metric": "payment_amount", "time": {"expr": "昨天"}, "dimensions": ["月球"],
        }), kb=kb, datasource=FixtureDataSource(), conversation=conversation,
        today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok
    assert result.card.metric == "payment_amount"
    assert conversation.last_intent().metric == "payment_amount"


def test_multitable_filter_is_rejected_instead_of_silently_ignored(kb, tmp_path):
    llm = ParseReply({
        "metric": "refund_rate", "time": {"expr": "昨天"}, "filters": ["新用户"],
    })
    result = pipeline.run(
        "昨天新用户退款率", llm=llm, kb=kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and not result.sql
    assert "额外筛选" in result.message and len(llm.prompts) == 1


def test_saved_conversation_keeps_filters_and_multiple_entities(tmp_path):
    store = SqliteConversationStore(tmp_path / "history.db")
    conversation = Conversation()
    conversation.add(Turn(
        question="昨天haven和sitin新用户的支付金额", metric="payment_amount",
        intent=Intent(
            metric="payment_amount", entity=EntitySlot(type="app", value=["haven", "sitin"]),
            time=TimeSlot(expr="昨天"), filters=["新用户"],
        ),
    ))
    store.save(conversation)
    restored = store.load(conversation.id).last_intent()
    assert restored.filters == ["新用户"] and restored.entity.value == ["haven", "sitin"]
