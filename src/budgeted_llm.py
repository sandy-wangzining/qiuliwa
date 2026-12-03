"""一轮内所有模型调用共享截止时间，SDK 重试也计入预算。"""

from __future__ import annotations

import copy
import math
import random
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

from src.execution import CallCancelled as ModelCallCancelled
from src.execution import DeadlineExceeded as ModelDeadlineExceeded
from src.execution import remaining, run_bounded
from src.llm import AnthropicClient, LLMClient, OpenAICompatibleClient

__all__ = ["BudgetedLLM", "ModelCallCancelled", "ModelDeadlineExceeded", "with_budget"]

_POLL_SECONDS = 0.05


def _retry_delay(headers, attempt: int) -> float:
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            delay = float(value) * scale
        except (TypeError, ValueError):
            try:
                day = parsedate_to_datetime(value)
                day = day if day.tzinfo else day.replace(tzinfo=timezone.utc)
                delay = day.timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                continue
        if math.isfinite(delay) and delay >= 0:
            return delay
    return min(0.5 * 2**min(attempt, 4), 8.0) * (1 - 0.25 * random.random())


class BudgetedLLM:
    def __init__(self, client: LLMClient, deadline: float, cancelled) -> None:
        self.client = client
        self.deadline = deadline
        self.cancelled = cancelled

    def _remaining(self) -> float:
        return remaining(self.deadline, self.cancelled)

    def _invoke(self, method, *args, **kwargs):
        native = isinstance(self.client, (AnthropicClient, OpenAICompatibleClient))
        retries = self.client._max_retries if native else 0

        def call():
            client = self.client
            if native:
                client = copy.copy(client)
                # 拿到在途槽位后再设置超时，排队耗掉的时间不能继续分给请求。
                client._client = self.client._client.with_options(
                    timeout=min(self.client._timeout_seconds, self._remaining()), max_retries=0
                )
            try:
                return getattr(client, method)(*args, **kwargs)
            finally:
                # **能力探测的结果要写回原客户端**：`copy.copy` 出来的副本在
                # 第一次撞到 400 后把模型名记进 `_required_rejected_models`。
                # 能力状态是**按模型**的，并且只能**并集**写回：并发时一个较早
                # 创建的副本返回，不能把另一个调用刚探明的模型状态撤回。
                # 超时仍留在副本上（那是**这一次**的剩余预算），只有
                # "这个模型认不认 required"是端点级、可复用的能力状态。
                if isinstance(client, OpenAICompatibleClient) and isinstance(
                    self.client, OpenAICompatibleClient
                ):
                    probed = getattr(client, "_required_rejected_models", None)
                    if probed:
                        original = getattr(
                            self.client, "_required_rejected_models", None
                        )
                        if original is None:
                            self.client._required_rejected_models = set(probed)
                        else:
                            original.update(probed)

        for attempt in range(retries + 1):
            try:
                return run_bounded(call, self.deadline, self.cancelled)
            except Exception as error:
                headers = getattr(getattr(error, "response", None), "headers", {}) or {}
                status = getattr(error, "status_code", 0) or 0
                retryable = status in (408, 409, 429) or status >= 500 or type(error).__name__ in {
                    "APIConnectionError", "APITimeoutError"
                }
                if headers.get("x-should-retry") in ("true", "false"):
                    retryable = headers["x-should-retry"] == "true"
                if not native or not retryable or attempt == retries:
                    raise
                delay = _retry_delay(headers, attempt)
                if delay >= self._remaining():
                    raise ModelDeadlineExceeded("剩余预算不足以等待模型重试，请稍后再试。") from error
                until = time.monotonic() + delay
                while time.monotonic() < until:
                    delay = until - time.monotonic()
                    if delay <= 0:
                        break
                    time.sleep(min(_POLL_SECONDS, self._remaining(), delay))
        raise AssertionError("模型重试循环未返回")

    def complete(self, system, user, *, model, max_tokens=2000):
        return self._invoke("complete", system, user, model=model, max_tokens=max_tokens)

    def complete_with_tools(self, system, messages, tools, *, model, max_tokens=2000, tool_choice="auto"):
        return self._invoke(
            "complete_with_tools", system, messages, tools,
            model=model, max_tokens=max_tokens, tool_choice=tool_choice,
        )


def with_budget(client: LLMClient, deadline: float, cancelled=None) -> BudgetedLLM:
    if isinstance(client, BudgetedLLM):
        deadline = min(deadline, client.deadline)
        previous = client.cancelled
        current = cancelled or (lambda: False)
        def cancelled():
            return previous() or current()

        client = client.client
    return BudgetedLLM(client, deadline, cancelled or (lambda: False))
