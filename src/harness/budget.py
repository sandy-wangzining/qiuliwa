"""四层预算。

一层不够。只有步数上限时，模型可以在一步里把一个工具调 50 次；
只有时间上限时，一次长查询就能把整轮拖死。四层各自独立触发：

    步数      模型的 think 轮数
    单工具次数 同一个工具被调了几次（防"反复查同一张表"）
    时间      整轮墙钟
    token     dialogue 估算

触发后不是直接掐断，而是**告诉模型"预算到了，基于已有信息给最终回答"**——
让它体面收尾，比直接抛异常给用户的体验好得多。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from src.harness.metrics import (
    TR_STEP_BUDGET_REACHED,
    TR_TIME_BUDGET_REACHED,
    TR_TOKEN_BUDGET_REACHED,
    TR_TOOL_CAP_REACHED,
)


@dataclass
class Budget:
    """一轮对话的预算。触发后返回原因字符串，没触发返回空串。"""

    max_steps: int = 8
    max_tool_calls_per_tool: int = 4
    # 归因那一轮的上限比普通取数宽得多：模型要自己决定"再查哪个切片"，
    # 而默认的 4 次连"按卡片声明的每个维度各看一次"都不够（思语那边是 50 次）。
    attribution_tool_calls: int = 12
    max_seconds: float = 300.0
    max_dialogue_tokens: int = 60_000

    started_at: float = field(default_factory=time.monotonic)
    steps: int = 0
    tool_calls: dict[str, int] = field(default_factory=dict)
    dialogue_tokens: int = 0

    # ---- 记账 ----

    def count_step(self) -> None:
        self.steps += 1

    def count_tool_call(self, tool_name: str) -> None:
        self.tool_calls[tool_name] = self.tool_calls.get(tool_name, 0) + 1

    def count_tokens(self, tokens: int) -> None:
        self.dialogue_tokens += max(0, int(tokens))

    @property
    def elapsed_seconds(self) -> float:
        return time.monotonic() - self.started_at

    # ---- 检查：返回空串表示还没到 ----

    def exceeded(self) -> str:
        if self.steps >= self.max_steps:
            return TR_STEP_BUDGET_REACHED
        if self.elapsed_seconds >= self.max_seconds:
            return TR_TIME_BUDGET_REACHED
        if self.dialogue_tokens >= self.max_dialogue_tokens:
            return TR_TOKEN_BUDGET_REACHED
        return ""

    def tool_exceeded(self, tool_name: str, limit: int | None = None) -> str:
        """这个工具还能不能调。`limit` 为空时用默认上限（归因那一轮给得更宽）。"""
        cap = self.max_tool_calls_per_tool if limit is None else limit
        if self.tool_calls.get(tool_name, 0) >= cap:
            return TR_TOOL_CAP_REACHED
        return ""


#: 收尾那句的后半截，**逐字沿用思语**（`knowledge_chat/_loop_common.py:90-114` 的
#: `cap_invocations_hint` / `budget_exceeded_hint` / `round_limit_exceeded_hint`
#: 三条共用这一句）。想要的正是"如实说明哪些部分缺少数据"这半句——预算到点时
#: 最常见的劣化是拿一句"数据不足以判断"糊过去，点明"缺什么"比"别编"更能拽回正轨。
_RECAP = (
    "请根据前面已查询到的数据，尽可能完整地回答用户问题；"
    "若信息不足，请如实说明哪些部分缺少数据。"
)


def budget_hint(reason: str) -> str:
    """预算触发时回给模型的话——让它体面收尾，而不是硬切断。"""
    if reason == TR_STEP_BUDGET_REACHED:
        return f"[系统提示] 本轮对话的步数已达上限，无法继续调用工具。{_RECAP}"
    if reason == TR_TIME_BUDGET_REACHED:
        return f"[系统提示] 本轮对话处理时间已达上限，无法继续调用工具。{_RECAP}"
    if reason == TR_TOOL_CAP_REACHED:
        return f"[系统提示] 该工具的调用次数已达上限，无法继续调用。{_RECAP}"
    if reason == TR_TOKEN_BUDGET_REACHED:
        return f"[系统提示] 本轮对话的上下文长度已达上限，无法继续调用工具。{_RECAP}"
    return f"[系统提示] 本轮预算已达上限。{_RECAP}"


def count_tokens_approx(text: str) -> int:
    """粗略估 token：中英文混排按字符数 / 1.5 估。

    不引入 tiktoken——它要联网下词表，而它在这里的作用只是"预算到没到"的近似判断，
    差 20% 不影响。
    """
    return int(len(text) / 1.5) + 1
