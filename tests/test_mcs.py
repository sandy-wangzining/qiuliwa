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
     "WHERE pt='20260925' AND status='PAID' GROUP BY order_type ORDER BY order_type"),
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
    headline = result.message.splitlines()[0]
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


def test_invalid_mcs_catalog_recovers_without_affecting_other_modes(local_model, monkeypatch):
    path, rule_path = local_model
    catalog = McsCatalog(path)
    monkeypatch.setattr("src.mcs.get_mcs_catalog", lambda: catalog)
    old = catalog.snapshot()
    clean_rules = rule_path.read_text(encoding="utf-8")
    rule_path.write_text("partitions: {}\nmetrics: {}\n", encoding="utf-8")
    with pytest.raises(KnowledgeBaseError):
        web._query_kb("mcs").snapshot()
    assert old.match_metric("支付金额").metric == "payment_amount"
    assert web._query_kb("knowledge").snapshot().match_metric("退款率")
    rule_path.write_text(clean_rules.replace("支付金额,", "收款合计,"), encoding="utf-8")
    current = web._query_kb("mcs").snapshot()
    assert current.match_metric("收款合计").metric == "payment_amount"
