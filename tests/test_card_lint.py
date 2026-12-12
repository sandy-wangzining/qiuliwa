"""卡片 schema-aware lint 的回归。

现有校验各管一段（关联规则、护栏片段、维度名字），但都不核对
`compute.expression` / `component.value` / 过滤条件里的列是否存在于来源表。
`sum(amout)` 这种拼写错误能一路通过 `validate_card()` 与护栏，只有线上执行才报错。
"""

from __future__ import annotations

import pytest

from src import multitable
from src.card_lint import lint_card, lint_cards
from src.kb import KnowledgeBase
from src.models import EntityColumn


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase()


def _card(kb: KnowledgeBase, metric: str):
    return next(card for card in kb.cards if card.metric == metric)


def test_全量卡片没有未知列引用(kb):
    """当前 262 张卡片应当 0 问题；新增卡片若写错列，这条会列出指标与未知列。"""
    assert kb.cards
    assert lint_cards(kb) == {}


def test_多表分量拼错列会被报出(kb):
    """复现缺口：`daily_profit` 的 pay 分量写成 sum(amout)。

    `multitable.validate_card()` 只管关联规则，返回空；lint 要抓出 `amout`。
    """
    card = _card(kb, "daily_profit")
    components = [
        component.model_copy(update={"value": "sum(amout)"})
        if component.key == "pay" else component
        for component in card.components
    ]
    broken = card.model_copy(update={"components": components})

    assert multitable.validate_card(broken, kb) == [], "现有校验确实放过这种错误"
    problems = lint_card(broken, kb)
    assert any("分量 pay.value" in problem and "amout" in problem for problem in problems), problems


def test_required_filters_列不存在会被报出(kb):
    card = _card(kb, "payment_amount")
    broken = card.model_copy(update={"required_filters": ["currency_code = 'USD'"]})

    problems = lint_card(broken, kb)
    assert any("required_filters" in problem and "currency_code" in problem for problem in problems), problems


def test_blocked_filters_键不存在会被报出(kb):
    card = _card(kb, "ug_spend")
    broken = card.model_copy(update={"blocked_filters": {"curency": "拼错的列名"}})

    problems = lint_card(broken, kb)
    assert any("blocked_filters" in problem and "curency" in problem for problem in problems), problems


def test_多表_compute_引用不存在的分量_key_会被报出(kb):
    card = _card(kb, "daily_profit")
    expression = "coalesce(pay, 0) - coalesce(refund, 0) - coalesce(paay, 0)"
    broken = card.model_copy(
        update={"compute": card.compute.model_copy(update={"expression": expression})}
    )

    problems = lint_card(broken, kb)
    assert any("compute.expression" in problem and "paay" in problem for problem in problems), problems


def test_计算维度表达式拼错列会被报出(kb):
    card = _card(kb, "payment_amount")
    broken = card.model_copy(
        update={
            "entity_columns": [
                EntityColumn(
                    name="金额档",
                    expression="case when amout >= 50 then 'high' else 'low' end",
                )
            ]
        }
    )

    problems = lint_card(broken, kb)
    assert any("维度 金额档" in problem and "amout" in problem for problem in problems), problems


def test_日期占位符按确定日期渲染(kb):
    """`last_visit_date = '{date}'` 不能因为占位符解析失败被误报。

    dau 已改成埋点事件表（不带 {date} 占位符），这里用一张合成卡片继续钉住
    lint 的日期占位符处理，不依赖某张具体指标卡。
    """
    base = _card(kb, "dau")
    card = base.model_copy(update={
        "source_table": "sitindw.dws_user_active_profile_df",
        "compute": base.compute.model_copy(
            update={"expression": "count(distinct user_id) AS dau"}
        ),
        "required_filters": ["last_visit_date = '{date}'（必须锁当天）"],
        "partition": base.partition.model_copy(update={"format": "yyyymmdd"}),
        "entity_columns": [],
    })
    assert any("{date}" in fragment for fragment in card.required_filters)
    assert lint_card(card, kb) == []


def test_lint_不执行SQL也不联网(kb, monkeypatch):
    """纯函数：只看卡片与表结构缓存，不建数据库连接、不发网络请求。"""

    def boom(*args, **kwargs):
        raise AssertionError("lint 不该建连接或发网络请求")

    import socket
    import sqlite3

    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(sqlite3, "connect", boom)
    assert lint_cards(kb) == {}
