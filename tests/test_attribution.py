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
from src.datasource import FixtureDataSource
from src.harness.budget import Budget
from src.kb import KnowledgeBase
from src.llm import LLMReply, ToolCall

TODAY = date(2026, 9, 26)  # 样例数据覆盖 20260912~20260925

REPORT = "## 📊 通话订单下跌分析\n\n报告正文：9/25 跌到 103。"


def _call(question: str) -> LLMReply:
    return LLMReply(
        tool_calls=[ToolCall(id="c1", name="query_metric", arguments={"question": question})]
    )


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
        self.extra_where = extra_where
        self.grain_expr = grain_expr  # 覆盖粒度表达式（测大小写等边界）
        self.tool_choices: list[str] = []
        self.tool_sets: list[list] = []
        self.prompts: list[str] = []

    def complete_with_tools(self, system, messages, tools, *, model, max_tokens=2000, tool_choice="auto"):
        self.tool_choices.append(tool_choice)
        self.tool_sets.append(tools)
        if not self.script:
            return LLMReply(text="（剧本空了）")
        return self.script.pop(0)

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        if "解析器" in system:
            item = self.intents[min(self.intent_calls, len(self.intents) - 1)]
            self.intent_calls += 1
            return json.dumps(item, ensure_ascii=False)
        if "可视化专家" in system:
            rows = int(re.search(r"共 (\d+) 行", user).group(1))
            return json.dumps(
                {
                    "title": "t",
                    "xAxis": {"type": "category", "data": [f"c{i}" for i in range(rows)]},
                    "yAxis": {"type": "value"},
                    "series": [{"type": "bar", "data": [1] * rows}]},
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
            f"SELECT {', '.join(selects + [measure])} "
            f"FROM sitindw.dwd_social_call_di WHERE {where} AND status = 'PAID'{extra}"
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
        "explain": False,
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
    assert "【怎么写这份报告】" in raw.message, "第一次调用要附报告模板"
    assert "【这张卡片还能按这些维度拆】" in raw.message
    assert "app_name" in raw.message


def test_模型写的报告就是最终回答(kb, ds, out):
    """最终回答是**模型写的那段**，不是最后一条工具消息。

    循环原来的选择顺序是「工具原文优先」——那是为了不让模型复述数字。
    归因那一轮反过来：工具给的是数据，报告本来就说好由模型写。
    """
    llm = _attr_llm()
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert result.message == REPORT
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
    assert result.message == REPORT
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
    assert "GROUP BY app_name" in result.raw.sql, "第二次调用要真的按维度拆"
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


def test_模型偷加过滤时口径提示点名(kb, ds, out):
    """SQL 多出卡片没声明的过滤时要点名——十二类护栏只核"声明的过滤有没有漏"、
    不核"有没有多"，而用户以为在看全平台、实际看的是窄口径。
    """
    llm = _attr_llm(extra_where="app_name = 'sitin'")
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert "【口径提示】" in result.raw.message
    assert "app_name = 'sitin'" in result.raw.message
    assert "口径比卡片声明的窄" in result.raw.queries[0].impact


def test_口径没被改动时不给假警报(kb, ds, out):
    llm = _attr_llm()
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert "【口径提示】" not in result.raw.message
    assert "口径过滤完整" in result.raw.queries[0].impact


def test_问句里说要拆哪个维度就按它拆(kb, ds, out):
    """模型决定"查哪个切片"——它问"各产品名称的订单数"就按 app_name 分组。

    维度仍受卡片声明的白名单约束（问一个没声明的维度会被拒，并告诉它能按什么拆）。
    """
    llm = AttrLLM(
        [_call("2026-09-12到2026-09-25各产品名称的通话订单数"), LLMReply(text=REPORT)],
        _intent("2026-09-12到2026-09-25", dimensions=["产品名称"]),
    )
    result = _ask("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "GROUP BY app_name" in result.raw.sql, result.raw.sql
    assert "【本次数据】（按 app_name × 期）" in result.raw.message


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


def test_没有可拆维度的卡片不做归因并说明(kb, ds, out):
    """refund_rate 是多表指标、没有 entity_columns → 照常给趋势，但必须说清为什么没归因。"""
    llm = AttrLLM([_call("退款率为什么跌")], _intent("昨天", metric="refund_rate"))
    result = _ask("退款率为什么跌", llm, kb, ds, out)

    assert "没做归因" in result.message
    assert "entity_columns" in result.message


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
    assert "当日已接通并计费的通话订单数" in result.message, "用的是工具原文"
    assert result.raw is not None and not result.raw.data_only
