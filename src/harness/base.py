"""harness 的契约：工具长什么样、能拿到什么、返回什么。

设计上最要紧的一条：**工具是"能力"，不是"约束"。**

护栏、分区存在性检查、口径强制注入这些是约束——它们必须在工具内部强制执行，
不能做成模型可以选择的工具。把安全检查做成工具，等于把它降级成建议；
而取数系统最危险的失败不是报错，是**跑通了但数不对**（口径漂移、范围漂移），
那种错用户看不出来。

所以这里的工具全是**粗粒度能力**（取数、查知识库），每个工具内部有自己的确定性路径。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol

Emitter = Callable[[str, str], None]  # (step_key, 给人看的一句话)


def _noop(step: str, message: str) -> None:
    return None


@dataclass
class ToolContext:
    """工具运行期能拿到的一切。

    工具**不应该自己 new 依赖**——数据源、LLM 都在这里，测试时可以换成桩。
    传 None 表示"用默认的"，由工具内部构造（这样构造时机和原来一致，
    构造函数抛的异常也落在原来的位置上）。
    """

    kb: Any = None  # KnowledgeBase，用 Any 避免 harness 依赖具体实现
    datasource: Any = None
    llm: Any = None
    emit: Emitter | None = None
    conversation: Any = None
    metrics: dict[str, Any] = field(default_factory=dict)
    today: date | None = None
    output_dir: Path | None = None
    # 人工确认钩子：命令行的"先看 SQL 再执行"。返回 False 表示取消。
    approve: Callable[[str], bool] | None = None
    # **这一轮的墙钟截止时刻**（`time.monotonic()` 的绝对值；0 = 不限）。
    #
    # 循环的 `max_seconds` 只在两次 think **之间**检查，而一次 MaxCompute 查询能
    # 阻塞到 `odps_query_timeout_seconds`（默认 900 秒）——那段时间里预算形同虚设。
    # 把截止时刻传下来，执行层就能拿"剩余时间"和"配置超时"的较小值当 MC 侧超时，
    # 预算从**建议**变成**真约束**。
    deadline: float = 0.0
    # 客户端断开时置位的 `threading.Event`（网页关了标签页 / SSE 断了）。
    # 取数要花钱——LLM 调用和 MaxCompute 扫描量都是真金白银，用户走了就不该接着烧。
    cancel: Any = None
    # **这一轮是不是归因轮**（用户问的是"为什么"）。由循环在开跑时置位。
    #
    # 为什么放在**轮次**上而不是从每次调用的问句里判：归因轮里模型会自己拆好几个切片
    # （「各产品的订单数」「各通话类型的订单数」），那些问句本身不含"为什么"——
    # 按问句判的话它们会被当成普通取数，工具就把数据当成品回答交出去（`is_final`），
    # 用户拿到的是最后一张表而不是报告。实测踩到过。
    attribution_mode: bool = False
    # **这次调用背后有没有 agent 循环**。`agent.ask` 建 ctx 时置 True；
    # 飞书那条直接调 `pipeline.run` 的路没有循环，保持 False。
    #
    # 为什么需要它：归因的契约是"工具回数据 → 模型读完写报告"，**后半截只有循环能做**。
    # 没有循环时（飞书、命令行直调），工具回的那份材料会被 `lark.answer_card()`
    # 原样当卡片正文发给用户——里面是报告模板占位符和内部 SQL。
    #
    # **不能用 `attribution_mode` 顶替这个判据**：它只说明"用户这句话里有没有归因词"，
    # 而 `parse_followup` 会让追问继承上一轮的归因意图（「那9月12到9月20呢」里
    # 一个归因词都没有，但 `intent.attribution` 是 True）。用它当"没有循环"的证据，
    # 会把网页上正常的追问打回普通取数，还回一句"这条通道做不了分析"——
    # 而用户就在能做的那个通道里。
    loop_driven: bool = False
    structured: bool = False
    conditions: Any = None
    # **首步理解交下来的、只对本轮原问题有效的意图。** 取数工具只在
    # `parsed_question` 与本轮问句（去掉首尾空白后）相同时复用它，否则照常自己解析——
    # 归因轮里模型拆的切片问句、模型改写过的问句都不能吃这份槽位。
    parsed_question: str = ""
    parsed_intent: Any = None
    parsed_is_followup: bool = False

    def note(self, step: str, message: str) -> None:
        (self.emit or _noop)(step, message)

    def cancelled(self) -> bool:
        """客户端是不是已经走了。没接取消通道时永远是 False。"""
        event = self.cancel
        return bool(event is not None and event.is_set())


@dataclass
class ToolResult:
    """工具的统一返回。

    `message` 就是**给用户看的完整回答**——循环会直接把它当最终回答，
    不让模型复述。原因：模型看到 37424.34 转述成"约 3.7 万"是常见行为，
    而取数系统里每个数字都要经得起对账，不能有改写。

    `is_final` 表示"这个结果已经是可以交付的答案"，循环会优先采用它。
    工具失败时不要设这个字段——让模型有机会换个工具或如实转告。

    `raw` 放工具特有的结构化产物（取数工具放的是 PipelineResult），
    好让调用方拿到完整信息而不必再解析文本。
    `error_type` 用于错误分桶——排障时要能一眼看到"哪类错在哪个工具上"。
    """

    ok: bool
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    raw: Any = None
    error_type: str = ""
    is_final: bool = False


class BaseTool(Protocol):
    """每个工具实现这两样：说清自己是什么，以及怎么做。"""

    name: str

    def spec(self) -> dict[str, Any]:
        """给模型看的工具描述（name / description / inputSchema）。

        description 是要和别的工具划清界限的地方——模型选错工具多半是因为
        两个工具的说明没写清区别。
        """
        ...

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult: ...
