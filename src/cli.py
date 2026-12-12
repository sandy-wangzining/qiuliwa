"""命令行入口。

M1 阶段的形态要求：**把生成的 SQL 打出来让你确认后再执行**。
自助取数场景没有人在旁边盯着，早期先保留这一步人工确认，用来建立对生成质量的信心。
跑顺之后再用 --yes 关掉。

不给问题就进交互模式，可以**接着上一轮问**：

    $ python -m src.cli
    > sitin 昨天各产品的通话收入
      …（出数出图）
    > 近7天呢
      …（继承指标和维度，只改时间）
    > 换成投放花费
      …（继承时间，换指标）
    > /new            # 忘掉上文
    > /exit

用法：
    python -m src.cli "sitin 昨天的通话收入"
    python -m src.cli "近7天呢" --yes           # 单次模式，不带上下文
    python -m src.cli --dry-run                 # 交互模式，只看 SQL 不执行
"""

from __future__ import annotations

import argparse
import sys

# Windows 上 sys.stdin 默认按 GBK + surrogateescape 解码，而管道/重定向送来的是
# UTF-8 字节（printf、echo、`cat 问题.txt |`）。GBK 解 UTF-8 会把非法字节变成孤立
# 代理字符（\udc8b 之类），这些字符再编码发给 LLM 时直接抛
# "surrogates not allowed"，而且报错信息完全看不出是编码问题。
#
# 只在**非终端**（管道/重定向）时改成 UTF-8：终端里用户敲的中文确实是 GBK 字节，
# 改成 UTF-8 反而会乱码。
# hasattr 是必要的：把 stdin/stdout 换成别的对象的场合（pytest、Jupyter、
# 进程内调用）那个对象不一定有 reconfigure，缺了它整个模块导入就炸，
# 而这行只是为了让管道送进来的 UTF-8 别被 GBK 解成乱码——不是关键路径。
# **顺序是 hasattr 在前**：上面那段注释自己点名的场景（`sys.stdin is None`，
# 见 pythonw / 无控制台环境）恰恰会在 `None.isatty()` 上炸——而它写在前面，
# 等于注释防的是一个自己没防住的场景。
if hasattr(sys.stdin, "reconfigure") and not sys.stdin.isatty():
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from src import agent, notify, pipeline
from src.config import load_settings
from src.conversation import Conversation
from src.datasource import build_datasource
from src.kb import KnowledgeBase
from src.llm import public_error_text


def _make_approver(auto_yes: bool):
    if auto_yes:
        return None

    def _ask(sql: str) -> bool:
        print("\n将要执行的 SQL：")
        print("-" * 68)
        print(sql)
        print("-" * 68)
        try:
            answer = input("执行吗？[y/N] ").strip().lower()
        except EOFError:
            return False
        except KeyboardInterrupt:
            # 在确认处按 Ctrl-C 是"这条我不想跑"最自然的表达，不该甩一整条栈
            # （`main` 的 `except Exception` 也抓不到 KeyboardInterrupt）
            print()
            return False
        return answer in ("y", "yes")

    return _ask


def _report(result, settings, dry_run: bool) -> int:
    """打印一轮的结果。

    agent 的最终回答已经是给用户看的完整文本（来自工具原文），直接打。
    如果这一轮走的是取数，raw 里还有 PipelineResult，可以额外打出 SQL、行数、图表路径。
    """
    metric_result = result.raw if isinstance(result.raw, pipeline.PipelineResult) else None

    if dry_run and metric_result is not None and metric_result.sql:
        print(metric_result.sql)
        return 0
    if not result.ok:
        print(f"\n{result.message}", file=sys.stderr)
        return 1

    print(f"\n{result.message}\n")
    if metric_result is not None:
        if metric_result.card is not None:
            # 口径与来源跟着数字走：命令行用户拿到的通常只有这段输出，
            # 没有网页上的口径卡片可看。
            print(f"口径：{metric_result.card.definition}")
            print(f"来源表：{' + '.join(metric_result.card.tables)}")
        if metric_result.result:
            print(metric_result.result.sql)
            print(f"\n（{metric_result.result.row_count} 行，数据源 {settings.datasource}）")
        if metric_result.html_path:
            print(f"\n图表：{metric_result.html_path}")
    return 0


def _interactive(args, settings, approver) -> int:
    """交互模式：可以接着上一轮问。"""
    kb = KnowledgeBase()
    datasource = build_datasource()
    # 命令行只跑一个会话，直接持有对象，不用 ConversationStore（那是给多会话的入口用的）
    conversation = Conversation()

    print("qiuliwa 交互模式。接着上一轮问就行，/new 忘掉上文，/exit 退出。")
    print("可以要数字（昨天各渠道投放花费），也可以问结构（某张表有哪些字段）。")
    print("（会话 id 只在本进程内有效）")
    # 退出码取**最后一轮**的结果：一次性模式（`cli.py "问题"`）失败时返回 1，
    # 交互模式却恒返回 0——同一个程序两套语义，写脚本的人会踩。
    last_code = 0
    while True:
        try:
            question = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return last_code
        if not question:
            continue
        if question in ("/exit", "/quit", "exit", "quit"):
            return last_code
        if question == "/new":
            conversation.reset()
            print("已开新会话，上一轮的指标/时间/维度都不会被继承")
            continue

        def emit(step: str, message: str) -> None:
            if args.show_steps:
                print(f"  [{step}] {message}")

        try:
            result = agent.ask(
                question,
                kb=kb,
                datasource=datasource,
                emit=emit,
                approve=approver,
                conversation=conversation,
                source="cli",
                # 默认与网页一样走受限参数编译；`QIULIWA_LEGACY_SQL=1` 回退旧路径。
                structured=not settings.legacy_sql,
            )
        except Exception as e:  # noqa: BLE001 — 一轮出错不该把整个交互会话带走
            print(f"\n这一轮出错：{public_error_text(e)}", file=sys.stderr)
            continue
        last_code = _report(result, settings, args.dry_run)
        metric = result.raw if isinstance(result.raw, pipeline.PipelineResult) else None
        if metric is not None and metric.is_followup:
            print("（这一轮接着上一轮问的）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="qiuliwa 自助取数")
    parser.add_argument("question", nargs="?", default="", help="自然语言问题；不传则进交互模式")
    parser.add_argument("--yes", "-y", action="store_true", help="不确认，直接执行")
    parser.add_argument("--dry-run", action="store_true", help="只生成 SQL，不执行")
    parser.add_argument("--show-steps", action="store_true", help="打印每一步的中间产物")
    args = parser.parse_args(argv)

    settings = load_settings()
    if args.dry_run:
        # dry-run 停在生成环节，用一个永远拒绝的执行钩子实现
        def approver(_sql: str) -> bool:
            return False
    else:
        approver = _make_approver(args.yes)

    # 命令行跑完就退出，而通知是在守护线程里发的——不在这儿等一等，
    # 进程一退线程就被杀，通知静默丢失（网页端长驻，没这个问题）
    try:
        if not args.question:
            return _interactive(args, settings, approver)

        def emit(step: str, message: str) -> None:
            if args.show_steps:
                print(f"  [{step}] {message}")

        result = agent.ask(
            args.question,
            kb=KnowledgeBase(),
            datasource=build_datasource(),
            emit=emit,
            approve=approver,
            source="cli",
            structured=not settings.legacy_sql,
        )
        return _report(result, settings, args.dry_run)
    # 这里是命令行的最后一道网：知识库读不出来（卡片写坏了）、数据源建不起来
    # （.env 少配了 MC 项目/endpoint）这类问题都落在这儿。
    # 它们都有可读的原始错误信息，只是以前会被一个栈盖住——用户要的是
    # "哪儿没配对"，不是四十行调用链。
    except Exception as e:  # noqa: BLE001
        print(f"\n跑不起来：{public_error_text(e)}", file=sys.stderr)
        return 1
    finally:
        notify.flush()


if __name__ == "__main__":
    raise SystemExit(main())
