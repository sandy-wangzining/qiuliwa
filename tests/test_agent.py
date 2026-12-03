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


def test_启动失败也要记一条最终答复且净化原文(monkeypatch):
    """R1/R4：客户端初始化失败也要落一轮；原文里的 endpoint/token 不能进历史。"""
    from src.conversation import Conversation

    def boom():
        raise RuntimeError(
            "client init failed endpoint=https://service.internal token=secret123"
        )

    monkeypatch.setattr(agent, "build_llm", boom)
    conversation = Conversation()

    result = agent.ask("昨天的通话收入", conversation=conversation)

    assert not result.ok
    assert len(conversation.turns) == 1, "启动失败也是用户看到的最终答复，要记一轮"
    assert conversation.turns[0].answer == result.message
    assert conversation.turns[0].ok is False
    assert "service.internal" not in result.message, "启动错误泄露了内网 endpoint"
    assert "secret123" not in result.message, "启动错误泄露了凭证"
    assert conversation.last_intent() is None, "失败轮不能成为下一轮的伪意图"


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


# ---------------------------------------------------------------------------
# R1 最终答复边界：一轮只记一条，且记的是用户真正看到的那条
# ---------------------------------------------------------------------------


def _handover_llm():
    """循环里先查知识库、再写最终回答；解析层永远给出一个未录入的指标。"""
    import json

    from src.llm import LLMReply, ToolCall

    class HandoverLLM:
        def __init__(self, script):
            self.script = list(script)
            self.intents: list[str] = []

        def complete_with_tools(
            self, system, messages, tools, *, model, max_tokens=2000, tool_choice="auto"
        ):
            return self.script.pop(0) if self.script else LLMReply(text="（剧本空了）")

        def complete(self, system, user, *, model, max_tokens=2000):
            if "解析器" in system:
                self.intents.append(user)
                return json.dumps(
                    {"metric": "根本不存在_audit_probe", "time": {"expr": "2026-09-25"}},
                    ensure_ascii=False,
                )
            return "普通解读。"

    return HandoverLLM(
        [
            LLMReply(
                tool_calls=[
                    ToolCall(id="c1", name="query_knowledge", arguments={"kind": "metric_list"})
                ]
            ),
            LLMReply(text="可以用的指标有：通话收入、支付金额、退款率……"),
        ]
    )


def test_快路径让路后历史里只有最终那条知识库答复():
    from datetime import date

    from src.conversation import Conversation
    from src.datasource import FixtureDataSource
    from src.kb import KnowledgeBase

    conversation = Conversation()
    result = agent.ask(
        "2026-09-25 的根本不存在_audit_probe 是多少",
        llm=_handover_llm(),
        kb=KnowledgeBase(),
        datasource=FixtureDataSource(),
        conversation=conversation,
        today=date(2026, 9, 26),
    )

    assert result.ok
    assert len(conversation.turns) == 1, "中间那次失败的取数不该单独占一行"
    turn = conversation.turns[0]
    assert turn.answer == result.message
    assert "已录入" in turn.answer, "存下去的应是知识库那句最终答复"
    assert turn.ok is True
    assert turn.sql == "", "最终答复不是取数，不能带一条失败的 SQL"


def test_同一轮两次取数调用只记一条():
    from datetime import date

    from src.conversation import Conversation
    from src.datasource import FixtureDataSource
    from src.kb import KnowledgeBase
    from src.llm import LLMReply, ToolCall
    from tests.test_pipeline import PAY_SQL, StubLLM

    class TwoCallsLLM:
        def __init__(self):
            self.script = [
                LLMReply(
                    tool_calls=[
                        ToolCall(
                            id="c1", name="query_metric",
                            arguments={"question": "2026-09-24 的支付金额"},
                        )
                    ]
                ),
                LLMReply(
                    tool_calls=[
                        ToolCall(
                            id="c2", name="query_metric",
                            arguments={"question": "2026-09-25 的支付金额"},
                        )
                    ]
                ),
                LLMReply(text="两天分别是 X 和 Y。"),
            ]
            self.inner = StubLLM(
                sql=PAY_SQL.replace("20260925", "20260924"),
                intent={"metric": "payment_amount", "time": {"expr": "2026-09-24"}},
            )

        def complete_with_tools(
            self, system, messages, tools, *, model, max_tokens=2000, tool_choice="auto"
        ):
            return self.script.pop(0) if self.script else LLMReply(text="（剧本空了）")

        def complete(self, system, user, *, model, max_tokens=2000):
            return self.inner.complete(system, user, model=model, max_tokens=max_tokens)

    conversation = Conversation()
    result = agent.ask(
        "按什么拆都行，先告诉我 2026-09-24 的支付金额",
        llm=TwoCallsLLM(),
        kb=KnowledgeBase(),
        datasource=FixtureDataSource(),
        conversation=conversation,
        today=date(2026, 9, 26),
    )

    assert result.ok, result.message
    assert len(conversation.turns) == 1, "一轮问答只该在历史里占一行"
    turn = conversation.turns[0]
    assert turn.answer == result.message
    assert turn.metric == "payment_amount"
    assert turn.sql, "最终答复来自取数，SQL 要留档"


def test_工具外层未预料异常也要留下一条最终记录(monkeypatch):
    from src import pipeline
    from src.conversation import Conversation
    from src.tools import query_metric

    def boom(*args, **kwargs):
        raise RuntimeError("模型网关超时")

    monkeypatch.setattr(query_metric, "_run_impl", boom)
    conversation = Conversation()
    result = pipeline.run("昨天的支付金额", conversation=conversation)

    assert not result.ok
    assert len(conversation.turns) == 1
    assert "取数过程中出错" in conversation.turns[0].answer
    assert conversation.turns[0].ok is False


def test_飞书直连的归因降级也要落一条带数据的记录():
    """`loop_driven=False` 时工具只能给数据 + 说明；这也是最终答复，必须记。"""
    from datetime import date

    from src import pipeline
    from src.conversation import Conversation
    from src.datasource import FixtureDataSource
    from src.kb import KnowledgeBase
    from tests.test_pipeline import StubLLM

    conversation = Conversation()
    result = pipeline.run(
        "订单为什么跌",
        llm=StubLLM(
            sql="""
SELECT sum(if(status = 'PAID', 1, 0)) AS call_orders
FROM sitindw.dwd_social_call_di
WHERE pt >= '20260912' AND pt <= '20260925'
  AND status = 'PAID'
  AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
""",
            intent={
                "metric": "call_orders",
                "time": {"expr": "2026-09-12到2026-09-25"},
                "attribution": True,
            },
        ),
        kb=KnowledgeBase(),
        datasource=FixtureDataSource(),
        conversation=conversation,
        today=date(2026, 9, 26),
    )

    assert result.ok, result.message
    assert result.attribution is True
    assert len(conversation.turns) == 1, "降级给数据也必须有一轮最终记录"
    turn = conversation.turns[0]
    assert turn.answer == result.message
    assert turn.sql, "这条通道给的是真实取数 + 说明，SQL 应留档"
    assert turn.intent.attribution is True or turn.metric
