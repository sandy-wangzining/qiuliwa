"""归因：问「为什么跌」时把**序列**交给模型，由它写报告。

**照思语的做法**（`reference/siyu/`，核实过）：报告结构是固定模板、数据来自受治理的
取数、**对比哪两期由模型自己定**（思语六个仓里 `对照组/基期/贡献度` 0 命中——
它根本没这个概念）。所以这里钉的是：

- 查询计划是 `1 + 维度数`（一条总计序列 + 每个维度一张"维度 × 期"矩阵），
  **不是**两个由代码算好的窗口
- 每条 SQL 都过护栏（分区、口径过滤、粒度列一个不少）
- 给模型的材料里**有序列、有真实 SQL、有过滤透明度提醒**，但没有"该比哪两期"的结论
- 单条失败不带走整份；预算到点如实说；模型写不出报告时数不能丢
"""

from __future__ import annotations

import json
import re
from datetime import date

import pytest

from src import pipeline
from src.datasource import FixtureDataSource
from src.kb import KnowledgeBase
from src.models import QueryRecord

TODAY = date(2026, 9, 26)  # 样例数据覆盖 20260912~20260925


class AttrStubLLM:
    """桩 LLM：按 system 分派；生成 SQL 时照【分组要求】把粒度列和维度列写进去。

    分区条件真的从 prompt 里读出来照抄——不然护栏那条"区间不能写飞"的检查
    永远过不去，那反而说明护栏没生效。
    """

    def __init__(
        self,
        intent: dict,
        report: str = "## 📊 通话订单下跌分析\n\n报告正文。",
        fail_report: bool = False,
        drop_dimension: str = "",
        extra_where: str = "",
    ) -> None:
        self.intent = intent
        self.report = report
        self.fail_report = fail_report
        self.drop_dimension = drop_dimension  # 故意漏掉这个维度列
        self.extra_where = extra_where  # 偷偷多写的过滤条件
        self.prompts: list[str] = []
        self.sql_calls = 0

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        if "解析器" in system:
            return json.dumps(self.intent, ensure_ascii=False)
        if "可视化专家" in system:
            rows = int(re.search(r"共 (\d+) 行", user).group(1))
            return json.dumps(
                {
                    "title": "t",
                    "xAxis": {"type": "category", "data": [f"c{i}" for i in range(rows)]},
                    "yAxis": {"type": "value"},
                    "series": [{"type": "bar", "data": [1] * rows}],
                },
                ensure_ascii=False,
            )
        if "数据洞察报告" in user:
            if self.fail_report:
                raise RuntimeError("provider 挂了")
            return self.report
        if "数据分析师" in system:
            return "普通解读。"
        self.sql_calls += 1
        clause = re.search(r"必须带分区字面量过滤：(.+)", user)
        assert clause, "生成 SQL 的 prompt 里没有分区条件——护栏会拦下，测试就白测了"
        where = clause.group(1).strip()
        # 别名必须是**这一张卡片的指标名**：下游按列名认度量列。
        metric = re.search(r"【指标名称】(\S+)", user).group(1)
        # 时间粒度：归因那条路必给（护栏会核对）；普通取数没有
        grain = re.search(r"SELECT 里写 `([^`]+) AS (\w+)`", user)
        grain_expr, grain_alias = (grain.group(1), grain.group(2)) if grain else ("", "")
        dim = re.search(r"必须按 (.+?) 分组（GROUP BY）", user)
        dimension = ""
        if dim:
            # 【分组要求】里第一项是时间粒度（带括号说明），业务维度是**列名**。
            # 没有业务维度时只剩粒度那一项。
            wants = [w.strip() for w in dim.group(1).split("；") if w.strip()]
            if wants and "（" not in wants[-1]:
                dimension = wants[-1]
        extra = f" AND {self.extra_where}" if self.extra_where else ""
        measure = f"sum(if(status = 'PAID', 1, 0)) AS {metric}"
        tail = (
            f"FROM sitindw.dwd_social_call_di WHERE {where} "
            f"AND status = 'PAID'{extra}"
        )
        selects = [f"{grain_expr} AS {grain_alias}"] if grain_expr else []
        groups = [grain_expr] if grain_expr else []
        if dimension and dimension != self.drop_dimension:
            selects.insert(0, dimension)
            groups.insert(0, dimension)
        sql = f"SELECT {', '.join(selects + [measure])} {tail}"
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


def _intent(expr: str, *, attribution: bool = True, metric: str = "call_orders"):
    return {
        "metric": metric,
        "entity": None,
        "time": {"expr": expr},
        "dimensions": [],
        "explain": False,
        "attribution": attribution,
    }


def _run(question, llm, kb, ds, out):
    return pipeline.run(question, llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)


# ---------------------------------------------------------------------------
# 查询计划：1 + 维度数，给的是序列
# ---------------------------------------------------------------------------


def test_查询计划是一条总计加每个维度一条(kb, ds, out):
    """call_orders 声明了 2 个可拆维度 → 1 条总计序列 + 2 条维度矩阵 = 3 条。

    **不是**"两期各查一遍"：代码不挑对比期，它只把序列交出去。
    """
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    kinds = [q.kind for q in result.queries]
    assert kinds.count("总计") == 1
    assert kinds.count("维度拆解") == 2
    assert len(result.queries) == 3


def test_每条SQL都带分区口径过滤和粒度列(kb, ds, out):
    """每一条都过了护栏——分区裁剪、卡片口径过滤、时间粒度列一个都不能少。

    少任何一个，那条查询的结果就是另一个口径/另一个粒度下的数，
    而它和其它行并排显示时看不出任何区别。
    """
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    for record in result.queries:
        assert record.ok, f"{record.kind} 没成功：{record.error}"
        assert "status = 'PAID'" in record.sql, record.sql
        assert re.search(r"pt\s*>?=\s*'2026\d{4}'", record.sql), record.sql
        assert "AS stat_date" in record.sql, record.sql


def test_材料给的是序列不是算好的两期(kb, ds, out):
    """材料里必须有**一整条序列**，而且**不能**出现代码挑好的"对照期"。

    思语的代码里没有基期这个概念——把两个窗口算好交给模型，等于替它做了
    "该比哪两期"这个判断，而那正是它该自己做、也做得更好的事。
    """
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    prompt = next(p for p in llm.prompts if "总计序列" in p)
    # **只取序列那一段**（到下一个标题为止），不能把后面的 SQL 原文算进来——
    # 那里面也写着 `pt >= '20260912'`，数它会得出"有序列"的假结论（实测骗过一次）
    series = prompt.split("【总计序列】")[1].split("\n\n")[0]
    rows = [line for line in series.splitlines() if re.match(r"^\d{8} \| ", line)]
    assert len(rows) == 14, f"14 天窗口该有 14 期，实际 {len(rows)} 行：{rows[:3]}"
    cells = [row.split(" | ") for row in rows]
    assert cells[0][0] == "20260912" and cells[-1][0] == "20260925"
    # 每期都标了天数：按天分桶就是 1 天
    assert all(cell[2] == "1" for cell in cells), cells[:3]
    # 值来自真实查数：跟独立算出来的对上
    assert cells[0][1] == "112"
    assert "对照期" not in series
    assert "本期总计" not in series


def test_材料里带着真实SQL和过滤透明度提醒(kb, ds, out):
    """照思语的「SQL 过滤条件透明性」：把 executed_sql 和那段提醒一起给模型，
    由它在正文里告知用户"我加了哪些你没说的过滤"。
    """
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    prompt = next(p for p in llm.prompts if "总计序列" in p)
    material = prompt.split("【总计序列】")[1].split("【输出格式】")[0]
    assert "SQL:" in material and "status = 'PAID'" in material
    assert "过滤条件透明性" in material
    assert "自行添加的过滤条件" in material


def test_期列不会被加千分位(kb, ds, out):
    """分区号 `20260912` 是整数字符串，格式化时加了千分位就成了 `20,260,912`。

    前端 `fmtCell` 专门防这件事，给模型的材料也一样要防——它会把那个串当成
    真实的期写进报告，而"20,260,912"根本不是任何一期。
    """
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    prompt = next(p for p in llm.prompts if "总计序列" in p)
    material = prompt.split("【总计序列】")[1].split("【输出格式】")[0]
    assert "20,260,912" not in material
    assert "20260912" in material


# ---------------------------------------------------------------------------
# 降级：说的必须和实际发生的一致
# ---------------------------------------------------------------------------


def test_模型偷加过滤时影响列必须点名(kb, ds, out):
    """SQL 里多出卡片没声明的过滤时，「影响」列必须点名。

    这是"跑通了但数不对"的典型通道：十二类护栏只核"卡片声明的过滤有没有漏"、
    不核"有没有多"，而用户以为在看全平台、实际看的是一个窄口径。
    """
    llm = AttrStubLLM(
        intent=_intent("2026-09-12到2026-09-25"), extra_where="app_name = 'sitin'"
    )
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    for record in result.queries:
        assert "app_name = 'sitin'" in record.impact, record.impact
        assert "口径比卡片声明的窄" in record.impact


def test_口径没被改动时影响列给正面结论(kb, ds, out):
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert all("口径过滤完整" in q.impact for q in result.queries)
    assert QueryRecord(kind="总计", content="c").impact == ""


def test_单个维度失败不影响其余维度(kb, ds, out):
    """一个维度挂了就跳过它并写清原因，其余维度照常出结论——不能整体失败。"""
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"), drop_dimension="order_type")
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "的拆解没取到" in result.message
    # 另一个维度仍然拿到了数据
    assert any(q.kind == "维度拆解" and q.ok for q in result.queries)


def test_报告生成失败时数不能丢(kb, ds, out):
    """模型写不出报告时退成"只给数据"——已经查到的数不能跟着丢。"""
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"), fail_report=True)
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "没能生成分析报告" in result.message
    assert "总计序列" in result.message  # 查到的数据还在
    assert result.queries, "查询记录不该因为报告失败就丢"


def test_没有可拆维度的卡片不做归因并说明(kb, ds, out):
    """refund_rate 是多表指标、没有 entity_columns → 照常给趋势，但必须说清为什么没归因。"""
    llm = AttrStubLLM(intent=_intent("昨天", metric="refund_rate"))
    result = _run("退款率昨天为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "没做归因" in result.message
    assert "entity_columns" in result.message
    assert not result.queries, "降级路径不该产生归因查询记录"


def test_预算到点时说明原因并数真实的维度(kb, ds, out, monkeypatch):
    """预算拦下的查询要说清是**预算**，维度计数要数"真拿到数的"。

    只说"没取到"读起来像数据问题（用户会去等一个永远不来的数）；
    把"尝试过"数成"拆到了"会给一份完整报告挂上假警报。
    """
    from src.config import get_settings

    monkeypatch.setattr(get_settings(), "attribution_max_queries", 1)

    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert len(result.queries) == 1, "只该发得出总计那一条"
    assert "查询数已达上限 1 条" in result.message
    assert "只拆到了 0 个" in result.message


def test_分段粒度跟着上一轮看的粒度走(kb, ds, out, monkeypatch):
    """上一轮「按月汇总」看的是一整年 → 这一轮的归因也按**月**看序列。

    查询条数不变（还是 1+维度数），变的是粒度表达式——这是"就分析今年这几个月"
    的来源：模型拿到的是一串月份，不是两个算好的窗口。

    fixture 只有 9 月中下旬的数据、跨不了月，所以把分区解析打桩——
    验的是**选哪个粒度**，不是分区本身。
    """
    from src.tools import query_metric as qm

    def fake_partition(slot, table, checker, partition_key="pt", fallback_days=1):
        start = slot.range_start if slot.is_range else slot.resolved
        end = slot.range_end if slot.is_range else slot.resolved
        return start.replace("-", ""), end.replace("-", ""), ""

    monkeypatch.setattr(qm, "resolve_partition_or_raise", fake_partition)

    intent = _intent("2026年")
    intent["dimensions"] = ["月"]
    llm = AttrStubLLM(intent=intent)
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    first = result.queries[0]
    assert "AS stat_month" in first.sql, first.sql
    assert "按月" in " ".join(result.steps)


def test_每一期都标了天数(kb, ds, out):
    """按期分组时首尾两桶常常不完整：60 天窗口按周分，第一桶可能 3 天、最后一桶 5 天。

    拿 5 天比 7 天算出来的"跌了三成"全是日历造成的，而材料里不写天数的话模型无从知道。
    """
    from src.partition import bucket_bounds

    assert bucket_bounds("week", "2026-W39") == (date(2026, 9, 21), date(2026, 9, 27))
    assert bucket_bounds("month", "202609") == (date(2026, 9, 1), date(2026, 9, 30))
    assert bucket_bounds("quarter", "2026-Q3") == (date(2026, 7, 1), date(2026, 9, 30))
    assert bucket_bounds("year", "2026") == (date(2026, 1, 1), date(2026, 12, 31))
    assert bucket_bounds("week", "不是周") is None

    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)
    assert result.ok, result.message
    prompt = next(p for p in llm.prompts if "总计序列" in p)
    material = prompt.split("【总计序列】")[1].split("【")[0]
    assert "天数" in material, material[:200]


def test_空值不渲染成空白(kb, ds, out):
    """比率指标的分母为 0 时整列都是 null——留白会被读成 0，而那是"没有值"。"""
    from src.attribution import PeriodQuery, render_rows

    query = PeriodQuery(
        columns=["stat_month", "refund_rate"],
        rows=[["202608", None], ["202609", 0.0212]],
        row_count=2,
    )
    text = render_rows(query, {"stat_month"})
    assert "（空）" in text
    assert " |  | " not in text


def test_期列大小写不一致也不会被加千分位(kb, ds, out):
    """模型写 `AS STAT_DATE` 会被"分组列在不在"的判定放行（那边两边都小写），
    到这里却匹配不上白名单、于是又被格式化。两边都得小写比。
    """
    from src.attribution import PeriodQuery, render_rows

    query = PeriodQuery(
        columns=["STAT_DATE", "call_orders"], rows=[[20260912, 112]], row_count=1
    )
    text = render_rows(query, {"stat_date"})
    assert "20,260,912" not in text
    assert "20260912" in text


def test_窗口不足两期时往前扩并说明(kb, ds, out):
    """「昨天订单为什么跌」按天分桶只有一行——序列退化成单点、模型没东西可比，
    而且不会报错（它只会写"数据不足以判断"）。窗口往前扩到够比，并说明扩到了哪。
    """
    from src.partition import resolve_time
    from src.tools.query_metric import _widen_for_series

    yesterday = resolve_time("2026-09-25", today=TODAY, tz="UTC")
    widened, why = _widen_for_series(yesterday, "day")
    assert "往前取到了" in why
    assert widened.range_start < "2026-09-25"
    assert widened.range_end == "2026-09-25", "末端不能动——用户问的那一期要完整留着"

    # 本来就够期的窗口不动
    week = resolve_time("2026-09-19到2026-09-25", today=TODAY, tz="UTC")
    same, why2 = _widen_for_series(week, "day")
    assert why2 == "" and same is week


def test_date_锚定的卡片不做多天归因(kb, ds, out):
    """`dau` 的口径要求 `last_visit_date = '{date}'`，而 `{date}` 只能锚一天。

    跨多天按分区分组时，每一期都用同一天的值——序列是同一个数的 N 份拷贝，
    模型看到"很平稳"，于是答"无明显变化"，而用户问的是为什么跌。
    """
    llm = AttrStubLLM(intent=_intent("2026-09-19到2026-09-25", metric="dau"))
    result = _run("日活为什么跌", llm, kb, ds, out)

    assert not result.ok
    assert "只能一天一天地问" in result.message
    assert not result.queries, "拦住就不该再发查询"


def test_上一轮的粒度装不下两期就换掉(kb, ds, out):
    """上一轮「按月汇总」看的是 2026 全年 → 按月 ✓；
    这一问换成 6 天还顶着「按月」的话，序列只有一行，模型什么也比不了，
    **而且不会报错**——它只会写"无法比较"。实测踩到过。
    """
    from src.partition import resolve_time
    from src.tools.query_metric import _attribution_grain

    year = resolve_time("2026年", today=TODAY, tz="UTC")
    week = resolve_time("2026-09-20到2026-09-25", today=TODAY, tz="UTC")
    assert _attribution_grain(year, "month") == "month"  # 270 天装得下 9 个月
    assert _attribution_grain(week, "month") == "day"  # 6 天装不下两个月


def test_区间长时按长度推荐粒度(kb, ds, out):
    """没说粒度时按区间长度推荐（照思语的粒度 agent：范围越大粒度越粗）。"""
    from src.partition import resolve_time
    from src.tools.query_metric import _attribution_grain

    assert _attribution_grain(resolve_time("昨天", today=TODAY, tz="UTC"), "") == "day"
    assert (
        _attribution_grain(resolve_time("近7天", today=TODAY, tz="UTC"), "") == "day"
    )
    assert _attribution_grain(resolve_time("近60天", today=TODAY, tz="UTC"), "") == "week"
    assert _attribution_grain(resolve_time("2026年", today=TODAY, tz="UTC"), "") == "month"


# ---------------------------------------------------------------------------
# 回归：普通取数这条路一点没变
# ---------------------------------------------------------------------------


def test_普通取数不产生归因记录(kb, ds, out):
    """没问"为什么"时走的还是原来那条路：没有 queries、没有报告。"""
    llm = AttrStubLLM(intent=_intent("2026-09-25", attribution=False), report="不该被用到")
    result = _run("昨天的订单数", llm, kb, ds, out)

    assert result.ok, result.message
    assert result.queries == []
    assert "不该被用到" not in result.message
    assert all(isinstance(step, str) for step in result.steps), "steps 的类型不能被改"
