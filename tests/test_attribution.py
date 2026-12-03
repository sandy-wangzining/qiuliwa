"""归因：问「为什么跌」时**工具回数据、模型写报告**（照思语的做法）。

思语的取数工具返回的是行数据，"跟哪一期比、还要拆哪个维度"由模型在 agent 循环里
自己定——它代码里没有"基期/对照组"这个概念（六个仓里 `对照组/基期/贡献度` 0 命中）。

所以这里钉的是**循环层的契约**，而不只是工具内部的行为：

- 工具在归因轮次里回的 message 是**数据**（`data_only=True`），不是成品回答
- 模型可以调好几次，每次换一个切片；**额度比普通取数宽**
- 最终回答是**模型写的那段报告**，不是最后一条工具消息
- 每次查询都过护栏；口径被改窄会点名；每期标天数；期列不被加千分位
"""

from __future__ import annotations

import json
import re
from datetime import date

import pytest

from src import agent
from src.conversation import Conversation
from src.datasource import FixtureDataSource
from src.harness.budget import Budget
from src.kb import KnowledgeBase
from src.llm import LLMReply, ToolCall

TODAY = date(2026, 9, 26)  # 样例数据覆盖 20260912~20260925

REPORT = (
    "## 📊 通话订单下跌分析\n\n"
    "**分析主题**：通话订单为什么跌\n"
    "**数据范围**：2026-09-12 ~ 2026-09-25（按天）\n\n"
    "### 一、数据概览\n\n"
    "| 指标 | 数值 | 变化 |\n|---|---|---|\n| 通话订单数 | 103 | -12% |\n\n"
    "### 二、趋势分析\n\n"
    "整体先平后降，9/25 明显走低。\n\n"
    "### 三、维度拆解\n\n"
    "按产品看，haven 贡献了主要降幅。\n\n"
    "### 四、洞察发现\n\n"
    "- 降幅集中在末段。\n\n"
    "### 五、建议措施\n\n"
    "- 继续观察。\n"
)
# 说明：报告**按五段式模板写**，是因为 `loop` 末尾会做一次确定性的「报告体检」
# （`src/report_check.py`）——结构基本没照模板写的报告会被追加一句提示。
# 这里保持模板合规，让这批用例测的是"报告就是最终回答"这条主路径；
# 体检自己触发时的行为由 `tests/test_report_check.py` 覆盖。


def _call(question: str) -> LLMReply:
    return LLMReply(
        tool_calls=[ToolCall(id="c1", name="query_metric", arguments={"question": question})]
    )


def _question_from_prompt(user: str) -> str:
    """从首步/解析层共用的 user prompt 里取出这一句问话。"""
    text = (
        user.split("【用户这一句】", 1)[1]
        if "【用户这一句】" in user
        else user.split("\n\n", 1)[-1]
    )
    return text.split("【已录入的指标】", 1)[0].strip()


class AttrLLM:
    """一个桩同时服务两层：agent 循环（`complete_with_tools`）和工具内部（`complete`）。

    - `script` 是**循环**的剧本：先调工具，再写报告
    - `intent` 是**解析层**的返回：这条问句被理解成什么槽位
    """

    def __init__(
        self,
        script: list,
        intent: dict | list[dict],
        extra_where: str = "",
        grain_expr: str | None = None,
    ) -> None:
        self.script = list(script)
        # 模型每次调工具都会重新解析一遍问句，所以 intent 也可以是一串
        # （第一次"看总趋势"、第二次"按产品拆"）
        self.intents = intent if isinstance(intent, list) else [intent]
        self.intent_calls = 0
        # **首步理解与工具解析共用同一份 user prompt 形状**，用系统提示里的
        # 「首步理解」标记区分。按**问句**而不是队列位置返回意图：首步解析的是
        # 用户原问，工具解析的是模型拆的切片问句，两者谁先谁后因实现而异。
        self._intents_by_question: dict[str, dict] = {}
        for reply, item in zip(script, self.intents, strict=False):
            calls = getattr(reply, "tool_calls", None) or []
            if calls:
                asked = str(calls[0].arguments.get("question") or "").strip()
                if asked:
                    self._intents_by_question.setdefault(asked, item)
        self.entry_intent = self.intents[0]
        self.extra_where = extra_where
        self.grain_expr = grain_expr  # 覆盖粒度表达式（测大小写等边界）
        self.tool_choices: list[str] = []
        self.tool_sets: list[list] = []
        self.max_tokens: list[int] = []
        self.prompts: list[str] = []

    def complete_with_tools(self, system, messages, tools, *, model, max_tokens=2000, tool_choice="auto"):
        self.tool_choices.append(tool_choice)
        self.tool_sets.append(tools)
        self.max_tokens.append(max_tokens)
        if not self.script:
            return LLMReply(text="（剧本空了）")
        return self.script.pop(0)

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        if "首步理解" in system or "解析器" in system:
            asked = _question_from_prompt(user)
            mapped = self._intents_by_question.get(asked)
            if mapped is None:
                mapped = self.intents[min(self.intent_calls, len(self.intents) - 1)]
                if "首步理解" not in system:
                    self.intent_calls += 1
            return json.dumps(mapped, ensure_ascii=False)
        if "可视化专家" in system:
            rows = int(re.search(r"共 (\d+) 行", user).group(1))
            # 图上的点要逐点等于查询结果（chart.validate_option 现在核数值），桩也得照抄
            # prompt 里的数据——编的数会被拦下、图降级成"只给数据"，图就进不了历史了
            payload = json.loads(re.search(r"^(\[.*\])$", user, re.M).group(1))
            hint = re.search(r"【要画的指标】(\S+?)（", user)
            key = hint.group(1) if hint else list(payload[0])[-1]  # 没给提示就取最后一列
            return json.dumps(
                {
                    "title": "t",
                    "xAxis": {"type": "category", "data": [f"c{i}" for i in range(rows)]},
                    "yAxis": {"type": "value"},
                    "series": [{"type": "bar", "data": [row[key] for row in payload]}]},
                ensure_ascii=False,
            )
        if "数据分析师" in system:
            return "普通解读。"
        # 生成 SQL
        clause = re.search(r"必须带分区字面量过滤：(.+)", user)
        assert clause, "生成 SQL 的 prompt 里没有分区条件——护栏会拦下，测试就白测了"
        where = clause.group(1).strip()
        metric = re.search(r"【指标名称】(\S+)", user).group(1)
        grain = re.search(r"SELECT 里写 `([^`]+) AS (\w+)`", user)
        grain_expr, grain_alias = (grain.group(1), grain.group(2)) if grain else ("", "")
        if self.grain_expr:
            grain_alias = self.grain_expr
        dim = re.search(r"必须按 (.+?) 分组（GROUP BY）", user)
        dimension = ""
        if dim:
            wants = [w.strip() for w in dim.group(1).split("；") if w.strip()]
            if wants and "（" not in wants[-1]:
                dimension = wants[-1]
        extra = f" AND {self.extra_where}" if self.extra_where else ""
        selects = [f"{grain_expr} AS {grain_alias}"] if grain_expr else []
        groups = [grain_expr] if grain_expr else []
        if dimension:
            selects.insert(0, dimension)
            groups.insert(0, dimension)
        measure = f"sum(if(status = 'PAID', 1, 0)) AS {metric}"
        sql = (
            f"SELECT {', '.join([*selects, measure])} "
            f"FROM sitindw.dwd_social_call_di WHERE {where} AND status = 'PAID' "
            f"AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO'){extra}"
        )
        if groups:
            sql += f" GROUP BY {', '.join(groups)}"
        return f"```sql\n{sql}\n```"


@pytest.fixture
def kb() -> KnowledgeBase:
    return KnowledgeBase()


@pytest.fixture
def ds() -> FixtureDataSource:
    return FixtureDataSource()


@pytest.fixture
def out(tmp_path):
    return tmp_path


def _intent(expr: str, *, attribution: bool = True, metric: str = "call_orders", dimensions=None):
    return {
        "metric": metric,
        "entity": None,
        "time": {"expr": expr},
        "dimensions": dimensions or [],
        "attribution": attribution,
    }


def _ask(question, llm, kb, ds, out, **kw):
    return agent.ask(
        question, llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out, **kw
    )


def _attr_llm(question="订单为什么跌", **kw) -> AttrLLM:
    """默认剧本：先调一次工具拿数，再写报告。"""
    return AttrLLM(
        [_call(question), LLMReply(text=REPORT)],
        _intent("2026-09-12到2026-09-25"),
        **kw,
    )


# ---------------------------------------------------------------------------
# 循环层的契约：工具回数据、模型写回答
# ---------------------------------------------------------------------------


def test_工具回的是数据不是成品回答(kb, ds, out):
    """归因轮次里 `query_metric` 的产物是**数据**——报告由模型写（照思语）。

    以前是工具内部把报告写完、`is_final=True`；那样模型没有机会"看了数再决定查什么"，
    而思语那条路正是让模型自己决定还要拆哪个维度的。
    """
    llm = _attr_llm()
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    raw = result.raw
    assert raw.data_only is True, "归因轮次的产物是数据，不该当成终局回答"
    assert "【本次数据】" in raw.message
    assert "【这张卡片还能按这些维度拆】" in raw.message
    assert "app_name" in raw.message
    # **报告格式不在这份材料里**——照思语，它在这一轮的系统提示词里。
    # 挂在工具结果上的副作用是：这份材料看着就像一份写好的报告，
    # 一旦被当成回答交出去（真出过），用户看到的是满屏 `[根据用户问题填写标题]`。
    assert "根据用户问题填写标题" not in raw.message, "模板占位符不许出现在工具材料里"
    assert "输出格式规范" not in raw.message, "报告格式属于系统提示词，不属于工具材料"


def test_归因轮给报告留的输出空间更大(kb, ds, out, monkeypatch):
    """报告要写五段、还可能带好几张维度表，2000 token 会在半句话上截断。

    实测（7 个切片的一轮）：报告写到「四、洞察发现」就被切了，末尾停在
    "且降幅由 09-19"——用户拿到一份没有结论的残稿。普通取数那句解读一两行，
    2000 够用，所以这个加大只该作用在归因轮。

    "普通取数"那半条要把路由钉成走循环：数据类问题现在是**快路径直连取数工具**的
    （见 `src/agent.py`），不走循环就没有 `max_tokens` 可断言。
    """
    attr = AttrLLM([_call("订单为什么跌"), LLMReply(text=REPORT)], _intent("2026-09-12到2026-09-25"))
    _ask("订单为什么跌", attr, kb, ds, out)
    assert attr.max_tokens and all(mt >= 4000 for mt in attr.max_tokens), attr.max_tokens

    # 首步理解现在会把普通取数直接分到快路径；要测"循环里的普通取数"就关掉快路径，
    # 而不是只改 `_needs_loop`（那条判据已不再是入口的分流依据）。
    from src.config import get_settings

    monkeypatch.setattr(get_settings(), "fast_path", False)
    plain = AttrLLM(
        [_call("2026-09-25 的通话订单数")],
        _intent("2026-09-25", attribution=False),
    )
    _ask("2026-09-25 的通话订单数", plain, kb, ds, out)
    assert plain.max_tokens and all(mt == 2000 for mt in plain.max_tokens), plain.max_tokens


def test_报告格式在这一轮的系统提示词里(kb, ds, out):
    """照思语：报告格式在**这一轮开头**给模型，不在某次取数的返回值后面。

    思语两条路都这样——`data_insight/prompt.py:33` 的「## 输出格式（Markdown）」、
    `SKILL.md:53` 的「输出格式规范（必须严格遵守）」，都是这一轮的开场白。
    抄错位置不只是风格问题：材料挂在工具结果上，它就会长得像一份报告。
    """
    from src.harness.loop import SYSTEM_ATTRIBUTION

    assert "输出格式规范（必须严格遵守）" in SYSTEM_ATTRIBUTION
    assert "### 三、维度拆解" in SYSTEM_ATTRIBUTION
    # 五段一节不少
    for section in ("一、数据概览", "二、趋势分析", "三、维度拆解", "四、洞察发现", "五、建议措施"):
        assert section in SYSTEM_ATTRIBUTION, section


def test_模型写的报告就是最终回答(kb, ds, out):
    """最终回答是**模型写的那段**，不是最后一条工具消息。

    循环原来的选择顺序是「工具原文优先」——那是为了不让模型复述数字。
    归因那一轮反过来：工具给的是数据，报告本来就说好由模型写。
    """
    llm = _attr_llm()
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    # 用 `startswith` 而不是 `==`：回答**就是**模型写的那份报告（这条不变量没变），
    # 但 `loop` 末尾还可能追加一句**非阻断**的体检提示（报告写了「维度拆解」却没查
    # 任何维度时如实说明）。逐字相等会把这句如实说明也算成"报告被换掉了"。
    assert result.message.startswith(REPORT)
    assert "stat_date | call_orders" not in result.message, "别把数据表当回答抛给用户"


def test_模型可以多查几次_每次换一个切片(kb, ds, out):
    """思语那条路上模型会连着调好几次（先看总趋势、再按维度拆）。

    所以归因轮次的额度比普通取数宽——默认的"同一工具最多 4 次"连
    "按卡片声明的每个维度各看一次"都不够。
    """
    llm = AttrLLM(
        [
            _call("订单为什么跌"),
            _call("2026-09-12到2026-09-25各产品名称的通话订单数"),
            LLMReply(text=REPORT),
        ],
        [
            _intent("2026-09-12到2026-09-25"),
            _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
        ],
    )
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    # 用 `startswith` 而不是 `==`：回答**就是**模型写的那份报告（这条不变量没变），
    # 但 `loop` 末尾还可能追加一句**非阻断**的体检提示（报告写了「维度拆解」却没查
    # 任何维度时如实说明）。逐字相等会把这句如实说明也算成"报告被换掉了"。
    assert result.message.startswith(REPORT)
    assert len(result.raw.queries) == 2, "两次调用的查询记录都要在对账区里"
    kinds = [q.kind for q in result.raw.queries]
    assert "按期序列" in kinds and "维度拆解" in kinds


def test_归因轮里模型拆切片的那些问句也回数据(kb, ds, out):
    """**模式是轮次级的**，不是按每次问句判的。

    归因轮里模型会拆好几个切片（「各产品的订单数」），那些问句本身不含"为什么"——
    按问句判的话它们会被当成普通取数、把数据当成品回答交出去（`is_final`），
    于是最后一次调用把前面几次全盖掉，用户拿到的是**最后一张表**而不是报告。
    实测踩到过：报告里"维度拆解"那一节只能写"尚未取得任何分维度数值"。
    """
    llm = AttrLLM(
        [_call("订单为什么跌"), _call("2026-09-12到2026-09-25各产品的通话订单数")],
        [
            _intent("2026-09-12到2026-09-25"),
            # 第二次解析：问句里没有"为什么"，模型多半填 false
            _intent("2026-09-12到2026-09-25", attribution=False, dimensions=["产品名称"]),
        ],
    )
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert result.raw is not None and result.raw.sql
    assert "GROUP BY pt, app_name" in result.raw.sql, "第二次调用要真的按维度拆"
    assert result.raw.data_only is True, "轮次级的模式：拆切片也回数据，不是成品回答"
    assert "【本次数据】（按 app_name × 期）" in result.raw.message


def test_归因轮次的额度比普通取数宽():
    """预算里那两个数字的关系本身就是设计：归因要让模型自己决定查几次。"""
    budget = Budget()
    assert budget.attribution_tool_calls > budget.max_tool_calls_per_tool
    assert budget.tool_exceeded("query_metric", limit=budget.attribution_tool_calls) == ""
    for _ in range(budget.max_tool_calls_per_tool):
        budget.count_tool_call("query_metric")
    assert budget.tool_exceeded("query_metric") != "", "普通额度照旧生效"
    assert budget.tool_exceeded("query_metric", limit=budget.attribution_tool_calls) == ""


def test_归因轮的步数上限装得下工具额度(kb, ds, out):
    """**步数才是真天花板**：每调一次工具占一步，而 `exceeded()` 在计数之后判。

    默认 `max_steps=8` 只够查 7 片——额度写着 12 却永远用不到，模型会在
    "还有维度没查"的地方被拉去收尾，报告于是少一节（实测过）。
    归因轮要把步数抬到 `attribution_tool_calls + 1`（+1 留给写报告那一回合）；
    普通取数那条路一点不用变。
    """
    # 剧本给足 14 次工具调用，看它到底能走到第几轮。
    # **每次的问句必须不一样**：循环新增了"原地打转"检测（同一工具 + 同一参数的调用
    # 不再重复执行，连续 3 次就直接收尾）。拿 14 条一模一样的调用来测步数上限，
    # 测到的会是打转检测而不是步数——这条测试要问的是"步数装不装得下额度"。
    script = [_call(f"2026-09-12到2026-09-25 第{i}种口径的支付金额") for i in range(14)]
    intent = _intent("2026-09-12到2026-09-25")
    tight = Budget(max_steps=8, attribution_tool_calls=12, max_seconds=300)

    attr = AttrLLM(list(script), intent)
    r = _ask("支付金额为什么跌", attr, kb, ds, out, budget=tight)
    assert r.metrics["rounds"] > 8, f"归因轮不该卡在普通的 8 步上：{r.metrics}"

    # 普通取数：同样的预算，仍然停在 8 步以内
    plain_budget = Budget(max_steps=8, max_tool_calls_per_tool=99, max_seconds=300)
    plain = AttrLLM(list(script), _intent("2026-09-12到2026-09-25", attribution=False))
    r2 = _ask("2026-09-12到2026-09-25的支付金额", plain, kb, ds, out, budget=plain_budget)
    assert r2.metrics["rounds"] <= 8, r2.metrics


# ---------------------------------------------------------------------------
# 数据与护栏
# ---------------------------------------------------------------------------


def test_每条SQL都带分区口径过滤和粒度列(kb, ds, out):
    llm = _attr_llm()
    result = _ask("订单为什么跌", llm, kb, ds, out)

    raw = result.raw
    assert raw.sql
    assert "status = 'PAID'" in raw.sql, raw.sql
    assert re.search(r"pt\s*>?=\s*'2026\d{4}'", raw.sql), raw.sql
    assert "AS stat_date" in raw.sql, raw.sql


def test_期列标了天数且不会被加千分位(kb, ds, out):
    """分区号是整数字符串，加了千分位就成了 `20,260,912`——那不是任何一期。
    另外每一期都要标它落在窗口里几天（首尾两期常常不完整）。
    """
    llm = _attr_llm()
    result = _ask("订单为什么跌", llm, kb, ds, out)

    message = result.raw.message
    series = message.split("【本次数据】")[1].split("\n\n")[0]
    rows = [line for line in series.splitlines() if re.match(r"^\d{8} \| ", line)]
    assert len(rows) == 14, f"14 天窗口该有 14 期，实际 {len(rows)}"
    cells = [row.split(" | ") for row in rows]
    assert cells[0][0] == "20260912" and cells[-1][0] == "20260925"
    assert cells[0][1] == "112", "值要与独立算出来的一致"
    assert all(cell[2] == "1" for cell in cells), "每期都标了天数"
    assert "20,260,912" not in message


def test_切片SQL由代码拼_模型没机会加过滤(kb, ds, out):
    """切片的 SQL 由代码按卡片声明拼（`_build_query_sql`），**模型一个字都插不进去**。

    以前是让模型写：`WHERE` 里多一句 `AND app_name = 'sitin'`，护栏只核"声明的过滤
    有没有漏"、不核"有没有多"，于是用户以为在看全平台、实际看的是窄口径——
    而且那个"偷加的过滤"是模型自己写进 prompt 的，代码只能事后报警。

    现在改由代码拼，这条通道整个关掉了：谓词只有三个来源（代码算的分区区间、
    卡片声明的口径、用户指定的实体），模型加不进来。护栏照跑，是第二道。
    """
    llm = _attr_llm(extra_where="app_name = 'sitin'")  # 桩模型还想偷加，但没人用它写的 SQL
    result = _ask("订单为什么跌", llm, kb, ds, out)

    sql = result.raw.sql
    assert "app_name = 'sitin'" not in sql, "模型偷加的过滤进不了切片 SQL"
    assert "status = 'PAID'" in sql, "卡片声明的口径过滤要在"
    assert "口径过滤完整" in result.raw.queries[0].impact
    assert "【口径提示】" not in result.raw.message


def test_口径没被改动时不给假警报(kb, ds, out):
    llm = _attr_llm()
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert "【口径提示】" not in result.raw.message
    assert "口径过滤完整" in result.raw.queries[0].impact


def test_问句里说要拆哪个维度就按它拆(kb, ds, out):
    """模型决定"查哪个切片"——它问"各产品名称的订单数"就按 app_name 分组。

    **分组键是「期 × 维度」，不是只有维度**：材料上写着「按 app_name × 期」，
    只 `GROUP BY app_name` 的话整个窗口被压成一行，模型拿不到"每一期各产品多少"，
    说好的对比就没了——而旧版模型自己写的 SQL 正是这么写的。
    维度仍受卡片声明的白名单约束（问一个没声明的维度会被拒，并告诉它能按什么拆）。
    """
    llm = AttrLLM(
        [_call("2026-09-12到2026-09-25各产品名称的通话订单数"), LLMReply(text=REPORT)],
        _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
    )
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "GROUP BY pt, app_name" in result.raw.sql, result.raw.sql
    assert "【本次数据】（按 app_name × 期）" in result.raw.message


def test_切片SQL的每个谓词都来自卡片或代码(kb, ds, out):
    """拼出来的切片 SQL：口径来自卡片、区间来自代码、维度来自白名单——没有一处是模型写的。

    这条钉的是**形状**：改了拼装方式（少一个谓词、把维度从 GROUP BY 里漏掉），
    数字就会静默变样。
    """
    llm = AttrLLM(
        [_call("2026-09-12到2026-09-25各产品名称的通话订单数"), LLMReply(text=REPORT)],
        _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
    )
    sql = _ask("订单为什么跌", llm, kb, ds, out).raw.sql

    assert "sum(if(status = 'PAID', 1, 0)) AS call_orders" in sql, "用的是卡片声明的口径表达式"
    assert "FROM sitindw.dwd_social_call_di" in sql
    assert "pt >= '20260912' AND pt <= '20260925'" in sql, "区间是代码算的"
    assert "status = 'PAID'" in sql, "卡片声明的口径过滤要拼进去"
    assert "GROUP BY pt, app_name" in sql, sql
    # 模型写 SQL 的那次 LLM 调用根本没发生
    assert not any("必须带分区字面量过滤" in p for p in llm.prompts), "不该再让模型写 SQL"


def test_卡片拼不出切片SQL时退回让模型写(kb, ds, out, monkeypatch):
    """拼不出来（口径表达式缺失等）就退回让模型生成——**能力不降级**。

    拼装器覆盖不到的卡片形状不能变成"答不了"。
    """
    from src.tools import query_metric as qm

    monkeypatch.setattr(qm, "_build_query_sql", lambda **kw: "")
    llm = _attr_llm(extra_where="app_name = 'sitin'")
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "app_name = 'sitin'" in result.raw.sql, "这一条用的是模型写的那份"
    # 模型写的 SQL 照样过护栏 → 偷加的过滤被点名（护栏仍然是第二道）
    assert "口径比卡片声明的窄" in result.raw.queries[0].impact


def test_拼出来的没过护栏时也退回让模型写(kb, ds, out, monkeypatch):
    """拼装器在这张卡片上支持不全 → 第一次没成，第二次改由模型写。

    宁可慢一个回合，也不能因为拼装器覆盖不到就把这一轮答废。
    """
    from src.tools import query_metric as qm

    monkeypatch.setattr(qm, "_build_query_sql", lambda **kw: "SELECT 1 FROM 不许查的表")
    llm = _attr_llm()
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "FROM sitindw.dwd_social_call_di" in result.raw.sql
    # 工具自己的步骤里要留下"退回"这一笔（不然卡片形状支持不全这件事查不出来）
    assert any("改由模型生成" in s for s in result.raw.steps), result.raw.steps


def test_没声明的维度会被拒并告诉它能按什么拆(kb, ds, out):
    """模型挑了一个卡片没声明的维度 → 如实拒绝 + 把可拆清单给它，让它换一个再问。"""
    llm = AttrLLM(
        [_call("按用户等级拆"), LLMReply(text=REPORT)],
        _intent("2026-09-12到2026-09-25", dimensions=["用户等级"]),
    )
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert "不支持按" in result.message or "可拆维度" in result.message
    assert result.raw is None or not result.raw.data_only, "被拒就不要再往下走"


def test_date_锚定的卡片不做多天归因(kb, ds, out):
    """`dau` 的口径要求 `last_visit_date = '{date}'`，而 `{date}` 只能锚一天——
    跨多天分组时每一期都用同一天的值，序列是同一个数的 N 份拷贝。
    """
    llm = AttrLLM([_call("日活为什么跌")], _intent("2026-09-19到2026-09-25", metric="dau"))
    result = _ask("日活为什么跌", llm, kb, ds, out)

    assert "只能一天一天地问" in result.message


def test_date_锚定的卡片单天归因也要说清(kb, ds, out):
    """「昨天日活为什么跌」的时间槽只有一天，但归因会在内部扩成 7 天——
    判据必须看卡片，不看这次的时间槽。`dau` 删掉 entity_columns 之后，按
    「有没有可拆维度」判会给出「去加 entity_columns」这种错误的建议。
    """
    llm = AttrLLM([_call("昨天日活为什么跌")], _intent("昨天", metric="dau"))
    result = _ask("昨天日活为什么跌", llm, kb, ds, out)

    assert "只能一天一天地问" in result.message
    assert "加 entity_columns" not in result.message


def test_没有可拆维度的卡片不做归因并说明(kb, ds, out):
    """refund_rate 是多表指标、没有 entity_columns → 照常给趋势，但必须说清为什么没归因。"""
    llm = AttrLLM([_call("退款率为什么跌")], _intent("昨天", metric="refund_rate"))
    result = _ask("退款率为什么跌", llm, kb, ds, out)

    assert "没做归因" in result.message
    assert "entity_columns" in result.message


# ---------------------------------------------------------------------------
# 会话历史：存下去的必须是**模型写的报告**，不是工具给模型的材料
# ---------------------------------------------------------------------------


def test_归因轮次只往历史写一条_且写的是模型的报告(kb, ds, out):
    """材料是**内部产物**：`## 📊 [根据用户问题填写标题]` 这类模板占位符、
    维度菜单、内部 SQL——它只该进模型的上下文，不该进用户的历史。

    以前工具执行完就无条件把 `result.message` 写进会话，于是：①模型每查一个切片
    写一条；②`agent.ask` 的兜底是"工具没记过我才记"，那句真报告**永远进不了历史**。
    用户重开会话时，前端把材料当 markdown 渲染，占位符原样铺满屏幕。
    """
    conversation = Conversation()
    result = _ask("订单为什么跌", _attr_llm(), kb, ds, out, conversation=conversation)

    assert result.ok, result.message
    assert len(conversation.turns) == 1, "一轮问答应恰好记一次"
    turn = conversation.turns[0]
    # 用 `startswith` 而不是 `==`：回答**就是**模型写的那份报告（这条不变量没变），
    # 但 `loop` 末尾还可能追加一句**非阻断**的体检提示（报告写了「维度拆解」却没查
    # 任何维度时如实说明）。逐字相等会把这句如实说明也算成"报告被换掉了"。
    assert turn.answer.startswith(REPORT), "存下去的应该是模型写的那份"
    assert "【统计范围】" not in turn.answer, "别把给模型的材料当答案存下来"


def test_归因轮次查了几个切片也只记一条(kb, ds, out):
    """模型在归因轮里会连着调好几次工具（每次一个切片），
    但**一轮问答只该在历史里占一行**——每调一次写一条的话，重开会话就是一串垃圾。
    """
    llm = AttrLLM(
        [
            _call("订单为什么跌"),
            _call("2026-09-12到2026-09-25各产品名称的通话订单数"),
            LLMReply(text=REPORT),
        ],
        [
            _intent("2026-09-12到2026-09-25"),
            _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
        ],
    )
    conversation = Conversation()
    result = _ask("订单为什么跌", llm, kb, ds, out, conversation=conversation)

    # 先确认这一轮**真的**查了两片（不然"查了几个切片也只记一条"就名不副实）
    assert [q.kind for q in result.raw.queries] == ["按期序列", "维度拆解"]
    assert len(conversation.turns) == 1
    # 用 `startswith` 而不是 `==`：回答**就是**模型写的那份报告（这条不变量没变），
    # 但 `loop` 末尾还可能追加一句**非阻断**的体检提示（报告写了「维度拆解」却没查
    # 任何维度时如实说明）。逐字相等会把这句如实说明也算成"报告被换掉了"。
    assert conversation.turns[0].answer.startswith(REPORT)


def test_归因轮里失败的切片也不写历史(kb, ds, out):
    """**最容易漏的形状**：第一次切片被拒（问了卡片没声明的维度，工具回一句失败话术、
    后面还跟着"这张卡片可以按这些维度拆…"），第二次成功，然后模型写报告。

    失败那次不设 `data_only`——如果只按 `data_only` 跳过写轮次，它照样会往历史里
    写一条把 `agent.ask` 的兜底顶掉，报告**又一次**进不了历史（同一个 bug 换个形状）。
    """
    conversation = Conversation()
    llm = AttrLLM(
        [
            _call("按用户等级拆"),
            _call("2026-09-12到2026-09-25各产品名称的通话订单数"),
            LLMReply(text=REPORT),
        ],
        [
            _intent("2026-09-12到2026-09-25", dimensions=["用户等级"]),
            _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
        ],
    )
    result = _ask("订单为什么跌", llm, kb, ds, out, conversation=conversation)

    # 先确认「第一次确实被拒了」——不然这条测试可能在"第一次其实成功了"的情况下
    # 也全绿（那它就没在测它声称要测的东西）
    assert [q.kind for q in result.raw.queries] == ["维度拆解", "维度拆解"]
    assert result.raw.queries[0].ok is False, "第一次确实被拒"
    assert len(conversation.turns) == 1, "被拒的那次也是一轮内部的尝试，不该单独占一行"
    # 用 `startswith` 而不是 `==`：回答**就是**模型写的那份报告（这条不变量没变），
    # 但 `loop` 末尾还可能追加一句**非阻断**的体检提示（报告写了「维度拆解」却没查
    # 任何维度时如实说明）。逐字相等会把这句如实说明也算成"报告被换掉了"。
    assert conversation.turns[0].answer.startswith(REPORT)
    assert "不支持按" not in conversation.turns[0].answer


def test_卡片没维度改给趋势时_图要跟着进历史(kb, ds, out):
    """归因轮次里「卡片没有可拆维度 → 改给趋势」那条回答也走 `agent.ask` 的兜底，
    图必须一起带上——不带的话重开会话就只剩一段文字了。
    """
    conversation = Conversation()
    llm = AttrLLM([_call("退款率为什么跌")], _intent("昨天", metric="refund_rate"))
    _ask("退款率为什么跌", llm, kb, ds, out, conversation=conversation)

    assert len(conversation.turns) == 1
    turn = conversation.turns[0]
    assert "没做归因" in turn.answer
    assert turn.chart_json, "这条回答本来有图，历史里不能丢"


def test_模型没写报告时不拿材料当回答(kb, ds, out):
    """模型只调了工具、没写收尾文本（预算耗尽、provider 空回复）时，
    **绝不能把材料兜底成答案**——用户会把它当成一份报告去读，
    而这个"报告"里全是占位符和没查的维度清单。
    """
    llm = AttrLLM([_call("订单为什么跌"), LLMReply(text="")], _intent("2026-09-12到2026-09-25"))
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert "【统计范围】" not in result.message
    assert not result.ok, "没拿到报告就是没拿到，别记成成功"
    assert "没能生成分析报告" in result.message
    assert "token" in result.message  # 说清最可能的原因，而不是含糊一句"没结论"


def test_工具失败时错误信息仍然给用户(kb, ds, out):
    """兜底那条改动**只**挡住归因轮次的材料，不能顺手把失败原因也挡掉——
    指标没录入、分区没产出、护栏拦下时，工具原话是用户唯一能看到的东西。
    """
    llm = AttrLLM([_call("订单为什么跌")], _intent("2026-09-12到2026-09-25", metric="not_a_metric"))
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert not result.ok
    assert "not_a_metric" in result.message or "没有录入" in result.message


def test_归因轮最后一次切片失败时_报告不能被失败话术顶掉(kb, ds, out):
    """模型试探一个没声明的维度**发生在最后**、然后照常写报告——这是很自然的顺序。

    这时那句"不支持按 X 拆"只是**轮次内部**的一次尝试，前面几条已经真金白银扫过、
    有数据有结论，报告里也把"有一片没查成"交代过了。拿那句失败话术把整份报告盖掉，
    用户既看不到报告、也看不到前面查出来的东西。
    """
    conversation = Conversation()
    llm = AttrLLM(
        [
            _call("订单为什么跌"),
            _call("2026-09-12到2026-09-25各产品名称的通话订单数"),
            _call("再按用户等级拆一下"),
            LLMReply(text=REPORT),
        ],
        [
            _intent("2026-09-12到2026-09-25"),
            _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
            _intent("2026-09-12到2026-09-25", dimensions=["用户等级"]),
        ],
    )
    result = _ask("订单为什么跌", llm, kb, ds, out, conversation=conversation)

    # 用 `startswith` 而不是 `==`：回答**就是**模型写的那份报告（这条不变量没变），
    # 但 `loop` 末尾还可能追加一句**非阻断**的体检提示（报告写了「维度拆解」却没查
    # 任何维度时如实说明）。逐字相等会把这句如实说明也算成"报告被换掉了"。
    assert result.message.startswith(REPORT), "有数据时的报告不该被最后一次失败顶掉"
    assert result.ok, result.message

    # 前面两条的凭据不能跟着消失——「有一条没成」也要看得见
    kinds = [q.kind for q in result.raw.queries]
    assert kinds.count("维度拆解") >= 1, kinds
    assert result.raw.queries[-1].ok is False, "失败的那条要在对账区里标出来"
    assert "用户等级" in result.raw.queries[-1].error

    # 落库那一轮也要带着整轮的凭据
    assert len(conversation.turns) == 1
    # 用 `startswith` 而不是 `==`：回答**就是**模型写的那份报告（这条不变量没变），
    # 但 `loop` 末尾还可能追加一句**非阻断**的体检提示（报告写了「维度拆解」却没查
    # 任何维度时如实说明）。逐字相等会把这句如实说明也算成"报告被换掉了"。
    assert conversation.turns[0].answer.startswith(REPORT)
    assert len(conversation.turns[0].queries) == len(result.raw.queries)


def test_快路径碰到归因意图时_材料不进历史(kb, ds, out):
    """两边判据不一致的那条缝：`_looks_like_attribution` 说"不是归因"（那句话里一个
    归因词都没有），解析层却判出了归因意图。

    快路径直连工具 → 工具按归因回了**材料** → 让路交回循环。此时"材料记不记进会话"
    必须按**实际走的分支**算，不能按轮次标志：快路径上 `attribution_mode` 是 False，
    照它判就会把材料写进历史——而 `agent.ask` 的兜底是"工具没记过我才记"，
    于是模型随后写的那份真报告**永远进不了历史**，用户重开会话看到的是一坨
    模板占位符和维度菜单。
    """
    conversation = Conversation()
    llm = AttrLLM(
        [
            _call("2026-09-12到2026-09-25各产品名称的通话订单数"),
            LLMReply(text=REPORT),
        ],
        _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
    )
    # 「9月收入跌了」不含归因词（正则判"不是归因"）→ 走快路径；
    # 而解析层（桩 LLM）判出了 attribution=True → 工具进归因分支
    result = _ask("9月收入跌了", llm, kb, ds, out, conversation=conversation)

    assert result.ok, result.message
    assert len(conversation.turns) == 1, "一轮问答应恰好记一次"
    turn = conversation.turns[0]
    assert turn.answer.startswith(REPORT), "存下去的必须是模型写的报告"
    assert "【统计范围】" not in turn.answer, "材料（给模型看的那份）不许进历史"


def test_一次都没取到数时_失败原因仍然是答案(kb, ds, out):
    """第一次切片就被拒 → 报告是从零写出来的、没有依据。

    这时那句"不支持按 X 拆，可拆维度是…"才是用户唯一有用的东西（它指明了该怎么问）。
    """
    llm = AttrLLM(
        [_call("按用户等级拆"), LLMReply(text="（没有数据，但我还是写了点什么）")],
        _intent("2026-09-12到2026-09-25", dimensions=["用户等级"]),
    )
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert not result.ok
    assert "用户等级" in result.message and "app_name" in result.message, result.message
    assert "但我还是写了点什么" not in result.message


def test_追问里没有归因词也不会被打回普通取数(kb, ds, out):
    """「那9月12到9月20呢」这种追问一个归因词都没有，但 `parse_followup` 会让它
    继承上一轮的归因意图（`intent.attribution=True`）。

    **循环和工具的判据必须对齐**：循环看问句里有没有归因词，工具有意图（含继承）。
    两边不一致的后果很重——工具按归因回**数据**，循环却在等成品回答，`is_final`
    全为假，最后那份给模型的材料就被当答案交出去了（和截图里同一个病，换条路）。
    """
    # 问句本身**不含**任何归因词——`_looks_like_attribution` 对它为假
    question = "那2026-09-12到2026-09-20呢"
    llm = AttrLLM(
        [_call(question), LLMReply(text=REPORT)],
        # 继承来的归因意图：解析层会这么给（`parse_followup` 的传播规则）
        [_intent("2026-09-12到2026-09-20")],
    )
    result = _ask(question, llm, kb, ds, out)

    assert result.raw is not None and result.raw.data_only, "工具仍走归因那条路"
    # 用 `startswith` 而不是 `==`：回答**就是**模型写的那份报告（这条不变量没变），
    # 但 `loop` 末尾还可能追加一句**非阻断**的体检提示（报告写了「维度拆解」却没查
    # 任何维度时如实说明）。逐字相等会把这句如实说明也算成"报告被换掉了"。
    assert result.message.startswith(REPORT), "模型写的报告要当答案，不能把材料交出去"
    assert "【统计范围】" not in result.message
    assert "这一环" not in result.message, "别在网页上说这条通道做不了归因"
    # 这一轮确实被识别成归因轮了（下一轮起系统提示词也会跟着换）
    assert any("工具回的是数据" in s for s in result.steps), result.steps


# ---------------------------------------------------------------------------
# 材料里的「已查 / 还没查」：把事实摆出来，别指望模型自己记得
# ---------------------------------------------------------------------------


def test_材料里列出还没查的维度(kb, ds, out):
    llm = AttrLLM([_call("订单为什么跌"), LLMReply(text=REPORT)], _intent("2026-09-12到2026-09-25"))
    result = _ask("订单为什么跌", llm, kb, ds, out)

    material = result.raw.message
    # 这一次查的是总计序列，卡片声明的两个维度一个都还没查
    assert "【本轮已查】总计序列" in material
    todo = material.split("【还没查】")[1].split("\n")[0]
    assert "app_name" in todo and "order_type" in todo


def test_查过的维度会从还没查里划掉(kb, ds, out):
    """实测模型会一条维度都不查就写「当前数据无法完成维度拆解」，还在报告里
    列出"卡片支持、但本轮尚未查询"的维度——它知道该查，就是没查。
    所以每一轮的材料都要把账本摆出来：查过哪些、还剩哪些。

    **只查一个维度**（call_orders 一共两个）：两个都查完的话「还没查」恒等于
    「（都查过了）」，那条断言就只能在一个方向上失败——查了个寂寞。
    """
    llm = AttrLLM(
        [
            _call("订单为什么跌"),
            _call("2026-09-12到2026-09-25各产品名称的通话订单数"),
            LLMReply(text=REPORT),
        ],
        [
            _intent("2026-09-12到2026-09-25"),
            _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
        ],
    )
    result = _ask("订单为什么跌", llm, kb, ds, out)

    material = result.raw.message  # 最后一次（按 app_name 拆）的材料
    assert "【本轮已查】总计序列、app_name" in material
    todo = material.split("【还没查】")[1].split("\n")[0]
    assert "app_name" not in todo, "查过的就该划掉"
    assert "order_type" in todo, "没查的必须还在"
    # 提示词里那条硬要求也得在
    assert "那是没查，不是查不到" in material


def test_本轮已查算上这一次的切片(kb, ds, out):
    """材料是**本次成功之后**才拼的，本次这一片必须算进「已查」。

    少算这一次的话，材料会一边显示 app_name × 期的表、一边把 app_name 列进
    「还没查」——模型据此再查一遍，真扫一次分区（白花钱），而且材料自相矛盾。
    """
    llm = AttrLLM(
        [
            _call("订单为什么跌"),
            _call("2026-09-12到2026-09-25各产品名称的通话订单数"),
            LLMReply(text=REPORT),
        ],
        [
            _intent("2026-09-12到2026-09-25"),
            _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
        ],
    )
    result = _ask("订单为什么跌", llm, kb, ds, out)

    material = result.raw.message
    assert "app_name" in material.split("【本轮已查】")[1].split("\n")[0], "这一次的切片要算已查"
    assert "【本次数据】（按 app_name × 期）" in material


# ---------------------------------------------------------------------------
# 回归：普通取数这条路一点没变
# ---------------------------------------------------------------------------


def test_普通取数仍然是工具原文当回答(kb, ds, out):
    """没问"为什么"时，循环照旧不让模型复述——工具原文就是回答。

    这条是这次改动最要紧的**反面**：放宽的只有归因那一轮，
    "数字由代码写"这条铁律在别的路径上原样保留。
    """
    llm = AttrLLM(
        [
            LLMReply(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="query_metric",
                        arguments={"question": "2026-09-25 的通话订单数"},
                    )
                ]
            ),
            LLMReply(text="我编的：大概一百多吧"),
        ],
        _intent("2026-09-25", attribution=False),
    )
    result = _ask("2026-09-25 的通话订单数", llm, kb, ds, out)

    assert result.ok, result.message
    assert "我编的" not in result.message, "普通取数不许模型复述数字"
    assert "当日已结算（PAID）的通话订单数" in result.message, "用的是工具原文"
    assert result.raw is not None and not result.raw.data_only


def test_归因路径被拦下时也要带上_SQL(kb, ds, out):
    """归因那条路转换 `_Outcome` 时漏传了 `sql`，而姊妹分支 `_run_impl` 一直是对的。

    后果落在 `--dry-run` 上：它靠"永远拒绝的 approver"实现，而归因类问题走的是
    这条路径——于是 dry-run **不打印 SQL**（它的全部价值就是让人先看一眼要跑什么），
    还把"已取消执行"当成答案给用户、退出码 1。
    """
    conversation = Conversation()
    llm = _attr_llm()
    result = _ask(
        "订单为什么跌", llm, kb, ds, out, conversation=conversation,
        approve=lambda _sql: False,   # 模拟 --dry-run：生成完就拒绝执行
    )

    assert not result.ok
    assert result.raw is not None
    assert result.raw.sql, "归因路径被拦下时也该带上生成好的 SQL"
    assert "SELECT" in result.raw.sql.upper()
