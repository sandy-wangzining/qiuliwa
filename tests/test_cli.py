"""命令行入口的边界：起不来的时候要报"哪儿没配对"，而不是甩一个栈。

新人最常见的两种失败——`.env` 没配好、卡片文件写坏了——都发生在"还没进流水线"
的阶段。这两种错误本身信息很清楚（缺哪个键、哪个文件哪一行），如果被四十行
调用链盖住，等于把一句能读懂的话翻译成了读不懂的话。
"""

from __future__ import annotations

from src import cli
from src.kb import KnowledgeBaseError


def test_知识库读不出来时报_跑不起来_而不是甩栈(monkeypatch, capsys):
    def boom():
        raise KnowledgeBaseError("卡片文件 sitin.md 读不出来：yaml 代码块没有闭合（缺一个 ```）")

    monkeypatch.setattr(cli, "KnowledgeBase", boom)

    code = cli.main(["sitin 昨天的通话收入", "--yes"])

    captured = capsys.readouterr()
    assert code == 1, "跑不起来要返回非零退出码"
    assert "跑不起来" in captured.err
    assert "没有闭合" in captured.err, "原始错因要留着，它才是修复线索"


def test_失败的回答打到_stderr_且返回非零(capsys):
    from src.harness.loop import AgentResult

    class FakeSettings:
        datasource = "fixture"

    code = cli._report(
        AgentResult(ok=False, message="「付费率」还没有录入知识库"), FakeSettings(), dry_run=False
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "还没有录入知识库" in captured.err
    assert captured.out == "", "失败不该走 stdout，否则脚本里没法靠管道区分"


def test_dry_run_只打_sql_不执行(monkeypatch, capsys):
    """dry-run 的语义是"看一眼 SQL"，不该顺手把数查出来。"""
    from src.harness.loop import AgentResult
    from src.tools.query_metric import PipelineResult

    class FakeSettings:
        datasource = "fixture"

    raw = PipelineResult(ok=False, question="q", sql="SELECT 1 FROM t WHERE pt='20260925'")
    code = cli._report(AgentResult(ok=False, message="已取消执行。", raw=raw), FakeSettings(), dry_run=True)

    captured = capsys.readouterr()
    assert code == 0, "dry-run 拿到 SQL 就算成功——它本来就不执行"
    assert "SELECT 1" in captured.out


def test_数据源初始化失败时错误原文也要净化(monkeypatch, capsys):
    """驱动初始化异常可能带 endpoint / token，CLI 的 stderr 也是公开边界。"""
    from src import cli as cli_mod

    def boom():
        raise RuntimeError(
            "connect failed endpoint=https://service.internal token=secret123"
        )

    monkeypatch.setattr(cli_mod, "build_datasource", boom)

    code = cli_mod.main(["昨天的通话收入", "--yes"])

    captured = capsys.readouterr()
    assert code == 1
    assert "跑不起来" in captured.err
    assert "service.internal" not in captured.err, "CLI stderr 泄露了内网 endpoint"
    assert "secret123" not in captured.err, "CLI stderr 泄露了凭证"


def test_起草工具_key_没配时报_跑不起来(monkeypatch, capsys):
    """维护者用的命令行工具也要给一句人话。

    这几个入口（cli / card_draft / agent）以前各自把 build_llm 抛的异常放出去，
    provider SDK 的栈就是用户看到的全部内容——而真实含义只是"你的 .env 没配好"。
    """
    from src import card_draft
    from src.llm import LLMError

    def boom():
        raise LLMError("没有配置 LLM key。复制 .env.example 为 .env 并填 QIULIWA_LLM_API_KEY")

    monkeypatch.setattr(card_draft, "build_llm", boom)

    code = card_draft.main([])

    captured = capsys.readouterr()
    assert code == 1
    assert "跑不起来" in captured.err
    assert "QIULIWA_LLM_API_KEY" in captured.err
