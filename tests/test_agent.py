"""agent 入口的边界：配置错了、依赖建不起来时要给一句人话。

为什么单独测这个：`.env` 没配好是**第一次用的人必然会遇到**的失败，而它发生在
"还没进流水线"的阶段。以前这里没有兜底，两个入口表现还不一样——网页有外层
catch 显示"系统出错：…"，命令行则把 provider SDK 或 pydantic 的栈直接甩出来，
四十行里没有一个字说明"你的 .env 少填了一项"。
"""

from __future__ import annotations

from src import agent
from src.llm import LLMError


def test_没有_llm_key_时给出可读失败(monkeypatch):
    def boom():
        raise LLMError("没有配置 LLM key。复制 .env.example 为 .env 并填 QIULIWA_LLM_API_KEY")

    monkeypatch.setattr(agent, "build_llm", boom)

    result = agent.ask("sitin 昨天的通话收入")

    assert not result.ok
    assert "启动取数失败" in result.message
    assert "QIULIWA_LLM_API_KEY" in result.message, "要指出到底缺哪一项"


def test_llm_key_没问题时不会误报(monkeypatch, tmp_path):
    """兜底不能把正常路径也包成失败。

    这一条测的是**启动失败兜底**本身，与路由无关；所以把路由钉成"走循环"，
    免得快路径（数据类问题直连取数工具）把 `loop.run` 绕过去、让断言测不到东西。
    快路径自己的行为由 `test_快路径*.py` 那几条覆盖。
    """
    from src.kb import KnowledgeBase

    monkeypatch.setattr(agent, "_needs_loop", lambda *a, **k: True)
    monkeypatch.setattr(agent, "build_llm", lambda: object())
    monkeypatch.setattr(
        agent.loop,
        "run",
        lambda *a, **k: agent.loop.AgentResult(ok=True, message="数字：42"),
    )

    result = agent.ask("昨天通话收入", kb=KnowledgeBase())

    assert result.ok and result.message == "数字：42"
