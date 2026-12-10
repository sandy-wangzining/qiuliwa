"""多表金额卡的按产品取数与去重边界（设计 A / B / C 的 SQL 层对账）。

合成反例放在临时 fixture 目录（两张同名 CSV + partitions.json），每个测试
独立初始化 `FixtureDataSource(fixture_dir=…)`；金额卡按产品对账用仓库自带
fixture，参考值直接跑设计文档里的合流 SQL，不走被测的 JOIN 与公式渲染。
"""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from src import interpret, multitable
from src.datasource import FixtureDataSource, to_query_result
from src.kb import KnowledgeBase
from src.models import (ComputeSpec, EntityColumn, JoinSpec, MetricCard,
                        MetricComponent, QueryConditions, QueryPlan, QueryResult)
from src.ossie import OssieKnowledgeBase
from src.tools.query_metric import _ratio_hint

PAY_COLUMNS = [
    "record_id", "order_id", "user_id", "app_name", "platform", "product_id",
    "product_type", "pay_source", "channel", "pay_method", "currency", "amount",
    "is_new_user", "pay_time", "pt",
]
REFUND_COLUMNS = [
    "record_id", "order_id", "user_id", "app_name", "platform", "product_id",
    "product_type", "pay_source", "channel", "pay_method", "currency", "amount",
    "is_new_user", "refund_time", "pt",
]


def _trade_fixture(
    tmp_path: Path,
    payments: list[list],
    refunds: list[list],
    ready: dict[str, list[str]],
) -> Path:
    """在临时目录写两张交易表 CSV 和 partitions.json，返回该目录。"""
    directory = tmp_path / "fixtures"
    directory.mkdir()
    for name, columns, rows in [
        ("dwd_trade_payment_di", PAY_COLUMNS, payments),
        ("dwd_trade_refund_di", REFUND_COLUMNS, refunds),
    ]:
        with (directory / f"{name}.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(columns)
            writer.writerows(rows)
    (directory / "partitions.json").write_text(json.dumps(ready), encoding="utf-8")
    return directory


def _row(user, amount, pt, app="haven", pay_index=0):
    """一行支付 / 退款明细的最小可写形态（其余列给占位值）。"""
    time = f"{pt[:4]}-{pt[4:6]}-{pt[6:]} 10:00:00"
    return [
        f"r{pay_index}-{pt}-{user}", f"o{pay_index}-{pt}-{user}", user, app,
        "android", "p1", "t", "src", "google pay", "m", "USD", amount, 0, time, pt,
    ]


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase()


@pytest.fixture(scope="module")
def ossie_kb() -> OssieKnowledgeBase:
    return OssieKnowledgeBase()


# ---------------------------------------------------------------------------
# §2 共享的可加性判定：只认普通顶层 SUM(物理列)
# ---------------------------------------------------------------------------


def test_普通求和分量可二次汇总():
    assert multitable.component_additivity(
        MetricComponent(key="pay", table="t", value="sum(amount)")
    ) == (True, "")


def test_去重计数分量不可二次汇总():
    addable, reason = multitable.component_additivity(
        MetricComponent(key="uv", table="t", value="count(distinct user_id)")
    )
    assert not addable and "不是普通求和" in reason


def test_sum_distinct_不可二次汇总():
    assert not multitable.component_additivity(
        MetricComponent(key="uv", table="t", value="sum(distinct amount)")
    )[0]


def test_平均值不可二次汇总():
    assert not multitable.component_additivity(
        MetricComponent(key="avg", table="t", value="avg(amount)")
    )[0]


def test_无法解析的表达式不可二次汇总():
    assert not multitable.component_additivity(
        MetricComponent(key="x", table="t", value="sum(amount) over (order by pt)")
    )[0]


def test_count1与count星号可二次汇总():
    """B-O4：互斥分区上的行数可以直接相加，count(1) / COUNT(*) 是可加计数。"""
    for expression in ("count(1) AS refund_count", "COUNT(*) AS cnt", "count( 1 )"):
        addable, reason = multitable.expression_additivity(expression)
        assert addable, (expression, reason)
    assert multitable.metric_row_additivity(KnowledgeBase().match_metric("退款笔数"))[0]


def test_count_distinct与count列不可二次汇总():
    """对照：去重计数和未证实的 count(列) 仍判不可加，宁可只给逐日。"""
    for expression in (
        "count(distinct user_id) AS uv",
        "COUNT(DISTINCT user_id)",
        "count(user_id) AS cnt",
        "count(1) filter (where status = 'PAID') AS paid",
    ):
        addable, reason = multitable.expression_additivity(expression)
        assert not addable, (expression, reason)
    assert "不是普通求和" in multitable.expression_additivity(
        "count(distinct user_id)"
    )[1]


# ---------------------------------------------------------------------------
# A 日去重：逐日可查、粗粒度拒绝、摘要不给假整体
# ---------------------------------------------------------------------------


@pytest.fixture
def dedup_fixture(tmp_path):
    """两个支付日、共 4 名不同付费者，u1 两天各有退款。

    逐日 (refund_uv, pay_uv, rate) = (1,1,1) 与 (1,3,1/3)；整段去重为 1/4=25%，
    日人数二次求和为 2/4=50%——两者都不是日序列的「整体」。
    """
    payments = [
        _row("u1", 1.0, "20260921", pay_index=1),
        _row("u1", 2.0, "20260921", pay_index=2),
        _row("u2", 1.0, "20260922", pay_index=1),
        _row("u3", 1.0, "20260922", pay_index=2),
        _row("u4", 1.0, "20260922", pay_index=3),
    ]
    refunds = [
        _row("u1", 0.5, "20260921", pay_index=1),
        _row("u1", 0.5, "20260921", pay_index=2),
        _row("u1", 0.5, "20260922", pay_index=1),
    ]
    ready = {
        "dwd_trade_payment_di": ["20260921", "20260922"],
        "dwd_trade_refund_di": ["20260921", "20260922"],
    }
    return _trade_fixture(tmp_path, payments, refunds, ready)


def test_退款用户率_显式按天返回两行逐日值(dedup_fixture, ossie_kb):
    card = ossie_kb.match_metric("退款用户率")
    ds = FixtureDataSource(fixture_dir=dedup_fixture)
    clause = "pt >= '20260921' AND pt <= '20260922'"
    sql = multitable.build_multi(card, clause, ossie_kb, time_grain="day").sql
    got = ds.execute(sql)
    assert list(got.columns) == ["stat_date", "refund_uv", "pay_uv", "refund_user_rate"]
    assert len(got) == 2
    first, second = got.iloc[0], got.iloc[1]
    # pt 在 fixture 里是整数列，比较时统一成字符串日期。
    assert (str(int(first.stat_date)), first.refund_uv, first.pay_uv) == ("20260921", 1, 1)
    assert first.refund_user_rate == pytest.approx(1.0)
    assert (str(int(second.stat_date)), second.refund_uv, second.pay_uv) == ("20260922", 1, 3)
    assert second.refund_user_rate == pytest.approx(1 / 3)


def test_退款用户率_跨周期粒度一律拒绝且给逐日原因(dedup_fixture, ossie_kb):
    card = ossie_kb.match_metric("退款用户率")
    clause = "pt >= '20260921' AND pt <= '20260922'"
    for grain in ("week", "month", "quarter", "year"):
        with pytest.raises(ValueError) as error:
            multitable.build_multi(card, clause, ossie_kb, time_grain=grain)
        message = str(error.value)
        assert "只能逐日" in message and "重新去重" in message, message


def test_退款用户率_多行摘要不给按天相加的假整体(dedup_fixture, ossie_kb):
    """SQL 与摘要读同一判定：即使摘要降级，也不能写出整体值。"""
    card = ossie_kb.match_metric("退款用户率")
    ds = FixtureDataSource(fixture_dir=dedup_fixture)
    clause = "pt >= '20260921' AND pt <= '20260922'"
    sql = multitable.build_multi(card, clause, ossie_kb, time_grain="day").sql
    result = to_query_result(
        ds.execute(sql), sql, "sitindw.dwd_trade_payment_di", "20260921~20260922"
    )
    is_ratio, columns = _ratio_hint(card, result)
    assert is_ratio is True
    assert columns is None, "预聚合去重卡拿不到真正的整段分子分母，不能给 sum/sum"
    headline = interpret.build_headline(
        result, card.definition, card.metric, is_ratio, columns
    )
    assert "整体" not in headline, headline
    assert "逐行如下" in headline
    # 独立整段真值 1/4：与逐行 (1,1,1)、(1,3,1/3) 不是同一个数。
    whole = ds.execute(
        "SELECT 1.0 * (SELECT count(DISTINCT user_id) FROM dwd_trade_refund_di "
        "WHERE pt BETWEEN '20260921' AND '20260922') / "
        "(SELECT count(DISTINCT user_id) FROM dwd_trade_payment_di "
        "WHERE pt BETWEEN '20260921' AND '20260922') AS rate"
    ).iloc[0]["rate"]
    assert whole == pytest.approx(0.25)
    assert pytest.approx(whole) != (1 + 1) / (1 + 3)  # 日人数加总 50% ≠ 25%


# ---------------------------------------------------------------------------
# Q3 / Q5：产出维度含产品（pt + app_name）的明细去重卡
# ---------------------------------------------------------------------------


def _detail_product_card() -> MetricCard:
    """明细关联 + 产品产出维度：键 pt + app_name、extra user_id，两侧去重计数。

    与 Q5 复现同构：左表付费用户、右表退款用户，LEFT JOIN 按
    pt + app_name + user_id 对齐，两侧分量都是 count(distinct user_id)。
    通过 validate_card（结构层），但**不可**按产品独立聚合。
    """
    return MetricCard(
        metric="detail_product_refund_rate",
        aliases=["明细关联退款用户率"],
        definition="测试用：同产品退款用户数 / 付费用户数（明细关联，同日口径）",
        layer="DWD",
        partition={"key": "pt", "format": "yyyymmdd", "timezone": "America/New_York"},
        components=[
            MetricComponent(
                key="pay_uv",
                table="sitindw.dwd_trade_payment_di",
                value="count(distinct user_id)",
                metric_ref="pay_uv",
            ),
            MetricComponent(
                key="refund_uv",
                table="sitindw.dwd_trade_refund_di",
                value="count(distinct user_id)",
                metric_ref="refund_uv",
            ),
        ],
        join=JoinSpec(
            type="left", pre_aggregate=False, keys=["pt", "app_name"], extra_keys=["user_id"],
        ),
        compute=ComputeSpec(expression="coalesce(refund_uv, 0) / pay_uv"),
        entity_columns=[EntityColumn(name="app_name", desc="产品")],
        owner="test",
        caveats=["测试卡片"],
    )


def test_目录粒度按卡片真实能力收窄(ossie_kb):
    """O3：目录只下发卡片真正支持的粒度——去重卡逐日、分组被限卡不含周/月。"""
    user_rate = ossie_kb.match_metric("退款用户率")
    assert multitable.catalog_time_grains(user_rate, ossie_kb) == ["天"]
    detail = _detail_product_card()
    assert multitable.product_capability(detail, ossie_kb).enabled
    assert not multitable.product_capability(detail, ossie_kb).group_enabled
    assert multitable.catalog_time_grains(detail, ossie_kb) == ["天"]
    # 可汇总的产品卡仍开放日/周/月；单表滚动窗口 / 日期锚定卡只给逐日。
    assert multitable.catalog_time_grains(
        ossie_kb.match_metric("退款率"), ossie_kb
    ) == ["天", "周", "月"]
    assert multitable.catalog_time_grains(
        ossie_kb.match_metric("恋爱铃CTR"), ossie_kb
    ) == ["天"]
    assert multitable.catalog_time_grains(ossie_kb.match_metric("日活"), ossie_kb) == ["天"]


def test_明细产品卡_结构校验通过但产品分组被限(ossie_kb):
    card = _detail_product_card()
    # 复现前提：这张卡在结构层是合法的（Q5 原文「通过 validate_card 的明细卡」），
    # 双侧引用核对也通过——被限制的只有按产品**分组**这一条编译路径。
    assert multitable.validate_card(card, ossie_kb) == []
    support = multitable.product_capability(card, ossie_kb)
    assert support.enabled, support.problems
    assert not support.group_enabled
    assert any("关联键" in problem for problem in support.group_problems), support.group_problems


@pytest.fixture
def q5_fixture(tmp_path):
    """同产品同日的反例：付费用户 u1、退款用户 u2 不是同一个人。

    明细关联的 LEFT JOIN 按 user_id 对齐后 0 / 1 = 0%；产品分组若把两侧
    各自聚合（丢掉 user_id）会静默变成 1 / 1 = 100%。
    """
    return _trade_fixture(
        tmp_path,
        payments=[_row("u1", 1.0, "20260925", app="haven", pay_index=1)],
        refunds=[_row("u2", 0.5, "20260925", app="haven", pay_index=1)],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )


def test_明细产品卡_按产品分组被拒绝_默认口径仍是0对1(q5_fixture, ossie_kb):
    """Q5：产品分组能力必须校验关联策略——明细关联卡的两侧独立聚合会丢掉
    user_id，同组不同用户的 0% 被静默改成 100%。对应路径未实现前明确拒绝，
    原明细关联口径不受影响。"""
    card = _detail_product_card()
    clause = "pt >= '20260925' AND pt <= '20260925'"
    with pytest.raises(ValueError) as error:
        multitable.build_multi(card, clause, ossie_kb, group_dimension="app_name")
    assert "关联键" in str(error.value) and "重复计数" in str(error.value), str(error.value)

    ds = FixtureDataSource(fixture_dir=q5_fixture)
    got = ds.execute(multitable.build_multi(card, clause, ossie_kb).sql)
    assert list(got.columns) == ["pt", "app_name", "pay_uv", "refund_uv", card.metric]
    assert len(got) == 1
    row = got.iloc[0]
    assert int(row.pay_uv) == 1 and row.refund_uv == 0
    assert float(row[card.metric]) == 0.0, "同组不同用户：0 / 1 = 0%，不是 100%"


@pytest.fixture
def q3_fixture(tmp_path):
    """同一天两个产品各有同一个付费用户 u1；u1 在 haven 还有退款，sitin 无退款。

    默认按产品出两行（每产品 pay_uv=1，haven 比率 1、sitin 比率 0）；
    显式按天必须保留 app_name 分组，而不是把两个产品的付费人数加成 2。
    """
    return _trade_fixture(
        tmp_path,
        payments=[
            _row("u1", 1.0, "20260925", app="haven", pay_index=1),
            _row("u1", 1.0, "20260925", app="sitin", pay_index=2),
        ],
        refunds=[_row("u1", 0.5, "20260925", app="haven", pay_index=1)],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )


def test_明细产品卡_默认与显式按天_完整键与逐键值一致仅日期列名不同(q3_fixture, ossie_kb):
    """Q3：显式按天是独立日粒度投影——保留原分组（app_name）与分量列，
    不跨产品求和。默认与显式按天的完整键集合和逐键值一致，仅 pt → stat_date。"""
    card = _detail_product_card()
    clause = "pt >= '20260925' AND pt <= '20260925'"
    ds = FixtureDataSource(fixture_dir=q3_fixture)
    default = ds.execute(multitable.build_multi(card, clause, ossie_kb).sql)
    by_day = ds.execute(
        multitable.build_multi(card, clause, ossie_kb, time_grain="day").sql
    )
    assert list(by_day.columns) == ["stat_date", "app_name", "pay_uv", "refund_uv", card.metric]
    assert len(by_day) == len(default) == 2
    for _, row in default.iterrows():
        match = by_day[
            (by_day.app_name == row.app_name)
            & (by_day.stat_date.astype("int64").astype(str) == str(int(row.pt)))
        ]
        assert len(match) == 1, (row.app_name, row.pt)
        actual = match.iloc[0]
        assert float(actual.pay_uv) == float(row.pay_uv)
        assert float(actual.refund_uv) == float(row.refund_uv)
        assert float(actual[card.metric]) == pytest.approx(float(row[card.metric]), rel=1e-9)
    # 反例守值：同一用户 u1 在两个产品各付一次，按天投影后每个产品仍是 1 人。
    haven = by_day[by_day.app_name == "haven"].iloc[0]
    sitin = by_day[by_day.app_name == "sitin"].iloc[0]
    assert int(haven.pay_uv) == 1 and int(sitin.pay_uv) == 1
    assert float(haven[card.metric]) == pytest.approx(1.0)
    assert float(sitin[card.metric]) == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Q4：不可加指标（平均值）的逐行摘要不给合计
# ---------------------------------------------------------------------------


def _avg_net_card() -> MetricCard:
    """自定义「平均支付金额减平均退款金额」：分量是 avg(amount)，不可跨行相加。"""
    return MetricCard(
        metric="avg_net_revenue",
        aliases=["平均净营收"],
        definition="测试用：平均支付金额减平均退款金额（美元）",
        layer="DWD",
        partition={"key": "pt", "format": "yyyymmdd", "timezone": "America/New_York"},
        components=[
            MetricComponent(
                key="pay_avg", table="sitindw.dwd_trade_payment_di", value="avg(amount)",
            ),
            MetricComponent(
                key="refund_avg", table="sitindw.dwd_trade_refund_di", value="avg(amount)",
            ),
        ],
        join=JoinSpec(type="full", pre_aggregate=True, keys=["pt"]),
        compute=ComputeSpec(expression="coalesce(pay_avg, 0) - coalesce(refund_avg, 0)"),
        owner="test",
        caveats=["测试卡片"],
    )


@pytest.fixture
def avg_net_fixture(tmp_path):
    """两天逐日值 180、80；行相加得 260，整段独立复算为 130——不是同一个数。"""
    return _trade_fixture(
        tmp_path,
        payments=[
            _row("u1", 200.0, "20260925", pay_index=1),
            _row("u2", 100.0, "20260926", pay_index=1),
        ],
        refunds=[
            _row("u3", 20.0, "20260925", pay_index=1),
            _row("u4", 20.0, "20260926", pay_index=1),
        ],
        ready={
            "dwd_trade_payment_di": ["20260925", "20260926"],
            "dwd_trade_refund_di": ["20260925", "20260926"],
        },
    )


def test_平均值组合卡_多行摘要不给合计(avg_net_fixture, ossie_kb):
    """Q4：平均支付金额减平均退款金额的日值为 180、80，旧摘要把两行合计成 260；
    整段独立复算是 130。汇总许可与 SQL 层同一判定：不可加只给逐行、极值与范围。"""
    card = _avg_net_card()
    addable, reason = multitable.metric_row_additivity(card)
    assert not addable and "avg" in reason, reason
    ds = FixtureDataSource(fixture_dir=avg_net_fixture)
    clause = "pt >= '20260925' AND pt <= '20260926'"
    result = to_query_result(
        ds.execute(multitable.build_multi(card, clause, ossie_kb).sql),
        "select ...",
        "sitindw.dwd_trade_payment_di",
        "20260925~20260926",
    )
    values = sorted(float(row[result.columns.index("avg_net_revenue")]) for row in result.rows)
    assert values == pytest.approx([80.0, 180.0]), values
    headline = interpret.build_headline(
        result, card.definition, card.metric, can_sum=addable
    )
    assert "合计" not in headline, headline
    assert "不能跨行相加" in headline and "逐行如下" in headline
    assert "最高 180" in headline and "最低 80" in headline
    # 整段独立复算：平均值的整段值要回到原始明细重算，与逐行相加的 260 不是同一个数。
    whole = ds.execute(
        "SELECT (SELECT avg(amount) FROM dwd_trade_payment_di "
        "WHERE pt BETWEEN '20260925' AND '20260926') - "
        "(SELECT avg(amount) FROM dwd_trade_refund_di "
        "WHERE pt BETWEEN '20260925' AND '20260926') AS v"
    ).iloc[0]["v"]
    assert whole == pytest.approx(130.0)
    assert pytest.approx(whole) != 180.0 + 80.0, "逐行相加的 260 不是整段真值"


def test_求和金额卡_汇总许可为真_合计与独立基准一致(product_fixture, kb):
    """Q4 对照：可正确汇总的金额（sum 分量）多行摘要保留合计，
    且合计等于独立复算的全期间值（C 数据：逐日 133、30，全期间 163）。"""
    card = kb.match_metric("净营收")
    addable, reason = multitable.metric_row_additivity(card)
    assert addable, reason
    ds = FixtureDataSource(fixture_dir=product_fixture)
    clause = "pt >= '20260531' AND pt <= '20260601'"
    result = to_query_result(
        ds.execute(multitable.build_multi(card, clause, kb).sql),
        "select ...",
        "sitindw.dwd_trade_payment_di",
        "20260531~20260601",
    )
    headline = interpret.build_headline(
        result, card.definition, card.metric, can_sum=addable
    )
    assert "合计 163" in headline, headline


# ---------------------------------------------------------------------------
# B 金额卡按完整键对账（仓库 fixture，参考值见设计文档）
# ---------------------------------------------------------------------------

_B_REFERENCE = """
SELECT app_name, sum(p) AS payment, sum(r) AS refund,
       1.0 * coalesce(sum(r),0) / nullif(sum(p),0) AS refund_rate,
       coalesce(sum(p),0) - coalesce(sum(r),0) AS net_revenue
FROM (
    SELECT app_name, amount AS p, NULL AS r FROM dwd_trade_payment_di
    WHERE pt BETWEEN '20260919' AND '20260925'
    UNION ALL
    SELECT app_name, NULL AS p, amount AS r FROM dwd_trade_refund_di
    WHERE pt BETWEEN '20260919' AND '20260925'
) events
GROUP BY app_name
ORDER BY app_name
"""


@pytest.mark.parametrize("metric_name", ["refund_rate", "net_revenue"])
def test_按产品_全键与独立合流基准一致(metric_name, kb):
    card = kb.match_metric(metric_name)
    ds = FixtureDataSource()
    reference = ds.execute(_B_REFERENCE)
    clause = "pt >= '20260919' AND pt <= '20260925'"
    got = ds.execute(
        multitable.build_multi(card, clause, kb, group_dimension="app_name").sql
    )
    assert len(got) == len(reference) == 9
    assert sorted(got.app_name) == sorted(reference.app_name)
    for _, row in reference.iterrows():
        actual = got[got.app_name == row.app_name].iloc[0]
        if metric_name == "refund_rate":
            assert float(actual.payment) == pytest.approx(row.payment, abs=1e-4)
            assert float(actual.refund) == pytest.approx(row.refund, abs=1e-4)
            assert float(actual.refund_rate) == pytest.approx(row.refund_rate, rel=1e-9)
        else:
            assert float(actual.net_revenue) == pytest.approx(row.net_revenue, abs=1e-4)
    # 设计文档已核算的锚点值，防止 fixture 漂移后全盘跟着错。
    haven = got[got.app_name == "haven"].iloc[0]
    sitin = got[got.app_name == "sitin"].iloc[0]
    if metric_name == "refund_rate":
        assert float(haven.payment) == pytest.approx(3912.3700)
        assert float(haven.refund) == pytest.approx(52.8078)
        assert float(haven.refund_rate) == pytest.approx(0.013497649762164622)
        assert float(sitin.payment) == pytest.approx(3514.5100)
        assert float(sitin.refund) == pytest.approx(43.4320)
        assert float(sitin.refund_rate) == pytest.approx(0.012357910491078416)
    else:
        assert float(haven.net_revenue) == pytest.approx(3859.5622)
        assert float(sitin.net_revenue) == pytest.approx(3471.0780)


def test_只看一个产品_两侧都下推筛选(kb):
    card = kb.match_metric("退款率")
    ds = FixtureDataSource()
    clause = "pt >= '20260919' AND pt <= '20260925'"
    got = ds.execute(
        multitable.build_multi(
            card, clause, kb, group_dimension="app_name",
            side_filters=["app_name = 'haven'"],
        ).sql
    )
    reference = ds.execute(_B_REFERENCE)
    haven = reference[reference.app_name == "haven"].iloc[0]
    assert len(got) == 1 and got.iloc[0].app_name == "haven"
    assert float(got.iloc[0].payment) == pytest.approx(haven.payment)
    assert float(got.iloc[0].refund) == pytest.approx(haven.refund)
    assert float(got.iloc[0].refund_rate) == pytest.approx(haven.refund_rate)


def test_只看两个产品_只出这两行(kb):
    card = kb.match_metric("退款率")
    ds = FixtureDataSource()
    clause = "pt >= '20260919' AND pt <= '20260925'"
    got = ds.execute(
        multitable.build_multi(
            card, clause, kb, group_dimension="app_name",
            side_filters=["app_name IN ('haven', 'sitin')"],
        ).sql
    )
    assert sorted(got.app_name) == ["haven", "sitin"]


def test_单日只看haven_支付561_8_无退款率为0(kb):
    card = kb.match_metric("退款率")
    ds = FixtureDataSource()
    got = ds.execute(
        multitable.build_multi(
            card, "pt = '20260925'", kb, group_dimension="app_name",
            side_filters=["app_name = 'haven'"],
        ).sql
    )
    assert len(got) == 1
    row = got.iloc[0]
    assert float(row.payment) == pytest.approx(561.8000)
    assert row.refund is None, "该日 haven 没有退款记录，分量列保留 NULL"
    assert float(row.refund_rate) == 0.0


def test_按产品加时间粒度_与独立基准对齐(kb):
    """周 × App：参考侧用 date.isocalendar() 构造与接口一致的 ISO 年-W 周号。"""
    card = kb.match_metric("净营收")
    ds = FixtureDataSource()
    clause = "pt >= '20260919' AND pt <= '20260925'"
    got = ds.execute(
        multitable.build_multi(
            card, clause, kb, time_grain="week", group_dimension="app_name"
        ).sql
    )
    pay = ds.execute(
        "SELECT pt, app_name, amount FROM dwd_trade_payment_di "
        "WHERE pt BETWEEN '20260919' AND '20260925'"
    )
    refund = ds.execute(
        "SELECT pt, app_name, amount FROM dwd_trade_refund_di "
        "WHERE pt BETWEEN '20260919' AND '20260925'"
    )
    expected: dict[tuple[str, str], float] = {}
    for _, row in pay.iterrows():
        week = date.fromisoformat(str(row.pt)[:4] + "-" + str(row.pt)[4:6] + "-" + str(row.pt)[6:])
        label = f"{week.isocalendar()[0]}-W{week.isocalendar()[1]}"
        expected[(label, row.app_name)] = expected.get((label, row.app_name), 0.0) + float(row.amount)
    for _, row in refund.iterrows():
        week = date.fromisoformat(str(row.pt)[:4] + "-" + str(row.pt)[4:6] + "-" + str(row.pt)[6:])
        label = f"{week.isocalendar()[0]}-W{week.isocalendar()[1]}"
        expected[(label, row.app_name)] = expected.get((label, row.app_name), 0.0) - float(row.amount)
    actual = {
        (row.stat_week, row.app_name): float(row.net_revenue)
        for row in got.itertuples()
    }
    assert sorted(actual) == sorted(expected)
    for key, value in expected.items():
        assert actual[key] == pytest.approx(value, abs=1e-6)


# ---------------------------------------------------------------------------
# C 单侧行、零分母与分区
# ---------------------------------------------------------------------------


@pytest.fixture
def product_fixture(tmp_path):
    """20260531（周日）/ 20260601（周一）两天的合成产品数据，A/B/C/Z。"""
    def pay(user_n, amount, pt, app, index):
        return _row(user_n, amount, pt, app=app, pay_index=index)

    def refund(user_n, amount, pt, app, index):
        return _row(user_n, amount, pt, app=app, pay_index=index)

    payments = [
        pay("a1", 60, "20260531", "A", 1),
        pay("a2", 40, "20260531", "A", 2),
        pay("b1", 50, "20260531", "B", 1),
        pay("z1", 0, "20260531", "Z", 1),
        pay("a1", 20, "20260601", "A", 3),
        pay("b2", 10, "20260601", "B", 2),
    ]
    refunds = [
        refund("a3", 3, "20260531", "A", 1),
        refund("a4", 7, "20260531", "A", 2),
        refund("c1", 5, "20260531", "C", 1),
        refund("z2", 2, "20260531", "Z", 1),
    ]
    ready = {
        "dwd_trade_payment_di": ["20260531", "20260601"],
        "dwd_trade_refund_di": ["20260531", "20260601"],
    }
    return _trade_fixture(tmp_path, payments, refunds, ready)


def test_期间分产品_单侧行与零分母语义(product_fixture, kb):
    card = kb.match_metric("退款率")
    ds = FixtureDataSource(fixture_dir=product_fixture)
    clause = "pt >= '20260531' AND pt <= '20260601'"
    got = ds.execute(
        multitable.build_multi(card, clause, kb, group_dimension="app_name").sql
    )
    assert sorted(got.app_name) == ["A", "B", "C", "Z"], "两侧独有的键都要返回"
    rows = {row.app_name: row for row in got.itertuples()}
    a = rows["A"]
    assert float(a.payment) == pytest.approx(120) and float(a.refund) == pytest.approx(10)
    assert float(a.refund_rate) == pytest.approx(1 / 12)
    b = rows["B"]
    assert float(b.payment) == pytest.approx(60) and pd.isna(b.refund)
    assert float(b.refund_rate) == 0.0, "有支付无退款时退款率为 0"
    c = rows["C"]
    assert pd.isna(c.payment) and float(c.refund) == pytest.approx(5)
    assert pd.isna(c.refund_rate), "无支付时退款率未定义（NULL，不是 0）"
    z = rows["Z"]
    assert float(z.payment) == 0 and float(z.refund) == pytest.approx(2)
    assert pd.isna(z.refund_rate), "分母为 0 时退款率未定义"


def test_期间分产品_净营收保留退款独有分组(product_fixture, kb):
    card = kb.match_metric("净营收")
    ds = FixtureDataSource(fixture_dir=product_fixture)
    clause = "pt >= '20260531' AND pt <= '20260601'"
    got = ds.execute(
        multitable.build_multi(card, clause, kb, group_dimension="app_name").sql
    )
    rows = {row.app_name: float(row.net_revenue) for row in got.itertuples()}
    assert rows == {
        "A": pytest.approx(110),
        "B": pytest.approx(60),
        "C": pytest.approx(-5),
        "Z": pytest.approx(-2),
    }


def test_逐日净营收_独立按日复算(product_fixture, kb):
    card = kb.match_metric("净营收")
    ds = FixtureDataSource(fixture_dir=product_fixture)
    clause = "pt >= '20260531' AND pt <= '20260601'"
    got = ds.execute(
        multitable.build_multi(card, clause, kb, time_grain="day").sql
    )
    rows = {str(int(row.stat_date)): float(row.net_revenue) for row in got.itertuples()}
    assert rows == {"20260531": pytest.approx(133), "20260601": pytest.approx(30)}
    assert sum(rows.values()) == pytest.approx(163)


def test_知数脱敏_每日净营收自然语言两模式对账(product_fixture, kb, ossie_kb, tmp_path):
    """reference-questions.md 优先场景：指定起止区间，每天的净营收分别是多少。

    设计 E：明确年份 2026，两种模式都从自然语言入口核对 133 / 30
    （第二日只有支付），参考值用合流 SQL 独立复算。
    """
    from src import pipeline
    from tests.test_pipeline import TODAY, StubLLM

    ds = FixtureDataSource(fixture_dir=product_fixture)
    reference = ds.execute(
        "SELECT pt, coalesce(sum(p), 0) - coalesce(sum(r), 0) AS net_revenue "
        "FROM ("
        "  SELECT pt, amount AS p, NULL AS r FROM dwd_trade_payment_di "
        "  WHERE pt BETWEEN '20260531' AND '20260601' "
        "  UNION ALL "
        "  SELECT pt, NULL AS p, amount AS r FROM dwd_trade_refund_di "
        "  WHERE pt BETWEEN '20260531' AND '20260601'"
        ") events GROUP BY pt"
    )
    expected = {
        str(int(row.pt)): float(row.net_revenue) for row in reference.itertuples()
    }
    assert expected == {"20260531": pytest.approx(133), "20260601": pytest.approx(30)}
    for kb_instance in (kb, ossie_kb):
        result = pipeline.run(
            "2026年5月31日到6月1日，每天的净营收分别是多少？",
            llm=StubLLM(intent={"metric": "净营收", "entity": None,
                                "time": {"expr": "2026年5月31日到6月1日"},
                                "dimensions": ["天"], "filters": []}),
            kb=kb_instance, datasource=ds, today=TODAY, output_dir=tmp_path,
        )
        assert result.ok, result.message
        columns = result.result.columns
        assert "stat_date" in columns, "按天分组输出 stat_date"
        actual = {
            str(int(row[columns.index("stat_date")])): float(row[columns.index("net_revenue")])
            for row in result.result.rows
        }
        assert actual == {
            "20260531": pytest.approx(133.0), "20260601": pytest.approx(30.0),
        }


def test_日周月乘产品_完整键集合(product_fixture, kb):
    card = kb.match_metric("退款率")
    ds = FixtureDataSource(fixture_dir=product_fixture)
    clause = "pt >= '20260531' AND pt <= '20260601'"
    for grain, key_column, expected in [
        ("day", "stat_date", {
            ("20260531", "A"), ("20260531", "B"), ("20260531", "C"), ("20260531", "Z"),
            ("20260601", "A"), ("20260601", "B"),
        }),
        ("week", "stat_week", {("2026-W22", "A"), ("2026-W22", "B"), ("2026-W22", "C"),
                               ("2026-W22", "Z"), ("2026-W23", "A"), ("2026-W23", "B")}),
        ("month", "stat_month", {("202605", "A"), ("202605", "B"), ("202605", "C"),
                                 ("202605", "Z"), ("202606", "A"), ("202606", "B")}),
    ]:
        got = ds.execute(
            multitable.build_multi(
                card, clause, kb, time_grain=grain, group_dimension="app_name"
            ).sql
        )
        # 整数日期列（pt / month）统一回字符串，ISO 周标签本来就是文本。
        def norm(value) -> str:
            text = str(value)
            return str(int(float(text))) if text.replace(".", "", 1).isdigit() else text

        keys = {
            (norm(getattr(row, key_column)), row.app_name)
            for row in got.itertuples()
        }
        assert keys == expected, (grain, sorted(keys))
        if grain == "day":
            first_a = got[(got.stat_date == 20260531) & (got.app_name == "A")]
            assert len(first_a) == 1
            assert sorted(got[got.stat_date == 20260601].app_name) == ["A", "B"]


def test_两侧都无匹配行_空集说明(product_fixture, kb):
    """分区就绪但窗口内无行：返回空结果而不是造出零行。"""
    card = kb.match_metric("退款率")
    ds = FixtureDataSource(fixture_dir=product_fixture)
    clause = "pt = '20260601'"
    got = ds.execute(
        multitable.build_multi(
            card, clause, kb, group_dimension="app_name",
            side_filters=["app_name = 'NOPE'"],
        ).sql
    )
    assert len(got) == 0


def test_未声明按0的多表中间缺分区_仍准确报缺失日期(kb, tmp_path):
    """三日窗口、中间一天退款表缺分区，且调用方没声明 missing: zero：
    报准确日期，不执行指标 SQL。这是多表分区门的默认行为。"""
    payments = [
        _row("a1", 10, "20260531", pay_index=1),
        _row("a1", 10, "20260601", pay_index=2),
        _row("a1", 10, "20260602", pay_index=3),
    ]
    refunds = [
        _row("a1", 1, "20260531", pay_index=1),
        _row("a1", 1, "20260602", pay_index=2),
    ]
    ready = {
        "dwd_trade_payment_di": ["20260531", "20260601", "20260602"],
        "dwd_trade_refund_di": ["20260531", "20260602"],
    }
    directory = _trade_fixture(tmp_path, payments, refunds, ready)
    ds = FixtureDataSource(fixture_dir=directory)

    from src.partition import PartitionNotReady, resolve_partition_multi
    from src.models import TimeSlot

    with pytest.raises(PartitionNotReady) as error:
        resolve_partition_multi(
            TimeSlot(
                expr="2026-05-31 到 2026-06-02", is_range=True,
                range_start="2026-05-31", range_end="2026-06-02",
            ),
            ["sitindw.dwd_trade_payment_di", "sitindw.dwd_trade_refund_di"],
            ds,
            partition_key="pt",
            is_cancelled=None,
        )
    message = str(error.value)
    assert "20260601" in message and "缺少分区" in message, message


def test_退款缺分区按0计并在注记里说明(kb, tmp_path):
    """退款率卡片把退款分量声明为 missing: zero：中间缺的那天按 0 计，
    不再因为「某天没有退款」拒绝整段查询；缺的日期要在注记里说出来。"""
    payments = [
        _row("a1", 10, "20260531", pay_index=1),
        _row("a1", 10, "20260601", pay_index=2),
        _row("a1", 10, "20260602", pay_index=3),
    ]
    refunds = [
        _row("a1", 1, "20260531", pay_index=1),
        _row("a1", 1, "20260602", pay_index=2),
    ]
    ready = {
        "dwd_trade_payment_di": ["20260531", "20260601", "20260602"],
        "dwd_trade_refund_di": ["20260531", "20260602"],
    }
    directory = _trade_fixture(tmp_path, payments, refunds, ready)
    ds = FixtureDataSource(fixture_dir=directory)

    from src.partition import resolve_partition_multi
    from src.models import TimeSlot

    card = kb.match_metric("退款率")
    start, end, note = resolve_partition_multi(
        TimeSlot(
            expr="2026-05-31 到 2026-06-02", is_range=True,
            range_start="2026-05-31", range_end="2026-06-02",
        ),
        card.tables,
        ds,
        partition_key="pt",
        optional_tables=card.optional_tables,
        is_cancelled=None,
    )
    assert (start, end) == ("20260531", "20260602")
    assert "20260601" in note and "按 0 计" in note, note


def test_净营收_退款整天缺分区时按0计(kb, tmp_path):
    """净营收的退款分量声明了 missing: zero：中间一整天退款表没有分区，
    那天的退款按 0 计，净营收等于当日支付金额；不能整段拒绝。"""
    payments = [
        _row("a1", 10, "20260531", pay_index=1),
        _row("a1", 10, "20260601", pay_index=2),
        _row("a1", 10, "20260602", pay_index=3),
    ]
    refunds = [
        _row("a1", 1, "20260531", pay_index=1),
        _row("a1", 1, "20260602", pay_index=2),
    ]
    ready = {
        "dwd_trade_payment_di": ["20260531", "20260601", "20260602"],
        "dwd_trade_refund_di": ["20260531", "20260602"],
    }
    directory = _trade_fixture(tmp_path, payments, refunds, ready)
    ds = FixtureDataSource(fixture_dir=directory)

    from src.partition import resolve_partition_multi
    from src.models import TimeSlot

    card = kb.match_metric("净营收")
    start, end, note = resolve_partition_multi(
        TimeSlot(
            expr="2026-05-31 到 2026-06-02", is_range=True,
            range_start="2026-05-31", range_end="2026-06-02",
        ),
        card.tables,
        ds,
        partition_key="pt",
        optional_tables=card.optional_tables,
        is_cancelled=None,
    )
    assert (start, end) == ("20260531", "20260602")
    assert "20260601" in note and "按 0 计" in note, note

    sql = multitable.build_sql(card, f"pt >= '{start}' AND pt <= '{end}'", kb)
    frame = ds.execute(sql)
    rows = {int(row["pt"]): row for _, row in frame.iterrows()}
    assert float(rows[20260601]["refund"]) == 0.0
    assert float(rows[20260601]["net_revenue"]) == pytest.approx(10.0)
    assert float(rows[20260531]["net_revenue"]) == pytest.approx(9.0)
    assert float(rows[20260602]["net_revenue"]) == pytest.approx(9.0)


# ---------------------------------------------------------------------------
# R3 · P2 摘要按组合卡实际公式算整体值
# ---------------------------------------------------------------------------


def _combo_card(expression: str) -> MetricCard:
    """自定义组合卡：支付/退款两个 sum(amount) 分量，公式任意。"""
    return MetricCard(
        metric="custom_combo",
        aliases=["自定义组合卡"],
        definition="测试用：按公式组合支付与退款分量",
        layer="DWD",
        partition={"key": "pt", "format": "yyyymmdd", "timezone": "America/New_York"},
        components=[
            MetricComponent(
                key="payment", table="sitindw.dwd_trade_payment_di", value="sum(amount)",
            ),
            MetricComponent(
                key="refund", table="sitindw.dwd_trade_refund_di", value="sum(amount)",
            ),
        ],
        join=JoinSpec(type="full", pre_aggregate=True, keys=["pt", "app_name"]),
        compute=ComputeSpec(expression=expression),
        entity_columns=[EntityColumn(name="app_name", desc="产品")],
        owner="test",
        caveats=["测试卡片"],
    )


def _three_product_rows() -> QueryResult:
    """同日 3 个产品，支付各 100，退款 10/20/60。"""
    return QueryResult(
        sql="s", table="t", partition="20260925",
        columns=["app_name", "payment", "refund"],
        rows=[["a", 100, 10], ["b", 100, 20], ["c", 100, 60]],
        row_count=3,
    )


def test_组合卡带系数比率_整体按声明公式重算():
    """`2 * coalesce(refund, 0) / nullif(payment, 0)` 行值 0.2/0.4/1.2，
    整体是 2×90/300 = 0.6，不是把行值相加（1.8），也不是丢系数的 0.3。"""
    card = _combo_card("2 * coalesce(refund, 0) / nullif(payment, 0)")
    result = _three_product_rows()
    is_ratio, spec = _ratio_hint(card, result)
    assert is_ratio is True
    assert isinstance(spec, interpret.FormulaOverall), spec
    headline = interpret.build_headline(
        result, card.definition, card.metric, is_ratio, spec
    )
    assert "整体 0.6" in headline, headline
    assert "整体 0.3" not in headline, headline


def test_组合卡带系数比率_常规解读与降级同一数值():
    """正常解读（模型桩）与降级摘要都给同一个 0.6，正文不出现行值相加。"""
    card = _combo_card("2 * coalesce(refund, 0) / nullif(payment, 0)")
    result = _three_product_rows()
    is_ratio, spec = _ratio_hint(card, result)

    class _Stub:
        def complete(self, system, user, *, model, max_tokens=2000):
            return "最大值在 c 产品。"

    text = interpret.interpret(
        "各产品的自定义指标", result, card.definition, _Stub(), "m",
        measure_name=card.metric, is_ratio=is_ratio, ratio_columns=spec,
    )
    assert "整体 0.6" in text, text
    assert "0.3" not in text, text
    assert "最大值在 c 产品。" in text


def test_组合卡非线性公式_行和不能当整体():
    """`payment * refund` 行值 1000/2000/6000。行和 9000 ≠ 公式在整段分量
    重算（300×90=27000）：不证可加，摘要只给逐行与范围，不给合计。"""
    card = _combo_card("payment * refund")
    addable, reason = multitable.metric_row_additivity(card)
    assert not addable, reason
    assert "不是线性形式" in reason, reason
    result = QueryResult(
        sql="s", table="t", partition="20260925",
        columns=["app_name", "payment", "refund", "custom_combo"],
        rows=[["a", 100, 10, 1000.0], ["b", 100, 20, 2000.0], ["c", 100, 60, 6000.0]],
        row_count=3,
    )
    headline = interpret.build_headline(
        result, card.definition, card.metric, can_sum=False
    )
    assert "逐行如下" in headline, headline
    assert "合计" not in headline, headline
    assert "9000" not in headline, headline
    assert "27000" not in headline, headline


def test_组合卡无常数线性公式_行和即整体():
    """`coalesce(payment, 0) + 2 * coalesce(refund, 0)`（无常数项、分量级
    NULL 兜底）：行和 = 公式套整段分量（300 + 2×90 = 480），可以给合计。"""
    card = _combo_card("coalesce(payment, 0) + 2 * coalesce(refund, 0)")
    addable, reason = multitable.metric_row_additivity(card)
    assert addable, reason
    result = QueryResult(
        sql="s", table="t", partition="20260925",
        columns=["app_name", "payment", "refund", "custom_combo"],
        rows=[["a", 100, 10, 120.0], ["b", 100, 20, 140.0], ["c", 100, 60, 220.0]],
        row_count=3,
    )
    headline = interpret.build_headline(result, card.definition, card.metric)
    assert "合计 480" in headline, headline


def test_组合卡带常数线性公式_不证可加只给逐行():
    """`payment + 2 * refund - 3` 每行都减同一个常数：行和 471 ≠ 整段套公式
    （300 + 2×90 − 3 = 477）。非零常数项的形状降级逐行，绝不把 471 称作合计。"""
    card = _combo_card("payment + 2 * refund - 3")
    addable, reason = multitable.metric_row_additivity(card)
    assert not addable, reason
    assert "非零常数项" in reason, reason
    result = QueryResult(
        sql="s", table="t", partition="20260925",
        columns=["app_name", "payment", "refund", "custom_combo"],
        rows=[["a", 100, 10, 117.0], ["b", 100, 20, 137.0], ["c", 100, 60, 217.0]],
        row_count=3,
    )
    headline = interpret.build_headline(
        result, card.definition, card.metric, can_sum=False
    )
    assert "逐行如下" in headline, headline
    assert "合计" not in headline, headline
    assert "471" not in headline, headline


def test_组合卡比率拆不出线性形式_退成逐行():
    """`payment * refund / payment` 分子是乘积形状，整体不可证明：
    `_ratio_hint` 不给整体值，摘要退成「逐行如下」。"""
    card = _combo_card("payment * refund / payment")
    result = _three_product_rows()
    is_ratio, spec = _ratio_hint(card, result)
    assert is_ratio is True and spec is None, spec
    headline = interpret.build_headline(
        result, card.definition, card.metric, is_ratio, spec
    )
    assert "比率不跨行相加" in headline, headline
    assert "整体" not in headline, headline


def test_标准退款率整体值不被系数逻辑破坏():
    """`coalesce(refund, 0) / payment` 仍是老形态 (refund, payment)，
    sum/sum 的 90/300 = 0.3 不变。"""
    card = _combo_card("coalesce(refund, 0) / payment")
    result = _three_product_rows()
    is_ratio, spec = _ratio_hint(card, result)
    assert is_ratio is True and spec == ("refund", "payment"), spec
    headline = interpret.build_headline(
        result, card.definition, card.metric, is_ratio, spec
    )
    assert "整体 0.3" in headline, headline


def test_组合卡NULLIF公式_整体为NULL只给逐组():
    """Q4：`nullif(refund - payment, 0) / nullif(payment, 0)` 两组支付各 100、
    退款 90/110，逐组 -0.1/0.1。整段 refund = payment = 200：独立 SQL 的
    NULLIF(0, 0) 是 NULL。摘要整体未定义、保留两组明细，绝不线性重算出
    「整体 0」。"""
    card = _combo_card("nullif(refund - payment, 0) / nullif(payment, 0)")
    result = QueryResult(
        sql="s", table="t", partition="20260925",
        columns=["app_name", "payment", "refund", "custom_combo"],
        rows=[["a", 100.0, 90.0, -0.1], ["b", 100.0, 110.0, 0.1]],
        row_count=2,
    )
    is_ratio, spec = _ratio_hint(card, result)
    assert is_ratio is True
    assert isinstance(spec, interpret.FormulaOverall), spec
    assert spec.numerator_node is not None and spec.denominator_node is not None, (
        "整体值要按原样公式的空值规则重算，节点必须带上"
    )
    headline = interpret.build_headline(
        result, card.definition, card.metric, is_ratio, spec
    )
    assert "整体未定义" in headline, headline
    assert "整体 0" not in headline, headline
    assert "0.1" in headline and "-0.1" in headline, headline


def test_组合卡系数比率_空值规则通过时照常给整体():
    """`2 * coalesce(refund, 0) / nullif(payment, 0)` 支付 300、退款 90：
    NULLIF(300, 0) = 300 不置空，整体 2×90/300 = 0.6 照常给。"""
    card = _combo_card("2 * coalesce(refund, 0) / nullif(payment, 0)")
    result = _three_product_rows()
    is_ratio, spec = _ratio_hint(card, result)
    assert is_ratio is True
    assert isinstance(spec, interpret.FormulaOverall), spec
    assert spec.numerator_node is not None and spec.denominator_node is not None
    headline = interpret.build_headline(
        result, card.definition, card.metric, is_ratio, spec
    )
    assert "整体 0.6" in headline, headline


# ---------------------------------------------------------------------------
# Q5 · 双侧空键合并、单侧缺失的摘要语义
# ---------------------------------------------------------------------------


def _null_key_card(null_key=None) -> MetricCard:
    """B3：组合卡声明 `join.keys: [pt, app_name]` 与空键口径，分量复用 metric_ref。"""
    return MetricCard(
        metric="custom_refund_rate",
        aliases=["定制退款率"],
        definition="测试用：退款 / 支付（按 pt + app_name 对齐）",
        layer="DWD",
        partition={"key": "pt", "format": "yyyymmdd", "timezone": "America/New_York"},
        components=[
            MetricComponent(key="payment", table="sitindw.dwd_trade_payment_di",
                            value="sum(amount)", metric_ref="payment_amount"),
            MetricComponent(key="refund", table="sitindw.dwd_trade_refund_di",
                            value="sum(amount)", metric_ref="refund_amount"),
        ],
        join=JoinSpec(type="full", pre_aggregate=True, keys=["pt", "app_name"],
                      null_key=null_key),
        compute=ComputeSpec(expression="coalesce(refund, 0) / payment"),
        entity_columns=[EntityColumn(name="app_name", desc="产品名称")],
        owner="test",
        caveats=["测试卡片"],
    )


def _null_key_fixture(tmp_path):
    """双侧 app_name 均为 NULL 各一行（支付 100 / 退款 30）+ 正常产品 haven
    独立一组（支付 40 / 退款 10，比率 0.25）。"""
    payments = [
        _row("u1", 100.0, "20260925", app=None, pay_index=1),
        _row("u3", 40.0, "20260925", app="haven", pay_index=2),
    ]
    refunds = [
        _row("u2", 30.0, "20260925", app=None, pay_index=3),
        _row("u4", 10.0, "20260925", app="haven", pay_index=4),
    ]
    return _trade_fixture(tmp_path, payments, refunds, {
        "dwd_trade_payment_di": ["20260925"],
        "dwd_trade_refund_di": ["20260925"],
    })


def _rows_of(df):
    return sorted((str(row.app_name), float(row.payment), float(row.refund))
                  for row in df.itertuples(index=False))


def test_默认路径_声明空键口径后双侧空键合并为未归属组(kb, tmp_path):
    """B3：卡片声明 `null_key: unattributed` 后，默认路径把两侧空产品键
    合并成同一未归属组——支付 100 / 退款 30 是一行 0.30，正常产品 haven
    独立成组 0.25；卡片校验通过。"""
    card = _null_key_card(null_key="unattributed")
    assert multitable.validate_card(card, kb) == [], multitable.validate_card(card, kb)
    ds = FixtureDataSource(fixture_dir=_null_key_fixture(tmp_path))
    got = ds.execute(multitable.build_multi(card, "pt = '20260925'", kb).sql)
    assert len(got) == 2, got
    null_row = got[got.app_name.isna()].iloc[0]
    assert float(null_row.payment) == pytest.approx(100.0)
    assert float(null_row.refund) == pytest.approx(30.0)
    assert float(null_row.custom_refund_rate) == pytest.approx(0.30)
    haven_row = got[got.app_name == "haven"].iloc[0]
    assert float(haven_row.payment) == pytest.approx(40.0)
    assert float(haven_row.custom_refund_rate) == pytest.approx(0.25)


def test_显式产品分组_与默认路径同一键编码(kb, tmp_path):
    """B3：显式产品分组与默认路径的未归属组用同一种键编码——两边产出
    完全相同的两行（NULL 组 0.30 + haven 0.25）。"""
    card = _null_key_card(null_key="unattributed")
    ds = FixtureDataSource(fixture_dir=_null_key_fixture(tmp_path))
    default = ds.execute(multitable.build_multi(card, "pt = '20260925'", kb).sql)
    grouped = ds.execute(multitable.build_multi(
        card, "pt = '20260925'", kb, group_dimension="app_name",
    ).sql)
    assert len(grouped) == 2, grouped
    assert _rows_of(grouped) == _rows_of(default)


def test_空键口径未声明_默认路径保持旧行为(kb, tmp_path):
    """B3 兼容性：卡片没有声明空键口径时，默认路径不改语义——等号不匹配
    NULL，两侧空键各成一行（三行：支付侧空组、haven、退款侧空组）。"""
    card = _null_key_card(null_key=None)
    ds = FixtureDataSource(fixture_dir=_null_key_fixture(tmp_path))
    got = ds.execute(multitable.build_multi(card, "pt = '20260925'", kb).sql)
    assert len(got) == 3, got


def test_匹配订单的空业务键保持未匹配状态(kb, tmp_path):
    """B3：明细关联卡的 extra_keys 是只用于对齐的空业务键——即使卡片声明了
    空键口径，两侧 order_id 都为 NULL 时仍保持未匹配（不合并）。

    可观察判据：同一用户两条支付（order_id 均 NULL）+ 一条退款（order_id NULL），
    未匹配时支付侧 count 2、退款侧 count 1；若 NULL 键被「合并」成匹配
    （NULL 安全相等），退款侧会被放大成 2。"""
    card = MetricCard(
        metric="custom_order_rate",
        aliases=["定制订单对齐率"],
        definition="测试用：明细关联（pt 对齐 + order_id 匹配）",
        layer="DWD",
        partition={"key": "pt", "format": "yyyymmdd", "timezone": "America/New_York"},
        components=[
            MetricComponent(key="pay_cnt", table="sitindw.dwd_trade_payment_di",
                            value="count(user_id)"),
            MetricComponent(key="refund_cnt", table="sitindw.dwd_trade_refund_di",
                            value="count(user_id)"),
        ],
        join=JoinSpec(type="full", pre_aggregate=False, keys=["pt"],
                      extra_keys=["order_id", "user_id"], null_key="unattributed"),
        compute=ComputeSpec(expression="coalesce(pay_cnt, 0) - coalesce(refund_cnt, 0)"),
        owner="test",
        caveats=["测试卡片"],
    )
    payment_row = [
        "r1-20260925-u1", None, "u1", "haven", "android", "p1", "t", "src",
        "google pay", "m", "USD", 100.0, 0, "2026-09-25 10:00:00", "20260925",
    ]
    directory = _trade_fixture(
        tmp_path,
        payments=[payment_row, ["r2-20260925-u1", *payment_row[1:]]],
        refunds=[["r3-20260925-u1", *payment_row[1:]]],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )
    ds = FixtureDataSource(fixture_dir=directory)
    sql = multitable.build_multi(card, "pt = '20260925'", kb).sql
    assert "coalesce(order_id" not in sql, "空业务键不能参与未归属合并"
    got = ds.execute(sql)
    assert len(got) == 1, got
    row = got.iloc[0]
    assert float(row.pay_cnt) == 2.0, row
    assert float(row.refund_cnt) == 1.0, "退款侧不能被空键匹配放大"


# ---------------------------------------------------------------------------
# 设计约束 3 · 卡片变更带旧查询一起验
# ---------------------------------------------------------------------------


def _saved_conditions(metric="custom_refund_rate", dimensions=None, plan=None):
    return [(
        "昨天各产品的定制退款率",
        QueryConditions(
            metric=metric, time="昨天",
            dimensions=dimensions or ["产品"], plan=plan,
        ),
    )]


def test_卡片变更_候选卡可复跑已保存条件返回空清单(kb):
    """候选卡片与已保存条件的指标 ID、维度与筛选能力都对得上时，返回空清单。"""
    card = _null_key_card(null_key="unattributed")
    assert multitable.check_saved_queries(card, _saved_conditions(), kb) == []


def test_卡片变更_移除仍被使用的维度报告受影响样例(kb):
    """移除仍被使用的维度（entity_columns 去掉 app_name）时，报出受影响的
    查询样例，而不是等用户复跑才发现「条件丢了」。"""
    card = _null_key_card(null_key="unattributed").model_copy(
        deep=True, update={"entity_columns": []},
    )
    problems = multitable.check_saved_queries(card, _saved_conditions(), kb)
    assert problems, "移除仍被使用的维度必须报出来"
    assert any("昨天各产品的定制退款率" in problem for problem in problems), problems
    assert any("「产品」" in problem for problem in problems), problems


def test_卡片变更_指标ID不一致报告(kb):
    """已保存条件引用的指标 ID 与候选卡片不一致时明确报告，不静默放行。"""
    card = _null_key_card(null_key="unattributed")
    problems = multitable.check_saved_queries(
        card, _saved_conditions(metric="refund_rate"), kb,
    )
    assert problems and any("refund_rate" in problem for problem in problems), problems


def test_卡片变更_筛选字段不再可筛选报告(kb):
    """已保存条件的 plan 引用了候选卡不再开放的筛选字段（组合卡只开放产品），
    报出字段与当前可筛选清单。"""
    from src.models import QueryPlan
    card = _null_key_card(null_key="unattributed")
    plan = QueryPlan(filters=[{"column": "platform", "op": "=", "value": "ios"}])
    problems = multitable.check_saved_queries(card, _saved_conditions(plan=plan), kb)
    assert problems, "不再可筛选的字段必须报出来"
    assert any("platform" in problem for problem in problems), problems


def test_卡片变更_单表卡移除筛选字段同样报告(kb):
    """单表候选卡：把字段列入 blocked_filters（表里有、但这个指标不许筛）后，
    已保存条件里引用它的筛选要报出来。"""
    candidate = kb.match_metric("payment_amount").model_copy(
        deep=True, update={"blocked_filters": {"is_new_user": "该指标不使用新老口径"}},
    )
    saved = [(
        "昨天新用户的支付金额",
        QueryConditions(
            metric="payment_amount", time="昨天", dimensions=[],
            plan=QueryPlan(filters=[{"column": "is_new_user", "op": "=", "value": 1}]),
        ),
    )]
    problems = multitable.check_saved_queries(candidate, saved, kb)
    assert problems and any("is_new_user" in problem for problem in problems), problems


def test_卡片变更_带HAVING的已保存条件不崩且不受影响(kb):
    """V1-1：HAVING 只筛选指标聚合值（AggregateFilter 只有 op/value），不是
    可筛选字段——带 HAVING 的已保存条件不能被 `item.column` 解引用崩掉，
    指标 ID 一致时按可复跑返回空清单。"""
    from src.models import QueryPlan
    saved = [(
        "上周支付金额超过200万美元的产品",
        QueryConditions(
            metric="payment_amount", time="2026-09-19 到 2026-09-25",
            dimensions=["产品"],
            plan=QueryPlan(filters=[], having=[{"op": ">", "value": 200}]),
        ),
    )]
    problems = multitable.check_saved_queries(kb.match_metric("payment_amount"), saved, kb)
    assert problems == [], problems


def test_卡片变更_HAVING跳过字段核对但filters照查(kb):
    """V1-1 配套：HAVING 不是字段，但同一条已保存条件里的行级 filters 仍按
    可筛选清单核对——跳过 HAVING 不能顺带吞掉 filters 的检查。"""
    from src.models import QueryPlan
    card = _null_key_card(null_key="unattributed")
    plan = QueryPlan(
        filters=[{"column": "platform", "op": "=", "value": "ios"}],
        having=[{"op": ">", "value": 200}],
    )
    problems = multitable.check_saved_queries(card, _saved_conditions(plan=plan), kb)
    assert problems, "HAVING 可跳过，filters 的字段核对不能丢"
    assert any("platform" in problem for problem in problems), problems


def test_双侧空键合并为同一未归属组(kb, tmp_path):
    """支付与退款的产品键同时为 NULL：等号比较不会匹配 NULL 键，全外关联
    会产出两个空产品组。业务把两侧空键归为同一未归属组——应合并成一行，
    支付 100 / 退款 30、退款率 0.30，而不是两行各算各的。"""
    card = kb.match_metric("退款率")
    payments = [_row("u1", 100.0, "20260531", app=None, pay_index=1)]
    refunds = [_row("u2", 30.0, "20260531", app=None, pay_index=2)]
    directory = _trade_fixture(tmp_path, payments, refunds, {
        "dwd_trade_payment_di": ["20260531"],
        "dwd_trade_refund_di": ["20260531"],
    })
    ds = FixtureDataSource(fixture_dir=directory)
    got = ds.execute(
        multitable.build_multi(
            card, "pt = '20260531'", kb, group_dimension="app_name",
        ).sql
    )
    assert len(got) == 1, got
    row = got.iloc[0]
    assert float(row.payment) == pytest.approx(100.0)
    assert float(row.refund) == pytest.approx(30.0)
    assert float(row.refund_rate) == pytest.approx(0.30)


def test_单侧退款_摘要保留分量并说明分母缺失(kb, tmp_path):
    """haven 有 30 退款、没有支付：SQL 一行 refund=30/payment=NULL、
    refund_rate=NULL。摘要保留「refund = 30」并说明分母缺失，
    不再说「该条件下没有数据」。"""
    from src.datasource import to_query_result
    from src.tools.query_metric import _ratio_hint

    card = kb.match_metric("退款率")
    payments = [_row("u1", 100.0, "20260531", app="other", pay_index=1)]
    refunds = [_row("u2", 30.0, "20260531", app="haven", pay_index=2)]
    directory = _trade_fixture(tmp_path, payments, refunds, {
        "dwd_trade_payment_di": ["20260531"],
        "dwd_trade_refund_di": ["20260531"],
    })
    ds = FixtureDataSource(fixture_dir=directory)
    sql = multitable.build_multi(
        card, "pt = '20260531'", kb, group_dimension="app_name",
        side_filters=["app_name = 'haven'"],
    ).sql
    df = ds.execute(sql)
    assert len(df) == 1, df
    result = to_query_result(df, sql, card.qualified, "20260531")
    is_ratio, spec = _ratio_hint(card, result)
    assert is_ratio is True and spec == ("refund", "payment"), spec
    headline = interpret.build_headline(
        result, card.definition, card.metric, is_ratio, spec
    )
    assert "30" in headline, headline
    assert "分母" in headline and "缺失" in headline, headline
    assert "该条件下没有数据" not in headline, headline


# ---------------------------------------------------------------------------
# R3 · P2 整体不可证明时模型解读不进入正文（与 R4 同一条边界）
# ---------------------------------------------------------------------------


class _FixedAnswerLLM:
    """固定解读文本的桩：验证哪些形状的解读能进正文。"""

    def __init__(self, answer: str):
        self.answer = answer

    def complete(self, system, user, *, model, max_tokens=2000):
        return self.answer


def _interpret_answer_text(card, result, answer):
    from src.tools.query_metric import _interpret_answer

    ratio = _ratio_hint(card, result)
    return _interpret_answer(
        "各产品的自定义指标", result, card, ratio, _FixedAnswerLLM(answer), "m",
        note=lambda step, message: None,
    )


def test_组合卡非线性公式_模型解读不进正文():
    """`payment * refund` 行值 1000/2000/6000：模型输出「整个区间合计为 9000」
    时也必须被确定性摘要替掉——行和不是整体，任何解读都不能漏回正文。"""
    card = _combo_card("payment * refund")
    result = QueryResult(
        sql="s", table="t", partition="20260925",
        columns=["app_name", "payment", "refund", "custom_combo"],
        rows=[["a", 100, 10, 1000.0], ["b", 100, 20, 2000.0], ["c", 100, 60, 6000.0]],
        row_count=3,
    )
    text = _interpret_answer_text(card, result, "整个区间合计为 9000。")
    assert "整个区间合计为 9000。" not in text, text
    assert "9000" not in text, text
    assert "逐行如下" in text, text
    assert "最高 6,000" in text and "最低 1,000" in text, text


def test_组合卡比率整体不可证明_模型解读不进正文():
    """`payment * refund / payment` 拆不出安全形状：模型写「整体 1.5」也要被
    确定性摘要替掉，正文只有逐行与极值。"""
    card = _combo_card("payment * refund / payment")
    result = _three_product_rows()
    text = _interpret_answer_text(card, result, "整体比率是 1.5。")
    assert "整体比率是 1.5。" not in text, text
    assert "比率不跨行相加" in text, text
    assert "整体" not in text, text


def test_标准比率与线性公式_模型解读保留():
    """已证实可算整体的标准比率与线性公式仍走正常解读：模型解读照常进正文。"""
    rate_card = _combo_card("coalesce(refund, 0) / payment")
    rate_text = _interpret_answer_text(rate_card, _three_product_rows(), "c 产品退款率最高。")
    assert "c 产品退款率最高。" in rate_text, rate_text
    assert "整体 0.3" in rate_text, rate_text

    linear_card = _combo_card("coalesce(payment, 0) + 2 * coalesce(refund, 0)")
    result = QueryResult(
        sql="s", table="t", partition="20260925",
        columns=["app_name", "payment", "refund", "custom_combo"],
        rows=[["a", 100, 10, 120.0], ["b", 100, 20, 140.0], ["c", 100, 60, 220.0]],
        row_count=3,
    )
    linear_text = _interpret_answer_text(linear_card, result, "线性公式的合计正常。")
    assert "线性公式的合计正常。" in linear_text, linear_text
    assert "合计 480" in linear_text, linear_text


def test_组合卡裸分量_全外关联NULL行不证可加():
    """R3 实物回归：payment 各 100，refund 一组 10、另一组 NULL（支付独有键）。
    行和只在全部分量出现都有直接 coalesce(·, 0) 兜底时才等于整段套公式：
    - `payment + refund` 行值 110/NULL，行和 110 ≠ 整段 210；
    - `coalesce(payment + refund, 0)` 行值 110/0 同样错（整体兜底不是分量级保护）；
    - `coalesce(payment, 0) + nullif(refund, 0)` 仍错（nullif 自己引入 NULL）；
    - `coalesce(payment, 0) + coalesce(refund, 0) + refund` 仍错（兄弟分支的
      coalesce 不保护裸引用，按每次出现判定）；
    - `coalesce(payment, 0) + coalesce(refund, 0)` 保留合计 210。"""
    for expression in (
        "payment + refund",
        "coalesce(payment + refund, 0)",
        "coalesce(payment, 0) + nullif(refund, 0)",
        "coalesce(payment, 0) + coalesce(refund, 0) + refund",
    ):
        card = _combo_card(expression)
        addable, reason = multitable.metric_row_additivity(card)
        assert not addable, (expression, reason)

    per_component = _combo_card("coalesce(payment, 0) + coalesce(refund, 0)")
    addable, reason = multitable.metric_row_additivity(per_component)
    assert addable, reason
    result = QueryResult(
        sql="s", table="t", partition="20260925",
        columns=["app_name", "payment", "refund", "custom_combo"],
        rows=[["a", 100, 10, 110.0], ["b", 100, None, 100.0]],
        row_count=2,
    )
    headline = interpret.build_headline(result, per_component.definition, per_component.metric)
    assert "合计 210" in headline, headline


def test_组合卡声明非比率_斜杠不直接批准行和():
    """R3 实物回归：is_ratio=False 的 `payment * refund / 100` 行值 10/20，
    独立整段重算是 200×30/100×…（不等于行和）。按声明与 AST 判定，
    不能靠字符串里的「/」直接批准行和。"""
    card = _combo_card("payment * refund / 100")
    card.compute = ComputeSpec(expression="payment * refund / 100", is_ratio=False)
    addable, reason = multitable.metric_row_additivity(card)
    assert not addable, reason
    assert "不是线性形式" in reason, reason
    result = QueryResult(
        sql="s", table="t", partition="20260925",
        columns=["app_name", "payment", "refund", "custom_combo"],
        rows=[["a", 100, 10, 10.0], ["b", 100, 20, 20.0]],
        row_count=2,
    )
    headline = interpret.build_headline(
        result, card.definition, card.metric, can_sum=False
    )
    assert "逐行如下" in headline, headline
    assert "合计" not in headline, headline
    assert "30" not in headline, headline


def test_cast与行级表达式可跨组相加():
    """`cast(sum(coalesce(x,0)*case …) as decimal)` 只是精度包装，仍可加。"""
    expression = (
        "cast(sum(coalesce(spend, 0) * case channel "
        "when 'facebook' then 0.97 when 'tiktok' then 0.96 else 1 end) "
        "as decimal(19,4))"
    )
    addable, reason = multitable.expression_additivity(expression)
    assert addable, reason
    assert multitable.metric_row_additivity(KnowledgeBase().match_metric("daily_profit"))[0]
