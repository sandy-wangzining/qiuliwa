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
