"""多表指标的 SQL 拼装。

多表指标和单表指标是两条不同的路：单表让模型写 SQL、护栏核对；
多表由代码拼装。所以这里测的不是「生成得对不对」，而是**拼装规则有没有被守住**——
关联键一个不少、左右表顺序不变、列名都限定了别名、过滤条件都在。
这些规则每一条都对应一种「跑通了但数不对」，而那种错误界面上看不出来。
"""

from __future__ import annotations

import copy

import pytest

from src import multitable
from src.datasource import FixtureDataSource
from src.guard import check_sql
from src.kb import KnowledgeBase
from src.models import ComputeSpec, JoinSpec, MetricCard, MetricComponent


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase()


@pytest.fixture
def refund_rate(kb):
    return kb.match_metric("退款率")


# ---------------------------------------------------------------------------
# 卡片形态
# ---------------------------------------------------------------------------


def test_退款率是多表卡片(refund_rate):
    assert refund_rate.is_multi_table
    assert len(refund_rate.components) == 2
    assert refund_rate.tables == [
        "sitindw.dwd_trade_refund_di",
        "sitindw.dwd_trade_payment_di",
    ]


def test_单表卡片不认成多表(kb):
    card = kb.match_metric("支付金额")
    assert not card.is_multi_table
    assert card.tables == [card.source_table]


def test_source_table_和_components_互斥():
    """写混了要当场报错，而不是运行时才发现两张表都没用上。"""
    with pytest.raises(ValueError, match="只能有一个"):
        MetricCard(
            metric="bad",
            definition="x",
            layer="DWD",
            source_table="sitindw.dwd_trade_payment_di",
            components=[MetricComponent(key="a", table="t", value="sum(x)")],
            join=JoinSpec(),
            compute=ComputeSpec(expression="a"),
        )


def test_多表卡片必须声明_join():
    with pytest.raises(ValueError, match="必须声明 join"):
        MetricCard(
            metric="bad",
            definition="x",
            layer="DWD",
            components=[
                MetricComponent(key="a", table="t1", value="sum(x)"),
                MetricComponent(key="b", table="t2", value="sum(y)"),
            ],
            compute=ComputeSpec(expression="a / b"),
        )


def test_分量_key_必须是合法标识符():
    """key 会变成 SQL 列别名，中文或带横线会直接语法错。"""
    with pytest.raises(ValueError, match="snake_case"):
        MetricComponent(key="退款金额", table="t", value="sum(x)")


# ---------------------------------------------------------------------------
# 拼装规则
# ---------------------------------------------------------------------------


def test_两张表都出现在_sql_里(refund_rate, kb):
    sql = multitable.build_sql(refund_rate, "pt = '20260925'", kb)
    assert "sitindw.dwd_trade_refund_di" in sql
    assert "sitindw.dwd_trade_payment_di" in sql


def test_每个分量都带上了分区过滤(refund_rate, kb):
    """两边必须落在同一个分区区间上。

    只有一个子查询带分区，另一边就是全表扫描——既烧钱，算出来的比率也是
    「今天的分子比有史以来的分母」。
    """
    sql = multitable.build_sql(refund_rate, "pt = '20260925'", kb)
    assert sql.count("pt = '20260925'") == len(refund_rate.components)


def test_求和类先聚合再关联(refund_rate, kb):
    """pre_aggregate=True 时聚合必须发生在子查询里。

    如果模型写成明细 JOIN，退款表一笔支付对上多笔退款会让 sum 放大，
    金额翻几倍而结果看着正常——这是这张卡片最危险的失败方式。
    """
    sql = multitable.build_sql(refund_rate, "pt = '20260925'", kb)
    assert "GROUP BY pt) t1" in sql
    assert "GROUP BY pt) t2" in sql
    # 每个分量各一个 GROUP BY，外层不能再有——子查询已经聚合成一行了。
    # 外层再来一次等于对聚合结果再聚合，sum 会变成 sum(sum)。
    assert sql.count("GROUP BY") == len(refund_rate.components)


def test_关联键完整出现在_on_子句里(kb):
    """漏一个关联键就退化成多对多，人数或金额成倍虚高。"""
    card = _detail_card(kb)
    sql = multitable.build_sql(card, "pt = '20260925'", kb)
    assert "ON t1.pt = t2.pt AND t1.user_id = t2.user_id" in sql


def test_明细关联时列名限定到表别名(kb):
    """关联后两张表都有 user_id，不限定就是 ambiguous column。"""
    sql = multitable.build_sql(_detail_card(kb), "pt = '20260925'", kb)
    assert "count(distinct t1.user_id)" in sql
    assert "count(distinct t2.user_id)" in sql


def test_明细关联按产出维度分组而不是按关联键(kb):
    """user_id 参与对齐，但不该出现在结果里——按用户分组没人要看。"""
    sql = multitable.build_sql(_detail_card(kb), "pt = '20260925'", kb)
    assert "GROUP BY t1.pt" in sql
    assert "GROUP BY t1.pt, " not in sql


def test_extra_keys_不产出(kb):
    card = _detail_card(kb)
    assert multitable.output_dimensions(card) == ["pt"]


def test_左表顺序恒为第一个分量(kb):
    """左右表顺序是口径的一部分。

    角色CTR 那类指标换成「点过的人」当左表，分母就只剩点过的人，CTR 直接 100%。
    """
    card = _detail_card(kb)
    sql = multitable.build_sql(card, "pt = '20260925'", kb)
    left, right = sql.split("LEFT JOIN", 1)
    # 第一个分量在左表位置，第二个在 JOIN 之后
    assert "platform = 'ios'" in left
    assert "platform = 'android'" in right
    # 左表拿 t1 别名、右表拿 t2，ON 里也是 t1 在左——反过来等价于换了口径
    assert ") t1" in left
    assert ") t2 ON" in right
    assert "ON t1.pt = t2.pt" in right


def test_度量列用指标名做别名(refund_rate, kb):
    """interpret 靠列名认出哪一列是度量，别名写错会取到分子或分母。"""
    sql = multitable.build_sql(refund_rate, "pt = '20260925'", kb)
    assert f"AS {refund_rate.metric}" in sql


def test_生成的_sql_能过护栏(refund_rate, kb):
    sql = multitable.build_sql(refund_rate, "pt = '20260925'", kb)
    verdict = check_sql(
        sql,
        kb.allowed_table_names(),
        partition_key="pt",
        required_filters=multitable.declared_filters(refund_rate),
        partition_range=("20260925", "20260925"),
    )
    assert verdict.ok, verdict.reason


def test_口径过滤会搬运给护栏(kb):
    """多表卡片的过滤写在分量上，护栏只认 required_filters，得搬一次。

    不能因为「SQL 是代码生成的」就省掉这道核对——那是把保险丝拆了因为「反正不会短路」。
    """
    card = _detail_card(kb)
    assert multitable.declared_filters(card) == ["platform = 'ios'", "platform = 'android'"]


def test_单表卡片的过滤原样透传(kb):
    card = kb.match_metric("通话收入")
    assert multitable.declared_filters(card) == card.required_filters


# ---------------------------------------------------------------------------
# 校验器
# ---------------------------------------------------------------------------


def test_真卡片校验通过(refund_rate, kb):
    assert multitable.validate_card(refund_rate, kb) == []


def test_同一张表相同过滤会报错(kb):
    """两个分量算的是同一个值，比值恒等于 1——安静地返回 1，不报错、不告警。"""
    card = _detail_card(kb)
    card.components[1].filters = ["platform = 'ios'"]  # 和第一个分量重复
    problems = multitable.validate_card(card, kb)
    assert any("恒等于 1" in problem for problem in problems)


def test_引用不存在的分量会报错(kb):
    card = _detail_card(kb)
    card.compute = ComputeSpec(expression="ios / nonexistent")
    problems = multitable.validate_card(card, kb)
    assert any("不存在的分量" in problem for problem in problems)


def test_定义了没用的分量会报错(kb):
    card = _detail_card(kb)
    card.compute = ComputeSpec(expression="ios / ios")
    problems = multitable.validate_card(card, kb)
    assert any("没在 compute" in problem for problem in problems)


def test_关联键不存在会报错(kb):
    card = _detail_card(kb)
    card.join.keys = ["pt", "no_such_column"]
    problems = multitable.validate_card(card, kb)
    assert any("no_such_column" in problem for problem in problems)


def test_单表卡片不做多表校验(kb):
    assert multitable.validate_card(kb.match_metric("支付金额"), kb) == []


# ---------------------------------------------------------------------------
# 全外连接：某天只有一边有数据时，那天的度量不能丢
# ---------------------------------------------------------------------------


def test_全外连接取第一个非空的关联键(refund_rate, kb):
    """`full` 关联下写 `t1.pt` 会让缺一边的那天掉进 NULL 分组。"""
    sql = multitable.build_sql(refund_rate, "pt = '20260915'", kb, time_grain="month")
    assert "coalesce(t1.pt, t2.pt) AS pt" in sql


def test_全外连接缺一边时月度合计仍然完整(refund_rate, kb):
    """真执行：退款表少一天时，那天的支付额不能从月度合计里消失。

    严重性实测（9/15 只有支付、没有退款）：
      修复前 月度 payment 少算 3051.81（掉进 NaN 月那行），比率高估 7%
      修复后 月度 payment == 全量合计
    这是纯语义错——SQL 语法合法、执行成功、**护栏也拦不住**（两个子查询里
    都有 `pt = ...`，绑定检查照样通过），只能靠 SQL 形状本身防住。
    """
    ds = FixtureDataSource()
    ds.execute("SELECT count(*) FROM dwd_trade_refund_di")  # 触发加载
    with ds._lock:  # 造出「那天退款表没有数据」
        ds._conn.execute("DELETE FROM dwd_trade_refund_di WHERE pt = '20260915'")

    sql = multitable.build_sql(
        refund_rate, "pt >= '20260901' AND pt <= '20260930'", kb, time_grain="month"
    )
    df = ds.execute(sql)

    assert len(df) == 1, "缺一边的那天不该单独占一行（更不该是一行 NULL）"
    expected_payment = ds.execute("SELECT sum(amount) AS v FROM dwd_trade_payment_di").iloc[0]["v"]
    expected_refund = ds.execute("SELECT sum(amount) AS v FROM dwd_trade_refund_di").iloc[0]["v"]
    assert df.iloc[0]["payment"] == pytest.approx(expected_payment)
    assert df.iloc[0]["refund"] == pytest.approx(expected_refund)
    assert df.iloc[0]["refund_rate"] == pytest.approx(
        df.iloc[0]["refund"] / df.iloc[0]["payment"], rel=1e-9
    )


def test_左连接不需要_coalesce(kb):
    """left / inner 的左表恒定有值，加了 coalesce 只是白改 SQL。

    护栏与对照测试都依赖 SQL 的确定性——不该动的形状就别动。
    """
    left = copy.deepcopy(kb.match_metric("退款率"))  # 别改到 kb 里的那张卡（module 级 fixture）
    left.join.type = "left"
    sql = multitable.build_sql(left, "pt = '20260915'", kb)
    # 关联键不能用 coalesce（左表恒定有值）；度量里的 coalesce(refund, 0) 是退款率
    # 卡片自己的口径（全外连接可能缺退款），不要一起判掉。
    assert "coalesce(t1.pt" not in sql
    assert "t1.pt AS pt" in sql


# ---------------------------------------------------------------------------


def _detail_card(kb: KnowledgeBase) -> MetricCard:
    """明细关联的样例：同一张表取两个平台，按用户对齐后比人数。

    结构照抄角色CTR——分母分子来自同一张表、靠 filters 区分，
    关联键里带 user_id 保证用户级对齐。
    """
    return MetricCard(
        metric="synthetic_platform_ratio",
        definition="测试用：ios 付费人数 / android 付费人数",
        layer="DWD",
        partition={"key": "pt", "format": "yyyymmdd", "timezone": "America/New_York"},
        components=[
            MetricComponent(
                key="ios",
                table="sitindw.dwd_trade_payment_di",
                value="count(distinct user_id)",
                filters=["platform = 'ios'"],
            ),
            MetricComponent(
                key="android",
                table="sitindw.dwd_trade_payment_di",
                value="count(distinct user_id)",
                filters=["platform = 'android'"],
            ),
        ],
        join=JoinSpec(
            type="left",
            pre_aggregate=False,
            keys=["pt"],
            extra_keys=["user_id"],
        ),
        compute=ComputeSpec(expression="ios / android"),
        owner="test",
        caveats=["测试卡片"],
    )


# ---------------------------------------------------------------------------
# A3 明细去重卡的「整体值」不能按天相加
# ---------------------------------------------------------------------------


def test_明细去重卡的比率不给按天相加的假整体值(kb):
    """同人群样例：连续两天分母是同一组 10 人、分子每天 5 人且不重合。

    按天相加得 0.5（headline 以前就这么写），整段去重真值是 1。
    两者不一致，而 0.5 看着完全正常——所以明细去重卡只能给逐行值。
    """
    from src import interpret
    from src.datasource import to_query_result
    from src.tools.query_metric import _ratio_hint

    card = _detail_card(kb)
    ds = FixtureDataSource()
    clause = "pt >= '20260912' AND pt <= '20260913'"
    sql = multitable.build_sql(card, clause, kb)
    result = to_query_result(
        ds.execute(sql), sql, "sitindw.dwd_trade_payment_di", "20260912~20260913"
    )

    is_ratio, columns = _ratio_hint(card, result)
    assert is_ratio is True
    assert columns is None, "明细关联拿不到真正的全区间分子/分母，不能给 sum/sum"
    headline = interpret.build_headline(
        result, card.definition, card.metric, is_ratio, columns
    )
    assert "整体" not in headline, headline
    assert "逐行如下" in headline


def test_预聚合求和卡的合计照常给(kb):
    """反向：pre_aggregate=True 的求和卡，跨行相加就是对的，不能被这条误伤。"""
    from src import interpret
    from src.datasource import to_query_result
    from src.tools.query_metric import _ratio_hint

    card = copy.deepcopy(kb.match_metric("退款率"))
    card.join.pre_aggregate = True
    ds = FixtureDataSource()
    clause = "pt >= '20260912' AND pt <= '20260914'"
    sql = multitable.build_sql(card, clause, kb)
    result = to_query_result(
        ds.execute(sql), sql, "退款率", "20260912~20260914"
    )
    is_ratio, columns = _ratio_hint(card, result)
    assert is_ratio and columns is not None
    headline = interpret.build_headline(
        result, card.definition, card.metric, is_ratio, columns
    )
    assert "整体" in headline and "逐行如下" not in headline


# ---------------------------------------------------------------------------
# A6 分量过滤里的日期占位符必须和护栏共用同一份渲染
# ---------------------------------------------------------------------------


def test_分量过滤的日期占位符在拼装时渲染(kb):
    from src.guard import check_sql
    from src.tools.query_metric import _date_anchored_card

    card = _detail_card(kb)
    card.components[0].filters = [
        "platform = 'ios'",
        "pay_time >= '{date}'",
        "pay_time <= '{date_compact}'",
    ]
    card.components[1].filters = ["platform = 'android'", "pay_time >= '{date}'"]
    clause = "pt = '20260925'"
    sql = multitable.build_sql(card, clause, kb)

    assert "{date" not in sql, "占位符留在 SQL 里，执行时会变成语法/语义错误"
    assert "2026-09-25" in sql and "20260925" in sql

    verdict = check_sql(
        sql,
        kb.allowed_table_names(),
        partition_key="pt",
        required_filters=multitable.declared_filters(card, clause),
        partition_range=("20260925", "20260925"),
        provenance="assembled",
    )
    assert verdict.ok, verdict.reason

    # 跨天时按「日期锚定」拒绝——判据必须覆盖 components[].filters
    assert _date_anchored_card(card) is True
