"""自由文本完整交给 SQL 模型，归因切片继续按卡片编译，所有 SQL 仍经过护栏。"""

import pytest

from src import multitable, pipeline, query_compile, retrieve
from src.datasource import FixtureDataSource
from src.guard import check_sql
from src.kb import KnowledgeBase
from src.models import Intent, QueryPlan
from src.tools.query_metric import _build_query_sql
from tests.test_pipeline import CALL_BY_APP_SQL, CALL_SQL, TODAY, StubLLM


@pytest.mark.parametrize(
    "condition,predicate,expected",
    [
        ("少于1美元", "< 1", {"low", "zero"}),
        ("不足1美元", "< 1", {"low", "zero"}),
        ("非零", "<> 0", {"high", "low"}),
    ],
)
def test_free_text_filters_reach_sql_generation_and_change_results(tmp_path, condition, predicate, expected):
    (tmp_path / "dwd_social_call_di.csv").write_text(
        "app_name,amount,status,order_type,pt\n"
        "zero,0,PAID,VIDEO_CALL,20260925\n"
        "low,0.5,PAID,VIDEO_CALL,20260925\n"
        "high,5,PAID,VIDEO_CALL,20260925\n", encoding="utf-8",
    )
    (tmp_path / "partitions.json").write_text(
        '{"dwd_social_call_di": ["20260925"]}', encoding="utf-8",
    )
    sql = CALL_BY_APP_SQL.replace(
        "ORDER BY call_revenue DESC", f"HAVING sum(amount) {predicate}\nORDER BY call_revenue DESC",
    )
    question = f"昨天各产品通话收入{condition}的有哪些"
    llm = StubLLM(sql=sql, intent={
        "metric": "call_revenue", "time": {"expr": "昨天"}, "dimensions": ["产品"],
    })
    result = pipeline.run(
        question, llm=llm, kb=KnowledgeBase(), datasource=FixtureDataSource(tmp_path),
        today=TODAY, output_dir=tmp_path / "output",
    )
    assert result.ok, result.message
    assert {row[0] for row in result.result.rows} == expected
    assert "附加筛选" in result.message
    assert "比你问的窄" not in result.message
    assert llm.calls == 1
    assert any(question in prompt and "硬性约束" in prompt for prompt in llm.prompts)


@pytest.mark.parametrize(
    "question,intent,sql",
    [
        ("昨天的通话收入", {"metric": "call_revenue", "time": {"expr": "昨天"}}, CALL_SQL),
        ("昨天各产品的通话收入", {
            "metric": "call_revenue", "time": {"expr": "昨天"}, "dimensions": ["产品"],
        }, CALL_BY_APP_SQL),
        ("近7天每天的通话收入", {
            "metric": "call_revenue", "time": {"expr": "近7天"}, "dimensions": ["天"],
        }, CALL_SQL.replace("SELECT sum(amount)", "SELECT pt AS stat_date, sum(amount)").replace(
            "pt = '20260925'", "pt >= '20260919' AND pt <= '20260925'",
        ) + "\nGROUP BY pt ORDER BY stat_date"),
        ("Facebook昨天的投放花费", {
            "metric": "ug_spend", "time": {"expr": "昨天"},
            "entity": {"type": "channel", "value": "Facebook"},
        }, "SELECT sum(spend) AS ug_spend FROM sitindw.dws_ug_level_stat_di "
        "WHERE pt = '20260925' AND level = 'campaign' AND lower(channel) = lower('Facebook')"),
    ],
)
def test_free_text_queries_use_sql_model_and_preserve_basic_constraints(tmp_path, question, intent, sql):
    llm = StubLLM(sql=sql, intent=intent)
    result = pipeline.run(
        question, llm=llm, kb=KnowledgeBase(), datasource=FixtureDataSource(),
        today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert llm.calls == 1
    assert result.result is not None and result.result.row_count > 0
    if "天" in intent.get("dimensions", []):
        assert result.result.row_count == 7
    if intent.get("entity"):
        assert "lower(channel) = lower('Facebook')" in result.sql


def test_all_single_table_cards_compile_and_pass_strict_guard():
    kb = KnowledgeBase()
    for card in kb.cards:
        if card.is_multi_table:
            continue
        clause = "pt = '20260925'"
        for dimensions in ([], card.entity_column_names[:1]):
            sql = _build_query_sql(
                card=card, dimensions=dimensions, time_expressions=["pt"], grain_aliases=["stat_date"],
                clause=clause, entity_filters={},
            )
            verdict = check_sql(
                sql, kb.allowed_table_names(), required_measure=card.compute.expression,
                required_filters=multitable.declared_filters(card, clause), required_expressions=["pt"],
                partition_range=("20260925", "20260925"),
            )
            assert verdict.ok, f"{card.metric}: {verdict.reason}"


def test_card_or_filter_cannot_escape_partition():
    kb = KnowledgeBase()
    card = kb.match_metric("call_revenue").model_copy(deep=True)
    card.required_filters = ["status = 'PAID' OR status <> 'PAID'"]
    sql = _build_query_sql(
        card=card, dimensions=[], time_expressions=[], grain_aliases=[],
        clause="pt = '20260925'", entity_filters={},
    )
    ds = FixtureDataSource()
    result = ds.execute(sql).iloc[0, 0]
    expected = ds.execute(
        "SELECT sum(amount) FROM dwd_social_call_di WHERE pt = '20260925'"
    ).iloc[0, 0]
    assert result == pytest.approx(expected)


def test_ranking_keeps_model_order_limit_and_truncation_notice(tmp_path):
    llm = StubLLM(
        sql=CALL_BY_APP_SQL + "\nLIMIT 1",
        intent={"metric": "call_revenue", "time": {"expr": "昨天"}, "dimensions": ["产品"]},
    )
    result = pipeline.run(
        "昨天通话收入排名前1的产品", llm=llm, kb=KnowledgeBase(), datasource=FixtureDataSource(),
        today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert llm.calls == 1
    assert result.result.row_count == 1
    assert result.result.truncated
    assert "LIMIT 1" in result.message


def _compile_payment(
    question: str, plan: QueryPlan, *, grain: str | None = None,
    required_rank: int | None = None, plan_confirmed: bool = False,
) -> str:
    """直接编译一条受限查询：不调用模型。"""
    kb = KnowledgeBase()
    card = kb.match_metric("payment_amount")
    ctx = retrieve.build_context(card, [], kb, time_grains=[grain] if grain else [])
    intent = Intent(metric="payment_amount", plan=plan)
    return query_compile.compile_sql(
        question, ctx, intent, "pt >= '20260901' AND pt <= '20260930'", {}, 100,
        llm=None, model="", table=kb.table(card.source_table), plan_confirmed=plan_confirmed,
        required_rank=required_rank,
    )


def test_时间粒度查询_模型默认按值排序被纠正为按时间():
    """R-P2-03：「各天」只要求时间粒度，模型默认 order_by=metric 不能打乱日期轴。"""
    sql = _compile_payment("2026年9月各天的支付金额", QueryPlan(order_by="metric"), grain="day")
    assert "ORDER BY stat_date ASC" in sql, sql


def test_时间粒度排名查询_仍按指标降序():
    """R-P2-03 对照：有排名词时保留按值排序。"""
    sql = _compile_payment(
        "2026年9月支付金额最高的前3天", QueryPlan(order_by="metric", limit=3), grain="day",
    )
    assert "ORDER BY payment_amount DESC" in sql, sql


def test_时间粒度明确按值排序_保持按指标():
    """R-P2-03 对照：原话明确「按金额从高到低」时不能被改成时间序。"""
    sql = _compile_payment(
        "2026年9月各天的支付金额，按金额从高到低", QueryPlan(order_by="metric"), grain="day",
    )
    assert "ORDER BY payment_amount DESC" in sql, sql


def test_时间粒度中文数字排名_代码解析出的TopN保持按指标():
    """R-P2-03 对照：「前十名」由代码解析成 required_rank，不能被改成时间序。"""
    sql = _compile_payment(
        "2026年9月各天支付金额前十名", QueryPlan(order_by="time"), grain="day", required_rank=10,
    )
    assert "ORDER BY payment_amount DESC" in sql, sql
    assert "LIMIT 10" in sql, sql


def test_时间粒度最多N天_按指标降序而不是最早N天():
    """R2-P0-01：「最多的3天」不能被时间序改成 9 月 1~3 日。"""
    sql = _compile_payment(
        "2026年9月各天支付金额最多的3天", QueryPlan(order_by="time", limit=3), grain="day",
    )
    assert "ORDER BY payment_amount DESC" in sql, sql
    assert "LIMIT 3" in sql, sql


def test_时间粒度最高_按指标降序():
    """R2-P0-01：「最高」即使模型 plan 写了 time，也要按值排序。"""
    sql = _compile_payment(
        "近7天支付金额最高的一天", QueryPlan(order_by="time"), grain="day",
    )
    assert "ORDER BY payment_amount DESC" in sql, sql


def test_条件编辑器显式按指标降序不被时间序覆盖():
    """R2-P1-02：用户已确认 order_by=metric + descending，必须尊重。"""
    sql = _compile_payment(
        "2026年9月各天的支付金额",
        QueryPlan(order_by="metric", descending=True), grain="day", plan_confirmed=True,
    )
    assert "ORDER BY payment_amount DESC" in sql, sql
