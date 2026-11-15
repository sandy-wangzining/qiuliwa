"""LLM 通路的构造与解析。

这个模块以前没有测试，而它有两个容易"写了但没生效"的地方：
  1. 超时和重试以前只写在配置里、没人读——SDK 默认超时是 10 分钟，
     网关卡住时一个请求能把工作线程占住十分钟（墙钟预算只在两步之间检查）
  2. 从模型输出里抠 SQL / JSON——模型总会带点围栏和寒暄，抠错了整条链路都白跑
"""

from __future__ import annotations

import pytest

from src import llm as llm_mod
from src.config import get_settings
from src.llm import LLMError, build_llm, extract_json, extract_sql


def test_超时和重试真的传给了_sdk(monkeypatch):
    """配置里的值必须真的落到 SDK 客户端上，不然就是"配了个寂寞"。"""
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_api_key", "dummy-key")
    monkeypatch.setattr(settings, "llm_timeout_seconds", 37)
    monkeypatch.setattr(settings, "llm_max_retries", 1)

    client = build_llm()

    assert client._client.timeout == 37
    assert client._client.max_retries == 1


def test_没有_key_时给一句能照着做的报错(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_api_key", "")

    with pytest.raises(LLMError, match="QIULIWA_LLM_API_KEY"):
        build_llm()


def test_provider_写错了要报出来(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_api_key", "dummy-key")
    monkeypatch.setattr(settings, "llm_provider", "someone-elses-gateway")

    with pytest.raises(LLMError, match="未知的 LLM provider"):
        build_llm()


def test_从模型输出里抠_sql():
    # 正常：带 ```sql 围栏
    assert extract_sql("```sql\nselect 1\n```") == "select 1"
    # 裸围栏也认（模型有时不写语言标记）
    assert extract_sql("```\nselect 2\n```") == "select 2"
    # 前后带解释文字，没有围栏
    assert extract_sql("好的：\nselect 3") == "好的：\nselect 3"


def test_从模型输出里抠_json():
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    # 前后的寒暄要能剥掉
    assert extract_json('这是结果：{"a": 1} 希望有帮助') == {"a": 1}


def test_json_抠不出来要报错而不是给个空字典():
    """坏 JSON 必须抛错——下游把它当"空槽位"会导致一次静默的错误解析。"""
    with pytest.raises(LLMError):
        extract_json("我没法回答这个问题")
    with pytest.raises(LLMError):
        extract_json("[1, 2, 3]")  # 是合法 JSON，但不是对象


def test_孤立代理字符给一句能看懂的报错():
    """Windows 上用错编码读文件会产生这种字符，直接发给 HTTP 客户端只会抛
    "surrogates not allowed"，看不出问题出在哪。"""
    with pytest.raises(LLMError, match="非法字符"):
        llm_mod._guard_encoding("正常文本 \udc8b", "prompt")
    assert llm_mod._guard_encoding("正常文本", "prompt") == "正常文本"


@pytest.mark.parametrize(
    "raw, expected, must_keep",
    [
        # "api key" 带空格的老漏网：关键词要放宽到空格变体，同时保留 `Invalid api key`
        ("Invalid api key: sk-FAKEabcdef123456", "Invalid api key: ***", "Invalid api key"),
        ("api_key=sk-FAKEabcdef123456 rejected", "api_key=*** rejected", "rejected"),
        # Authorization 头整段（含 Bearer 方案前缀），不能只抹到第一个词
        ("Authorization: Bearer sk-FAKEabcdef123456", "Authorization: ***", "Authorization"),
        # JWT：要保留 `token expired`（错误类型），只抹 JWT——别抹过头
        (
            "token expired: eyJFAKEheader.payload.sig1234567890",
            "token expired: ***",
            "token expired",
        ),
        # AccessKey ID（LTAI 前缀）裸出现在文本里也要抹，且保住 `has no permission`
        ("AK LTAI5tFAKE1234567890 has no permission", "AK *** has no permission", "has no permission"),
        ("access_key_id: LTAI5tFAKE1234567890", "access_key_id: ***", "access_key_id"),
        ("password=sk-FAKEabcdef123456", "password=***", "password"),
    ],
)
def test_公开错误文本抹掉凭证但保留原因(raw, expected, must_keep):
    """这句话会进 SSE、会话历史、可能被转发到群里——必须抹掉凭证形态，
    但要保住错误类型/原因，否则用户判断不了"是网络问题还是我写错了"。"""
    out = llm_mod.public_error_text(raw)
    assert out == expected
    assert must_keep in out, f"错误类型/原因被抹掉了：{out!r}"
    assert "FAKE" not in out, f"疑似凭证片段残留：{out!r}"


def test_正常错误文本不被改动():
    """抹除只针对凭证形态；普通报错原样透出，别把排障信息一起误伤。"""
    raw = "Connection timed out after 30s to gateway; please retry"
    assert llm_mod.public_error_text(raw) == raw


def test_anthropic_路径把相邻的_user_消息合并(monkeypatch):
    """模型一次要调多个工具时，会连着来多条 tool 结果；预算收尾还会再追加一条 user 提示。

    转出来就是 `['user','assistant','user','user']` 这种形状，而 Anthropic 不接受连续两条
    同类消息。以前有个 `merge_tool_results` 想干这件事，但**从没被调用过**，
    而且它产出的 `tool_batch` 也没有对应的转换分支——所以合并放在转换里做。
    """
    from src.llm import _to_anthropic_messages

    class _Call:
        def __init__(self, cid: str):
            self.id, self.name, self.arguments = cid, "query_metric", {}

    messages = [
        {"role": "user", "content": "昨天的支付金额"},
        {"role": "assistant", "content": "", "tool_calls": [_Call("1"), _Call("2")]},
        {"role": "tool", "tool_call_id": "1", "name": "query_metric", "content": "结果1"},
        {"role": "tool", "tool_call_id": "2", "name": "query_metric", "content": "结果2"},
        {"role": "user", "content": "预算到了，请收尾"},
    ]

    out = _to_anthropic_messages(messages)

    roles = [m["role"] for m in out]
    assert roles == ["user", "assistant", "user"], f"不能有连续同类消息：{roles}"
    # 两条工具结果 + 那条收尾提示，都在同一条 user 消息里
    assert len(out[-1]["content"]) == 3
    assert [b.get("type") for b in out[-1]["content"]] == ["tool_result", "tool_result", "text"]


@pytest.mark.parametrize("fence", ["sql", "SQL", "Sql", "sQl"])
def test_sql_围栏的语言词大小写都要认(fence):
    """模型常把围栏写成 ` ```SQL `。正则大小写敏感的话它不匹配，
    语言词会被当成 SQL 正文留下来（`"SQL\nSELECT 1"`），护栏必然拦下 → 白烧重试。
    """
    from src.llm import extract_sql

    assert extract_sql(f"```{fence}\nSELECT 1\n```").strip() == "SELECT 1"


@pytest.mark.parametrize("fence", ["json", "JSON", "Json"])
def test_json_围栏的语言词大小写都要认(fence):
    from src.llm import extract_json

    assert extract_json(f'```{fence}\n{{"a": 1}}\n```') == {"a": 1}


def test_空工具集时不要把_tools_发出去():
    """预算耗尽时的收尾那一问用**空工具列表**表达"这次别调工具"。

    直接照发 `tools: []` + `tool_choice` 的话，把 tools 当数组校验（`minItems: 1`）
    的兼容端点会 400；而 400 被 `_ask_final` 吞成空字符串——收尾回答**永远是空的**，
    用户只看到一句预算提示。所以这里装一个"照抄严格校验"的假 SDK：
    带 tools 就必须非空，不带就放行。
    """
    from types import SimpleNamespace

    client = llm_mod.OpenAICompatibleClient.__new__(llm_mod.OpenAICompatibleClient)
    seen: list[dict] = []

    class StrictCompletions:
        def create(self, **kwargs):
            if "tools" in kwargs:
                assert kwargs["tools"], "空工具集不该发出去（严格网关会 400）"
            seen.append(kwargs)
            message = SimpleNamespace(content="收尾回答", tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client._client = SimpleNamespace(chat=SimpleNamespace(completions=StrictCompletions()))

    reply = client.complete_with_tools(
        "sys", [{"role": "user", "content": "问题"}], [], model="m"
    )
    assert reply.text == "收尾回答"
    assert "tools" not in seen[0], "空工具集照发了——严格网关会 400"
    assert "tool_choice" not in seen[0]

    # 反向：有工具时照旧带上（别为了这条把工具调用整个弄丢）
    client.complete_with_tools(
        "sys",
        [{"role": "user", "content": "问题"}],
        [{"name": "query_metric", "parameters": {"type": "object"}}],
        model="m",
        tool_choice="required",
    )
    assert seen[1]["tools"][0]["function"]["name"] == "query_metric"
    assert seen[1]["tool_choice"] == "required"


def test_端点拒绝_required_时降级为_auto_重试一次():
    """思考模式端点（DeepSeek v4）对 `tool_choice="required"` 直接 400。

    实测原文：`400 - Thinking mode does not support this tool_choice`。
    不兜住的话整轮在第一句就死——用户看到的是 provider 报错，而 loop 里那条
    "强制了却不调工具"的兜底（`TR_TOOL_NOT_CALLED`，会如实说"这一轮没有数字"）
    根本没机会跑。降级只做一次、只认这一类 400：别的 400（上下文超长、
    参数校验）必须原样抛，靠"重试一次就好了"掩盖真实错误是最难查的故障。
    """
    from types import SimpleNamespace

    client = llm_mod.OpenAICompatibleClient.__new__(llm_mod.OpenAICompatibleClient)
    client._no_required_tool_choice = False
    seen: list[str | None] = []

    class Rejecting:
        def create(self, **kwargs):
            seen.append(kwargs.get("tool_choice"))
            if kwargs.get("tool_choice") == "required":
                err = Exception(
                    "Error code: 400 - Thinking mode does not support this tool_choice"
                )
                err.status_code = 400
                raise err
            call = SimpleNamespace(
                id="c1",
                function=SimpleNamespace(name="query_metric", arguments='{"x": 1}'),
            )
            message = SimpleNamespace(content="", tool_calls=[call])
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client._client = SimpleNamespace(chat=SimpleNamespace(completions=Rejecting()))
    tools = [{"name": "query_metric", "parameters": {"type": "object"}}]

    reply = client.complete_with_tools(
        "sys", [{"role": "user", "content": "问题"}], tools, model="m", tool_choice="required"
    )
    assert seen == ["required", "auto"], "必须先撞一次 400 再降级重试"
    assert reply.tool_calls and reply.tool_calls[0].name == "query_metric"
    assert reply.tool_calls[0].arguments == {"x": 1}
    assert client._no_required_tool_choice is True

    # 缓存住了：同一个客户端第二次不再白撞一次 400
    seen.clear()
    client.complete_with_tools(
        "sys", [{"role": "user", "content": "问题"}], tools, model="m", tool_choice="required"
    )
    assert seen == ["auto"]

    # 非 tool_choice 的 400 不许降级：原样抛出去
    class Other400:
        def create(self, **kwargs):
            err = Exception("Error code: 400 - maximum context length is 65536 tokens")
            err.status_code = 400
            raise err

    client._client = SimpleNamespace(chat=SimpleNamespace(completions=Other400()))
    with pytest.raises(Exception, match="maximum context length"):
        client.complete_with_tools(
            "sys", [{"role": "user", "content": "问题"}], tools, model="m", tool_choice="required"
        )
