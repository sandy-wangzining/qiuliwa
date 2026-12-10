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

# `re.IGNORECASE` 不能少：模型常把围栏语言写成 ` ```SQL ` 或 ` ```Json `，
# 大小写敏感的话这条正则不匹配，语言词会被当成正文留下来
# （实测：` ```SQL\nSELECT 1 ` → `"SQL\nSELECT 1"`），护栏必然拦下 → 白烧重试。
_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_SQL_FENCE = re.compile(r"```(?:sql)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


class LLMError(RuntimeError):
    pass


@dataclass
class ToolCall:
    """模型要求调用某个工具。id 用于把结果对回去，必须原样回传。"""

    id: str
    name: str
    arguments: dict[str, Any]


#: 单次回复的 token 上限（截断重试时的封顶）。思考模型的 reasoning 也算在里面，
#: 4000 只够写个开头；16000 能覆盖我们最长的那份归因报告。
_TOKEN_CEILING = 16000


def _truncated_by_thinking(choice: Any) -> bool:
    """这次回复是不是**被思考过程吃光了预算**（正文空、finish_reason=length）。

    只认这一种形状。别的截断（正文写了一半被切）不算——那种情况重试一次确实能
    写完，但也可能掩盖"本来就该更长"的真问题，交给上层按内容判断更合适。
    """
    message = getattr(choice, "message", None)
    content = getattr(message, "content", "") or ""
    return not content.strip() and str(getattr(choice, "finish_reason", "") or "") == "length"


@dataclass
class LLMReply:
    """一次带工具的回复。可能只有文本、只有工具调用，或者两者都有。"""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    #: `stop` / `length` / `tool_calls` …。思考模型把预算全花在 reasoning 上时，
    #: 正文是空的而 finish_reason=length——这个字段是唯一能区分"模型没话说"和
    #: "预算被思考吃光"的依据（实测 deepseek-v4-pro：4000 预算 → reasoning 4000 / 正文 0）。
    finish_reason: str = ""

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
        self._timeout_seconds = timeout if timeout is not None else get_settings().llm_timeout_seconds
        self._max_retries = max_retries if max_retries is not None else 2

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        resp = self._client.messages.create(
            model=model,
            max_tokens=max_tokens,
            # **给系统提示词打缓存标记。** 它是每次调用里最长、且**逐字不变**的
            # 那一段（实测：同一张卡片只换时间的提问，56% 的 prompt 字符落在
            # 公共前缀上）。Anthropic 的缓存要显式标 `cache_control`，标上之后
            # 这部分按约 1/10 计费。低于最小长度时它只是不缓存、不报错——
            # 所以标着无害。OpenAI 兼容端点（DeepSeek 等）大多是自动前缀缓存，
            # 那边不需要标。
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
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
        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            # 同 `complete`：系统提示词是逐字不变的那一段，标上缓存标记能省约 9 成
            # 输入计费（这一条路上它更长——归因那轮的规则 + 报告模板）
            "system": [
                {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}
            ],
            "messages": _to_anthropic_messages(messages),
        }
        # 空工具集时 `tools` / `tool_choice` 都不传：兼容网关对 `tools: []` 的宽容度
        # 不一致，而收尾那一问（`_ask_final`）就是空列表（见 OpenAI 那条同款说明）。
        if tools:
            # Anthropic 用 "any" 表示"必须调一个工具"
            if tool_choice == "required":
                request["tool_choice"] = {"type": "any"}
            request["tools"] = [
                {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "input_schema": t.get("parameters") or {"type": "object", "properties": {}},
                }
                for t in tools
            ]
        resp = self._client.messages.create(**request)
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
        self._timeout_seconds = timeout if timeout is not None else get_settings().llm_timeout_seconds
        self._max_retries = max_retries if max_retries is not None else 2
        # 这个端点是否拒绝 `tool_choice="required"`（见 `_rejects_required`）。
        # **按模型记，不按客户端记**：同一网关下不同模型的 `tool_choice` 支持不一样，
        # 一个模型拒绝不代表另一个也拒绝；共用一份布尔会让支持 required 的模型
        # 被意外放宽成 auto。缓存是为了只付一次 400 的往返代价，不是永久能力探测。
        self._required_rejected_models: set[str] = set()

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        resp = self._client.chat.completions.create(**request)
        choice = resp.choices[0]
        # 与 `complete_with_tools` 同一条坑：思考模型可能把预算全吃在 reasoning 上，
        # 正文为空而 `finish_reason=length`。这条路径跑的是 **SQL 生成 / 出图 / 解读**，
        # 静默返回空串等于"模型没说话"，上层只会看到一句莫名其妙的解析失败。
        if _truncated_by_thinking(choice):
            bigger = min(max_tokens * 2, _TOKEN_CEILING)
            if bigger > max_tokens:
                logger.warning(
                    "正文为空且 finish_reason=length（思考占满预算），放大到 %d 重试一次", bigger
                )
                request["max_tokens"] = bigger
                choice = self._client.chat.completions.create(**request).choices[0]
        return choice.message.content or ""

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
        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": payload,
        }
        # **空工具集不能照发 `tools: []` + `tool_choice`**：有的兼容端点把它当数组校验
        # （`minItems: 1`），空数组直接 400——而"不带工具再问一次"（预算耗尽时的收尾）
        # 正是用空列表表达"这次别调工具"。400 又被上层吞成空字符串，
        # 于是收尾回答**永远是空的**，用户只看到一句预算提示。
        if tools:
            request["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
                for t in tools
            ]
            # **`required` 不是人人都认**：DeepSeek v4 这类「思考模式」端点会直接
            # 400（`Thinking mode does not support this tool_choice`）。不兜住的话
            # 整轮在第一句就死，而 loop 里那条"强制了却不调工具"的兜底
            # （TR_TOOL_NOT_CALLED）根本没机会运行——用户看到的是一句 provider
            # 报错，不是"没数字可给"。
            # 读属性用 getattr：测试里有直接用 `__new__` 造客户端、跳过 `__init__` 的写法。
            rejected = getattr(self, "_required_rejected_models", None) or set()
            rejects_required = model in rejected
            request["tool_choice"] = (
                "auto" if (tool_choice == "required" and rejects_required) else tool_choice
            )
        try:
            resp = self._client.chat.completions.create(**request)
        except Exception as e:
            # 只在这个端点明确拒绝 `required` 时降级重试一次：`auto` 下模型大概率
            # 照样调工具；真不调，loop 会给"这一轮没能调用取数工具"，那是如实的话。
            if request.get("tool_choice") == "required" and _rejects_required_tool_choice(e):
                logger.warning(
                    "端点不支持 tool_choice=required，降级为 auto 重试：%s", str(e)[:200]
                )
                rejected = getattr(self, "_required_rejected_models", None)
                if rejected is None:
                    rejected = self._required_rejected_models = set()
                rejected.add(model)
                request["tool_choice"] = "auto"
                resp = self._client.chat.completions.create(**request)
            else:
                raise
        choice = resp.choices[0]
        message = choice.message
        finish_reason = str(getattr(choice, "finish_reason", "") or "")
        # **思考模型会把 token 预算全吃在 reasoning 上**：正文空、finish_reason=length。
        # 实测 deepseek-v4-pro（预算 4000）返回 reasoning_tokens=4000、content 为空，
        # 上层看到的就是"模型没写出结论"——归因报告因此整轮报废。
        # 这里只对这一种形状重试一次（放大到 2 倍，封顶 `_TOKEN_CEILING`），
        # 别的情况原样返回：把"输出被截断"当成"再要一次就好"会掩盖真的超长。
        if _truncated_by_thinking(choice) and not message.tool_calls:
            bigger = min(max_tokens * 2, _TOKEN_CEILING)
            if bigger > max_tokens:
                logger.warning(
                    "正文为空且 finish_reason=length（思考占满预算），放大到 %d 重试一次", bigger
                )
                request["max_tokens"] = bigger
                resp = self._client.chat.completions.create(**request)
                choice = resp.choices[0]
                message = choice.message
                finish_reason = str(getattr(choice, "finish_reason", "") or "")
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
        return LLMReply(text=message.content or "", tool_calls=calls, finish_reason=finish_reason)


def _rejects_required_tool_choice(err: BaseException) -> bool:
    """这次 400 是不是「不认 tool_choice=required」。

    只认这一类：文案里必须出现 `tool_choice`，并且是 400（或拿不到状态码）。
    别的 400（上下文超长、参数校验、内容过滤）原样抛出去——**降级重试会掩盖真实错误**，
    而"重试一次就好了"是最难查的一类故障。
    """
    text = str(err).lower()
    if "tool_choice" not in text:
        return False
    status = getattr(err, "status_code", None)
    return status in (None, 400)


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
            # `from None`：这条是**替换**掉原始异常（原始的是 JSONDecodeError，对用户没意义），
            # 不写的话回溯里会挂一句"处理上面那个异常时又出错了"，把人引到错方向
            raise LLMError(f"模型没有返回 JSON：{text[:200]}") from None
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


# 错误文本里的密钥形态，按「先完整字段、后宽泛形态」的顺序执行（理由见
# public_error_text 的 docstring）。
#
# [1] 高熵凭证本身：**不依赖上下文关键词**。供应商回显时经常不带
#     `api key:` 这种前缀（典型：`Authorization: Bearer sk-...`），只认关键词必漏。
#
# 取舍：最后一条"长 hex（≥32 位、两侧非字母数字）"会连**正当的哈希**（如 32 位
# MD5）一起抹掉。这是有意的——这段文本会进 SSE、会话历史、可能被转发到群里，
# 对这类高熵串"宁可抹错、不可漏网"；而哈希通常不是排障必需（真要核对可去服务端
# 日志查原文）。长度门槛取 32 是为了放过 `sk-` 后缀那种 16 位片段、只抓真正长的。
_HIGH_ENTROPY = re.compile(
    r"sk-[A-Za-z0-9_\-]{12,}"
    r"|LTAI[A-Za-z0-9]{10,}"
    r"|AKIA[0-9A-Z]{12,}"
    r"|eyJ[A-Za-z0-9_\-\.]{20,}"
    r"|(?<![A-Za-z0-9])[0-9a-fA-F]{32,}(?![A-Za-z0-9])"
)
# [2] Authorization 头**整段**（含认证方案前缀）。整段抹而不是逐个抹 token：
#     老实现只抹到第一个词，`Authorization: Bearer sk-...` 里真 key 会残留；
#     PyODPS 的 `Authorization: ODPS <access_id>:<signature>` 更糟——方案名后面的
#     access_id 与签名会原样进 SSE 和历史。
#     值按引号、转义和字段边界处理：带引号时按同一对引号整段吃掉（`\\.` 先吃掉
#     转义，避免把值里的 `\"` 当成收尾），裸写时吃到逗号/分号/收尾括号等字段边界；
#     引号没收尾（错误文本被截断）时保守地把本行剩余内容整段遮掉。
_AUTH_SCHEMES = r"bearer|basic|odps|digest|negotiate|oauth|token|aws4-hmac-sha256"
_AUTH_HEADER = re.compile(
    r"(?i)\b(authorization)\b(?P<aq>['\"]?)\s*"
    r"(?:"
    r"(?P<asep>[:=])(?P<aws>\s*)(?:"
    r"(?P<vq>['\"])(?P<qv>(?:\\.|(?!(?P=vq))[^\\])*?)(?P=vq)"
    r"|(?P<iq>['\"])(?P<iv>[^\n]*)"
    r"|(?:(?:" + _AUTH_SCHEMES + r")\s+)?(?P<uv>[^\s,;，；'\"）)}\]>]+)"
    r")"
    # 没有分隔符、但紧跟已知方案名（`Authorization Bearer xxx`）。
    r"|(?:(?:" + _AUTH_SCHEMES + r")\s+)(?P<suv>[^\s,;，；'\"）)}\]>]+)"
    r")"
)
# [3] 裸 `Bearer <token>`（没有 Authorization 前缀时）。单列一条是为了不改 [4] 的
#    分隔符：如果把 bear 并进 [4]、再为了 `Bearer xxx` 放宽分隔符到空格，
#    `token expired` 这种"关键词+空格+普通词"又会被误抹（见 [4] 说明）。
_BEARER_HEADER = re.compile(r"(?i)\b(bearer)\s+(\S+)")
# [4] 关键词 + **显式分隔符** + 值。只认 `:` / `=`，**不再认空格分隔**：
#    老实现那个 `\s+` 分支会把 `token expired` 的 `expired` 当值抹掉，
#    `token ***: eyJ...` 既丢了错误类型、又留着真 JWT——"抹过头"比不抹更误导排障。
#     关键词放宽到允许空格变体：`api key`、`access key id`、`secret key` 都要认。
#     **允许键和值各带一层引号**：驱动抛的 Python dict / JSON 文本长这样
#    `{'token': 'sk-...', "endpoint": "internal.host"}`；不认引号的话整段都会漏。
_SECRET_KV = re.compile(
    r"(?i)\b("
    # 实际驱动/环境变量用的键名：PyODPS 构造参数是 `access_id` + `secret_access_key`，
    # 阿里云文档与 .env 常用 `access_key_id` / `access_key_secret`。只认 `secret`、
    # `secret key` 会漏掉这三种：下划线是单词字符，`\bsecret\b` 在 `access_key_secret`
    # 里根本不成立——整个假值会原样进 SSE 和历史。
    r"access[ _-]?key[ _-]?secret"
    r"|secret[ _-]?access[ _-]?key"
    r"|access[ _-]?key(?:[ _-]?id)?"
    r"|access[ _-]?id"
    r"|secret[ _-]?key"
    r"|api[ _-]?key"
    r"|token"
    r"|secret"
    r"|password"
    r")\b(?P<kq>['\"]?)\s*(?P<kvsep>[:=])(?P<ws>\s*)"
    r"(?:"
    # 带引号的值按**同一对引号**整段吃掉：驱动回显的 dict / JSON 里，凭证可能带
    # `+` `/` `=` 这类字符白名单外的符号。旧实现只按 `[A-Za-z0-9_-.]{6,}` 截，
    # `'ab+fixture/token=2026'` 会一个字符都匹配不上、整段漏出去；`'fixture/secret+2026=='`
    # 则只遮住前缀 `fixture`，后半段照样可见。
    # **转义引号不能当收尾**：`json.dumps` / `repr` 生成的 `"fixture\"-tail"` 里，
    # 值中间的 `\"` 若被当成结束引号，遮蔽只剩前缀、尾段照旧可见。`\\.` 先吃掉
    # 反斜杠转义，负向断言再确认下一个字符不是同一对引号，才允许继续消费。
    r"(?P<vq>['\"])(?P<qv>(?:\\.|(?!(?P=vq))[^\\])*?)(?P=vq)"
    # 引号没收尾（错误文本被截断、嵌套引号让配对失败）：保守起见把本行剩余内容
    # 整段遮掉。不遮的话前缀凭证会借"缺配对引号"逃过下面按字段的整段替换。
    r"|(?P<iq>['\"])(?P<iv>[^\n]*)"
    # 不带引号的值吃到字段分隔符为止（空白、逗号、分号、收尾括号或引号）。
    r"|(?P<uv>[^\s,;，；'\"）)}\]>]+)"
    r")"
)


def _mask_secret_kv(match: re.Match[str]) -> str:
    """保留字段名、引号与分隔符，只把值整段换成 `***`。

    值带引号时**连引号一起按原样保留**，这样 `{'token': '***'}` 仍是一段可读的
    dict 形状——字段名还在，排障时能看出是哪一项被遮了。引号没收尾时只保留
    开头那一个（原文本来就没有收尾引号）。
    """
    quote = match.group("vq") or match.group("iq")
    if match.group("vq"):
        value = f"{quote}***{quote}"
    elif quote:
        value = f"{quote}***"
    else:
        value = "***"
    return (
        f"{match.group(1)}{match.group('kq')}{match.group('kvsep')}"
        f"{match.group('ws')}{value}"
    )


def _mask_auth_header(match: re.Match[str]) -> str:
    """保留字段名、引号与分隔符，整个认证值换成 `***`（含方案名与凭据）。"""
    quote = match.group("vq") or match.group("iq")
    if match.group("vq"):
        value = f"{quote}***{quote}"
    elif quote:
        value = f"{quote}***"
    else:
        value = "***"
    sep = match.group("asep") or ":"
    # 有分隔符时保留原来的空白；没有分隔符的方案写法补一个空格。
    space = match.group("aws") if match.group("asep") else " "
    return f"{match.group(1)}{match.group('aq')}{sep}{space}{value}"


def _mask_fields_left_to_right(text: str) -> str:
    """认证头与敏感键值在**同一份原文**上按起始位置从左到右遮蔽。

    两类字段可能互相嵌套：`json.dumps` 的敏感字段值里恰好带一段
    `Authorization: Bearer …` 形状（`{"password": "Authorization: Bearer fixture\\"-tail"}`）。
    这里没有正确的「先跑哪一趟」：先跑认证头会吃掉值里的转义反斜杠，随后敏感键
    匹配就把值内引号当成收尾，尾段原样漏出；反过来先跑敏感键，认证头又会从别的
    上下文里重新匹配。所以改成一次扫描——**先开始匹配的字段整体胜出**（它是最外层、
    通常带引号），落在它区间内的匹配直接跳过；扫完再交给宽泛的裸 Bearer／高熵路。
    """
    matches = [
        (match.start(), match.end(), match, mask)
        for pattern, mask in ((_AUTH_HEADER, _mask_auth_header), (_SECRET_KV, _mask_secret_kv))
        for match in pattern.finditer(text)
    ]
    if not matches:
        return text
    # 起始位置相同（理论上不会）时让更长的匹配先消费，保证外层字段被完整吞掉。
    matches.sort(key=lambda item: (item[0], -item[1]))
    pieces: list[str] = []
    cursor = 0
    for start, end, match, mask in matches:
        if start < cursor:
            continue
        pieces.append(text[cursor:start])
        pieces.append(mask(match))
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


# [5] 内网地址：驱动/网关异常常把 base_url、endpoint、host 原样回显。
#     这些话会进 SSE、历史、飞书群，而"哪个内网服务在哪个端口"本身就不该外泄。
_URL = re.compile(r"(?i)\bhttps?://[^\s'\"<>()（）【】]+")
_ENDPOINT_KV = re.compile(
    r"(?i)\b(endpoint|host(?:name)?|url|address|server)\b"
    r"(?P<ekq>['\"]?)\s*(?P<eksep>[:=])\s*(?P<evq>['\"]?)"
    r"(?P<ev>[^\s,;，；'\"）)]+)"
)
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
# [6] 本机绝对路径：fixture 缺表错误会回显 `G:\...\tests\fixtures`，进飞书群即泄露
#     开发机目录结构。只抹盘符路径，不动 SQL 里的值。
_LOCAL_PATH = re.compile(
    r"(?i)\b[A-Z]:[\\/][^\s'\"<>()（）【】，。；;]+"
    r"|(?<![\w:/])/(?:home|opt|srv|var|tmp|root|Users)/[^\s'\"<>()（）【】，。；;]+"
)

# Anthropic / OpenAI SDK 的类型化 API 异常。公开边界只消费**受控字段**：SDK
# 自己的异常类名（映射成固定中文说明）与合法 HTTP 状态码。异常字符串 / repr /
# 响应对应体里的供应商自由文本一律不复制——鉴权错误会回显 key，连接错误会带
# base_url，而 SDK 还会把解码后的 body 再 repr 一层。对这类任意文本做"遮蔽"
# 只能追着新形状跑（第 6 轮复验又漏了嵌套 JSON 的转义引号），从源头换掉才闭合。
_SDK_PACKAGES = frozenset({"anthropic", "openai"})
_SDK_ERROR_LABELS = {
    "APIError": "调用失败",
    "APIStatusError": "请求被拒绝",
    "APIConnectionError": "网络连接失败",
    "APITimeoutError": "请求超时",
    "APIResponseValidationError": "返回内容无法解析",
    "AuthenticationError": "认证失败，请检查 API key 或访问权限",
    "PermissionDeniedError": "没有访问权限",
    "NotFoundError": "接口或资源不存在",
    "RateLimitError": "请求过于频繁",
    "BadRequestError": "请求参数不被接受",
    "ConflictError": "请求冲突",
    "UnprocessableEntityError": "请求参数无法处理",
    "RequestTooLargeError": "请求内容过大",
    "OverloadedError": "服务过载",
    "ServiceUnavailableError": "服务暂不可用",
    "DeadlineExceededError": "请求超时",
    "InternalServerError": "服务端内部错误",
    "CredentialsError": "凭证加载失败",
    "RetryableError": "可重试的服务端错误",
}


def sdk_api_error_text(error: object) -> str | None:
    """Anthropic/OpenAI SDK 类型化 API 异常 → 稳定的中文公开说明。

    返回 None 表示不是这两家 SDK 的异常（或只是个普通字符串），调用方继续走
    原有的文本净化。识别只看异常类的 MRO 与模块名；文案只由受控类名和合法
    HTTP 状态码拼成——**不读** `str(error)`、`repr(error)`、`body` 或嵌套响应体，
    那些都是供应商自由文本。`status_code` 不是 100–599 的整数时（`bool` 也算
    非法：它是 `int` 的子类）只保留类名，不输出状态码。
    """
    if not isinstance(error, BaseException):
        return None
    is_sdk = False
    name = ""
    for cls in type(error).__mro__:
        module = (getattr(cls, "__module__", "") or "").split(".", 1)[0]
        if module not in _SDK_PACKAGES:
            continue
        is_sdk = True
        # 找最近的已知基类：SDK 新增的子类（如 `OAuthError`）仍按
        # `AuthenticationError` 归类，未来版本的陌生类名也不会原样进公开文案。
        if not name and cls.__name__ in _SDK_ERROR_LABELS:
            name = cls.__name__
    if not is_sdk:
        return None
    name = name or "APIError"
    status = getattr(error, "status_code", None)
    if type(status) is not int or not 100 <= status <= 599:
        status = None
    label = _SDK_ERROR_LABELS[name]
    if status is not None:
        return f"模型服务返回 HTTP {status}（{name}：{label}）。"
    return f"模型服务调用失败（{name}：{label}）。"


def public_error_text(text: object, limit: int = 200) -> str:
    """错误文本 → 能给用户看的样子。

    供应商和驱动的异常经常带内部细节：鉴权错误里会回显 key、连接类错误会带完整的
    base_url（内网地址）。这些话会进 SSE、进会话历史、可能被转发到群里，
    所以先把密钥形态与内网地址抹掉——**只抹这些，错误类型和原因保留**，
    否则用户拿到的信息不足以判断"是网络问题还是我写错了"。

    **Anthropic / OpenAI SDK 的类型化 API 异常不走文本净化**：它们在
    `sdk_api_error_text` 里换成由受控类名与合法 HTTP 状态码拼成的固定中文，
    因为 SDK 异常字符串里是解码后的响应体，任意文本净化只是追着漏。

    其余文本六趟，顺序有讲究：
      1. `Authorization:` 头与关键词 `:`/`=` 值（token / password / secret）：在同一份
         原文上按起始位置从左到右、只处理非重叠的最外层字段
         （见 `_mask_fields_left_to_right`）
      2. 高熵凭证（不依赖关键词）
      3. 裸 `Bearer <token>`
      4. 完整 URL（`http(s)://…`）
      5. `endpoint:` / `host=` / `server=` 这类键值
      6. 裸 IPv4

    **先处理完整的敏感字段、后扫宽泛形态**：裸 `Bearer <词>` 的匹配会吃到值
    末尾的收尾引号，若先跑它，随后的字段替换就因缺配对引号而放过值的前缀
    （`json.dumps` 的转义引号场景）。两个字段扫描合并成一次从左到右的扫描，
    先开始的外层字段（通常是带引号的值）会吃掉内层的伪认证头与转义，避免
    「先认证头会吃掉转义反斜杠、先敏感词又会漏掉内层」的两难。高熵路只认
    token 字符集，不会动引号与括号，放在字段之后仍然兜得住"关键词写错/带空格"
    的情况；关键词路只认 `:`/`=`，不会去动 `token expired` 里的 `expired`。
    """
    sdk_text = sdk_api_error_text(text)
    if sdk_text is not None:
        return sdk_text[:limit]
    cleaned = _mask_fields_left_to_right(str(text))
    cleaned = _HIGH_ENTROPY.sub("***", cleaned)
    cleaned = _BEARER_HEADER.sub(r"\1 ***", cleaned)
    cleaned = _URL.sub("***", cleaned)
    cleaned = _ENDPOINT_KV.sub(r"\1\g<ekq>\g<eksep>\g<evq>***", cleaned)
    cleaned = _IPV4.sub("***", cleaned)
    cleaned = _LOCAL_PATH.sub("<本地路径>", cleaned)
    return cleaned[:limit]
