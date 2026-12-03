"""快路径：像"要一个数"的问题直连取数工具，不走 agent 循环。

## 为什么要快路径

一次普通取数原本要 6 次 LLM 调用（实测），其中**两次不产出任何数字**：

    路由轮   只为在两个工具里挑一个 —— 而 `_looks_like_data_question` 已经判定了
    收尾轮   模型写的那句"已完成"会被直接丢掉（交付一律用工具原文）

占绝大多数的"要一个数"当场就能定下来该调取数工具，所以直接调它。省掉的是
两个完整的模型往返——按本机实测（DeepSeek，一次约 1.9 秒）就是约 4 秒的等待。

## 为什么判定必须保守

**拿不准一律走循环**。走循环的代价是多两次调用；把"这张表有哪些字段"塞进
取数工具、用户拿到一句"未录入指标"，代价大得多。所以只有三种情况走循环：
像问结构、像问归因、上一轮是归因。

## 快路径也会让路

工具回的是**材料**（`data_only`）时说明这一轮其实是归因——报告要模型读完数据
自己写，那只有循环能做。这种情况直接交给循环重跑，而不是把带模板占位符的
材料当答案交出去（飞书那条通道踩过这个坑）。
"""

from __future__ import annotations

import pytest

from src import agent
from src.conversation import Conversation, Turn
from src.harness.base import ToolResult
from src.harness.registry import ToolEntry, ToolRegistry
from src.llm import LLMReply, ToolCall
from src.models import Intent


class _SpyTool:
    """记录被调了几次、收到什么参数；可以假装自己回的是"材料"。"""

    def __init__(self, name: str = "query_metric", *, data_only: bool = False, ok: bool = True):
        self.name = name
        self.calls: list[dict] = []
        self._data_only = data_only
        self._ok = ok

    def spec(self):
        return {"name": self.name, "description": "桩工具", "parameters": {"type": "object"}}

    def run(self, args, ctx):
        self.calls.append(args)
        raw = None
        if self._data_only:
            # `attribution` 也要有：循环判断"这一轮是不是归因"用的是它
            # （`data_only` 只在**成功**的切片上为真，失败的切片同样是归因轮的一部分）。
            # 真实的 `PipelineResult` 两个字段都有。
            raw = type("_Raw", (), {"data_only": True, "attribution": True})()
        return ToolResult(
            ok=self._ok,
            message="查到了：42" if self._ok else "查不到",
            raw=raw,
            is_final=self._ok and not self._data_only,
        )


class _CountingLLM:
    """数一数到底问了几次模型——快路径的全部意义就是这个计数。

    首步理解要问一次 `complete`（JSON），这里按问句回一个最小可用的理解结果；
    它**不算路由往返**——`tool_rounds` 数的仍是带工具的循环调用。
    """

    def __init__(self, script=None):
        self.script = list(script or [LLMReply(text="已完成")])
        self.tool_rounds = 0
        self.plain_calls = 0

    def complete(self, system, user, *, model, max_tokens=2000):
        self.plain_calls += 1
        if "解析器" not in system:
            return "解读"
        import json

        # 只按**用户这一句**分流；user 里还有日期提示、指标别名和 contract 文案
        # （contract 自己就含「字段」两个字，拿整段判会把取数误判成查口径）。
        if "【用户这一句】" in user:
            question = user.split("【用户这一句】", 1)[1]
        else:
            question = user.split("\n\n", 1)[-1]
        question = question.split("【已录入的指标】", 1)[0]
        if "为什么" in question or "怎么回事" in question:
            return json.dumps(
                {"request_type": "attribution", "metric": "call_orders", "attribution": True},
                ensure_ascii=False,
            )
        if any(word in question for word in ("有哪些字段", "字段", "有哪些指标", "口径", "表结构")):
            return json.dumps(
                {"request_type": "knowledge", "knowledge": {"kind": "metric_list"}},
                ensure_ascii=False,
            )
        return json.dumps(
            {"request_type": "data", "metric": "call_revenue"}, ensure_ascii=False
        )

    def complete_with_tools(self, system, messages, tools, *, model, max_tokens=2000, tool_choice="auto"):
        self.tool_rounds += 1
        return self.script.pop(0) if self.script else LLMReply(text="（脚本空了）")


def _registry(tool: _SpyTool) -> ToolRegistry:
    return ToolRegistry([ToolEntry(name=tool.name, tool=tool)])


def _ask(question: str, tool: _SpyTool, llm: _CountingLLM, conversation=None, **kw):
    return agent.ask(
        question,
        llm=llm,
        kb=None,
        registry=_registry(tool),
        conversation=conversation,
        **kw,
    )


# ── 判定：谁走循环、谁直连 ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "question",
    [
        "昨天各产品的通话收入",
        "近 7 天的支付金额",
        "2026-09-25 的通话订单数",
        "各渠道投放花费",
    ],
)
def test_要一个数的走快路径(question: str):
    assert agent._needs_loop(question, None) is False


@pytest.mark.parametrize(
    "question",
    [
        "这张表有哪些字段",
        "有哪些指标可以用",
        "通话收入的口径是怎么算的",
        "sitin 数据什么时候产出",
        "你好",
    ],
)
def test_问结构或闲聊的走循环(question: str):
    assert agent._needs_loop(question, None) is True


@pytest.mark.parametrize("question", ["9月为什么跌", "通话收入下跌是什么原因", "分析下怎么回事"])
def test_问归因的走循环(question: str):
    """归因的报告要模型在循环末尾写，工具那一路只会回数据。"""
    assert agent._needs_loop(question, None) is True


def test_上一轮是归因时追问也走循环():
    """「那9月12到9月20呢」一个归因词都没有，但追问会继承归因意图。

    直连的话工具会回一份"给模型看的材料"，而快路径上没有人读它——
    用户会拿到带模板占位符的原文。
    """
    conversation = Conversation()
    conversation.add(
        Turn(
            question="9月为什么跌",
            intent=Intent(metric="call_orders", attribution=True),
            metric="call_orders",
            ok=True,
        )
    )
    assert agent._needs_loop("那9月12到9月20呢", conversation) is True


def test_有上一轮时省略式追问走快路径():
    """「那只看waffle_android呢」单独看没有指标/时间，是接上一轮的省略式追问。

    交给循环的话，循环的 messages 里没有上一轮上下文，模型只能反问用户
    （实测同一类问法两次结果不同：一次调了工具、一次回了「请先确认上下文」）。
    有上一轮时直连取数工具，槽位合并交给 `parse_followup`。
    """
    conversation = Conversation()
    conversation.add(
        Turn(
            question="昨天各产品的通话收入",
            intent=Intent(
                metric="call_revenue", time={"expr": "昨天"}, dimensions=["产品"]
            ),
            metric="call_revenue",
            ok=True,
        )
    )
    assert agent._needs_loop("那只看waffle_android呢", conversation) is False
    assert agent._needs_loop("换成支付金额呢", conversation) is False


def test_没有上一轮时省略式追问仍走循环():
    """没有可继承的槽位，直连只会得到「没听出你要查哪个指标」——
    交给循环，模型有机会反问或闲聊。"""
    assert agent._needs_loop("那只看waffle_android呢", None) is True


def test_按什么拆这类元问题仍走循环():
    """「按什么拆」问的是维度清单，不是要数字——循环才能挑 query_knowledge。

    省略式追问的判据不能宽到把这类问题也带进快路径。
    """
    conversation = Conversation()
    conversation.add(
        Turn(
            question="昨天各产品的通话收入",
            intent=Intent(metric="call_revenue", time={"expr": "昨天"}),
            metric="call_revenue",
            ok=True,
        )
    )
    assert agent._needs_loop("按什么拆", conversation) is True


# ── 行为：真的少问了模型 ──────────────────────────────────────────────


def test_数据类问题不再问模型路由(monkeypatch):
    """快路径的核心断言：**一次 `complete_with_tools` 都不该发生**。

    省掉的就是"路由"和"收尾"这两次往返——它们都不产出任何数字。
    """
    tool = _SpyTool()
    llm = _CountingLLM()
    result = _ask("昨天各产品的通话收入", tool, llm)

    assert result.ok
    assert result.message == "查到了：42"
    assert tool.calls == [{"question": "昨天各产品的通话收入"}], "问题要原样传进去"
    assert llm.tool_rounds == 0, "快路径不该问模型路由"
    assert result.metrics["termination_reason"] == "final_answer"


def test_快路径失败要单独标出来(monkeypatch):
    """直连没有"带错误回灌重试"那一环，治理大盘上要能一眼看出区别。"""
    tool = _SpyTool(ok=False)
    result = _ask("昨天各产品的通话收入", tool, _CountingLLM())

    assert not result.ok
    assert result.metrics["termination_reason"] == "tool_failed"


def test_问结构的仍然走循环(monkeypatch):
    tool = _SpyTool("query_metric")
    llm = _CountingLLM([LLMReply(tool_calls=[ToolCall(id="c1", name="query_metric", arguments={})])])
    _ask("这张表有哪些字段", tool, llm)

    assert llm.tool_rounds >= 1, "结构问题必须让模型来分流"


def test_关掉快路径就回到老行为(monkeypatch):
    from src.config import get_settings

    monkeypatch.setattr(get_settings(), "fast_path", False)
    tool = _SpyTool()
    llm = _CountingLLM([LLMReply(tool_calls=[ToolCall(id="c1", name="query_metric", arguments={})])])
    _ask("昨天各产品的通话收入", tool, llm)

    assert llm.tool_rounds >= 1, "关掉之后每一问都要先问一次模型"


# ── 让路：工具说它进的是归因分支 ──────────────────────────────────────


def test_工具回材料时快路径交给循环(monkeypatch):
    """`data_only` = "这条产物是给模型的数据，不是回答"。

    快路径上没有人读它、也没有人写报告，所以必须让路给循环重跑——
    否则用户拿到的是一份带 `[根据用户问题填写标题]` 的材料（飞书那条通道踩过）。
    """
    tool = _SpyTool(data_only=True)
    llm = _CountingLLM(
        [
            LLMReply(tool_calls=[ToolCall(id="c1", name="query_metric", arguments={})]),
            LLMReply(
                text=(
                    "## 📊 报告正文\n"
                    "### 一、数据概览\n| 指标 | 数值 |\n|---|---|\n| 订单 | 103 |\n"
                    "### 二、趋势分析\n平稳。\n"
                    "### 三、维度拆解\n按产品看 haven 最高。\n"
                    "### 四、洞察发现\n- 无异常。\n"
                    "### 五、建议措施\n- 继续观察。\n"
                )
            ),
        ]
    )
    result = _ask("2026-09-25 的通话订单数", tool, llm)

    assert llm.tool_rounds >= 1, "发现是归因就必须交给循环"
    assert result.message.startswith("## 📊 报告正文"), "报告由模型写，不该把材料当答案"


def test_注册表里没有取数工具时不静默空转():
    """工具在装配点被改名/删掉时，快路径要退给循环，而不是什么都不做。

    退给循环之后，循环发现"要数据的问题却没调工具"，会**如实说不给数字**——
    这里断的就是那条：既不空转，也不编一个数。
    """
    other = _SpyTool("query_knowledge")
    llm = _CountingLLM([LLMReply(text="你好")])
    result = agent.ask(
        "昨天各产品的通话收入", llm=llm, registry=_registry(other), kb=None
    )
    assert llm.tool_rounds >= 1, "快路径找不到取数工具时必须交给循环"
    assert not result.ok
    assert "没有数字" in result.message


# ── 判错时的让路：宁可慢，也不猜 ────────────────────────────────────────
#
# 使用者的优先级：**准确 > 快**。所以快路径的判据一律偏保守——凡是"可能判错"的
# 形状都交给循环，多花两次调用，换"不会答非所问"。


@pytest.mark.parametrize(
    "question",
    [
        "sitin 有哪些指标",
        "这个字段是什么意思",
        "通话收入的口径是怎么定义的",
        "帮我说明一下这张表",
        "数据字典在哪",
    ],
)
def test_可能指向元信息的问题一律走循环(question: str):
    """把"这张表有哪些字段"直连给取数工具，用户拿到的是"「字段」还没录入知识库"。

    答非所问，而且界面上看不出是系统判错了——所以连「字段」「说明」「定义」这种
    只是**可能**指向元信息的词也一并走循环。
    """
    assert agent._needs_loop(question, None) is True


def test_没能定位到指标卡片时快路径交给循环(monkeypatch):
    """失败**且连卡片都没认出来** = 这一问多半不是"要某个指标的数值"。

    典型：用户问的其实是一个没录入的指标，或者压根在问别的东西。交给循环之后
    模型可以改挑 `query_knowledge`（这里就是这么演的）。
    **这才是让路的意义**：快路径硬着头皮把失败话术交出去，用户就少了一次被正确
    分诊的机会——而那恰恰是最容易答非所问的一类问题。
    """

    class _NoCardTool(_SpyTool):
        def run(self, args, ctx):
            self.calls.append(args)
            raw = type("_Raw", (), {"data_only": False, "card": None})()
            return ToolResult(ok=False, message="「字段」还没有录入知识库", raw=raw)

    metric_tool = _NoCardTool()
    knowledge_tool = _SpyTool("query_knowledge")
    registry = ToolRegistry(
        [
            ToolEntry(name=metric_tool.name, tool=metric_tool),
            ToolEntry(name=knowledge_tool.name, tool=knowledge_tool),
        ]
    )
    llm = _CountingLLM(
        [
            LLMReply(
                tool_calls=[ToolCall(id="c1", name="query_knowledge", arguments={"kind": "tables"})]
            )
        ]
    )
    agent.ask("昨天各产品的通话收入", llm=llm, kb=None, registry=registry)

    assert llm.tool_rounds >= 1, "没认出指标时必须交给循环重新分流"
    assert knowledge_tool.calls, "让路之后模型应该能改挑知识库工具"


def test_运营性失败不交给循环(monkeypatch):
    """卡片认出来了，只是分区没产出 / 执行报错——循环重跑同一份参数只会拿到同一个结果。

    这类失败工具自己给的话已经够准确了，多余的重跑是白花钱。
    """

    class _NoPartitionTool(_SpyTool):
        def run(self, args, ctx):
            self.calls.append(args)
            raw = type("_Raw", (), {"data_only": False, "card": object()})()
            return ToolResult(ok=False, message="分区还没有数据，这不是 0，是查不到", raw=raw)

    tool = _NoPartitionTool()
    llm = _CountingLLM()
    result = _ask("昨天各产品的通话收入", tool, llm)

    assert llm.tool_rounds == 0, "运营性失败不该再走一遍循环"
    assert result.metrics["termination_reason"] == "tool_failed"
    assert "不是 0" in result.message


# ── 判错时的让路：宁可慢，也不猜 ────────────────────────────────────────
#
# 使用者的优先级：**准确 > 快**。所以快路径的判据一律偏保守——凡是"可能判错"的
# 形状都交给循环，多花两次调用，换"不会答非所问"。




def test_快路径也要设墙钟截止时刻(monkeypatch):
    """快路径不跑循环，而 `ctx.deadline` 只有 `loop.run` 会设——不补这一下，
    绝大多数取数请求走的这条路上，四层预算里最要紧的那层等于没有：

    - `datasource.execute` 拿不到剩余预算 → 直接按 `odps_query_timeout_seconds`
      （默认 900 秒）当 MC 侧超时，一个挂住的查询最长占住工作线程 15 分钟并按扫描量计费；
    - `budget.exceeded()` 一次都不会被检查。

    这里用桩工具把 `ctx.deadline` 记下来钉住接线（光在 `ask` 里写一行不够，
    得真的传到工具手上）。
    """
    seen: dict = {}

    class _DeadlineSpy(_SpyTool):
        def run(self, args, ctx):
            seen["deadline"] = ctx.deadline
            seen["max_seconds"] = None
            return super().run(args, ctx)

    tool = _DeadlineSpy()
    registry = ToolRegistry([ToolEntry(name="query_metric", tool=tool)])
    llm = _CountingLLM([LLMReply(text="好了")])

    from src.harness.budget import Budget

    budget = Budget(max_seconds=300, max_steps=8, max_tool_calls_per_tool=4)
    agent.ask(
        "昨天各产品的通话收入",
        llm=llm,
        registry=registry,
        budget=budget,
    )

    assert tool.calls, "没走快路径"
    assert seen["deadline"] > 0, "快路径没设截止时刻，执行层会退回 900 秒超时"
    # 与 `Budget.exceeded()` 同源：`started_at + max_seconds`
    assert abs(seen["deadline"] - (budget.started_at + budget.max_seconds)) < 1
