"""用真实 mcs 导出取数；运行测试不依赖 mcs 程序或远程服务。"""

import shutil

import pytest
import yaml

from src import pipeline, web
from src.catalog import KnowledgeBaseError
from src.config import MCS_MODEL_PATH
from src.datasource import FixtureDataSource
from src.mcs import McsCatalog
from src.models import QueryConditions
from tests.test_ossie import SemanticStub
from tests.test_pipeline import TODAY
from tests.test_query_conditions import PresentationOnly


@pytest.mark.parametrize(("metric", "dimensions", "plan", "reference"), [
    ("payment_amount", ["产品"], {"filters": [{"column": "is_new_user", "op": "=", "value": True}]},
     "SELECT app_name, SUM(amount) FROM dwd_trade_payment_di "
     "WHERE pt='20260925' AND is_new_user=1 GROUP BY app_name ORDER BY app_name"),
    ("call_revenue", ["订单类型"], {},
     "SELECT order_type, SUM(amount) FROM dwd_social_call_di "
     "WHERE pt='20260925' AND status='PAID' "
     "AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO') "
     "GROUP BY order_type ORDER BY order_type"),
    ("pay_count", [], {}, "SELECT COUNT(*) FROM dwd_trade_payment_di WHERE pt='20260925'"),
    ("pay_uv", [], {}, "SELECT COUNT(DISTINCT user_id) FROM dwd_trade_payment_di WHERE pt='20260925'"),
    ("ug_spend", [], {}, "SELECT SUM(spend) FROM dws_ug_level_stat_di "
     "WHERE pt='20260925' AND level='campaign'"),
    ("ug_roas", [], {}, "SELECT SUM(revenue) / NULLIF(SUM(spend), 0) FROM dws_ug_level_stat_di "
     "WHERE pt='20260925' AND level='campaign'"),
])
def test_export_executes_on_fixture(metric, dimensions, plan, reference, tmp_path):
    kb = McsCatalog(MCS_MODEL_PATH)
    source = FixtureDataSource()
    conditions = QueryConditions(metric=metric, time="2026-09-25", dimensions=dimensions, plan=plan)
    result = pipeline.run(
        "按条件查询", kb=kb, datasource=source, llm=PresentationOnly(),
        conditions=conditions, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    rows = source.execute(reference).values.tolist()
    if dimensions:
        assert {r[0]: r[1] for r in result.result.rows} == pytest.approx(dict(rows))
    else:
        assert result.result.rows[0][0] == pytest.approx(rows[0][0])


def test_daily_unique_payers_do_not_show_a_sum(tmp_path):
    source = FixtureDataSource()
    result = pipeline.run(
        "按天查付费用户数", kb=McsCatalog(MCS_MODEL_PATH), datasource=source, llm=PresentationOnly(),
        conditions=QueryConditions(
            metric="pay_uv", time="2026-09-19到2026-09-25", dimensions=["天"], plan={"order_by": "time"},
        ),
        today=TODAY, output_dir=tmp_path,
    )
    total = source.execute(
        "SELECT COUNT(DISTINCT user_id) FROM dwd_trade_payment_di WHERE pt BETWEEN '20260919' AND '20260925'"
    ).iloc[0, 0]
    assert result.ok, result.message
    assert sum(row[1] for row in result.result.rows) > total
    # 第一段是「查询范围」scope 行，第二段才是数字 headline。
    headline = result.message.split("\n\n")[1]
    assert "各组独立去重" in headline and "合计" not in headline


@pytest.mark.parametrize("confirmed", [True, False])
def test_compiled_query_does_not_resubmit_failed_sql(tmp_path, monkeypatch, confirmed):
    source = FixtureDataSource()
    queries = []

    def fail(sql, **kwargs):
        queries.append(sql)
        raise ValueError("SQL 执行失败示例")

    monkeypatch.setattr(source, "execute", fail)
    conditions = QueryConditions(metric="pay_count", time="昨天", plan={}) if confirmed else None
    llm = PresentationOnly() if confirmed else SemanticStub({"metric": "pay_count", "time": {"expr": "昨天"}})
    result = pipeline.run(
        "昨天的付费笔数", kb=McsCatalog(MCS_MODEL_PATH), datasource=source, llm=llm,
        conditions=conditions, today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok
    assert "SQL 执行失败示例" in result.message
    assert queries == [result.sql]


@pytest.fixture
def local_model(tmp_path):
    path = tmp_path / "model.osi.yaml"
    shutil.copyfile(MCS_MODEL_PATH, path)
    rules = path.with_name("rules.yaml")
    shutil.copyfile(MCS_MODEL_PATH.with_name("rules.yaml"), rules)
    return path, rules


@pytest.mark.parametrize(("problem", "reason"), [
    ("wrong_source", "不是 sitindw.dwd_trade_payment_di"),
    ("unknown_type", "已声明类型"),
    ("missing_required", "required_filters"),
    ("missing_timezone", "timezone"),
    ("invalid_timezone", "分区时区无效"),
    ("no_partition_marker", "在 mcs 导出中标记为分区"),
])
def test_rejects_incomplete_or_ambiguous_query_contract(local_model, problem, reason):
    path, rule_path = local_model
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    rule = yaml.safe_load(rule_path.read_text(encoding="utf-8"))
    model = doc["semantic_model"][0]
    payment = next(item for item in model["metrics"] if item["name"] == "payment_amount")
    table = next(item for item in model["datasets"] if item["source"].endswith(".dwd_trade_payment_di"))
    if problem == "wrong_source":
        payment["expression"]["dialects"][0]["expression"] = "SUM(dwd_social_call_di.amount)"
    elif problem in ("unknown_type", "no_partition_marker"):
        field = "amount" if problem == "unknown_type" else "pt"
        next(item for item in table["fields"] if item["name"] == field).pop("custom_extensions")
    elif problem == "missing_required":
        rule["metrics"]["call_revenue"].pop("required_filters")
    else:
        partition = rule["partitions"]["sitindw.dwd_trade_payment_di"]
        if problem == "missing_timezone":
            partition.pop("timezone")
        else:
            partition["timezone"] = "Invalid/Zone"
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    rule_path.write_text(yaml.safe_dump(rule, allow_unicode=True), encoding="utf-8")
    with pytest.raises(KnowledgeBaseError, match=reason):
        McsCatalog(path)


def test_invalid_mcs_catalog_keeps_last_valid_version(local_model, monkeypatch):
    """热更新失败保留上一版继续服务；首次加载仍 fail-fast，不影响其他模式。"""
    path, rule_path = local_model
    catalog = McsCatalog(path)
    monkeypatch.setattr("src.mcs.get_mcs_catalog", lambda: catalog)
    old = catalog.snapshot()
    clean_rules = rule_path.read_text(encoding="utf-8")
    rule_path.write_text("partitions: {}\nmetrics: {}\n", encoding="utf-8")
    assert not catalog.refresh_if_changed()
    assert catalog.reload_failures == 1
    assert catalog.snapshot().match_metric("支付金额").metric == "payment_amount"
    assert web._query_kb("knowledge").snapshot().match_metric("退款率")
    # 首次加载没有已验证版本可退，必须把配置错误抛出来。
    with pytest.raises(KnowledgeBaseError):
        McsCatalog(path)
    rule_path.write_text(clean_rules.replace("支付金额,", "收款合计,"), encoding="utf-8")
    assert catalog.refresh_if_changed()
    assert catalog.reload_failures == 0
    current = catalog.snapshot()
    assert current.match_metric("收款合计").metric == "payment_amount"
    assert old.match_metric("支付金额").metric == "payment_amount"


# ---------------------------------------------------------------------------
# QW-07 三模式共用指标口径对齐
# ---------------------------------------------------------------------------


def test_三模式共用指标表达式与口径过滤一致():
    """knowledge / Ossie / MCS 的共用指标必须给出同一个口径。

    MCS 曾经漏了 call_revenue 的 order_type 锁定——当前数据里 PAID 行恰好
    只有通话类型，数字暂时一样，但 REFERRAL_BONUS 一旦出现就会多算。
    """
    import re

    from src.guard import required_filter_fragments
    from src.kb import KnowledgeBase
    from src.ossie import OssieKnowledgeBase

    def bare(sql: str) -> str:
        text = " ".join(str(sql).lower().split())
        text = re.sub(r"\s+as\s+[a-z_]\w*\s*$", "", text).replace("`", "")
        text = re.sub(r"\s+", "", text)
        # COUNT(*) 与 COUNT(1) 是同一口径的两种写法
        return text.replace("count(1)", "count(*)")

    modes = {
        "knowledge": {card.metric: card for card in KnowledgeBase().cards},
        "ossie": {card.metric: card for card in OssieKnowledgeBase().cards},
        "mcs": {card.metric: card for card in McsCatalog(MCS_MODEL_PATH).cards},
    }
    required = {"payment_amount", "pay_count", "pay_uv", "call_revenue", "ug_spend", "ug_roas"}
    shared = set.intersection(*(set(cards) for cards in modes.values()))
    assert required <= shared, f"三模式缺共用指标：{sorted(required - shared)}"
    problems: list[str] = []
    for name in sorted(required):
        expressions = {mode: bare(cards[name].compute.expression) for mode, cards in modes.items()}
        if len(set(expressions.values())) != 1:
            problems.append(f"{name} 表达式不一致：{expressions}")
        filters = {
            mode: sorted(required_filter_fragments(cards[name].required_filters))
            for mode, cards in modes.items()
        }
        if len({tuple(value) for value in filters.values()}) != 1:
            problems.append(f"{name} 口径过滤不一致：{filters}")
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize(
    "question",
    ["支付金额和退款金额分别是多少", "收入、投放和 ROI 一起看"],
)
def test_并列双指标在_mcs_也必须澄清零执行(question, tmp_path):
    """MCS 只录入了半边指标时，不能静默只答一个（QW-10）。"""
    source = FixtureDataSource()
    calls: list[str] = []
    original = source.execute

    def execute(sql, **kwargs):
        calls.append(sql)
        return original(sql, **kwargs)

    source.execute = execute
    result = pipeline.run(
        question, kb=McsCatalog(MCS_MODEL_PATH), datasource=source,
        llm=SemanticStub({"metric": "payment_amount", "time": {"expr": "昨天"}}),
        today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and result.result is None
    assert calls == [], "多指标澄清必须 0 执行"
    assert "同时要查" in result.message


def test_mcs_call_revenue_sql_锁定通话订单类型(tmp_path):
    """QW-07：MCS 生成的 SQL 必须同时带 status 与 order_type 两个口径过滤。"""
    result = pipeline.run(
        "按条件查询", kb=McsCatalog(MCS_MODEL_PATH), datasource=FixtureDataSource(),
        llm=PresentationOnly(),
        conditions=QueryConditions(metric="call_revenue", time="2026-09-25", plan={}),
        today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert "status = 'PAID'" in result.sql
    assert "order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')" in result.sql
