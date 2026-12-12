"""Ossie 模式必须独立读取语义定义、编译受限查询，并保留历史中的模式。"""

import json
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from src import kb as knowledge_module
from src import ossie, pipeline, web
from src.conversation import Conversation, Turn
from src.datasource import FixtureDataSource
from src.harness.loop import AgentResult
from src.history import SqliteConversationStore
from src.kb import KnowledgeBase, KnowledgeBaseError
from src.models import Intent
from src.ossie import MODEL_PATH, OssieKnowledgeBase
from src.retrieve import resolve_dimensions
from tests.test_pipeline import StubLLM, TODAY


class SemanticStub(StubLLM):
    def __init__(self, intent, plan=None):
        super().__init__(intent=intent)
        self.plan = plan or {}
        self.plan_calls = 0

    def complete(self, system, user, **kwargs):
        if "语义查询参数" in system:
            self.plan_calls += 1
            return json.dumps(self.plan)
        return super().complete(system, user, **kwargs)


@pytest.fixture(scope="module")
def semantic_kb():
    return OssieKnowledgeBase()


@pytest.mark.parametrize(
    "question,intent,plan,reference",
    [
        ("昨天新用户支付多少", {"metric": "payment_amount", "filters": ["新用户"]}, {
            "filters": [{"column": "is_new_user", "op": "=", "value": 1}],
        }, "SELECT sum(amount) FROM dwd_trade_payment_di WHERE pt='20260925' AND is_new_user=1"),
        ("昨天充值最多的3个产品", {"metric": "payment_amount", "dimensions": ["产品"]}, {
            "limit": 3,
        }, "SELECT app_name, sum(amount) AS v FROM dwd_trade_payment_di "
           "WHERE pt='20260925' GROUP BY app_name ORDER BY v DESC LIMIT 3"),
        ("昨天产品支付超过200的", {
            "metric": "payment_amount", "dimensions": ["产品"], "filters": ["支付金额超过200"],
        }, {
            "having": [{"op": ">", "value": 200}],
        }, "SELECT app_name, sum(amount) AS v FROM dwd_trade_payment_di "
           "WHERE pt='20260925' GROUP BY app_name HAVING sum(amount)>200 ORDER BY v DESC"),
        ("昨天ios和安卓分别支付多少", {
            "metric": "payment_amount", "dimensions": ["平台"], "filters": ["平台为ios或安卓"],
        }, {
            "filters": [{"column": "platform", "op": "in", "value": ["ios", "android"]}],
        }, "SELECT platform, sum(amount) AS v FROM dwd_trade_payment_di "
           "WHERE pt='20260925' AND platform IN ('ios','android') GROUP BY platform ORDER BY v DESC"),
    ],
)
def test_semantic_queries_compile_and_match_fixture(semantic_kb, tmp_path, question, intent, plan, reference):
    llm = SemanticStub({"time": {"expr": "昨天"}, **intent}, plan)
    datasource = FixtureDataSource()
    result = pipeline.run(
        question, llm=llm, kb=semantic_kb, datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    expected = datasource.execute(reference)
    assert len(result.result.rows) == len(expected)
    for actual, row in zip(result.result.rows, expected.itertuples(index=False, name=None), strict=True):
        assert list(actual[:-1]) == list(row[:-1])
        assert float(actual[-1]) == pytest.approx(float(row[-1]))
    assert llm.plan_calls == 1 and llm.calls == 0, "Ossie 模型只能填参数，不能直接写 SQL"


@pytest.mark.parametrize("metric", ["refund_rate", "net_revenue"])
def test_multitable_metrics_keep_preaggregation_and_partition_guards(semantic_kb, tmp_path, metric):
    result = pipeline.run(
        "昨天" + metric, llm=SemanticStub({"metric": metric, "time": {"expr": "昨天"}}),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert "FULL OUTER JOIN" in result.sql and result.sql.count("GROUP BY pt") == 2
    assert result.sql.count("20260925") == 2


@pytest.mark.parametrize(
    "plan",
    [
        {"sql": "SELECT 1"},
        {"table": "another_table"},
        {"filters": [{"column": "pt", "op": "=", "value": "20200101"}]},
        {"filters": [{"column": "invented_field", "op": "=", "value": "x"}]},
        {"filters": [{"column": "platform", "op": "in", "value": []}]},
        {"limit": 1000000},
        {"unsupported": "无法明确这几天是哪几天"},
        {"having": [{"op": ">", "value": 0}]},
    ],
)
def test_unsafe_or_unsupported_parameters_do_not_execute(semantic_kb, tmp_path, plan):
    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError("非法语义参数不能执行查询")

    datasource.execute = forbidden
    result = pipeline.run(
        "昨天的支付金额", llm=SemanticStub({"metric": "payment_amount", "time": {"expr": "昨天"}}, plan),
        kb=semantic_kb, datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and result.card.metric == "payment_amount"


@pytest.mark.parametrize(
    "plan, direction",
    [({"order_by": "time"}, "ASC"), ({"order_by": "time", "descending": True}, "DESC")],
)
def test_time_trend_defaults_to_ascending(semantic_kb, tmp_path, plan, direction):
    """模型省略 descending 时，时间趋势必须是升序；显式要求才倒序。"""
    result = pipeline.run(
        "近7天支付金额按天看",
        llm=SemanticStub(
            {"metric": "payment_amount", "time": {"expr": "近7天"}, "dimensions": ["按天"]},
            plan,
        ),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert f"ORDER BY stat_date {direction}" in result.sql


def test_multitable_expression_allows_numeric_constants(tmp_path):
    """`0.5` 是常量，不是未替换的 `别名.列名`；不能因此拒绝整个模型。"""
    document = yaml.safe_load(MODEL_PATH.read_text(encoding="utf-8"))
    metric = next(item for item in document["metrics"] if item["name"] == "refund_rate")
    metric["expression"]["dialects"][0]["expression"] = (
        "coalesce(sum(dwd_trade_refund_di.amount), 0) / "
        "sum(dwd_trade_payment_di.amount) * 0.5"
    )
    path = tmp_path / "semantic.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    model = OssieKnowledgeBase(path)
    assert model.match_metric("refund_rate").compute.expression == (
        "coalesce(refund, 0) / payment * 0.5"
    )


def test_invalid_metric_name_is_rejected(tmp_path):
    document = yaml.safe_load(MODEL_PATH.read_text(encoding="utf-8"))
    document["metrics"][0]["name"] = "not a name"
    path = tmp_path / "semantic.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    with pytest.raises(KnowledgeBaseError, match="合法 name"):
        OssieKnowledgeBase(path)


def test_ossie_expression_is_authoritative_and_hot_reloads(tmp_path, monkeypatch):
    document = yaml.safe_load(MODEL_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "semantic.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")

    def no_markdown(*args, **kwargs):
        raise AssertionError("Ossie 运行时不能回读 Markdown 卡片")

    monkeypatch.setattr("src.kb.load_metric_cards", no_markdown)
    model = OssieKnowledgeBase(path)
    metric = next(metric for metric in document["metrics"] if metric["name"] == "payment_amount")
    metric["expression"]["dialects"][0]["expression"] += " * 2"
    stamp = path.stat().st_mtime_ns
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    os.utime(path, ns=(stamp + 1_000_000_000, stamp + 1_000_000_000))
    assert model.refresh_if_changed()
    assert model.match_metric("支付金额").compute.expression == "sum(amount) * 2"


def test_missing_model_file_keeps_last_version(tmp_path):
    """热更新读到坏文件/缺文件时保留上一版；首次构造仍 fail-fast。"""
    path = tmp_path / "semantic.yaml"
    path.write_text(MODEL_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    model = OssieKnowledgeBase(path)
    old = model.match_metric("支付金额").compute.expression
    path.unlink()
    assert not model.refresh_if_changed()
    assert model.reload_failures == 1
    assert model.snapshot().match_metric("支付金额").compute.expression == old
    with pytest.raises(KnowledgeBaseError, match="无法读取"):
        OssieKnowledgeBase(path)


def test_invalid_model_keeps_last_version_and_recovers(tmp_path):
    """手改出语法错误时 snapshot 继续服务旧版；修好后再热更新成功。"""
    document = yaml.safe_load(MODEL_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "semantic.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    model = OssieKnowledgeBase(path)
    old = model.match_metric("支付金额").compute.expression
    stamp = path.stat().st_mtime_ns
    path.write_text("version: [broken\n", encoding="utf-8")
    os.utime(path, ns=(stamp + 1_000_000_000, stamp + 1_000_000_000))
    assert not model.refresh_if_changed()
    assert model.reload_failures == 1
    assert model.snapshot().match_metric("支付金额").compute.expression == old
    metric = next(metric for metric in document["metrics"] if metric["name"] == "payment_amount")
    metric["expression"]["dialects"][0]["expression"] += " * 2"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    os.utime(path, ns=(stamp + 2_000_000_000, stamp + 2_000_000_000))
    assert model.refresh_if_changed()
    assert model.reload_failures == 0
    assert model.match_metric("支付金额").compute.expression == "sum(amount) * 2"


OVERLAY_METRICS = [
    "avg_order_value", "arppu", "orders_per_payer", "new_user_payment_share",
    "refund_uv", "avg_refund_amount", "refund_user_rate", "call_avg_revenue",
    "call_success_rate", "call_avg_duration",
]


def test_overlay_adds_metrics_and_computed_dimensions(semantic_kb):
    for name in OVERLAY_METRICS:
        assert semantic_kb.match_metric(name).metric == name
    card = semantic_kb.match_metric("payment_amount")
    band = next(column for column in card.entity_columns if column.name == "amount_band")
    assert "金额档位" in band.synonyms
    assert band.expression.startswith("case when amount")
    assert resolve_dimensions(card, ["金额档位"], semantic_kb).columns == ["amount_band"]


def test_single_table_cards_do_not_inherit_physical_columns_as_dimensions(semantic_kb):
    """单表卡只能拆卡片声明的维度 + 增量文件的计算维度，不能继承全部物理字段。"""
    for name in ("female_reply_rate", "pwa_video_income"):
        card = semantic_kb.match_metric(name)
        assert [column.name for column in card.entity_columns] == []
        for dimension in ("user_id", "latitude", "longitude", "record_id", "video_ring_ctr"):
            with pytest.raises(KnowledgeBaseError):
                resolve_dimensions(card, [dimension], semantic_kb)
    # dau 只有明确声明的 3 个维度，绝不是整张埋点表的全部物理字段。
    dau = semantic_kb.match_metric("dau")
    assert [column.name for column in dau.entity_columns] == ["app_name", "platform"]
    for dimension in ("user_id", "ssid", "event", "params", "raw_value"):
        with pytest.raises(KnowledgeBaseError):
            resolve_dimensions(dau, [dimension], semantic_kb)
    assert resolve_dimensions(
        semantic_kb.match_metric("payment_amount"), ["金额档位", "支付小时"], semantic_kb,
    ).columns == ["amount_band", "pay_hour"]

    # 共用卡的可拆维度 ⊆ 知识库卡片声明 ∪ 增量文件的计算维度。
    declared = {card.metric: card for card in KnowledgeBase().cards}
    computed = {"amount_band", "pay_hour", "refund_hour", "duration_band"}
    for snapshot in semantic_kb.cards:
        card = declared.get(snapshot.metric)
        if card is None:
            continue
        allowed = {column.name for column in card.entity_columns} | computed
        extra = {column.name for column in snapshot.entity_columns} - allowed
        assert not extra, f"{snapshot.metric} 继承了未声明的维度：{sorted(extra)}"


def test_平均通话时长只指向一张卡(semantic_kb):
    """主快照与增量文件都声明了这个别名时，用户问它必须命中同一张卡。"""
    matched = [
        card.metric for card in semantic_kb.cards
        if any(alias.lower() == "平均通话时长" for alias in [card.metric, *card.aliases])
    ]
    assert matched == ["call_duration_avg"]
    assert semantic_kb.match_metric("平均通话时长").metric == "call_duration_avg"


def test_overlay_metrics_are_not_in_the_markdown_knowledge_base():
    """这些是语义层补充的能力；知识库模式应当明确说不认识，而不是猜一个。"""
    kb = KnowledgeBase()
    with pytest.raises(KnowledgeBaseError):
        kb.match_metric("arppu")
    card = kb.match_metric("payment_amount")
    with pytest.raises(KnowledgeBaseError):
        resolve_dimensions(card, ["金额档位"], kb)


@pytest.mark.parametrize("metric", OVERLAY_METRICS)
def test_overlay_metrics_execute(semantic_kb, tmp_path, metric):
    result = pipeline.run(
        f"昨天{metric}", llm=SemanticStub({"metric": metric, "time": {"expr": "昨天"}}),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert f"AS {metric}" in result.sql


def test_computed_dimension_groups_and_filters(semantic_kb, tmp_path):
    grouped = pipeline.run(
        "昨天各金额档位的支付金额", llm=SemanticStub({
            "metric": "payment_amount", "time": {"expr": "昨天"}, "dimensions": ["金额档位"],
        }),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert grouped.ok, grouped.message
    assert grouped.result.row_count == 3
    assert "AS amount_band" in grouped.sql and "GROUP BY case when amount" in grouped.sql

    filtered = pipeline.run(
        "昨天金额档位为high的支付金额", llm=SemanticStub({
            "metric": "payment_amount", "time": {"expr": "昨天"}, "filters": ["金额档位为high"],
        }, {"filters": [{"column": "amount_band", "op": "=", "value": "HIGH"}]}),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert filtered.ok, filtered.message
    assert "= 'high'" in filtered.sql


def test_computed_dimension_numeric_values_are_zero_padded(semantic_kb, tmp_path):
    result = pipeline.run(
        "昨天8点的支付金额", llm=SemanticStub({
            "metric": "payment_amount", "time": {"expr": "昨天"}, "filters": ["支付小时为8点"],
        }, {"filters": [{"column": "pay_hour", "op": "=", "value": "8"}]}),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert "= '08'" in result.sql


def test_overlay_file_is_hot_reloaded(tmp_path):
    shutil.copy(MODEL_PATH, tmp_path / "sitin.yaml")
    shutil.copy(MODEL_PATH.with_name("extra.yaml"), tmp_path / "extra.yaml")
    model = OssieKnowledgeBase(tmp_path / "sitin.yaml")
    assert model.match_metric("arppu")
    stamp = (tmp_path / "extra.yaml").stat().st_mtime_ns
    os.utime(tmp_path / "extra.yaml", ns=(stamp + 1_000_000_000,) * 2)
    assert model.refresh_if_changed()


def test_dataset_dimensions_carry_synonyms_and_values(semantic_kb):
    card = semantic_kb.match_metric("payment_amount")
    platform = next(column for column in card.entity_columns if column.name == "platform")
    assert {"平台", "系统", "操作系统"} <= set(platform.synonyms)
    assert {"ios", "android", "unknown"} <= set(platform.values)


@pytest.mark.parametrize(
    "dimension, column",
    [("付费类型", "product_type"), ("应用", "app_name"), ("平台", "platform")],
)
def test_semantic_layer_synonyms_resolve_dimensions(semantic_kb, dimension, column):
    """别名维护在模型的 dataset dimensions 里，不靠代码里再加一张表。"""
    card = semantic_kb.match_metric("payment_amount")
    assert resolve_dimensions(card, [dimension], semantic_kb).columns == [column]


def test_enum_filter_value_is_normalized(semantic_kb, tmp_path):
    result = pipeline.run(
        "昨天iOS的支付金额",
        llm=SemanticStub(
            {"metric": "payment_amount", "time": {"expr": "昨天"}, "filters": ["平台为iOS"]},
            {"filters": [{"column": "platform", "op": "=", "value": "iOS"}]},
        ),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert "platform = 'ios'" in result.sql


def test_unknown_enum_filter_value_is_rejected(semantic_kb, tmp_path):
    result = pipeline.run(
        "昨天web平台的支付金额",
        llm=SemanticStub(
            {"metric": "payment_amount", "time": {"expr": "昨天"}, "filters": ["平台为web"]},
            {"filters": [{"column": "platform", "op": "=", "value": "web"}]},
        ),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and "只允许" in result.message


def test_model_rejects_dimension_not_in_fields(tmp_path):
    document = yaml.safe_load(MODEL_PATH.read_text(encoding="utf-8"))
    dataset = next(item for item in document["datasets"] if item["name"] == "dwd_trade_payment_di")
    metadata = dataset["nonportable_extensions"][0]["data"]
    metadata["query_dimensions"].append("not_a_column")
    path = tmp_path / "semantic.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    with pytest.raises(KnowledgeBaseError, match="查询维度"):
        OssieKnowledgeBase(path)


def test_model_rejects_unknown_expression_column(tmp_path):
    document = yaml.safe_load(MODEL_PATH.read_text(encoding="utf-8"))
    metric = next(item for item in document["metrics"] if item["name"] == "payment_amount")
    metric["expression"]["dialects"][0]["expression"] = "sum(dwd_trade_payment_di.not_a_column)"
    path = tmp_path / "semantic.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    with pytest.raises(KnowledgeBaseError, match=r"未声明字段|未知字段"):
        OssieKnowledgeBase(path)


def test_model_rejects_unknown_partition_column(tmp_path):
    document = yaml.safe_load(MODEL_PATH.read_text(encoding="utf-8"))
    metric = next(item for item in document["metrics"] if item["name"] == "payment_amount")
    metadata = metric["nonportable_extensions"][0]["data"]
    metadata["partition"]["key"] = "dt"
    path = tmp_path / "semantic.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    with pytest.raises(KnowledgeBaseError, match="分区字段"):
        OssieKnowledgeBase(path)


@pytest.mark.parametrize("op", [">", "="])
def test_measure_column_comparison_must_use_having(semantic_kb, tmp_path, op):
    """聚合金额的比较错放成行级筛选会悄悄缩小 SUM 范围，等号也不能例外。"""
    result = pipeline.run(
        f"昨天产品支付金额{op}0.99的", llm=SemanticStub({
            "metric": "payment_amount", "time": {"expr": "昨天"},
            "dimensions": ["产品"], "filters": [f"支付金额{op}0.99"],
        }, {"filters": [{"column": "amount", "op": op, "value": 0.99}]}),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and "having" in result.message


@pytest.mark.parametrize("op", [">", "="])
def test_explicit_row_level_measure_filter_is_allowed(semantic_kb, tmp_path, op):
    result = pipeline.run(
        f"昨天单笔支付金额{op}0.99的金额", llm=SemanticStub({
            "metric": "payment_amount", "time": {"expr": "昨天"},
            "filters": [f"单笔金额{op}0.99"],
        }, {"filters": [{"column": "amount", "op": op, "value": 0.99}]}),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert f"amount {op} 0.99" in result.sql


def test_aggregate_equality_in_having_returns_matching_products(semantic_kb, tmp_path):
    datasource = FixtureDataSource()
    reference = (
        "SELECT app_name, sum(amount) AS payment_amount FROM dwd_trade_payment_di "
        "WHERE pt='20260925' GROUP BY app_name"
    )
    value = float(datasource.execute(reference).iloc[0, 1])
    expected = datasource.execute(reference + f" HAVING sum(amount) = {value}")
    result = pipeline.run(
        f"昨天支付金额等于{value}的产品", llm=SemanticStub({
            "metric": "payment_amount", "time": {"expr": "昨天"},
            "dimensions": ["产品"], "filters": [f"支付金额等于{value}"],
        }, {"having": [{"op": "=", "value": value}]}),
        kb=semantic_kb, datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert {row[0] for row in result.result.rows} == set(expected["app_name"])
    assert all(row[1] == pytest.approx(value) for row in result.result.rows)


def test_invented_filter_without_upstream_declaration_is_rejected(semantic_kb, tmp_path):
    result = pipeline.run(
        "昨天的支付金额", llm=SemanticStub(
            {"metric": "payment_amount", "time": {"expr": "昨天"}},
            {"filters": [{"column": "platform", "op": "in", "value": ["ios"]}]},
        ),
        kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and "额外筛选" in result.message


def test_omitted_extra_filter_does_not_produce_an_unfiltered_result(semantic_kb, tmp_path):
    result = pipeline.run(
        "昨天新用户的支付金额", llm=SemanticStub({
            "metric": "payment_amount", "time": {"expr": "昨天"}, "filters": ["新用户"],
        }), kb=semantic_kb, datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and result.result is None and "额外筛选" in result.message


@pytest.fixture
def service(tmp_path, monkeypatch):
    store = SqliteConversationStore(tmp_path / "history.db")
    monkeypatch.setattr(web, "_conversations", store)
    monkeypatch.setattr(web, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(web, "_owner_slots", {})
    monkeypatch.setattr(web, "_ask_slots", threading.Semaphore(8))
    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(
        api_token="", api_tokens={"alice": "alice"}, datasource="fixture", llm_api_key="", model_sql="",
    ))
    calls = []

    def answer(question, *, kb, conversation, **kwargs):
        calls.append(kb)
        conversation.add(Turn(
            question=question, metric="payment_amount", intent=Intent(metric="payment_amount"),
        ))
        return AgentResult(ok=True, message="查询完成")

    monkeypatch.setattr(web.agent, "ask", answer)
    client = TestClient(web.app, headers={"X-QIULIWA-Token": "alice"})
    return client, store, calls


def _ask(client, **values):
    response = client.post("/api/ask", json={"question": "昨天支付金额", **values})
    assert response.status_code == 200, response.text
    return next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )


def test_switch_routes_and_history_keep_the_selected_mode(service):
    client, store, calls = service
    knowledge = _ask(client)
    semantic = _ask(client, query_mode="ossie")
    assert calls[0] is web._kb and isinstance(calls[1], OssieKnowledgeBase)
    assert knowledge["query_mode"] == "knowledge" and semantic["query_mode"] == "ossie"
    conversation_id = semantic["conversation_id"]
    restored = client.get(f"/api/conversations/{conversation_id}").json()
    assert restored["query_mode"] == "ossie"
    assert store.load(conversation_id, owner_id="user:alice").last_turn().meta["query_mode"] == "ossie"
    assert client.post("/api/ask", json={
        "question": "近7天呢", "conversation_id": conversation_id, "query_mode": "knowledge",
    }).status_code == 409
    assert len(calls) == 2
    assert _ask(client, conversation_id=conversation_id, query_mode="ossie")["ok"]


def test_zero_turn_conversation_does_not_lock_mode(service):
    """首轮就失败、还没产生 turn 的会话不该把 Ossie 重试挡在 409 外面。"""
    client, store, calls = service
    store.save(Conversation(id="empty", owner_id="user:alice"))
    response = client.post("/api/ask", json={
        "question": "昨天支付金额", "conversation_id": "empty", "query_mode": "ossie",
    })
    assert response.status_code == 200, response.text
    assert calls and isinstance(calls[-1], OssieKnowledgeBase)


def test_unavailable_ossie_does_not_fall_back_to_knowledge(service, monkeypatch):
    client, _, calls = service

    def missing():
        raise KnowledgeBaseError("Ossie 模型不存在")

    monkeypatch.setattr("src.ossie.get_ossie_kb", missing)
    assert client.get("/api/catalog?query_mode=ossie").status_code == 503
    assert client.get("/api/catalog").status_code == 200
    failed = _ask(client, query_mode="ossie")
    assert not failed["ok"] and "Ossie" in failed["message"] and calls == []


@pytest.mark.parametrize("mode,other", [("knowledge", "ossie"), ("ossie", "knowledge")])
def test_broken_mode_isolated_and_recovers_without_restart(service, monkeypatch, tmp_path, mode, other):
    client, _, calls = service
    monkeypatch.setattr(web, "_kb", None)
    if mode == "knowledge":
        good = knowledge_module.SCHEMA_CACHE
        broken = tmp_path / good.name
        monkeypatch.setattr(knowledge_module, "SCHEMA_CACHE", broken)
    else:
        good = MODEL_PATH
        broken = tmp_path / good.name
        monkeypatch.setattr(ossie, "get_settings", lambda: SimpleNamespace(ossie_model_path=broken))
    broken.write_text("{", encoding="utf-8")

    assert client.get("/api/health").json() == {"ok": True}
    assert client.get("/api/catalog", params={"query_mode": mode}).status_code == 503
    result = _ask(client, query_mode=mode)
    assert not result["ok"] and result["query_mode"] == mode
    assert not calls
    healthy = client.get("/api/catalog", params={"query_mode": other})
    assert healthy.status_code == 200 and healthy.json()["metrics"]
    assert _ask(client, query_mode=other)["ok"]

    shutil.copyfile(good, broken)
    assert client.get("/api/catalog", params={"query_mode": mode}).status_code == 200
    assert _ask(client, query_mode=mode)["ok"]
    assert [catalog.mode for catalog in calls] == [other, mode]


def test_parallel_first_turns_cannot_mix_modes_in_one_history(service, monkeypatch):
    client, store, calls = service
    store.save(Conversation(id="empty", owner_id="user:alice"))
    read_messages = store.messages
    both_read = threading.Barrier(2, timeout=5)

    def read_before_either_request_starts(conversation_id, limit, *, owner_id):
        messages = read_messages(conversation_id, limit, owner_id=owner_id)
        if conversation_id == "empty" and limit == 1:
            both_read.wait()
        return messages

    monkeypatch.setattr(store, "messages", read_before_either_request_starts)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(
            lambda mode: _ask(client, query_mode=mode, conversation_id="empty"), ("knowledge", "ossie"),
        ))

    assert len(calls) == 1
    assert sum(result["ok"] for result in results) == 1
    assert "查询模式与历史会话不同" in next(result for result in results if not result["ok"])["message"]
    saved = store.load("empty", owner_id="user:alice")
    assert len(saved.turns) == 1 and saved.last_turn().meta["query_mode"] == calls[0].mode


def test_ossie_missing_metric_does_not_write_knowledge_gap(tmp_path, monkeypatch):
    def no_gap(*args, **kwargs):
        pytest.fail("Ossie 缺少指标不应登记到 Markdown 知识库台账")

    monkeypatch.setattr("src.tools.query_metric.notify.notify_missing_metric", no_gap)
    result = pipeline.run(
        "查询尚未录入的指标",
        kb=OssieKnowledgeBase(),
        llm=SemanticStub({"metric": "only_missing_in_this_model", "time": {"expr": "昨天"}}),
        datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and "还没有录入Ossie 模型" in result.message


def test_invalid_mode_and_ossie_catalog(service):
    client, _, calls = service
    assert client.post("/api/ask", json={"question": "支付金额", "query_mode": "other"}).status_code == 422
    catalog = client.get("/api/catalog?query_mode=ossie").json()
    assert catalog["query_mode"] == "ossie"
    assert any(item["metric"] == "payment_amount" for item in catalog["metrics"])
    assert calls == []


def test_两种模式的共用指标保持相同口径():
    """各模式可以独立增加指标。共用指标的表达式和口径过滤必须一致。"""
    import re

    def bare(sql: str) -> str:
        text = re.sub(r"\s+as\s+[a-z_]\w*\s*$", "", " ".join(str(sql).lower().split()))
        text = re.sub(r"\s+", "", text.replace("`", ""))
        # 去掉只包一个标识符的冗余括号：extra.yaml 的加载路径会加一层括号，
        # 语义不变，不能让格式差异冒充口径差异。
        return re.sub(r"\(([a-z_]\w*)\)", r"\1", text)

    cards = {card.metric: card for card in KnowledgeBase().cards}
    snapshot = {card.metric: card for card in OssieKnowledgeBase().cards}
    shared = cards.keys() & snapshot.keys()
    assert shared, "两种模式没有可对账的共用指标"

    expr_diff, filter_diff = [], []
    for name in sorted(shared):
        if bare(cards[name].compute.expression) != bare(snapshot[name].compute.expression):
            expr_diff.append(
                f"{name}\n    卡片: {cards[name].compute.expression}\n"
                f"    快照: {snapshot[name].compute.expression}"
            )
        declared = sorted(item.strip() for item in cards[name].required_filters)
        exported = sorted(item.strip() for item in snapshot[name].required_filters)
        if declared != exported:
            filter_diff.append(f"{name}\n    卡片: {declared}\n    快照: {exported}")

    assert not expr_diff, (
        "这些指标的聚合表达式两边不一致，同一句话会算出不同的数：\n" + "\n".join(expr_diff)
        + "\n先导出候选模型到 output/，核对后再同步两份定义"
    )
    assert not filter_diff, (
        "这些指标的口径过滤两边不一致：\n" + "\n".join(filter_diff)
        + "\n先导出候选模型到 output/，核对后再同步两份定义"
    )


def test_知识库别名在_ossie_快照里都有(semantic_kb):
    """同一句自然语言问法必须在两种模式给出同一个指标。

    知识库是主定义、Ossie 快照是导出的副本，两边最容易漂移的就是别名：
    知识库补了「广告收入/投放收入」，快照没补时同一句话会落到 payment_amount。
    知识库的每个别名都必须出现在 Ossie 的同名指标 synonyms 里（空白归一后比较）。
    """
    from src.catalog import normalize_name

    cards = {card.metric: card for card in KnowledgeBase().cards}
    snapshot = {card.metric: card for card in semantic_kb.cards}
    missing: list[str] = []
    for name in sorted(cards.keys() & snapshot.keys()):
        exported = {normalize_name(alias) for alias in snapshot[name].aliases}
        for alias in cards[name].aliases:
            needle = normalize_name(alias)
            if needle and needle not in exported:
                missing.append(f"{name}: 知识库别名「{alias}」不在 Ossie synonyms 里")
    assert not missing, "\n".join(missing)


# ---------------------------------------------------------------------------
# F 模型与发布前回归：导出快照、无引用旧模型与单侧失配负例
# ---------------------------------------------------------------------------


def _export_snapshot(tmp_path):
    from src.kb import KnowledgeBase as MarkdownKB
    from src.ossie import export_model

    path = tmp_path / "exported.yaml"
    export_model(MarkdownKB(), path)
    return path


def test_仓库Ossie快照与卡片导出一致(tmp_path):
    """ossie/sitin.yaml 是发布快照：与卡片重新导出的结果必须逐字一致。

    三套语义运行时并行，快照漂移时 Ossie 模式会悄悄给出另一套口径。
    比较 `read_text()` 而不是 bytes：Windows 工作区的 CRLF 是 git 换行转换，
    不是内容差异。不一致时按提示重新导出并提交。
    """
    from src.config import ROOT

    exported = _export_snapshot(tmp_path)
    committed = ROOT / "ossie" / "sitin.yaml"
    assert committed.read_text(encoding="utf-8") == exported.read_text(encoding="utf-8"), (
        "ossie/sitin.yaml 与 knowledge 卡片导出不一致；"
        "请运行 python -m src.ossie --export ossie/sitin.yaml 后提交"
    )


def _product_reference(source):
    return source.execute("""
        SELECT app_name, sum(p) AS payment, sum(r) AS refund,
               1.0 * coalesce(sum(r),0) / nullif(sum(p),0) AS refund_rate
        FROM (
            SELECT app_name, amount AS p, NULL AS r FROM dwd_trade_payment_di
            WHERE pt BETWEEN '20260919' AND '20260925'
            UNION ALL
            SELECT app_name, NULL AS p, amount AS r FROM dwd_trade_refund_di
            WHERE pt BETWEEN '20260919' AND '20260925'
        ) events
        GROUP BY app_name
        ORDER BY app_name
    """)


def test_export_model_reloads_and_executes_product_path(tmp_path):
    """B 在 `export_model` 再加载的 Ossie 模型上执行：引用、别名与 9 键对账。"""
    model = OssieKnowledgeBase(_export_snapshot(tmp_path))
    source = FixtureDataSource()
    result = pipeline.run(
        "近7天各产品的退款率",
        llm=SemanticStub({"metric": "退款率", "time": {"expr": "近7天"}, "dimensions": ["产品"]}),
        kb=model, datasource=source, today=TODAY, output_dir=tmp_path / "out",
    )
    assert result.ok, result.message
    assert [component.key for component in result.card.components] == ["refund", "payment"]
    assert result.card.entity_columns[0].name == "app_name"
    reference = _product_reference(source)
    assert result.result.row_count == 9 == len(reference)
    columns = result.result.columns
    actual = {row[columns.index("app_name")]: row[columns.index("refund_rate")]
              for row in result.result.rows}
    for row in reference.itertuples():
        assert actual[row.app_name] == pytest.approx(row.refund_rate, rel=1e-9)


def test_export_model_without_product_declaration_keeps_old_capabilities(tmp_path):
    """临时去掉新引用与产品声明后：旧模型能加载，逐日能查，产品查询明确拒绝。"""
    path = _export_snapshot(tmp_path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for metric in document["metrics"]:
        if metric["name"] not in ("refund_rate", "net_revenue"):
            continue
        extension = next(
            item["data"] for item in metric["nonportable_extensions"]
            if item["vendor_name"] == "QIULIWA"
        )
        for component in extension["components"]:
            component.pop("metric_ref", None)
        extension["entity_columns"] = []
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    model = OssieKnowledgeBase(path)
    source = FixtureDataSource()

    # 逐日金额照常可查。
    daily = pipeline.run(
        "近7天的退款率",
        llm=SemanticStub({"metric": "退款率", "time": {"expr": "近7天"}, "dimensions": []}),
        kb=model, datasource=source, today=TODAY, output_dir=tmp_path / "daily",
    )
    assert daily.ok, daily.message
    assert "pt" in daily.result.columns and daily.result.row_count == 7

    # 产品分组被拒绝，且不执行 SQL。
    datasource = FixtureDataSource()
    datasource.execute = lambda *args, **kwargs: pytest.fail("未声明产品能力的旧模型不能执行产品 SQL")
    refused = pipeline.run(
        "近7天各产品的退款率",
        llm=SemanticStub({"metric": "退款率", "time": {"expr": "近7天"}, "dimensions": ["产品"]}),
        kb=model, datasource=datasource, today=TODAY, output_dir=tmp_path / "refused",
    )
    assert not refused.ok and refused.result is None, refused.message
    assert "产品" in refused.message


def test_export_model_with_overlay_rejects_cross_day_dedup_sum(tmp_path):
    """旧日去重卡（overlay 的 refund_user_rate）跨日不能求和，逐日仍可查。"""
    import shutil

    path = _export_snapshot(tmp_path)
    shutil.copy(ossie.MODEL_PATH.with_name("extra.yaml"), tmp_path / "extra.yaml")
    model = OssieKnowledgeBase(path)
    source = FixtureDataSource()

    intent = {"metric": "退款用户率", "time": {"expr": "2026-09-21 到 2026-09-22"}, "dimensions": []}
    daily = pipeline.run(
        "这两天的退款用户率", llm=SemanticStub(intent), kb=model, datasource=source,
        today=TODAY, output_dir=tmp_path / "daily",
    )
    assert daily.ok, daily.message
    assert daily.result.row_count == 2, "默认逐日两行"

    refused = pipeline.run(
        "这两天的退款用户率按周看", llm=SemanticStub({**intent, "dimensions": ["周"]}),
        kb=model, datasource=source, today=TODAY, output_dir=tmp_path / "refused",
    )
    assert not refused.ok and refused.result is None, refused.message
    assert "只能逐日" in refused.message


def test_one_sided_product_declaration_blocks_combo_but_not_single_card(tmp_path):
    """引用单表的一侧缺 app_name 声明：组合产品查询拒绝，独立单表仍照常。

    单表的可拆维度由「指标声明 + 数据集维度继承」两路合并，负例要把两处的
    app_name 都去掉，模拟上游单表真的没有这个维度。
    """
    path = _export_snapshot(tmp_path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for dataset in document["datasets"]:
        if dataset["name"] != "dwd_trade_refund_di":
            continue
        extension = next(
            item["data"] for item in dataset["nonportable_extensions"]
            if item["vendor_name"] == "QIULIWA"
        )
        extension["query_dimensions"] = [
            name for name in extension.get("query_dimensions", []) if name != "app_name"
        ]
    for metric in document["metrics"]:
        if metric["name"] != "refund_amount":
            continue
        extension = next(
            item["data"] for item in metric["nonportable_extensions"]
            if item["vendor_name"] == "QIULIWA"
        )
        extension["entity_columns"] = [
            column for column in extension.get("entity_columns", [])
            if column.get("name") != "app_name"
        ]
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    model = OssieKnowledgeBase(path)
    source = FixtureDataSource()

    assert "app_name" not in [column.name for column in model.match_metric("refund_amount").entity_columns]
    support = __import__("src.multitable", fromlist=["product_capability"]).product_capability(
        model.match_metric("退款率"), model
    )
    assert not support.enabled
    assert any("没有声明" in problem or "app_name" in problem for problem in support.problems)

    datasource = FixtureDataSource()
    datasource.execute = lambda *args, **kwargs: pytest.fail("失配组合不能执行 SQL")
    refused = pipeline.run(
        "近7天各产品的退款率",
        llm=SemanticStub({"metric": "退款率", "time": {"expr": "近7天"}, "dimensions": ["产品"]}),
        kb=model, datasource=datasource, today=TODAY, output_dir=tmp_path / "refused",
    )
    assert not refused.ok and refused.result is None, refused.message

    single = pipeline.run(
        "昨天的退款金额", llm=SemanticStub({"metric": "退款金额", "time": {"expr": "昨天"}}),
        kb=model, datasource=source, today=TODAY, output_dir=tmp_path / "single",
    )
    assert single.ok, single.message
    assert single.result.row_count == 1


def _drifted_snapshot(tmp_path, *, mutate):
    """按 mutate 改坏导出模型里的 refund_rate 组合声明，返回改后路径。"""
    path = _export_snapshot(tmp_path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for metric in document["metrics"]:
        if metric["name"] != "refund_rate":
            continue
        extension = next(
            item["data"] for item in metric["nonportable_extensions"]
            if item["vendor_name"] == "QIULIWA"
        )
        mutate(extension["components"])
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    return path


def test_expression_drift_blocks_combo_but_not_single_card(tmp_path):
    """设计 F：引用单表的定义改成其他计算列（聚合式漂移）——组合产品查询拒绝。

    改的是组合卡引用的 refund_amount 定义（sum → avg）：组合卡分量声明不变，
    模型能加载；双侧核对报聚合式不一致，组合查询拒绝且零执行。独立单表
    refund_amount 仍遵循自身（漂移后的）模型照常执行。
    """
    path = _export_snapshot(tmp_path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for metric in document["metrics"]:
        if metric["name"] != "refund_amount":
            continue
        metric["expression"]["dialects"][0]["expression"] = "avg(dwd_trade_refund_di.amount)"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    model = OssieKnowledgeBase(path)
    support = __import__("src.multitable", fromlist=["product_capability"]).product_capability(
        model.match_metric("退款率"), model
    )
    assert not support.enabled
    assert any("聚合式" in problem for problem in support.problems), support.problems

    datasource = FixtureDataSource()
    datasource.execute = lambda *args, **kwargs: pytest.fail("表达式漂移的组合不能执行 SQL")
    refused = pipeline.run(
        "近7天各产品的退款率",
        llm=SemanticStub({"metric": "退款率", "time": {"expr": "近7天"}, "dimensions": ["产品"]}),
        kb=model, datasource=datasource, today=TODAY, output_dir=tmp_path / "refused",
    )
    assert not refused.ok and refused.result is None, refused.message
    assert "聚合式" in refused.message

    source = FixtureDataSource()
    single = pipeline.run(
        "昨天的退款金额", llm=SemanticStub({"metric": "退款金额", "time": {"expr": "昨天"}}),
        kb=model, datasource=source, today=TODAY, output_dir=tmp_path / "single",
    )
    assert single.ok, single.message
    assert single.result.row_count == 1


def test_fixed_filter_drift_blocks_combo_but_not_single_card(tmp_path):
    """设计 F：分量固定过滤与引用单表 required_filters 不一致（漂移）——拒绝组合查询。"""
    path = _drifted_snapshot(
        tmp_path,
        mutate=lambda components: components[0].update(filters=["platform = 'ios'"]),
    )
    model = OssieKnowledgeBase(path)
    support = __import__("src.multitable", fromlist=["product_capability"]).product_capability(
        model.match_metric("退款率"), model
    )
    assert not support.enabled
    assert any("固定过滤" in problem for problem in support.problems), support.problems

    datasource = FixtureDataSource()
    datasource.execute = lambda *args, **kwargs: pytest.fail("固定过滤漂移的组合不能执行 SQL")
    refused = pipeline.run(
        "近7天各产品的退款率",
        llm=SemanticStub({"metric": "退款率", "time": {"expr": "近7天"}, "dimensions": ["产品"]}),
        kb=model, datasource=datasource, today=TODAY, output_dir=tmp_path / "refused",
    )
    assert not refused.ok and refused.result is None, refused.message
    assert "固定过滤" in refused.message

    source = FixtureDataSource()
    single = pipeline.run(
        "昨天的退款金额", llm=SemanticStub({"metric": "退款金额", "time": {"expr": "昨天"}}),
        kb=model, datasource=source, today=TODAY, output_dir=tmp_path / "single",
    )
    assert single.ok, single.message
    assert single.result.row_count == 1


def test_fixed_filter_literal_case_drift_blocks_combo_but_not_single_card(tmp_path):
    """Q2：引用单表写 `pay_source = 'ios'`、组合分量写 `'IOS'`——字符串大小写是
    业务差异（渠道值是大小写敏感的），旧实现整串小写会把它们判成一致而放行；
    组合查询必须拒绝且零执行，独立单表仍按自身模型照常执行。"""
    path = _export_snapshot(tmp_path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for metric in document["metrics"]:
        extension = next(
            item["data"] for item in metric["nonportable_extensions"]
            if item["vendor_name"] == "QIULIWA"
        )
        if metric["name"] == "refund_amount":
            extension["required_filters"] = ["pay_source = 'ios'"]
        if metric["name"] == "refund_rate":
            for component in extension["components"]:
                if component["key"] == "refund":
                    component["filters"] = ["pay_source = 'IOS'"]
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    model = OssieKnowledgeBase(path)
    support = __import__("src.multitable", fromlist=["product_capability"]).product_capability(
        model.match_metric("退款率"), model
    )
    assert not support.enabled
    assert any("固定过滤" in problem for problem in support.problems), support.problems

    datasource = FixtureDataSource()
    datasource.execute = lambda *args, **kwargs: pytest.fail("字面量大小写差异的组合不能执行 SQL")
    refused = pipeline.run(
        "近7天各产品的退款率",
        llm=SemanticStub({"metric": "退款率", "time": {"expr": "近7天"}, "dimensions": ["产品"]}),
        kb=model, datasource=datasource, today=TODAY, output_dir=tmp_path / "refused",
    )
    assert not refused.ok and refused.result is None, refused.message
    assert "固定过滤" in refused.message

    source = FixtureDataSource()
    single = pipeline.run(
        "昨天的退款金额", llm=SemanticStub({"metric": "退款金额", "time": {"expr": "昨天"}}),
        kb=model, datasource=source, today=TODAY, output_dir=tmp_path / "single",
    )
    assert single.ok, single.message
    assert single.result.row_count == 1, "独立单表仍按自身（ios）模型执行，不受组合拒绝影响"


def test_measure_case_only_diff_keeps_combo_enabled(tmp_path):
    """Q2 通过对照：引用单表的聚合式 `SUM(amount)` 与组合分量的 `sum(amount)`
    只是函数大小写差异——AST 比较判等价，组合产品查询照常执行，
    9 键与标准基准一致。（组件 value 直接改会在加载期被表达式重写校验拦下，
    大小写漂移按设计 F 从引用侧注入。）"""
    path = _export_snapshot(tmp_path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for metric in document["metrics"]:
        if metric["name"] == "refund_amount":
            metric["expression"]["dialects"][0]["expression"] = (
                "SUM(dwd_trade_refund_di.amount)"
            )
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    model = OssieKnowledgeBase(path)
    support = __import__("src.multitable", fromlist=["product_capability"]).product_capability(
        model.match_metric("退款率"), model
    )
    assert support.enabled, support.problems

    source = FixtureDataSource()
    result = pipeline.run(
        "近7天各产品的退款率",
        llm=SemanticStub({"metric": "退款率", "time": {"expr": "近7天"}, "dimensions": ["产品"]}),
        kb=model, datasource=source, today=TODAY, output_dir=tmp_path / "out",
    )
    assert result.ok, result.message
    reference = _product_reference(source)
    assert result.result.row_count == 9 == len(reference)
    columns = result.result.columns
    actual = {row[columns.index("app_name")]: row[columns.index("refund_rate")]
              for row in result.result.rows}
    for row in reference.itertuples():
        assert actual[row.app_name] == pytest.approx(row.refund_rate, rel=1e-9)
