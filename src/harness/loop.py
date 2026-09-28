"""agent 循环：think → act → observe。

**它只决定「调哪个能力」，不决定「怎么做」。**

工具是粗粒度的（取数、查知识库），每个工具内部有自己的确定性路径。护栏、分区检查、
口径强制注入这些约束都在工具内部，循环这一层碰不到——所以"模型权力过大导致数不准"
这件事在结构上就不可能发生。

一个关键设计：**最终回答用工具产出的原文，不让模型复述数字。**
模型看到 `beverage = 37424.34` 之后转述成"约 3.7 万"是常见行为，而取数系统里
每个数字都要经得起对账。所以工具结果标了 `is_final`，循环直接把它当最终回答；
模型那句"已完成"只是流程收尾，不进结果。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from src.harness.base import ToolContext, ToolResult
from src.harness.budget import Budget, budget_hint, count_tokens_approx
from src.harness.metrics import (
    ERR_INVALID_CALL,
    ERR_PROVIDER,
    ERR_RATE_LIMITED,
    ERR_TIMEOUT,
    ERR_UNKNOWN_TOOL,
    TR_CLIENT_CANCELLED,
    TR_FINAL_ANSWER,
    TR_PROVIDER_NO_STOP_EVENT,
    TR_TOOL_CAP_REACHED,
    TR_TOOL_EXECUTION_DISABLED,
    TR_TOOL_NOT_CALLED,
    TR_TOOL_PARSE_ERROR,
    log_summary,
    record_tool_error,
    seal,
)
from src.harness.registry import ToolRegistry
from src.llm import LLMClient, normalize_messages, public_error_text

logger = logging.getLogger(__name__)

# 看着像"要数据"的问题：带时间词或指标词。
# 命中就**强制模型第一轮必须调工具**——不让它有机会凭自己的知识作答。
# 闲聊（"你好"）不命中，照常自由回复。
#
# 归因词（为什么/原因/…）也在这里：**以前没有它们，于是「分析下什么原因」不命中、
# 不强制调工具，模型就自己编了一句反问**——用户拿到的是"你要分析哪个指标"，
# 而不是一个数。同类的「9月为什么跌」命中「跌」所以行为完全不同，这种不一致
# 本身就是 bug。
_DATA_QUESTION = re.compile(
    r"(昨天|今天|前天|明日|本周|上周|本月|上月|本季|上季|今年|去年|近\s*\d+|最近|过去\s*\d+|"
    r"\d{4}\s*[-/年]\s*\d{1,2}|"
    r"率|数|量|多少|金额|收入|花费|占比|趋势|排名|top|排名|涨|跌|对比|环比|同比|"
    r"为什么|为何|原因|归因|怎么回事|导致)",
    re.IGNORECASE,
)

# 归因类问题：问的是"某个指标为什么变"。
# **故意比 _DATA_QUESTION 窄**——"有哪些表"也含疑问词，但那是查结构（该走
# query_knowledge），把它当成归因会把用户的问题硬塞给取数工具。
_ATTRIBUTION = re.compile(r"为什么|为何|原因|归因|怎么回事|导致", re.IGNORECASE)

# 这些终止原因意味着"这一轮没能给出用户要的东西"，即使有句可读的话也不是答案。
# ok 的含义是「用户要的东西拿到了吗」，不是「有没有话可说」——命令行要靠它决定
# 退出码，网页要靠它决定按错误样式渲染。
_NO_ANSWER_REASONS = frozenset(
    {
        TR_PROVIDER_NO_STOP_EVENT,
        TR_CLIENT_CANCELLED,
        TR_TOOL_PARSE_ERROR,
        TR_TOOL_NOT_CALLED,
    }
)

SYSTEM_ATTRIBUTION = """你是 qiuliwa 取数助手。这一轮用户在问**某个指标为什么变**，
分析报告**由你写**——工具只给你数据。

规则：
1. **不要回复"已完成"。** 工具返回的是数据，不是成品回答；报告要你来写。
2. **先看数据，不够就继续调工具要别的切片。** 想拆哪个维度就直接问
   （「2026年9月各产品的通话订单数」），想换一段时间也一样。工具会告诉你
   这张卡片**还能按哪些维度拆**，以及本轮还能调几次。
3. 数据够了，就**按工具第一次给你的那份模板写报告**，把报告作为你的最终回复。
4. **任何时候都不要自己编数字。** 数字只能来自工具返回的结果。
5. 报告里要写清：你比的是哪两期、每期各覆盖几天、以及结论的依据是哪个维度。
6. 数据确实答不了用户的问题时，如实说清答不了、还缺什么——但**先把它答得了的那部分
   答完**（比如"总量这 6 天是这样，按产品拆是这几个"，再说明因果还需要什么数据）。
7. **别重复查同一个口径**：已经拿到某个切片（同一指标、同一区间、同一分组）就别再问一遍，
   每次查询都要真扫一遍分区、是真金白银。
8. **别拆分刷屏**：不要为了绕开行数上限，把一次查询拆成很多小查询去凑明细
   （照思语 `knowledge_chat/prompts.py` 的那条）。要的是结论，不是把明细搬回来。"""

SYSTEM = """你是 qiuliwa 取数助手。你可以调用工具来完成任务。

规则：
1. 一次只解决用户当前问的一件事。
2. **工具会自己完成全部工作，并给出给用户看的完整回答。**
   工具成功后你不需要复述数字、不需要重新组织、不需要补充解释——
   直接回复「已完成」或一句话收尾即可。数字以工具返回的为准。
3. 如果工具失败了，看它的报错决定：换一个工具重试，或者把原因如实转告用户。
4. **任何时候都不要自己编数字。** 数据只能来自工具返回。
5. 用户问结构（有哪些表、某张表有哪些字段、有哪些指标）用 query_knowledge；
   用户要具体数值用 query_metric。
6. **知识库里没有的指标，就如实说"还没录入"，并说清需要谁确认口径。**
   绝不凭自己的知识推测它的算法或给出数字——用户会拿这个数字做决策。"""


@dataclass
class AgentResult:
    ok: bool
    message: str  # 给用户看的最终回答
    rounds: int = 0
    tool_calls: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    raw: Any = None  # 最后一个"终局工具"的原始产物（取数工具放 PipelineResult）
    steps: list[str] = field(default_factory=list)


def run(
    question: str,
    *,
    registry: ToolRegistry,
    ctx: ToolContext,
    llm: LLMClient,
    model: str,
    budget: Budget | None = None,
    max_tokens: int = 2000,
) -> AgentResult:
    """跑一轮 agent。"""
    budget = budget or Budget()
    specs = registry.build_specs()
    # 归因那一轮的契约**不一样**：工具只回数据，报告由**模型写**（照思语的做法）。
    # 所以两件事要跟着变：①放宽"同一工具最多调几次"——思语把"查哪些切片"交给模型，
    # 它的上限是 50 次，而默认的 4 次连"按每个维度各看一次"都不够；
    # ②最终回答优先用模型写的那段，而不是最后一条工具消息（见本函数末尾）。
    attribution_turn = _looks_like_attribution(question)
    tool_cap = (
        budget.attribution_tool_calls if attribution_turn else budget.max_tool_calls_per_tool
    )
    # 告诉工具"这一轮是归因轮"：模型随后拆的每个切片都算归因的一部分，
    # 都要回数据而不是成品回答（`ctx` 是这一轮的对象，run() 每轮调一次）
    ctx.attribution_mode = attribution_turn
    if not specs:
        return AgentResult(ok=False, message="没有可用的工具", metrics=seal(budget_metrics(budget), TR_TOOL_EXECUTION_DISABLED))

    messages: list[dict[str, Any]] = [{"role": "user", "content": question}]
    steps: list[str] = []
    final_message = ""  # 终局工具（is_final）的产物——优先用它
    final_raw: Any = None
    # 任何工具的原话。工具没成终局（失败、被取消）时也要留着：
    # 否则模型会把「已取消执行」复述成「抱歉，这次查询被取消了，需要我重新查吗？」，
    # 而工具原文里带着生成的 SQL 和真实错因，比复述有用得多。
    last_tool_message = ""
    last_tool_raw: Any = None
    last_failed = False  # 最后一个工具是不是失败了
    # 最后一个「有产物」的成功工具。单独记是因为：模型可能先查数（成功、带 PipelineResult）、
    # 再顺手查个表结构（成功但 raw 是 None）——只看最后一次会把图表和数据集冲掉。
    best_raw: Any = None
    called: list[str] = []
    reply_text = ""
    # 模型连续给出"参数不是合法 JSON"的工具调用的轮数。这不是偶发失误而是
    # provider/模型的问题，重试多少次都一样——用终止原因把它标出来，
    # 而不是把步数预算耗光之后报一个含糊的 step_budget_reached。
    invalid_call_rounds = 0

    def note(text: str) -> None:
        steps.append(text)
        ctx.note("agent", text)

    while True:
        # 客户端走人（网页关了、请求断了）就别接着烧钱：LLM 调用和
        # MaxCompute 扫描量都是真金白银，用户已经不在等了。
        if ctx.cancelled():
            note("客户端已断开，停止本轮")
            reply_text = "已取消（客户端断开连接）。"
            termination = TR_CLIENT_CANCELLED
            break

        budget.count_step()
        reason = budget.exceeded()
        if reason:
            # 预算到了不是硬切——让模型基于已有信息收尾，体验比抛异常好
            note(f"预算已达上限（{reason}），要求基于已有信息收尾")
            reply_text = _ask_final(llm, model, messages, budget_hint(reason), max_tokens)
            termination = reason
            break

        # 第一轮且看着像要数据 → 强制调工具。
        # 这是把"不许编"从 prompt 约束升级成代码约束：模型连跳过工具的机会都没有。
        force = not called and _looks_like_data_question(question)
        round_specs = specs
        if not called and _looks_like_attribution(question):
            # force 只保证"调了**某个**工具"——模型可能去挑 query_knowledge，
            # 用户得到一段指标清单，而"答非所问"在界面上是看不出来的。
            # 归因类问题只有取数工具能给答案，所以这一轮把可选工具收窄掉：
            # 只剩一个时，tool_choice="required" 才真的等价于"必须调它"。
            narrowed = [spec for spec in specs if spec.get("name") == "query_metric"]
            round_specs = narrowed or specs
        try:
            reply = llm.complete_with_tools(
                # 归因那一轮的契约是反的：工具回数据、模型写回答。
                # 用通用提示词里的「工具会自己完成全部工作…直接回复已完成」会把模型教坏——
                # 实测它查一次就收尾，报告写成"数据不足以下结论"。
                SYSTEM_ATTRIBUTION if attribution_turn else SYSTEM,
                messages,
                round_specs,
                model=model,
                max_tokens=max_tokens,
                tool_choice="required" if force else "auto",
            )
        except Exception as e:  # noqa: BLE001 — provider 的异常类型各家 SDK 都不一样
            # provider 调用本身失败（网关不通、超时、限流、key 错）。
            #
            # 必须在这里兜住：网页那条路外面还有一层兜底，**命令行没有**——以前
            # provider 客户端的栈会直接甩到用户脸上，四十行 traceback 里没有一个字
            # 说明"为什么没数"。这里只记一行警告（这类是运维问题，不是代码 bug，
            # 打整栈只是噪音），把错误类型记进治理桶，然后如实告诉用户。
            logger.warning(
                "模型调用失败 type=%s err=%s", type(e).__name__, str(e)[:300]
            )
            record_tool_error(ctx.metrics, _provider_error_type(e), "llm")
            note(f"模型调用失败：{str(e)[:120]}")
            # 不自己补句号：provider 的文案自带标点，补了会变成"Connection error.。"
            # public_error_text 会抹掉密钥形态的片段：鉴权错误的原文里可能回显 key，
            # 而这句话会进 SSE、进会话历史、可能被转发出去
            reply_text = (
                f"模型服务调用失败：{public_error_text(e)}（{type(e).__name__}）"
                f"请稍后重试；如果一直失败，检查 provider 的 base_url / key / 网络。"
            )
            termination = TR_PROVIDER_NO_STOP_EVENT
            break
        budget.count_tokens(count_tokens_approx(reply.text))

        if not reply.wants_tools:
            if not reply.text.strip() and not called and not final_message:
                # provider 返回了空内容（网关截断、内容过滤、上游超时都可能这样）。
                # 以前这会被记成 final_answer、给用户一句"没有拿到结果。"
                # —— 排障时完全看不出是模型没吐东西。
                termination = TR_PROVIDER_NO_STOP_EVENT
                reply_text = "模型没有返回任何内容，请重试；如果一直这样，请联系维护者看 provider 日志。"
                break
            if force:
                # 强制了还不调工具（provider 不认 tool_choice、或网关降级/限流时会这样）。
                #
                # **它写的话不能当答案**：这一轮一次取数都没发生，里面的数字全是模型
                # 凭印象编的，而界面上看起来和真查到的没有任何区别——那正是这套系统
                # 从结构上要消灭的东西。原文只进日志，给用户的是一句如实说明。
                logger.warning(
                    "已强制调用工具但模型仍未调用 provider=%s 被丢弃的文本=%r",
                    type(llm).__name__,
                    (reply.text or "")[:300],
                )
                record_tool_error(ctx.metrics, TR_TOOL_NOT_CALLED, "llm")
                termination = TR_TOOL_NOT_CALLED
                reply_text = (
                    "这一轮没能调用取数工具（模型没有按要求调用），所以没有数字可给。"
                    "请重试；如果一直这样，说明当前模型服务不支持强制工具调用，请联系维护者。"
                )
                break
            reply_text = reply.text or reply_text
            termination = TR_FINAL_ANSWER
            break

        messages.append(
            {"role": "assistant", "content": reply.text, "tool_calls": reply.tool_calls}
        )
        round_had_valid_call = False
        for call in reply.tool_calls:
            # 参数不是合法 JSON：provider 客户端把它收在 __raw__ 里送过来。
            # 当成"调用不合法"回灌给模型让它重写，而不是拿一个空参数去执行工具。
            if set(call.arguments or {}) == {"__raw__"}:
                record_tool_error(ctx.metrics, ERR_INVALID_CALL, call.name)
                messages.append(
                    _tool_message(
                        call.id,
                        call.name,
                        "你给的参数不是合法的 JSON，没法执行。请用合法的 JSON 参数重新调用这个工具。",
                    )
                )
                continue
            round_had_valid_call = True
            entry = registry.get(call.name)
            if entry is None:
                record_tool_error(ctx.metrics, ERR_UNKNOWN_TOOL, call.name)
                messages.append(
                    _tool_message(call.id, call.name, f"没有名为 {call.name} 的工具")
                )
                continue
            cap = budget.tool_exceeded(call.name, limit=tool_cap)
            if cap and entry.counts_in_cap:
                record_tool_error(ctx.metrics, TR_TOOL_CAP_REACHED, call.name)
                messages.append(
                    _tool_message(call.id, call.name, budget_hint(cap))
                )
                continue

            note(f"调用 {call.name}")
            called.append(call.name)
            if entry.counts_in_cap:
                budget.count_tool_call(call.name)
            result = _safe_run(entry.tool, call.arguments, ctx)
            if not result.ok and result.error_type:
                record_tool_error(ctx.metrics, result.error_type, call.name)
            if entry.emits_record:
                ctx.metrics["tool_calls_total"] = int(ctx.metrics.get("tool_calls_total", 0)) + 1
            budget.count_tokens(count_tokens_approx(result.message))

            last_tool_message = result.message
            last_tool_raw = result.raw
            last_failed = not result.ok
            if result.ok:
                if result.raw is not None:
                    best_raw = result.raw
                if result.is_final:
                    final_message = result.message
                    final_raw = result.raw

            messages.append(_tool_message(call.id, call.name, result.message))

        if round_had_valid_call:
            invalid_call_rounds = 0
        else:
            invalid_call_rounds += 1
            if invalid_call_rounds >= 2:
                note("模型连续给出无法解析的工具参数，停止本轮")
                termination = TR_TOOL_PARSE_ERROR
                reply_text = (
                    "模型连续两次给出的工具调用参数都不是合法 JSON，本轮没法继续。"
                    "请重试；如果反复出现，检查一下 provider 的工具调用输出格式。"
                )
                break

    # 用 ctx.metrics 这同一个 dict：错误分桶是在执行过程中写进去的，
    # 换一个新建的 dict 会把它们丢掉（治理大盘上就看不到工具错误了）
    metrics = ctx.metrics
    metrics.update(budget_metrics(budget))
    seal(metrics, termination)
    # 耗时取真实值：以前这里不传，摘要里永远打 elapsed_ms=0——排障时看到 0
    # 会以为"这一轮没花时间"。
    log_summary(metrics, question=question, elapsed_ms=int(budget.elapsed_seconds * 1000))

    # 最终回答一律优先用工具原文——模型复述数字有改写风险，取数系统不能接受。
    #
    # 判据是「最后发生了什么」，不是「有没有成功过」：
    #   最后一次调用失败 → 那就是刚刚发生的事，照实说（否则用户在拿到数之前
    #     先看到一个更早的知识库列表，会以为数已经给了）
    #   否则 → 用最后一个终局工具的产物；没有就用最后一条工具原话；再没有才用模型的话
    # 归因那一轮：工具只回数据，报告由模型写 → 模型那段话就是答案，
    # 不能用最后一条工具消息盖掉它（那样用户拿到的是一堆表，没有结论）。
    #
    # **但终局工具优先**：卡片不支持归因时工具会走普通路径、给出 `is_final` 的回答
    # （比如"多表卡片没有可拆维度，先给你趋势"），那时模型后面那句收尾话不是答案；
    # 少了 `not final_message` 这个条件，用户会看到一句"（剧本空了）"式的废话。
    model_wrote_answer = bool(
        attribution_turn and called and not final_message and reply_text.strip()
    )

    if called and last_failed:
        message = last_tool_message
        ok = False
        # 最后一次工具没有产物（失败通常就没有），但**前面成功取到的数据集不该跟着消失**：
        # raw 为 None 会让网页那条路丢掉图表/数据表/SQL，用户连"之前查到的数"都看不到。
        raw = last_tool_raw if last_tool_raw is not None else best_raw
    elif model_wrote_answer:
        message = reply_text
        ok = termination not in _NO_ANSWER_REASONS
        raw = final_raw if final_raw is not None else best_raw
    else:
        message = final_message or last_tool_message or reply_text or "没有拿到结果。"
        # ok 的含义是「用户要的东西拿到了吗」，不是「有没有话可说」。
        # 工具失败时仍有可读的消息（工具原话），但那是失败——命令行该返回非零退出码，
        # 网页该按错误样式渲染。别把失败说成成功。
        #
        # "模型没吐内容 / 客户端断开 / 参数解析不出来"这三种情况即使有句提示文案
        # 也不是答案；反过来，如果终局工具**在此之前**已经把数拿到了（比如用户在
        # 出数之后才关页面），那就算拿到了。
        ok = bool(final_message) or (
            termination not in _NO_ANSWER_REASONS and not called and bool(reply_text)
        )
        raw = final_raw if final_raw is not None else best_raw

    return AgentResult(
        ok=ok,
        message=message,
        rounds=budget.steps,
        tool_calls=called,
        metrics=metrics,
        raw=raw,
        steps=steps,
    )


def _looks_like_data_question(question: str) -> bool:
    """像"要一个数字"的问题。

    判据故意宽：宁可多强制一次工具调用（多花一次 LLM 钱），也不能漏掉一个
    可能被模型凭知识作答的数据问题（那是错的数字，用户看不出来）。
    """
    return bool(_DATA_QUESTION.search(question or ""))


def _looks_like_attribution(question: str) -> bool:
    """像"问某个指标为什么变"的问题——这种问题只有取数工具能答，工具集要收窄。

    判据比 `_looks_like_data_question` **窄**：那个管"要不要强制调工具"（宽一点
    只是多花一次调用钱），这个管"让不让模型挑工具"（宽了会把查结构的问题
    硬塞给取数工具）。
    """
    return bool(_ATTRIBUTION.search(question or ""))


def _provider_error_type(exc: Exception) -> str:
    """把 provider 的异常归类到治理桶里。看类型名就够了——不 import 各家 SDK。"""
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return ERR_TIMEOUT
    if "ratelimit" in name or "rate_limit" in name:
        return ERR_RATE_LIMITED
    return ERR_PROVIDER


def _tool_message(call_id: str, name: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "name": name, "content": content}


def _safe_run(tool, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """工具抛异常也要变成一条工具结果，不能让整轮崩掉。"""
    try:
        return tool.run(arguments or {}, ctx)
    except Exception as e:
        logger.exception("工具执行抛异常")
        return ToolResult(
            ok=False, message=f"工具执行出错：{e}", error_type="tool_failed"
        )


def _ask_final(
    llm: LLMClient, model: str, messages: list[dict[str, Any]], hint: str, max_tokens: int
) -> str:
    """预算耗尽后不带工具再问一次，让模型基于已有信息收尾。"""
    try:
        payload = normalize_messages(messages) + [{"role": "user", "content": hint}]
        reply = llm.complete_with_tools(SYSTEM, payload, [], model=model, max_tokens=max_tokens)
        return reply.text
    except Exception as e:  # noqa: BLE001
        logger.warning("收尾调用失败：%s", e)
        return ""


def budget_metrics(budget: Budget) -> dict[str, Any]:
    return {
        "rounds": budget.steps,
        "elapsed_seconds": round(budget.elapsed_seconds, 2),
        "dialogue_tokens": budget.dialogue_tokens,
        "tool_call_counts": dict(budget.tool_calls),
    }


__all__ = ["TR_CLIENT_CANCELLED", "TR_TOOL_PARSE_ERROR", "AgentResult", "Budget", "run"]
