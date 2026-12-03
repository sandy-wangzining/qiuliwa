"""harness：预算、终止原因、错误分桶、工具选择。

这些是"给公司用、要健壮"的具体内容——没有它们，线上出问题时你只知道"没给出结果"，
不知道是预算耗尽、模型没按格式调工具、还是工具本身报错。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.harness import loop
from src.harness.base import ToolContext, ToolResult
from src.harness.budget import Budget, count_tokens_approx
from src.harness.metrics import (
    ALL_TERMINATION_REASONS,
    ERR_TOOL_CAP,
    TR_CLIENT_CANCELLED,
    TR_FINAL_ANSWER,
    TR_PROVIDER_NO_STOP_EVENT,
    TR_REPEAT_DETECTED,
    TR_STEP_BUDGET_REACHED,
    TR_TIME_BUDGET_REACHED,
    TR_TOKEN_BUDGET_REACHED,
    TR_TOOL_CAP_REACHED,
    TR_TOOL_EXECUTION_DISABLED,
    TR_TOOL_FAILED,
    TR_TOOL_NOT_CALLED,
    TR_TOOL_PARSE_ERROR,
    TR_UNKNOWN,
    record_tool_error,
    seal,
)
from src.harness.registry import ToolEntry, ToolRegistry
from src.llm import LLMReply, ToolCall


class StubLLM:
    """按脚本返回。脚本里放 LLMReply，逐次弹出。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.tool_choices = []   # 每次调用带过来的 tool_choice，用来断言强制策略
        self.tool_sets = []      # 每次调用带过来的工具集，用来断言"归因时收窄"

    def complete_with_tools(self, system, messages, tools, *, model, max_tokens=2000,
                            tool_choice="auto"):
        self.calls.append(messages)
        self.tool_choices.append(tool_choice)
        self.tool_sets.append(tools)
        if not self.script:
            return LLMReply(text="（脚本空了）")
        return self.script.pop(0)

    def complete(self, *a, **k):
        return ""


class SpyTool:
    """记录被调了几次、收到什么参数。"""

    def __init__(self, name: str = "spy", result: ToolResult | None = None, raises: bool = False):
        self.name = name
        self._result = result or ToolResult(ok=True, message="工具的完整回答", is_final=True)
        self._raises = raises
        self.calls: list[dict] = []

    def spec(self):
        return {"name": self.name, "description": "测试工具", "parameters": {"type": "object"}}

    def run(self, args, ctx):
        self.calls.append(args)
        if self._raises:
            raise RuntimeError("工具炸了")
        return self._result


def _registry(*tools: SpyTool) -> ToolRegistry:
    return ToolRegistry([ToolEntry(name=t.name, tool=t) for t in tools])


def _call(name: str, **args) -> LLMReply:
    return LLMReply(tool_calls=[ToolCall(id=f"c-{name}", name=name, arguments=args)])


# ---------------------------------------------------------------- registry


def test_registry_rejects_duplicate_names():
    tool = SpyTool("dup")
    with pytest.raises(ValueError, match="工具名重复"):
        ToolRegistry([ToolEntry(name="dup", tool=tool), ToolEntry(name="dup", tool=tool)])


def test_registry_builds_provider_neutral_specs():
    specs = _registry(SpyTool("a"), SpyTool("b")).build_specs()
    assert [s["name"] for s in specs] == ["a", "b"]
    assert all("parameters" in s for s in specs)


def test_registry_can_limit_enabled_tools():
    reg = _registry(SpyTool("a"), SpyTool("b"))
    assert [s["name"] for s in reg.build_specs(enabled={"b"})] == ["b"]


# ---------------------------------------------------------------- budget


def test_budget_triggers_on_steps():
    budget = Budget(max_steps=2)
    budget.count_step()
    assert budget.exceeded() == ""
    budget.count_step()
    assert budget.exceeded() == TR_STEP_BUDGET_REACHED


def test_budget_triggers_per_tool():
    budget = Budget(max_tool_calls_per_tool=2)
    budget.count_tool_call("x")
    assert budget.tool_exceeded("x") == ""
    budget.count_tool_call("x")
    assert budget.tool_exceeded("x") == TR_TOOL_CAP_REACHED
    assert budget.tool_exceeded("y") == "", "上限是按工具算的，不能互相影响"


def test_budget_triggers_on_tokens():
    budget = Budget(max_dialogue_tokens=10)
    budget.count_tokens(count_tokens_approx("很长的一句话" * 10))
    assert budget.exceeded() == "token_budget_reached"
    assert budget.exceeded() in ALL_TERMINATION_REASONS, "预算原因必须是声明过的终止原因"


# ---------------------------------------------------------------- metrics


#: 每个终止原因**在代码里的产生点**，以及那里必须出现的那句话。
#: 手工维护是有意的：要拦的是"往枚举里加了个值、却没有任何代码会产生它"——
#: README 与 `metrics.py` 都宣称"每一个都有代码真的会产生它"，
#: 枚举里挂一个永远不出现的值，排障时只会把人引到错的方向。
#: 下面那条断言既要求**这张表覆盖枚举**（加了没登记 → 红），
#: 也要求**每句话真的在源码里**（产生点被删掉 → 红）。
_PRODUCED_AT = {
    TR_FINAL_ANSWER: ("harness/loop.py", "termination = TR_FINAL_ANSWER"),
    TR_STEP_BUDGET_REACHED: ("harness/budget.py", "return TR_STEP_BUDGET_REACHED"),
    TR_TIME_BUDGET_REACHED: ("harness/budget.py", "return TR_TIME_BUDGET_REACHED"),
    TR_TOKEN_BUDGET_REACHED: ("harness/budget.py", "return TR_TOKEN_BUDGET_REACHED"),
    TR_TOOL_PARSE_ERROR: ("harness/loop.py", "termination = TR_TOOL_PARSE_ERROR"),
    TR_CLIENT_CANCELLED: ("harness/loop.py", "termination = TR_CLIENT_CANCELLED"),
    TR_PROVIDER_NO_STOP_EVENT: ("harness/loop.py", "termination = TR_PROVIDER_NO_STOP_EVENT"),
    TR_TOOL_EXECUTION_DISABLED: ("harness/loop.py", "TR_TOOL_EXECUTION_DISABLED)"),
    TR_TOOL_NOT_CALLED: ("harness/loop.py", "termination = TR_TOOL_NOT_CALLED"),
    TR_REPEAT_DETECTED: ("harness/loop.py", "termination = TR_REPEAT_DETECTED"),
    TR_TOOL_FAILED: ("agent.py", "else TR_TOOL_FAILED"),
    TR_UNKNOWN: ("harness/metrics.py", "reason = TR_UNKNOWN"),
}


def test_每个终止原因都有代码真的会产生它():
    """枚举与实际产生点必须一一对应（README 里那句话的守卫）。

    `tool_cap_reached` **故意不在枚举语义里**：它挡下的只是那一次调用，这一轮还会
    继续（模型可以换个工具、或拿已有数据作答），所以它进的是错误分桶
    （`ERR_TOOL_CAP`）。这条断言同时反向钉住这一点——别哪天顺手把它写成终止原因。
    """
    root = Path(__file__).resolve().parent.parent
    assert set(_PRODUCED_AT) == set(ALL_TERMINATION_REASONS), (
        "枚举里的终止原因和「有没有代码会产生它」这张表对不上："
        f"枚举多出来 {set(ALL_TERMINATION_REASONS) - set(_PRODUCED_AT)}，"
        f"表里多出来 {set(_PRODUCED_AT) - set(ALL_TERMINATION_REASONS)}"
    )
    for reason, (relative, needle) in _PRODUCED_AT.items():
        source = (root / "src" / relative).read_text("utf-8")
        assert needle in source, f"{reason} 的产生点没了：{relative} 里找不到 `{needle}`"

    loop_source = (root / "src" / "harness" / "loop.py").read_text("utf-8")
    assert "termination = TR_TOOL_CAP_REACHED" not in loop_source, (
        "工具额度是错误分桶、不是终止原因——这一轮还会继续"
    )
    assert "record_tool_error(ctx.metrics, ERR_TOOL_CAP" in loop_source


def test_seal_rejects_unknown_reason():
    """写一个枚举外的原因会让治理大盘对不上，所以要硬校验。"""
    metrics = seal({}, "我自己编的原因")
    assert metrics["termination_reason"] == TR_UNKNOWN
    assert metrics["termination_reason"] in ALL_TERMINATION_REASONS


def test_error_bucketing_records_both_dimensions():
    metrics: dict = {}
    record_tool_error(metrics, "timeout", "query_metric")
    record_tool_error(metrics, "timeout", "query_metric")
    record_tool_error(metrics, "invalid_call", "query_knowledge")
    assert metrics["tool_error_counts"] == {"timeout": 2, "invalid_call": 1}
    assert metrics["tool_error_type_tool_counts"] == {
        "timeout@query_metric": 2,
        "invalid_call@query_knowledge": 1,
    }


# ---------------------------------------------------------------- loop


def test_loop_returns_tool_output_not_model_paraphrase():
    """最要紧的一条：最终回答是工具原文。

    模型看到 37424.34 转述成"约 3.7 万"是常见行为，而取数系统里每个数字都要能对账。
    """
    tool = SpyTool("q", ToolResult(ok=True, message="精确值 37424.34", is_final=True))
    llm = StubLLM([_call("q"), LLMReply(text="简单来说大概是三万七")])
    result = loop.run("问点什么", registry=_registry(tool), ctx=ToolContext(), llm=llm, model="stub")
    assert result.message == "精确值 37424.34"
    assert result.metrics["termination_reason"] == TR_FINAL_ANSWER
    assert tool.calls == [{}]


def test_loop_passes_arguments_through():
    tool = SpyTool("q")
    llm = StubLLM([_call("q", question="昨天的花费"), LLMReply(text="好")])
    loop.run("问点什么", registry=_registry(tool), ctx=ToolContext(), llm=llm, model="stub")
    assert tool.calls == [{"question": "昨天的花费"}]


def test_loop_reports_unknown_tool_back_to_model():
    """模型编了一个不存在的工具，要告诉它而不是崩掉。"""
    llm = StubLLM([_call("不存在"), LLMReply(text="那我换个说法")])
    result = loop.run("问点什么", registry=_registry(SpyTool("q")), ctx=ToolContext(), llm=llm, model="stub")
    assert result.metrics["tool_error_type_tool_counts"] == {"unknown_tool@不存在": 1}
    tool_messages = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    assert "没有名为 不存在 的工具" in tool_messages[0]["content"]


def test_loop_survives_tool_exception():
    """工具抛异常要变成一条工具结果，不能让整轮崩掉。

    最终回答用工具的原话（"工具执行出错：工具炸了"）而不是模型的转述——
    工具的错误信息里带着真实错因，模型的复述会把它变成一句模糊的道歉。
    """
    tool = SpyTool("q", raises=True)
    llm = StubLLM([_call("q"), LLMReply(text="工具好像出问题了")])
    result = loop.run("问点什么", registry=_registry(tool), ctx=ToolContext(), llm=llm, model="stub")
    assert not result.ok, "工具失败就是失败，别把失败说成成功"
    assert result.metrics["tool_error_type_tool_counts"] == {"tool_failed@q": 1}
    assert "工具执行出错" in result.message
    assert "工具炸了" in result.message, "真实错因要保留，不能被模型转述掉"


def test_模型调用错误原文不进进度也不进终局():
    """R4：供应商错误里的 endpoint / token 不能进 SSE 进度和最终答复。"""

    class LeakyLLM:
        def complete_with_tools(self, *args, **kwargs):
            raise RuntimeError(
                "Connection error endpoint=http://service.internal token=secret123"
            )

        def complete(self, *args, **kwargs):
            return ""

    steps: list[str] = []
    ctx = ToolContext(emit=lambda step, message: steps.append(message))
    result = loop.run(
        "昨天通话收入",
        registry=_registry(SpyTool("q")),
        ctx=ctx,
        llm=LeakyLLM(),
        model="stub",
    )

    joined = result.message + "\n" + "\n".join(steps)
    assert not result.ok
    assert "service.internal" not in joined, "进度或终局泄露了内网 endpoint"
    assert "secret123" not in joined, "进度或终局泄露了凭证"
    assert result.metrics["termination_reason"] == TR_PROVIDER_NO_STOP_EVENT


def test_loop_prefers_tool_message_over_model_paraphrase_when_not_final():
    """工具没成终局（失败/被取消）时也要用它的原话。

    之前这里会走模型的复述：`--dry-run` 时工具明明返回了「已取消执行」并带着
    生成的 SQL，模型却转述成「抱歉，这次查询被取消了，需要我重新查吗？」，
    SQL 就丢了。
    """
    tool = SpyTool(
        "q",
        ToolResult(ok=False, message="已取消执行。", raw={"sql": "select 1"}, is_final=False),
    )
    llm = StubLLM([_call("q"), LLMReply(text="抱歉，这次查询被取消了，需要我重新查吗？")])
    result = loop.run("问点什么", registry=_registry(tool), ctx=ToolContext(), llm=llm, model="stub")
    assert result.message == "已取消执行。"
    assert result.raw == {"sql": "select 1"}, "非终局工具的 raw 也要回传，调用方要用它渲染"


def test_loop_stops_at_step_budget():
    tool = SpyTool("q", ToolResult(ok=False, message="没查到"))
    llm = StubLLM([_call("q")] * 20)
    result = loop.run(
        "问点什么",
        registry=_registry(tool),
        ctx=ToolContext(),
        llm=llm,
        model="stub",
        budget=Budget(max_steps=3),
    )
    assert result.metrics["termination_reason"] == TR_STEP_BUDGET_REACHED
    assert result.rounds == 3


def test_loop_enforces_per_tool_cap():
    tool = SpyTool("q", ToolResult(ok=False, message="没查到"))
    # **每次参数都不一样**：循环里有"原地打转"检测（同一工具 + 同一参数不重复执行），
    # 拿 20 条一模一样的调用去测"单工具次数上限"，测到的会是打转检测。
    # 这条要问的是"额度到了还执不执行"，所以让参数区分开。
    llm = StubLLM([_call("q", n=i) for i in range(20)])
    result = loop.run(
        "问点什么",
        registry=_registry(tool),
        ctx=ToolContext(),
        llm=llm,
        model="stub",
        budget=Budget(max_steps=10, max_tool_calls_per_tool=2),
    )
    assert len(tool.calls) == 2, "超过上限后不该再执行工具"
    # 记的是**错误分桶**（`tool_cap@q`），不是终止原因——被挡下的那次调用不影响
    # 这一轮怎么结束，两个命名空间不能混（见 `metrics.TR_TOOL_CAP_REACHED` 的说明）。
    assert f"{ERR_TOOL_CAP}@q" in result.metrics.get("tool_error_type_tool_counts", {})
    assert result.metrics["termination_reason"] not in (TR_TOOL_CAP_REACHED,)
    assert result.metrics["termination_reason"] in ALL_TERMINATION_REASONS


class _DataOnlyResult:
    """冒充 PipelineResult：带 `data_only=True`，循环会据此把这一轮翻成归因轮。"""

    data_only = True
    attribution = True


def test_同一个工具同一份参数不会重复执行():
    """**原地打转**是"资源不够"之外的另一种失败：拿同一份参数刷额度。

    每刷一次都真扫一遍分区（真金白银），而系统以前只会回一句"该工具次数到上限"，
    完全没识别出这是打转。归因轮把额度抬到 12，窗口更大。
    """
    tool = SpyTool("q", ToolResult(ok=True, message="数据", raw=_DataOnlyResult()))
    llm = StubLLM([_call("q", question="各产品")] * 8)
    result = loop.run(
        "9月为什么跌",
        registry=_registry(tool),
        ctx=ToolContext(),
        llm=llm,
        model="stub",
        budget=Budget(max_steps=20, attribution_tool_calls=12),
    )
    assert len(tool.calls) == 1, "同一份参数只该真跑一次，其余命中打转检测"
    assert result.metrics["termination_reason"] == TR_REPEAT_DETECTED


def test_参数不同的连续调用不算打转():
    """换维度、换区间都是在推进，不能误伤——那正是归因要靠的探索方式。"""
    tool = SpyTool("q", ToolResult(ok=True, message="数据"))
    llm = StubLLM([_call("q", n=index) for index in range(5)] + [LLMReply(text="结论")])
    result = loop.run(
        "问点什么",
        registry=_registry(tool),
        ctx=ToolContext(),
        llm=llm,
        model="stub",
        budget=Budget(max_steps=10, max_tool_calls_per_tool=99),
    )
    assert len(tool.calls) == 5
    assert result.metrics["termination_reason"] == TR_FINAL_ANSWER


def test_追问继承来的归因轮也要放宽步数上限():
    """**步数才是真天花板**（每调一次工具占一步，`exceeded()` 在计数之后判）。

    追问会把归因意图继承过来（「那9月12到9月20呢」一个归因词都没有，但意图是归因），
    进门时按**问句**判的"这一轮是归因"是 False、放宽没生效。若中途只抬高工具次数上限
    而不放宽步数，`max_steps` 仍是 8，天花板还是 7 片——额度写着 12 却永远用不到，
    模型会在"还有维度没查"的地方被拉去收尾，报告少一节。
    """
    tool = SpyTool("q", ToolResult(ok=True, message="数据", raw=_DataOnlyResult()))
    llm = StubLLM([_call("q", n=index) for index in range(14)])
    loop.run(
        "那9月12到9月20呢",
        registry=_registry(tool),
        ctx=ToolContext(),
        llm=llm,
        model="stub",
        budget=Budget(max_steps=8, attribution_tool_calls=12, max_seconds=300),
    )
    assert len(tool.calls) > 8, "继承归因意图的追问同样要放宽步数"


def test_loop_with_no_tools_reports_clearly():
    result = loop.run("问点什么", registry=ToolRegistry(), ctx=ToolContext(), llm=StubLLM([]), model="stub")
    assert not result.ok
    assert "没有可用的工具" in result.message


# ---------------------------------------------------------------- 取消与坏参数


def test_loop_stops_when_the_client_disconnects():
    """网页关了标签页就别接着烧钱——LLM 调用和扫描量都是真金白银。

    以前这个终止原因（client_cancelled）定义了却从来没有代码产生它：
    请求断开后后台线程照常跑完全程，账单照付。
    """
    import threading

    cancel = threading.Event()
    cancel.set()
    tool = SpyTool("q")
    result = loop.run(
        "昨天各渠道的投放花费",
        registry=_registry(tool),
        ctx=ToolContext(cancel=cancel),
        llm=StubLLM([_call("q")]),
        model="stub",
    )
    assert result.metrics["termination_reason"] == "client_cancelled"
    assert tool.calls == [], "已经取消了就不该再执行工具"
    assert not result.ok


def test_loop_feeds_back_unparseable_tool_arguments():
    """模型给的参数不是合法 JSON 时，回灌一句可执行的提示，而不是拿空参数去查数。"""
    tool = SpyTool("q")
    broken = LLMReply(tool_calls=[ToolCall(id="c1", name="q", arguments={"__raw__": "{坏掉的"})])
    llm = StubLLM([broken, _call("q"), LLMReply(text="好了")])
    result = loop.run("问点什么", registry=_registry(tool), ctx=ToolContext(), llm=llm, model="stub")

    assert tool.calls == [{}], "第一次的坏参数不能执行，第二次才该真正查"
    tool_messages = [m for m in llm.calls[1] if m.get("role") == "tool"]
    assert "不是合法的 JSON" in tool_messages[0]["content"]
    assert result.metrics["tool_error_counts"] == {"invalid_call": 1}


def test_loop_gives_up_after_repeated_unparseable_calls():
    """连续两轮都给坏参数就停——别把步数预算耗光再报一个含糊的原因。"""
    broken = LLMReply(tool_calls=[ToolCall(id="c", name="q", arguments={"__raw__": "{坏掉的"})])
    llm = StubLLM([broken] * 10)
    result = loop.run("问点什么", registry=_registry(SpyTool("q")), ctx=ToolContext(), llm=llm, model="stub")

    assert result.metrics["termination_reason"] == "tool_parse_error"
    assert not result.ok
    assert result.rounds == 2, "两轮就够判断了，不该把 8 步走完"


def test_loop_reports_an_empty_provider_reply():
    """provider 返回空内容（网关截断、内容过滤）要和"模型自己决定不答"区分开。

    以前这一支被记成 final_answer、给用户一句"没有拿到结果。"——排障时
    完全看不出是模型一个字都没吐。
    """
    result = loop.run(
        "问点什么",
        registry=_registry(SpyTool("q")),
        ctx=ToolContext(),
        llm=StubLLM([LLMReply(text="")]),
        model="stub",
    )
    assert result.metrics["termination_reason"] == "provider_no_stop_event"
    assert "没有返回任何内容" in result.message
    assert not result.ok


def test_loop_survives_a_provider_call_failure():
    """provider 直接抛异常（网关不通、超时、限流）时，要给出可读的失败。

    以前这个异常会从 `loop.run` 一路穿出去：网页有外层兜底，**命令行没有**，
    用户看到的是四十行 openai SDK 的栈，里面没有一个字说明"为什么没数"。
    """

    class DeadLLM:
        def complete_with_tools(self, *a, **k):
            raise ConnectionError("Connection error.")

        def complete(self, *a, **k):
            return ""

    result = loop.run(
        "昨天各渠道的投放花费",
        registry=_registry(SpyTool("q")),
        ctx=ToolContext(),
        llm=DeadLLM(),
        model="stub",
    )
    assert not result.ok
    assert result.metrics["termination_reason"] == "provider_no_stop_event"
    assert "模型服务调用失败" in result.message
    assert "Connection error." in result.message, "真实错因要留着"
    assert result.metrics["tool_error_type_tool_counts"] == {"provider_error@llm": 1}


def test_provider_error_is_classified():
    """超时 / 限流要能分开归桶，不然治理大盘上全是一类。"""
    from src.harness.loop import _provider_error_type

    class APITimeoutError(Exception):
        pass

    class RateLimitError(Exception):
        pass

    class APIStatusError(Exception):
        pass

    assert _provider_error_type(APITimeoutError()) == "timeout"
    assert _provider_error_type(RateLimitError()) == "rate_limited"
    assert _provider_error_type(APIStatusError()) == "provider_error"
    assert _provider_error_type(ConnectionError()) == "provider_error"


def test_loop_chains_two_tools():
    """模型可以先查结构再查数——这是引入 loop 的核心价值。"""
    a = SpyTool("knowledge")
    b = SpyTool("metric")
    llm = StubLLM(
        [
            _call("knowledge", kind="tables"),
            _call("metric", question="昨天花费"),
            LLMReply(text="好了"),
        ]
    )
    result = loop.run("先看表再查数", registry=_registry(a, b), ctx=ToolContext(), llm=llm, model="stub")
    assert result.tool_calls == ["knowledge", "metric"]
    assert a.calls and b.calls
    # 最终回答用最后一个终局工具的产物
    assert result.message == "工具的完整回答"


def test_later_failure_beats_earlier_success():
    """先成功的工具不能盖住后发生的失败。

    实测场景：模型先查知识库（成功）、再查数（失败）——如果按"有个终局成功就用它"，
    用户会看到一个字段清单、ok=True，以为数已经给了，其实查询根本没跑成功。
    """
    knowledge = SpyTool("knowledge", ToolResult(ok=True, message="字段清单", is_final=True))
    metric = SpyTool("metric", ToolResult(ok=False, message="查询失败：表不存在", error_type="tool_failed"))
    llm = StubLLM([_call("knowledge"), _call("metric"), LLMReply(text="我尽力了")])
    result = loop.run(
        "先看表再查数", registry=_registry(knowledge, metric), ctx=ToolContext(), llm=llm, model="stub"
    )
    assert not result.ok
    assert "查询失败" in result.message


def test_later_tool_without_raw_does_not_drop_the_dataset():
    """后调用的工具没带 raw（查知识库就是），不能把已经查到的数据集冲掉。

    否则网页拿到 raw=None 就不再当 PipelineResult 处理，图表、数据表、SQL、
    连 conversation_id 一起消失，而 ok 还是 True，什么错都不报。
    """
    metric = SpyTool(
        "metric", ToolResult(ok=True, message="数字", raw={"pipeline": "result"}, is_final=True)
    )
    knowledge = SpyTool("knowledge", ToolResult(ok=True, message="字段清单", is_final=True))
    llm = StubLLM([_call("metric"), _call("knowledge"), LLMReply(text="好了")])
    result = loop.run(
        "查数再查结构", registry=_registry(metric, knowledge), ctx=ToolContext(), llm=llm, model="stub"
    )
    assert result.ok
    assert result.raw == {"pipeline": "result"}, "数据集不能被后一个工具冲掉"


# ---------------------------------------------------------------- 不许编数字


@pytest.mark.parametrize(
    "question,expected",
    [
        ("昨天的付费率", True),
        ("近7天各渠道投放花费", True),
        ("2026-09-25 的支付金额", True),
        ("帮我看下留存率", True),
        ("有哪些指标可以用", False),
        ("dwd_social_call_di 有哪些字段", False),
        ("你好", False),
        ("谢谢", False),
        # 归因词。**改造前这两条都是 False**——于是「分析下什么原因」不命中、
        # 不强制调工具，模型就自己编了一句反问，用户拿到的是"您想分析的是什么指标"
        # 而不是一个数。同类的「9月为什么跌」命中「跌」所以行为完全不同，
        # 这种不一致本身就是 bug。
        ("分析下什么原因", True),
        ("9月为什么跌", True),
        ("这个指标怎么回事", True),
        ("最近订单量为什么下滑", True),
    ],
)
def test_data_question_detector(question, expected):
    """判据故意宽：宁可多强制一次工具调用，也不能漏掉可能被模型凭知识作答的数据问题。"""
    from src.harness.loop import _looks_like_data_question

    assert _looks_like_data_question(question) is expected


@pytest.mark.parametrize(
    "question,expected",
    [
        ("9月为什么跌", True),
        ("分析下什么原因", True),
        # 归因判据**必须比 _looks_like_data_question 窄**：这个管"让不让模型挑工具"，
        # 宽了会把"查结构"的问题硬塞给取数工具，用户拿到一段牛头不对马嘴的指标清单。
        ("有哪些指标可以用", False),
        ("dwd_social_call_di 有哪些字段", False),
        ("昨天的付费率", False),
    ],
)
def test_attribution_detector_is_narrower(question, expected):
    from src.harness.loop import _looks_like_attribution

    assert _looks_like_attribution(question) is expected


def test_attribution_narrows_tools_to_the_data_tool():
    """问"为什么"时，这一轮只能挑取数工具。

    光有 tool_choice="required" 不够——那只保证"调了**某个**工具"，模型完全可能
    去挑 query_knowledge，用户得到一段指标清单，而"答非所问"在界面上看不出来。
    """
    metric = SpyTool("query_metric")
    knowledge = SpyTool("query_knowledge")
    llm = StubLLM([_call("query_metric"), LLMReply(text="好了")])
    loop.run(
        "9月订单为什么跌",
        registry=_registry(metric, knowledge),
        ctx=ToolContext(),
        llm=llm,
        model="stub",
    )
    names = [spec["name"] for spec in llm.tool_sets[0]]
    assert names == ["query_metric"], "归因这一轮不该把 query_knowledge 一起给模型"


def test_中途纠正成归因轮时_不能延长截止时刻():
    """归因可增加工具额度，但不得延长调用方已经限定的整轮时间。"""
    from types import SimpleNamespace

    # 工具表态"这一轮是归因"（`raw.attribution`），但问句里没有归因词——
    # 进门那次 `_looks_like_attribution` 判 False，只能靠中途纠正
    raw = SimpleNamespace(attribution=True)
    tool = SpyTool("query_metric", ToolResult(ok=True, message="数据", raw=raw, is_final=False))
    ctx = ToolContext()
    budget = Budget(max_seconds=300, attribution_tool_calls=12, max_steps=8)
    ctx.deadline = budget.started_at + 120
    llm = StubLLM([_call("query_metric"), LLMReply(text="报告")])
    question = "那2026-09-12到2026-09-20呢"  # 一个归因词都没有
    assert not loop._looks_like_attribution(question), "前提：进门时判不出是归因轮"

    loop.run(question, registry=_registry(tool), ctx=ctx, llm=llm, model="stub", budget=budget)

    assert ctx.attribution_mode is True, "工具表态之后这一轮该被改判成归因轮"
    elapsed = ctx.deadline - budget.started_at
    assert elapsed == pytest.approx(120)


def test_plain_question_keeps_all_tools():
    """不是归因的问题，工具集一点不动——收窄只该发生在"问原因"那一种问法上。"""
    metric = SpyTool("query_metric")
    knowledge = SpyTool("query_knowledge")
    llm = StubLLM([_call("query_metric"), LLMReply(text="好了")])
    loop.run(
        "昨天的付费率",
        registry=_registry(metric, knowledge),
        ctx=ToolContext(),
        llm=llm,
        model="stub",
    )
    names = sorted(spec["name"] for spec in llm.tool_sets[0])
    assert names == ["query_knowledge", "query_metric"]


def test_data_question_forces_tool_call_on_first_round():
    """要数据的问题，第一轮必须调工具——模型连跳过工具的机会都没有。

    这是把"不许编数字"从 prompt 约束升级成代码约束。靠 prompt 时，
    模型心情一好就可能直接凭自己的知识答一个数，而用户看不出来。
    """
    tool = SpyTool("q")
    llm = StubLLM([_call("q"), LLMReply(text="好了")])
    loop.run("昨天的付费率", registry=_registry(tool), ctx=ToolContext(), llm=llm, model="stub")
    assert llm.tool_choices[0] == "required"
    assert llm.tool_choices[1] == "auto", "只有第一轮强制，之后放开让模型自己收尾"


def test_chitchat_is_not_forced_to_call_tools():
    """闲聊不该被逼着调工具——那会答成一份表清单。"""
    llm = StubLLM([LLMReply(text="你好，我是取数助手")])
    result = loop.run("你好", registry=_registry(SpyTool("q")), ctx=ToolContext(), llm=llm, model="stub")
    assert llm.tool_choices == ["auto"]
    assert result.message == "你好，我是取数助手"


def test_tool_failure_message_wins_over_model_invention():
    """工具说"没录入"，模型就算自己编一段解释也不采纳。"""
    tool = SpyTool(
        "q",
        ToolResult(ok=False, message="「付费率」还没有录入知识库", error_type="tool_failed"),
    )
    llm = StubLLM([_call("q"), LLMReply(text="付费率大概是 12.5%，按付费用户除以活跃用户算")])
    result = loop.run("昨天的付费率", registry=_registry(tool), ctx=ToolContext(), llm=llm, model="stub")
    assert not result.ok
    assert result.message == "「付费率」还没有录入知识库"
    assert "12.5" not in result.message, "模型编的数字不能进最终回答"


def test_后面的失败不能顶掉前面真取到的数():
    """**准确性的第一要求：别把已经查到的数丢掉。**

    模型先查数（成功、带数据集），再顺手问一句表结构（失败）——以前判据是纯粹的
    "看最后发生了什么"，于是用户看到一句"知识库里没有表 foo"、ok=False，
    而他本来已经有数了：既答非所问，也把已经花掉的扫描量白扔了。

    现在只有"一次都没成功过"时，最后一次失败才算结论。
    """
    metric = SpyTool("metric", ToolResult(ok=True, message="数字：42", raw={"rows": 1}, is_final=True))
    knowledge = SpyTool(
        "knowledge",
        ToolResult(ok=False, message="知识库里没有表 foo", error_type="tool_failed"),
    )
    llm = StubLLM([_call("metric"), _call("knowledge"), LLMReply(text="收尾")])
    result = loop.run(
        "先查数再看表", registry=_registry(metric, knowledge), ctx=ToolContext(), llm=llm, model="stub"
    )
    assert result.ok, "已经取到的数不该被后面一次无关失败顶掉"
    assert result.message == "数字：42"
    assert result.raw == {"rows": 1}, "数据集也要跟着交付出去"




# ---------------------------------------------------------------------------
# 终局选择的真值表
#
# `select_final_answer` 决定的是整条链路最危险的一件事：用户拿到的是数、
# 是一句失败原因、还是一份报告。以前这段长在 `run()` 的循环体后面，条件互相牵制，
# 每修一次 bug 就多一个——抽成纯函数之后，这里把**每一格**都钉住。
# ---------------------------------------------------------------------------

_BASE = {
    "called": True,
    "last_failed": False,
    "last_tool_message": "工具原话：42",
    "last_tool_raw": "raw:metric",
    "best_raw": "raw:metric",
    "final_message": "工具原话：42",
    "final_raw": "raw:metric",
    "final_tool": "query_metric",
    "attribution_turn": False,
    "reply_text": "已完成",
    "termination": "final_answer",
}


def _state(**kw):
    from src.harness.loop import _FinalState

    return _FinalState(**{**_BASE, **kw})


@pytest.mark.parametrize(
    "state,expected_msg,expected_ok,expected_kind",
    [
        # 1. 普通取数成功：交付工具原文（模型那句"已完成"丢掉）
        (_state(), "工具原话：42", True, "tool_answer"),
        # 2. 归因轮 + 模型写了报告 → 报告就是答案
        (
            _state(attribution_turn=True, reply_text="## 📊 报告", final_tool=""),
            "## 📊 报告",
            True,
            "model_report",
        ),
        # 3. **归因轮里知识库工具给了终局**（模型顺手查了次表结构）→ 报告仍要赢。
        #    这条是那个 bug 的钉子：知识库的 `is_final` 会顶掉整份报告。
        (
            _state(
                attribution_turn=True,
                reply_text="## 📊 报告",
                final_tool="query_knowledge",
                final_message="知识库里共 21 张表…",
            ),
            "## 📊 报告",
            True,
            "model_report",
        ),
        # 4. 归因轮里**取数工具**给了终局（卡片不支持归因 → 走普通路径给趋势）
        #    → 工具原文赢，模型后面那句收尾话不是答案
        (
            _state(attribution_turn=True, reply_text="（剧本空了）"),
            "工具原话：42",
            True,
            "tool_answer",
        ),
        # 5. 最后一次失败、且**一次都没成功过** → 如实说失败，ok=False
        (
            _state(last_failed=True, best_raw=None, last_tool_message="查不到"),
            "查不到",
            False,
            "tool_failure",
        ),
        # 6. 最后一次失败，但**前面取到过数** → 不拿失败顶掉已经拿到的（走后面的分支）
        (
            _state(last_failed=True, last_tool_message="查不到"),
            "工具原话：42",
            True,
            "tool_answer",
        ),
        # 7. 什么都没发生（闲聊）：用模型的话
        (
            _state(called=False, final_message="", final_raw=None, best_raw=None,
                   last_tool_message="", reply_text="你好呀"),
            "你好呀",
            True,
            "tool_answer",
        ),
        # 8. 归因轮、模型没写报告 → **不许把材料当回答**（那是给模型看的）
        (
            _state(attribution_turn=True, reply_text="", final_tool="",
                   final_message="", final_raw=None, last_tool_message="【统计范围】…材料…"),
            "这一轮没能生成分析报告：模型没有输出正文（数据已经查到了）。"
            "最常见的原因是思考模型把输出预算全花在推理上（finish_reason=length）——"
            "重试一次；还不行就换一个非思考模型跑归因，或调大归因的 token 预算。",
            False,
            "tool_answer",
        ),
        # 9. 取消：模型有话说但那是"已取消"，不算答案
        (
            _state(called=False, final_message="", final_raw=None, best_raw=None,
                   last_tool_message="", reply_text="已取消（客户端断开连接）。",
                   termination="client_cancelled"),
            "已取消（客户端断开连接）。",
            False,
            "tool_answer",
        ),
    ],
)
def test_终局选择的真值表(state, expected_msg, expected_ok, expected_kind):
    from src.harness.loop import select_final_answer

    message, ok, _raw, kind = select_final_answer(state)

    assert message == expected_msg, f"选了 {message!r}"
    assert ok is expected_ok
    assert kind == expected_kind


@pytest.mark.parametrize(
    "counts_in_cap,emits_record",
    [(True, True), (False, True), (True, False), (False, False)],
)
def test_记账入口遵守两个策略位(counts_in_cap, emits_record):
    """快路径和循环**共用** `record_tool_call`，两个策略位各自生效。

    以前两处各记各的，规则还不一样：循环里 `count_tool_call` 受 `counts_in_cap`
    约束、`tool_calls_total` 受 `emits_record` 约束，而快路径两个都无条件 +1。
    同一份账两套规则，分叉的表现是"治理大盘上的数字和实际对不上"，
    没人会想到是记账入口有两个。
    """
    from src.harness.budget import Budget
    from src.harness.metrics import M_TOOL_CALLS_TOTAL
    from src.harness.registry import ToolEntry, record_tool_call

    class _Tool:
        name = "t"

    entry = ToolEntry(name="t", tool=_Tool(), counts_in_cap=counts_in_cap, emits_record=emits_record)
    budget, metrics = Budget(), {}

    record_tool_call(budget, metrics, entry)

    assert bool(budget.tool_calls) is counts_in_cap, "配额计数该受 counts_in_cap 管"
    assert (M_TOOL_CALLS_TOTAL in metrics) is emits_record, "总数该受 emits_record 管"


def test_失败的那次不算查过_原样重试要真的执行():
    """指纹（"这个口径查过了"）只能在**执行成功**之后记。

    记早了的话：一次超时/抖动失败 → 模型原样重试 → **不执行**，回它一句
    「这个口径刚刚已经查过了，结果就在上面那条工具结果里」——而"上面"其实是报错。
    连续几次还会触发 `TR_REPEAT_DETECTED`（在 `_NO_ANSWER_REASONS` 里），
    于是**即使前面已经取到过数据，整轮也按 ok=False 交付**。
    """
    attempts = {"n": 0}

    class _FlakyTool:
        name = "query_metric"

        def spec(self):
            return {"name": self.name, "description": "时好时坏", "parameters": {"type": "object"}}

        def run(self, args, ctx):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return ToolResult(ok=False, message="查询超时了", error_type="tool_failed")
            return ToolResult(ok=True, message="查到了：42", is_final=True)

    tool = _FlakyTool()
    llm = StubLLM([
        _call("query_metric", q="近7天通话收入"),
        _call("query_metric", q="近7天通话收入"),  # 原样重试——这一次必须真的执行
        LLMReply(text="好了"),
    ])
    result = loop.run("近7天通话收入", registry=_registry(tool), ctx=ToolContext(), llm=llm, model="stub")

    assert attempts["n"] == 2, "原样重试被当成「重复查同一个口径」拦下了，工具根本没跑"
    assert result.ok, result.message
    assert "42" in result.message
