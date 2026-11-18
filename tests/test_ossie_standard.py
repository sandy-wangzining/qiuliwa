"""官方 schema/示例与原生字段的真实执行；不把项目扩展当成标准核心。"""

import copy
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from src import pipeline
from src.datasource import FixtureDataSource
from src.kb import KnowledgeBase, KnowledgeBaseError
from src.models import QueryConditions
from src.ossie import MODEL_PATH, OssieKnowledgeBase, export_model
from src.ossie_format import (
    VERSION, expression, load_document, normalize_document, resolve_metric, validate_document,
)
from tests.test_pipeline import TODAY
from tests.test_query_conditions import PresentationOnly

OFFICIAL = Path(__file__).parent / "fixtures" / "ossie" / "renamed_fields.yaml"


def native_document():
    return {
        "version": VERSION, "name": "native",
        "ai_context": {"instructions": "保留用户确认的范围"},
        "datasets": [{
            "name": "payments", "source": "sitindw.dwd_trade_payment_di",
            "fields": [
                {"name": "day", "expression": {"sql": "pt"}, "datatype": "String",
                 "dimension": {"is_time": True}},
                {"name": "product", "label": "产品", "expression": {"sql": "app_name"},
                 "ai_context": {"synonyms": ["应用"]}},
                {"name": "usd", "expression": {"sql": "amount / 100"}, "datatype": "Decimal"},
                {"name": "os", "expression": {"sql": "platform"}, "datatype": "String"},
                {"name": "payer", "expression": {"sql": "user_id"}, "datatype": "Integer"},
                {"name": "amount", "expression": {"sql": "amount * 2"}, "datatype": "Decimal"},
            ],
            "ai_context": {"instructions": "金额单位是美元"},
            "metrics": [{
                "name": "native_revenue", "expression": {"sql": "sum(usd)"},
                "ai_context": {"synonyms": ["原生收入"], "examples": ["昨天按产品看原生收入"]},
            }],
            "nonportable_extensions": [{"vendor_name": "QIULIWA", "data": {
                "partition": {"key": "pt", "format": "yyyymmdd", "timezone": "America/New_York"},
            }}],
        }],
    }


def write_model(tmp_path, document):
    path = tmp_path / "native.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    return path


def run_native(tmp_path, document, *, metric="native_revenue", dimensions=None, plan=None):
    kb = OssieKnowledgeBase(write_model(tmp_path, document))
    result = pipeline.run(
        "按条件查询", kb=kb, datasource=FixtureDataSource(), llm=PresentationOnly(),
        conditions=QueryConditions(
            metric=metric, time="2026-09-25", dimensions=dimensions or [], plan=plan or {},
        ),
        today=TODAY, output_dir=tmp_path / "charts",
    )
    return kb, result


def test_official_renamed_fields_example_resolves_declared_fields():
    document = load_document(OFFICIAL)
    validate_document(document)
    fields = {dataset["name"]: {
        field["name"].lower(): expression(field) for field in dataset["fields"]
    } for dataset in document["datasets"]}
    revenue = next(metric for metric in document["metrics"] if metric["name"] == "total_revenue")
    resolved, used = resolve_metric(expression(revenue), fields)
    assert used == {"orders"}
    with closing(sqlite3.connect(":memory:")) as source:
        source.execute("CREATE TABLE native_orders(total_cents REAL)")
        source.executemany("INSERT INTO native_orders VALUES (?)", [(1234,), (5600,), (None,)])
        actual = source.execute("SELECT " + resolved + " AS total FROM native_orders").fetchone()[0]
        assert actual == pytest.approx(68.34)
    with pytest.raises(ValueError, match="未声明字段"):
        resolve_metric("sum(orders.o_totalprice)", fields)


def test_native_dataset_metric_and_computed_field_match_reference_sql(tmp_path):
    kb, result = run_native(tmp_path, native_document(), dimensions=["应用"])
    assert result.ok, result.message
    expected = FixtureDataSource().execute(
        "SELECT app_name, sum(amount / 100.0) FROM dwd_trade_payment_di "
        "WHERE pt='20260925' GROUP BY app_name"
    )
    assert {row[0]: float(row[1]) for row in result.result.rows} == pytest.approx({
        row[0]: float(row[1]) for row in expected.itertuples(index=False, name=None)
    })
    card = kb.match_metric("payments.native_revenue")
    assert kb.match_metric("原生收入") is card
    assert "保留用户确认的范围" in card.compute.note and "金额单位是美元" in card.compute.note
    assert "昨天按产品看原生收入" in card.compute.note
    assert next(column for column in card.entity_columns if column.name == "usd").type == "decimal"
    assert "AS product" in result.sql and "sum((amount / 100))" in result.sql.lower()


def test_boolean_filters_use_renamed_and_computed_field_types(tmp_path):
    document = native_document()
    document["datasets"][0]["fields"].extend([
        {"name": "new_user", "expression": {"sql": "is_new_user"}, "datatype": "Integer"},
        {"name": "is_new_user", "expression": {"sql": "is_new_user = 1"}, "datatype": "Boolean"},
    ])
    _, result = run_native(tmp_path, document, plan={"filters": [
        {"column": "new_user", "op": "in", "value": [True, False]},
        {"column": "is_new_user", "op": "=", "value": True},
    ]})
    assert result.ok, result.message
    assert "(is_new_user) IN (1, 0)" in result.sql
    assert "(is_new_user = 1) = TRUE" in result.sql
    expected = FixtureDataSource().execute(
        "SELECT SUM(amount / 100.0) FROM dwd_trade_payment_di WHERE pt='20260925' AND is_new_user=1"
    ).iloc[0, 0]
    assert result.result.rows[0][0] == pytest.approx(expected)


@pytest.mark.parametrize("text,multiplier", [("sum(amount)", 2), ("sum(SOURCE.amount)", 1)])
def test_dataset_metric_distinguishes_field_from_source_column(tmp_path, text, multiplier):
    document = native_document()
    document["datasets"][0]["metrics"][0]["expression"] = {"sql": text}
    _, result = run_native(tmp_path, document)
    expected = FixtureDataSource().execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di WHERE pt='20260925'"
    ).iloc[0, 0]
    assert result.ok and result.result.rows[0][0] == pytest.approx(expected * multiplier), result.message


def test_model_scoped_field_reference_and_string_literal_are_separate(tmp_path):
    document = native_document()
    document["metrics"] = [{"name": "literal_metric", "expression": {
        "sql": "sum(case when payments.os = 'product' then payments.usd else 0 end)",
    }}]
    _, result = run_native(tmp_path, document, metric="literal_metric")
    assert result.ok and result.result.rows[0][0] == 0, result.message
    assert "platform = 'product'" in result.sql
    assert "amount / 100" in result.sql


def test_native_time_role_controls_time_sorting(tmp_path):
    _, result = run_native(
        tmp_path, native_document(), dimensions=["day"], plan={"order_by": "time"},
    )
    assert result.ok and "ORDER BY day ASC" in result.sql, result.message


@pytest.mark.parametrize("aggregate,empty", [
    ("sum(usd)", None), ("count(*)", 0), ("count(distinct payer)", 0), ("avg(usd)", None),
])
def test_intrinsic_filter_preserves_nonmatching_groups(tmp_path, aggregate, empty):
    document = native_document()
    document["datasets"][0]["metrics"][0]["expression"] = {
        "sql": aggregate + " FILTER (WHERE os = 'ios')",
    }
    _, result = run_native(tmp_path, document, dimensions=["os"])
    assert result.ok, result.message
    rows = dict(result.result.rows)
    assert "android" in rows and rows["android"] == empty
    assert rows["ios"] > 0 and "CASE WHEN platform = 'ios'" in result.sql
    assert "platform = 'ios'" not in result.sql.split("WHERE", 1)[1].split("GROUP BY", 1)[0]


def test_measure_alias_comparison_still_requires_explicit_row_scope(tmp_path):
    from tests.test_ossie import SemanticStub

    kb = OssieKnowledgeBase(write_model(tmp_path, native_document()))
    result = pipeline.run(
        "昨天原生收入超过10的产品", kb=kb, datasource=FixtureDataSource(),
        llm=SemanticStub(
            {"metric": "native_revenue", "time": {"expr": "昨天"},
             "dimensions": ["product"], "filters": ["原生收入超过10"]},
            {"filters": [{"column": "usd", "op": ">", "value": 10}]},
        ), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and "having" in result.message


@pytest.mark.parametrize("change", ["unknown", "unqualified", "source_in_model", "cross_dataset", "agg"])
def test_invalid_or_unsupported_metric_references_fail_before_query(tmp_path, change):
    document = native_document()
    expressions = {
        "unknown": "sum(payments.missing)", "unqualified": "sum(usd)",
        "source_in_model": "sum(source.amount)", "cross_dataset": "sum(other.usd)",
        "agg": "AGG(payments.native_revenue)",
    }
    document["metrics"] = [{"name": "invalid", "expression": {"sql": expressions[change]}}]
    with pytest.raises(KnowledgeBaseError):
        OssieKnowledgeBase(write_model(tmp_path, document))


@pytest.mark.parametrize("field", [
    "typo_property", "bad_time_role", "bad_extension", "duplicate_name", "key",
])
def test_schema_and_reference_errors_are_not_silently_ignored(tmp_path, field):
    document = native_document()
    dataset = document["datasets"][0]
    if field == "typo_property":
        document["datsets"] = []
    elif field == "bad_time_role":
        dataset["fields"][0]["dimension"]["is_time"] = "true"
    elif field == "bad_extension":
        dataset["nonportable_extensions"][0]["data"] = "{}"
    elif field == "duplicate_name":
        dataset["metrics"].append(copy.deepcopy(dataset["metrics"][0]))
    else:
        dataset["primary_key"] = ["app_name"]
    with pytest.raises(KnowledgeBaseError):
        OssieKnowledgeBase(write_model(tmp_path, document))


@pytest.mark.parametrize("bad", ["duplicate", "cycle", "nan", "date"])
def test_official_loader_rejects_silent_data_loss_and_non_json_values(tmp_path, bad):
    samples = {
        "duplicate": "name: first\nname: second\n",
        "cycle": "name: model\nloop: &loop [*loop]\n",
        "nan": "value: .nan\n", "date": "value: 2026-09-25\n",
    }
    path = tmp_path / "bad.yaml"
    path.write_text(samples[bad], encoding="utf-8")
    with pytest.raises((ValueError, yaml.YAMLError)):
        load_document(path)


def test_portable_expression_precedence_and_open_vendor_tokens():
    node = {"expression": {"sql": "sum(amount)", "dialects": [
        {"dialect": "OTHER_ENGINE", "expression": "arbitrary_other_language()"},
        {"dialect": "OSSIE_SQL_2026", "expression": "sum(amount) * 99"},
    ]}}
    assert expression(node).lower() == "sum(amount)"
    node["expression"]["dialects"].append({"dialect": "MAXCOMPUTE", "expression": "sum(amount) * 2"})
    assert expression(node) == "sum(amount) * 2"


def test_legacy_import_and_native_dump_preserve_all_existing_metrics(tmp_path):
    original = yaml.safe_load(MODEL_PATH.read_text(encoding="utf-8"))
    migrated = normalize_document(original)
    assert original["version"] == "0.2.0.dev0" and migrated["version"] == VERSION
    validate_document(migrated)
    legacy = OssieKnowledgeBase()
    path = write_model(tmp_path, legacy.document)
    native = OssieKnowledgeBase(path)
    assert {card.metric: card.model_dump() for card in legacy.cards} == {
        card.metric: card.model_dump() for card in native.cards
    }


def test_export_uses_official_core_fields_and_object_extensions(tmp_path):
    path = tmp_path / "export.yaml"
    export_model(KnowledgeBase(), path)
    document = load_document(path)
    validate_document(document)
    assert document["version"] == VERSION
    assert "custom_extensions" not in json.dumps(document)
    payment = next(dataset for dataset in document["datasets"] if dataset["name"] == "dwd_trade_payment_di")
    platform = next(field for field in payment["fields"] if field["name"] == "platform")
    assert "系统" in platform["ai_context"]["synonyms"]
    assert platform["datatype"] == "String"
    assert all(isinstance(entry["data"], dict) for entry in payment["nonportable_extensions"])


def test_same_metric_name_in_two_datasets_keeps_qualified_identity(tmp_path):
    document = native_document()
    other = copy.deepcopy(document["datasets"][0])
    other["name"], other["source"] = "refunds", "sitindw.dwd_trade_refund_di"
    document["datasets"].append(other)
    kb = OssieKnowledgeBase(write_model(tmp_path, document))
    assert kb.match_metric("payments.native_revenue").metric == "payments__native_revenue"
    assert kb.match_metric("refunds.native_revenue").metric == "refunds__native_revenue"
    assert len(kb.cards) == 2


def test_source_identifiers_are_case_insensitive(tmp_path):
    document = native_document()
    dataset = document["datasets"][0]
    dataset["nonportable_extensions"][0]["data"]["column_types"] = {
        "pt": "string", "app_name": "string", "amount": "decimal", "platform": "string", "user_id": "bigint",
    }
    dataset["fields"][2]["expression"]["sql"] = "AMOUNT / 100"
    _, result = run_native(tmp_path, document)
    assert result.ok and result.result.rows[0][0] > 0, result.message


def test_portable_quoted_identifiers_are_columns_not_string_literals(tmp_path):
    document = native_document()
    dataset = document["datasets"][0]
    dataset["fields"][2]["expression"]["sql"] = '"amount" / 100'
    dataset["metrics"][0]["expression"]["sql"] = 'sum("usd")'
    _, result = run_native(tmp_path, document)
    expected = FixtureDataSource().execute(
        "SELECT sum(amount / 100.0) FROM dwd_trade_payment_di WHERE pt='20260925'"
    ).iloc[0, 0]
    assert result.ok and result.result.rows[0][0] == pytest.approx(expected), result.message


@pytest.mark.parametrize("bad", ["typo", "duplicate", "replace_source"])
def test_overlay_does_not_hide_unsupported_or_conflicting_properties(tmp_path, bad):
    path = write_model(tmp_path, native_document())
    patch = {"version": VERSION, "name": "native", "datasets": [{"name": "payments"}]}
    if bad == "typo":
        patch["datasets"][0]["fieldz"] = []
    elif bad == "duplicate":
        patch["datasets"].append(copy.deepcopy(patch["datasets"][0]))
    else:
        patch["datasets"][0]["source"] = "other_project.dwd_trade_payment_di"
    (tmp_path / "extra.yaml").write_text(yaml.safe_dump(patch), encoding="utf-8")
    with pytest.raises(KnowledgeBaseError):
        OssieKnowledgeBase(path)
