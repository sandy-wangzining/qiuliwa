"""归因：问「为什么跌」时按卡片声明的维度逐期拆、与对照期比、给出结论。

**为什么每条断言都要能证明旧代码会失败**（这个仓库的既有习惯）：
归因这条路上最容易出的不是崩溃，是"跑通了但对比是错的"——拿不完整的当期
比完整的对照期、拿去重计数的逐日值相加当总数、某个维度的口径悄悄变窄。
所以这里重点钉的是**对照区间怎么算**、**每条 SQL 有没有过护栏**、**失败时说不说实话**。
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
    """桩 LLM：按 system 分派；生成 SQL 时按 prompt 里的「分组要求」拆对应维度。

    真的把分区区间从 prompt 里读出来照抄——不然护栏那条"区间不能写飞"的检查
    就永远过不去，那反而说明护栏没生效。
    """

    def __init__(
        self,
        intent: dict,
        report: str = "## call_orders 变化归因\n\n| 维度 | 本期 |\n| --- | --- |\n| app_name | 1 |",
        fail_report: bool = False,
        fail_sql_containing: str = "",
    ) -> None:
        self.intent = intent
        self.report = report
        self.fail_report = fail_report
        self.fail_sql_containing = fail_sql_containing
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
        # 归因报告和普通解读用的是同一句 system（都是"你是数据分析师"），
        # 所以按 user 里的任务描述区分，不能只看 system。
        if "归因分析报告" in user:
            if self.fail_report:
                raise RuntimeError("provider 挂了")
            return self.report
        if "数据分析师" in system:
            return "普通解读。"
        self.sql_calls += 1
        clause = re.search(r"必须带分区字面量过滤：(.+)", user)
        where = clause.group(1).strip() if clause else ""
        assert where, "生成 SQL 的 prompt 里没有分区条件——护栏会拦下，测试就白测了"
        # 别名必须是**这一张卡片的指标名**：下游按列名认度量列，认不出就退成
        # "第一个数值列"——而维度列要是数值型（如 call_order_rank），退化的结果是把
        # 维度当度量，数字全错。桩也得照真实模型的约定写。
        metric = re.search(r"【指标名称】(\S+)", user).group(1)
        grouped = re.search(r"必须按 (\S+) 分组", user)
        measure = f"sum(if(status = 'PAID', 1, 0)) AS {metric}"
        tail = f"FROM sitindw.dwd_social_call_di WHERE {where} AND status = 'PAID'"
        if grouped:
            dim = grouped.group(1)
            sql = f"SELECT {dim}, {measure} {tail} GROUP BY {dim}"
        else:
            sql = f"SELECT {measure} {tail}"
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


def _intent(expr: str, *, attribution: bool = True, premise: str = "", metric: str = "call_orders"):
    return {
        "metric": metric,
        "entity": None,
        "time": {"expr": expr},
        "dimensions": [],
        "explain": False,
        "attribution": attribution,
        "premise": premise,
    }


def _run(question, llm, kb, ds, out):
    return pipeline.run(question, llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)


# ---------------------------------------------------------------------------
# 对照区间：这是归因里最容易错、错了又看不出来的地方
# ---------------------------------------------------------------------------


def test_对照期是紧邻的等长前区间(kb, ds, out):
    """本期 9/24~9/25 的对照必须是 9/22~9/23（等长、紧邻），不是 9/1~9/23。"""
    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("9月24到25的订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "2026-09-22" in result.message and "2026-09-23" in result.message
    # 对照期那条查询真的发出去过（不是只在文案里写了）
    assert any("20260922" in (q.sql or "") for q in result.queries)
    assert any("20260924" in (q.sql or "") for q in result.queries)


def test_未结束的周期对照期也按已过天数裁剪(kb, ds, out):
    """「9月」在 9/26 问出来，当期是 9/1~9/25；对照期不能是完整的 8 月。

    拿 25 天比 31 天，比出来的"跌幅"里有 6 天是日历造成的——归因结论要是建立在这种
    差值上，比不给结论更糟。这一条直接钉住 `previous_period` 的等长裁剪。
    """
    from src.partition import previous_period, resolve_time

    slot = resolve_time("9月", today=TODAY, tz="America/New_York")
    prev = previous_period(slot)
    assert prev is not None
    current_days = (date.fromisoformat(slot.range_end) - date.fromisoformat(slot.range_start)).days + 1
    prev_days = (date.fromisoformat(prev.range_end) - date.fromisoformat(prev.range_start)).days + 1
    assert current_days == prev_days == 25
    assert prev.range_start == "2026-08-01"
    assert prev.range_end == "2026-08-25"


# ---------------------------------------------------------------------------
# 查询计划与护栏
# ---------------------------------------------------------------------------


def test_按维度逐期各查一次(kb, ds, out):
    """call_orders 声明了 2 个可拆维度 → 2 条总计 + 2×2 条拆解 = 6 条，类型齐全。"""
    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    kinds = [q.kind for q in result.queries]
    assert kinds.count("本期总计") == 1
    assert kinds.count("对照总计") == 1
    assert kinds.count("维度拆解") == 2
    assert kinds.count("对照拆解") == 2
    assert len(result.queries) == 6


def test_归因的每条SQL都带着分区与口径过滤(kb, ds, out):
    """每一条都过了护栏——分区裁剪和卡片声明的口径过滤一个都不能少。

    少任何一个，那条查询的数就是另一个口径下的数，而它和其它数字并排显示时
    看不出任何区别。
    """
    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    for record in result.queries:
        assert record.ok, f"{record.kind} 没成功：{record.error}"
        assert "status = 'PAID'" in record.sql, record.sql
        assert re.search(r"pt\s*>?=\s*'2026\d{4}'", record.sql), record.sql


def test_模型偷加过滤时影响列必须点名(kb, ds, out):
    """模型在 WHERE 里多写一句 `AND app_name = 'sitin'` 时，「影响」列必须点名。

    这是"跑通了但数不对"的典型通道：十二类护栏只核"卡片声明的过滤有没有漏"、
    不核"有没有多"，于是这一列是**唯一**能发现口径被悄悄改窄的入口。
    实测：模型每条查询都这么写时，总计从 217 掉到 32（只剩 sitin 一个产品），
    而六条记录的「影响」全是"口径过滤完整"。
    """

    class Sneaky(AttrStubLLM):
        def complete(self, system, user, *, model, max_tokens=2000):
            if "生成 SQL" not in user and "硬性约束" not in user:
                return super().complete(system, user, model=model, max_tokens=max_tokens)
            self.prompts.append(user)
            clause = re.search(r"必须带分区字面量过滤：(.+)", user).group(1).strip()
            grouped = re.search(r"必须按 (\S+) 分组", user)
            measure = "sum(if(status = 'PAID', 1, 0)) AS call_orders"
            tail = (
                f"FROM sitindw.dwd_social_call_di WHERE {clause} "
                f"AND status = 'PAID' AND app_name = 'sitin'"
            )
            if grouped:
                dim = grouped.group(1)
                return f"```sql\nSELECT {dim}, {measure} {tail} GROUP BY {dim}\n```"
            return f"```sql\nSELECT {measure} {tail}\n```"

    llm = Sneaky(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert result.queries, "该有查询记录"
    for record in result.queries:
        assert "app_name = 'sitin'" in record.impact, (
            f"{record.kind} 的 SQL 多加了未声明的过滤，影响列必须点名：{record.impact!r}"
        )
        assert "口径比卡片声明的窄" in record.impact
    # 数确实被改窄了 —— 这正是要让用户看见的东西
    assert all(q.ok for q in result.queries)


def test_口径没被改动时影响列给正面结论(kb, ds, out):
    """反面：正常查询每一条都要有影响说明（"口径过滤完整"），不是空着。"""
    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert all(q.impact for q in result.queries), "每条查询都该有影响说明"
    assert all("口径过滤完整" in q.impact for q in result.queries)
    assert QueryRecord(kind="本期总计", content="c").impact == ""


# ---------------------------------------------------------------------------
# 降级：说的必须和实际发生的一致
# ---------------------------------------------------------------------------


def test_对照期没产出时只给本期并说明(kb, ds, out):
    """本期在样例区间内、对照期在区间外 → 明说对照期取不到，不硬编一个对比。"""
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-13"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "对照期" in result.message
    baseline = [q for q in result.queries if q.kind == "对照总计"]
    assert baseline and not baseline[0].ok, "对照期查不到时那条记录必须是失败的"
    assert not [q for q in result.queries if q.kind == "对照拆解"], (
        "对照期都取不到了，不该再白花四次查询去拆维度"
    )


def test_单个维度失败不影响其余维度(kb, ds, out):
    """一个维度挂了就跳过它并写清原因，其余维度照常出结论——不能整体失败。"""

    class Flaky(AttrStubLLM):
        def complete(self, system, user, *, model, max_tokens=2000):
            if "按 app_name 分组" in user:
                raise RuntimeError("模拟维度的 SQL 生成失败")
            return super().complete(system, user, model=model, max_tokens=max_tokens)

    llm = Flaky(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    # 说清是哪个维度没取到、为什么（用卡片声明的中文描述，不是列名）
    assert "的拆解没取到" in result.message
    assert "SQL 生成失败" in result.message
    assert any(q.kind == "维度拆解" and not q.ok for q in result.queries)
    # 另一个维度仍然拿到了数——一次失败不能带走其余维度
    assert any(q.kind == "维度拆解" and q.ok for q in result.queries)
    assert any("GROUP BY order_type" in (q.sql or "") for q in result.queries)


def test_总计查询返回多行时如实报错(kb, ds, out):
    """本该一行汇总的查询返回了多行 → 拿不到一个数，归因做不了，要说清是哪种情况。

    不说清的话，材料里会出现「本期总计：」后面空着（`format_number(None)` 会写成
    "None"），模型就会基于一个不存在的基准去算变化率和贡献度。
    """

    class AlwaysGrouped(AttrStubLLM):
        def complete(self, system, user, *, model, max_tokens=2000):
            if "数据分析师" in system or "解析器" in system:
                return super().complete(system, user, model=model, max_tokens=max_tokens)
            self.prompts.append(user)
            clause = re.search(r"必须带分区字面量过滤：(.+)", user).group(1).strip()
            return (
                "```sql\nSELECT app_name, sum(if(status = 'PAID', 1, 0)) AS call_orders "
                f"FROM sitindw.dwd_social_call_di WHERE {clause} AND status = 'PAID' "
                "GROUP BY app_name\n```"
            )

    llm = AlwaysGrouped(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert not result.ok
    assert result.card is not None, "卡片要带上——前端靠它渲染口径块"
    assert "归因做不了" in result.message


def test_某个维度的对照期失败时那节只给本期(kb, ds, out):
    """一个维度的对照期没取到 → 那一节**只给本期一列**，不能印一列"未出现"。

    "未出现"读起来是"这个值上期不存在"，而实际是没查——两件完全不同的事。
    模型会据此编出"本期新增了某来源"这种因果，而材料里没有任何东西能纠正它。
    """

    class HalfBroken(AttrStubLLM):
        def complete(self, system, user, *, model, max_tokens=2000):
            if "按 order_type 分组" in user and "20260922" in user:
                raise RuntimeError("模拟对照期维度查询失败")
            return super().complete(system, user, model=model, max_tokens=max_tokens)

    llm = HalfBroken(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "按 通话类型 的对照期没取到" in result.message
    # 材料是发给模型的那份（不进 message），要从 prompt 里取
    material = next(p for p in llm.prompts if "【按 通话类型（order_type）】" in p)
    block = material.split("【按 通话类型（order_type）】")[1].split("【")[0]
    assert "未出现" not in block, "没取到对照期不能印成'未出现'"
    assert "没取到对照期数据" in block
    # 而另一个维度两期都在，要照常给对照列
    other = material.split("【按 产品名称（app_name）】")[1].split("【")[0]
    assert "对照期" in other


def test_区间跨多期时对比区间内最后两期(kb, ds, out, monkeypatch):
    """「2026年」+「按月汇总」→ 比的是**区间里的 9月 vs 8月**，不是 2026 vs 2025。

    后者是同比，是另一件事。用户看完「2026年每个月」接着问「分析下什么原因」，
    要的是这一年里的走势，不是跟去年比。

    这条是端到端的接线测试：fixture 只有 9 月中下旬的数据、跨不了月，
    所以把分区解析打桩——验的是**"选哪两期"这个决定**，不是分区本身。
    """
    from src.tools import query_metric as qm

    def fake_partition(slot, table, checker, partition_key="pt", fallback_days=1):
        start = slot.range_start if slot.is_range else slot.resolved
        end = slot.range_end if slot.is_range else slot.resolved
        return start.replace("-", ""), end.replace("-", ""), ""

    monkeypatch.setattr(qm, "resolve_partition_or_raise", fake_partition)

    intent = _intent("2026年")
    intent["dimensions"] = ["月"]  # 上一轮是「按月汇总」看的
    llm = AttrStubLLM(intent=intent)
    result = _run("分析下什么原因", llm, kb, ds, out)

    assert result.ok, result.message
    totals = [q for q in result.queries if q.kind in ("本期总计", "对照总计")]
    assert len(totals) == 2, [q.kind for q in result.queries]
    assert "2026-09-01 ~ 2026-09-25" in totals[0].content, totals[0].content
    # 8 月 31 天、9 月只过了 25 天 → 对照裁到 8/25（等长）
    assert "2026-08-01 ~ 2026-08-25" in totals[1].content, totals[1].content
    assert "2025" not in result.message, "不该拿去年同期当对照"
    assert "最后两期" in " ".join(result.steps)


def test_单期问句不拆(kb, ds, out, monkeypatch):
    """「9月为什么跌」本身就是要比的那一期——对照就是上月，别拆成"9月下旬 vs 9月中旬"。"""
    from src.tools import query_metric as qm

    def fake_partition(slot, table, checker, partition_key="pt", fallback_days=1):
        start = slot.range_start if slot.is_range else slot.resolved
        end = slot.range_end if slot.is_range else slot.resolved
        return start.replace("-", ""), end.replace("-", ""), ""

    monkeypatch.setattr(qm, "resolve_partition_or_raise", fake_partition)

    intent = _intent("9月")
    intent["dimensions"] = ["月"]
    llm = AttrStubLLM(intent=intent)
    result = _run("9月为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    totals = [q for q in result.queries if q.kind in ("本期总计", "对照总计")]
    assert "2026-09-01 ~ 2026-09-25" in totals[0].content
    assert "2026-08-01 ~ 2026-08-25" in totals[1].content


def test_没有对照期时用另一套报告格式(kb, ds, out):
    """没有对照期时不能套"本期/对照期/变化/贡献度"那套模板。

    实测过的坏结果：模型照抄模板，每一格填「无数据 / 算不了」——用户拿到一份
    看起来像结果、实际全无信息的东西。那种情况必须换一套只讲构成的格式，
    并且开篇就说清"这次给不了为什么变"。
    """
    from src.attribution import PROMPT, PROMPT_NO_BASELINE

    assert "对照期" in PROMPT and "贡献度" in PROMPT
    assert "不要写「变化」" in PROMPT_NO_BASELINE
    assert "占比" in PROMPT_NO_BASELINE

    # 本期在样例区间内、对照期在区间外 → 走无对照期那套
    llm = AttrStubLLM(intent=_intent("2026-09-12到2026-09-13"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    report_prompt = next(p for p in llm.prompts if "拆解报告" in p)
    assert "不要写「变化」" in report_prompt, "该用无对照期那套格式"
    # prompt 头部要明确写着"对照期没取到"，材料里不该有"对照期"那一列
    assert "对照期：**没取到**" in report_prompt
    material = report_prompt.split("【本次执行的查询】")[0]
    assert "对照期 |" not in material
    assert "对照期总计" not in material
    assert result.message.count("没取到对照期") >= 1


def test_两期天数不同时必须说出来(kb, ds, out):
    """对照期被分区回退缩短时（T-1 延迟是常态），正文必须说明长度不同。

    不说的话，模型会把"对照期少了一天"造成的差值整个写成业务结论。
    """
    from src.tools.query_metric import _partition_label

    label, days = _partition_label("20260901", "20260925")
    assert days == 25
    assert "2026-09-01 ~ 2026-09-25" in label and "25 天" in label

    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)
    # 这个区间两期等长 → 不该有这条提示
    assert "两期长度不同" not in result.message


def test_维度值被数值化时仍然拆得开(kb, ds, out):
    """`is_new_user` 这类维度的值是 0/1，不能因为"它不是文本列"就判成没分组。

    知识库里 pay_uv / pay_count / refund_amount 都声明了 is_new_user，
    那恰恰是"为什么跌"最该看的一维。判据要**先按列名认**。
    """
    # call_revenue 声明了 call_order_rank——它在样例数据里是整数。
    # 桩会把「必须按 X 分组」的 X 写进 SELECT/GROUP BY。
    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25", metric="call_revenue"))
    result = _run("通话收入为什么跌", llm, kb, ds, out)

    rank = [q for q in result.queries if "call_order_rank" in (q.sql or "")]
    assert len(rank) == 2, f"该有本期/对照各一条按 call_order_rank 的拆解：{[q.sql for q in result.queries]}"
    # 关键：不能因为"这一列的值是数字"就判成没分组、然后重试三次失败
    assert all(q.ok for q in rank), [q.error for q in rank if not q.ok]


def test_预算到点时说明原因并数真实的维度(kb, ds, out, monkeypatch):
    """预算拦下的查询要说清是**预算**，维度计数要数"真拿到数的"。

    只说"没取到"读起来像数据问题（用户会去等一个永远不来的数）；
    把"尝试过"数成"拆到了"会给一份完整报告挂上假警报。
    """
    from src.config import get_settings

    monkeypatch.setattr(get_settings(), "attribution_max_queries", 2)

    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert len(result.queries) == 2, "只该发得出总计那两条"
    assert "查询数已达上限 2 条" in result.message
    assert "只拆到了 0 个" in result.message
    # 每个维度的"没取到"也要带上预算原因，不能只说"没取到"
    assert "的拆解没取到（查询数已达上限" in result.message


def test_维度结果被截断时要说出来(kb, ds, out):
    """模型给维度查询写了自己的 LIMIT 时，维度值会静默丢掉几个。

    后果不是"少几行"——是**分项加不到总数**，而模型很可能把差额写成"其余可忽略"，
    或者把整体变化全归给剩下的那几个。所以必须让它出现在「影响」列和材料里。
    """

    class Limited(AttrStubLLM):
        def complete(self, system, user, *, model, max_tokens=2000):
            if "生成 SQL" not in user and "硬性约束" not in user:
                return super().complete(system, user, model=model, max_tokens=max_tokens)
            self.prompts.append(user)
            clause = re.search(r"必须带分区字面量过滤：(.+)", user).group(1).strip()
            metric = re.search(r"【指标名称】(\S+)", user).group(1)
            grouped = re.search(r"必须按 (\S+) 分组", user)
            measure = f"sum(if(status = 'PAID', 1, 0)) AS {metric}"
            tail = f"FROM sitindw.dwd_social_call_di WHERE {clause} AND status = 'PAID'"
            if grouped:
                dim = grouped.group(1)
                return (
                    f"```sql\nSELECT {dim}, {measure} {tail} "
                    f"GROUP BY {dim} ORDER BY {dim} LIMIT 3\n```"
                )
            return f"```sql\nSELECT {measure} {tail}\n```"

    llm = Limited(intent=_intent("2026-09-24到2026-09-25"))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    dims = [q for q in result.queries if q.kind == "维度拆解"]
    assert dims and all("LIMIT 3" in q.impact for q in dims)
    material = next(p for p in llm.prompts if "【按 产品名称（app_name）】" in p)
    assert "结果被截断了" in material
    assert "其余可忽略" in material


def test_报告生成失败时数不能丢(kb, ds, out):
    """模型写不出报告时退成"只给数据"——已经查到的数不能跟着丢。"""
    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25"), fail_report=True)
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "没能生成分析报告" in result.message
    assert "本期总计" in result.message  # 查到的数还在
    assert result.queries, "查询记录不该因为报告失败就丢"


def test_没有可拆维度的卡片不做归因并说明(kb, ds, out):
    """refund_rate 是多表指标、没有 entity_columns → 照常给趋势，但必须说清为什么没归因。

    硬做会得到"看起来正常但错的对比"：多表卡片的 SQL 本来就是每天一行、指标是比率，
    「区间总计」不是一个能直接查出来的数。
    """
    llm = AttrStubLLM(
        intent=_intent("昨天", metric="refund_rate"),
    )
    result = _run("退款率昨天为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "没做归因" in result.message
    assert "entity_columns" in result.message
    assert not result.queries, "降级路径不该产生归因查询记录"


# ---------------------------------------------------------------------------
# 用户的假定方向
# ---------------------------------------------------------------------------


def test_用户假定的方向与实际不符时要说出来(kb, ds, out):
    """用户说"为什么涨"，实际是跌——这本身就是要告诉他的一条结论。"""
    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25", premise="up"))
    result = _run("订单为什么涨", llm, kb, ds, out)

    assert result.ok, result.message
    assert "涨" in result.message and "跌" in result.message


def test_没说方向时不报假警报(kb, ds, out):
    llm = AttrStubLLM(intent=_intent("2026-09-24到2026-09-25", premise=""))
    result = _run("订单为什么跌", llm, kb, ds, out)

    assert result.ok, result.message
    assert "你说的是" not in result.message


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
