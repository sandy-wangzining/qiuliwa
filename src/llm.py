"""LLM 通路。

两条路：Anthropic 直连，或 OpenAI 兼容端点（DashScope / 公司内网网关走这条）。
base_url 和 key 都来自环境变量——内网环境常常访问不了公网 API，换个 base_url 就能切。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from src.config import get_settings

logger = logging.getLogger(__name__)

_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)
_SQL_FENCE = re.compile(r"```(?:sql)?\s*(.*?)\s*```", re.DOTALL)


class LLMError(RuntimeError):
    pass


@dataclass
class ToolCall:
    """模型要求调用某个工具。id 用于把结果对回去，必须原样回传。"""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMReply:
    """一次带工具的回复。可能只有文本、只有工具调用，或者两者都有。"""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)

    @property
    def wants_tools(self) -> bool:
        return bool(self.tool_calls)


class LLMClient(Protocol):
    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str: ...

    def complete_with_tools(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model: str,
        max_tokens: int = 2000,
        tool_choice: str = "auto",
    ) -> LLMReply: ...


class AnthropicClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = "",
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> None:
        import anthropic

        kwargs: dict[str, Any] = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        # 超时必须显式传。SDK 默认是 10 分钟——网关卡住时，一个请求能把工作线程
        # 占住十分钟，而 loop 的墙钟预算只在"两次 think 之间"检查，拦不住它。
        if timeout is not None:
            kwargs["timeout"] = timeout
        if max_retries is not None:
            kwargs["max_retries"] = max_retries
        self._client = anthropic.Anthropic(**kwargs)

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        resp = self._client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return "".join(block.text for block in resp.content if getattr(block, "type", "") == "text")

    def complete_with_tools(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model: str,
        max_tokens: int = 2000,
        tool_choice: str = "auto",
    ) -> LLMReply:
        resp = self._client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=_to_anthropic_messages(messages),
            # Anthropic 用 "any" 表示"必须调一个工具"
            **({"tool_choice": {"type": "any"}} if tool_choice == "required" else {}),
            tools=[
                {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "input_schema": t.get("parameters") or {"type": "object", "properties": {}},
                }
                for t in tools
            ],
        )
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in resp.content:
            kind = getattr(block, "type", "")
            if kind == "text":
                text_parts.append(block.text)
            elif kind == "tool_use":
                calls.append(
                    ToolCall(id=block.id, name=block.name, arguments=dict(block.input or {}))
                )
        return LLMReply(text="".join(text_parts), tool_calls=calls)


class OpenAICompatibleClient:
    """DashScope、公司内网网关等一切 OpenAI 兼容端点。"""

    def __init__(
        self,
        api_key: str,
        base_url: str = "",
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> None:
        from openai import OpenAI

        kwargs: dict[str, Any] = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        if timeout is not None:
            kwargs["timeout"] = timeout
        if max_retries is not None:
            kwargs["max_retries"] = max_retries
        self._client = OpenAI(**kwargs)

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        resp = self._client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        return resp.choices[0].message.content or ""

    def complete_with_tools(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model: str,
        max_tokens: int = 2000,
        tool_choice: str = "auto",
    ) -> LLMReply:
        payload = [{"role": "system", "content": system}]
        payload += [_to_openai_message(m) for m in messages]
        resp = self._client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=payload,
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
                for t in tools
            ],
            tool_choice=tool_choice,
        )
        message = resp.choices[0].message
        calls: list[ToolCall] = []
        for call in message.tool_calls or []:
            raw = call.function.arguments or "{}"
            try:
                arguments = json.loads(raw)
            except json.JSONDecodeError:
                # 参数不是合法 JSON 是模型的偶发失误，交给 loop 当"调用不合法"处理，
                # 别在这里崩掉整轮
                arguments = {"__raw__": raw}
            calls.append(ToolCall(id=call.id, name=call.function.name, arguments=arguments))
        return LLMReply(text=message.content or "", tool_calls=calls)


def _guard_encoding(text: str, where: str) -> str:
    """拦住孤立代理字符，给一个能看懂的错误。

    这类字符来自"用错的编码解码字节流"（如 Windows 上 GBK 解 UTF-8），
    直接发给 HTTP 客户端会抛 "surrogates not allowed"，那句话看不出问题出在哪。
    """
    for ch in text:
        if "\ud800" <= ch <= "\udfff":
            raise LLMError(
                f"{where} 里出现了非法字符（孤立代理），通常是用错编码读文件或标准输入导致。"
                f"检查一下调用方的输入编码，不要让这种文本流到 LLM。"
            )
    return text


def _to_anthropic_message(message: dict[str, Any]) -> dict[str, Any]:
    """把 provider 中立的 message 翻成 Anthropic 的格式。

    Anthropic 的 tool_result 是**塞进 user 消息**里的，而且要求 user/assistant 交替——
    所以连续的 tool 结果要合并成一条 user 消息，否则被拒。
    """
    role = message.get("role")
    if role == "tool":
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": message.get("tool_call_id", ""),
                    "content": message.get("content", ""),
                }
            ],
        }
    if role == "assistant":
        blocks: list[dict[str, Any]] = []
        if message.get("content"):
            blocks.append({"type": "text", "text": message["content"]})
        for call in message.get("tool_calls") or []:
            blocks.append(
                {
                    "type": "tool_use",
                    "id": call.id,
                    "name": call.name,
                    "input": call.arguments,
                }
            )
        return {"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]}
    return {"role": "user", "content": [{"type": "text", "text": message.get("content", "")}]}


def _to_anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """转换成 Anthropic 的消息序列，**顺带把相邻的 user 消息合并**。

    为什么必须合并：模型一次可以要求调用多个工具，于是会连着来多条 tool 结果；
    预算收尾时也会在工具结果后面追加一条 user 提示。转出来就是
    `['user','assistant','user','user']` 这种形状。

    以前有个 `merge_tool_results` 想干这件事，但它**从来没有被调用过**——而且即便接上，
    它产出的 `tool_batch` 也没有对应的转换分支（会退化成一条空文本 user 消息）。
    所以合并放在这里做：转换和合并是同一件事，分开写必然会再次走散。
    """
    converted: list[dict[str, Any]] = []
    for message in messages:
        item = _to_anthropic_message(message)
        if converted and converted[-1]["role"] == item["role"] == "user":
            # 同一个 role 的两条消息合成一条：content 是 block 列表，直接接上
            converted[-1]["content"] = list(converted[-1]["content"]) + list(item["content"])
            continue
        converted.append(item)
    return converted


def _to_openai_message(message: dict[str, Any]) -> dict[str, Any]:
    role = message.get("role")
    if role == "tool":
        return {
            "role": "tool",
            "tool_call_id": message.get("tool_call_id", ""),
            "content": message.get("content", ""),
        }
    if role == "assistant":
        payload: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
        calls = message.get("tool_calls") or []
        if calls:
            payload["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in calls
            ]
        return payload
    return {"role": "user", "content": message.get("content", "")}


def normalize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 tool_batch 摊平成各自的 tool 消息。"""
    flat: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") == "tool_batch":
            flat.extend(message["items"])
        else:
            flat.append(message)
    return flat


def build_llm() -> LLMClient:
    settings = get_settings()
    if not settings.llm_api_key:
        raise LLMError(
            "没有配置 LLM key。复制 .env.example 为 .env 并填 QIULIWA_LLM_API_KEY"
            "（以及 base_url / 模型名）后再试"
        )
    provider = settings.llm_provider.lower()
    # 这两个以前只写在配置里、没人读：SDK 的默认超时是 10 分钟，
    # 网关卡住时一个请求能把工作线程占住十分钟（墙钟预算只在两步之间检查）。
    options = {
        "timeout": settings.llm_timeout_seconds,
        "max_retries": settings.llm_max_retries,
    }
    if provider == "anthropic":
        return AnthropicClient(settings.llm_api_key, settings.llm_base_url, **options)
    if provider == "openai":
        return OpenAICompatibleClient(settings.llm_api_key, settings.llm_base_url, **options)
    raise LLMError(f"未知的 LLM provider：{provider}（可选 anthropic / openai）")


def extract_sql(text: str) -> str:
    """从模型输出里抠 SQL——模型经常带解释文字和代码围栏。"""
    match = _SQL_FENCE.search(text)
    body = match.group(1) if match else text
    return body.strip()


def extract_json(text: str) -> dict[str, Any]:
    """从模型输出里抠 JSON 对象。解析不了就抛错，由调用方决定重试。"""
    match = _JSON_FENCE.search(text)
    body = match.group(1) if match else text.strip()
    try:
        value = json.loads(body)
    except json.JSONDecodeError:
        # 退一步：抓第一个 { 到最后一个 }，容忍模型在 JSON 前后加话
        start, end = body.find("{"), body.rfind("}")
        if start < 0 or end <= start:
            raise LLMError(f"模型没有返回 JSON：{text[:200]}")
        try:
            value = json.loads(body[start : end + 1])
        except json.JSONDecodeError as e:
            raise LLMError(f"模型返回的 JSON 解析失败：{e}｜原文片段：{body[:200]}") from e
    if not isinstance(value, dict):
        raise LLMError(f"期望一个 JSON 对象，实际拿到 {type(value).__name__}")
    return value


def complete_json(
    llm: LLMClient,
    *,
    system: str,
    user: str,
    model: str,
    max_tokens: int = 2000,
    retries: int = 2,
) -> dict[str, Any]:
    """要求 JSON 输出并解析，解析失败带着错误重试。

    解析失败绝不能往下走——坏 JSON 会变成一次静默的错误查询。
    """
    last_error: Exception | None = None
    prompt = _guard_encoding(user, "prompt")
    system = _guard_encoding(system, "system prompt")
    for attempt in range(retries + 1):
        raw = llm.complete(system, prompt, model=model, max_tokens=max_tokens)
        try:
            return extract_json(raw)
        except LLMError as e:
            last_error = e
            logger.warning("JSON 解析失败，第 %d 次重试：%s", attempt + 1, e)
            prompt = (
                f"{user}\n\n"
                f"【上一次的输出无法解析】{e}\n"
                f"请只输出一个合法的 JSON 对象，不要解释文字，不要 markdown 代码块。"
            )
    raise LLMError(f"连续 {retries + 1} 次拿不到合法 JSON：{last_error}")


_SECRET_IN_TEXT = re.compile(
    r"(?i)\b(api[_-]?key|authorization|bearer|token|secret|access[_-]?key|password)"
    r"(\s*[:=]\s*|\s+)([A-Za-z0-9_\-\.]{6,})"
)


def public_error_text(text: object, limit: int = 200) -> str:
    """错误文本 → 能给用户看的样子。

    供应商和驱动的异常经常带内部细节：鉴权错误里会回显 key 的开头、连接类错误会带
    完整的 base_url（内网地址）。这些话会进 SSE、进会话历史、可能被转发到群里，
    所以先把密钥形态的片段抹掉——**只抹密钥，错误类型和原因保留**，
    否则用户拿到的信息不足以判断"是网络问题还是我写错了"。
    """
    cleaned = _SECRET_IN_TEXT.sub(r"\1\2***", str(text))
    return cleaned[:limit]
