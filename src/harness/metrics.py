"""治理指标：终止原因、错误分桶、会话级摘要。

抄 siyu_analyst 的做法（`agent_loop.py` + `constants.py`）——它在生产上验证过，
排障时这两个东西最有用：

  termination_reason         这一轮为什么结束的（12 个枚举，见下）
  error_type@tool_name       哪类错发生在哪个工具上

没有这两样，线上出问题时你只知道"没给出结果"，不知道是预算耗尽、模型没按格式
调工具、还是工具本身报错。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# ---- 终止原因（12 个，与 siyu 对齐）----
# 一个值在枚举里却从没被产生过，排障时会误导人——`ALL_TERMINATION_REASONS` 里的
# 每一个都要有代码真的赋值给 `termination`（见 `tests/test_harness.py` 的一致性断言）。
TR_FINAL_ANSWER = "final_answer"
TR_STEP_BUDGET_REACHED = "step_budget_reached"
TR_TIME_BUDGET_REACHED = "time_budget_reached"
TR_TOKEN_BUDGET_REACHED = "token_budget_reached"
TR_TOOL_PARSE_ERROR = "tool_parse_error"
TR_CLIENT_CANCELLED = "client_cancelled"
TR_PROVIDER_NO_STOP_EVENT = "provider_no_stop_event"
TR_TOOL_EXECUTION_DISABLED = "tool_execution_disabled"
# 强制要求调工具，模型却自己写了一句话（provider 不认 tool_choice 时会这样）。
# 这轮的文本里可能有编的数字，所以**不算答案**——单独一个枚举，排障时能一眼和
# "模型没吐内容"区分开。
TR_TOOL_NOT_CALLED = "tool_not_called"
# **在原地打转**：同一个工具 + 同一份参数被反复调用。它和"次数到上限"是两件事——
# 那个是资源不够，这个是策略卡住；排障时"为什么这次没给结论"的答案完全不同。
TR_REPEAT_DETECTED = "repeat_detected"
# 快路径（直连取数工具）那一次调用失败了。**和循环里的工具失败分开记**：
# 循环里失败会回灌给模型重试，直连没有这一环，治理大盘上要能一眼看出
# "这条没给结论"是出在快路径上（没有兜底）还是出在循环里（有过重试）。
TR_TOOL_FAILED = "tool_failed"
TR_UNKNOWN = "unknown"

# **单工具额度用尽不是终止原因**：它挡下的只是那一次调用，这一轮还会继续
# （模型可以换个工具、或拿已有数据作答），真正结束这一轮的是别的原因。
# 它只作为预算提示 token 存在（`Budget.tool_exceeded` 返回、`budget_hint` 认它），
# 被挡下的那次调用记进错误分桶 `ERR_TOOL_CAP`。挂在终止枚举里的话，
# 治理大盘上就分不清"这一轮为什么结束"和"这次调用为什么没执行"。
TR_TOOL_CAP_REACHED = "tool_cap_reached"

ALL_TERMINATION_REASONS = frozenset(
    {
        TR_FINAL_ANSWER,
        TR_STEP_BUDGET_REACHED,
        TR_TIME_BUDGET_REACHED,
        TR_TOKEN_BUDGET_REACHED,
        TR_TOOL_PARSE_ERROR,
        TR_CLIENT_CANCELLED,
        TR_PROVIDER_NO_STOP_EVENT,
        TR_TOOL_EXECUTION_DISABLED,
        TR_TOOL_NOT_CALLED,
        TR_REPEAT_DETECTED,
        TR_TOOL_FAILED,
        TR_UNKNOWN,
    }
)

# ---- 工具错误类型（进分桶，也就是进治理大盘）----
ERR_TIMEOUT = "timeout"
ERR_INVALID_CALL = "invalid_call"  # 模型给的参数不合法
ERR_TOOL_FAILED = "tool_failed"  # 工具内部失败
ERR_RATE_LIMITED = "rate_limited"
ERR_UNKNOWN_TOOL = "unknown_tool"  # 模型编了一个不存在的工具名
# 某个工具的调用次数到上限、这次调用被挡下。**它是错误分桶，不是终止原因**：
# 挡下这一次之后这一轮还会继续（模型可以换个工具、或拿已有数据作答），
# 用 TR_TOOL_CAP_REACHED 当分桶键会让"这一轮为什么结束"和"哪类错发生在哪个工具上"
# 两个命名空间互相污染——大盘上分不清是"终止"还是"被挡"。
ERR_TOOL_CAP = "tool_cap"
# provider 调用本身失败（网关不通、key 错、5xx）。归到 `...@llm` 这个桶里，
# 治理大盘上就能把"模型服务出问题"和"工具出问题"分开看。
ERR_PROVIDER = "provider_error"


def record_tool_error(
    metrics: dict[str, Any], error_type: str, tool_name: str
) -> None:
    """按 `error_type@tool_name` 记一笔。

    两个维度都要：只有 error_type 不知道去修哪个工具，只有 tool_name 不知道错在哪。
    """
    if not error_type:
        return
    counts = metrics.setdefault("tool_error_counts", {})
    counts[error_type] = int(counts.get(error_type, 0)) + 1

    pairs = metrics.setdefault("tool_error_type_tool_counts", {})
    key = f"{error_type}@{tool_name or 'unknown'}"
    pairs[key] = int(pairs.get(key, 0)) + 1


def seal(metrics: dict[str, Any], reason: str) -> dict[str, Any]:
    """收尾：写入终止原因并校验取值合法。

    写一个枚举外的值进去，治理大盘就对不上了——所以这里硬校验，而不是信任调用方。
    """
    if reason not in ALL_TERMINATION_REASONS:
        logger.warning("终止原因 %r 不在枚举内，记为 unknown", reason)
        reason = TR_UNKNOWN
    metrics["termination_reason"] = reason
    return metrics


def log_summary(metrics: dict[str, Any], *, question: str = "", elapsed_ms: int = 0) -> None:
    """会话级治理摘要。排障时一眼看到这一轮的完整画像。

    这里的 token 数是**供应商侧没给、我们也拿不到**的东西（要真数就得接 tokenizer），
    所以不再打 `prompt_tokens=0 completion_tokens=0`——排障时看到 0 会以为"这一轮没消耗"，
    比不打印更误导。轮次、工具次数、耗时这几项是真实值。
    """
    logger.info(
        "agent 治理摘要 reason=%s rounds=%s tool_calls=%s tool_errors=%s "
        "elapsed_ms=%d question_len=%d keyword=agent_governance_summary",
        metrics.get("termination_reason") or TR_UNKNOWN,
        metrics.get("rounds", 0),
        metrics.get("tool_calls_total", 0),
        metrics.get("tool_error_counts") or {},
        elapsed_ms,
        len(question),
    )


# ---------------------------------------------------------------------------
# 轮次共享账本（`ToolContext.metrics`）用的 key
#
# 它靠字符串在**循环与工具之间**传数据（归因切片账本、对账区、总数…）。
# 写错一个 key 不会报错，只会静默丢数据——和 `error_type` 那次的字面量漂移
# 是同一类 bug，只是那次错在**值**、这次错在 **key**。收进常量之后，拼错名字
# 是 `NameError`，而不是"某个统计一直是 0 却没人发现"。
# ---------------------------------------------------------------------------
M_TOOL_CALLS_TOTAL = "tool_calls_total"
M_ATTRIBUTION_SLICES = "attribution_slices"
M_ATTRIBUTION_ROWS = "attribution_rows"
M_ATTRIBUTION_RECORDS = "attribution_records"
M_ATTRIBUTION_MENU = "attribution_menu"
M_REPORT_NUMBERS_UNCHECKED = "report_numbers_unchecked"
M_REPORT_HEALTH_ISSUES = "report_health_issues"

