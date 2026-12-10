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

import json
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Any

from src import attribution, report_check
from src.harness.base import ToolContext, ToolResult
from src.harness.budget import Budget, budget_hint, count_tokens_approx
from src.harness.metrics import (
    ERR_INVALID_CALL,
    ERR_PROVIDER,
    ERR_RATE_LIMITED,
    ERR_TIMEOUT,
    ERR_TOOL_CAP,
    ERR_TOOL_FAILED,
    ERR_UNKNOWN_TOOL,
    M_ATTRIBUTION_MENU,
    M_ATTRIBUTION_ROWS,
    M_ATTRIBUTION_SLICES,
    M_REPORT_HEALTH_ISSUES,
    M_REPORT_NUMBERS_UNCHECKED,
    TR_CLIENT_CANCELLED,
    TR_FINAL_ANSWER,
    TR_PROVIDER_NO_STOP_EVENT,
    TR_REPEAT_DETECTED,
    TR_TIME_BUDGET_REACHED,
    TR_TOOL_EXECUTION_DISABLED,
    TR_TOOL_NOT_CALLED,
    TR_TOOL_PARSE_ERROR,
    log_summary,
    record_tool_error,
    seal,
)
from src.harness.registry import ToolRegistry, record_tool_call
from src.llm import LLMClient, normalize_messages, public_error_text, sdk_api_error_text
from src.budgeted_llm import ModelCallCancelled, ModelDeadlineExceeded, with_budget
# 归因轮只留给取数工具。名字从工具模块取，**不写字面量**——写死的话工具一改名，
# 收窄就会静默失效，而失效的表现是"模型挑了知识库工具、用户拿到一段指标清单"，
# 界面上完全看不出异常。
from src.tools.query_metric import NAME as QUERY_METRIC_TOOL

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
    r"率|数|量|多少|金额|收入|花费|占比|趋势|排名|top|涨|跌|对比|环比|同比|"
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
        TR_TIME_BUDGET_REACHED,
        TR_TOOL_PARSE_ERROR,
        TR_TOOL_NOT_CALLED,
        # 打转被中止：这一轮是在"重复同一个口径"，除非之前已经取到过终局产物，
        # 否则用户要的东西没拿到
        TR_REPEAT_DETECTED,
    }
)

#: 同一个（工具名 + 参数）连续被要求调用几次就认定"在原地打转"并停止本轮。
#: 3 次而不是 2 次：模型偶发重复一次是常见的（它可能没看清上一条结果），
#: 连问三次同一件事则一定是策略卡住了，再放就是白扫分区。
_MAX_REPEAT_STREAK = 3

#: 归因轮给了报告多少输出空间。普通取数那句解读是一两行，2000 绰绰有余；
#: 但归因的报告要写五段、还可能带好几张维度表——2000 会在半句话上截断。
#: 实测：拆了 7 个切片的一轮，报告写到「四、洞察发现」就被切了，末尾停在
#: "且降幅由 09-19"——用户拿到一份没有结论的残稿。
#: 中间那些只吐一个工具调用的轮次用不到这么多，但输出上限本来就是"最多给多少"。
# 归因报告是这一轮最长的输出，而且**思考模型的 reasoning 也算在 max_tokens 里**：
# 实测 deepseek-v4-pro 用 4000 预算时 reasoning 吃掉 4000、正文为空（finish_reason=length），
# 上层只看到"模型没写出结论"。8000 起步，客户端在截断时还会再翻倍重试一次。
_ATTRIBUTION_MAX_TOKENS = 8000

_ATTRIBUTION_RULES = """你是 qiuliwa 取数助手。这一轮用户在问**某个指标为什么变**，
分析报告**由你写**——工具只给你数据。

规则：
1. **不要回复"已完成"。** 工具返回的是数据，不是成品回答；报告要你来写。
2. **先看数据，不够就继续调工具要别的切片。** 想拆哪个维度就直接问
   （「2026年9月各产品的通话订单数」），想换一段时间也一样。工具会告诉你
   这张卡片**还能按哪些维度拆**、**本轮已经查过哪些、还剩哪些没查**。
   **写「维度拆解」那一节之前必须真的查过至少一个维度**——一个都没查就别写这一节，
   更不许写「无法拆解」：那是没查，不是查不到。
3. 数据够了，就**按下面那份格式写报告**，把报告作为你的最终回复。
4. **任何时候都不要自己编数字。** 数字只能来自工具返回的结果。
5. 报告里要写清：你比的是哪两期、每期各覆盖几天、以及结论的依据是哪个维度。
6. 数据确实答不了用户的问题时，如实说清答不了、还缺什么——但**先把它答得了的那部分
   答完**（比如"总量这 6 天是这样，按产品拆是这几个"，再说明因果还需要什么数据）。
7. **别重复查同一个口径**：已经拿到某个切片（同一指标、同一区间、同一分组）就别再问一遍，
   每次查询都要真扫一遍分区、是真金白银。
8. **别拆分刷屏**：不要为了绕开行数上限，把一次查询拆成很多小查询去凑明细
   （照思语 `knowledge_chat/prompts.py` 的那条）。要的是结论，不是把明细搬回来。"""

# **报告格式在这一轮的系统提示词里，不在工具结果里**——照思语：它的格式要么在
# `data_insight/prompt.py:33`「## 输出格式（Markdown）」、要么在 `SKILL.md` 的
# 「输出格式规范」里，两处都在这一轮的开头给模型，从不追加在取数结果后面。
# （挂在工具结果上的副作用见 `attribution.REPORT_SPEC` 上面那段注释。）
SYSTEM_ATTRIBUTION = _ATTRIBUTION_RULES + "\n\n" + attribution.REPORT_SPEC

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
   绝不凭自己的知识推测它的算法或给出数字——用户会拿这个数字做决策。
7. **没有历史上下文时不要说「你上一句/上一轮」**；直接问缺的指标、时间或维度。"""


@dataclass
class AgentResult:
    ok: bool
    message: str  # 给用户看的最终回答
    rounds: int = 0
    tool_calls: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    raw: Any = None  # 最后一个"终局工具"的原始产物（取数工具放 PipelineResult）
    steps: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _FinalState:
    """终局选择的全部输入。**纯数据**——让那个函数能被穷举测试。"""

    # **是列表不是 bool**：真正传进来的是"这一轮调过哪些工具"（用它的地方都是真值判断，
    # 但注解写成 bool 是错的——外部评审跑 mypy 时照出来了）
    called: list[str]
    last_failed: bool
    last_tool_message: str
    last_tool_raw: Any
    best_raw: Any
    final_message: str
    final_raw: Any
    final_tool: str
    attribution_turn: bool
    reply_text: str
    termination: str


def select_final_answer(state: _FinalState) -> tuple[str, bool, Any, str]:
    """从「这一轮发生了什么」选出给用户的最终回答：`(message, ok, raw, kind)`。

    `kind`（`tool_failure` / `model_report` / `tool_answer`）交给调用方，用来决定
    **要不要再做归因报告的两道体检**——那一步会写 `ctx.metrics`，所以留在函数外，
    这个函数要保持纯的。

    **它决定的是整条链路最危险的一件事**：用户拿到的是数、是一句失败原因、
    还是一份报告。以前这段长在 `run()` 的循环体后面，条件互相牵制（`best_raw` /
    `attribution_turn` / `not final_message` / `metric_final`…），每修一次 bug 就多一个
    条件。抽出来配真值表之后，改它时能一眼看出动了哪一格。

    判据是「**最后发生了什么**」，不是「有没有成功过」——每一段的理由见下。
    """
    # **终局必须来自取数工具**：`query_knowledge` 也是 `is_final`（对它来说是对的
    # ——产出就是完整回答），于是模型在归因轮里顺手查一次表结构，那一句就会**顶掉**
    # 它随后写的整份报告：十几个切片真扫过分区、钱已经花了，而用户拿到的是一句
    # "知识库里共 N 张表……"，界面上完全看不出异常。
    # 判据是**工具名**而不是探 `raw` 上有没有某个属性名——属性改名时 `hasattr`
    # 不会报错，只会静默地不再收窄。
    metric_final = state.final_tool == QUERY_METRIC_TOOL
    model_wrote_answer = bool(
        state.attribution_turn
        and state.called
        and not (state.final_message and metric_final)
        and state.reply_text.strip()
        and state.termination not in {TR_TIME_BUDGET_REACHED, TR_CLIENT_CANCELLED}
    )

    # 归因轮里，模型写的报告优先于"最后一次工具失败"——但只在**这一轮真取到数**时。
    # 判据是 `best_raw`（有工具成功过才有值）：
    #   取到过数、最后一次切片被拒 → 模型是在看到那次失败之后写的报告（失败信息就在
    #     对话里，报告里已交代过），再拿那句失败话术把整份报告盖掉，用户既看不到报告、
    #     也看不到前面几条真金白银查出来的结论。一次被拒的试探不该否掉整轮。
    #   一次都没成 → 报告是从零写出来的，没有依据；这时那句"不支持按 X 拆，可拆维度
    #     是…"才是用户唯一有用的东西（`best_raw` 也兜住了"卡片没可拆维度→走普通路径
    #     给趋势"那种正常的 is_final）。
    # 更早的一版是纯粹"看最后发生了什么"，于是一个更早**真取到数**的产物会被后面一次
    # 无关查询的失败顶掉——那既是答非所问，也把已经花掉的扫描量白扔了。
    if state.called and state.last_failed and state.best_raw is None:
        # 最后一次工具没有产物（失败通常就没有），但**前面成功取到的数据集不该跟着
        # 消失**：raw 为 None 会让网页那条路丢掉图表/数据表/SQL。
        raw = state.last_tool_raw if state.last_tool_raw is not None else state.best_raw
        return state.last_tool_message, False, raw, "tool_failure"

    if model_wrote_answer:
        raw = state.final_raw if state.final_raw is not None else state.best_raw
        return state.reply_text, state.termination not in _NO_ANSWER_REASONS, raw, "model_report"

    # 剩下的路径：终局工具优先，其次最后一条工具原话，再没有才用模型的话。
    # **归因轮次的工具消息是给模型看的材料**（报告模板占位符、维度菜单、内部 SQL），
    # 不是给用户的回答——绝不能像普通路径那样拿它兜底。走到这里就说明模型没写出报告，
    # 如实说没成，而不是把材料糊上去（用户会把它当成一份报告来读）。
    fallback = state.final_message or ("" if state.attribution_turn else state.last_tool_message)
    message = fallback or state.reply_text or (
        "这一轮没能生成分析报告：模型没有输出正文（数据已经查到了）。"
        "最常见的原因是思考模型把输出预算全花在推理上（finish_reason=length）——"
        "重试一次；还不行就换一个非思考模型跑归因，或调大归因的 token 预算。"
    )
    # ok 的含义是「用户要的东西拿到了吗」，不是「有没有话可说」：工具失败时仍有可读的
    # 消息（工具原话），但那是失败——命令行该返回非零退出码，网页该按错误样式渲染。
    # "模型没吐内容 / 客户端断开 / 参数解析不出来"这三种情况即使有句提示文案也不是答案；
    # 反过来，如果终局工具**在此之前**已经把数拿到了（比如用户出数之后才关页面），
    # 那就算拿到了。
    ok = bool(state.final_message) or (
        state.termination not in _NO_ANSWER_REASONS
        and not state.called
        and bool(state.reply_text)
    )
    raw = state.final_raw if state.final_raw is not None else state.best_raw
    return message, ok, raw, "tool_answer"


def run(
    question: str,
    *,
    registry: ToolRegistry,
    ctx: ToolContext,
    llm: LLMClient,
    model: str,
    budget: Budget | None = None,
    max_tokens: int = 2000,
    initial_attribution: bool = False,
) -> AgentResult:
    """跑一轮 agent。

    `initial_attribution` 来自 Web/CLI 的首步理解：它已经判出"这一轮是在问原因"，
    即使这一句本身没有归因词（追问「那上月呢」）也要从**第一轮**就按归因轮走。
    以前只能靠关键词判，追问会先走一遍普通取数、拿到数据后再被工具纠正，
    等于同一轮多扫一次分区；首步标志把这次重扫省掉。
    """
    budget = budget or Budget()
    specs = registry.build_specs()
    # 归因那一轮的契约**不一样**：工具只回数据，报告由**模型写**（照思语的做法）。
    # 所以两件事要跟着变：①放宽"同一工具最多调几次"——思语把"查哪些切片"交给模型，
    # 它的上限是 50 次，而默认的 4 次连"按每个维度各看一次"都不够；
    # ②最终回答优先用模型写的那段，而不是最后一条工具消息（见本函数末尾）。
    attribution_turn = initial_attribution or _looks_like_attribution(question)
    tool_cap = (
        budget.attribution_tool_calls if attribution_turn else budget.max_tool_calls_per_tool
    )
    if attribution_turn:
        budget = _widen_for_attribution(budget)
    # 告诉工具"这一轮是归因轮"：模型随后拆的每个切片都算归因的一部分，
    # 都要回数据而不是成品回答（`ctx` 是这一轮的对象，run() 每轮调一次）
    ctx.attribution_mode = attribution_turn
    _sync_deadline(ctx, budget)
    llm = with_budget(llm, ctx.deadline, ctx.cancelled)
    ctx.llm = llm
    if not specs:
        return AgentResult(
            ok=False,
            message="没有可用的工具",
            metrics=seal(budget_metrics(budget), TR_TOOL_EXECUTION_DISABLED),
        )

    messages: list[dict[str, Any]] = [{"role": "user", "content": question}]
    previous = ctx.conversation.last_intent() if ctx.conversation is not None else None
    if previous is not None:
        messages[0]["content"] = (
            "【上一轮查询条件，仅供理解追问】\n"
            + json.dumps(
                # `query_mode` 是网页持久化用的，不是自然语言槽位；喂给模型
                # 只会多一个它不该照抄的字段。
                previous.model_dump(exclude={"query_mode"}),
                ensure_ascii=False,
            )
            + f"\n\n【本轮用户原话】\n{question}"
        )
    steps: list[str] = []
    final_message = ""  # 终局工具（is_final）的产物——优先用它
    final_raw: Any = None
    # 终局产物是**哪个工具**给的。用它判"这一轮该不该用模型写的报告"，
    # 而不是探 `raw` 上有没有某个属性名——属性改名/换类型时 `hasattr` 不会报错，
    # 只会静默地不再收窄，而失效表现正是那个 bug：模型顺手查一次表结构，
    # 把整份归因报告顶掉。
    final_tool = ""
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
    # **原地打转的检测**：同一个工具 + 同一份参数被反复调用。
    # 只有"同一工具最多调 N 次"是不够的——模型完全可以拿**完全相同的参数**刷满额度，
    # 每一次都真扫一遍分区（按扫描量计费），而系统只会回一句"该工具次数到上限"，
    # 完全没识别出这是打转；归因轮把额度抬到 12，窗口更大。
    seen_calls: set[tuple[str, str]] = set()
    repeat_streak = 0

    def note(text: str) -> None:
        steps.append(text)
        ctx.note("agent", text)

    if initial_attribution:
        # 首步已经判成归因：把这件事写进过程，用户/排障能看到"不是工具回材料
        # 才临时改的判断"，而是入口就直接进了归因契约。
        note("归因：工具回的是数据，本轮按归因处理（首步理解判定）")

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
            reply_text = _ask_final(
                llm,
                model,
                messages,
                budget_hint(reason),
                max_tokens,
                # 归因轮要的是**报告**。用通用提示词收尾会被那句「工具会自己完成全部
                # 工作…直接回复已完成」带跑：模型回一句「已完成」，而它非空、
                # 于是 `model_wrote_answer` 成立、`ok` 也算 True——一句废话变成了答案。
                attribution=attribution_turn,
            )
            termination = reason
            break

        # 第一轮且看着像要数据（或首步已判成归因）→ 强制调工具。
        # 这是把"不许编"从 prompt 约束升级成代码约束：模型连跳过工具的机会都没有。
        force = not called and (_looks_like_data_question(question) or attribution_turn)
        round_specs = specs
        if not called and attribution_turn:
            # force 只保证"调了**某个**工具"——模型可能去挑 query_knowledge，
            # 用户得到一段指标清单，而"答非所问"在界面上是看不出来的。
            # 归因类问题只有取数工具能给答案，所以这一轮把可选工具收窄掉：
            # 只剩一个时，tool_choice="required" 才真的等价于"必须调它"。
            #
            # 走注册表的通用能力（`build_specs(enabled=…)`）而不是在循环里比对字符串：
            # 注册表本来就提供了"按需披露子集"这层（`registry.py` 的 build_specs），
            # 而这里曾经是硬编码 `spec.get("name") == "query_metric"`——那句话既让
            # 通用能力没人用（形同装饰），又会在工具改名后静默失效。
            narrowed = registry.build_specs(enabled={QUERY_METRIC_TOOL})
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
                max_tokens=_ATTRIBUTION_MAX_TOKENS if attribution_turn else max_tokens,
                tool_choice="required" if force else "auto",
            )
        except (ModelCallCancelled, ModelDeadlineExceeded) as e:
            reply_text = str(e)
            termination = TR_CLIENT_CANCELLED if isinstance(e, ModelCallCancelled) else TR_TIME_BUDGET_REACHED
            break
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
            note(f"模型调用失败：{public_error_text(e, 120)}")
            # 不自己补句号：provider 的文案自带标点，补了会变成"Connection error.。"
            # public_error_text 会抹掉密钥形态的片段：鉴权错误的原文里可能回显 key，
            # 而这句话会进 SSE、进会话历史、可能被转发出去
            detail = public_error_text(e)
            if sdk_api_error_text(e):
                # SDK 类型化异常的公开文案只由受控类名与合法状态码拼成；
                # 异常字符串里的供应商自由文本没有进这条路，也不再拼类型名。
                reply_text = (
                    f"{detail}"
                    f"请稍后重试；如果一直失败，检查 provider 的 base_url / key / 网络。"
                )
            else:
                reply_text = (
                    f"模型服务调用失败：{detail}（{type(e).__name__}）"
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
        stop_round = False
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
            # **打转检测要排在"次数上限"之前**：拿同一份参数刷额度是打转，不是"额度不够"。
            # 命中的调用**不执行**——省下的是一次真扫分区（真金白银），
            # 而不执行的代价只是给模型一句"这个口径刚查过"。
            fingerprint = (
                call.name,
                json.dumps(call.arguments, sort_keys=True, ensure_ascii=False, default=str),
            )
            if fingerprint in seen_calls:
                repeat_streak += 1
                note(f"跳过重复调用 {call.name}（同一口径刚查过）")
                messages.append(
                    _tool_message(
                        call.id,
                        call.name,
                        "这个口径（同一个工具、同一份参数）刚刚已经查过了，结果就在上面那条"
                        "工具结果里。别重复查——每次查询都会真扫一遍分区（按扫描量计费）。"
                        "请换一个维度、换一段时间，或者直接用已有的数据给结论。",
                    )
                )
                if repeat_streak >= _MAX_REPEAT_STREAK:
                    note(f"连续 {repeat_streak} 次重复同一个口径，停止本轮")
                    termination = TR_REPEAT_DETECTED
                    reply_text = (
                        f"这一轮在重复查同一个口径（同一工具、同一参数连问 {repeat_streak} 次），"
                        f"已经没有新信息可拿，先停在这里。请重试，或者把问题问得更具体一点"
                        f"（换一个维度 / 换一段时间）。"
                    )
                    stop_round = True
                    break
                continue
            cap = budget.tool_exceeded(call.name, limit=tool_cap)
            if cap and entry.counts_in_cap:
                # 记**错误分桶**而不是终止原因：这次调用被挡下了，但这一轮还没结束
                # （模型可以换个工具、或拿已有数据作答），终止原因由真正结束它的那条
                # 路径写。用终止枚举当分桶键会让两个命名空间在大盘上搅在一起。
                record_tool_error(ctx.metrics, ERR_TOOL_CAP, call.name)
                messages.append(
                    _tool_message(call.id, call.name, budget_hint(cap))
                )
                continue
            # **指纹和打转计数只在这一刻记**：上面那次被额度拦下的调用什么都没查，
            # 把它记成"见过的口径"会让模型换个参数重试时被判成"在重复查同一个口径"——
            # 而换个参数重试正是它当时该做的事（错的是额度，不是它在打转）。
            # 排在这里还有一层：`repeat_streak = 0` 是对"模型这一次没有打转"的确认，
            # 拿一次没执行成的调用来确认，会把前面真实的打转痕迹抹掉。
            # **指纹与打转计数只在"这一次真的执行成功了"之后记**（见下面那段）。
            note(f"调用 {call.name}")
            called.append(call.name)
            record_tool_call(budget, ctx.metrics, entry)
            result = _safe_run(entry.tool, call.arguments, ctx)
            if result.ok:
                # 失败的那次不能算"见过的口径"：它可能是超时/抖动，而**原样重试**
                # 正是模型当时该做的事。记了的话，重试会被拦下并收到一句
                # 「这个口径刚刚已经查过了，结果就在上面那条工具结果里」——
                # 而"上面"其实是一条报错。`repeat_streak = 0` 同理：拿一次没执行成的
                # 调用来确认"没在打转"，会把前面真实的打转痕迹抹掉。
                seen_calls.add(fingerprint)
                repeat_streak = 0
            # **工具比循环更清楚"这一轮是不是归因"**：循环只看用户这句话里有没有
            # 归因词，而工具看的是解析出来的意图——追问会继承上一轮的归因意图
            # （「那9月12到9月20呢」一个归因词都没有，但 `intent.attribution` 是 True）。
            # 两边判据不一致的后果很重：工具按归因回**数据**，循环却在等成品回答，
            # `is_final` 全为假 → 最后把那份给模型的材料当答案交出去了。
            # 所以工具一表态就跟着改：这一轮按归因走，后面的切片也一样。
            # 判据用 `attribution`（"这条出自归因分支"）而**不是 `data_only`**
            # （"成功、且 message 是数据"）：后者在失败的切片上是 False，而失败的
            # 切片同样是归因轮的一部分。同一件事两个说法，正是这几轮反复在修的模式。
            if getattr(result.raw, "attribution", False) and not attribution_turn:
                note("归因：工具回的是数据，本轮按归因处理")
                attribution_turn = True
                ctx.attribution_mode = True
                # **预算也要跟着放宽**，不能只抬工具次数上限。追问把归因意图继承过来时，
                # 进门那次 `_looks_like_attribution(question)` 判的是 False、放宽没生效；
                # 这里若只改 tool_cap，`max_steps` 还是 8，天花板依然是 7 片——
                # 额度写着 12 却永远用不到，模型会在"还有维度没查"的地方被拉去收尾，
                # 报告少一节（这正是本函数开头那段注释描述的失败，只是换了个触发形状）。
                budget = _widen_for_attribution(budget)
                tool_cap = budget.attribution_tool_calls
                # 归因只放宽步数和工具额度，沿用原截止时刻。
                _sync_deadline(ctx, budget)
            if not result.ok and result.error_type:
                record_tool_error(ctx.metrics, result.error_type, call.name)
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
                    final_tool = call.name

            messages.append(_tool_message(call.id, call.name, result.message))

        if stop_round:
            break
        # 这里**曾经**想省一次调用：工具已经给出 `is_final`，而循环末尾那次
        # "请回复一句话收尾"的文本会被直接丢掉（交付一律用工具原文），
        # 看上去是一次纯开销的往返。
        #
        # **但那是错的，别再"优化"回来。** `is_final` 只说明"这条产物本身可以交付"，
        # 不说明"这一轮结束了"——模型完全可能在拿到一个终局产物之后再调另一个工具：
        # `test_loop_chains_two_tools` 钉的就是这件事（先查表结构、再查数，
        # 注释写着"这是引入 loop 的核心价值"）。提前 break 会把这个能力砍掉，
        # 顺带让 `test_later_failure_beats_earlier_success` 的语义失效
        # （后发生的失败盖不住先发生的成功）。
        #
        # 真正值得省的那两次调用在 `agent._needs_loop` 那一层解决：**数据类问题**
        # 压根不走循环（连路由轮带收尾轮一起省掉），而需要循环的问题仍保留完整能力。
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

    message, ok, raw, kind = select_final_answer(
        _FinalState(
            called=called,
            last_failed=last_failed,
            last_tool_message=last_tool_message,
            last_tool_raw=last_tool_raw,
            best_raw=best_raw,
            final_message=final_message,
            final_raw=final_raw,
            final_tool=final_tool,
            attribution_turn=attribution_turn,
            reply_text=reply_text,
            termination=termination,
        )
    )
    if kind == "model_report":
        # **归因报告的两道体检**（V 层）。归因那条路的报告连数字都由模型写，
        # 是全系统唯一数字化不保真的产物；而用户读得最认真的正是这一份。
        # 两个检查都是**确定性兜底、非阻断**：对不上的数字、没有依据的章节，
        # 在报告末尾如实标注，让用户可以拿页面上的「归因查询的 SQL」和原始序列去核。
        #
        # 放在这里而不是 `select_final_answer` 里：那个函数是**纯的**（要配真值表
        # 测试），而这一步会写 `ctx.metrics`。
        issues = report_check.report_health(
            message,
            queried_dimensions=ctx.metrics.get(M_ATTRIBUTION_SLICES) or [],
            menu_dimensions=ctx.metrics.get(M_ATTRIBUTION_MENU) or [],
        )
        suspicious = report_check.unverified_numbers(
            message, report_check.allowed_values(ctx.metrics.get(M_ATTRIBUTION_ROWS) or [])
        )
        ctx.metrics[M_REPORT_NUMBERS_UNCHECKED] = len(suspicious)
        ctx.metrics[M_REPORT_HEALTH_ISSUES] = len(issues)
        caveat = report_check.number_caveat(suspicious)
        health = report_check.health_caveat(issues)
        if caveat or health:
            message = "\n\n".join(part for part in (message, health, caveat) if part)

    return AgentResult(
        ok=ok,
        message=message,
        rounds=budget.steps,
        tool_calls=called,
        metrics=metrics,
        raw=raw,
        steps=steps,
    )


def _widen_for_attribution(budget: Budget) -> Budget:
    """归因轮按工具额度放宽步数，时间仍遵守配置的整轮上限。

    **步数才是真天花板**：每调一次工具占一步，而 `exceeded()` 在计数之后判，
    所以 `max_steps=8` 只够查 7 片——额度写着 12 却永远用不到，模型会在
    "还有维度没查"的地方被拉去收尾，报告于是少一节（实测过）。
    `+1` 是留给"看完数写报告"那一回合。

    抽成函数是因为它有**两个**触发点：一进门就是归因轮（问题里有归因词），
    以及循环中途被工具纠正成归因轮（追问把归因意图继承了过来）。两条路都要放宽——
    只放宽后者的 `tool_cap` 而不动 `max_steps`，天花板依旧是 7 片，等于没放宽。
    """
    return replace(
        budget,
        max_steps=max(budget.max_steps, budget.attribution_tool_calls + 1),
    )


def _sync_deadline(ctx: ToolContext, budget: Budget) -> None:
    """把这一轮的墙钟截止时刻对齐到**当前**预算。

    执行层要用它当 MC 侧超时（`datasource.execute` 取 `min(配置超时, 剩余预算)`，
    预算用完就不提交查询），否则"300 秒预算"在一次 900 秒的查询面前是句空话。

    调用方已给出更早的截止时间时保留它，嵌套调用不能延长预算。

    用 `started_at + max_seconds` 而不是 `now + max_seconds`：`Budget.exceeded()`
    量的是前者（`elapsed_seconds >= max_seconds`），两个判据必须同源——
    不同源的话"循环什么时候收尾"和"执行层什么时候拒绝提交"会在时间上错开，
    而那正是这一处要消灭的不一致。`started_at` 是 `time.monotonic()` 下的绝对时刻，
    不受系统时钟调整影响。
    """
    deadline = budget.started_at + budget.max_seconds
    ctx.deadline = min(ctx.deadline or deadline, deadline)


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
        # 用常量而不是 `"tool_failed"` 字面量：值一样，但改了常量之后这一处会**静默漂移**，
        # 治理大盘上同一个失败就被分进两个桶。这种地方测试钉不住（值相同时行为一样），
        # 只能靠不写字面量。
        # 消息会回灌模型、也可能成为最终答复：驱动原文里的 endpoint / 凭证
        # 不能跟着跨过公开边界（和取数工具内部的错误同一套净化）。
        return ToolResult(
            ok=False,
            message=f"工具执行出错：{public_error_text(e)}",
            error_type=ERR_TOOL_FAILED,
        )


def _ask_final(
    llm: LLMClient,
    model: str,
    messages: list[dict[str, Any]],
    hint: str,
    max_tokens: int,
    *,
    attribution: bool = False,
) -> str:
    """预算耗尽后不带工具再问一次，让模型基于已有信息收尾。

    `attribution` 决定用哪份系统提示：归因轮要的是**报告**，通用那份写着
    「工具会自己完成全部工作…直接回复已完成」，会让模型交一句「已完成」当答案。
    """
    try:
        payload = [*normalize_messages(messages), {"role": "user", "content": hint}]
        reply = llm.complete_with_tools(
            SYSTEM_ATTRIBUTION if attribution else SYSTEM,
            payload,
            [],
            model=model,
            # 收尾这一轮就是写报告本身，同样要留够
            max_tokens=_ATTRIBUTION_MAX_TOKENS if attribution else max_tokens,
        )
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
