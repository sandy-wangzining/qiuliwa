"""确认过的条件可复跑；跳过模型重新理解，但不能绕过字段、分区或口径校验。"""

import json
import threading
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src import agent, pipeline, web
from src.config import MCS_MODEL_PATH
from src.datasource import FixtureDataSource
from src.history import SqliteConversationStore
from src.kb import KnowledgeBase
from src.mcs import McsCatalog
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


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param(KnowledgeBase, id="knowledge"),
        pytest.param(OssieKnowledgeBase, id="ossie"),
        pytest.param(lambda: McsCatalog(MCS_MODEL_PATH), id="mcs"),
    ],
)
def test_已保存的口语月窗口条件可直接复跑(kind, tmp_path):
    """历史条件里的「最近一个月」不重叫 LLM，也能按滚动月窗口真执行。

    这条钉的是**存量条件兼容**：旧版本把用户原话存进了 `conditions.time`，
    升级后复跑不能因为代码只认「近1个月」就退回"没看懂时间"。
    三种模式共用同一条时间解析和编译链路，所以三种都跑一遍。
    """
    source = FixtureDataSource()
    result = pipeline.run(
        "最近一个月各app的收入情况",
        conditions=QueryConditions(
            metric="payment_amount", time="最近一个月", dimensions=["产品"], plan={},
        ),
        llm=PresentationOnly(), kb=kind(), datasource=source, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    # 样例数据从 20260912 起：滚动月窗口被裁到历史起点并说明（存量条件同样适用）
    assert "pt >= '20260912'" in result.sql and "pt <= '20260925'" in result.sql
    assert "早于" in result.partition_note and "历史起点" in result.partition_note
    expected = source.execute(
        "SELECT app_name, sum(amount) AS payment_amount FROM dwd_trade_payment_di "
        "WHERE pt >= '20260826' AND pt <= '20260925' GROUP BY app_name"
    )
    assert {str(row[0]): float(row[1]) for row in result.result.rows} == {
        str(row[0]): float(row[1]) for row in expected.itertuples(index=False, name=None)
    }


@pytest.mark.parametrize(
    "expr,window",
    [
        # D4b：句末标点不能让相对词落到日期端点，被读成「2 月」或「09-07 一天」。
        ("过去2月。", ("2026-07-26", "2026-09-25")),
        ("过去30天。", ("2026-08-27", "2026-09-25")),
        ("过去7日。", ("2026-09-19", "2026-09-25")),
        # D4b：省略号 / 全角冒号 / 混排标点同样要查对滚动窗口与开口区间。
        ("过去2月……", ("2026-07-26", "2026-09-25")),
        ("过去7日：", ("2026-09-19", "2026-09-25")),
        ("过去7日……：", ("2026-09-19", "2026-09-25")),
        ("9月1日以来……", ("2026-09-01", "2026-09-25")),
    ],
)
def test_带句末标点的相对时间条件复跑查对窗口(expr, window, tmp_path):
    """条件复跑走真实本地入口：解析出的分区必须和独立 SQL 对得上。"""
    from datetime import date

    from src.partition import resolve_time

    today = date(2026, 9, 26)
    slot = resolve_time(expr, today=today)
    assert (slot.range_start, slot.range_end) == window

    source = FixtureDataSource()
    result = pipeline.run(
        "按条件查询",
        conditions=QueryConditions(metric="payment_amount", time=expr, plan={}),
        llm=PresentationOnly(), kb=KnowledgeBase(), datasource=source,
        today=today, output_dir=tmp_path,
    )
    assert result.ok, result.message
    # 样例数据从 20260912 起：窗口被裁到历史起点，但末端仍是解析出的 09-25。
    start = max(window[0], "2026-09-12")
    end = window[1]
    assert f"pt <= '{end.replace('-', '')}'" in result.sql
    expected = source.execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di "
        f"WHERE pt >= '{start.replace('-', '')}' AND pt <= '{end.replace('-', '')}'"
    )
    assert float(result.result.rows[0][0]) == float(expected.iloc[0, 0])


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


def test_明确不要排名时清掉模型继续保留的LIMIT(tmp_path):
    """追问说「不要排名了」时，模型即使仍给出 limit，也不能继续只给前 N 行。"""
    conversation = Conversation()
    first = pipeline.run(
        "昨天各产品支付金额", structured=True,
        llm=SemanticStub(
            {"metric": "payment_amount", "time": {"expr": "昨天"}, "dimensions": ["产品"]},
            {"limit": 2},
        ),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY,
        output_dir=tmp_path, conversation=conversation,
    )
    assert first.ok and "LIMIT 2" in first.sql, first.message

    followup = pipeline.run(
        "不要排名了，按产品看", structured=True,
        llm=SemanticStub(
            {
                "is_followup": True, "time": {"expr": ""}, "dimensions": ["产品"],
                "filters": None, "query_options_changed": True,
            },
            {"limit": 2},
        ),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY,
        output_dir=tmp_path, conversation=conversation,
    )
    assert followup.ok, followup.message
    assert "LIMIT 2" not in followup.sql, followup.sql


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


@pytest.fixture
def natural_service(tmp_path, monkeypatch):
    """自然语言入口：模型桩把问句原样当作时间表达式（只验证时间解析与链路）。"""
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

    def answer(question, **kwargs):
        return real_ask(question, today=TODAY, llm=SemanticStub({
            "metric": "payment_amount", "time": {"expr": question},
        }), **kwargs)

    monkeypatch.setattr(web.agent, "ask", answer)
    return TestClient(web.app, headers={"X-QIULIWA-Token": "alice"})


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr,window",
    [
        # D4b 的真实页面入口对账：句末标点不能把滚动窗口读成「2 月」或某一天。
        ("过去2月。", ("2026-07-26", "2026-09-25")),
        ("过去30天。", ("2026-08-27", "2026-09-25")),
        ("过去2月……", ("2026-07-26", "2026-09-25")),
        ("过去7日：", ("2026-09-19", "2026-09-25")),
        ("过去7日……：", ("2026-09-19", "2026-09-25")),
    ],
)
def test_page_endpoint_带句末标点的滚动窗口查对区间(service, mode, expr, window):
    """/api/query + 已确认条件（三种模式）：分区与独立求和对得上，而不是查错月份。"""
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {"metric": "payment_amount", "time": expr, "plan": {}},
    })
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"], result["message"]
    # 样例数据从 20260912 起：窗口被裁到历史起点，末端仍是解析出的 09-25。
    start = max(window[0], "2026-09-12").replace("-", "")
    end = window[1].replace("-", "")
    assert f"pt >= '{start}'" in result["sql"] and f"pt <= '{end}'" in result["sql"]
    expected = web._datasource.execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di "
        f"WHERE pt >= '{start}' AND pt <= '{end}'"
    )
    assert float(result["data"]["rows"][0][0]) == float(expected.iloc[0, 0])


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_page_endpoint_残缺区间拒绝且不执行_SQL(service, mode):
    """D4b：`9月1日-……` 是残缺区间，三种模式都必须澄清——不能缩成单日执行。"""
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {"metric": "payment_amount", "time": "9月1日-……", "plan": {}},
    })
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert "只识别到一个端点" in result["message"]
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr",
    [
        "截止9月25日",
        "截止到9月25日",
        "9月25日前",
        "9月25日之前",
        # C1 第 7 轮：冒号、为止 / 止 与括号含 / 不含 也不能提交 SQL。
        "截止：9月25日",
        "截至:9月25日",
        "9月25日为止",
        "9月25日（含）前",
        "9月25日(不含)之前",
        "9月25日截止",
        # C1 第 8 轮：日期标签 / 系词与「含 / 不含当日」注记。
        "截止日期是9月25日",
        "截止日为9月25日",
        "9月25日（不含当日）之前",
        "9月25日之前（含9月25日）",
    ],
)
def test_page_endpoint_只有上界的条件复跑拒绝且不执行_SQL(service, mode, expr):
    """C1：截止/截至 + 日期、日期 + 前/之前/止/为止 只有上界，三模式都要请用户补起点。"""
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {"metric": "payment_amount", "time": expr, "plan": {}},
    })
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert "缺少起点" in result["message"]
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize("expr", ["9月25日左右", "大约9月25日", "9月25日以后"])
def test_page_endpoint_单端未知修饰拒绝且不执行_SQL(service, mode, expr):
    """C1 第 8 轮：只认出一个日期、其余没读懂时，三模式都不能当成单日查。

    `9月25日以后` 只给了下界，直接查 09-25 一天会静默换口径；
    `9月25日左右` 的「左右」也没有可猜的默认值。都请用户补全。
    """
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {"metric": "payment_amount", "time": expr, "plan": {}},
    })
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert "请补全时间口径" in result["message"]
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr",
    ["9月1日到9月25日（不含9月25日）", "9月1日（不含当日）到9月25日"],
)
def test_page_endpoint_不含注记拒绝且不执行_SQL(service, mode, expr):
    """C1 第 8 轮追加：括号里排除了某天时，三模式都不能按闭区间静默执行。"""
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {"metric": "payment_amount", "time": expr, "plan": {}},
    })
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert "实际要包含的起止日期" in result["message"]
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr",
    ["9月1日下午起", "9月1日不含当天起"],
)
def test_page_endpoint_开口尾段有限定时拒绝且不执行_SQL(service, mode, expr):
    """C1 第 9 轮：日期与「起 / 以来」之间的限定词不能被丢掉后按起点到昨天执行。"""
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {"metric": "payment_amount", "time": expr, "plan": {}},
    })
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert "开口区间" in result["message"]
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr",
    [
        "9月1日到9月25日（含去年9月25日）",
        "9月1日到9月25日（除外9月20日）",
        "9月1日到9月25日（9月20日",
    ],
)
def test_page_endpoint_括号内容不安全时拒绝且不执行_SQL(service, mode, expr):
    """C1 第 9 轮：括号先整体隔离；换基准、排除条件、未闭合括号都不能当端点。"""
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {"metric": "payment_amount", "time": expr, "plan": {}},
    })
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert "实际要包含的起止日期" in result["message"]
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr,message",
    [
        ("9月1日下午起的支付金额", "开口区间"),
        ("9月1日不含当天起的支付金额", "开口区间"),
        ("9月1日到9月25日（含去年9月25日）支付金额", "实际要包含的起止日期"),
        ("9月1日到9月25日（除外9月20日）支付金额", "实际要包含的起止日期"),
        ("9月1日到9月25日（9月20日支付金额", "实际要包含的起止日期"),
    ],
)
def test_page_endpoint_自然语言日期结构不完整时澄清(natural_service, mode, expr, message):
    """C1 第 9 轮：自然语言首问也不能从没读懂的结构里挑日期执行 SQL。"""
    client = natural_service
    response = client.post("/api/query", json={"question": expr, "query_mode": mode})
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert message in result["message"]
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr",
    [
        "9月1日下午起",
        "9月1日不含当天起",
        "9月1日到9月25日（含去年9月25日）",
        "9月1日到9月25日（除外9月20日）",
        "9月1日到9月25日（9月20日",
    ],
)
def test_page_endpoint_存量条件日期结构不完整时拒绝且不执行_SQL(service, mode, expr):
    """C1 第 9 轮：旧历史里的既有条件重开后同样不能执行错数 SQL。"""
    client, _ = service
    conditions = QueryConditions(metric="payment_amount", time=expr, plan={})
    conversation = Conversation(owner_id="user:alice")
    conversation.add(Turn(
        question="按条件查询", intent=conditions.to_intent(), metric="payment_amount",
        ok=True, meta={"query_conditions": conditions.model_dump(), "query_mode": mode},
    ))
    web._conversations.save(conversation)
    web._datasource.execute = lambda *args, **kwargs: pytest.fail("拒绝路径不该执行 SQL")
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conversation_id": conversation.id, "conditions": conditions.model_dump(),
    })
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


# ---------------------------------------------------------------------------
# C1 第 10 轮：注记按最终端点校验、相对基准词空白变体、括号日期分隔符
# ---------------------------------------------------------------------------

_KINDS = [
    pytest.param(KnowledgeBase, id="knowledge"),
    pytest.param(OssieKnowledgeBase, id="ossie"),
    pytest.param(lambda: McsCatalog(MCS_MODEL_PATH), id="mcs"),
]

#: 自动 fixture 会把 `web.agent.ask` 换成桩；自然语言正例从这里取原函数。
_REAL_AGENT_ASK = agent.ask


def _cross_year_partitions() -> list[str]:
    start = date(2025, 12, 1)
    return [(start + timedelta(days=offset)).strftime("%Y%m%d") for offset in range(87)]


def _patched_cross_year_source() -> FixtureDataSource:
    """样例库只覆盖 20260912 起；跨年窗口需要补一份分区清单才能通过覆盖核对。"""
    source = FixtureDataSource()
    source._partitions["dwd_trade_payment_di"] = _cross_year_partitions()
    return source


def _run_first_and_replay(expr, kind, tmp_path, *, today, source_factory=FixtureDataSource):
    """同一表达式分别走「自然语言首问」和「已存条件复跑」，返回 (产物, 数据源)。"""
    outcomes = []
    for structured, extra in (
        (
            True,
            {"llm": SemanticStub({"metric": "payment_amount", "time": {"expr": expr}})},
        ),
        (
            False,
            {
                "llm": PresentationOnly(),
                "conditions": QueryConditions(metric="payment_amount", time=expr, plan={}),
            },
        ),
    ):
        source = source_factory()
        result = pipeline.run(
            "按条件查询", structured=structured, kb=kind(), datasource=source,
            today=today, output_dir=tmp_path, **extra,
        )
        outcomes.append((result, source))
    return outcomes


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize(
    "expr,window",
    [
        # C1.2：基准词内部的空白要同时被校验和日期换算识别。
        ("上个月20日到本 月25日", ("2026-08-20", "2026-09-25")),
        # C1.3：括号复述要保留日期自身的点号分隔符。
        ("2026.9.1到2026.9.25（含2026.9.25）", ("2026-09-01", "2026-09-25")),
    ],
)
def test_自然语言首问与条件复跑按最终端点查对窗口(kind, expr, window, tmp_path):
    """C1 第 10 轮：首问和存量复跑共用同一份端点，不能只在校验里接受空白别名。"""
    for result, source in _run_first_and_replay(expr, kind, tmp_path, today=TODAY):
        assert result.ok, result.message
        start = max(window[0], "2026-09-12")  # 样例数据从 20260912 起
        end = window[1]
        assert f"pt >= '{start.replace('-', '')}'" in result.sql
        assert f"pt <= '{end.replace('-', '')}'" in result.sql
        expected = source.execute(
            "SELECT sum(amount) FROM dwd_trade_payment_di "
            f"WHERE pt >= '{start.replace('-', '')}' AND pt <= '{end.replace('-', '')}'"
        )
        assert float(result.result.rows[0][0]) == float(expected.iloc[0, 0])


@pytest.mark.parametrize("kind", _KINDS)
def test_跨年注记冲突的首问与复跑都拒绝且不执行_SQL(kind, tmp_path):
    """C1.1：注记指向跨年回卷前的旧端点时，两种入口都必须澄清，不执行 SQL。"""
    expr = "去年12月1日到2月25日（含去年2月25日）"
    calls = []

    def make_source():
        source = _patched_cross_year_source()
        execute = source.execute
        source.execute = lambda *args, **kwargs: calls.append(args) or execute(*args, **kwargs)
        return source

    outcomes = _run_first_and_replay(
        expr, kind, tmp_path, today=date(2026, 3, 26), source_factory=make_source
    )
    assert calls == []
    for result, _ in outcomes:
        assert not result.ok
        assert "括号注记与查询区间不一致" in result.message
        assert not result.sql


@pytest.mark.parametrize("kind", _KINDS)
def test_跨年等价注记的首问与复跑按最终窗口执行(kind, tmp_path):
    """C1.1：`（含今年2月25日）` 与回卷后的端点同义，要真正执行最终窗口。

    样例库没有 2025-12 ~ 2026-02 的数据，但分区清单补齐后 SQL 仍按解析出的
    最终端点生成；不能因为注记比较的是调整前结束日而误拒。
    """
    expr = "去年12月1日到2月25日（含今年2月25日）"
    for result, _ in _run_first_and_replay(
        expr, kind, tmp_path, today=date(2026, 3, 26),
        source_factory=_patched_cross_year_source,
    ):
        assert result.ok, result.message
        assert "pt >= '20251201'" in result.sql
        assert "pt <= '20260225'" in result.sql


def _sse_result(response):
    return next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )


def _force_natural_time(monkeypatch, expr, *, today=None):
    """自然语言首问的正例：问句带指标词走快路径，模型桩只给出干净的时间表达式。"""
    real_ask = _REAL_AGENT_ASK

    def answer(question, **kwargs):
        return real_ask(
            question,
            today=TODAY if today is None else today,
            llm=SemanticStub({"metric": "payment_amount", "time": {"expr": expr}}),
            **kwargs,
        )

    monkeypatch.setattr(web.agent, "ask", answer)


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr,window",
    [
        ("上个月20日到本 月25日", ("2026-08-20", "2026-09-25")),
        ("2026.9.1到2026.9.25（含2026.9.25）", ("2026-09-01", "2026-09-25")),
    ],
)
def test_page_endpoint_空白基准与点号注记复跑查对区间(service, mode, expr, window):
    """C1 第 10 轮：三种模式的存量条件复跑按最终端点查对同一窗口。"""
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {"metric": "payment_amount", "time": expr, "plan": {}},
    })
    assert response.status_code == 200, response.text
    result = _sse_result(response)
    assert result["ok"], result["message"]
    start = max(window[0], "2026-09-12").replace("-", "")
    end = window[1].replace("-", "")
    assert f"pt >= '{start}'" in result["sql"] and f"pt <= '{end}'" in result["sql"]
    expected = web._datasource.execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di "
        f"WHERE pt >= '{start}' AND pt <= '{end}'"
    )
    assert float(result["data"]["rows"][0][0]) == float(expected.iloc[0, 0])


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr",
    ["上个月20日到本 月25日", "2026.9.1到2026.9.25（含2026.9.25）"],
)
def test_page_endpoint_空白基准与点号注记自然语言首问查对区间(
    service, mode, expr, monkeypatch
):
    """C1 第 10 轮：自然语言首问也要按最终端点查对窗口，不换窗口。"""
    client, _ = service
    _force_natural_time(monkeypatch, expr)
    response = client.post("/api/query", json={
        "question": f"{expr}的支付金额", "query_mode": mode,
    })
    assert response.status_code == 200, response.text
    result = _sse_result(response)
    assert result["ok"], result["message"]
    assert "pt >= '20260912'" in result["sql"] and "pt <= '20260925'" in result["sql"]
    expected = web._datasource.execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di "
        "WHERE pt >= '20260912' AND pt <= '20260925'"
    )
    assert float(result["data"]["rows"][0][0]) == float(expected.iloc[0, 0])


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_page_endpoint_跨年注记冲突自然语言首问拒绝(natural_service, mode, monkeypatch):
    """C1.1：首问里的注记指向跨年回卷前的旧端点时澄清，不执行 SQL。"""
    monkeypatch.setattr("tests.test_query_conditions.TODAY", date(2026, 3, 26))
    client = natural_service
    response = client.post("/api/query", json={
        "question": "去年12月1日到2月25日（含去年2月25日）的支付金额", "query_mode": mode,
    })
    assert response.status_code == 200, response.text
    result = _sse_result(response)
    assert result["ok"] is False
    assert "括号注记与查询区间不一致" in result["message"]
    assert not result.get("sql")


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_page_endpoint_跨年注记冲突条件复跑拒绝(service, mode, monkeypatch):
    """C1.1：存量条件复跑同样按最终端点核对注记。"""
    monkeypatch.setattr("tests.test_query_conditions.TODAY", date(2026, 3, 26))
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {
            "metric": "payment_amount",
            "time": "去年12月1日到2月25日（含去年2月25日）",
            "plan": {},
        },
    })
    assert response.status_code == 200, response.text
    result = _sse_result(response)
    assert result["ok"] is False
    assert "括号注记与查询区间不一致" in result["message"]
    assert not result.get("sql")


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_page_endpoint_跨年等价注记自然语言首问查对最终窗口(service, mode, monkeypatch):
    """C1.1：`（含今年2月25日）` 的首问要执行回卷后的最终窗口。"""
    expr = "去年12月1日到2月25日（含今年2月25日）"
    web._datasource._partitions["dwd_trade_payment_di"] = _cross_year_partitions()
    _force_natural_time(monkeypatch, expr, today=date(2026, 3, 26))
    client, _ = service
    response = client.post("/api/query", json={
        "question": f"{expr}的支付金额", "query_mode": mode,
    })
    assert response.status_code == 200, response.text
    result = _sse_result(response)
    assert result["ok"], result["message"]
    assert "pt >= '20251201'" in result["sql"] and "pt <= '20260225'" in result["sql"]


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_page_endpoint_跨年等价注记条件复跑查对最终窗口(service, mode, monkeypatch):
    """C1.1：同一注记在存量条件复跑里也不能被回卷前的结束日误拒。"""
    monkeypatch.setattr("tests.test_query_conditions.TODAY", date(2026, 3, 26))
    web._datasource._partitions["dwd_trade_payment_di"] = _cross_year_partitions()
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {
            "metric": "payment_amount",
            "time": "去年12月1日到2月25日（含今年2月25日）",
            "plan": {},
        },
    })
    assert response.status_code == 200, response.text
    result = _sse_result(response)
    assert result["ok"], result["message"]
    assert "pt >= '20251201'" in result["sql"] and "pt <= '20260225'" in result["sql"]


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr,window",
    [
        ("9月2日起", ("2026-09-02", "2026-09-25")),
        ("9月1日到9月25日（含当天）", ("2026-09-01", "2026-09-25")),
        ("9月1日（含9月1日）到9月25日", ("2026-09-01", "2026-09-25")),
    ],
)
def test_page_endpoint_合法开口与注记三模式查对区间(service, mode, expr, window):
    """C1 第 9 轮：补齐校验后，明确支持的开口起点和同义注记仍要查对窗口。"""
    client, _ = service
    response = client.post("/api/query", json={
        "question": "按条件查询", "query_mode": mode,
        "conditions": {"metric": "payment_amount", "time": expr, "plan": {}},
    })
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"], result["message"]
    start = max(window[0], "2026-09-12").replace("-", "")
    end = window[1].replace("-", "")
    assert f"pt >= '{start}'" in result["sql"] and f"pt <= '{end}'" in result["sql"]
    expected = web._datasource.execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di "
        f"WHERE pt >= '{start}' AND pt <= '{end}'"
    )
    assert float(result["data"]["rows"][0][0]) == float(expected.iloc[0, 0])


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "question",
    [
        "截止9月25日支付金额",
        "9月25日之前支付金额",
        "截止：9月25日支付金额",
        "9月25日（含）前支付金额",
        "截止日期是9月25日支付金额",
        "9月25日（不含当日）之前支付金额",
        "9月25日之前（含9月25日）支付金额",
    ],
)
def test_page_endpoint_自然语言只有上界时请用户补起点(natural_service, mode, question):
    """自然语言入口同样不能把「到某天为止」静默缩成那一天。"""
    client = natural_service
    response = client.post("/api/query", json={"question": question, "query_mode": mode})
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert "缺少起点" in result["message"]
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize("question", ["大概9月25日支付金额", "9月25日左右支付金额"])
def test_page_endpoint_自然语言单端未知修饰时补全口径(natural_service, mode, question):
    """C1 第 8 轮：自然语言入口同样不能从没读懂的话里挑一个日期查一天。"""
    client = natural_service
    response = client.post("/api/query", json={"question": question, "query_mode": mode})
    assert response.status_code == 200, response.text
    result = next(
        json.loads(line[6:]) for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )
    assert result["ok"] is False
    assert "请补全时间口径" in result["message"]
    assert not result.get("sql"), f"拒绝路径不该执行 SQL：{result['sql']!r}"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "expr,window",
    [
        ("过去2月……", ("2026-07-26", "2026-09-25")),
        ("过去7日：", ("2026-09-19", "2026-09-25")),
    ],
)
def test_page_endpoint_自然语言标点条件三模式复跑查对区间(natural_service, mode, expr, window):
    """自然语言入口 → 历史条件 → 复跑：三种模式下句末标点都不能改变窗口。"""
    client = natural_service

    def result_of(body):
        response = client.post("/api/query", json=body)
        assert response.status_code == 200, response.text
        return next(
            json.loads(line[6:]) for line in response.text.splitlines()
            if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
        )

    start = max(window[0], "2026-09-12").replace("-", "")
    end = window[1].replace("-", "")
    first = result_of({"question": expr, "query_mode": mode})
    assert first["ok"], first["message"]
    assert f"pt >= '{start}'" in first["sql"] and f"pt <= '{end}'" in first["sql"], first["sql"]
    assert first["query_conditions"]["time"] == expr

    stored = client.get("/api/conversations/" + first["conversation_id"]).json()
    saved = stored["messages"][-1]["query_conditions"]
    replay = result_of({
        "question": "按条件查询", "query_mode": mode,
        "conversation_id": first["conversation_id"], "conditions": saved,
    })
    assert replay["ok"], replay["message"]
    assert f"pt >= '{start}'" in replay["sql"] and f"pt <= '{end}'" in replay["sql"], replay["sql"]

    expected = web._datasource.execute(
        "SELECT sum(amount) FROM dwd_trade_payment_di "
        f"WHERE pt >= '{start}' AND pt <= '{end}'"
    )
    assert float(replay["data"]["rows"][0][0]) == float(expected.iloc[0, 0])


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
