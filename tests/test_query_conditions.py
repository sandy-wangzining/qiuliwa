"""确认过的条件可复跑；跳过模型重新理解，但不能绕过字段、分区或口径校验。"""

import json
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src import agent, pipeline, web
from src.datasource import FixtureDataSource
from src.history import SqliteConversationStore
from src.kb import KnowledgeBase
from src.models import QueryConditions
from src.ossie import OssieKnowledgeBase
from src.conversation import Conversation, Turn
from tests.test_ossie import SemanticStub
from tests.test_pipeline import StubLLM, TODAY


class PresentationOnly(StubLLM):
    def complete(self, system, user, **kwargs):
        if "解析器" in system or "语义查询参数" in system or "SQL 专家" in system:
            raise AssertionError("已确认的查询不能交回模型重写条件")
        return super().complete(system, user, **kwargs)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_confirmed_filters_execute_without_reparsing(kind, tmp_path):
    conditions = QueryConditions(
        metric="payment_amount", time="2026-09-25", dimensions=["产品"],
        entity={"type": "app", "value": ["haven", "sitin"]},
        filters=["新用户"], plan={"filters": [{"column": "is_new_user", "op": "=", "value": 1}]},
    )
    datasource = FixtureDataSource()
    result = pipeline.run(
        "按条件重新查询退款金额", conditions=conditions, llm=PresentationOnly(),
        kb=kind(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    expected = datasource.execute(
        "SELECT app_name, sum(amount) FROM dwd_trade_payment_di WHERE pt='20260925' "
        "AND app_name IN ('haven','sitin') AND is_new_user=1 GROUP BY app_name"
    )
    assert {row[0]: float(row[1]) for row in result.result.rows} == {
        row[0]: float(row[1]) for row in expected.itertuples(index=False, name=None)
    }
    assert result.card.metric == "payment_amount"
    assert result.conditions.plan.filters[0].column == "is_new_user"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_natural_query_saves_structured_plan_and_history(kind, tmp_path):
    llm = SemanticStub(
        {"metric": "payment_amount", "time": {"expr": "昨天"}, "filters": ["新用户"]},
        {"filters": [{"column": "is_new_user", "op": "=", "value": 1}], "limit": 3},
    )
    conversation = Conversation()
    result = pipeline.run(
        "昨天新用户的支付金额", structured=True, llm=llm, kb=kind(),
        datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path, conversation=conversation,
    )
    assert result.ok, result.message
    assert llm.plan_calls == 1 and llm.calls == 0
    assert result.conditions.plan.limit == 3
    store = SqliteConversationStore(tmp_path / "history.db")
    store.save(conversation)
    restored = store.load(conversation.id)
    assert restored.last_intent().plan == result.intent.plan
    assert restored.last_turn().meta["query_conditions"] == result.conditions.model_dump()


@pytest.mark.parametrize("phrases", [[], ["支付金额等于0.99"]])
@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_explicit_row_scope_survives_missing_or_paraphrased_parse_filters(kind, phrases, tmp_path):
    source = FixtureDataSource()
    conversation = Conversation()
    result = pipeline.run(
        "昨天单笔支付金额等于0.99的支付金额合计", structured=True,
        llm=SemanticStub(
            {"metric": "payment_amount", "time": {"expr": "昨天"}, "filters": phrases},
            {"filters": [{"column": "amount", "op": "=", "value": 0.99}]},
        ), kb=kind(), datasource=source, today=TODAY, output_dir=tmp_path, conversation=conversation,
    )
    expected = source.execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di WHERE pt='20260925' AND amount=0.99"
    )
    assert result.ok, result.message
    assert result.result.rows[0][0] == pytest.approx(expected.iloc[0, 0])
    assert "amount = 0.99" in result.sql and "HAVING" not in result.sql
    followup = pipeline.run(
        "近7天呢", structured=True, llm=SemanticStub({
            "is_followup": True, "time": {"expr": "近7天"}, "filters": None,
            "dimensions": None, "query_options_changed": False,
        }), kb=kind(), datasource=source, today=TODAY, output_dir=tmp_path, conversation=conversation,
    )
    assert followup.ok and "amount = 0.99" in followup.sql, followup.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_platform_misclassified_as_app_is_corrected_from_explicit_question(kind, tmp_path):
    result = pipeline.run(
        "昨天iOS的支付金额", structured=True, llm=SemanticStub(
            {"metric": "payment_amount", "time": {"expr": "昨天"},
             "entity": {"type": "app", "value": "iOS"}},
            {"filters": [{"column": "platform", "op": "=", "value": "ios"}]},
        ), kb=kind(), datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok and result.intent.entity is None, result.message
    assert "platform = 'ios'" in result.sql


def test_time_followup_reuses_confirmed_filters_and_top_n(tmp_path):
    conversation = Conversation()
    conditions = QueryConditions(
        metric="payment_amount", time="2026-09-25", dimensions=["产品"], filters=["新用户"],
        plan={"filters": [{"column": "is_new_user", "op": "=", "value": 1}], "limit": 2},
    )
    pipeline.run(
        "按条件查询", conditions=conditions, llm=PresentationOnly(), kb=KnowledgeBase(),
        datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path, conversation=conversation,
    )
    llm = SemanticStub({
        "is_followup": True, "time": {"expr": "近7天"}, "filters": None,
        "dimensions": None, "query_options_changed": False,
    })
    result = pipeline.run(
        "近7天呢", structured=True, llm=llm, kb=KnowledgeBase(), datasource=FixtureDataSource(),
        today=TODAY, output_dir=tmp_path, conversation=conversation,
    )
    assert result.ok, result.message
    assert llm.plan_calls == 0 and result.intent.plan.limit == 2
    assert "is_new_user = 1" in result.sql and "LIMIT 2" in result.sql


@pytest.mark.parametrize("column", ["pt", "invented", "amount; DROP TABLE t"])
def test_confirmed_plan_still_rejects_unsafe_fields(tmp_path, column):
    source = FixtureDataSource()
    source.execute = lambda *args, **kwargs: pytest.fail("非法参数不能提交查询")
    result = pipeline.run(
        "按条件查询", conditions=QueryConditions(
            metric="payment_amount", time="2026-09-25",
            plan={"filters": [{"column": column, "op": "=", "value": "x"}]},
        ), llm=PresentationOnly(), kb=KnowledgeBase(), datasource=source,
        today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and result.result is None


@pytest.mark.parametrize("order", ["time", "dimension"])
def test_confirmed_sort_does_not_silently_change_when_group_is_missing(tmp_path, order):
    result = pipeline.run(
        "按条件查询", conditions=QueryConditions(
            metric="payment_amount", time="2026-09-25", plan={"order_by": order},
        ), llm=PresentationOnly(), kb=KnowledgeBase(), datasource=FixtureDataSource(),
        today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and result.result is None and "排序" in result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_multitable_natural_ranking_is_refused_even_if_parser_omits_it(kind, tmp_path):
    source = FixtureDataSource()
    source.execute = lambda *args, **kwargs: pytest.fail("不支持的排名不能忽略后执行")
    result = pipeline.run(
        "近7天按天看退款率，取最高的前3名", structured=True,
        llm=SemanticStub({"metric": "refund_rate", "time": {"expr": "近7天"}, "dimensions": ["天"]}),
        kb=kind(), datasource=source, today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and "Top N" in result.message


def test_conditions_cannot_supply_sql_or_resolved_dates():
    for extra in ({"sql": "select 1"}, {"time": {"resolved": "20200101"}}):
        with pytest.raises(ValidationError):
            QueryConditions.model_validate({"metric": "payment_amount", **extra})


def test_maximum_valid_plan_roundtrips_and_uses_typed_scope():
    conditions = QueryConditions(
        metric="payment_amount", filters=["陈旧的汇总筛选说明"],
        plan={
            "filters": [{"column": "amount", "op": "in", "value": ["x" * 500] * 100}] * 20,
            "having": [{"op": ">", "value": 0}] * 10,
        },
    )
    restored = QueryConditions.from_intent(conditions.to_intent())
    assert restored.plan == conditions.plan
    assert len(restored.filters) == 30 and all(len(phrase) <= 500 for phrase in restored.filters)
    assert all("明细筛选" in phrase for phrase in restored.filters[:20])


@pytest.fixture
def service(tmp_path, monkeypatch):
    store = SqliteConversationStore(tmp_path / "api-history.db")
    monkeypatch.setattr(web, "_conversations", store)
    monkeypatch.setattr(web, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(web, "_datasource", FixtureDataSource())
    monkeypatch.setattr(web, "_owner_slots", {})
    monkeypatch.setattr(web, "_ask_slots", threading.Semaphore(8))
    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(
        api_token="", api_tokens={"alice": "alice"}, datasource="fixture",
        llm_api_key="yes", model_sql="stub",
    ))
    real_ask = agent.ask
    calls = []

    def answer(question, **kwargs):
        calls.append(kwargs)
        return real_ask(question, today=TODAY, llm=SemanticStub({
            "metric": "payment_amount", "time": {"expr": "昨天"},
        }), **kwargs)

    monkeypatch.setattr(web.agent, "ask", answer)
    return TestClient(web.app, headers={"X-QIULIWA-Token": "alice"}), calls


@pytest.mark.parametrize("mode", ["knowledge", "mcs"])
def test_page_endpoint_returns_conditions_and_can_edit_and_restore(service, mode):
    client, calls = service
    catalog = client.get("/api/catalog", params={"query_mode": mode}).json()
    assert catalog["query_mode"] == mode
    metrics = {item["metric"]: item for item in catalog["metrics"]}
    if mode == "mcs":
        assert "refund_rate" not in metrics
        assert "currency" not in {option["name"] for option in metrics["ug_spend"]["filter_options"]}

    def ask(body):
        response = client.post("/api/query", json={"query_mode": mode, **body})
        assert response.status_code == 200, response.text
        return next(json.loads(line[6:]) for line in response.text.splitlines()
                    if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result")

    first = ask({"question": "昨天支付金额"})
    assert first["ok"] and first["query_conditions"]["plan"] is not None
    assert calls[0]["structured"] is True
    assert calls[0]["kb"].mode == first["query_mode"] == mode
    conditions = first["query_conditions"]
    conditions["entity"] = {"type": "app", "value": ["haven", "sitin"]}
    conditions["plan"]["filters"] = [{"column": "is_new_user", "op": "=", "value": 1}]
    edited = ask({
        "question": "按条件查询", "conversation_id": first["conversation_id"], "conditions": conditions,
    })
    assert edited["ok"], edited["message"]
    assert "is_new_user = 1" in edited["sql"] and "'haven', 'sitin'" in edited["sql"]
    restored = client.get("/api/conversations/" + first["conversation_id"]).json()
    assert restored["query_mode"] == mode
    assert restored["messages"][-1]["meta"]["query_conditions"] == edited["query_conditions"]
    if mode == "mcs":
        assert client.post("/api/query", json={
            "question": "近7天呢", "conversation_id": first["conversation_id"], "query_mode": "ossie",
        }).status_code == 409
    assert client.post("/api/query", json={
        "question": "按条件查询", "conditions": {"metric": "payment_amount", "table": "other"},
    }).status_code == 422


@pytest.mark.parametrize("mode", ["knowledge", "ossie"])
def test_catalog_distinguishes_campaign_and_account_filters(service, mode):
    client, _ = service
    response = client.get("/api/catalog", params={"query_mode": mode})
    assert response.status_code == 200
    filters = {
        item["metric"]: {option["name"]: option["label"] for option in item["filter_options"]}
        for item in response.json()["metrics"]
    }
    for metric in ("ug_spend", "ug_roas"):
        assert "currency" not in filters[metric] and "level" not in filters[metric]
        assert filters[metric]["level_name"] == "广告计划名称"
    assert "currency" in filters["ad_account_spend"]
    assert filters["ad_account_spend"]["level_name"] == "广告账户名称"


@pytest.mark.parametrize("kind,metric", [(KnowledgeBase, "ug_spend"), (OssieKnowledgeBase, "ug_roas")])
def test_saved_account_scope_is_not_replayed_as_campaign(kind, metric, tmp_path):
    kb = kind()
    conditions = QueryConditions(metric=metric, time="2026-09-25", dimensions=["level_name"], plan={})
    conversation = Conversation()
    conversation.add(Turn(
        question="各账户的投放表现", intent=conditions.to_intent(), metric=metric,
        sql="SELECT t.level_name FROM sitindw.dws_ug_level_stat_di t "
            "WHERE t.pt='20260925' AND t.`level` IN ('account') GROUP BY t.level_name",
        ok=True, meta={"query_conditions": conditions.model_dump()},
    ))
    store = SqliteConversationStore(tmp_path / "history.db")
    store.save(conversation)
    restored = store.load(conversation.id)
    first = restored.last_turn()
    replay = QueryConditions.model_validate(first.meta["query_conditions"])
    source = FixtureDataSource()
    source.execute = lambda *args, **kwargs: pytest.fail("原账户层历史不能提交计划层 SQL")
    for _ in range(2):  # 失败的复跑不应覆盖原口径，第二次仍须明确拒绝。
        result = pipeline.run(
            "按条件查询", conditions=replay, conversation=restored, kb=kb, llm=PresentationOnly(),
            datasource=source, today=TODAY, output_dir=tmp_path,
        )
        assert not result.ok and "历史使用原账户层" in result.message
    followup = pipeline.run(
        "近7天呢", structured=True, conversation=restored, kb=kb, datasource=source,
        llm=SemanticStub({"is_followup": True, "time": {"expr": "近7天"}}), today=TODAY,
        output_dir=tmp_path,
    )
    assert not followup.ok and "历史使用原账户层" in followup.message
    assert restored.turns[0].sql == first.sql and restored.turns[0].ok
    result = pipeline.run(
        "按条件查询计划", conditions=replay, kb=kb, llm=PresentationOnly(),
        datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok and "level = 'campaign'" in result.sql, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_campaign_currency_is_refused_before_execution(kind, tmp_path):
    source = FixtureDataSource()
    source.execute = lambda *args, **kwargs: pytest.fail("计划层币种为空，不能提交 SQL")
    kb = kind()
    result = pipeline.run(
        "按条件查询", conditions=QueryConditions(
            metric="ug_spend", time="2026-09-25",
            plan={"filters": [{"column": "currency", "op": "=", "value": "USD"}]},
        ), llm=PresentationOnly(), kb=kb, datasource=source, today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and "没有币种字段值" in result.message


def test_legacy_sql_does_not_filter_campaign_currency(tmp_path):
    source = FixtureDataSource()
    source.execute = lambda *args, **kwargs: pytest.fail("计划层币种为空，不能提交 SQL")
    llm = StubLLM(
        intent={"metric": "ug_spend", "time": {"expr": "昨天"}, "filters": ["币种为 USD"]},
        sql="SELECT sum(spend) AS ug_spend FROM sitindw.dws_ug_level_stat_di "
            "WHERE pt = '20260925' AND level = 'campaign' AND currency = 'USD'",
    )
    result = pipeline.run(
        "昨天美元的投放花费", llm=llm, kb=KnowledgeBase(), datasource=source,
        today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and "没有币种字段值" in result.message


def test_布尔筛选走完整条件编译产出可执行_sql(tmp_path):
    conditions = QueryConditions(
        metric="payment_amount", time="2026-09-25",
        plan={"filters": [{"column": "is_new_user", "op": "=", "value": True}]},
    )
    result = pipeline.run(
        "按条件查询", conditions=conditions, llm=PresentationOnly(), kb=KnowledgeBase(),
        datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
    )
    assert result.ok and "is_new_user = 1)" in result.sql, result.message
