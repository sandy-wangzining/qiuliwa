"""2026-12-09 triage 的回归用例：只有复现过才写的静默错数。

每个用例对应一个已确认缺陷（QH-01 ～ QH-10）。这些错误的共同点是 SQL 合法、
数字看着正常、界面无异常，但答的不是用户问的东西，所以必须用确定性断言钉住。
"""

from __future__ import annotations

from datetime import date

import pytest

import src.partition as partition_module
from src import pipeline
from src.datasource import FixtureDataSource
from src.kb import KnowledgeBase
from src.agent import _app_platform_target, _looks_like_metric_data_question
from src.tools.query_metric import (
    _metrics_in_text,
    _parallel_metrics,
    _parallel_terms,
    _pay_source_entity_filters,
    _payment_channel_entity_filters,
    _period_active_card,
    _platform_requirement,
    _profit_composite_card,
    _recheck_metric_by_alias,
)
from tests.test_pipeline import TODAY, StubLLM


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase()


def _recheck(kb: KnowledgeBase, metric: str, question: str) -> tuple[str, str]:
    card, error = _recheck_metric_by_alias(
        kb.match_metric(metric), question, kb, lambda _step, _message: None
    )
    return card.metric, error


def _terms(kb: KnowledgeBase, question: str) -> list[str]:
    return [
        term.card.metric if term.card is not None else f"未录入:{term.phrase}"
        for term in _parallel_terms(question, kb)
    ]


def test_收入投放盈利复合问法纠正到daily_profit(kb):
    """用户原话「净收入和投放花费…每天能盈利多少钱」不是两个独立指标。

    实测（2026-12-12，真实 dw_bot 问法）被并列守卫拒绝；这里钉住确定性纠正。
    """
    question = "最近一周的每日净收入和投放花费都是多少，每天能盈利多少钱"
    assert _profit_composite_card(question, kb).metric == "daily_profit"

    card, error = _recheck_metric_by_alias(
        kb.match_metric("net_revenue"), question, kb, lambda _step, _message: None
    )
    assert error == ""
    assert card.metric == "daily_profit"


def test_非利润双指标问法不触发复合纠正(kb):
    assert _profit_composite_card("昨天支付金额和退款金额分别是多少", kb) is None


def test_原话明确pay_source时按支付来源列筛选(kb):
    """「pay_source 为 ios」不能用 platform 代答：两者真实数据差 20%+。"""
    question = "2026年9月 pay_source 为 ios 的支付金额"
    card = kb.match_metric("payment_amount")
    assert _pay_source_entity_filters(None, card, question) == {"pay_source": ["ios"]}
    assert _platform_requirement(question, card, kb) == (None, "")


def test_带时间与数值诉求的知识分流被纠回取数():
    assert _looks_like_metric_data_question("最近一周的新用户付费率怎么样？")
    assert not _looks_like_metric_data_question("通话收入怎么算")
    assert not _looks_like_metric_data_question("KVIO是Android还是IOS")


def test_区间活跃用户数纠正到mau(kb):
    """「最近30天活跃用户数」是区间去重，不是逐日 DAU 序列。"""
    dau = kb.match_metric("dau")
    assert _period_active_card("最近30天活跃用户数是多少", dau, kb).metric == "mau"
    assert _period_active_card("最近30天日活是多少", dau, kb) is None
    assert _period_active_card("昨天活跃用户数是多少", dau, kb) is None


def test_dau和mau都走埋点小时表(kb):
    from src.models import PartitionSpec

    dau = kb.match_metric("dau")
    mau = kb.match_metric("mau")
    for card in (dau, mau):
        assert card.source_table == "sitindw.dwd_byteplus_event_hi"
        assert card.partition.is_hourly
        assert any("app_launch" in item for item in card.required_filters)
        assert any("launch" in item for item in card.required_filters)
        assert any("platform" in item for item in card.required_filters)
        app_col = next(c for c in card.entity_columns if c.name == "app_name")
        assert "regexp_replace" in app_col.expression
        assert "haven" in app_col.values
    assert PartitionSpec(format="yyyymmddhh").is_hourly


def test_全球日活月活是独立核对卡(kb):
    for name in ("dau_global", "mau_global"):
        card = kb.match_metric(name)
        assert card.source_table == "sitindw.dwd_byteplus_event_hi"
        assert not any("region" in item for item in card.required_filters)
        assert not any("language" in item for item in card.required_filters)
        assert any(c.name == "app_name" for c in card.entity_columns)


def test_飞书表格链接不交给模型猜时间():
    from src import parse

    result = parse.understand(
        "https://presence.feishu.cn/sheets/LM9zsGh0th7JM8tD2g1cJvaXnqd 查一下这些用户的通话订单数",
        llm=None, model="stub", kb=None,
    )
    assert result.request_type == "other"
    assert "读不了飞书表格" in result.reply


def test_支付渠道字典与广告渠道分开(kb):
    from src.models import EntitySlot

    card = kb.match_metric("payment_amount")
    entity = EntitySlot(type="channel", value="clink")
    assert _payment_channel_entity_filters(entity, card, kb) == {"channel": "clink"}
    # 首步把它填成 app 时也要能落到支付渠道
    app_slot = EntitySlot(type="app", value="clink")
    assert _payment_channel_entity_filters(app_slot, card, kb) == {"channel": "clink"}
    # 广告渠道卡不套支付渠道字典
    spend = kb.match_metric("ug_spend")
    assert _payment_channel_entity_filters(entity, spend, kb) is None


def test_app平台归属问题抽取app名():
    assert _app_platform_target("KVIO是Android还是IOS") == "KVIO"
    assert _app_platform_target("昨天支付金额是多少") == ""


# ---------------------------------------------------------------------------
# QH-01 alias_blockers 全路径
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_metric", ["daily_profit", "net_revenue"])
@pytest.mark.parametrize("question", ["业务利润是多少", "业务利润率是多少", "利润率是多少"])
def test_业务利润问法必须澄清而不是落到别的利润卡(kb, question, model_metric):
    """没有任何未被 blocker 遮住的别名命中时，模型选谁都不能执行。"""
    metric, error = _recheck(kb, model_metric, question)
    assert metric == model_metric, "澄清时不应该静默换卡"
    assert "未录入" in error
    assert "业务利润" in error or "利润率" in error
    assert "daily_profit" not in error


def test_业务利润不参与指标命中(kb):
    """「业务利润」里的「利润」被 blocker 遮住，不能算 daily_profit 的命中。"""
    _haystack, hits = _metrics_in_text("业务利润和收入是多少", kb)
    assert "daily_profit" not in [card.metric for _start, _end, card in hits]


def test_并列句保留未录入短语而不是静默只答另一个(kb):
    assert _terms(kb, "业务利润和收入是多少") == ["未录入:业务利润", "payment_amount"]
    assert _terms(kb, "利润率、退款率") == ["未录入:利润率", "refund_rate"]


def test_独立的每日利润仍然识别(kb):
    """整句不能被 blocker 遮掉：「每日利润和业务利润」里的每日利润是独立命中。"""
    assert kb.match_by_alias_in_text("今天的利润是多少").metric == "daily_profit"
    terms = _terms(kb, "每日利润和业务利润分别是多少")
    assert "daily_profit" in terms
    assert "未录入:业务利润" in terms


# ---------------------------------------------------------------------------
# QH-02 派生比率卡不被分量别名覆盖
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "退款金额占支付金额的比例是多少",
        "退款金额占比是多少",
        "支付金额里退款占多少",
        "退款金额除以支付金额",
        "退款和支付的比例",
    ],
)
def test_比率问法保持_refund_rate(kb, question):
    metric, error = _recheck(kb, "refund_rate", question)
    assert error == ""
    assert metric == "refund_rate", "问比率不能降级成绝对金额"


def test_无比率标记的金额问法仍然纠正(kb):
    metric, error = _recheck(kb, "refund_rate", "退款金额是多少")
    assert error == ""
    assert metric == "refund_amount"
    assert _recheck(kb, "refund_rate", "退款率是多少") == ("refund_rate", "")


def test_比率问法不算两个独立指标(kb):
    """「支付金额和退款金额的比例」问的是 refund_rate，不是在并列取两个金额。"""
    assert _parallel_metrics("支付金额和退款金额的比例是多少", kb) == []
    assert [card.metric for card in _parallel_metrics("支付金额和退款金额分别是多少", kb)] == [
        "payment_amount",
        "refund_amount",
    ]


# ---------------------------------------------------------------------------
# QH-03 PWA 收入自然说法
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("女端视频通话收入", "pwa_video_income"),
        ("PWA视频通话收入", "pwa_video_income"),
        ("视频收入", "pwa_video_income"),
        ("女端收入", "pwa_female_income"),
        ("PWA收入", "pwa_female_income"),
        ("消息收入", "pwa_message_revenue"),
        ("女端消息收入", "pwa_message_revenue"),
        ("PWA消息收入", "pwa_message_revenue"),
    ],
)
def test_pwa_自然说法命中专用卡(kb, phrase, expected):
    assert kb.match_metric(phrase).metric == expected
    assert kb.match_by_alias_in_text(f"{phrase}是多少").metric == expected
    metric, error = _recheck(kb, expected, f"{phrase}是多少")
    assert error == ""
    assert metric == expected


def test_通话收入仍然命中_call_revenue(kb):
    assert kb.match_metric("通话收入").metric == "call_revenue"
    assert kb.match_by_alias_in_text("通话收入是多少").metric == "call_revenue"


def test_女端收入和消息收入的并列澄清(kb):
    assert _parallel_metrics("女端收入和消息收入是多少", kb) != []
    assert [card.metric for card in _parallel_metrics("女端收入和消息收入是多少", kb)] == [
        "pwa_female_income",
        "pwa_message_revenue",
    ]


# ---------------------------------------------------------------------------
# QH-04 短别名不再抢占 ROI / 账户层卡
# ---------------------------------------------------------------------------


def test_roi_问法保持_ug_roas(kb):
    assert kb.match_by_alias_in_text("投放的ROI是多少").metric == "ug_roas"
    assert _recheck(kb, "ug_roas", "投放的ROI是多少") == ("ug_roas", "")


def test_账户级投放花费命中_ad_account_spend(kb):
    assert kb.match_by_alias_in_text("账户级投放花费是多少").metric == "ad_account_spend"
    assert _recheck(kb, "ad_account_spend", "账户级投放花费是多少") == ("ad_account_spend", "")


def test_反例仍然命中费用卡(kb):
    assert _recheck(kb, "ug_spend", "投放花费是多少") == ("ug_spend", "")
    assert _recheck(kb, "ad_account_spend", "账户花费是多少") == ("ad_account_spend", "")


# ---------------------------------------------------------------------------
# QH-07 对比/差额问法触发并列澄清
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "支付金额对比退款金额是多少",
        "支付金额vs退款金额",
        "支付金额比退款金额多多少",
        "支付金额和退款金额的差额是多少",
    ],
)
def test_对比问法视为两个独立指标(kb, question):
    assert [card.metric for card in _parallel_metrics(question, kb)] == [
        "payment_amount",
        "refund_amount",
    ]


@pytest.mark.parametrize(
    "question",
    ["收入比昨天多多少", "支付金额比上月增长多少", "昨天通话收入是多少"],
)
def test_单指标比较不误伤(kb, question):
    assert _parallel_metrics(question, kb) == []


# ---------------------------------------------------------------------------
# QH-10 带单位括号的别名命中裸说法
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("通话总时长", "call_duration_total"),
        ("通话总时长（秒）", "call_duration_total"),
        ("平均通话时长", "call_duration_avg"),
        ("平均通话时长（秒）", "call_duration_avg"),
        ("免费通话总时长", "call_free_duration_total"),
        ("免费通话总时长（秒）", "call_free_duration_total"),
    ],
)
def test_裸说法与带单位写法都命中(kb, phrase, expected):
    assert kb.match_metric(phrase).metric == expected
    assert kb.match_by_alias_in_text(f"{phrase}是多少").metric == expected


# ---------------------------------------------------------------------------
# PY310-DATE-ISO-01 无元数据多表分支必须兼容 3.10 的日期解析
# ---------------------------------------------------------------------------


class _StrictIsoDate(date):
    """只接受 `YYYY-MM-DD` 的 date，复刻 Python 3.10 的 `fromisoformat`。"""

    @classmethod
    def fromisoformat(cls, value: str) -> date:
        if len(value) != 10 or value[4] != "-" or value[7] != "-":
            raise ValueError(f"Invalid isoformat string: {value!r}")
        return super().fromisoformat(value)


class _OnlyExists:
    """旧式数据源桩：只有逐点探测，没有分区清单能力。"""

    def __init__(self, values: dict[str, set[str]]):
        self.values = values

    def partition_exists(self, table, key, value, *, is_cancelled=None):
        return value in self.values.get(table, set())


def test_无元数据多表分支在3_10也解析yyyymmdd分区(monkeypatch):
    """3.10 的 `date.fromisoformat` 不认 `20260601`，不能拿它解析分区字面量。"""
    slot = partition_module.resolve_time("20260601到20260603", today=date(2026, 9, 26))
    monkeypatch.setattr(partition_module, "date", _StrictIsoDate)
    all_days = {"20260601", "20260602", "20260603"}
    checker = _OnlyExists({"pay": all_days, "refund": {"20260601", "20260603"}})
    start, end, note = partition_module.resolve_partition_multi(
        slot, ["pay", "refund"], checker, optional_tables=["refund"], is_cancelled=None
    )
    assert (start, end) == ("20260601", "20260603")
    assert "20260602" in note and "按 0 计" in note


# ---------------------------------------------------------------------------
# QW-02 未录入 / 歧义 / 模糊问法的指标准入
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model_metric", "question"),
    [
        ("pay_uv", "付费率是多少"),
        ("ug_register_uv", "新增用户多少"),
        ("user_total", "新增怎么样"),
        ("payment_amount", "这个月还行吗"),
        ("payment_amount", "Top 10"),
        ("call_revenue", "rev 多少"),
        ("ug_spend", "投放效果好不好"),
        ("daily_profit", "广告利润多少"),
        ("payment_amount", "ARPU 多少"),
        ("payment_amount", "GMV 多少"),
        ("payment_amount", "LTV 是多少"),
        ("payment_amount", "留存率多少"),
        ("payment_amount", "毛利率多少"),
        ("payment_amount", "转化率怎么样"),
        ("dau", "哪个产品最赚钱"),
    ],
)
def test_未录入与模糊问法必须澄清而不是硬靠一张卡(kb, model_metric, question):
    """模型选了一张已录入卡也不能执行：这些原话没有可交付的指标口径。"""
    metric, error = _recheck(kb, model_metric, question)
    assert metric == model_metric, "澄清时不应该静默换卡"
    assert error, f"{question} 应该澄清，实际放行"


@pytest.mark.parametrize(
    ("metric", "question"),
    [
        ("payment_amount", "收入多少"),
        ("payment_amount", "营收多少"),
        ("payment_amount", "流水多少"),
        ("payment_amount", "订阅收入多少"),
        ("ug_spend", "花费多少"),
        ("daily_profit", "利润是多少"),
        ("daily_profit", "赚了多少"),
        ("dau", "活跃怎么样"),
        ("refund_amount", "退款多少"),
        ("ug_roas", "ROI 多少"),
    ],
)
def test_已录入的裸口语仍然执行(kb, metric, question):
    """未录入准入不能误伤既有别名契约。"""
    assert _recheck(kb, metric, question) == (metric, "")


def test_追问继承指标时模糊评价不误伤(kb):
    """追问已经有上一轮指标，`还行吗` 是在问上一轮的指标，不该澄清。"""
    card, error = _recheck_metric_by_alias(
        kb.match_metric("payment_amount"), "这个月还行吗", kb,
        lambda _step, _message: None, allow_vague=False,
    )
    assert error == ""
    assert card.metric == "payment_amount"


# ---------------------------------------------------------------------------
# QW-03 复合词别名冲突与 blocker 顺序
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("metric", "question"),
    [
        ("pwa_female_income", "女端流水多少"),
        ("pwa_message_revenue", "消息流水多少"),
        ("af_revenue", "广告流水多少"),
    ],
)
def test_复合流水词命中各自的专用卡(kb, metric, question):
    assert kb.match_by_alias_in_text(question).metric == metric
    assert _recheck(kb, metric, question) == (metric, "")


@pytest.mark.parametrize("metric", ["payment_amount", "daily_profit", "net_revenue"])
@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("女端流水多少", "pwa_female_income"),
        ("消息流水多少", "pwa_message_revenue"),
        ("广告流水多少", "af_revenue"),
    ],
)
def test_复合流水词绝不落到支付金额(kb, metric, question, expected):
    """模型选 payment_amount/利润卡时，blocker 命中 → 纠正到拥有该别名的专用卡。"""
    assert _recheck(kb, metric, question) == (expected, "")


@pytest.mark.parametrize("model_metric", ["ug_spend", "ug_roas"])
@pytest.mark.parametrize("question", ["投放效果好不好", "投放表现怎么样"])
def test_投放效果是未录入而不是花费或_ROI(kb, model_metric, question):
    metric, error = _recheck(kb, model_metric, question)
    assert metric == model_metric
    assert error, f"{question} 落到了 {model_metric}"


@pytest.mark.parametrize("model_metric", ["daily_profit", "xmp_af_profit", "net_revenue"])
@pytest.mark.parametrize(
    "question", ["毛利润多少", "净利润多少", "广告利润多少", "经营利润是多少"],
)
def test_毛利净利广告利润是未录入(kb, model_metric, question):
    assert _recheck(kb, model_metric, question)[1], f"{question} 落到了 {model_metric}"


def test_业务利润减法先于减法早退解释未录入(kb):
    """「业务利润减去投放」里「减」不能抢在 blocker 之前放行。"""
    metric, error = _recheck(kb, "daily_profit", "业务利润减去投放是多少")
    assert metric == "daily_profit"
    assert "业务利润" in error


@pytest.mark.parametrize(
    ("metric", "question"),
    [
        ("ug_roas", "投放ROI是多少"),
        ("ug_roas", "ROI 多少"),
        ("ug_roas", "投入产出比是多少"),
        ("payment_amount", "支付流水多少"),
        ("payment_amount", "充值流水多少"),
        ("pwa_female_income", "女端收入多少"),
        ("pwa_message_revenue", "消息收入多少"),
        ("af_revenue", "广告收入多少"),
        ("af_revenue", "归因收入多少"),
        ("daily_profit", "每日利润是多少"),
        ("daily_profit", "每天赚多少"),
    ],
)
def test_复合词修复不能误伤既有语义(kb, metric, question):
    assert _recheck(kb, metric, question) == (metric, "")



# ---------------------------------------------------------------------------
# QW-06 自由文本筛选值：未知字典/枚举值 0 执行并澄清
# ---------------------------------------------------------------------------


def _run_with_sql(tmp_path, question, intent, sql):
    source = FixtureDataSource()
    calls: list[str] = []
    original = source.execute

    def execute(sql_text, **kwargs):
        calls.append(sql_text)
        return original(sql_text, **kwargs)

    source.execute = execute
    result = pipeline.run(
        question, llm=StubLLM(sql=sql, intent=intent), kb=KnowledgeBase(),
        datasource=source, today=TODAY, output_dir=tmp_path,
    )
    return result, calls


def test_未知产品值不执行并澄清(tmp_path):
    result, calls = _run_with_sql(
        tmp_path, "2026-09-14 女端用户的退款金额",
        {"metric": "refund_amount", "entity": None, "time": {"expr": "2026-09-14"},
         "dimensions": [], "filters": ["女端用户"]},
        "SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
        "WHERE pt = '20260914' AND app_name = '女端'",
    )
    assert not result.ok and result.result is None
    assert "女端" in result.message
    assert "业务字典" in result.message or "业务侧限定词" in result.message
    assert calls == [], "未知字典值必须 0 执行"


@pytest.mark.parametrize("value", ["web", "iOSX"])
def test_未声明的平台值不执行并澄清(tmp_path, value):
    result, calls = _run_with_sql(
        tmp_path, f"2026-09-14 {value} 的支付金额",
        {"metric": "payment_amount", "entity": None, "time": {"expr": "2026-09-14"},
         "dimensions": [], "filters": [f"平台为{value}"]},
        "SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
        f"WHERE pt = '20260914' AND platform = '{value}'",
    )
    assert not result.ok and result.result is None
    assert "平台筛选值" in result.message and value in result.message
    assert calls == []


@pytest.mark.parametrize(
    ("question", "intent", "sql"),
    [
        (
            "2026-09-14 haven 的支付金额",
            {"metric": "payment_amount", "entity": None, "time": {"expr": "2026-09-14"},
             "dimensions": [], "filters": []},
            "SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
            "WHERE pt = '20260914' AND app_name = 'haven'",
        ),
        (
            "2026-09-14 渠道为 Facebook 的投放花费",
            {"metric": "ug_spend", "entity": None, "time": {"expr": "2026-09-14"},
             "dimensions": [], "filters": ["渠道为Facebook"]},
            "SELECT sum(spend) AS ug_spend FROM sitindw.dws_ug_level_stat_di "
            "WHERE pt = '20260914' AND level = 'campaign' AND channel = 'Facebook'",
        ),
        (
            "2026-09-14 ios 和安卓的支付金额",
            {"metric": "payment_amount", "entity": None, "time": {"expr": "2026-09-14"},
             "dimensions": [], "filters": ["平台为ios或安卓"]},
            "SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
            "WHERE pt = '20260914' AND platform IN ('ios','android')",
        ),
    ],
)
def test_合法字典与枚举筛选照常执行(tmp_path, question, intent, sql):
    result, calls = _run_with_sql(tmp_path, question, intent, sql)
    assert result.ok, result.message
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("model_metric", "question"),
    [
        ("pay_uv", "付费率是多少"),
        ("ug_register_uv", "新增用户多少"),
        ("user_total", "新增怎么样"),
        ("payment_amount", "这个月还行吗"),
        ("payment_amount", "Top 10"),
        ("call_revenue", "rev 多少"),
        ("ug_spend", "投放效果好不好"),
        ("daily_profit", "广告利润多少"),
        ("payment_amount", "哪个产品最赚钱"),
    ],
)
def test_未录入与模糊问法在执行前澄清零执行(tmp_path, model_metric, question):
    """准入层必须在执行前拦下：0 条 SQL，不是"查完再解释"。"""
    result, calls = _run_with_sql(
        tmp_path, question,
        {"metric": model_metric, "entity": None, "time": {"expr": "昨天"},
         "dimensions": [], "filters": []},
        "SELECT 1",
    )
    assert not result.ok and result.result is None
    assert calls == [], f"{question} 执行了 SQL"
    assert "本次没有执行取数" in result.message


# ---------------------------------------------------------------------------
# QW-04 实体原话证据（解析层）
# ---------------------------------------------------------------------------


class _ParseStub:
    def __init__(self, payload):
        self.payload = payload

    def complete(self, system, user, *, model, max_tokens=800):
        import json as _json

        return _json.dumps(self.payload, ensure_ascii=False)


def test_指标词不会被当成实体():
    from src.parse import parse_intent

    intent = parse_intent(
        "活跃",
        _ParseStub({"metric": "dau", "entity": {"type": "app", "value": "活跃"},
                    "time": {"expr": "昨天"}, "dimensions": []}),
        "stub", KnowledgeBase().cards, today=TODAY,
    )
    assert intent.entity is None


def test_追问凭空实体退回上一轮或_None():
    from src.models import EntitySlot, Intent, TimeSlot
    from src.parse import parse_followup

    previous = Intent(
        metric="payment_amount", entity=None, time=TimeSlot(expr="近7天"), dimensions=["产品"],
    )
    intent, is_followup = parse_followup(
        "那这个呢", previous,
        _ParseStub({"is_followup": True, "metric": "payment_amount",
                    "entity": {"type": "app", "value": "haven"},
                    "time": {"expr": ""}, "dimensions": None, "filters": None,
                    "query_options_changed": False}),
        "stub", KnowledgeBase().cards, today=TODAY,
    )
    assert is_followup and intent.entity is None

    previous.entity = EntitySlot(type="app", value="haven")
    inherited, _ = parse_followup(
        "那这个呢", previous,
        _ParseStub({"is_followup": True, "metric": "payment_amount",
                    "entity": {"type": "app", "value": "haven"},
                    "time": {"expr": ""}, "dimensions": None, "filters": None,
                    "query_options_changed": False}),
        "stub", KnowledgeBase().cards, today=TODAY,
    )
    assert inherited.entity is not None and inherited.entity.value == "haven"


def test_支付渠道不是广告渠道字典能拦的值(tmp_path):
    """`channel` 有两套词表：交易表的 apple pay 是合法支付渠道，不能按广告渠道拦。"""
    result, calls = _run_with_sql(
        tmp_path, "2026-09-14 只看 apple pay 渠道的退款金额",
        {"metric": "refund_amount", "entity": None, "time": {"expr": "2026-09-14"},
         "dimensions": [], "filters": ["只看 apple pay 渠道"]},
        "SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
        "WHERE pt = '20260914' AND channel = 'apple pay'",
    )
    assert result.ok, result.message
    assert len(calls) == 1


def test_广告渠道未知值仍然澄清(tmp_path):
    result, calls = _run_with_sql(
        tmp_path, "2026-09-14 渠道为女端的投放花费",
        {"metric": "ug_spend", "entity": None, "time": {"expr": "2026-09-14"},
         "dimensions": [], "filters": ["渠道为女端"]},
        "SELECT sum(spend) AS ug_spend FROM sitindw.dws_ug_level_stat_di "
        "WHERE pt = '20260914' AND level = 'campaign' AND channel = '女端'",
    )
    assert not result.ok and result.result is None
    assert "业务字典" in result.message and "女端" in result.message
    assert calls == []


# ---------------------------------------------------------------------------
# 第二轮复评的确定性回归（R2-BLK-01/03/04、R-01/R-05、QR-BLK-01/05/07/12）
# ---------------------------------------------------------------------------


def test_指标词判定是整词而不是子串(kb):
    """`ROI` 是 `android` 的子串，`女端` 是 `女端收入` 的子串——不能这样判。"""
    from src import parse

    assert not parse._metric_word("android", kb.cards)
    assert not parse._metric_word("女端", kb.cards)
    assert parse._metric_word("活跃", kb.cards)
    assert parse._metric_word("收入", kb.cards)


def test_除了iOS的正向平台筛选会被拦下():
    from src import parse
    from src.models import Intent, TimeSlot

    intent = Intent(metric="payment_amount", entity=None, time=TimeSlot(expr="昨天"),
                    filters=["平台限定为ios"])
    with pytest.raises(parse.UnderstandingError):
        parse._normalize_platform_filters(intent, "除了 iOS 以外")
    assert intent.filters == []


def test_特别想看iOS_不会被误判成排除():
    from src import parse
    from src.models import Intent, TimeSlot

    intent = Intent(metric="payment_amount", entity=None, time=TimeSlot(expr="昨天"),
                    filters=["平台限定为ios"])
    parse._normalize_platform_filters(intent, "特别想看 iOS 的支付金额")
    assert intent.filters == ["平台限定为ios"]


def test_不要iOS已有否定筛选时保留():
    from src import parse
    from src.models import Intent, TimeSlot

    intent = Intent(metric="payment_amount", entity=None, time=TimeSlot(expr="昨天"),
                    filters=["平台不为ios"])
    parse._normalize_platform_filters(intent, "不要 iOS 的支付金额")
    assert intent.filters == ["平台不为ios"]


def test_平台条件写到pay_source必须拒绝(kb):
    from src.tools.query_metric import _platform_column_error

    card = kb.match_metric("payment_amount")
    bad = ("SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
           "WHERE pt = '20260925' AND pay_source <> 'ios'")
    assert _platform_column_error("不要 iOS 的支付金额", bad, card)
    assert not _platform_column_error(
        "不要 iOS 内购的支付金额", bad, card,
    ), "明确问内购/支付来源时 pay_source 是合法列"
    good = ("SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
            "WHERE pt = '20260925' AND platform <> 'ios'")
    assert not _platform_column_error("不要 iOS 的支付金额", good, card)


def test_否定平台但SQL完全没有平台条件必须拒绝(kb):
    from src.tools.query_metric import _platform_column_error

    card = kb.match_metric("payment_amount")
    sql = ("SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
           "WHERE pt = '20260925'")
    assert _platform_column_error("不要 iOS 的支付金额", sql, card)


def test_非标准平台枚举不会被固定值误拦(kb):
    from src.tools.query_metric import _filter_value_error

    male = kb.match_metric("male_consume_coin_7d")
    pc_sql = ("SELECT sum(consume_coin) AS male_consume_coin_7d "
              "FROM sitindw.dws_male_profile_df WHERE pt = '20260925' AND platform = 'pc'")
    assert _filter_value_error(pc_sql, male, kb) == ""

    online = kb.match_metric("online_duration")
    ig_sql = ("SELECT sum(online_duration) AS online_duration "
              "FROM sitindw.dwd_social_message_di WHERE pt = '20260925' AND platform = 'IG'")
    assert _filter_value_error(ig_sql, online, kb) == ""

    payment = kb.match_metric("payment_amount")
    web_sql = ("SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
               "WHERE pt = '20260925' AND platform = 'web'")
    assert _filter_value_error(web_sql, payment, kb), "支付卡只声明 ios/android/unknown"


def test_app_name_unknown是声明过的真实取值(kb):
    from src.tools.query_metric import _filter_value_error

    card = kb.match_metric("payment_amount")
    sql = ("SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
           "WHERE pt = '20260925' AND app_name = 'unknown'")
    assert _filter_value_error(sql, card, kb) == ""
    bad = sql.replace("'unknown'", "'女端'")
    assert _filter_value_error(bad, card, kb)


def test_新增安装和新增用户支付金额不再误伤(kb):
    assert _recheck(kb, "appsflyer_install", "新增安装量是多少") == ("appsflyer_install", "")
    assert _recheck(kb, "payment_amount", "新增用户的支付金额是多少") == ("payment_amount", "")
    assert _recheck(kb, "ug_register_uv", "新增用户多少")[1]


def test_点击率和注册数没有长别名时必须澄清(kb):
    assert _recheck(kb, "video_ring_ctr", "点击率是多少")[1]
    assert _recheck(kb, "video_ring_ctr", "恋爱铃点击率是多少") == ("video_ring_ctr", "")
    assert _recheck(kb, "ug_register_uv", "注册用户数多少")[1]
    assert _recheck(kb, "ug_register_uv", "投放注册数多少") == ("ug_register_uv", "")


def test_并列第二指标补上消耗成本订单数(kb):
    for question in (
        "支付金额和成本分别是多少",
        "支付金额和消耗分别是多少",
        "支付金额和订单数分别是多少",
    ):
        terms = _parallel_terms(question, kb)
        assert len(terms) >= 2, question


def test_只说分组或只说看看的短问句要澄清(kb):
    for question in ("按渠道拆", "看看支付", "昨天的"):
        _card, error = _recheck_metric_by_alias(
            kb.match_metric("payment_amount"), question, kb, lambda *_: None,
        )
        assert error, question


def test_女端男端限定词不能被静默丢掉(kb):
    from src.tools.query_metric import _segment_qualifier_error

    assert _segment_qualifier_error("2026-09-25 女端的支付金额", kb.match_metric("payment_amount"))
    assert _segment_qualifier_error("男端的支付金额", kb.match_metric("payment_amount"))
    assert not _segment_qualifier_error("女端收入多少", kb.match_metric("pwa_female_income"))


def test_会员收入缺订阅过滤必须拒绝(kb):
    from src.tools.query_metric import _membership_filter_error

    card = kb.match_metric("payment_amount")
    sql = ("SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
           "WHERE pt = '20260925'")
    assert _membership_filter_error("会员收入多少", sql, card)
    good = sql + " AND product_type = 'subscription'"
    assert not _membership_filter_error("会员收入多少", good, card)


def test_安卓实体槽位不能被当成指标词丢掉():
    """`ROI` 是 `android` 的子串，曾经导致平台实体被静默丢弃、SQL 查全平台。"""
    from src import parse
    from src.models import EntitySlot, Intent, TimeSlot

    intent = Intent(metric="payment_amount", entity=EntitySlot(type="app", value="android"),
                    time=TimeSlot(expr="昨天"))
    parse._normalize_platform_entity(intent, "安卓的支付金额")
    assert intent.entity is None
    assert intent.filters == ["平台限定为android"]

    negative = Intent(metric="payment_amount", entity=EntitySlot(type="app", value="android"),
                      time=TimeSlot(expr="昨天"))
    with pytest.raises(parse.UnderstandingError):
        parse._normalize_platform_entity(negative, "不要安卓的支付金额")


def test_被遮住的复合词优先纠正到专用卡(kb):
    """「消息流水」被 payment_amount 遮住，但 pwa_message_revenue 拥有这个别名。"""
    assert _recheck(kb, "message_count", "消息流水多少") == ("pwa_message_revenue", "")
    assert _recheck(kb, "payment_amount", "广告流水多少") == ("af_revenue", "")


def test_追问换成安卓保留平台实体(kb):
    """中文「安卓」也是平台值的原话证据，不能按英文 needle 判成无证据丢掉。"""
    from src import parse
    from src.models import EntitySlot, Intent, TimeSlot

    intent = Intent(metric="payment_amount", entity=EntitySlot(type="platform", value="android"),
                    time=TimeSlot(expr=""))
    parse._validate_entity_evidence(intent, "换成安卓", None, kb.cards, is_followup=True)
    assert intent.entity is not None
    assert intent.entity.value == "android"


def test_未录入指标只给相近建议不倒全量目录(kb):
    from src.catalog import MetricNotRecorded

    with pytest.raises(MetricNotRecorded) as caught:
        kb.match_metric("付费率")
    message = str(caught.value)
    assert len(message) < 300
    assert "付费用户数" in message and "指标目录" in message
    assert "ab_experiment_enroll_uv" not in message


def test_你好走能力介绍不执行取数(tmp_path):
    datasource = FixtureDataSource()

    def forbidden(*_args, **_kwargs):
        pytest.fail("寒暄不该执行 SQL")

    datasource.execute = forbidden
    from src import agent

    result = agent.ask(
        "你好",
        llm=StubLLM(intent={"metric": "", "request_type": "other", "time": {"expr": ""}}),
        kb=KnowledgeBase(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok
    assert "取数" in result.message and "口径" in result.message


def test_口径问题不执行SQL(tmp_path):
    """「营收怎么算的」问的是定义，即使模型判成 data 也不能跑查询。"""
    datasource = FixtureDataSource()

    def forbidden(*_args, **_kwargs):
        pytest.fail("口径问题不该执行 SQL")

    datasource.execute = forbidden
    from src import agent

    result = agent.ask(
        "营收怎么算的",
        llm=StubLLM(intent={"metric": "payment_amount", "request_type": "data",
                            "time": {"expr": "昨天"}}),
        kb=KnowledgeBase(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok
    assert "口径" in result.message or "支付成功" in result.message


def test_没有国家语言维度时给出可理解的澄清(tmp_path):
    result = pipeline.run(
        "2026-09-12 美国和英语的日活是多少",
        llm=StubLLM(intent={"metric": "dau", "request_type": "data",
                            "entity": {"type": "country", "value": "美国"},
                            "time": {"expr": "2026-09-12"}}),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok
    assert "维度" in result.message and "country" in result.message


def test_新增量是未录入并给候选(kb):
    assert _recheck(kb, "appsflyer_install", "这个30天的新增量怎么样")[1]
    _metric, error = _recheck(kb, "appsflyer_install", "这个30天的新增量怎么样")
    assert "安装" in error or "注册" in error


def test_女端转化率给女端指标候选(kb):
    _metric, error = _recheck(kb, "payment_amount", "帮我看一下女端的转化率怎么样")
    assert "female_reply_rate" in error or "video_connect_rate" in error


def test_现在有什么模块走能力介绍而不是指标目录(tmp_path):
    from src import agent

    result = agent.ask(
        "现在有什么模块",
        llm=StubLLM(intent={"metric": "", "request_type": "knowledge",
                            "knowledge": {"kind": "metric_list"}, "time": {"expr": ""}}),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok
    assert "取数" in result.message and "口径" in result.message
    assert "已录入 262 个指标" not in result.message


def test_指标目录只列前30个(tmp_path):
    from src import agent

    result = agent.ask(
        "有哪些指标",
        llm=StubLLM(intent={"metric": "", "request_type": "knowledge",
                            "knowledge": {"kind": "metric_list"}, "time": {"expr": ""}}),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok
    assert "其余" in result.message and "指标目录" in result.message
    assert len(result.message) < 4000


def test_趋势问题强制按时间排序(tmp_path):
    """模型把 order_by 写成 metric 时，趋势问法不能被按值大小排。"""
    from src.ossie import OssieKnowledgeBase
    from tests.test_ossie import SemanticStub

    result = pipeline.run(
        "近7天支付金额趋势", structured=True,
        llm=SemanticStub({"metric": "payment_amount", "time": {"expr": "近7天"},
                          "dimensions": ["天"]}, {"order_by": "metric"}),
        kb=OssieKnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    order = result.sql.split("ORDER BY", 1)[1].split("LIMIT", 1)[0]
    assert "ASC" in order.upper()
    assert "pt" in order or "stat_date" in order


def test_无额外条件不再调模型拿plan(tmp_path):
    from tests.test_ossie import SemanticStub

    from src.models import QueryConditions

    stub = SemanticStub({"metric": "payment_amount", "time": {"expr": "昨天"}}, {"limit": 99})
    result = pipeline.run(
        "按条件查询", conditions=QueryConditions(metric="payment_amount", time="2026-09-25"),
        structured=True, llm=stub, kb=KnowledgeBase(),
        datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert stub.plan_calls == 0
    assert "LIMIT 99" not in result.sql


def test_用户质量怎么样给候选而不是指标目录(tmp_path):
    from src import agent

    result = agent.ask(
        "最近用户质量怎么样",
        llm=StubLLM(intent={"metric": "", "request_type": "knowledge",
                            "knowledge": {"kind": "metric_list"}, "time": {"expr": ""}}),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok
    assert "female_reply_rate" in result.message
    assert "已录入 262 个指标" not in result.message


def test_ios_android_unified映射到支付来源而不是渠道字典(tmp_path):
    """模型把 ios/android/unified 填成 channel 时，不应报「业务字典里没有 ios」。"""
    result = pipeline.run(
        "ios，andriod和unified最近30天的退款金额",
        llm=StubLLM(
            sql="SELECT SUM(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt >= '20260912' AND pt <= '20260925' "
                "AND pay_source IN ('ios','android','unified')",
            intent={"metric": "refund_amount",
                    "entity": {"type": "channel", "value": ["ios", "andriod", "unified"]},
                    "time": {"expr": "近7天"}, "dimensions": [], "filters": []},
        ),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert "pay_source IN" in result.sql
    assert "业务字典里没有" not in result.message


def test_有哪些app走业务字典而不是指标目录(tmp_path):
    from src import agent

    result = agent.ask(
        "现在都有哪些app，appid分别是什么",
        llm=StubLLM(intent={"metric": "", "request_type": "knowledge",
                            "knowledge": {"kind": "metric_list"}, "time": {"expr": ""}}),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok
    assert "业务字典里有" in result.message and "haven" in result.message
    assert "已录入 262 个指标" not in result.message


def test_公司主体和血缘问题明确说没有映射(tmp_path):
    from src import agent

    for q, needle in (
        ("Naya和mila对应哪个公司主体", "公司主体"),
        ("雅典娜看板中IOS内购和Android内购数据取自哪张表", "血缘"),
    ):
        result = agent.ask(
            q, llm=StubLLM(intent={"metric": "", "request_type": "knowledge",
                                   "time": {"expr": ""}}),
            kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
        )
        assert result.ok, result.message
        assert needle in result.message
        assert "已录入 262" not in result.message


def test_SQL和长订单号在时间解析前被拦下(tmp_path):
    from src import agent

    for q, needle in (
        ("SELECT * FROM sitindw.dwd_trade_waffo_settlement_di WHERE payment_date >= '2026-09-01'",
         "SQL"),
        ("请导出这个订单号1526091108402260930的明细，包含所有字段", "明细"),
    ):
        result = agent.ask(
            q, llm=StubLLM(intent={"metric": "", "request_type": "data",
                                   "time": {"expr": "2026-09"}}),
            kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
        )
        assert not result.ok or "没看懂时间" not in result.message
        assert needle in result.message


def test_点名卡片之外的原始表不执行指标(tmp_path):
    result = pipeline.run(
        "请问在unified_payment_transactions表中，provider为clink,status为success，"
        "2026年9月amount的合计为多少",
        llm=StubLLM(intent={"metric": "payment_amount", "time": {"expr": "2026-09"},
                            "dimensions": [], "filters": []}),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok
    assert "原始表" in result.message and "unified_payment_transactions" in result.message


def test_支付来源整句也能从实体值里拆出来():
    from src.models import EntitySlot
    from src.tools.query_metric import _pay_source_entity_filters

    card = KnowledgeBase().match_metric("refund_amount")
    filters = _pay_source_entity_filters(
        EntitySlot(type="channel", value="ios，andriod和unified"), card,
        "ios，andriod和unified最近30天的退款金额",
    )
    assert filters == {"pay_source": ["ios", "android", "unified"]}


def test_fixture缺表不重试三次(tmp_path):
    result = pipeline.run(
        "昨天的日活是多少",
        llm=StubLLM(
            sql="select count(distinct ssid) AS dau from sitindw.dwd_byteplus_event_hi "
                "where pt >= '2026092500' and pt <= '2026092523' "
                "and event = 'app_launch' and log_type = 'launch' "
                "and platform in ('ios', 'Android') and region = 'US' and language = 'en'",
            intent={"metric": "dau", "time": {"expr": "昨天"}, "dimensions": [], "filters": []},
        ),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok
    assert "本地样例数据缺少" in result.message
    assert "重试 3 次" not in result.message


def test_黑名单外的比率词不落普通金额卡(kb):
    """「复购率」不在已知短语表里，也不能被模型映射成支付金额执行。"""
    _metric, error = _recheck(kb, "payment_amount", "复购率是多少")
    assert error
    assert "比率" in error
    assert _recheck(kb, "refund_rate", "退款率是多少") == ("refund_rate", "")


def test_旧路径聚合金额条件不能用行级WHERE(tmp_path):
    """R-P0-01 的已复现错数：支付金额大于 1 不能写成 WHERE amount > 1。"""
    result = pipeline.run(
        "2026-09-25 支付金额大于1的金额合计",
        llm=StubLLM(
            sql="SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925' AND amount > 1",
            intent={"metric": "payment_amount", "time": {"expr": "2026-09-25"},
                    "dimensions": [], "filters": []},
        ),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok
    assert "HAVING" in result.message


def test_旧路径聚合金额条件写HAVING正常执行(tmp_path):
    result = pipeline.run(
        "2026-09-25 支付金额大于1的金额合计",
        llm=StubLLM(
            sql="SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925' HAVING sum(amount) > 1",
            intent={"metric": "payment_amount", "time": {"expr": "2026-09-25"},
                    "dimensions": [], "filters": []},
        ),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
