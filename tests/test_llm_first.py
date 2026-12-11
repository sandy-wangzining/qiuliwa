"""LLM 首步理解与独立验收。

覆盖三件事：

1. **一次理解、一次分流**：数据类直连取数工具并复用首步槽位（不再二次解析）；
   口径/字段走知识工具（零 SQL）；归因从第一轮进 harness；闲聊只回一句。
2. **时间由代码复核**：模型给的合法区间不能替用户补时间；原话片段优先；
   已确认条件跳过理解与规划调用，相对表达式按基准日重算。
3. **方案验收表**：固定基准日 2026-03-31 的完整支付 fixture，三种模式下的
   实际 SQL、单次执行与独立聚合；2026-04-02 复跑历史验证区间重算；
   跨年闰日窗口（2023-12-01 ~ 2024-02-29）包含 02-29。

测试全部使用临时 fixture / 临时 SQLite / 模型桩，不连真实 MaxCompute、模型或飞书。
"""

from __future__ import annotations

import json
import re
import threading
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src import agent, cli, parse, pipeline, web
from src.conversation import Conversation, Turn
from src.datasource import FixtureDataSource
from src.harness.base import ToolContext, ToolResult
from src.harness.registry import ToolEntry, ToolRegistry
from src.history import SqliteConversationStore
from src.kb import KnowledgeBase
from src.llm import LLMReply, ToolCall
from src.models import Intent, QueryConditions, TimeSlot
from src.tools.query_metric import QueryMetricTool


# ---------------------------------------------------------------------------
# 模型桩：按系统提示区分「首步理解 / 工具解析 / 规划 / 写 SQL / 呈现」
# ---------------------------------------------------------------------------


def _question_from_prompt(user: str) -> str:
    text = (
        user.split("【用户这一句】", 1)[1]
        if "【用户这一句】" in user
        else user.split("\n\n", 1)[-1]
    )
    return text.split("【已录入的指标】", 1)[0].strip()


def _data(
    metric: str = "payment_amount",
    expr: str = "",
    dimensions=None,
    *,
    status: str = "absent",
    fragment: str = "",
    attribution: bool = False,
    followup: bool | None = None,
) -> dict:
    payload: dict = {
        "request_type": "attribution" if attribution else "data",
        "metric": metric,
    }
    if attribution:
        payload["attribution"] = True
    time: dict = {"status": status}
    if expr:
        time["expr"] = expr
    if fragment:
        time["fragment"] = fragment
    if len(time) > 1:
        payload["time"] = time
    if dimensions is not None:
        payload["dimensions"] = list(dimensions)
    if followup is not None:
        payload["is_followup"] = followup
    return payload


def _knowledge(kind: str, target: str = "") -> dict:
    return {"request_type": "knowledge", "knowledge": {"kind": kind, "target": target}}


class EntryStub:
    """首步与工具解析共用的桩；按提示标记分别计数，钉住"只解析一次"。"""

    def __init__(
        self,
        answers: dict[str, dict] | None = None,
        *,
        invalid_json: bool = False,
        script: list | None = None,
        plans: dict[str, dict] | None = None,
    ) -> None:
        self.answers = answers or {}
        self.invalid_json = invalid_json
        self.script = list(script or [])
        # 受限语义查询参数（排序 / Top N）按问句给；没配的问句仍返回空默认值。
        self.plans = plans or {}
        self.entry_calls = 0
        self.tool_parse_calls = 0
        self.plan_calls = 0
        self.sql_calls = 0
        self.tool_rounds = 0
        self.tool_choices: list[str] = []

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        if "【首步理解】" in system:
            self.entry_calls += 1
            if self.invalid_json:
                return "这不是 JSON"
            question = _question_from_prompt(user)
            answer = self.answers.get(question)
            if answer is None:
                answer = _data()
            return json.dumps(answer, ensure_ascii=False)
        if "解析器" in system:
            self.tool_parse_calls += 1
            question = _question_from_prompt(user)
            answer = self.answers.get(question) or _data()
            return json.dumps(answer, ensure_ascii=False)
        if "语义查询参数" in system:
            self.plan_calls += 1
            match = re.search(r"用户原话：([^\n]+)", user)
            question = match.group(1).strip() if match else ""
            return json.dumps(self.plans.get(question, {}), ensure_ascii=False)
        if "可视化专家" in system:
            rows = int(re.search(r"共 (\d+) 行", user).group(1))
            payload = json.loads(re.search(r"^(\[.*\])$", user, re.M).group(1))
            key = list(payload[0])[-1]
            return json.dumps(
                {
                    "title": "t",
                    "xAxis": {"type": "category", "data": [str(i) for i in range(rows)]},
                    "yAxis": {"type": "value"},
                    "series": [{"type": "bar", "data": [row[key] for row in payload]}],
                },
                ensure_ascii=False,
            )
        if "数据分析师" in system:
            return "解读。"
        if "SQL 专家" in system:
            self.sql_calls += 1
            clause = re.search(r"必须带分区字面量过滤：(.+)", user).group(1).strip()
            return (
                "```sql\nSELECT app_name, sum(amount) AS payment_amount "
                "FROM sitindw.dwd_trade_payment_di "
                f"WHERE {clause} GROUP BY app_name\n```"
            )
        return ""

    def complete_with_tools(
        self, system, messages, tools, *, model, max_tokens=2000, tool_choice="auto"
    ):
        self.tool_rounds += 1
        self.tool_choices.append(tool_choice)
        if self.script:
            return self.script.pop(0)
        return LLMReply(text="已完成")


class SpyTool:
    def __init__(self, name: str, *, raw=None, ok: bool = True, message: str = "查到了"):
        self.name = name
        self.raw = raw
        self.ok = ok
        self.message = message
        self.calls: list[dict] = []
        self.contexts: list[ToolContext] = []

    def spec(self):
        return {"name": self.name, "description": "桩工具", "parameters": {"type": "object"}}

    def run(self, args, ctx):
        self.calls.append(args)
        self.contexts.append(ctx)
        return ToolResult(
            ok=self.ok,
            message=self.message,
            raw=self.raw,
            is_final=self.ok and not getattr(self.raw, "data_only", False),
        )


def _registry(*tools: SpyTool) -> ToolRegistry:
    return ToolRegistry([ToolEntry(name=tool.name, tool=tool) for tool in tools])


# ---------------------------------------------------------------------------
# 临时支付 fixture（完整日粒度分区）
# ---------------------------------------------------------------------------

APPS = ("haven", "sitin", "gracechat")


def _write_payment_fixture(root: Path, start: date, end: date) -> pd.DataFrame:
    root.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    day = start
    index = 0
    while day <= end:
        partition = day.strftime("%Y%m%d")
        for app in APPS:
            index += 1
            records.append(
                {
                    "record_id": f"{partition}{index:08d}",
                    "order_id": f"TX{partition}{index:06d}",
                    "user_id": 100000 + index,
                    "app_name": app,
                    "platform": "android" if index % 2 else "ios",
                    "product_id": "subscription_14",
                    "product_type": "subscription",
                    "pay_source": "android" if index % 2 else "ios",
                    "channel": "google pay" if index % 2 else "apple pay",
                    "pay_method": "",
                    "currency": "USD",
                    "amount": round(10 + (day.toordinal() % 13) + len(app) + (index % 7), 2),
                    "is_new_user": 1 if index % 3 == 0 else 0,
                    "pay_time": f"{day.isoformat()} 12:00:00",
                    "pt": partition,
                }
            )
        day += timedelta(days=1)
    frame = pd.DataFrame(records)
    frame.to_csv(root / "dwd_trade_payment_di.csv", index=False)
    partitions = sorted({record["pt"] for record in records})
    (root / "partitions.json").write_text(
        json.dumps({"dwd_trade_payment_di": partitions}), encoding="utf-8"
    )
    return frame


class CountingFixture(FixtureDataSource):
    """数真实执行了几次 SQL（分区检查走 `list_partitions`，不计入）。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.execute_calls = 0

    def execute(self, sql: str, **kwargs):
        self.execute_calls += 1
        return super().execute(sql, **kwargs)


def _expected(frame: pd.DataFrame, start: date, end: date) -> dict[str, float]:
    mask = (frame["pt"] >= start.strftime("%Y%m%d")) & (
        frame["pt"] <= end.strftime("%Y%m%d")
    )
    sums = frame.loc[mask].groupby("app_name")["amount"].sum()
    return {str(app): round(float(value), 6) for app, value in sums.items()}


def _rows(frame_rows) -> dict[str, float]:
    return {str(row[0]): round(float(row[1]), 6) for row in frame_rows}


def _sse_result(response) -> dict:
    return next(
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    )


# ---------------------------------------------------------------------------
# 首步分流：一次理解、一次分流
# ---------------------------------------------------------------------------


def test_取数请求直连工具并复用首步槽位():
    question = "昨天各产品的支付金额"
    stub = EntryStub(
        {question: _data("payment_amount", "昨天", ["产品"], status="explicit", fragment="昨天")}
    )
    tool = SpyTool(
        "query_metric", raw=SimpleNamespace(data_only=False, card=object())
    )
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert stub.entry_calls == 1, "Web/CLI 首步只理解一次"
    assert stub.tool_parse_calls == 0, "同一句不能再让工具解析一次"
    assert tool.calls == [{"question": question}]
    parsed = tool.contexts[0].parsed_intent
    assert parsed.metric == "payment_amount"
    assert parsed.time.expr == "昨天" and parsed.time.status == "explicit"
    assert parsed.dimensions == ["产品"]


def test_知识请求直连知识工具且零取数():
    question = "通话收入怎么算"
    stub = EntryStub({question: _knowledge("metric_detail", "call_revenue")})
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool(
        "query_knowledge", message="call_revenue 口径：当日支付成功金额"
    )
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert "口径" in result.message
    assert knowledge_tool.calls == [{"kind": "metric_detail", "target": "call_revenue"}]
    assert not metric_tool.calls
    assert stub.entry_calls == 1 and stub.tool_parse_calls == 0


def test_寒暄与不支持请求只回一句():
    question = "你好"
    stub = EntryStub({question: {"request_type": "other", "reply": "你好，我是取数助手。"}})
    metric_tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok
    assert result.message == "你好，我是取数助手。"
    assert not metric_tool.calls
    assert stub.tool_rounds == 0


def _conversation_with_payment_turn() -> Conversation:
    conversation = Conversation()
    conversation.add(
        Turn(
            question="昨天的支付金额",
            metric="payment_amount",
            intent=Intent(metric="payment_amount", time=TimeSlot(expr="昨天")),
            answer="昨天支付金额是 1。",
            ok=True,
        )
    )
    return conversation


def test_显式other不因继承指标而执行取数():
    """「好的谢谢」即使模型把上一轮指标抄进槽位，也只能回一句、零取数。"""
    question = "好的谢谢"
    stub = EntryStub(
        {
            question: {
                "request_type": "other",
                "is_followup": True,
                "metric": "payment_amount",
                "reply": "不客气",
            }
        }
    )
    metric_tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool),
        today=date(2026, 3, 31),
        conversation=_conversation_with_payment_turn(),
    )

    assert result.ok
    assert result.message == "不客气"
    assert not metric_tool.calls, "显式 other 不能因为继承了旧指标就执行 SQL"
    assert stub.tool_rounds == 0


def test_上一轮归因时显式other仍只回一句():
    """上一轮在归因，这一句「谢谢」不能继承成归因轮再跑查询。"""
    conversation = Conversation()
    conversation.add(
        Turn(
            question="昨天支付金额为什么跌",
            metric="payment_amount",
            intent=Intent(
                metric="payment_amount", time=TimeSlot(expr="昨天"), attribution=True
            ),
            answer="报告",
            ok=True,
        )
    )
    question = "谢谢"
    stub = EntryStub(
        {
            question: {
                "request_type": "other",
                "is_followup": True,
                "metric": "payment_amount",
                "reply": "不客气",
            }
        }
    )
    metric_tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool),
        today=date(2026, 3, 31),
        conversation=conversation,
    )

    assert result.ok
    assert result.message == "不客气"
    assert not metric_tool.calls


def test_收尾句被模型判成data也不执行取数():
    """Q3：「谢谢你，先这样」整句是寒暄/收尾。模型误判成 data、还给了
    错误但可执行的指标槽位时，首步理解强制按 other 分流——只回一句、
    零取数，指标槽位是模型自造的，不能拿它执行 SQL。"""
    question = "谢谢你，先这样"
    stub = EntryStub(
        {
            question: {
                "request_type": "data",
                "is_followup": False,
                "metric": "payment_amount",
                "time": {"expr": "昨天"},
            }
        }
    )
    metric_tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert not metric_tool.calls, "收尾句被误判成 data 也必须零取数"
    assert stub.tool_rounds == 0


def test_上一轮归因时口径追问仍走知识工具():
    """上一轮归因只影响数据追问；「支付金额怎么算」仍是口径问题，零取数。"""
    conversation = Conversation()
    conversation.add(
        Turn(
            question="昨天支付金额为什么跌",
            metric="payment_amount",
            intent=Intent(
                metric="payment_amount", time=TimeSlot(expr="昨天"), attribution=True
            ),
            answer="报告",
            ok=True,
        )
    )
    question = "支付金额怎么算"
    stub = EntryStub(
        {
            question: {
                "is_followup": True,
                "metric": "payment_amount",
                "knowledge": {"kind": "metric_detail", "target": ""},
            }
        }
    )
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool("query_knowledge", message="口径")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
        conversation=conversation,
    )

    assert result.ok, result.message
    assert knowledge_tool.calls == [
        {"kind": "metric_detail", "target": "payment_amount"}
    ]
    assert not metric_tool.calls


def test_漏报类型时口径问题走知识工具且零取数():
    """模型只给 metric、漏报 request_type：「支付金额怎么算」是知识问题。"""
    question = "支付金额怎么算"
    stub = EntryStub({question: {"metric": "payment_amount"}})
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool("query_knowledge", message="支付金额口径")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert knowledge_tool.calls == [
        {"kind": "metric_detail", "target": "payment_amount"}
    ]
    assert not metric_tool.calls


def test_漏报类型时带数值诉求的字段问法仍按取数():
    """「某个字段按天的金额是多少」是取数，不能因为带「字段」就判成知识问题。"""
    question = "某个字段按天的支付金额是多少"
    stub = EntryStub({question: {"metric": "payment_amount"}})
    metric_tool = SpyTool(
        "query_metric", raw=SimpleNamespace(data_only=False, card=object())
    )
    knowledge_tool = SpyTool("query_knowledge")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert metric_tool.calls == [{"question": question}]
    assert not knowledge_tool.calls


@pytest.mark.parametrize(
    ("question", "kind", "target"),
    [
        ("支付金额的字段分别是什么", "table_fields", ""),
        ("支付金额按天的口径是什么", "metric_detail", "payment_amount"),
        ("退款率的口径和分子分母分别是什么", "metric_detail", "refund_rate"),
    ],
)
def test_漏报类型时结构性词不把字段或口径问题改成取数(question, kind, target):
    """「分别是」「按天」只是结构词，不能压过「字段」「口径」这类知识短语。

    Pi 回归 B1：模型漏报 request_type、只给 metric 时，这三个问法必须走知识工具，
    零 SQL；「某个字段按天的支付金额是多少」这类带数量词的反例仍按取数。
    """
    stub = EntryStub({question: {"metric": target or "payment_amount"}})
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool("query_knowledge", message="知识")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert knowledge_tool.calls == [{"kind": kind, "target": target}]
    assert not metric_tool.calls


@pytest.mark.parametrize(
    ("question", "metric", "kind", "target"),
    [
        ("支付金额的字段有多少个", "payment_amount", "table_fields", ""),
        ("dwd_trade_refund_di 有几个字段", None, "table_fields", "dwd_trade_refund_di"),
        ("支付金额的字段数量是多少", "payment_amount", "table_fields", ""),
    ],
)
def test_漏报类型时字段数量问题仍走知识工具(question, metric, kind, target):
    """「字段数量 / 有几个字段」问的是目录，不能被「多少 / 几」改判成取数。"""
    stub = EntryStub({question: {"metric": metric}})
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool("query_knowledge", message="知识")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert knowledge_tool.calls == [{"kind": kind, "target": target}]
    assert not metric_tool.calls


@pytest.mark.parametrize(
    ("question", "metric", "kind", "target"),
    [
        ("支付金额有几列", "payment_amount", "table_fields", ""),
        ("支付金额的列数是多少", "payment_amount", "table_fields", ""),
        (
            "dwd_trade_payment_di 这张表有多少列",
            None,
            "table_fields",
            "dwd_trade_payment_di",
        ),
        ("dwd_trade_payment_di 有几列", None, "table_fields", "dwd_trade_payment_di"),
    ],
)
def test_漏报类型时列数问题仍走知识工具(question, metric, kind, target):
    """Pi B1-R：问「有几列 / 列数」是目录问题，不能被「几 / 多少」判成取数。

    「列」单独出现（「列出…」）仍是取数动作；这里只覆盖明确的计数写法。
    """
    stub = EntryStub({question: {"metric": metric}})
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool("query_knowledge", message="知识")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok or "哪张表" in result.message, result.message
    assert knowledge_tool.calls == [{"kind": kind, "target": target}]
    assert not metric_tool.calls


def test_漏报类型时带分别是的表字段问题仍按原话表名():
    """「…有哪些字段，分别是什么含义」是字段问题，不能被「分别是」判成取数。

    上一轮是支付金额时，表目标仍取原话里的表和目录，不把继承来的指标当表名。
    """
    question = "dwd_trade_refund_di 有哪些字段，分别是什么含义"
    stub = EntryStub({question: {"metric": None}})
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool("query_knowledge", message="字段清单")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
        conversation=_conversation_with_payment_turn(),
    )

    assert result.ok, result.message
    assert knowledge_tool.calls == [
        {"kind": "table_fields", "target": "dwd_trade_refund_di"}
    ]
    assert not metric_tool.calls


@pytest.mark.parametrize(
    "question", ["dwd_trade_refund_di有哪些字段", "查dwd_trade_refund_di有哪些字段"]
)
def test_表字段追问按原话表名而不把旧指标当表名(question):
    """从支付金额追问「dwd_trade_refund_di有哪些字段」时，target 必须是表名。

    中文紧挨表名（「查dwd_trade_refund_di」）也要能定位——用 `\b` 会把它漏掉。
    """
    stub = EntryStub(
        {
            question: {
                "request_type": "knowledge",
                "is_followup": True,
                "knowledge": {"kind": "table_fields", "target": ""},
            }
        }
    )
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool("query_knowledge", message="字段清单")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
        conversation=_conversation_with_payment_turn(),
    )

    assert result.ok, result.message
    assert knowledge_tool.calls == [
        {"kind": "table_fields", "target": "dwd_trade_refund_di"}
    ]
    assert not metric_tool.calls


def test_追问口径问题可沿用上一轮指标():
    question = "这个指标怎么算"
    stub = EntryStub(
        {
            question: {
                "request_type": "knowledge",
                "is_followup": True,
                "knowledge": {"kind": "metric_detail", "target": ""},
            }
        }
    )
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool("query_knowledge", message="口径")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
        conversation=_conversation_with_payment_turn(),
    )

    assert result.ok, result.message
    assert knowledge_tool.calls == [
        {"kind": "metric_detail", "target": "payment_amount"}
    ]
    assert not metric_tool.calls


def test_归因从第一轮就进harness且首步槽位交给首个切片():
    question = "订单为什么跌"
    stub = EntryStub(
        {question: _data("call_orders", "", None, status="absent", attribution=True)},
        script=[
            LLMReply(
                tool_calls=[
                    ToolCall(id="c1", name="query_metric", arguments={"question": question})
                ]
            ),
            LLMReply(text="## 📊 报告\n\n正文"),
        ],
    )
    tool = SpyTool(
        "query_metric",
        raw=SimpleNamespace(
            data_only=True, attribution=True, dimensions=[], result=None, card=None, sql=""
        ),
        message="材料",
    )
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert result.message.startswith("## 📊 报告"), "报告由模型写，不能把材料当答案"
    assert stub.tool_choices and stub.tool_choices[0] == "required"
    assert len(tool.calls) == 1, "首步判成归因后不该先走一遍普通取数"
    assert tool.contexts[0].parsed_intent is not None


def test_未知请求类型给提示且不执行工具():
    question = "帮我看看这个"
    stub = EntryStub({question: {"request_type": "mystery"}})
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    assert not result.ok
    assert "没看懂" in result.message
    assert not tool.calls


def test_时间状态矛盾给提示且不执行工具():
    question = "各产品的支付金额"
    stub = EntryStub(
        {question: {"request_type": "data", "metric": "payment_amount",
                    "time": {"expr": "昨天", "status": "absent"}}}
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    assert not result.ok
    assert "没有对应的时间表达" in result.message
    assert not tool.calls


def test_模型补出来的区间不能放行():
    question = "支付金额"
    stub = EntryStub(
        {
            question: {
                "request_type": "data",
                "metric": "payment_amount",
                "time": {"expr": "近7天", "status": "explicit", "fragment": "近7天"},
            }
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    assert not result.ok
    assert "没能从原话里确认时间片段" in result.message
    assert not tool.calls


def test_非法相对数量在首步澄清且不执行工具():
    question = "近0天各产品的支付金额"
    stub = EntryStub(
        {
            question: {
                "request_type": "data",
                "metric": "payment_amount",
                "time": {"expr": "近0天", "status": "explicit", "fragment": "近0天"},
            }
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    assert not result.ok
    assert "正整数" in result.message
    assert not tool.calls


def test_首步返回不完整JSON时给提示且不执行工具():
    stub = EntryStub(invalid_json=True)
    tool = SpyTool("query_metric")
    result = agent.ask(
        "昨天的支付金额",
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    assert not result.ok
    assert "没有返回可解析的结果" in result.message
    assert not tool.calls
    # `complete_json` 自带重试（最多 3 次）——"一次理解"指一轮只有这一个解析步骤，
    # 不是"坏 JSON 只问一次"；重试仍不产生任何取数 SQL。
    assert stub.entry_calls >= 1


def test_追问显式时间优先且继承未改变的分组():
    conversation = Conversation()
    conversation.add(
        Turn(
            question="近7天各产品的支付金额",
            intent=Intent(metric="payment_amount", time=TimeSlot(expr="近7天"), dimensions=["产品"]),
            metric="payment_amount",
            ok=True,
        )
    )
    question = "那上月呢"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "上月", None, status="explicit", fragment="上月",
                followup=True,
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        conversation=conversation,
        today=date(2026, 3, 31),
    )

    parsed = tool.contexts[0].parsed_intent
    assert parsed.time.expr == "上月", "追问里的新时间优先"
    assert parsed.dimensions == ["产品"], "没改的分组从上一轮继承"
    assert tool.contexts[0].parsed_is_followup is True


def test_追问没改时间时继承上一轮():
    conversation = Conversation()
    conversation.add(
        Turn(
            question="近7天各产品的支付金额",
            intent=Intent(metric="payment_amount", time=TimeSlot(expr="近7天"), dimensions=["产品"]),
            metric="payment_amount",
            ok=True,
        )
    )
    question = "那再按产品看呢"
    stub = EntryStub(
        {question: {"is_followup": True, "request_type": "data", "time": {"status": "inherited"}}}
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        conversation=conversation,
        today=date(2026, 3, 31),
    )

    parsed = tool.contexts[0].parsed_intent
    assert parsed.time.expr == "近7天" and parsed.time.status == "inherited"
    assert parsed.dimensions == ["产品"]


def test_换话题清掉归因与旧筛选():
    conversation = Conversation()
    conversation.add(
        Turn(
            question="订单为什么跌",
            intent=Intent(
                metric="call_orders",
                time=TimeSlot(expr="近7天"),
                filters=["新用户"],
                attribution=True,
            ),
            metric="call_orders",
            ok=True,
        )
    )
    question = "换话题看昨天的支付金额"
    stub = EntryStub(
        {
            question: {
                "is_followup": False,
                "request_type": "data",
                "metric": "payment_amount",
                "time": {"expr": "昨天", "status": "explicit", "fragment": "昨天"},
            }
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        conversation=conversation,
        today=date(2026, 3, 31),
    )

    parsed = tool.contexts[0].parsed_intent
    assert parsed.metric == "payment_amount"
    assert parsed.attribution is False, "换话题不能继承归因"
    assert parsed.filters == [], "换话题不能继承旧筛选"


def test_已确认条件跳过首步理解与工具解析():
    class Forbidden(EntryStub):
        def complete(self, system, user, *, model, max_tokens=2000):
            if "解析器" in system or "首步理解" in system:
                raise AssertionError("已确认条件不能交回模型重新理解")
            return super().complete(system, user, model=model, max_tokens=max_tokens)

    conditions = QueryConditions(metric="payment_amount", time="昨天", plan={})
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    stub = Forbidden()
    result = agent.ask(
        "按条件查询",
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        conditions=conditions,
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert stub.entry_calls == 0 and stub.tool_parse_calls == 0
    assert tool.calls == [{"question": "按条件查询"}]


# ---------------------------------------------------------------------------
# 首步时间默认值：没说时间沿用昨天，并在结果里看到实际日期
# ---------------------------------------------------------------------------


def test_没说时间时默认昨天且结果可见实际日期(tmp_path):
    root = tmp_path / "fixtures"
    frame = _write_payment_fixture(root, date(2026, 3, 1), date(2026, 3, 31))
    source = CountingFixture(root)
    question = "各产品的支付金额"
    stub = EntryStub({question: {"request_type": "data", "metric": "payment_amount"}})
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        datasource=source,
        registry=ToolRegistry(
            [ToolEntry(name="query_metric", tool=QueryMetricTool())]
        ),
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert result.ok, result.message
    assert "pt = '20260330'" in result.raw.sql
    assert "统计范围" in result.message and "20260330" in result.message
    assert source.execute_calls == 1
    expected = _expected(frame, date(2026, 3, 30), date(2026, 3, 30))
    assert _rows(result.raw.result.rows) == expected


def test_模型改写的单位与原话冲突时以原话为准():
    """原话是「过去两个月」，模型改写成「近2天」——不能按改写后的口径执行。"""
    question = "过去两个月各app的收入情况"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount",
                "近2天",
                ["产品"],
                status="explicit",
                fragment="过去两个月",
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    parsed = tool.contexts[0].parsed_intent
    assert parsed.time.expr == "过去两个月", "服务端以原话片段为准"
    slot = parse.resolve_time(parsed.time.expr, today=date(2026, 3, 31))
    assert (slot.range_start, slot.range_end) == ("2026-01-31", "2026-03-30")


def test_只说最近时即使模型标成没提时间也要澄清():
    """「最近」没有数量和单位，代码不能默认成昨天——那是一个完全不同的窗口。"""
    question = "最近各app的收入"
    stub = EntryStub(
        {question: {"request_type": "data", "metric": "payment_amount"}}
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    assert not result.ok
    assert "没能确定按哪个口径" in result.message or "时间" in result.message
    assert not tool.calls


@pytest.mark.parametrize(
    "expr",
    [
        "2026年",
        "2025年度",
        "2025年全年",
        "近半年",
        "前1天",
        "前3天",
        "前30天",
        "前两周",
        "近俩月",
        "三月",
        "一号",
    ],
)
def test_模型标成absent但原话有服务端可解析的时间要澄清(expr):
    """`resolve_time` 能解析的时间写法，不能被当成"没提时间"默认成昨天。

    `2026年`、`近半年`、`前3天` 这些写法以前不在首步的关键词表里，模型标
    `status=absent` 时会静默只查昨天；`三月`、`一号` 连关键词表之外都算，
    由服务端的起始字符兜底扫描认出来。
    """
    question = f"{expr}各产品的支付流水"
    stub = EntryStub(
        {
            question: {
                "request_type": "data",
                "metric": "payment_amount",
                "time": {"status": "absent"},
            }
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "没能确定按哪个口径" in result.message
    assert not tool.calls, "首步拒绝时不能调用取数工具"


def test_追问里服务端可解析的新时间优先于继承():
    """「那近半年呢」标成 inherited 时，原话里的新时间必须覆盖上一轮的昨天。"""
    conversation = Conversation()
    conversation.add(
        Turn(
            question="昨天的支付流水",
            intent=Intent(
                metric="payment_amount", time=TimeSlot(expr="昨天"), dimensions=["产品"]
            ),
            metric="payment_amount",
            ok=True,
        )
    )
    question = "那近半年呢"
    stub = EntryStub(
        {
            question: {
                "is_followup": True,
                "request_type": "data",
                "time": {"expr": "昨天", "status": "inherited"},
            }
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        conversation=conversation,
        today=date(2026, 9, 26),
    )

    parsed = tool.contexts[0].parsed_intent
    assert parsed.time.expr == "近半年", "追问里明确给出的新时间不能被上一轮覆盖"
    assert parsed.time.status == "explicit"
    slot = parse.resolve_time(parsed.time.expr, today=date(2026, 9, 26))
    assert (slot.range_start, slot.range_end) == ("2026-03-26", "2026-09-25")


def test_追问里无法确认的时间不能沿用上一轮():
    """追问出现时间字样但服务端读不懂（「明天」）时，不能静默继承旧窗口。"""
    conversation = Conversation()
    conversation.add(
        Turn(
            question="昨天的支付流水",
            intent=Intent(metric="payment_amount", time=TimeSlot(expr="昨天")),
            metric="payment_amount",
            ok=True,
        )
    )
    question = "那明天呢"
    stub = EntryStub(
        {
            question: {
                "is_followup": True,
                "request_type": "data",
                "time": {"expr": "昨天", "status": "inherited"},
            }
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        conversation=conversation,
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "时间" in result.message
    assert not tool.calls


@pytest.mark.parametrize(
    ("question", "fragment", "expected_expr", "today", "window"),
    [
        (
            "2023年12月到2024年2月各产品的支付流水",
            "2024年2月",
            "2023年12月到2024年2月",
            date(2024, 3, 1),
            ("2023-12-01", "2024-02-29"),
        ),
        (
            "2026年9月20日到9月25日各产品的支付流水",
            "25日",
            "2026年9月20日到9月25日",
            date(2026, 9, 26),
            ("2026-09-20", "2026-09-25"),
        ),
    ],
)
def test_模型只抄了区间末段时以原话整段为准(question, fragment, expected_expr, today, window):
    """fragment 能逐字定位、但只覆盖区间的一段时，不能把窗口静默收窄。"""
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "", ["产品"], status="explicit", fragment=fragment
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    agent.ask(
        question, llm=stub, kb=KnowledgeBase(), registry=_registry(tool), today=today
    )

    parsed = tool.contexts[0].parsed_intent
    assert parsed.time.expr == expected_expr
    slot = parse.resolve_time(parsed.time.expr, today=today)
    assert (slot.range_start, slot.range_end) == window


def test_未知节假日进入澄清且不执行工具():
    question = "国庆各app的收入情况"
    stub = EntryStub(
        {
            question: {
                "request_type": "data",
                "metric": "payment_amount",
                "time": {"expr": "国庆", "status": "clarify", "fragment": "国庆"},
            }
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 3, 31),
    )

    assert not result.ok
    assert "没看懂时间" in result.message or "时间口径" in result.message
    assert not tool.calls


@pytest.mark.parametrize(
    "phrase",
    ["国庆", "双十一", "第三季度", "上旬", "中秋节", "上半年", "下周", "上周五", "Q3"],
)
def test_未录入时间词即使模型说没提时间也要澄清(phrase):
    """T1：节日 / 季度 / 旬这类明确时间说法没有确定口径时不能默认昨天。"""
    question = f"{phrase}各app的收入情况"
    stub = EntryStub(
        {question: _data("payment_amount", "", ["产品"], status="absent")}
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "没看懂时间" in result.message
    assert not tool.calls, "澄清路径不能调用取数工具"
    assert stub.entry_calls == 1, "一轮只理解一次，且只有一个终局"


def test_追问里未录入时间词不能沿用上一轮():
    """T1：模型把「国庆」标成 inherited 时，不能静默沿用上一轮窗口。"""
    conversation = Conversation()
    conversation.add(
        Turn(
            question="昨天的支付流水",
            intent=Intent(metric="payment_amount", time=TimeSlot(expr="昨天")),
            metric="payment_amount",
            ok=True,
        )
    )
    question = "那国庆呢"
    stub = EntryStub(
        {
            question: {
                "is_followup": True,
                "request_type": "data",
                "time": {"expr": "昨天", "status": "inherited"},
            }
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        conversation=conversation,
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "国庆" in result.message
    assert not tool.calls


def test_能解析的片段旁边还有未录入时间词时也要澄清():
    """T1：模型只摘了「九月」，问句里的「上旬」不能被丢掉后按整月执行。"""
    question = "九月上旬各产品的支付流水"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "", ["产品"], status="explicit", fragment="九月"
            )
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "上旬" in result.message
    assert not tool.calls


@pytest.mark.parametrize(
    ("question", "fragment", "status"),
    [
        ("上周和近7天各产品的收入", "近7天", "explicit"),
        ("上周和近7天各产品的收入", "上周", "explicit"),
        ("上周和近7天各产品的收入", "", "absent"),
        ("昨天和前天的支付金额", "昨天", "explicit"),
    ],
)
def test_多个时间窗口必须选一个且不执行工具(question, fragment, status):
    """T2：一句话里两个互不包含的窗口，一次查询只能做一个，必须请用户选。"""
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "", ["产品"], status=status, fragment=fragment
            )
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "多个时间窗口" in result.message
    assert "请选择其中一个" in result.message
    assert not tool.calls


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        ("昨天到前天各产品的收入", "昨天"),
        ("2026年9月1日到昨天各产品的收入", "昨天"),
    ],
)
def test_残缺相对区间不能只按一端执行(question, fragment):
    """T2：整段区间服务端读不懂时，只摘到一端也不能按那个窗口静默执行。"""
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "", ["产品"], status="explicit", fragment=fragment
            )
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "区间" in result.message and "起止日期" in result.message
    assert not tool.calls


@pytest.mark.parametrize(
    ("question", "fragment", "expected_expr", "today", "window"),
    [
        (
            "2026年9月1日以来各产品的支付流水",
            "2026年9月1日",
            "2026年9月1日以来",
            date(2026, 9, 26),
            ("2026-09-01", "2026-09-25"),
        ),
        (
            "2026年9月20日到9月25日各产品的支付流水",
            "2026年9月20日",
            "2026年9月20日到9月25日",
            date(2026, 9, 26),
            ("2026-09-20", "2026-09-25"),
        ),
        (
            "2023年12月到2月（含2月）各产品的支付流水",
            "2023年12月",
            "2023年12月到2月（含2月）",
            date(2024, 3, 1),
            ("2023-12-01", "2024-02-29"),
        ),
    ],
)
def test_完整开口与双端区间只摘到一端时仍按整段执行(
    question, fragment, expected_expr, today, window
):
    """T2 正向：可独立解析的开口区间 / 双端区间（含同义注记）不能被多窗口检查误伤。"""
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "", ["产品"], status="explicit", fragment=fragment
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=today,
    )

    assert result.ok, result.message
    parsed = tool.contexts[0].parsed_intent
    assert parsed.time.expr == expected_expr
    slot = parse.resolve_time(parsed.time.expr, today=today)
    assert (slot.range_start, slot.range_end) == window


# ---------------------------------------------------------------------------
# M2：排名限定 / 重复次数与时间限定区分
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "近7天前十名产品的支付金额",
        "近7天前10名产品的支付金额",
        "近7天前五名产品的支付金额",
        # 普通量词紧跟清楚业务对象时仍是排名。
        "近7天前10个产品的支付金额",
        "近7天前10个国家的支付金额",
    ],
)
def test_排名限定不当作缺起始日(question):
    """M2：完整窗口后的「前十名 / 前10名」是排名，不是「9月25日前」。"""
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "近7天", ["产品"], status="explicit", fragment="近7天"
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert result.ok, result.message
    parsed = tool.contexts[0].parsed_intent
    assert parsed.time.expr == "近7天"
    slot = parse.resolve_time(parsed.time.expr, today=date(2026, 9, 26))
    assert (slot.range_start, slot.range_end) == ("2026-09-19", "2026-09-25")
    assert stub.entry_calls == 1 and stub.tool_parse_calls == 0


def test_单端截止仍提示缺少起点():
    """M2：没有排名的「9月25日前」仍然只有上界，不能放行。"""
    question = "9月25日前各产品的支付金额"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "", ["产品"], status="explicit", fragment="9月25日"
            )
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "缺少起点" in result.message
    assert not tool.calls


@pytest.mark.parametrize(
    "question",
    [
        "昨天前十名产品的支付金额",
        "昨天前10名产品的支付金额",
        "昨天前5名产品的支付金额",
        "昨天前5类产品的支付金额",
    ],
)
def test_单日窗口的排名限定正常放行(question):
    """M2：明确的排名跟单日窗口也应放行，不能按「缺少起点」拒绝。"""
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "昨天", ["产品"], status="explicit", fragment="昨天"
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert result.ok, result.message
    parsed = tool.contexts[0].parsed_intent
    assert parsed.time.expr == "昨天"
    slot = parse.resolve_time(parsed.time.expr, today=date(2026, 9, 26))
    assert slot.resolved == "2026-09-25" and not slot.is_range
    assert stub.entry_calls == 1 and stub.tool_parse_calls == 0


@pytest.mark.parametrize(
    "phrase",
    [
        "前3个工作日",
        "前2个工作日",
        "前5个工作日",
        "前2个月",
        "前3个自然日",
        "前10天",
        "前3个月",
        "前3个自然月",
        "前2个自然周",
        "前2个工作周",
    ],
)
def test_时间子集量词不当作排名(phrase):
    """M2：`前3个工作日` 这类普通量词是时间子集，不是 Top N，须澄清具体日期。"""
    question = f"本周{phrase}的支付金额"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "本周", ["产品"], status="explicit", fragment="本周"
            )
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok, result.message
    # `前10天` 也会被当作第二个时间窗口，提示文案不同，但都必须零查询澄清。
    assert "时间" in result.message
    assert not tool.calls, "澄清时必须零查询"
    assert stub.entry_calls == 1
    assert parse.explicit_rank(question) is None, "时间子集不能当成排名"


@pytest.mark.parametrize(
    "question",
    [
        "本月前3个自然月的支付金额",
        "本周前2个自然周的支付金额",
        "近30天前2个实际工作日的支付金额",
    ],
)
def test_时间单位复合量词不当作排名(question):
    """B-M2-3：`自然/工作/实际工作 + 时间单位` 是时间子集，须澄清且零查询。

    这类问法实际想要的是整月/整周之外的子集（如本月前的三个自然月），
    不能按「前N个」当成排名、静默按整月/整周执行。
    """
    fragment = next(
        word for word in ("本月", "本周", "近30天") if word in question
    )
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", fragment, ["产品"], status="explicit",
                fragment=fragment,
            )
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok, result.message
    assert "缺少起点" in result.message
    assert not tool.calls, "澄清时必须零查询"
    assert stub.entry_calls == 1


def test_单端截止带明确排名按单日窗口执行():
    """M2：`9月25日前3名` 的「前」按排名读，窗口取 9月25日单日。

    与「昨天前十名」口径一致：带明确量词的排名跟单日窗口放行；
    不带量词的 `9月25日前` 仍按单端截止澄清（见上一条）。
    """
    question = "9月25日前3名产品的支付金额"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "9月25日", ["产品"], status="explicit",
                fragment="9月25日",
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert result.ok, result.message
    parsed = tool.contexts[0].parsed_intent
    assert parsed.time.expr == "9月25日"
    slot = parse.resolve_time(parsed.time.expr, today=date(2026, 9, 26))
    assert slot.resolved == "2026-09-25" and not slot.is_range
    assert stub.entry_calls == 1 and stub.tool_parse_calls == 0


def test_重复次数不当作星期几():
    """M2：`每周三次` 是重复次数，不能被 `周三` 的星期词命中。"""
    question = "近30天每周三次购买用户的支付金额"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "近30天", [], status="explicit", fragment="近30天"
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert result.ok, result.message
    assert tool.contexts[0].parsed_intent.time.expr == "近30天"
    assert stub.entry_calls == 1 and stub.tool_parse_calls == 0


def test_每周三仍按星期几澄清():
    """M2：真正的「每周三」没有确定口径，既有澄清必须保留。"""
    question = "近30天每周三的支付金额"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "近30天", [], status="explicit", fragment="近30天"
            )
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "周三" in result.message
    assert not tool.calls


# ---------------------------------------------------------------------------
# M3：模型截短相邻时间写法时不能按截短片段执行
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "fragment", "word"),
    [
        ("上周末各产品的支付金额", "上周", "上周末"),
        ("大前天各产品的支付金额", "前天", "大前天"),
    ],
)
def test_相邻时间写法被截短时提示真实片段(question, fragment, word):
    """M3：`上周末` 不能按 `上周` 执行，`大前天` 不能按 `前天` 执行。"""
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "", ["产品"], status="explicit", fragment=fragment
            )
        }
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "没看懂时间" in result.message
    assert word in result.message, "提示里要给出原话的真实片段"
    assert not tool.calls
    assert stub.entry_calls == 1


@pytest.mark.parametrize(
    ("question", "expr"),
    [
        ("上周各产品的支付金额", "上周"),
        ("前天各产品的支付金额", "前天"),
    ],
)
def test_可解析的相邻时间词保留(question, expr):
    """M3：补词表不能误伤本来就能解析的「上周」「前天」。"""
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", expr, ["产品"], status="explicit", fragment=expr
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert result.ok, result.message
    assert tool.contexts[0].parsed_intent.time.expr == expr


@pytest.mark.parametrize("phrase", ["上周末", "大前天", "这几天", "这两年", "元宵", "后年"])
def test_明显时间信号不能默认昨天(phrase):
    """M3：这些说法没有确定口径时，模型标 absent 也不能静默查昨天。"""
    question = f"{phrase}各产品的支付金额"
    stub = EntryStub(
        {question: _data("payment_amount", "", ["产品"], status="absent")}
    )
    tool = SpyTool("query_metric")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert not result.ok
    assert "没看懂时间" in result.message
    assert phrase in result.message
    assert not tool.calls


# ---------------------------------------------------------------------------
# M4：首尾空白对齐后只解析一次，另一条问句不吃上一份槽位
# ---------------------------------------------------------------------------


def test_首尾空白不触发二次解析():
    """M4：`agent.ask` 存原问句、工具先 strip，两侧要按等价空白比较。"""
    question = "  近7天各产品的支付金额  "
    stub = EntryStub(
        {
            question.strip(): _data(
                "payment_amount", "近7天", ["产品"], status="explicit", fragment="近7天"
            )
        }
    )
    tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(tool),
        today=date(2026, 9, 26),
    )

    assert result.ok, result.message
    assert tool.calls == [{"question": question}], "原问句原样交给工具"
    assert tool.contexts[0].parsed_intent is not None
    assert stub.entry_calls == 1
    assert stub.tool_parse_calls == 0, "同一句不能再让工具解析一次"


def test_不同问句不吃上一份首步槽位(monkeypatch):
    """M4：空白归一只能对齐同一条问句；换一句必须自己解析。"""
    tool = QueryMetricTool()
    seen: list = []

    def fake_run(question, **kwargs):
        seen.append(kwargs.get("pre_intent"))
        return pipeline.PipelineResult(ok=False, question=question, message="桩")

    monkeypatch.setattr(tool, "_run", fake_run)
    intent = Intent(metric="payment_amount", time=TimeSlot(expr="近7天"))
    ctx = ToolContext(parsed_question="近7天各产品的支付金额", parsed_intent=intent)

    tool.run({"question": "  近7天各产品的支付金额  "}, ctx)
    assert seen[-1] is intent, "首尾空白等价时复用首步槽位"

    tool.run({"question": "近30天各产品的支付金额"}, ctx)
    assert seen[-1] is None, "另一条问句必须自己解析"


# ---------------------------------------------------------------------------
# 页面入口验收：固定基准日 2026-03-31、三种模式、单次执行与独立聚合
# ---------------------------------------------------------------------------


WINDOWS = [
    ("最近一个月", "最近一个月", (date(2026, 2, 28), date(2026, 3, 30))),
    ("近一月", "近1个月", (date(2026, 2, 28), date(2026, 3, 30))),
    ("过去1个月", "近1个月", (date(2026, 2, 28), date(2026, 3, 30))),
    ("过去2月", "近2个月", (date(2026, 1, 31), date(2026, 3, 30))),
    ("过去两个月", "近2个月", (date(2026, 1, 31), date(2026, 3, 30))),
    ("往前数俩月", "近2个月", (date(2026, 1, 31), date(2026, 3, 30))),
    ("过去30天", "近30天", (date(2026, 3, 1), date(2026, 3, 30))),
    ("近30天", "近30天", (date(2026, 3, 1), date(2026, 3, 30))),
    ("过去三十天", "近30天", (date(2026, 3, 1), date(2026, 3, 30))),
    ("上月", "上月", (date(2026, 2, 1), date(2026, 2, 28))),
    ("2月", "2月", (date(2026, 2, 1), date(2026, 2, 28))),
]


def _answers_for_windows() -> dict[str, dict]:
    answers = {}
    for phrase, canonical, _window in WINDOWS:
        question = f"{phrase}各app的收入情况"
        answers[question] = _data(
            "payment_amount",
            canonical,
            ["产品"],
            status="explicit",
            fragment=phrase,
        )
    return answers


@pytest.fixture
def march_env(tmp_path, monkeypatch):
    root = tmp_path / "fixtures"
    frame = _write_payment_fixture(root, date(2025, 11, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    store = SqliteConversationStore(tmp_path / "history.db")
    monkeypatch.setattr(web, "_conversations", store)
    monkeypatch.setattr(web, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(web, "_datasource", source)
    monkeypatch.setattr(web, "_owner_slots", {})
    monkeypatch.setattr(web, "_ask_slots", threading.Semaphore(8))
    monkeypatch.setattr(
        web,
        "get_settings",
        lambda: SimpleNamespace(
            api_token="", api_tokens={"alice": "alice"}, datasource="fixture",
            llm_api_key="yes", model_sql="stub",
        ),
    )
    holder = {"today": date(2026, 3, 31)}
    monkeypatch.setattr("src.partition.today_in", lambda tz="": holder["today"])
    monkeypatch.setattr(parse, "today_in", lambda tz="": holder["today"])
    real_ask = agent.ask
    env = SimpleNamespace(
        frame=frame,
        source=source,
        store=store,
        client=TestClient(web.app, headers={"X-QIULIWA-Token": "alice"}),
        real_ask=real_ask,
        holder=holder,
        stub=None,
    )

    def use_stub(answers: dict[str, dict]) -> EntryStub:
        stub = EntryStub(answers)
        env.stub = stub

        def answer(question, **kwargs):
            return env.real_ask(question, llm=stub, **kwargs)

        monkeypatch.setattr(web.agent, "ask", answer)
        return stub

    env.use_stub = use_stub
    return env


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口三模式窗口与独立聚合(march_env, mode):
    """UI 原话与验收表的每种说法：SQL 区间、单次执行、独立 SQLite 聚合都一致。"""
    stub = march_env.use_stub(_answers_for_windows())
    for phrase, _canonical, (start, end) in WINDOWS:
        question = f"{phrase}各app的收入情况"
        before = march_env.source.execute_calls
        response = march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
        assert response.status_code == 200, response.text
        result = _sse_result(response)
        assert result["ok"], (mode, phrase, result["message"])
        assert march_env.source.execute_calls - before == 1, (mode, phrase, "应只执行一次")
        sql = result["sql"]
        assert f"pt >= '{start:%Y%m%d}'" in sql, (mode, phrase, sql)
        assert f"pt <= '{end:%Y%m%d}'" in sql, (mode, phrase, sql)
        assert "app_name" in sql
        assert _rows(result["data"]["rows"]) == _expected(march_env.frame, start, end)
        assert "统计范围" in result["message"], "结果里要能看到实际查询区间"
        assert result["metric"]["definition"], "指标口径要随结果返回"
        conditions = result["query_conditions"]
        assert conditions["metric"] == "payment_amount"
        assert conditions["dimensions"] == ["产品"]
    assert stub.entry_calls == len(WINDOWS), "每次自然语言请求只理解一次"
    assert stub.tool_parse_calls == 0, "首步槽位必须被取数工具复用"


def test_页面入口排名限定保留窗口与LIMIT(march_env):
    """M2：真实 `/api/query` 下「近7天前十名」查对区间，并按 planner 桩取前 10。"""
    question = "近7天前十名产品的支付金额"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "近7天", ["产品"], status="explicit", fragment="近7天"
            )
        }
    )
    # 排序 / Top N 由受限语义查询参数提供；首步理解不负责生成 LIMIT。
    stub.plans = {question: {"order_by": "metric", "descending": True, "limit": 10}}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": "ossie"}
        )
    )

    assert result["ok"], result["message"]
    sql = result["sql"]
    assert "pt >= '20260324'" in sql, sql
    assert "pt <= '20260330'" in sql, sql
    assert "ORDER BY payment_amount DESC" in sql, sql
    assert "LIMIT 10" in sql, sql
    assert march_env.source.execute_calls - before == 1
    assert stub.entry_calls == 1 and stub.tool_parse_calls == 0
    conditions = result["query_conditions"]
    assert conditions["time"] == "近7天"
    assert conditions["metric"] == "payment_amount"
    assert conditions["dimensions"] == ["产品"]


def test_页面入口单日排名限定保留窗口与LIMIT(march_env):
    """M2：真实 `/api/query` 下「昨天前十名」按单日窗口取前 10，不再误拒。"""
    question = "昨天前十名产品的支付金额"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["产品"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: {"order_by": "metric", "descending": True, "limit": 10}}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": "ossie"}
        )
    )

    assert result["ok"], result["message"]
    sql = result["sql"]
    assert "pt = '20260330'" in sql, sql
    assert "ORDER BY payment_amount DESC" in sql, sql
    assert "LIMIT 10" in sql, sql
    assert march_env.source.execute_calls - before == 1
    assert stub.entry_calls == 1 and stub.tool_parse_calls == 0
    conditions = result["query_conditions"]
    assert conditions["time"] == "昨天"
    assert conditions["metric"] == "payment_amount"
    assert conditions["dimensions"] == ["产品"]


def test_页面入口首尾空白只解析一次(march_env):
    """M4：真实 `/api/query` 带首尾空白时，首步与工具侧按等价空白复用槽位。"""
    question = "  近7天各app的收入情况  "
    stub = march_env.use_stub(
        {
            question.strip(): _data(
                "payment_amount", "近7天", ["产品"], status="explicit", fragment="近7天"
            )
        }
    )
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": "knowledge"}
        )
    )

    assert result["ok"], result["message"]
    sql = result["sql"]
    assert "pt >= '20260324'" in sql, sql
    assert "pt <= '20260330'" in sql, sql
    assert march_env.source.execute_calls - before == 1
    assert stub.entry_calls == 1
    assert stub.tool_parse_calls == 0, "首尾空白不能触发第二次解析"
    conditions = result["query_conditions"]
    assert conditions["time"] == "近7天"
    assert conditions["dimensions"] == ["产品"]


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口明确只看iOS补上平台条件并查对数值(march_env, mode):
    """模型/计划漏掉 platform 时，原话「只看 iOS」必须真的落进 SQL。"""
    question = "昨天只看iOS的支付金额"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", status="explicit", fragment="昨天"
            )
        }
    )
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, result["message"])
    assert march_env.source.execute_calls - before == 1
    sql = result["sql"]
    assert "platform" in sql and "'ios'" in sql, (mode, sql)
    assert "pt = '20260330'" in sql, (mode, sql)
    mask = (march_env.frame["pt"] == "20260330") & (
        march_env.frame["platform"] == "ios"
    )
    expected = float(march_env.frame.loc[mask, "amount"].sum())
    assert result["data"]["rows"][0][0] == pytest.approx(expected)
    assert stub.entry_calls == 1 and stub.tool_parse_calls == 0


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口平台条件与计划矛盾时不执行(march_env, mode):
    """原话只看 iOS，计划却是 android：执行前拒绝，零次 SQL。"""
    question = "昨天只看iOS的支付金额"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {
        question: {"filters": [{"column": "platform", "op": "=", "value": "android"}]}
    }
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert not result["ok"], (mode, result["message"])
    assert march_env.source.execute_calls == before, "矛盾条件不能被执行"
    assert "矛盾" in result["message"], result["message"]
    assert "ios" in result["message"].lower()


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口按平台只是分组不补筛选(march_env, mode):
    """普通「按平台看」是分组，不能擅自加上任何平台取值筛选。"""
    question = "昨天按平台的支付金额"
    march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["平台"], status="explicit", fragment="昨天"
            )
        }
    )
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, result["message"])
    sql = result["sql"]
    assert "GROUP BY platform" in sql, (mode, sql)
    assert "platform =" not in sql and "platform IN" not in sql, (mode, sql)


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "question,plan",
    [
        # 模型计划漏掉 limit
        ("昨天前2名产品的支付金额", {}),
        # 中文数字
        ("昨天前两名产品的支付金额", {}),
        # 错误的 N 与排序方向：用户明确说前 2 名，必须按指标降序取 2
        ("昨天前2名产品的支付金额", {"order_by": "metric", "descending": True, "limit": 5}),
        ("昨天前两名产品的支付金额", {"order_by": "time", "descending": False, "limit": 5}),
        # 明确「最高」时也按指标降序（与无方向的默认一致）
        ("昨天支付金额最高的前两名产品", {"order_by": "metric", "descending": True, "limit": 2}),
    ],
)
def test_页面入口明确前N名保证LIMIT与排序(march_env, mode, question, plan):
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["产品"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: plan}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, question, result["message"])
    assert march_env.source.execute_calls - before == 1
    sql = result["sql"]
    assert "LIMIT 2" in sql, (mode, question, sql)
    assert "ORDER BY payment_amount DESC" in sql, (mode, question, sql)
    mask = march_env.frame["pt"] == "20260330"
    expected = (
        march_env.frame.loc[mask]
        .groupby("app_name")["amount"]
        .sum()
        .nlargest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result["data"]["rows"]) == expected


def test_页面入口前N名模型漏分组时按排名对象补维度(march_env):
    """模型连分组都没给时，「前2名产品」仍要按产品分组排名，而不是给一个总计行。"""
    question = "昨天前2名产品的支付金额"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: {}}
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": "knowledge"}
        )
    )

    assert result["ok"], result["message"]
    sql = result["sql"]
    assert "GROUP BY app_name" in sql, sql
    assert "LIMIT 2" in sql, sql
    mask = march_env.frame["pt"] == "20260330"
    expected = (
        march_env.frame.loc[mask]
        .groupby("app_name")["amount"]
        .sum()
        .nlargest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result["data"]["rows"]) == expected


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口单一排名对象不追加模型误填的分组(march_env, mode):
    """O5：「前2名产品」的排名对象只有一个，模型误填的「渠道」不能变成组合分组。

    按 (渠道, 产品) 排名会得到另一组数字（每个渠道各算一遍），看起来正常却不是
    用户要的产品前 2 名。原话没提「渠道」时按误填丢掉，只按产品分组。
    """
    question = "昨天前2名产品的支付金额"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["渠道"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: {}}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, result["message"])
    assert march_env.source.execute_calls - before == 1
    sql = result["sql"]
    assert "GROUP BY app_name" in sql, (mode, sql)
    assert "channel" not in sql.lower(), (mode, sql)
    assert "LIMIT 2" in sql, (mode, sql)
    mask = march_env.frame["pt"] == "20260330"
    expected = (
        march_env.frame.loc[mask]
        .groupby("app_name")["amount"]
        .sum()
        .nlargest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result["data"]["rows"]) == expected, (mode, sql)


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口排名对象带的后仍不追加模型误填分组(march_env, mode):
    """Pi O5-R：「前2名的产品」同样要认出排名对象，模型误填的渠道不能变成组合分组。

    「的」或空白隔开时旧正则只截到「前2名」，`rank_dimension_word` 返回空串，
    [2.5] 的排名对象一致性核对整段跳过，出来的却是渠道前 2 名。
    """
    question = "昨天支付金额前2名的产品"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["渠道"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: {}}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, result["message"])
    assert march_env.source.execute_calls - before == 1
    sql = result["sql"]
    assert "GROUP BY app_name" in sql, (mode, sql)
    assert "channel" not in sql.lower(), (mode, sql)
    assert "LIMIT 2" in sql, (mode, sql)
    mask = march_env.frame["pt"] == "20260330"
    expected = (
        march_env.frame.loc[mask]
        .groupby("app_name")["amount"]
        .sum()
        .nlargest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result["data"]["rows"]) == expected, (mode, sql)


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口Top排名对象带的后仍不追加模型误填分组(march_env, mode):
    """Pi O5-R2：「Top 2的产品」同样要认出排名对象，模型误填的渠道不能变成组合分组。

    旧正则的 top 分支不允许「的」，`rank_dimension_word` 拿到空串，[2.5] 的
    排名对象一致性核对整段跳过，最终按 (渠道, 产品) 组合分组取前 2 行。
    """
    question = "昨天支付金额Top 2的产品"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["渠道"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: {}}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, result["message"])
    assert march_env.source.execute_calls - before == 1
    sql = result["sql"]
    assert "GROUP BY app_name" in sql, (mode, sql)
    assert "channel" not in sql.lower(), (mode, sql)
    assert "LIMIT 2" in sql, (mode, sql)
    mask = march_env.frame["pt"] == "20260330"
    expected = (
        march_env.frame.loc[mask]
        .groupby("app_name")["amount"]
        .sum()
        .nlargest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result["data"]["rows"]) == expected, (mode, sql)


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口前N款带的后仍保证LIMIT(march_env, mode):
    """Pi O5-R2：「前2款的产品」是排名，不是全量；必须 LIMIT 2 且只回两组。"""
    question = "昨天各产品支付金额前2款的产品"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["产品"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: {}}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, result["message"])
    assert march_env.source.execute_calls - before == 1
    sql = result["sql"]
    assert "LIMIT 2" in sql, (mode, sql)
    assert "LIMIT 10000" not in sql, (mode, sql)
    mask = march_env.frame["pt"] == "20260330"
    expected = (
        march_env.frame.loc[mask]
        .groupby("app_name")["amount"]
        .sum()
        .nlargest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result["data"]["rows"]) == expected, (mode, sql)
    assert len(result["data"]["rows"]) == 2, (mode, sql)


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口排名对象后置分组仍澄清且零执行(march_env, mode):
    """Pi O5-R 相邻反例：「前2名的产品，按渠道看」确实另说了分组，不能组合分组执行。"""
    question = "昨天前2名的产品，按渠道看"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["渠道"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: {}}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert not result["ok"], (mode, result)
    assert march_env.source.execute_calls == before, "排名口径不确定时不能执行"
    assert "渠道" in result["message"] and "排名" in result["message"], result["message"]


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口排名对象与明确分组并存时澄清且零执行(march_env, mode):
    """原话确实另说了分组（「各渠道前2名产品」）时，无法确定排名口径，执行前澄清。"""
    question = "昨天各渠道前2名产品的支付金额"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["渠道"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: {}}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert not result["ok"], (mode, result)
    assert march_env.source.execute_calls == before, "排名口径不确定时不能执行"
    assert "渠道" in result["message"] and "排名" in result["message"], result["message"]


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口普通按渠道分组不受排名核对影响(march_env, mode):
    """相邻正向反例：普通「按渠道」只是分组，不触发排名对象的替换或澄清。"""
    question = "昨天按渠道的支付金额"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["渠道"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: {}}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, result["message"])
    assert march_env.source.execute_calls - before == 1
    sql = result["sql"]
    assert "GROUP BY channel" in sql, (mode, sql)
    mask = march_env.frame["pt"] == "20260330"
    expected = (
        march_env.frame.loc[mask].groupby("channel")["amount"].sum().round(6).to_dict()
    )
    assert _rows(result["data"]["rows"]) == expected, (mode, sql)


def test_排名对象允许名位后的或空白():
    """量词后接「的」或空格时，排名对象仍要能读出来（Pi O5-R / O5-R2）。"""
    assert parse.explicit_rank("昨天支付金额前2名的产品") == 2
    assert parse.rank_dimension_word("昨天支付金额前2名的产品") == "产品"
    assert parse.rank_dimension_word("昨天支付金额前2名 产品") == "产品"
    assert parse.rank_dimension_word("昨天前2名的渠道") == "渠道"
    assert parse.rank_dimension_word("昨天前2名的支付金额") == ""
    # O5-R2：Top N 与「个/款」量词分支同样允许「的」
    assert parse.explicit_rank("昨天支付金额Top 2的产品") == 2
    assert parse.rank_dimension_word("昨天支付金额Top 2的产品") == "产品"
    assert parse.explicit_rank("昨天各产品支付金额前2款的产品") == 2
    assert parse.rank_dimension_word("昨天各产品支付金额前2款的产品") == "产品"


def test_排名方向识别():
    assert parse.rank_direction("昨天各产品支付金额升序排名前2名") == "asc"
    assert parse.rank_direction("昨天支付金额最低的前两名产品") == "asc"
    assert parse.rank_direction("昨天支付金额从低到高排名前2名") == "asc"
    assert parse.rank_direction("昨天支付金额最高的前两名产品") == "desc"
    assert parse.rank_direction("昨天前2名产品的支付金额") == ""
    assert parse.rank_direction(
        "昨天支付金额升序和降序排名前2名产品"
    ) == "conflict"


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
@pytest.mark.parametrize(
    "question,plan",
    [
        (
            "昨天各产品支付金额升序排名前2名",
            {"order_by": "metric", "descending": False, "limit": 2},
        ),
        (
            "昨天支付金额最低的前两名产品",
            {"order_by": "metric", "descending": False, "limit": 2},
        ),
        # 计划方向/数量写反时，用户明确的升序仍然优先
        (
            "昨天各产品支付金额升序排名前2名",
            {"order_by": "time", "descending": True, "limit": 5},
        ),
    ],
)
def test_页面入口明确升序排名保留ASC并取最小两组(march_env, mode, question, plan):
    """用户明确「升序 / 最低」时，不能被普通 Top N 的默认降序静默反转。"""
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "昨天", ["产品"], status="explicit", fragment="昨天"
            )
        }
    )
    stub.plans = {question: plan}
    before = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, question, result["message"])
    assert march_env.source.execute_calls - before == 1
    sql = result["sql"]
    assert "ORDER BY payment_amount ASC" in sql, (mode, question, sql)
    assert "LIMIT 2" in sql, (mode, question, sql)
    mask = march_env.frame["pt"] == "20260330"
    expected = (
        march_env.frame.loc[mask]
        .groupby("app_name")["amount"]
        .sum()
        .nsmallest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result["data"]["rows"]) == expected


def test_页面入口排名方向冲突时执行前澄清(tmp_path):
    from tests.test_ossie import SemanticStub

    source = FixtureDataSource()
    source.execute = lambda *args, **kwargs: pytest.fail("方向冲突不能执行 SQL")
    result = pipeline.run(
        "昨天支付金额升序和降序排名前2名产品的支付金额",
        structured=True,
        llm=SemanticStub(
            {"metric": "payment_amount", "time": {"expr": "昨天"}, "dimensions": ["产品"]},
            {"order_by": "metric", "descending": False, "limit": 2},
        ),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert not result.ok
    assert "方向" in result.message


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口前2个平台排名保留窗口与分组(march_env, mode):
    """「近7天前2个平台」：时间窗口、平台分组和 LIMIT 2 必须同时成立。"""
    question = "近7天前2个平台的支付金额"
    stub = march_env.use_stub(
        {
            question: _data(
                "payment_amount", "近7天", ["平台"], status="explicit", fragment="近7天"
            )
        }
    )
    stub.plans = {question: {}}
    result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": mode}
        )
    )

    assert result["ok"], (mode, result["message"])
    sql = result["sql"]
    assert "pt >= '20260324'" in sql and "pt <= '20260330'" in sql, (mode, sql)
    assert "GROUP BY platform" in sql, (mode, sql)
    assert "LIMIT 2" in sql, (mode, sql)
    mask = (march_env.frame["pt"] >= "20260324") & (
        march_env.frame["pt"] <= "20260330"
    )
    expected = (
        march_env.frame.loc[mask]
        .groupby("platform")["amount"]
        .sum()
        .nlargest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result["data"]["rows"]) == expected


def test_并列指标在真实工具上零执行并列出指标(tmp_path):
    """模型只给 payment_amount 时，「支付金额和退款金额」也不能悄悄只查一个。"""
    root = tmp_path / "parallel"
    _write_payment_fixture(root, date(2026, 3, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    question = "昨天支付金额和退款金额分别是多少"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "昨天", status="explicit", fragment="昨天"
            )
        }
    )
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        datasource=source,
        registry=ToolRegistry(
            [ToolEntry(name="query_metric", tool=QueryMetricTool())]
        ),
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert not result.ok
    assert source.execute_calls == 0, "并列指标必须在执行前停下"
    assert "payment_amount" in result.message
    assert "refund_amount" in result.message


def test_并列指标按最长别名匹配避免重叠误判():
    from src.tools.query_metric import _parallel_metrics

    kb = KnowledgeBase()
    assert not _parallel_metrics("昨天净营收是多少", kb)
    assert not _parallel_metrics("昨天通话收入是多少", kb)
    assert not _parallel_metrics("昨天支付金额和充值金额分别是多少", kb)
    assert [card.metric for card in _parallel_metrics("昨天支付金额和退款金额分别是多少", kb)] == [
        "payment_amount",
        "refund_amount",
    ]
    assert [card.metric for card in _parallel_metrics("查询最近一个月每天的总收入和投放情况", kb)] == [
        "payment_amount",
        "ug_spend",
    ]


def test_页面入口首页理解只清分组保留实体(march_env):
    """首步理解路径同样共用 `_entity_to_inherit`：「那不分产品了」保留 haven。"""
    first = "昨天各产品的支付金额"
    second = "那不分产品了"
    first_answer = _data(
        "payment_amount", "昨天", ["产品"], status="explicit", fragment="昨天"
    )
    first_answer["entity"] = {"type": "app", "value": "haven"}
    march_env.use_stub(
        {
            first: first_answer,
            second: {
                "is_followup": True,
                "request_type": "data",
                "metric": "payment_amount",
                "entity": None,
                "time": {"status": "inherited"},
                "dimensions": [],
            },
        }
    )
    first_result = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": first, "query_mode": "knowledge"}
        )
    )
    assert first_result["ok"], first_result["message"]
    assert "GROUP BY app_name" in first_result["sql"]

    before = march_env.source.execute_calls
    second_result = _sse_result(
        march_env.client.post(
            "/api/query",
            json={
                "question": second,
                "query_mode": "knowledge",
                "conversation_id": first_result["conversation_id"],
            },
        )
    )

    assert second_result["ok"], second_result["message"]
    assert march_env.source.execute_calls - before == 1
    sql = second_result["sql"]
    assert "app_name = 'haven'" in sql, sql
    assert "GROUP BY" not in sql, sql
    expected = march_env.frame[
        (march_env.frame["pt"] == "20260330")
        & (march_env.frame["app_name"] == "haven")
    ]["amount"].sum()
    assert second_result["data"]["rows"][0][0] == pytest.approx(float(expected))


def test_旧入口排名未兑现时零执行(tmp_path):
    from tests.test_pipeline import StubLLM

    root = tmp_path / "legacy-rank"
    _write_payment_fixture(root, date(2026, 3, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    sql = """
SELECT app_name, sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260330'
GROUP BY app_name
ORDER BY payment_amount DESC
"""
    result = pipeline.run(
        "昨天前2名产品的支付金额",
        llm=StubLLM(
            sql=sql,
            intent={
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": ["产品"],
            },
        ),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert not result.ok
    assert source.execute_calls == 0, "没写出 LIMIT 2 的排名 SQL 不能执行"
    assert "前 2 名" in result.message


def test_旧入口升序排名按ASC执行并取最小两组(tmp_path):
    from tests.test_pipeline import StubLLM

    root = tmp_path / "legacy-asc"
    frame = _write_payment_fixture(root, date(2026, 3, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    sql = """
SELECT app_name, sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260330'
GROUP BY app_name
ORDER BY payment_amount ASC
LIMIT 2
"""
    result = pipeline.run(
        "昨天支付金额最低的前两名产品",
        llm=StubLLM(
            sql=sql,
            intent={
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": ["产品"],
            },
        ),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert result.ok, result.message
    assert source.execute_calls == 1
    expected = (
        frame.loc[frame["pt"] == "20260330"]
        .groupby("app_name")["amount"]
        .sum()
        .nsmallest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result.result.rows) == expected


def test_旧入口升序问题写成降序时零执行(tmp_path):
    from tests.test_pipeline import StubLLM

    root = tmp_path / "legacy-asc-wrong"
    _write_payment_fixture(root, date(2026, 3, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    sql = """
SELECT app_name, sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260330'
GROUP BY app_name
ORDER BY payment_amount DESC
LIMIT 2
"""
    result = pipeline.run(
        "昨天支付金额最低的前两名产品",
        llm=StubLLM(
            sql=sql,
            intent={
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": ["产品"],
            },
        ),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert not result.ok
    assert source.execute_calls == 0, "用户要升序时不能执行降序排名"
    assert "升序" in result.message


def test_旧入口排名对象不允许附加误填分组(tmp_path):
    """O5 旧入口：模型多按一个维度分组时，「前2名产品」不能执行成组合排名。"""
    from tests.test_pipeline import StubLLM

    root = tmp_path / "legacy-rank-group"
    _write_payment_fixture(root, date(2026, 3, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    sql = """
SELECT channel, app_name, sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260330'
GROUP BY channel, app_name
ORDER BY payment_amount DESC
LIMIT 2
"""
    result = pipeline.run(
        "昨天前2名产品的支付金额",
        llm=StubLLM(
            sql=sql,
            intent={
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": ["渠道"],
            },
        ),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert not result.ok
    assert source.execute_calls == 0, "组合分组的前2名不是产品前2名，不能执行"
    assert "app_name" in result.message and "channel" in result.message, result.message


def test_旧入口排名对象带的后组合分组零执行(tmp_path):
    """Pi O5-R 旧入口：排名对象写成「前2名的产品」时，组合分组 SQL 也必须拦下。"""
    from tests.test_pipeline import StubLLM

    root = tmp_path / "legacy-rank-group-de"
    _write_payment_fixture(root, date(2026, 3, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    sql = """
SELECT channel, app_name, sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260330'
GROUP BY channel, app_name
ORDER BY payment_amount DESC
LIMIT 2
"""
    result = pipeline.run(
        "昨天支付金额前2名的产品",
        llm=StubLLM(
            sql=sql,
            intent={
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": ["渠道"],
            },
        ),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert not result.ok
    assert source.execute_calls == 0, "组合分组的前2名不是产品前2名，不能执行"
    assert "app_name" in result.message and "channel" in result.message, result.message


def test_旧入口Top排名对象带的后组合分组零执行(tmp_path):
    """Pi O5-R2 旧入口：排名对象写成「Top 2的产品」时，组合分组 SQL 也必须拦下。"""
    from tests.test_pipeline import StubLLM

    root = tmp_path / "legacy-rank-group-top"
    _write_payment_fixture(root, date(2026, 3, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    sql = """
SELECT channel, app_name, sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260330'
GROUP BY channel, app_name
ORDER BY payment_amount DESC
LIMIT 2
"""
    result = pipeline.run(
        "昨天支付金额Top 2的产品",
        llm=StubLLM(
            sql=sql,
            intent={
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": ["渠道"],
            },
        ),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert not result.ok
    assert source.execute_calls == 0, "组合分组的前2名不是产品前2名，不能执行"
    assert "app_name" in result.message and "channel" in result.message, result.message


def test_旧入口单一排名对象按自身分组执行并取最大两组(tmp_path):
    """相邻正向反例：只按排名对象分组的旧入口 SQL 仍正常执行。"""
    from tests.test_pipeline import StubLLM

    root = tmp_path / "legacy-rank-object"
    frame = _write_payment_fixture(root, date(2026, 3, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    sql = """
SELECT app_name, sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260330'
GROUP BY app_name
ORDER BY payment_amount DESC
LIMIT 2
"""
    result = pipeline.run(
        "昨天前2名产品的支付金额",
        llm=StubLLM(
            sql=sql,
            intent={
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": ["渠道"],
            },
        ),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert result.ok, result.message
    assert source.execute_calls == 1
    expected = (
        frame.loc[frame["pt"] == "20260330"]
        .groupby("app_name")["amount"]
        .sum()
        .nlargest(2)
        .round(6)
        .to_dict()
    )
    assert _rows(result.result.rows) == expected


def test_旧入口平台筛选未兑现时零执行(tmp_path):
    from tests.test_pipeline import StubLLM

    root = tmp_path / "legacy-platform"
    _write_payment_fixture(root, date(2026, 3, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    sql = """
SELECT sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260330'
"""
    result = pipeline.run(
        "昨天只看iOS的支付金额",
        llm=StubLLM(
            sql=sql,
            intent={
                "metric": "payment_amount",
                "entity": None,
                "time": {"expr": "昨天"},
                "dimensions": [],
            },
        ),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 3, 31),
        output_dir=tmp_path,
    )

    assert not result.ok
    assert source.execute_calls == 0, "漏掉用户明确平台筛选的 SQL 不能执行"
    assert "platform" in result.message


@pytest.mark.parametrize("mode", ["knowledge", "ossie", "mcs"])
def test_页面入口追问沿用上一轮分组并查对窗口(march_env, mode):
    """真实 `/api/query` 追问：「那过去2月呢」继承上一轮指标与分组。"""
    answers = _answers_for_windows()
    followup = "那过去2月呢"
    answers[followup] = {
        "is_followup": True,
        "request_type": "data",
        "time": {"expr": "过去2月", "status": "explicit", "fragment": "过去2月"},
    }
    stub = march_env.use_stub(answers)
    first = _sse_result(
        march_env.client.post(
            "/api/query",
            json={"question": "最近一个月各app的收入情况", "query_mode": mode},
        )
    )
    assert first["ok"], first["message"]
    before_execute = march_env.source.execute_calls
    second = _sse_result(
        march_env.client.post(
            "/api/query",
            json={
                "question": followup,
                "query_mode": mode,
                "conversation_id": first["conversation_id"],
            },
        )
    )

    assert second["ok"], second["message"]
    assert "pt >= '20260131'" in second["sql"]
    assert "pt <= '20260330'" in second["sql"]
    assert second["query_conditions"]["dimensions"] == ["产品"], "分组从上一轮继承"
    assert march_env.source.execute_calls - before_execute == 1
    assert stub.entry_calls == 2, "首问与追问各理解一次"
    assert stub.tool_parse_calls == 0, "追问同样复用首步槽位"


def test_历史复跑按新基准日重算相对窗口(march_env):
    """2026-04-02 复跑「最近一个月」：重算为 03-02 ~ 04-01，不重解析、不重规划。"""
    stub = march_env.use_stub(_answers_for_windows())
    question = "最近一个月各app的收入情况"
    first = _sse_result(
        march_env.client.post(
            "/api/query", json={"question": question, "query_mode": "knowledge"}
        )
    )
    assert first["ok"], first["message"]
    conversation_id = first["conversation_id"]
    stored = march_env.client.get(f"/api/conversations/{conversation_id}").json()
    saved = stored["messages"][-1]["query_conditions"]

    march_env.holder["today"] = date(2026, 4, 2)
    before_entry = stub.entry_calls
    before_parse = stub.tool_parse_calls
    before_plan = stub.plan_calls
    before_execute = march_env.source.execute_calls
    replay = _sse_result(
        march_env.client.post(
            "/api/query",
            json={
                "question": "按条件查询",
                "query_mode": "knowledge",
                "conversation_id": conversation_id,
                "conditions": saved,
            },
        )
    )

    assert replay["ok"], replay["message"]
    assert "pt >= '20260302'" in replay["sql"]
    assert "pt <= '20260401'" in replay["sql"]
    assert march_env.source.execute_calls - before_execute == 1
    assert stub.entry_calls == before_entry, "已确认条件不能重新理解"
    assert stub.tool_parse_calls == before_parse, "已确认条件不能重新解析"
    assert stub.plan_calls == before_plan, "已确认条件不能重新规划"
    assert _rows(replay["data"]["rows"]) == _expected(
        march_env.frame, date(2026, 3, 2), date(2026, 4, 1)
    )


def test_绝对区间条件复跑原样执行(march_env):
    """绝对区间不随基准日重算：2026-03-10 ~ 03-20 在 04-02 复跑仍是同一段。"""
    stub = march_env.use_stub({})
    march_env.holder["today"] = date(2026, 4, 2)
    conditions = QueryConditions(
        metric="payment_amount",
        time="2026-03-10到2026-03-20",
        dimensions=["产品"],
        plan={},
    ).model_dump()
    before_entry = stub.entry_calls
    before_execute = march_env.source.execute_calls
    result = _sse_result(
        march_env.client.post(
            "/api/query",
            json={
                "question": "按条件查询",
                "query_mode": "knowledge",
                "conditions": conditions,
            },
        )
    )

    assert result["ok"], result["message"]
    assert "pt >= '20260310'" in result["sql"]
    assert "pt <= '20260320'" in result["sql"]
    assert march_env.source.execute_calls - before_execute == 1
    assert stub.entry_calls == before_entry, "绝对区间复跑同样跳过首步理解"
    assert _rows(result["data"]["rows"]) == _expected(
        march_env.frame, date(2026, 3, 10), date(2026, 3, 20)
    )


def test_旧页面入口仍可用(march_env):
    """`/api/ask` 保持兼容的请求形状；默认改走受限参数编译 → 单次执行。"""
    stub = march_env.use_stub(_answers_for_windows())
    response = march_env.client.post(
        "/api/ask", json={"question": "最近一个月各app的收入情况"}
    )
    assert response.status_code == 200, response.text
    result = _sse_result(response)
    assert result["ok"], result["message"]
    assert "pt >= '20260228'" in result["sql"]
    assert "pt <= '20260330'" in result["sql"]
    assert _rows(result["data"]["rows"]) == _expected(
        march_env.frame, date(2026, 2, 28), date(2026, 3, 30)
    )
    assert stub.plan_calls > 0, "旧入口默认已改走受限参数生成"
    assert stub.sql_calls == 0, "旧入口默认不再由模型写 SQL"


# ---------------------------------------------------------------------------
# CLI 入口：首问与代表性追问
# ---------------------------------------------------------------------------


def _chart_stub(user: str) -> str:
    return json.dumps(
        {
            "title": "t",
            "xAxis": {"type": "category", "data": []},
            "yAxis": {"type": "value"},
            "series": [],
        },
        ensure_ascii=False,
    )


def test_cli入口首问与追问都走首步理解(tmp_path, monkeypatch, capsys):
    root = tmp_path / "fixtures"
    _write_payment_fixture(root, date(2025, 11, 1), date(2026, 4, 5))
    source = CountingFixture(root)
    monkeypatch.setattr(cli, "build_datasource", lambda: source)
    today_holder = {"today": date(2026, 3, 31)}
    monkeypatch.setattr("src.partition.today_in", lambda tz="": today_holder["today"])
    monkeypatch.setattr(parse, "today_in", lambda tz="": today_holder["today"])

    answers = _answers_for_windows()
    followup_question = "那过去2月呢"
    answers[followup_question] = {
        "is_followup": True,
        "request_type": "data",
        "time": {"expr": "过去2月", "status": "explicit", "fragment": "过去2月"},
    }
    stub = EntryStub(answers)
    monkeypatch.setattr(agent, "build_llm", lambda: stub)

    questions = iter(["最近一个月各app的收入情况", followup_question, "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(questions))

    code = cli.main(["--yes"])
    output = capsys.readouterr().out

    assert code == 0
    assert "20260228" in output and "20260330" in output
    assert "20260131" in output and "20260330" in output
    assert "口径：" in output, "命令行也要展示指标口径"
    assert source.execute_calls == 2, "首问与追问各执行一次"
    assert stub.entry_calls == 2, "CLI 两条问句各理解一次"
    assert stub.tool_parse_calls == 0, "首步槽位被复用"
    assert stub.plan_calls == 2, "CLI 默认走受限参数生成（每次一问）"
    assert stub.sql_calls == 0, "CLI 默认不再由模型写 SQL"


# ---------------------------------------------------------------------------
# 知识路由：口径 / 字段 / 字段取数
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question,answer,expected_kind,expected_target",
    [
        ("通话收入怎么算", _knowledge("metric_detail", "call_revenue"), "metric_detail", "call_revenue"),
        (
            "这张表有哪些字段",
            _knowledge("table_fields", "dwd_trade_payment_di"),
            "table_fields",
            "dwd_trade_payment_di",
        ),
        ("有哪些指标可以用", _knowledge("metric_list"), "metric_list", ""),
    ],
)
def test_口径与字段问题走知识工具且零取数(
    question, answer, expected_kind, expected_target
):
    stub = EntryStub({question: answer})
    metric_tool = SpyTool("query_metric")
    knowledge_tool = SpyTool("query_knowledge", message="知识库回答")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert knowledge_tool.calls == [
        {"kind": expected_kind, "target": expected_target}
    ]
    assert not metric_tool.calls
    assert stub.tool_parse_calls == 0


def test_查字段按天的量按取数处理():
    question = "查支付金额字段按天的量"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "", ["天"], status="absent"
            )
        }
    )
    metric_tool = SpyTool("query_metric", raw=SimpleNamespace(data_only=False, card=object()))
    knowledge_tool = SpyTool("query_knowledge")
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        registry=_registry(metric_tool, knowledge_tool),
        today=date(2026, 3, 31),
    )

    assert result.ok, result.message
    assert metric_tool.calls == [{"question": question}]
    assert not knowledge_tool.calls


# ---------------------------------------------------------------------------
# 跨年闰日与空白基准词：真实执行 + 独立聚合
# ---------------------------------------------------------------------------


class PresentationOnlyStub:
    """已确认条件的复跑不允许再让模型解析/写 SQL。"""

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        if "解析器" in system or "SQL 专家" in system:
            raise AssertionError("已确认条件不能交回模型重写")
        if "可视化专家" in system:
            return _chart_stub(user)
        return "解读。"


@pytest.mark.parametrize(
    "expr",
    [
        "2023年12月到2月",
        "2023年12月到2024年2月",
        "2023年12月到2月（含2月）",
        "2023年12月到2月（含2024年2月）",
    ],
)
def test_跨年闰日窗口真实执行并独立对账(expr, tmp_path):
    root = tmp_path / "leap"
    frame = _write_payment_fixture(root, date(2023, 12, 1), date(2024, 3, 2))
    source = CountingFixture(root)
    result = pipeline.run(
        f"{expr}各app的收入",
        conditions=QueryConditions(
            metric="payment_amount", time=expr, dimensions=["产品"], plan={}
        ),
        llm=PresentationOnlyStub(),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2024, 3, 1),
        output_dir=tmp_path,
    )

    assert result.ok, result.message
    assert "pt >= '20231201'" in result.sql
    assert "pt <= '20240229'" in result.sql, "闰日必须在区间里"
    assert source.execute_calls == 1
    expected = _expected(frame, date(2023, 12, 1), date(2024, 2, 29))
    assert _rows(result.result.rows) == expected
    # 2024-02-29 是闰日：它必须真的贡献了金额，而不是只出现在 SQL 端点。
    leap_day = frame[frame["pt"] == "20240229"].groupby("app_name")["amount"].sum()
    assert set(leap_day.index) == set(APPS)
    assert all(float(leap_day[app]) > 0 for app in APPS)


def test_短时间片段真实执行仍查整段区间并独立对账(tmp_path):
    """模型只抄了区间末段「2024年2月」，真实执行必须查到整段（含闰日）。"""
    root = tmp_path / "leap-short"
    frame = _write_payment_fixture(root, date(2023, 12, 1), date(2024, 3, 2))
    source = CountingFixture(root)
    question = "2023年12月到2024年2月各产品的支付流水"
    stub = EntryStub(
        {
            question: _data(
                "payment_amount", "", ["产品"], status="explicit", fragment="2024年2月"
            )
        }
    )
    result = agent.ask(
        question,
        llm=stub,
        kb=KnowledgeBase(),
        datasource=source,
        registry=ToolRegistry([ToolEntry(name="query_metric", tool=QueryMetricTool())]),
        today=date(2024, 3, 1),
        output_dir=tmp_path,
    )

    assert result.ok, result.message
    assert "pt >= '20231201'" in result.raw.sql
    assert "pt <= '20240229'" in result.raw.sql, "片段不能把区间收窄到 2 月"
    assert source.execute_calls == 1
    expected = _expected(frame, date(2023, 12, 1), date(2024, 2, 29))
    assert _rows(result.raw.result.rows) == expected


def test_空白相对基准词在真实执行里查对窗口(tmp_path):
    """`上 一 个 月20日到本 月25日` 与连续写法一样，不能静默丢掉月份基准。"""
    frame = _write_payment_fixture(tmp_path / "sep", date(2026, 8, 1), date(2026, 9, 26))
    source = CountingFixture(tmp_path / "sep")
    result = pipeline.run(
        "按条件查询",
        conditions=QueryConditions(
            metric="payment_amount",
            time="上 一 个 月20日到本 月25日",
            dimensions=["产品"],
            plan={},
        ),
        llm=PresentationOnlyStub(),
        kb=KnowledgeBase(),
        datasource=source,
        today=date(2026, 9, 26),
        output_dir=tmp_path,
    )

    assert result.ok, result.message
    assert "pt >= '20260820'" in result.sql
    assert "pt <= '20260925'" in result.sql
    expected = _expected(frame, date(2026, 8, 20), date(2026, 9, 25))
    assert _rows(result.result.rows) == expected


def test_标点拆开基准词在页面入口拒绝且不执行SQL(march_env):
    question = "上个月20日到本，月25日各app的收入情况"
    march_env.use_stub(
        {
            question: _data(
                "payment_amount",
                "本，月25日",
                ["产品"],
                status="explicit",
                fragment="本，月25日",
            )
        }
    )
    before = march_env.source.execute_calls
    response = march_env.client.post(
        "/api/query", json={"question": question, "query_mode": "knowledge"}
    )
    result = _sse_result(response)

    assert not result["ok"]
    assert "没有读成完整的时间基准" in result["message"] or "标点拆开" in result["message"]
    assert march_env.source.execute_calls == before, "拒绝路径不能执行 SQL"


@pytest.mark.parametrize("phrase", ["2026年", "近半年", "前两周", "近俩月"])
def test_页面入口时间写法标成absent时澄清且不执行SQL(march_env, phrase):
    """真实 `/api/query` 入口：原话有服务端可解析的时间，不能静默只查昨天。"""
    question = f"{phrase}各app的收入情况"
    march_env.use_stub(
        {
            question: {
                "request_type": "data",
                "metric": "payment_amount",
                "dimensions": ["产品"],
                "time": {"status": "absent"},
            }
        }
    )
    before = march_env.source.execute_calls
    response = march_env.client.post(
        "/api/query", json={"question": question, "query_mode": "knowledge"}
    )
    result = _sse_result(response)

    assert not result["ok"]
    assert "时间" in result["message"]
    assert march_env.source.execute_calls == before, "拒绝路径不能执行 SQL"


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("国庆各app的收入情况", "国庆"),
        ("上周和近7天各app的收入情况", "多个时间窗口"),
    ],
)
def test_页面入口未知时间词与多窗口澄清且只有一个终局(march_env, question, expected):
    """T1/T2 的真实页面入口：恰好一个终局、零取数 SQL、澄清文案可操作。"""
    march_env.use_stub(
        {
            question: {
                "request_type": "data",
                "metric": "payment_amount",
                "dimensions": ["产品"],
                "time": {"status": "absent"},
            }
        }
    )
    before = march_env.source.execute_calls
    response = march_env.client.post(
        "/api/query", json={"question": question, "query_mode": "knowledge"}
    )
    assert response.status_code == 200, response.text
    results = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("type") == "result"
    ]

    assert len(results) == 1, "澄清路径只能有一个终局"
    result = results[0]
    assert not result["ok"]
    assert expected in result["message"]
    assert not result.get("sql"), f"澄清路径不能带 SQL：{result.get('sql')!r}"
    assert march_env.source.execute_calls == before, "澄清路径不能执行取数 SQL"
