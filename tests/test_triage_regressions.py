"""2026-12-09 triage 的回归用例：只有复现过才写的静默错数。

每个用例对应一个已确认缺陷（QH-01 ～ QH-10）。这些错误的共同点是 SQL 合法、
数字看着正常、界面无异常，但答的不是用户问的东西，所以必须用确定性断言钉住。
"""

from __future__ import annotations

import pytest

from src.kb import KnowledgeBase
from src.tools.query_metric import (
    _metrics_in_text,
    _parallel_metrics,
    _parallel_terms,
    _recheck_metric_by_alias,
)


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
