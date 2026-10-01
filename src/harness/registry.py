"""工具注册表：声明式，不加 if-elif 链。

参考 siyu_analyst 的 `tool_registry.py`（299 行）——它把散在两份 loop 里的
工具分发 if-elif 收敛成一张声明式表。这里照抄那个设计思路：

    加一个能力 = 加一个模块 + 注册一行，主干一行不改

每个条目除了"名字 + 怎么跑"，还声明两件策略：
  counts_in_cap   是否计入单工具调用上限（有些工具是内部动作，不该占额度）
  emits_record    是否写进 metrics

（曾经还有第三个 `silent`——声明得挺像回事，但全仓没有任何读取点。已经删掉：
一个不生效的策略位比没有更贵，它让后来者以为"按需静默"已经支持了。）
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from src.harness.base import BaseTool

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolEntry:
    """一个工具 + 它的三条策略。

    `silent`（"这个工具是模型内部动作，不推 tool_call 事件"）**被删掉了**：
    它声明得挺像回事，但全仓**没有任何读取点**——一个不生效的策略位比没有更贵，
    它让后来者以为"按需静默"已经支持了，据此设计。要用它得先有对应的
    tool_call/tool_result 事件通道，那时再加回来。
    """

    name: str
    tool: BaseTool
    counts_in_cap: bool = True
    emits_record: bool = True

    def spec(self) -> dict[str, Any]:
        return self.tool.spec()


class ToolRegistry:
    """一次装配、多次查询。多实例各自持有自己的注册表即可（无全局状态）。"""

    def __init__(self, entries: list[ToolEntry] | None = None) -> None:
        self._entries: dict[str, ToolEntry] = {}
        for entry in entries or []:
            self.register(entry)

    def register(self, entry: ToolEntry) -> None:
        if entry.name in self._entries:
            raise ValueError(f"工具名重复：{entry.name}")
        # **`entry.name` 和 `tool.name` 必须一致**：分派用前者（`loop` 按模型给的
        # 名字查注册表），而给模型看的名字来自 `tool.spec()`（后者）。不一致的话
        # 模型永远调不到那个工具——它会收到"没有名为 X 的工具"，而没人会想到
        # 是注册时写错了名字。
        if getattr(entry.tool, "name", entry.name) != entry.name:
            raise ValueError(
                f"工具名对不上：注册的是 {entry.name!r}，而工具自己叫 "
                f"{entry.tool.name!r}（模型看到的是后者，分派用的是前者）"
            )
        self._entries[entry.name] = entry

    def get(self, name: str) -> ToolEntry | None:
        return self._entries.get(name)

    def names(self) -> list[str]:
        return list(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, name: object) -> bool:
        return name in self._entries

    def build_specs(self, enabled: set[str] | None = None) -> list[dict[str, Any]]:
        """组装给模型的工具清单。enabled 为空表示全给。"""
        specs = []
        for name, entry in self._entries.items():
            if enabled is not None and name not in enabled:
                continue
            specs.append(entry.spec())
        return specs


def default_registry() -> ToolRegistry:
    """装配默认工具集。

    这里是唯一的装配点——加新工具只改这一个函数。工具本身在 src/tools/ 下各自成模块。
    """
    from src.tools.query_knowledge import QueryKnowledgeTool
    from src.tools.query_metric import QueryMetricTool

    return ToolRegistry(
        [
            ToolEntry(name=QueryMetricTool.name, tool=QueryMetricTool()),
            ToolEntry(name=QueryKnowledgeTool.name, tool=QueryKnowledgeTool()),
        ]
    )


def record_tool_call(budget, metrics: dict, entry: "ToolEntry") -> None:
    """记一次工具调用。**快路径与循环共用这一个入口。**

    以前两处各记各的，规则还不一样：循环里 `count_tool_call` 受
    `entry.counts_in_cap` 约束、`tool_calls_total` 受 `entry.emits_record` 约束，
    而快路径两个都无条件 +1。同一份账两套规则，早晚分叉——而分叉的表现是
    "治理大盘上的数字和实际对不上"，没人会想到是记账入口有两个。
    """
    if entry.counts_in_cap:
        budget.count_tool_call(entry.name)
    if entry.emits_record:
        from src.harness.metrics import M_TOOL_CALLS_TOTAL

        metrics[M_TOOL_CALLS_TOTAL] = int(metrics.get(M_TOOL_CALLS_TOTAL, 0)) + 1
