"""每日利润（daily_profit）的卡片、SQL 拼装、分区策略与自然语言端到端。

这个指标横跨交易域与投放域：支付、退款、XMP 投放三张表按 `pt` 全外连接。
测试重点不是「能查出数」，而是三类静默错数：

- 第 3 个分量若仍写 `t1.pt = t3.pt`，只在后两表出现的日期会被拆成两行；
- 退款缺分区按 0 计，但注记必须出现在回答里；
- 投放缺分区按 0 会计入虚高利润，因此必须 fail-closed。
"""

from __future__ import annotations

import csv
import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from src import multitable, pipeline
from src.datasource import FixtureDataSource
from src.guard import check_sql
from src.kb import KnowledgeBase
from tests.test_pipeline import StubLLM

TODAY = date(2026, 12, 8)
NOV_START = date(2026, 11, 1)
NOV_END = date(2026, 11, 30)
FIXTURE_START = date(2026, 11, 1)
FIXTURE_END = date(2026, 12, 7)

PAY_HEADER = ["record_id", "amount", "currency", "pay_source", "pt"]
XMP_HEADER = ["channel", "spend", "currency", "pt"]


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase()


@pytest.fixture(scope="module")
def card(kb):
    return kb.match_metric("利润")


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def _write_csv(path: Path, header: list[str], rows: list[list[object]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _make_fixtures(
    root: Path,
    *,
    start: date = FIXTURE_START,
    end: date = FIXTURE_END,
    drop_pay: set[str] | None = None,
    drop_refund: set[str] | None = None,
    drop_spend: set[str] | None = None,
    pay_amount: float = 1000.0,
    refund_amount: float = 100.0,
    spends: tuple[tuple[str, float], ...] = (
        ("facebook", 100.0),
        ("tiktok", 100.0),
        ("google", 100.0),
    ),
) -> Path:
    """写一套最小 fixture：支付、退款、XMP 三张表按天对齐。

    金额默认取常数，逐日断言可以直接手算；drop_* 同时删行和分区——
    fixture 的 SQLite 没有分区概念，只删分区声明而保留行，会掩盖按 0 的路径。
    """
    root.mkdir(parents=True, exist_ok=True)
    drop_pay = drop_pay or set()
    drop_refund = drop_refund or set()
    drop_spend = drop_spend or set()

    pay_rows: list[list[object]] = []
    refund_rows: list[list[object]] = []
    spend_rows: list[list[object]] = []
    partitions = {
        "dwd_trade_payment_di": [],
        "dwd_trade_refund_di": [],
        "dwd_traffic_xmp_campaign_di": [],
    }
    for index, day in enumerate(_days(start, end)):
        pt = day.strftime("%Y%m%d")
        amount = float(pay_amount) + index
        refund = float(refund_amount)
        if pt not in drop_pay:
            pay_rows.append([f"P{pt}", amount, "USD", "ios", pt])
            partitions["dwd_trade_payment_di"].append(pt)
        if pt not in drop_refund:
            refund_rows.append([f"R{pt}", refund, "USD", "ios", pt])
            partitions["dwd_trade_refund_di"].append(pt)
        if pt not in drop_spend:
            for channel, spend in spends:
                spend_rows.append([channel, spend, "USD", pt])
            partitions["dwd_traffic_xmp_campaign_di"].append(pt)

    _write_csv(root / "dwd_trade_payment_di.csv", PAY_HEADER, pay_rows)
    _write_csv(root / "dwd_trade_refund_di.csv", PAY_HEADER, refund_rows)
    _write_csv(root / "dwd_traffic_xmp_campaign_di.csv", XMP_HEADER, spend_rows)
    (root / "partitions.json").write_text(
        json.dumps(partitions, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return root


def _ds(root: Path) -> FixtureDataSource:
    return FixtureDataSource(fixture_dir=root)


def _clause(start: date = NOV_START, end: date = NOV_END) -> str:
    return f"pt >= '{start:%Y%m%d}' AND pt <= '{end:%Y%m%d}'"


def _to_df(result) -> pd.DataFrame:
    return pd.DataFrame(result.result.rows, columns=result.result.columns)


def _pt_key(value: object) -> str:
    """把日期键规范成 8 位字符串。

    fixture 的 SQLite 会把纯数字文本列推断成 int64，`iterrows` 再因同行的
    NaN 把它抬成 float64（`20261102.0`）；真实 MaxCompute 返回的是字符串。
    测试统一按字符串比较，避免把数据源的类型差异当成业务差异。
    """
    try:
        return f"{int(float(value)):08d}"
    except (TypeError, ValueError):
        return str(value)


def _rows_by_pt(df: pd.DataFrame) -> dict[str, dict]:
    return {_pt_key(row["stat_date"]): row for _, row in df.iterrows()}


def _intent(time_expr: str = "2026年11月", dimensions: list[str] | None = None) -> dict:
    return {
        "metric": "利润",
        "entity": None,
        "time": {"expr": time_expr},
        "dimensions": ["天"] if dimensions is None else dimensions,
    }


# ---------------------------------------------------------------------------
# 卡片加载
# ---------------------------------------------------------------------------


def test_卡片可通过别名命中且三个分量顺序正确(kb, card):
    assert kb.match_metric("利润").metric == "daily_profit"
    assert kb.match_metric("每日利润").metric == "daily_profit"
    assert card.layer == "DWD"
    assert [component.key for component in card.components] == ["pay", "refund", "media_spend"]
    assert card.components[1].missing == "zero"
    assert card.components[0].missing == "fail"
    assert card.components[2].missing == "fail"
    assert card.optional_tables == ["sitindw.dwd_trade_refund_di"]
    assert card.compute.expression
    assert multitable.validate_card(card, kb) == []


def test_业务利润和利润率不会误路由到每日利润(kb):
    """裸别名「利润」不能把业务利润/利润率的问题路由到本卡。"""
    assert kb.match_by_alias_in_text("今天的利润是多少").metric == "daily_profit"
    for text in ("业务利润是多少", "业务利润率是多少", "利润率是多少"):
        hit = kb.match_by_alias_in_text(text)
        assert hit is None or hit.metric != "daily_profit", (text, hit.metric if hit else None)


def test_卡片时区与参考_sql(card):
    assert card.partition.timezone == "America/New_York"
    assert "{partition}" in card.reference_sql
    assert "ON coalesce(t1.pt, t2.pt) = t3.pt" in card.reference_sql


# ---------------------------------------------------------------------------
# SQL 形状
# ---------------------------------------------------------------------------


def test_三分量全外连接使用链式_coalesce(card, kb):
    sql = multitable.build_sql(card, _clause(), kb, time_grain="day")
    assert "coalesce(t1.pt, t2.pt, t3.pt) AS pt" in sql
    assert "ON t1.pt = t2.pt" in sql
    assert "ON coalesce(t1.pt, t2.pt) = t3.pt" in sql
    assert "SELECT pt AS stat_date, pay, refund, media_spend, daily_profit" in sql
    assert sql.count("FULL OUTER JOIN") == 2


def test_显式按天生成_stat_date_列(card, kb):
    sql = multitable.build_sql(card, _clause(), kb, time_grain="day")
    assert "stat_date" in sql
    sql_default = multitable.build_sql(card, _clause(), kb)
    assert "stat_date" not in sql_default
    assert "coalesce(t1.pt, t2.pt, t3.pt) AS pt" in sql_default


def test_多键时每个键各自链式_coalesce():
    assert (
        multitable._join_on("full", ["pt", "app_name"], ["t1", "t2"], "t3")
        == "coalesce(t1.pt, t2.pt) = t3.pt"
        " AND coalesce(t1.app_name, t2.app_name) = t3.app_name"
    )
    assert multitable._join_on("full", ["pt"], ["t1"], "t2") == "t1.pt = t2.pt"
    assert multitable._join_on("left", ["pt"], ["t1", "t2"], "t3") == "t1.pt = t3.pt"


def test_生成的_sql_通过严格护栏(card, kb):
    """现有兜底测试没传 required_join_on/type，坏 ON 也会过；这里补严格档。"""
    sql = multitable.build_sql(card, _clause(), kb, time_grain="day")
    verdict = check_sql(
        sql,
        kb.allowed_table_names(),
        partition_key="pt",
        partition_range=("20261101", "20261130"),
        required_join_on=("pt",),
        required_join_type="full",
    )
    assert verdict.ok, verdict.reason


def test_现有两分量与左连接_sql_形状不变(kb):
    net_revenue = kb.match_metric("净营收")
    sql = multitable.build_sql(net_revenue, _clause(), kb)
    assert "ON t1.pt = t2.pt" in sql
    assert "coalesce(t1.pt, t2.pt)" in sql

    left = kb.match_metric("退款率").model_copy(deep=True)
    left.join.type = "left"
    left_sql = multitable.build_sql(left, _clause(), kb)
    assert "ON t1.pt = t2.pt" in left_sql
    assert "coalesce(t1.pt" not in left_sql
    assert "t1.pt AS pt" in left_sql


def test_产品路径两分量_sql_形状不变(kb):
    assembled = multitable.build_multi(
        kb.match_metric("退款率"), _clause(), kb, group_dimension="app_name"
    )
    assert "ON t1.app_name = t2.app_name" in assembled.sql
    assert "ON coalesce" not in assembled.sql


# ---------------------------------------------------------------------------
# SQLite 数据回归：三分量全外连接不能把日期拆行
# ---------------------------------------------------------------------------


def test_缺任意一边的日期仍是一行(card, kb, tmp_path):
    ds = _ds(_make_fixtures(
        tmp_path / "fixtures",
        # 11-02 只有退款+投放；11-03 只有支付+投放；11-04 只有支付+退款；
        # 11-05 只有支付；11-06 只有退款；11-07 只有投放。
        drop_pay={"20261102", "20261106", "20261107"},
        drop_refund={"20261103", "20261105", "20261107"},
        drop_spend={"20261104", "20261105", "20261106"},
    ))
    sql = multitable.build_sql(card, _clause(), kb, time_grain="day")
    df = ds.execute(sql)
    rows = _rows_by_pt(df)

    assert len(df) == 30, "每天必须恰好一行，缺任何一边都不能把日期拆成两行"
    assert len(rows) == 30
    assert pd.isna(rows["20261102"]["pay"])
    assert rows["20261102"]["refund"] == pytest.approx(100)
    assert rows["20261102"]["media_spend"] == pytest.approx(293)
    assert rows["20261102"]["daily_profit"] == pytest.approx(-393)
    assert float(rows["20261105"]["refund"]) == 0.0
    assert rows["20261105"]["daily_profit"] == pytest.approx(1004)
    assert pd.isna(rows["20261106"]["media_spend"])
    assert rows["20261106"]["daily_profit"] == pytest.approx(-100)
    assert rows["20261107"]["daily_profit"] == pytest.approx(-293)


def test_坏_on_会把日期拆成两行(card, kb, tmp_path):
    """反向断言：测试能抓住 `t1.pt = t3.pt`——这是本轮修复的原始 bug。"""
    ds = _ds(_make_fixtures(tmp_path / "fixtures", drop_pay={"20261102"}))
    sql = multitable.build_sql(card, _clause(), kb, time_grain="day")
    tampered = sql.replace("ON coalesce(t1.pt, t2.pt) = t3.pt", "ON t1.pt = t3.pt")
    assert tampered != sql
    df = ds.execute(tampered)
    duplicated = df[df["stat_date"].map(_pt_key) == "20261102"]
    assert len(duplicated) == 2, "坏的 ON 会把只在退款+投放出现的日期拆成两行"
    assert len(df) == 31


def test_返点是逐行乘后求和(card, kb, tmp_path):
    ds = _ds(_make_fixtures(
        tmp_path / "fixtures",
        start=date(2026, 11, 15),
        end=date(2026, 11, 15),
        drop_pay={"20261115"},
        drop_refund={"20261115"},
        spends=(("facebook", 100.0), ("tiktok", 100.0), ("google", 100.0)),
    ))
    sql = multitable.build_sql(card, "pt = '20261115'", kb, time_grain="day")
    df = ds.execute(sql)
    assert len(df) == 1
    assert float(df.iloc[0]["media_spend"]) == pytest.approx(293.0)
    assert f"{float(df.iloc[0]['media_spend']):.4f}" == "293.0000"
    assert float(df.iloc[0]["daily_profit"]) == pytest.approx(-293.0)


def test_利润为负不按0兜底(card, kb, tmp_path):
    ds = _ds(_make_fixtures(
        tmp_path / "fixtures",
        start=date(2026, 11, 15),
        end=date(2026, 11, 15),
        pay_amount=10.0,
        refund_amount=100.0,
    ))
    sql = multitable.build_sql(card, "pt = '20261115'", kb, time_grain="day")
    df = ds.execute(sql)
    assert float(df.iloc[0]["daily_profit"]) == pytest.approx(-383.0)


# ---------------------------------------------------------------------------
# 粒度与维度拒绝
# ---------------------------------------------------------------------------


def test_金额分量可加后允许按月汇总(card):
    """media_spend 是行级 CASE 后求和，跨天/跨月相加不再被拒绝。"""
    assert multitable.unsupported_grain_reason(card, "month") == ""
    assert multitable.unsupported_grain_reason(card, "day") == ""
    assert multitable.unsupported_grain_reason(card, None) == ""


def test_不声明产品能力并拒绝产品拆分(card, kb):
    support = multitable.product_capability(card, kb)
    assert not support.declared and not support.enabled
    assert card.entity_columns == []
    with pytest.raises(ValueError, match="未声明产品能力"):
        multitable.build_multi(card, _clause(), kb, group_dimension="app_name")


def test_拒绝渠道实体过滤(card, kb):
    from src.tools.query_metric import _entity_filter_error

    message = _entity_filter_error({"channel": "facebook"}, card, kb)
    assert "多表指标，不支持按实体过滤" in message


# ---------------------------------------------------------------------------
# 分区策略：退款按 0，支付与投放 fail-closed
# ---------------------------------------------------------------------------


def test_退款缺分区按0计并在正文注明(kb, tmp_path):
    ds = _ds(_make_fixtures(tmp_path / "fixtures", drop_refund={"20261115"}))
    result = pipeline.run(
        "2026年11月每天的利润",
        llm=StubLLM(intent=_intent()),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert "按 0 计" in result.partition_note
    assert "dwd_trade_refund_di" in result.partition_note
    assert "20261115" in result.partition_note
    # 只写「按 0 计」不够：缺分区更可能是 ETL 没跑完，必须把口径里写明的
    # 后果（利润可能偏高）跟数字放在一起，否则用户会把这个 0 当真。
    assert "利润可能偏高" in result.message
    # HTML 的「数据来源」段与正文读同一个 partition_note，必须一起带上口径后果。
    from src import chart as chart_mod

    meta = chart_mod.render_meta(
        result.card, result.result, result.partition_note, result.card.refresh
    )
    assert "利润可能偏高" in meta
    rows = _rows_by_pt(_to_df(result))
    assert rows["20261115"]["daily_profit"] == pytest.approx(1014 - 293)


def test_投放缺分区拒绝执行(kb, tmp_path):
    ds = _ds(_make_fixtures(tmp_path / "fixtures", drop_spend={"20261115"}))
    result = pipeline.run(
        "2026年11月每天的利润",
        llm=StubLLM(intent=_intent()),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=tmp_path,
    )
    assert not result.ok
    assert "dwd_traffic_xmp_campaign_di" in result.message
    assert "20261115" in result.message


def test_支付缺分区拒绝执行(kb, tmp_path):
    ds = _ds(_make_fixtures(tmp_path / "fixtures", drop_pay={"20261115"}))
    result = pipeline.run(
        "2026年11月每天的利润",
        llm=StubLLM(intent=_intent()),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=tmp_path,
    )
    assert not result.ok
    assert "dwd_trade_payment_di" in result.message
    assert "20261115" in result.message


# ---------------------------------------------------------------------------
# 自然语言端到端
# ---------------------------------------------------------------------------


def test_自然语言_2026年11月每天的利润(kb, tmp_path):
    ds = _ds(_make_fixtures(tmp_path / "fixtures"))
    result = pipeline.run(
        "2026年11月每天的利润",
        llm=StubLLM(intent=_intent("2026年11月")),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert result.card is not None and result.card.metric == "daily_profit"
    assert result.result.row_count == 30
    assert result.result.columns == ["stat_date", "pay", "refund", "media_spend", "daily_profit"]
    assert _pt_key(result.result.rows[0][0]) == "20261101"
    assert _pt_key(result.result.rows[-1][0]) == "20261130"
    assert result.sql.count("FULL OUTER JOIN") == 2
    for table in (
        "sitindw.dwd_trade_payment_di",
        "sitindw.dwd_trade_refund_di",
        "sitindw.dwd_traffic_xmp_campaign_di",
    ):
        assert table in result.sql
    assert result.card.definition in result.message
    assert "统计范围" in result.message
    assert "pt >= '20261101'" in result.message and "pt <= '20261130'" in result.message
    # DP-01：投放是行级 CASE 后求和，跨天合计可加；30 天应该给合计。
    assert "合计" in result.message
    assert "系统暂未证明" not in result.message
    assert "该指标不能跨行相加" not in result.message
    assert "当前日" not in result.message, "回溯区间不该触发当前日不完整提示"
    rows = _rows_by_pt(_to_df(result))
    assert rows["20261101"]["daily_profit"] == pytest.approx(607)
    assert rows["20261130"]["daily_profit"] == pytest.approx(636)


def test_查询窗口包含当前日时提示可能不完整(kb, tmp_path):
    """DP-03：分区存在不等于当天数据写完。

    `20261207` 在美东还是当前日（北京时间凌晨），支付分区仍在写入；
    把它当完整日返回会给出一个会继续变化的数，必须带着提示。
    """
    ds = _ds(_make_fixtures(tmp_path / "fixtures"))
    result = pipeline.run(
        "2026年12月7日利润",
        llm=StubLLM(intent=_intent("2026年12月7日")),
        kb=kb,
        datasource=ds,
        today=date(2026, 12, 7),
        output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert "20261207" in result.message
    assert "当前日" in result.message and "可能不完整" in result.message
    assert "可能仍在写入" in result.message


def test_自然语言_最近一个月按美东解析(kb, tmp_path):
    ds = _ds(_make_fixtures(tmp_path / "fixtures"))
    result = pipeline.run(
        "最近一个月每天的利润",
        llm=StubLLM(intent=_intent("最近一个月")),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert result.result.row_count == 30
    assert _pt_key(result.result.rows[0][0]) == "20261108"
    assert _pt_key(result.result.rows[-1][0]) == "20261207"
    assert "pt >= '20261108'" in result.message
    assert "pt <= '20261207'" in result.message


def test_自然语言按月粒度给出月度利润(kb, tmp_path):
    ds = _ds(_make_fixtures(tmp_path / "fixtures"))
    result = pipeline.run(
        "2026年11月的总利润",
        llm=StubLLM(intent=_intent("2026年11月", dimensions=["月"])),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert result.card is not None and result.card.metric == "daily_profit"
    assert result.result.row_count == 1
    assert "跨天去重人数" not in result.message


def test_必需分量分区存在但0行时拒绝(kb, tmp_path):
    """支付分区还在、但当天 0 行：不能把缺数 coalesce 成 0 后交付利润。"""
    root = _make_fixtures(tmp_path / "fixtures")
    payments = pd.read_csv(root / "dwd_trade_payment_di.csv")
    payments = payments[payments["pt"].astype(str) != "20261102"]
    payments.to_csv(root / "dwd_trade_payment_di.csv", index=False)
    ds = _ds(root)
    result = pipeline.run(
        "2026年11月每天的利润",
        llm=StubLLM(intent=_intent("2026年11月")),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=tmp_path,
    )
    assert not result.ok, result.message
    assert "必需分量" in result.message
    assert "pay" in result.message
    assert "0 行" in result.message


def test_ossie模式也有每日利润且编译为三分量full_join():
    """Ossie 增量模型必须与知识库同步同一张 daily_profit 卡，否则切模式就查不到。"""
    from src.ossie import OssieKnowledgeBase

    ossie_kb = OssieKnowledgeBase()
    ossie_card = ossie_kb.match_metric("每日利润")
    assert ossie_card.metric == "daily_profit"
    assert ossie_card.optional_tables == ["sitindw.dwd_trade_refund_di"]
    assert multitable.validate_card(ossie_card, ossie_kb) == []
    sql = multitable.build_sql(ossie_card, "pt = '20261101'", ossie_kb)
    assert sql.count("FULL OUTER JOIN") == 2
    assert "coalesce(t1.pt, t2.pt) = t3.pt" in sql
    assert "daily_profit" in sql
