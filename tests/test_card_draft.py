"""指标卡片起草工具：`verify` 这一关。

`verify` 是"起草结果能不能落盘"的唯一闸门——它复用运行时那套校验，所以它认可的
结果取数时一定加载得起来。反过来说，它**误报**的代价同样真实：维护者看到一栏
假问题，读几次之后就不再读这一栏了，真问题跟着一起被无视。
"""

from __future__ import annotations

import pytest

from src import card_draft
from src.kb import KnowledgeBase
from src.models import ColumnSchema, MetricCard, TableSchema


def _卡片(metric: str, domain: str = "sitin") -> MetricCard:
    return MetricCard(
        metric=metric,
        domain=domain,
        definition="一句话口径",
        layer="DWD",
        source_table="sitindw.dwd_social_call_di",
        compute={"expression": "sum(call_revenue)"},
    )


def _表(name: str, *columns: str) -> TableSchema:
    return TableSchema(
        name=name, columns=[ColumnSchema(name=c, type="string") for c in columns]
    )


@pytest.fixture
def kb() -> KnowledgeBase:
    """两张表的多表场景：`app_id` 只在维表里——真实卡片的形状就是这样。"""
    return KnowledgeBase(
        cards=[_卡片("call_revenue")],
        schema={
            "dwd_social_call_di": _表("dwd_social_call_di", "pt", "call_revenue"),
            "dim_pub_app_df": _表("dim_pub_app_df", "pt", "app_id", "app_name"),
        },
    )


def _多表草稿() -> dict:
    return {
        "metric": "call_roas",
        "definition": "通话收入 / 投放花费",
        "layer": "DWD",
        "components": [
            {"key": "revenue", "table": "sitindw.dwd_social_call_di", "value": "sum(call_revenue)"},
            {"key": "app", "table": "sitindw.dim_pub_app_df", "value": "count(distinct app_id)"},
        ],
        "join": {"type": "left", "pre_aggregate": True, "keys": ["pt"]},
        "compute": {"expression": "revenue / app"},
        "entity_columns": [{"name": "app_id", "desc": "应用"}],
    }


SQL = (
    "select a.pt, sum(a.call_revenue) / count(distinct b.app_id) as call_roas "
    "from sitindw.dwd_social_call_di a "
    "left join sitindw.dim_pub_app_df b on a.pt = b.pt "
    "where a.pt = '{partition}' group by a.pt"
)


# ---------------------------------------------------------------------------
# 维度校验：至少有一张表有
# ---------------------------------------------------------------------------


def test_多表卡片的维度只要有一张表有就算过(kb):
    """`app_id` 存在于维表 dim_pub_app_df，事实表 dwd_social_call_di 里没有这一列。

    维度是 join 出来的宽表上的列，按"每张表都要有"判等于把单表卡片的规则套到多表上
    ——每张多表卡片都恒定报一条假问题。
    """
    problems = card_draft.verify(_多表草稿(), kb, SQL)

    assert not [p for p in problems if "app_id" in p], f"维度误报：{problems}"


def test_哪张表都没有的维度照样要报(kb):
    """放宽成"至少一张表有"不能变成"不查了"——模型编的维度要到运行时才炸，
    而那时用户拿到的是"重试仍未成功"。"""
    data = _多表草稿()
    data["entity_columns"] = [{"name": "not_a_column", "desc": "模型编的"}]

    problems = card_draft.verify(data, kb, SQL)

    assert any("not_a_column" in p and "都不存在" in p for p in problems), problems


# ---------------------------------------------------------------------------
# metric 名：格式 + 查重
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["付费率", "PayRate", "1st_rate", "pay-rate", "pay rate", ""])
def test_metric_名不合法要报出来(kb, bad):
    """标题只写中文时 `_metric_name_from_title` 返回空，prompt 于是明确授权模型自己起名。

    而这个名字以前没人看：它会被写进卡片，取数时按名字**精确匹配**——
    名字不是 snake_case 英文标识，用户说法和卡片名就对不上。
    """
    data = _多表草稿()
    data["metric"] = bad

    problems = card_draft.verify(data, kb, SQL)

    assert any("不合法" in p for p in problems), problems


def test_metric_名和已有卡片重名要报出来(kb):
    """重名时 `KnowledgeBase.match_metric` 返回**第一张**匹配的卡片——
    用户问 X 拿到的是 Y 的数，全程静默（界面上完全看不出来）。

    这条进"人工核对"那一栏：叫什么名字是口径的一部分，工具不替维护者改名。
    """
    data = _多表草稿()
    data["metric"] = "call_revenue"  # kb.cards 里已经有这张卡片

    problems = card_draft.verify(data, kb, SQL)

    assert any("重名" in p for p in problems), problems


def test_干净的草稿不报问题(kb):
    """这一栏只要还有一条假问题，维护者就会整栏无视——先保证干净的草稿是全绿的。"""
    assert card_draft.verify(_多表草稿(), kb, SQL) == []


# ---------------------------------------------------------------------------
# 入口：知识库读不出来
# ---------------------------------------------------------------------------


def test_知识库读不出来时报_跑不起来_而不是甩栈(monkeypatch, capsys):
    """正在编辑 knowledge/metrics/*.md 时跑这个工具，正是它最常见的用法时机。

    卡片写坏了的线索是"哪个文件、哪里没闭合"，不是四十行调用链。
    """
    from src.kb import KnowledgeBaseError

    def boom():
        raise KnowledgeBaseError("卡片文件 sitin.md 读不出来：yaml 代码块没有闭合（缺一个 ```）")

    monkeypatch.setattr(card_draft, "KnowledgeBase", boom)

    code = card_draft.main([])

    captured = capsys.readouterr()
    assert code == 1, "跑不起来要返回非零退出码"
    assert "跑不起来" in captured.err
    assert "没有闭合" in captured.err, "原始错因要留着，它才是修复线索"
