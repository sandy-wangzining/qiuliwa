"""多轮追问：槽位合并、话题切换、失败不继承。

为什么这件事值得单独测：多轮最容易出的错不是崩溃，是**静默地把上一轮的东西
带过来**——用户问"换成投放花费"，系统却还按通话表的维度分组；或者上一轮失败了，
这一轮把那个坏槽位继承下去。这类错误很难从结果上看出来。
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import pytest

from src import pipeline
from src.conversation import Conversation, ConversationStore, Turn
from src.datasource import FixtureDataSource
from src.kb import KnowledgeBase
from src.models import EntitySlot, Intent, TimeSlot

TODAY = date(2026, 9, 26)

# 分区区间必须和意图算出来的一致——护栏会核对，写 7 天而意图是"昨天"会被拦下。
# 这不是测试的负担，是护栏在保护生产：SQL 里写 20200101 会扫两年分区。
CALL_SQL = """
SELECT app_name, sum(amount) AS call_revenue
FROM sitindw.dwd_social_call_di
WHERE pt = '20260925' AND status = 'PAID' AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
GROUP BY app_name
ORDER BY call_revenue DESC
"""
CALL_RANGE_SQL = """
SELECT app_name, sum(amount) AS call_revenue
FROM sitindw.dwd_social_call_di
WHERE pt >= '20260919' AND pt <= '20260925'
  AND status = 'PAID'
  AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
GROUP BY app_name
ORDER BY call_revenue DESC
"""
SPEND_SQL = """
SELECT channel, sum(spend) AS ug_spend
FROM sitindw.dws_ug_level_stat_di
WHERE pt = '20260925' AND level = 'campaign'
GROUP BY channel
ORDER BY ug_spend DESC
"""
# 实体过滤（app_name = 'haven'）也写在 SQL 里：护栏会核对它真的出现了——
# 漏了的话用户问的是 haven 的数、拿到的是全平台的数，界面上看不出区别
PAYMENT_SQL = """
SELECT sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt >= '20260919' AND pt <= '20260925' AND app_name = 'haven'
"""
PAYMENT_CHANNEL_SQL = """
SELECT channel, sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt >= '20260919' AND pt <= '20260925' AND app_name = 'haven'
GROUP BY channel
ORDER BY payment_amount DESC
"""
PAYMENT_PRODUCT_SQL = """
SELECT app_name, sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt >= '20260919' AND pt <= '20260925' AND app_name = 'haven'
GROUP BY app_name
"""
PAYMENT_HAVEN_TOTAL_SQL = """
SELECT sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt >= '20260919' AND pt <= '20260925' AND app_name = 'haven'
"""
# 问「近 7 天」的桩必须给区间：给单天会被护栏按"区间写窄"拦下——
# 写窄不会多花钱，但数字会小 7 倍而界面看不出来，拦得对
SPEND_RANGE_SQL = """
SELECT channel, sum(spend) AS ug_spend
FROM sitindw.dws_ug_level_stat_di
WHERE pt >= '20260919' AND pt <= '20260925' AND level = 'campaign'
GROUP BY channel
ORDER BY ug_spend DESC
"""

CALL_INTENT = {
    "metric": "call_revenue",
    "entity": None,
    "time": {"expr": "近7天"},
    "dimensions": ["产品"],
}


class FollowupStubLLM:
    """parse_intent 和 parse_followup 各有一套响应队列，按调用次数往后取。"""

    def __init__(self, first_intent: dict | list[dict], followups: list[dict], sqls: list[str]):
        self.intents = first_intent if isinstance(first_intent, list) else [first_intent]
        self.followups = followups
        self.sqls = sqls
        self.intent_calls = 0
        self.followup_calls = 0
        self.sql_calls = 0
        self.prompts: list[str] = []

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        if "接着上一轮问" in system:
            item = self.followups[min(self.followup_calls, len(self.followups) - 1)]
            self.followup_calls += 1
            return json.dumps(item, ensure_ascii=False)
        if "解析器" in system:
            item = self.intents[min(self.intent_calls, len(self.intents) - 1)]
            self.intent_calls += 1
            return json.dumps(item, ensure_ascii=False)
        if "可视化专家" in system:
            rows = int(re.search(r"共 (\d+) 行", user).group(1))
            return json.dumps(
                {
                    "title": "t",
                    "xAxis": {"type": "category", "data": [str(i) for i in range(rows)]},
                    "yAxis": {"type": "value"},
                    "series": [{"type": "bar", "data": [1] * rows}],
                },
                ensure_ascii=False,
            )
        if "数据分析师" in system:
            return "结论。"
        sql = self.sqls[min(self.sql_calls, len(self.sqls) - 1)]
        self.sql_calls += 1
        return f"```sql\n{sql}\n```"


@pytest.fixture
def kb() -> KnowledgeBase:
    return KnowledgeBase()


@pytest.fixture
def ds() -> FixtureDataSource:
    return FixtureDataSource()


def _run(question, llm, kb, ds, out, conversation):
    return pipeline.run(
        question,
        llm=llm,
        kb=kb,
        datasource=ds,
        conversation=conversation,
        output_dir=out,
        today=TODAY,
    )


def test_followup_merges_previous_slots(kb, ds, tmp_path):
    """「近7天呢」单独看没有指标，接上上一轮才有意义。"""
    llm = FollowupStubLLM(
        first_intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["产品"],
        },
        followups=[dict(CALL_INTENT, is_followup=True)],
        sqls=[CALL_SQL, CALL_RANGE_SQL],
    )
    conversation = Conversation()

    first = _run("各产品的通话收入", llm, kb, ds, tmp_path, conversation)
    assert first.ok, first.message
    assert conversation.last_intent() is not None

    second = _run("近7天呢", llm, kb, ds, tmp_path, conversation)
    assert second.ok, second.message
    assert second.is_followup
    # 指标和维度从上一轮继承过来，时间用这一句的原话
    assert "GROUP BY app_name" in second.sql, "维度应从上一轮继承"
    assert "20260919" in second.sql and "20260925" in second.sql, "时间应换成近7天"


def test_new_topic_does_not_inherit(kb, ds, tmp_path):
    llm = FollowupStubLLM(
        first_intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["产品"],
        },
        followups=[
            {
                "is_followup": False,
                "metric": "ug_spend",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": ["渠道"],
            }
        ],
        sqls=[CALL_SQL, SPEND_SQL],
    )
    conversation = Conversation()
    _run("各产品的通话收入", llm, kb, ds, tmp_path, conversation)

    second = _run("昨天各渠道的投放花费", llm, kb, ds, tmp_path, conversation)
    assert second.ok, second.message
    assert not second.is_followup
    assert second.card is not None and second.card.metric == "ug_spend"
    assert "dws_ug_level_stat_di" in second.sql


def test_failed_turn_is_not_inherited(kb, ds, tmp_path):
    """上一轮没成，下一轮必须从零解析，不能把半截槽位继承下去。"""
    llm = FollowupStubLLM(
        first_intent=[
            {
                "metric": "付费率",  # 知识库里没有
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": [],
            },
            {
                "metric": "call_revenue",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": [],
            },
        ],
        followups=[dict(CALL_INTENT, is_followup=True)],
        sqls=[CALL_SQL],
    )
    conversation = Conversation()

    failed = _run("昨天的付费率", llm, kb, ds, tmp_path, conversation)
    assert not failed.ok
    assert conversation.last_intent() is None, "失败的轮次不该被继承"

    second = _run("昨天的通话收入", llm, kb, ds, tmp_path, conversation)
    assert second.ok, second.message
    assert llm.followup_calls == 0, "上一轮失败后应走全新解析，不该按追问处理"
    assert not second.is_followup


@pytest.mark.parametrize(
    "spoken,expected",
    [
        # 字段名、描述原文
        ("app_name", ["app_name"]),
        ("产品名称（由 dim_pub_app_df 按 userinfo.app_name 映射，无匹配为 unknown）", ["app_name"]),
        # **模型是个会说话的 LLM**：它把维度抄成人话壳子，实测见过这几种。
        # 思语那边专门写了一张「"按平台" → ["os"]」的识别表来对付同一件事。
        ("各平台", ["platform"]),
        ("按平台拆分", ["platform"]),
        ("按支付来源拆", ["pay_source"]),
        ("新老用户（is_new_user）", ["is_new_user"]),
        ("平台", ["platform"]),
        ("支付渠道", ["channel"]),
        # 列名只有**一段**时，用户往往只说了那一段：卡片上是 `app_name`，
        # 人问「按 app 分」。这一条以前落到"不支持按 app 拆分"，
        # 快路径交接给循环重来（多两次模型往返 + 一次失败的工具调用）。
        ("app", ["app_name"]),
        ("各app", ["app_name"]),
        ("按app分", ["app_name"]),
    ],
)
def test_维度名的人话壳子要能对上字段(kb, spoken, expected):
    """「各平台」这种说法必须落到 `platform` 上。

    对不上的后果实测过：归因轮里模型问「各平台的支付金额」，被白名单拒掉——
    白花一轮调用、报告少一节，而且页面上弹一条 ⚠「不支持按 各平台 拆分」的告警，
    看着像系统坏了。剥掉前缀（各/按/分/依/每）后缀（拆/拆分）与括号里的字段名
    再匹配一轮就够了。
    """
    from src import retrieve

    card = kb.match_metric("payment_amount")
    assert retrieve.resolve_dimensions(card, [spoken], kb).columns == expected


@pytest.mark.parametrize(
    "spoken,expected",
    [
        # 反向包含（"用户说的话里有这个字段名"）必须走**词边界**：裸子串的话
        # `os` ⊂ cos**t**、`id` ⊂ 很多词，静默映射到错的拆解维度——
        # 数字看着正常，但拆的不是你要的那个维度。
        ("按 cost 拆", "cost"),
        ("按 os 拆", "os"),
        ("成本", "cost"),  # 中文描述那一轮不受影响
        ("新老用户（is_new_user）", "is_new_user"),
    ],
)
def test_维度名反向包含要按词边界(spoken, expected):
    """`cost` 里的 `os` 不能命中 `os` 这一维——两字符列名最容易中招。"""
    from src import retrieve
    from src.models import EntityColumn, MetricCard

    card = MetricCard(
        metric="payment_amount",
        domain="sitin",
        definition="一句话口径",
        layer="DWD",
        source_table="sitindw.dwd_trade_payment_di",
        compute={"expression": "sum(amount)"},
        entity_columns=[
            EntityColumn(name="os", desc="操作系统"),
            EntityColumn(name="cost", desc="成本"),
            EntityColumn(name="is_new_user", desc="是否新用户"),
        ],
    )
    assert retrieve._normalize_dimension(spoken, card) == expected


def test_分区键不能被当成拆解维度(kb):
    """`pt` 是分区键，只负责圈时间范围，**不是可拆维度**。

    以前 `_normalize_dimension("pt")` 会一路走到描述子串匹配：
    `"pt" in "商品类型：subscription 订阅…"` 成立 → 命中 `product_type`。于是
    「按 pt 拆」静默变成「按商品类型拆」——实测接口传 `dimensions: ["pt"]` 返回的是
    `GROUP BY product_type` 的 3 行，用户要的 7 天日期序列没了，而数字看着完全正常。

    正确行为是交回白名单去拒，报错里带上"这张卡片能按什么拆"的清单。
    """
    from src import retrieve
    from src.kb import KnowledgeBaseError

    card = kb.match_metric("payment_amount")
    assert retrieve._normalize_dimension("pt", card) == "pt"
    assert retrieve._normalize_dimension("按pt", card) == "按pt"
    with pytest.raises(KnowledgeBaseError, match="不支持按 pt 拆分"):
        retrieve.resolve_dimensions(card, ["pt"], kb)


@pytest.mark.parametrize("spoken", ["拆", "拆分", "按", "各", "每"])
def test_只剩壳子的维度串也要被拒(kb, spoken):
    """「拆」「按」剥掉前后缀之后是**空串**，而 `"" in desc` 恒真——

    它于是会静默落到"唯一能命中的列"上，而命中的是卡片真声明过的列，白名单
    拦不住：拆错维度，数字看着完全正常。空壳不是任何维度，该拒。

    卡片必须**只有一列**：多列时空串会命中多列，走的是"分不清就拒"那条路，
    测不到这里要钉的 `if not stripped: return dim`（`dau` 已经删空，不能再拿它测）。
    """
    from src import retrieve
    from src.kb import KnowledgeBaseError
    from src.models import EntityColumn, MetricCard

    card = MetricCard(
        metric="dau",
        domain="sitin",
        definition="一句话口径",
        layer="DWS",
        source_table="sitindw.dws_user_active_profile_df",
        compute={"expression": "count(distinct user_id) AS dau"},
        entity_columns=[EntityColumn(name="last_visit_date", desc="末次活跃日期")],
    )
    with pytest.raises(KnowledgeBaseError):
        retrieve.resolve_dimensions(card, [spoken], kb)


@pytest.mark.parametrize("spoken", ["用户等级", "不存在的维度", "各用户等级"])
def test_真的没声明的维度仍然被拒(kb, spoken):
    """放宽的只是"说得不一样"，不是"可以瞎编"——白名单那条必须还守得住。"""
    from src import retrieve
    from src.kb import KnowledgeBaseError

    card = kb.match_metric("payment_amount")
    with pytest.raises(KnowledgeBaseError):
        retrieve.resolve_dimensions(card, [spoken], kb)


def test_inherited_dimension_dropped_when_metric_changes(kb, ds, tmp_path):
    """换成投放表后，通话表才有的「产品」维度必须被丢掉，而不是报错挡住用户。"""
    llm = FollowupStubLLM(
        first_intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["产品"],
        },
        followups=[
            {
                "is_followup": True,
                "metric": "ug_spend",
                # 模型把上一轮的维度一起继承了，但它在投放表里不存在
                "entity": None,
                "time": {"expr": "近7天"},
                "dimensions": ["产品"],
            }
        ],
        sqls=[CALL_SQL, SPEND_RANGE_SQL],
    )
    conversation = Conversation()
    _run("各产品的通话收入", llm, kb, ds, tmp_path, conversation)

    second = _run("换成投放花费", llm, kb, ds, tmp_path, conversation)
    assert second.ok, second.message
    assert any("不支持继承来的维度" in s for s in second.steps), "丢弃维度必须明确告知"
    assert "app_name" not in second.sql


def test_追问里漏填的槽位在_sql_上真的兜住了(kb, ds, tmp_path):
    """上一轮「haven 近7天的支付金额」，这一句「那按渠道拆一下」——模型把 entity 和
    time 都留空，代码得把两个都接上。断言落在 SQL 上：实体过滤和区间都在，
    才算没静默换成"全平台、昨天"。
    """
    llm = FollowupStubLLM(
        first_intent={
            "metric": "payment_amount",
            "entity": {"type": "app", "value": "haven"},
            "time": {"expr": "近7天"},
            "dimensions": [],
        },
        followups=[
            {
                "is_followup": True,
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": ""},
                "dimensions": ["渠道"],
            }
        ],
        sqls=[PAYMENT_SQL, PAYMENT_CHANNEL_SQL],
    )
    conversation = Conversation()
    first = _run("haven 近7天的支付金额", llm, kb, ds, tmp_path, conversation)
    assert first.ok, first.message

    second = _run("那按渠道拆一下", llm, kb, ds, tmp_path, conversation)
    assert second.ok, second.message
    assert second.is_followup
    assert second.intent.entity.value == "haven", "实体应继承上一轮，而不是静默变成全平台"
    assert second.intent.time.expr == "近7天", "时间应继承上一轮，而不是默认到昨天"
    assert "app_name = 'haven'" in second.sql, "继承来的实体必须真的落进 SQL"
    assert "20260919" in second.sql and "20260925" in second.sql, (
        "时间应继承上一轮的近7天，而不是默认到昨天"
    )
    assert "channel" in second.sql, "这一句要的维度不能丢"


def test_仅清分组时保留上一轮实体并查对合计(kb, ds, tmp_path):
    """「那不分产品了」只该清掉分组，不能把上一轮的 haven 实体一起丢掉。

    丢实体是静默错数：用户从「haven 各产品」退到「haven 合计」，拿到的却是
    全平台合计，而消息里看不出区别。这里用实际 SQL 和独立聚合核对。
    """
    llm = FollowupStubLLM(
        first_intent={
            "metric": "payment_amount",
            "entity": {"type": "app", "value": "haven"},
            "time": {"expr": "近7天"},
            "dimensions": ["产品"],
        },
        followups=[
            {
                "is_followup": True,
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": ""},
                "dimensions": [],
            }
        ],
        sqls=[PAYMENT_PRODUCT_SQL, PAYMENT_HAVEN_TOTAL_SQL],
    )
    conversation = Conversation()
    first = _run("haven 近7天的各产品支付金额", llm, kb, ds, tmp_path, conversation)
    assert first.ok, first.message

    second = _run("那不分产品了", llm, kb, ds, tmp_path, conversation)
    assert second.ok, second.message
    assert second.intent.entity is not None, "只清分组不能丢实体"
    assert second.intent.entity.value == "haven"
    assert second.intent.dimensions == []
    assert "app_name = 'haven'" in second.sql, "实体必须真的落进 SQL"
    assert "GROUP BY" not in second.sql, "分组应已清掉"

    haven = ds.execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di "
        "WHERE pt >= '20260919' AND pt <= '20260925' AND app_name = 'haven'"
    )
    all_platforms = ds.execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di "
        "WHERE pt >= '20260919' AND pt <= '20260925'"
    )
    assert float(second.result.rows[0][0]) == pytest.approx(float(haven.iloc[0, 0]))
    assert float(second.result.rows[0][0]) != pytest.approx(float(all_platforms.iloc[0, 0]))


def test_继承的实体在新卡片上落不下时明确报错(kb, ds, tmp_path):
    """换了指标的追问里，上一轮的实体可能不适用（两张卡片允许的实体不同）。

    这时要**明确报错**，不能把实体悄悄丢掉——丢了就是"haven 的投放花费"变成
    全平台的投放花费，数字全变而界面上看不出区别（`_entity_filter_error` 管的正是这条）。
    """
    llm = FollowupStubLLM(
        first_intent={
            "metric": "payment_amount",
            "entity": {"type": "app", "value": "haven"},
            "time": {"expr": "近7天"},
            "dimensions": [],
        },
        followups=[
            {
                "is_followup": True,
                "metric": "ug_spend",
                "entity": None,
                "time": {"expr": ""},
                "dimensions": [],
            }
        ],
        sqls=[PAYMENT_SQL, SPEND_RANGE_SQL],
    )
    conversation = Conversation()
    first = _run("haven 近7天的支付金额", llm, kb, ds, tmp_path, conversation)
    assert first.ok, first.message

    # 投放表（dws_ug_level_stat_di）里没有 app_name 列，继承来的 haven 落不下
    second = _run("换成投放花费呢", llm, kb, ds, tmp_path, conversation)
    assert not second.ok
    assert "app_name" in second.message and "haven" in second.message
    assert "dws_ug_level_stat_di" in second.message


def test_time_expression_is_not_frozen_across_turns(kb, ds, tmp_path):
    """存的是时间表达式而不是算好的日期——用户后天再问"昨天"指的是另一天。"""
    llm = FollowupStubLLM(
        first_intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": [],
        },
        followups=[{"is_followup": True, "metric": "call_revenue", "entity": None,
                    "time": {"expr": "昨天"}, "dimensions": []}],
        sqls=[CALL_SQL],
    )
    conversation = Conversation()
    _run("昨天的通话收入", llm, kb, ds, tmp_path, conversation)
    assert conversation.last_turn().resolved_time == "2026-09-25"

    # 第二天再问同样的「昨天」，应当重新解析成 09-26 而不是沿用 09-25。
    # （样例数据只到 09-25，所以分区会回退，但 resolved_time 记录的是解析结果——
    #  正是这个字段证明了表达式没被冻结。）
    later = pipeline.run(
        "那昨天的呢",
        llm=llm,
        kb=kb,
        datasource=ds,
        conversation=conversation,
        output_dir=tmp_path,
        today=date(2026, 9, 27),
    )
    assert later.ok, later.message
    assert conversation.last_turn().resolved_time == "2026-09-26"
    assert "尚未产出" in later.partition_note, "09-26 没数据，应回退并告知"


def test_conversation_keeps_all_turns_with_monotonic_seq():
    """会话列表本身不截断——它是历史对话的事实来源，截断会丢最早那几句。

    追问只用到最后一轮（`last_intent()`），所以"上下文窗口"本来就不需要
    靠删历史来实现。以前两者共用一个常量，问满 5 句之后最早的问题就从
    侧边栏消失了。
    """
    conv = Conversation()
    for i in range(10):
        conv.add(Turn(question=f"q{i}", intent=Intent(metric="dau"), ok=True))
    assert len(conv.turns) == 10
    assert [t.seq for t in conv.turns] == list(range(10))
    assert conv.turns[-1].question == "q9"

    # 开新话题只是清上下文，序号继续往后走——不能绕回 0 去覆盖旧轮次
    conv.reset()
    conv.add(Turn(question="新话题", intent=Intent(metric="dau"), ok=True))
    assert conv.turns[-1].seq == 10


def test_store_reuses_by_id_and_expires():
    store = ConversationStore(ttl_seconds=0)
    first = store.get_or_create(None)
    assert store.get(first.id) is first
    # ttl=0 时下次拿就过期了，会新建一个
    second = store.get_or_create(None)
    assert second.id != first.id or second is not first


def test_web_payload_carries_conversation_id(kb, ds, tmp_path):
    """网页靠 conversation_id 串起多轮，这个字段不能丢。"""
    llm = FollowupStubLLM(
        first_intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": [],
        },
        followups=[],
        sqls=[CALL_SQL],
    )
    conversation = Conversation()
    result = _run("昨天的通话收入", llm, kb, ds, tmp_path, conversation)
    assert result.conversation_id == conversation.id
    assert Path(tmp_path).exists()


# ---------------------------------------------------------------------------
# 归因意图：attribution / premise
# ---------------------------------------------------------------------------


def _parse_only_stub(payload: dict):
    class _Stub:
        def complete(self, system, user, *, model, max_tokens=2000):
            return json.dumps(payload, ensure_ascii=False)

    return _Stub()


@pytest.mark.parametrize(
    "payload,expect_entity",
    [
        # 模型把"没有实体"写成 JSON null 是很自然的——`str(None)` 是 "None"，
        # 不挡住的话会造出一个名叫「None」的实体，用户收到的是
        # 「业务字典里没有「None」（none）」这种莫名其妙的报错。实测踩到过。
        ({"entity": {"type": "app", "value": None}}, None),
        ({"entity": {"type": "app", "value": ""}}, None),
        ({"entity": {"type": "app", "value": "null"}}, None),
        ({"entity": None}, None),
        ({"entity": {"type": "app", "value": "haven"}}, "haven"),
    ],
)
def test_没填的实体会被当成没填(payload, expect_entity):
    from src.parse import _to_intent

    data = {"metric": "call_revenue", "time": {"expr": "9月"}, "dimensions": []}
    data.update(payload)
    intent = _to_intent(data)
    assert (intent.entity.value if intent.entity else None) == expect_entity


def test_没填的时间表达式不会被当成_None_这个时间(kb):
    """同一个坑：`time.expr` 是 null 时，`str(None)` 变成 "None"，
    下游 `resolve_time("None")` 会报「没看懂时间「None」」。"""
    from src.parse import _to_intent

    intent = _to_intent(
        {"metric": "call_revenue", "entity": None, "time": {"expr": None}, "dimensions": []}
    )
    assert intent.time.expr == ""


def _prev_intent() -> Intent:
    """上一轮：「haven 近7天的支付金额」。"""
    return Intent(
        metric="payment_amount",
        entity=EntitySlot(type="app", value="haven"),
        time=TimeSlot(expr="近7天"),
    )


def test_追问时模型漏填的实体和时间由上一轮兜底(kb):
    """模型把"用户没改的槽位"漏掉不填是常事，代码必须兜住——metric 一直有兜底，
    entity 和 time 以前完全交给模型。

    漏填的下场是**静默换口径**：`resolve_time("")` 当成"没指定"默认到昨天、
    entity 为空则不加任何过滤——用户以为还在看 haven 的近 7 天，拿到的却是
    全平台、昨天的数，而消息里没有任何提示。
    """
    from src.parse import parse_followup

    llm = _parse_only_stub(
        {
            "is_followup": True,
            "metric": "payment_amount",
            "entity": None,
            "time": {"expr": ""},
            "dimensions": ["渠道"],
        }
    )
    intent, is_followup = parse_followup("那按渠道拆一下", _prev_intent(), llm, "stub", kb.cards)
    assert is_followup is True
    assert intent.entity is not None and intent.entity.value == "haven"
    assert intent.time.expr == "近7天"


def test_追问里用户说了时间就不继承上一轮的时间(kb):
    """用户这一句明确说"昨天"时，不能被上一轮的"近7天"盖掉——继承只在模型确实没给时生效。"""
    from src.parse import parse_followup

    llm = _parse_only_stub(
        {
            "is_followup": True,
            "metric": "payment_amount",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": [],
        }
    )
    intent, _ = parse_followup("那昨天呢", _prev_intent(), llm, "stub", kb.cards)
    assert intent.time.expr == "昨天"


@pytest.mark.parametrize("question", ["那总的呢", "那全平台呢", "所有渠道加一起呢"])
def test_用户说总的时不继承上一轮的实体(kb, question):
    """「那总的呢」「那全平台呢」是"用户不要实体"，和"模型漏填"在 JSON 里都是 null。

    两者混起来是静默错数：用户要全平台总数，拿到的却是上一轮那个 app 的数，
    界面上看不出区别——代码只能靠原话（"总的 / 全部 / 全平台"这些词）把两件事分开。
    """
    from src.parse import parse_followup

    llm = _parse_only_stub(
        {
            "is_followup": True,
            "metric": "payment_amount",
            "entity": None,
            "time": {"expr": ""},
            "dimensions": [],
        }
    )
    intent, _ = parse_followup(question, _prev_intent(), llm, "stub", kb.cards)
    assert intent.entity is None
    # 时间没被清，照常继承——"总的"说的是实体，不是时间
    assert intent.time.expr == "近7天"


def test_换了话题就什么都不继承(kb):
    """is_followup=false 时当作全新问题解析，上一轮的实体和时间都不能带过来。"""
    from src.parse import parse_followup

    llm = _parse_only_stub(
        {
            "is_followup": False,
            "metric": "ug_spend",
            "entity": None,
            "time": {"expr": ""},
            "dimensions": [],
        }
    )
    intent, is_followup = parse_followup("投放花费呢", _prev_intent(), llm, "stub", kb.cards)
    assert is_followup is False
    assert intent.entity is None
    assert intent.time.expr == ""


def test_归因意图被解析出来(kb):
    """「9月为什么跌」→ attribution=True。

    没有这个字段时，工具层根本不知道用户问的是"为什么"——它会当成又一次
    普通取数，把同一个数再给一遍。
    """
    from src.parse import parse_intent

    llm = _parse_only_stub(
        {
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "9月"},
            "dimensions": [],
            "attribution": True,
        }
    )
    intent = parse_intent("9月通话收入为什么跌", llm, "stub", kb.cards)
    assert intent.attribution is True
    assert intent.metric == "call_revenue"


def test_只问数不带归因意图(kb):
    from src.parse import parse_intent

    llm = _parse_only_stub(
        {
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "9月"},
            "dimensions": [],
            "attribution": False,
        }
    )
    intent = parse_intent("9月通话收入是多少", llm, "stub", kb.cards)
    assert intent.attribution is False


def test_别名复核纠正的指标要写回意图_否则下一轮继承到错的(kb, ds, tmp_path):
    """第一轮把「总收入」选成 net_revenue、被别名复核纠正成 payment_amount 之后，
    **下一轮追问继承的必须是纠正后的那个**。

    这是一个真实踩到的 bug：`Conversation.last_intent()` 返回的是 `Turn.intent`，
    而 `Turn.metric` 用的是复核后的 `card.metric`——只改卡片不改意图，两者就不一致。
    症状：用户查完「2026年每个月的总收入」再问「分析下什么原因」，第二轮继承了
    net_revenue——而它是**多表卡片、没有可拆维度**，归因直接被拒，
    用户看到的是一句「这次没做归因」，而不是报告。
    """
    llm = FollowupStubLLM(
        # 模型选错：把「总收入」选成净营收
        first_intent={
            "metric": "net_revenue",
            "entity": None,
            "time": {"expr": "近7天"},
            "dimensions": ["月"],
        },
        followups=[
            {
                "is_followup": True,
                "metric": "net_revenue",
                "entity": None,
                "time": {"expr": "近7天"},
                "dimensions": [],
                "attribution": True,
            }
        ],
        sqls=[CALL_SQL],
    )
    conversation = Conversation()
    first = _run("查一下近7天的总收入，按月汇总就行", llm, kb, ds, tmp_path, conversation)
    assert first.card is not None and first.card.metric == "payment_amount", (
        "别名复核该把 net_revenue 纠正成 payment_amount"
    )
    # 上一轮的槽位必须已经是纠正后的
    assert conversation.last_intent().metric == "payment_amount", (
        "纠正必须写回意图，否则下一轮继承到的是错的指标"
    )

    _run("分析下什么原因", llm, kb, ds, tmp_path, conversation)
    followup_prompt = next(p for p in llm.prompts if "上一轮的槽位" in p)
    assert '"metric": "payment_amount"' in followup_prompt, followup_prompt[:300]


def test_追问时归因意图跟着上一轮走(kb):
    """「那8月呢」接着上一轮的归因——用户只是换了时间，问的还是"为什么"。"""
    from src.parse import parse_followup

    llm = _parse_only_stub(
        {
            "is_followup": True,
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "8月"},
            "dimensions": [],
            "attribution": True,
        }
    )
    previous = Intent(metric="call_revenue", time={"expr": "9月"}, attribution=True)
    intent, is_followup = parse_followup("那8月呢", previous, llm, "stub", kb.cards)
    assert is_followup is True
    assert intent.attribution is True


def test_落库的意图里_归因那一轮要标成归因(kb, ds, tmp_path):
    """归因轮落库的 `intent.attribution` 必须是 True，与"最后一条切片问句"无关。

    `Turn.intent` 取自 `result.raw`——归因轮里那是模型**自己写的切片问句**
    （「9月各产品的通话订单数」）的产物，解析出来的 `attribution` 通常是 False。
    而下一轮要不要走循环，判据之一正是 `previous.attribution`：落错的话，
    「那9月12到9月20呢」这种追问不再被判成"上一轮是归因"→ 走快路径 →
    工具回一个**普通数字**而不是接着分析，界面上完全看不出判错。
    """
    from src import agent
    from src.conversation import Conversation

    conversation = Conversation()
    llm = _AttrStub()
    agent.ask(
        "订单为什么跌",
        llm=llm,
        kb=kb,
        datasource=ds,
        today=date(2026, 9, 26),
        output_dir=tmp_path,
        conversation=conversation,
    )

    assert len(conversation.turns) == 1
    assert conversation.turns[0].intent.attribution is True
    assert conversation.last_intent().attribution is True, "下一轮靠它判要不要走循环"


class _AttrStub:
    """归因轮的最小剧本：先调一次工具（切片问句的解析里 attribution=False），再写报告。"""

    def __init__(self) -> None:
        self.intent_calls = 0
        self.tool_rounds = 0

    def complete_with_tools(self, system, messages, tools, *, model, max_tokens=2000,
                            tool_choice="auto"):
        from src.llm import LLMReply, ToolCall

        # 首步理解现在会消费一次 `complete("解析器")`；循环轮次必须单独计数，
        # 否则第一轮会直接当成"已经查过"而写出报告、一次工具都不调。
        if self.tool_rounds == 0:
            self.tool_rounds += 1
            return LLMReply(tool_calls=[ToolCall(id="c1", name="query_metric",
                                                 arguments={"question": "订单为什么跌"})])
        self.tool_rounds += 1
        return LLMReply(text="## 📊 报告\n\n正文")

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        import json as _json
        if "解析器" in system:
            self.intent_calls += 1
            # **关键：这是"切片问句"的解析结果**——问句里没有归因词，
            # 解析层如实给 False。落库若照抄它，下一轮就判不出"上一轮是归因"。
            return _json.dumps(
                {"metric": "call_orders", "entity": None, "time": {"expr": "近7天"},
                 "dimensions": [], "explain": False, "attribution": False},
                ensure_ascii=False,
            )
        if "可视化专家" in system:
            return _json.dumps({"title": "t", "xAxis": {"type": "category", "data": []},
                                "yAxis": {"type": "value"}, "series": []})
        if "数据分析师" in system:
            return "解读。"
        return "```sql\nSELECT 1\n```"


@pytest.mark.parametrize(
    "value,expected",
    [("false", False), ("False", False), ("0", False), ("no", False), ("", False),
     ("true", True), ("1", True), ("yes", True), (False, False), (True, True), (None, False)],
)
def test_模型把布尔写成字符串也要读对(value, expected):
    """`bool("false") is True` —— 这一条错了有两个实打实的后果：

    - `is_followup` 被强制成真 → 继承上一轮的指标 / 实体 / 时间，**用户明明换话题了**；
    - `attribution` 被误开 → 走归因分支，多跑若干条真金白银的 SQL。

    所以只认真正为真的形状（`true`/`1`/`yes`/`是`），别的都算假。
    """
    from src.parse import _truthy

    assert _truthy(value) is expected
