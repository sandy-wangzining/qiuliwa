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


def test_公开错误文本认带引号的字典字段():
    """驱动抛的 Python dict / JSON 文本里，键和值各带一层引号。

    以前的键值正则只认裸 `token: xxx`，`{'token': 'sk-...'}` 会整段漏过：
    SSE 进度、终局、历史和 CLI 都会把凭证与内网地址原样带出去。
    """
    raw = "{'endpoint': 'http://10.1.2.3:8080', 'token': 'sk-test-abcdef123456'}"
    out = llm_mod.public_error_text(raw, 500)
    assert "10.1.2.3" not in out, f"带引号的 endpoint 没被抹掉：{out!r}"
    assert "sk-test" not in out, f"带引号的 token 没被抹掉：{out!r}"
    assert "endpoint" in out and "token" in out, "错误类型/字段名要留着"

    raw_json = '{"api_key": "AIzaSyFakeToken123456", "host": "internal.example"}'
    out_json = llm_mod.public_error_text(raw_json, 500)
    assert "AIzaSyFakeToken123456" not in out_json
    assert "internal.example" not in out_json
    assert "api_key" in out_json and "host" in out_json


@pytest.mark.parametrize(
    "raw,must_not",
    [
        # 驱动回显的 dict：值里带 `+` `/` `=` 这类字符白名单外的符号。
        # 旧实现按字符白名单截，整段匹配不上（或只遮住前缀），完整 token 会漏进
        # SSE、会话历史和 CLI。
        (
            "{'token': 'ab+fixture/token=2026', 'host': 'fixture-driver.invalid'}",
            ["ab+fixture/token=2026", "fixture-driver.invalid"],
        ),
        (
            "{'password': 'fixture/secret+2026=='}",
            ["fixture", "secret+2026=="],
        ),
        # 非引号值也要按字段分隔符整段遮蔽，而不是只遮到第一个非白名单字符。
        ("ODPS-0420095: Access Denied token=ab+fixture/token=2026", ["ab+fixture/token=2026"]),
        # 实际驱动/环境变量使用的凭证键名：`_` 是单词字符，`\bsecret\b` 在
        # `access_key_secret` / `secret_access_key` 里不成立，整段假值曾原样漏出。
        (
            "{'access_key_secret': 'fixture-ak-tail-2026', 'access_id': 'fixture-id-2026'}",
            ["fixture-ak-tail-2026", "fixture-id-2026"],
        ),
        ("secret_access_key=fixture-sk-tail-2026", ["fixture-sk-tail-2026"]),
    ],
)
def test_公开错误文本按字段边界遮整段凭证(raw: str, must_not: list[str]):
    out = llm_mod.public_error_text(raw, 500)
    for value in must_not:
        assert value not in out, f"凭证片段没被抹干净：{out!r}"
    assert "token" in out or "password" in out or "secret" in out, "字段名要留着，方便判断是哪一项"


def test_公开错误文本连转义引号后的值也整段遮蔽():
    """`json.dumps` / `repr` 会把值里的引号写成 `\\"` / `\\'`。

    旧实现按"遇到同种引号就收尾"匹配，`"fixture\\"-tail-2026"` 只遮到 `fixture\\`，
    尾段 `-tail-2026` 会原样进 SSE、会话历史和 CLI。遮蔽要按转义规则吃掉整段值，
    同时保留字段名、引号和错误码。
    """
    import json

    payload = json.dumps({"password": 'fixture"-tail-2026'})
    out = llm_mod.public_error_text("ODPS-0420095: Access Denied " + payload, 500)
    assert "fixture" not in out and "tail-2026" not in out, f"转义引号后的尾段泄露：{out!r}"
    assert "ODPS-0420095" in out, "错误码要保留，用户靠它判断失败类型"
    assert "password" in out, "字段名要保留"

    python_dict = repr({'password': 'fixture"\'mix-tail-2026'})
    out_repr = llm_mod.public_error_text(python_dict, 500)
    assert "mix-tail-2026" not in out_repr, f"两类引号混排时漏遮：{out_repr!r}"
    assert "password" in out_repr


@pytest.mark.parametrize(
    "raw,must_not",
    [
        # 值末尾是 `Bearer <词>`：宽泛 Bearer 扫描若排在字段替换之前，会先吞掉外层
        # 收尾引号，随后的字段替换因缺配对引号而放过值前缀（第 4 轮复验的残留）。
        (
            '{"password": "fixture\\"Bearer tail-2026"}',
            ["fixture", "tail-2026"],
        ),
        (
            '{"access_key_secret": "fixture\\"Bearer tail-2026"}',
            ["fixture", "tail-2026"],
        ),
        # PyODPS legacy 认证头是 `Authorization: ODPS <access_id>:<signature>`。
        # 只遮方案名会把 access_id 与签名原样留下。
        (
            "ODPS-0420095: Access Denied "
            "Authorization: ODPS LTAI-FAKEID:ZmFrZXNpZ25hdHVyZQ==",
            ["LTAI-FAKEID", "ZmFrZXNpZ25hdHVyZQ=="],
        ),
        (
            "headers={'Authorization': 'ODPS LTAI-FAKEID:ZmFrZXNpZ25hdHVyZQ=='}",
            ["LTAI-FAKEID", "ZmFrZXNpZ25hdHVyZQ=="],
        ),
        (
            'headers={"Authorization": "ODPS LTAI-FAKEID:ZmFrZXNpZ25hdHVyZQ=="}',
            ["LTAI-FAKEID", "ZmFrZXNpZ25hdHVyZQ=="],
        ),
        # 没有收尾引号的截断字段：保守遮掉剩余内容，别让前缀借缺配对引号逃逸。
        (
            'Authorization: "ODPS LTAI-FAKEID:ZmFrZXNpZ25hdHVyZQ==',
            ["LTAI-FAKEID", "ZmFrZXNpZ25hdHVyZQ=="],
        ),
        ('{"password": "fixture-tail-2026', ["fixture-tail-2026"]),
    ],
)
def test_公开错误文本整段遮蔽认证头与被截断的字段(raw: str, must_not: list[str]):
    """第 5 轮 R4：认证头按整个字段遮，被截断的敏感字段保守遮掉剩余内容。"""
    out = llm_mod.public_error_text(raw, 500)
    for value in must_not:
        assert value not in out, f"凭证片段没被抹干净：{out!r}"
    assert any(name in out for name in ("Authorization", "password", "access_key_secret"))


def test_公开错误文本保留错误码与后续字段():
    """遮认证头不能把错误码和 Authorization 之后的字段一起带走。"""
    raw = (
        "ODPS-0420095: Access Denied, "
        "Authorization: ODPS LTAI-FAKEID:ZmFrZXNpZ25hdHVyZQ==, x-odps-date: 20260926"
    )
    out = llm_mod.public_error_text(raw, 500)
    assert "ODPS-0420095" in out, "错误码要保留，用户靠它判断失败类型"
    assert "x-odps-date" in out, "认证头之后的字段不能一起被抹掉"
    assert "LTAI-FAKEID" not in out and "ZmFrZXNpZ25hdHVyZQ==" not in out


def test_公开错误文本先开始的外层字段吞掉内层伪认证头与转义():
    """第 6 轮 R4：敏感字段值里嵌着 `Authorization: Bearer …` 形状。

    多趟替换没有正确顺序：先跑认证头会吃掉值里的转义反斜杠，敏感键随后误把值内
    引号当成收尾，尾段原样漏出；先跑敏感键，内层认证头又会从别的上下文重新匹配。
    按同一份原文的起始位置从左到右、先开始的外层字段整体胜出，两个方向都要成立。
    """
    import json

    # 敏感键先开始：password 的值里带一段伪认证头和转义引号。
    payload = json.dumps({"password": 'Authorization: Bearer fixture"-tail'})
    out = llm_mod.public_error_text("ODPS-0420095: Access Denied " + payload, 500)
    assert "fixture" not in out and "tail" not in out, f"敏感值尾段泄露：{out!r}"
    assert "Authorization" not in out, f"内层伪认证头要随外层值一起被吞掉：{out!r}"
    assert "password" in out and "ODPS-0420095" in out, "字段名与错误码要保留"

    # 认证头先开始：它的带引号值里带敏感键形状。
    symmetric = json.dumps({"authorization": 'Bearer fixture"-tail'})
    out_auth = llm_mod.public_error_text("ODPS-0420095: Access Denied " + symmetric, 500)
    assert "fixture" not in out_auth and "tail" not in out_auth, f"认证值尾段泄露：{out_auth!r}"
    assert "authorization" in out_auth and "ODPS-0420095" in out_auth


def _sdk_status_error(package: str, status: int, message: str):
    """用真实 SDK + 假 HTTP 响应造一个类型化 API 异常（不发网络请求）。"""
    import httpx2

    module = __import__(package)
    body = {"type": "error", "error": {"type": "fixture_error", "message": message}}
    http_client = httpx2.Client(
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(status, json=body)
        )
    )
    if package == "anthropic":
        sdk = module.Anthropic(
            api_key="sk-ant-fixture",
            base_url="https://fixture.invalid",
            http_client=http_client,
            max_retries=0,
        )
        call = lambda: sdk.messages.create(  # noqa: E731
            model="fixture-model", max_tokens=8, messages=[{"role": "user", "content": "hi"}]
        )
    else:
        sdk = module.OpenAI(
            api_key="sk-fixture",
            base_url="https://fixture.invalid",
            http_client=http_client,
            max_retries=0,
        )
        call = lambda: sdk.chat.completions.create(  # noqa: E731
            model="fixture-model", max_tokens=8, messages=[{"role": "user", "content": "hi"}]
        )
    try:
        call()
    except Exception as exc:  # noqa: BLE001 — 要的就是 SDK 抛出的类型化异常
        return exc
    raise AssertionError("假 HTTP 错误应当抛异常")


@pytest.mark.parametrize(
    "package,status,error_name",
    [
        ("anthropic", 401, "AuthenticationError"),
        ("anthropic", 429, "RateLimitError"),
        ("openai", 400, "BadRequestError"),
        ("openai", 500, "InternalServerError"),
    ],
)
def test_SDK类型化API异常只公开受控类型与合法状态码(package, status, error_name):
    """R4：Anthropic/OpenAI SDK 把解码后的响应体拼进异常字符串。

    第 6 轮复验用嵌套 JSON 的转义引号绕过了文本净化：假密码尾段原样进了 SSE
    和历史。公开边界不再读 SDK 的字符串 / repr / body，只用异常类名映射出的
    固定中文说明与合法 HTTP 状态码。
    """
    import json

    password = 'Authorization: Bearer auditfake"-trace-marker'
    exc = _sdk_status_error(package, status, json.dumps({"password": password}))
    out = llm_mod.public_error_text(exc, 500)

    assert out == f"模型服务返回 HTTP {status}（{error_name}：{llm_mod._SDK_ERROR_LABELS[error_name]}）。"
    for leaked in (password, "auditfake", "trace-marker", "password"):
        assert leaked not in out, f"SDK 响应体内容泄露到公开文本：{out!r}"


def test_SDK连接与超时异常不复制原文():
    """连接 / 超时异常同样带原始 message（可能含内网地址），公开文案要稳定。"""
    import httpx2
    import anthropic

    request = httpx2.Request("POST", "https://fixture.invalid/v1/messages")
    timeout = anthropic.APITimeoutError(request=request)
    out_timeout = llm_mod.public_error_text(timeout)
    assert out_timeout == "模型服务调用失败（APITimeoutError：请求超时）。"

    conn = anthropic.APIConnectionError(
        message="Connection error: fixture-host.invalid secret-tail", request=request
    )
    out_conn = llm_mod.public_error_text(conn)
    assert out_conn == "模型服务调用失败（APIConnectionError：网络连接失败）。"
    assert "fixture-host" not in out_conn and "secret-tail" not in out_conn


def test_SDK异常的非法状态码不公开():
    """状态码必须是 100–599 的整数；`bool` 是 `int` 子类，也算非法。"""
    import httpx2
    import anthropic

    response = httpx2.Response(
        401,
        json={"type": "error"},
        request=httpx2.Request("POST", "https://fixture.invalid/v1/messages"),
    )
    exc = anthropic.APIStatusError("fixture raw", response=response, body={"fixture": "raw"})
    for bad in (0, 99, 600, True, "401", None):
        exc.status_code = bad
        out = llm_mod.public_error_text(exc)
        assert "HTTP" not in out, f"非法状态码 {bad!r} 被公开：{out!r}"
        assert "APIStatusError" in out
        assert "fixture raw" not in out, "异常字符串里的原文不能进公开文本"


def test_普通异常与普通字符串仍走既有净化():
    """只有 SDK 类型化异常换文案；普通驱动文本保留错误码与原有净化契约。"""
    # 普通异常的原因原文原样保留（不换成 SDK 的固定文案）……
    plain = llm_mod.public_error_text(ConnectionError("Connection error."))
    assert plain == "Connection error."
    # ……但既有净化照旧：URL 与错误码的契约不变。
    redacted = llm_mod.public_error_text(
        ConnectionError("Connection error. https://fixture-host.invalid/v1")
    )
    assert "Connection error." in redacted
    assert "fixture-host.invalid" not in redacted
    assert llm_mod.public_error_text("ODPS-0420095: Access Denied") == "ODPS-0420095: Access Denied"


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
    client._required_rejected_models = set()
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
    assert "m" in client._required_rejected_models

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


def test_公开错误文本抹掉本机绝对路径():
    raw = (
        "样例数据里没有 dwd_appsflyer_event_di。fixture 模式下只有 "
        r"G:\presence\git\github\qiuliwa\tests\fixtures 下的表可用"
    )
    out = llm_mod.public_error_text(raw, 500)
    assert "G:\\" not in out and "<本地路径>" in out
    assert "dwd_appsflyer_event_di" in out
    posix = llm_mod.public_error_text(
        "fixture 模式下只有 /opt/qiuliwa/tests/fixtures 下的表可用", 500,
    )
    assert "/opt/qiuliwa" not in posix and "<本地路径>" in posix
