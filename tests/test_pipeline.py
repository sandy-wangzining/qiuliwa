"""端到端：自然语言 → SQL → 结果 → 图表。

用桩 LLM 驱动，不需要真实模型也不需要网络。fixture 数据源是 SQLite，
模型生成的 SQL 会被**真实执行**，所以这些断言验的是真行为，不是我们以为的行为。

重点覆盖失败路径——正常路径只有一条，失败方式有十几种。
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from src import pipeline
from src.datasource import FixtureDataSource
from src.kb import KnowledgeBase

TODAY = date(2026, 9, 26)  # 样例数据覆盖到 20260925

CALL_SQL = """
SELECT sum(amount) AS call_revenue
FROM sitindw.dwd_social_call_di
WHERE pt = '20260925' AND status = 'PAID' AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
"""
CALL_BY_APP_SQL = """
SELECT app_name, sum(amount) AS call_revenue
FROM sitindw.dwd_social_call_di
WHERE pt = '20260925' AND status = 'PAID' AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
GROUP BY app_name
ORDER BY call_revenue DESC
"""


class StubLLM:
    """按 system prompt 分派响应。sql_sequence 用来测重试：每次调用往后取一条。"""

    def __init__(
        self,
        sql: str | list[str] = CALL_SQL,
        intent: dict | None = None,
        answer: str = "昨天通话收入是这个数。",
    ):
        self.sql_sequence = sql if isinstance(sql, list) else [sql]
        self.calls = 0
        self.intent = intent or {
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": [],
        }
        self.answer = answer
        self.prompts: list[str] = []

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        if "解析器" in system:
            return json.dumps(self.intent, ensure_ascii=False)
        if "可视化专家" in system:
            rows = int(re.search(r"共 (\d+) 行", user).group(1))
            # 图上的点要逐点等于查询结果（chart.validate_option 现在核数值），桩也得照抄
            # prompt 里的数据——编的数会被拦下、图降级成"只给数据"，用例就验不到出图那一段
            payload = json.loads(re.search(r"^(\[.*\])$", user, re.M).group(1))
            hint = re.search(r"【要画的指标】(\S+?)（", user)
            key = hint.group(1) if hint else list(payload[0])[-1]  # 没给提示就取最后一列
            return json.dumps(
                {
                    "title": "通话收入",
                    "xAxis": {"type": "category", "data": [f"c{i}" for i in range(rows)]},
                    "yAxis": {"type": "value"},
                    "series": [{"type": "bar", "data": [row[key] for row in payload]}],
                },
                ensure_ascii=False,
            )
        if "数据分析师" in system:
            return self.answer
        sql = self.sql_sequence[min(self.calls, len(self.sql_sequence) - 1)]
        self.calls += 1
        return f"```sql\n{sql}\n```"


@pytest.fixture
def kb() -> KnowledgeBase:
    return KnowledgeBase()


@pytest.fixture
def ds() -> FixtureDataSource:
    return FixtureDataSource()


@pytest.fixture
def out(tmp_path):
    """图表写到临时目录。测试不该往项目的 output/ 里丢文件。"""
    return tmp_path


def test_happy_path_end_to_end(kb, ds, out):
    llm = StubLLM()
    result = pipeline.run(
        "查一下 sitin 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert result.ok, result.message
    assert result.result is not None and result.result.row_count == 1
    assert result.result.rows[0][0] > 0
    assert result.card is not None and result.card.metric == "call_revenue"
    assert result.option is not None and result.option["series"]
    assert result.html_path is not None and Path(result.html_path).exists()
    assert "status = 'PAID' AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')" in result.sql
    assert "pt = '20260925'" in result.sql


def test_单发调用不会把内部材料当回答发出去(kb, ds, out):
    """飞书那条通道直接调 `pipeline.run`：**没有循环**，所以没人读材料、也没人写报告。

    归因的契约是"工具回材料 → 模型读完写报告"，这条路上后半截不存在。要是照走，
    返回的 `data_only` 结果会被 `lark.answer_card()` 原样当卡片正文发出去——
    用户收到的是一份带 `[根据用户问题填写标题]` 的模板。所以这里退回普通路径：
    照给趋势 + 说清这条通道做不了原因分析。
    """
    llm = StubLLM(
        intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": [],
            "attribution": True,
        }
    )
    result = pipeline.run("昨天通话收入为什么跌", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert result.ok, result.message
    assert not result.data_only, "没有循环驱动时不能回材料"
    assert "【统计范围】" not in result.message
    assert "输出格式规范" not in result.message, "报告模板属于系统提示词，不该跟着数据发给用户"
    assert "根据用户问题填写标题" not in result.message
    assert "这条通道里没有「模型读完数据写报告」那一环" in result.message, "要如实说清做不了归因"
    assert result.result is not None, "该给的数还是要给"


@pytest.mark.parametrize("wrong_source", ["dwd_social_call_di", "other_project.dwd_trade_payment_di"])
def test_metric_cannot_switch_to_another_source(kb, ds, out, monkeypatch, wrong_source):
    executed = []
    execute = ds.execute

    def record(sql, **kwargs):
        executed.append(sql)
        return execute(sql, **kwargs)

    monkeypatch.setattr(ds, "execute", record)
    llm = StubLLM(
        sql=[
            f"SELECT count(1) AS pay_count FROM {wrong_source} WHERE pt = '20260925'",
            "SELECT count(1) AS pay_count FROM sitindw.dwd_trade_payment_di WHERE pt = '20260925'",
        ],
        intent={"metric": "pay_count", "time": {"expr": "昨天"}},
    )
    result = pipeline.run(
        "昨天的付费笔数", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )
    assert result.ok, result.message
    assert llm.calls == 2, "来源错误应在执行前拒绝，并带错误回灌给模型"
    assert len(executed) == 1
    assert "FROM sitindw.dwd_trade_payment_di" in executed[0]


def test_dimension_split_produces_multiple_rows(kb, ds, out):
    llm = StubLLM(
        sql=CALL_BY_APP_SQL,
        intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["app_name"],
        },
    )
    result = pipeline.run(
        "拆一下 sitin 昨天各产品的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY,
        output_dir=out,
    )

    assert result.ok, result.message
    assert result.result.row_count > 1
    assert result.result.columns[0] == "app_name"
    assert "GROUP BY app_name" in result.sql
    assert llm.calls == 1


def test_required_filter_is_injected_into_prompt(kb, ds, out):
    """卡片声明的固定过滤必须进 prompt——不加 status='PAID' 口径就错了。"""
    llm = StubLLM()
    pipeline.run("sitindw 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)
    sql_prompts = [p for p in llm.prompts if "硬性约束" in p]
    assert "status = 'PAID'" in sql_prompts[-1]
    assert "order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')" in sql_prompts[-1]
    assert "pt = '20260925'" in sql_prompts[-1]


def test_分区条件以代码算的为准_问题里的日期不能覆盖它(kb, ds, out):
    """「用户问题」在 prompt 最末（对模型最近），模型会照抄问题里写的日期，
    而不是照抄代码算好的分区条件。

    普通取数时两者一致，看不出来；**归因时必然冲突**——问题里的日期是本期的，
    而查对照期要用另一段。实测（真模型）模型三次都照抄了问题的日期、三次被护栏拦下，
    整条对照期查询失败。所以 prompt 里必须明说以分区条件为准。

    这一条同时钉住第二层保险：真照抄了的话，护栏会**拦下**而不是静默查错区间。
    """
    llm = StubLLM()
    pipeline.run("sitindw 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)
    sql_prompts = [p for p in llm.prompts if "硬性约束" in p]
    assert "以这一条为准" in sql_prompts[-1], "分区条件必须被声明为权威来源"

    # 第二层保险：照着问题里的日期写（和算出来的不符）→ 护栏拦下
    wrong = (
        "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260924' AND status = 'PAID' AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')"
    )
    llm2 = StubLLM(sql=wrong)
    result = pipeline.run("sitin 昨天的通话收入", llm=llm2, kb=kb, datasource=ds, today=TODAY, output_dir=out)
    assert not result.ok
    assert "超出了统计区间" in result.message


def test_date_锚定的卡片普通跨天取数要明确拒绝(kb, ds, out):
    """`last_visit_date = '{date}'` 只能锚一天。普通跨天取数以前会拿起始日算，
    正文却把整个区间写成「统计范围」——数字是单日的、标签是一周的。
    """
    llm = StubLLM(
        intent={
            "metric": "dau",
            "entity": None,
            "time": {"expr": "2026-09-19到2026-09-25"},
            "dimensions": [],
        }
    )
    result = pipeline.run("9月19到25的日活", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert not result.ok
    assert "只能一天一天地问" in result.message
    assert not llm.calls, "被拒的查询不该再让模型写 SQL"


def test_滚动窗口卡片跨天不分组要明确拒绝(kb, ds, out):
    """近 7 天滚动计数的分区不能跨天相加：相邻窗口大面积重叠，sum 会把同一批
    消息重复计入。按天分组是安全的（每行是当天分区的值），所以只拦不分组的多天查询。
    """
    llm = StubLLM(
        intent={
            "metric": "female_reply_rate",
            "entity": None,
            "time": {"expr": "2026-09-19到2026-09-25"},
            "dimensions": [],
        }
    )
    result = pipeline.run(
        "上周的女方回复率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert not result.ok
    assert "按天分组" in result.message
    assert not llm.calls, "被拒的查询不该再让模型写 SQL"


def test_滚动窗口只在按天分组时放行():
    """跨天允许的唯一粒度是「按天」：每行是当天分区的滚动值，逐日可比。

    按周/月汇总会把 7 个重叠窗口加起来，不分组则是整段求和——两种都没有含义。
    """
    from src.tools.query_metric import _daily_series_only

    assert _daily_series_only(["day"])
    assert not _daily_series_only([])
    assert not _daily_series_only(["week"])
    assert not _daily_series_only(["day", "month"])


def test_渠道实体过滤按_lower_比较(kb, ds, out):
    """渠道字典给的是 `Facebook`，XMP 表里却是 `facebook`——同一个渠道两种写法。

    实体过滤如果按原样比较大小写，换一张表就查 0 行；这里钉住生成的片段是
    `lower(channel) = lower('Facebook')`，并且护栏认这个写法。
    """
    sql = (
        "SELECT sum(spend) AS ug_spend FROM sitindw.dws_ug_level_stat_di "
        "WHERE pt = '20260925' AND level = 'campaign' AND lower(channel) = lower('Facebook')"
    )
    llm = StubLLM(
        sql=sql,
        intent={
            "metric": "ug_spend",
            "entity": {"type": "channel", "value": "Facebook"},
            "time": {"expr": "昨天"},
            "dimensions": [],
        },
    )
    result = pipeline.run(
        "Facebook 昨天的投放花费", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert result.ok, result.message
    assert "lower(channel) = lower('Facebook')" in result.sql
    assert llm.calls == 1


def test_guard_failure_feeds_error_back_and_retries(kb, ds, out):
    """护栏拦下第一版 SQL 后，错误要回灌进下一轮 prompt，第二版才对。"""
    bad = "SELECT * FROM sitindw.dwd_social_call_di WHERE pt = '20260925'"
    llm = StubLLM(sql=[bad, CALL_SQL])
    result = pipeline.run("sitin 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert result.ok, result.message
    assert llm.calls == 2, "第一版应被拦下并重试"
    sql_prompts = [p for p in llm.prompts if "硬性约束" in p]
    assert "SELECT *" in sql_prompts[-1], "拒绝原因必须回灌给模型"
    assert "禁止 SELECT *" in sql_prompts[-1]


def test_retry_exhausted_reports_instead_of_pretending(kb, ds, out):
    bad = "SELECT user_id FROM sitindw.no_such_table WHERE pt = '20260925'"
    llm = StubLLM(sql=bad)
    result = pipeline.run("sitin 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert not result.ok
    assert "重试" in result.message
    assert bad.split("\n")[0] in result.message, "失败时要把最后一版 SQL 打出来交人工"


def test_metric_not_in_knowledge_base_is_reported_not_guessed(kb, ds, out):
    llm = StubLLM(
        intent={
            "metric": "付费率",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": [],
        }
    )
    result = pipeline.run("sitin 昨天的付费率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert not result.ok
    assert "还没有录入知识库" in result.message
    assert "付费率" in result.message


def test_missing_metric_asks_instead_of_assuming(kb, ds, out):
    llm = StubLLM(intent={"metric": "", "time": {"expr": "昨天"}, "dimensions": []})
    result = pipeline.run("查一下昨天的情况", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert not result.ok
    assert "没听出你要查哪个指标" in result.message


def test_partition_not_ready_says_so_and_never_reports_zero(kb, ds, out):
    """最危险的失败方式：分区没产出却报 0。这里断言它明确说查不到。"""
    llm = StubLLM(intent={"metric": "call_revenue", "time": {"expr": "2026-09-01"}, "dimensions": []})
    result = pipeline.run(
        "sitin 2026-09-01 的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert not result.ok
    assert "没有数据" in result.message or "查不到" in result.message
    assert "这不是 0" in result.message or "未产出" in result.message


def test_unknown_entity_is_rejected_not_fuzzy_matched(kb, ds, out):
    llm = StubLLM(
        intent={
            "metric": "call_revenue",
            "entity": {"type": "app", "value": "不存在的应用"},
            "time": {"expr": "昨天"},
            "dimensions": [],
        }
    )
    result = pipeline.run(
        "不存在的应用 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert not result.ok
    assert "业务字典里没有" in result.message


def test_dimension_not_declared_on_card_is_rejected(kb, ds, out):
    """模型不能自己发明维度名——卡片没声明的维度直接拦。"""
    llm = StubLLM(
        intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["country"],
        }
    )
    result = pipeline.run(
        "按国家拆 sitin 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY,
        output_dir=out,
    )

    assert not result.ok
    assert "不支持按 country 拆分" in result.message
    assert "app_name" in result.message, "报错要告诉用户有哪些维度可用"


def test_approver_can_cancel_before_execution(kb, ds, out):
    """命令行的"先看 SQL 再执行"。"""
    llm = StubLLM()
    result = pipeline.run(
        "sitin 昨天的通话收入",
        llm=llm,
        kb=kb,
        datasource=ds,
        approve=lambda sql: False,
        today=TODAY,
    )
    assert not result.ok
    assert result.message == "已取消执行。"
    assert result.sql


def test_chart_data_mismatch_is_caught_by_validator():
    """图表数据点数和结果行数对不上时必须拦——画的数和查出的数不一致是最危险的失败。"""
    from src.chart import validate_option

    option = {"series": [{"type": "bar", "data": [1, 2, 3]}]}
    reason = validate_option(option, row_count=5)
    assert reason and "3 个点" in reason and "5 行" in reason
    assert validate_option({"series": [{"data": [1]}]}, 1) == ""


def test_partition_timezone_comes_from_card(kb, ds):
    """时区是卡片属性：sitindw 里除了投放表按北京时间，其余都是美东。"""
    ad_card = kb.match_metric("投放花费")
    pay_card = kb.match_metric("支付金额")
    call_card = kb.match_metric("通话收入")
    assert ad_card.partition.key == "pt" and pay_card.partition.key == "pt"
    assert ad_card.partition.timezone == "Asia/Shanghai", "投放账号挂在北京时区"
    assert pay_card.partition.timezone == "America/New_York"
    assert call_card.partition.timezone == "America/New_York"
    assert ad_card.partition.key != "dt", "sitindw 没有 dt 分区"


def test_default_timezone_is_us_eastern():
    """新卡片不写时区时默认美东——这是 sitindw 的多数情况，也是最安全的默认。"""
    from src.models import PartitionSpec

    assert PartitionSpec().timezone == "America/New_York"
    assert PartitionSpec().key == "pt"


def test_同一时刻两套卡片按各自分区时区算昨天(kb, monkeypatch):
    """服务按指标卡片的 partition.timezone 算分区，不是按服务器本地时区。

    UTC 2026-04-01 02:00：投放卡片（Asia/Shanghai）的「昨天」是 03-31，
    支付卡片（America/New_York）的「昨天」是 03-30。两套卡片同时问同一个词，
    查的分区本来就不同——正文和 SQL 必须显示实际分区，不能只写「昨天」。
    """
    import src.partition as partition_module
    from src.models import Intent, TimeSlot
    from src.tools.query_metric import resolve_time_safe

    fixed = datetime(2026, 4, 1, 2, 0, tzinfo=timezone.utc)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed

    monkeypatch.setattr(partition_module, "datetime", FixedDateTime)
    ad_intent = Intent(metric="ug_spend", time=TimeSlot(expr="昨天"))
    pay_intent = Intent(metric="payment_amount", time=TimeSlot(expr="昨天"))
    assert resolve_time_safe(ad_intent, kb.match_metric("投放花费"), None).resolved == "2026-03-31"
    assert resolve_time_safe(pay_intent, kb.match_metric("支付金额"), None).resolved == "2026-03-30"


# ---------------------------------------------------------------------------
# 多表指标：SQL 由代码拼，模型不写
# ---------------------------------------------------------------------------

REFUND_RATE_INTENT = {
    "metric": "refund_rate",
    "entity": None,
    "time": {"expr": "昨天"},
    "dimensions": [],
}


def _fixture_sums(day: str = "20260925") -> tuple[float, float]:
    """从样例 CSV 独立算一遍分子分母，用来核对流水线的结果。"""
    import pandas as pd

    base = Path(__file__).resolve().parent / "fixtures"
    refund = pd.read_csv(base / "dwd_trade_refund_di.csv")
    payment = pd.read_csv(base / "dwd_trade_payment_di.csv")
    return (
        float(refund[refund["pt"] == int(day)]["amount"].sum()),
        float(payment[payment["pt"] == int(day)]["amount"].sum()),
    )


def test_多表指标端到端(kb, ds, out):
    llm = StubLLM(intent=REFUND_RATE_INTENT)
    result = pipeline.run("昨天的退款率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert result.ok, result.message
    assert result.card is not None and result.card.metric == "refund_rate"
    assert result.result is not None and result.result.row_count == 1
    assert "refund_rate" in result.result.columns


def test_多表指标的真单日在缺末端时回退到两表共有的前一天(kb, ds, out):
    """A1 回归：09-27 问「昨天」= 09-26，两张表都只到 09-25。

    真单日要按回退上限逐日点查共同分区；以前多表路径会直接失败，把一次
    正常的 T-1 查询变成"数据未产出"。
    """
    llm = StubLLM(intent=REFUND_RATE_INTENT)
    result = pipeline.run(
        "昨天的退款率",
        llm=llm,
        kb=kb,
        datasource=ds,
        today=date(2026, 9, 27),
        output_dir=out,
    )

    assert result.ok, result.message
    assert result.sql.count("pt = '20260925'") == 2
    assert "20260926 分区尚未产出" in result.partition_note
    assert "回退到 20260925" in result.partition_note


def test_多表指标的_sql_不让模型写(kb, ds, out):
    """这是整个多表设计的意义所在。

    关联键漏一个、左右表调个顺序，数字就虚高几倍而界面上看不出来。
    所以多表 SQL 由代码拼——如果模型被问了一次，说明路走错了。
    """
    llm = StubLLM(intent=REFUND_RATE_INTENT)
    pipeline.run("昨天的退款率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert llm.calls == 0, "多表指标的 SQL 不该让模型写"
    assert not any("硬性约束" in prompt for prompt in llm.prompts), "没让模型写 SQL，就不该给它 SQL 模板"


def test_多表指标的_sql_两张表都带分区(kb, ds, out):
    """两边分区必须对齐，否则是「今天的分子比有史以来的分母」。"""
    llm = StubLLM(intent=REFUND_RATE_INTENT)
    result = pipeline.run("昨天的退款率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert result.sql.count("pt = '20260925'") == 2
    assert "dwd_trade_refund_di" in result.sql and "dwd_trade_payment_di" in result.sql


def test_多表指标的值和独立计算一致(kb, ds, out):
    """比值算对没有，拿样例数据独立算一遍对。

    这条比"跑通了"重要得多：分子分母搞反、关联放大，结果都是**看着正常的数字**，
    只有和独立计算对上才能证明口径没错。
    """
    llm = StubLLM(intent=REFUND_RATE_INTENT)
    result = pipeline.run("昨天的退款率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    refund_sum, payment_sum = _fixture_sums()
    row = dict(zip(result.result.columns, result.result.rows[0], strict=False))
    assert row["refund"] == pytest.approx(refund_sum, rel=1e-9)
    assert row["payment"] == pytest.approx(payment_sum, rel=1e-9)
    assert row["refund_rate"] == pytest.approx(refund_sum / payment_sum, rel=1e-9)


def test_多表指标分子分母都进结果(kb, ds, out):
    """分子分母要能看到——只给一个率，用户没法判断它是不是离谱。"""
    llm = StubLLM(intent=REFUND_RATE_INTENT)
    result = pipeline.run("昨天的退款率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)
    assert {"refund", "payment", "refund_rate"} <= set(result.result.columns)


def test_多表指标不接受业务维度(kb, ds, out):
    """多表卡片没有声明业务维度；要求按渠道拆时必须明确拒绝。

    以前是静默忽略：用户问「各渠道的退款率」会拿到一个看着正常的总量，
    解读还会把它说成"只有一个渠道"——这和返回错数是同一类失败。
    """
    intent = {**REFUND_RATE_INTENT, "dimensions": ["渠道"]}
    result = pipeline.run(
        "昨天各渠道的退款率", llm=StubLLM(intent=intent), kb=kb, datasource=ds,
        today=TODAY, output_dir=out,
    )

    assert not result.ok
    assert result.card is not None and result.card.metric == "refund_rate"
    assert "不支持按「渠道」拆解" in result.message
    assert result.sql == "", "被拒的一轮不该生成 SQL"


def test_分量表分区没产出时报错而不是给数(kb, ds, out, monkeypatch):
    """一边有数一边没数时算出来的比率看着正常，实际毫无意义。

    必须明确说"查不到"，不能报一个 0% —— 0% 是个看起来完全合理的值。
    """
    real_list = ds.list_partitions
    real_exists = ds.partition_exists

    def _is_refund(table):
        return table.replace("`", "").endswith("dwd_trade_refund_di")

    def refund_missing(table, partition_key, *, is_cancelled=None, deadline=0.0):
        if _is_refund(table):
            return []
        return real_list(
            table, partition_key, is_cancelled=is_cancelled, deadline=deadline
        )

    def refund_missing_exists(table, partition_key, value, *, is_cancelled=None):
        # 真单日走点查；桩必须和清单保持一致，否则模拟不出"这张表一个分区都没有"。
        if _is_refund(table):
            return False
        return real_exists(table, partition_key, value, is_cancelled=is_cancelled)

    monkeypatch.setattr(ds, "list_partitions", refund_missing)
    monkeypatch.setattr(ds, "partition_exists", refund_missing_exists)
    llm = StubLLM(intent=REFUND_RATE_INTENT)
    result = pipeline.run("昨天的退款率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert not result.ok
    assert "dwd_trade_refund_di" in result.message
    assert result.sql == ""


# ---------------------------------------------------------------------------
# 模型自己发明指标
# ---------------------------------------------------------------------------

PAY_SQL = """
SELECT sum(amount) AS payment_amount
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260925'
"""

# 用户一次问了两个指标，模型"顺手"把没卡片的那个也算了
PAY_WITH_INVENTED_SQL = """
SELECT sum(amount) AS payment_amount,
       count(distinct user_id) / count(1) AS pay_rate
FROM sitindw.dwd_trade_payment_di
WHERE pt = '20260925'
"""

PAY_INTENT = {
    "metric": "payment_amount",
    "entity": None,
    "time": {"expr": "昨天"},
    "dimensions": [],
}


def test_模型自行发明的指标列会被喂回去删掉(kb, ds, out):
    """用户一次问两个指标时，模型会顺手把没卡片的那个也算出来。

    表名合法、分区合法、口径过滤也都在，护栏拦不住它——但那一列的口径是模型
    当场发明的，而它和其它列长得一模一样，用户分不出来。所以喂回 prompt 让它删掉。
    """
    llm = StubLLM(sql=[PAY_WITH_INVENTED_SQL, PAY_SQL], intent=PAY_INTENT)
    result = pipeline.run(
        "昨天的支付金额和付费率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert result.ok, result.message
    assert "pay_rate" not in result.result.columns
    assert list(result.result.columns) == ["payment_amount"]
    # 第二次生成的 SQL 里不该再出现那一列
    assert "pay_rate" not in result.sql


def test_发明的指标改不掉就如实报错(kb, ds, out):
    """模型坚持要算，就不能把它发明的数端给用户。"""
    llm = StubLLM(sql=PAY_WITH_INVENTED_SQL, intent=PAY_INTENT)
    result = pipeline.run(
        "昨天的支付金额和付费率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert not result.ok
    assert "pay_rate" in result.message


def test_卡片声明的维度不算发明(kb, ds, out):
    """按维度拆出来的列是卡片声明过的，不能误伤。"""
    llm = StubLLM(
        sql="""
        SELECT app_name, sum(amount) AS payment_amount
        FROM sitindw.dwd_trade_payment_di
        WHERE pt = '20260925'
        GROUP BY app_name
        """,
        intent={**PAY_INTENT, "dimensions": ["app_name"]},
    )
    result = pipeline.run(
        "昨天各产品的支付金额", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )
    assert result.ok, result.message
    assert set(result.result.columns) == {"app_name", "payment_amount"}


def test_多表指标的分量列不算发明(kb, ds, out):
    """分子分母是卡片声明过的分量，是多表指标的正常输出。"""
    llm = StubLLM(intent=REFUND_RATE_INTENT)
    result = pipeline.run("昨天的退款率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)
    assert result.ok, result.message
    assert {"refund", "payment", "refund_rate"} <= set(result.result.columns)


def test_单表比率指标也认得出是比率(kb):
    """ROAS 的表达式是 `sum(revenue) / nullif(sum(spend), 0) AS ug_roas`。

    分子分母是聚合式子，结果里只有一列 roas——认不出这一点的话，
    「上周各渠道的 ROAS」会把三个渠道的比率加起来，给出一个没有含义的合计。
    """
    from src.interpret import build_headline
    from src.models import QueryResult
    from src.tools.query_metric import _ratio_hint

    card = kb.match_metric("ROAS")
    result = QueryResult(
        sql="s", table="t", partition="p",
        columns=["channel", "ug_roas"],
        rows=[["Facebook", 1.2], ["Google", 0.8], ["TikTok", 2.0]],
        row_count=3,
    )
    is_ratio, columns = _ratio_hint(card, result)
    assert is_ratio, "ROAS 是比率，多行时不能求和"
    assert columns is None, "分子分母是聚合式子，结果里没有这两列"

    text = build_headline(result, card.definition, "ug_roas", is_ratio, columns)
    assert "合计" not in text
    assert "比率不跨行相加" in text


def test_多表比率能算出整体值(kb, ds, out):
    """退款率的分子分母就在结果里，所以能给 sum(退款)/sum(支付)。"""
    from src.tools.query_metric import _ratio_hint

    llm = StubLLM(intent=REFUND_RATE_INTENT)
    result = pipeline.run("昨天的退款率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)
    is_ratio, columns = _ratio_hint(result.card, result.result)
    assert is_ratio and columns == ("refund", "payment")


def test_参考_sql_进了_prompt(kb, ds, out):
    """给一个已验证的例子，比用文字描述口径强得多。

    但占位符必须换掉——留着 {partition} 或者写死的日期，模型会照抄一个过期日期，
    而那个日期恰好能跑通、恰好返回空结果，看起来像"那天没数据"。
    """
    llm = StubLLM()
    pipeline.run("查一下 sitin 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    prompt = [p for p in llm.prompts if "硬性约束" in p][-1]
    assert "【参考 SQL】" in prompt
    assert "where pt = '20260925'" in prompt, "占位符要换成本次要查的分区"
    assert "{partition}" not in prompt and "{pt}" not in prompt


def test_参考_sql_里写死了日期会被测出来(kb):
    """写死日期是这张卡片最容易犯的错，得有一条测试专门拦它。"""
    import re

    from src.partition import render_reference_sql

    # 正常写法：占位符换成真实值
    assert render_reference_sql("where {partition}", "pt = '20260925'") == "where pt = '20260925'"
    assert render_reference_sql("where pt = '{pt}'", "pt = '20260925'") == "where pt = '20260925'"

    for card in kb.cards:
        # 占位符换完之后不该再剩下 8 位日期（剩下的就是写死的）
        rendered = render_reference_sql(card.reference_sql, "pt = '20260925'")
        leftovers = re.findall(r"'(20\d{6})'", rendered.replace("'20260925'", ""))
        assert not leftovers, f"{card.metric} 的参考 SQL 里有写死的日期：{leftovers}"


# ---------------------------------------------------------------------------
# 异常兜底与取消：失败也要说得出话
# ---------------------------------------------------------------------------


class ExplodingLLM:
    """一调用就炸——模拟 LLM 网关超时 / 连接被掐。"""

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        from src.llm import LLMError

        raise LLMError("网关超时")

    def complete_with_tools(self, *a, **k):
        return self.complete(*a[:2], model=k.get("model", ""))


def test_llm_网关炸了也要给出可读的失败(kb, ds, out):
    """工具的两个入口（agent / pipeline）都必须兜住意外异常。

    走 agent 的有 `loop._safe_run` 兜底；走 `pipeline.run` 的（飞书通道）没有——
    异常会一路穿透到线程里，用户那边是**完全静默**：没有回复，也没有报错。
    """
    result = pipeline.run(
        "sitin 昨天的通话收入", llm=ExplodingLLM(), kb=kb, datasource=ds, today=TODAY, output_dir=out
    )
    assert not result.ok
    assert "取数过程中出错" in result.message
    assert "网关超时" in result.message, "真实错因要留着，不然排障只能看日志"


def test_取消的请求不会再花一次_llm_调用(kb, ds, out):
    """客户端断开后，工具在下一个检查点就该停手。

    每一次重试都是一次 LLM 调用 + 一次按扫描量计费的查询，用户已经不在等了。
    """
    import threading

    from src.harness.base import ToolContext
    from src.tools.query_metric import QueryMetricTool

    cancel = threading.Event()
    cancel.set()
    llm = StubLLM()
    tool_result = QueryMetricTool().run(
        {"question": "sitin 昨天的通话收入"},
        ToolContext(
            kb=kb, datasource=ds, llm=llm, output_dir=out, today=TODAY, cancel=cancel
        ),
    )
    assert not tool_result.ok
    assert "已取消" in tool_result.message
    assert llm.prompts == [], "已经取消了就不该再调用 LLM"


def test_度量列换个别名不算发明指标(kb, ds, out):
    """卡片写的是 `AS payment_amount`，模型写成 `AS total`。

    结果里只有一个数值列、值也是对的，那只是命名不同——不是"多算了一个口径"。
    以前这种情况会被判成发明指标并回灌一句"多出了卡片没有定义的列"，
    白烧一轮重试。真正的多算（PAY_WITH_INVENTED_SQL 那种两列）仍然要拦。
    """
    llm = StubLLM(
        sql="""
        SELECT sum(amount) AS total
        FROM sitindw.dwd_trade_payment_di
        WHERE pt = '20260925'
        """,
        intent=PAY_INTENT,
    )
    result = pipeline.run(
        "昨天各产品的支付金额", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )
    assert result.ok, result.message
    assert list(result.result.columns) == ["total"]
    assert llm.calls == 1, "不该因为改了别名就重来一次"


# ---------------------------------------------------------------------------
# 时间粒度与区间：按月/按年汇总、任意区间都是正常需求
# ---------------------------------------------------------------------------


class _WindowLLM:
    """SQL 里的分区区间从 prompt 里抠出来，避免把日期写死在测试里。"""

    def __init__(self, intent: dict, group_expression: str = "substr(pt, 1, 6)",
                 alias: str = "stat_month"):
        self.intent = intent
        self.group_expression = group_expression
        self.alias = alias
        self.prompts: list[str] = []

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        if "解析器" in system:
            return json.dumps(self.intent, ensure_ascii=False)
        if "可视化专家" in system:
            rows = int(re.search(r"共 (\d+) 行", user).group(1))
            # 同上：点数对还不够，数值也得逐点来自结果
            payload = json.loads(re.search(r"^(\[.*\])$", user, re.M).group(1))
            hint = re.search(r"【要画的指标】(\S+?)（", user)
            key = hint.group(1) if hint else list(payload[0])[-1]
            return json.dumps(
                {"title": "t", "xAxis": {"type": "category", "data": [f"m{i}" for i in range(rows)]},
                 "yAxis": {"type": "value"},
                 "series": [{"type": "bar", "data": [row[key] for row in payload]}]},
                ensure_ascii=False,
            )
        if "数据分析师" in system:
            return "按月分布平稳。"
        window = re.search(r"必须带分区字面量过滤：pt >= '(\d{8})' AND pt <= '(\d{8})'", user)
        if window:
            where = f"pt >= '{window.group(1)}' AND pt <= '{window.group(2)}'"
        else:
            day = re.search(r"必须带分区字面量过滤：pt = '(\d{8})'", user).group(1)
            where = f"pt = '{day}'"
        return (
            f"```sql\nSELECT {self.group_expression} AS {self.alias}, "
            f"sum(amount) AS payment_amount\n"
            f"FROM sitindw.dwd_trade_payment_di\nWHERE {where}\n"
            f"GROUP BY {self.group_expression}\nORDER BY {self.alias}\n```"
        )


def test_按月汇总能正常取数(kb, ds, out):
    """「按月汇总」是最正常的取数需求，不该被"卡片没声明月"拦下来。"""
    llm = _WindowLLM(
        {"metric": "payment_amount", "entity": None, "time": {"expr": "2026年"},
         "dimensions": ["月"]}
    )

    result = pipeline.run(
        "查一下2026年每个月的总收入，不分app，按月汇总就行",
        llm=llm, kb=kb, datasource=ds, today=date(2026, 9, 27), output_dir=out,
    )

    assert result.ok, result.message
    assert result.result.columns[0] == "stat_month"
    assert "GROUP BY substr(pt, 1, 6)" in result.sql
    assert any("硬性约束" in prompt for prompt in llm.prompts), "时间粒度和分区必须传给 SQL 模型"
    # 样例数据从 20260912 起：请求「2026年」被裁到历史起点，并如实说明
    assert "pt >= '20260912'" in result.sql, "实际生效的区间要落到 SQL 里"
    assert "早于" in result.partition_note and "历史起点" in result.partition_note


def test_按月分组漏写会被拦(kb, ds, out):
    """模型不按算好的表达式分组（比如直接 group by pt）→ 粒度不对，必须拦。"""
    llm = _WindowLLM(
        {"metric": "payment_amount", "entity": None, "time": {"expr": "2026年"},
         "dimensions": ["月"]},
        group_expression="pt", alias="stat_date",
    )

    result = pipeline.run(
        "查一下2026年每个月的总收入，按月汇总就行",
        llm=llm, kb=kb, datasource=ds, today=date(2026, 9, 27), output_dir=out,
    )

    assert not result.ok
    assert "时间粒度" in result.message


def test_业务维度漏写会被拦(kb, ds, out):
    """模型把 platform 换成 pay_source 也会跑通，但回答的是另一个问题。"""
    wrong = (
        "SELECT pay_source, sum(amount) AS payment_amount "
        "FROM sitindw.dwd_trade_payment_di WHERE pt = '20260925' GROUP BY pay_source"
    )
    right = (
        "SELECT platform, sum(amount) AS payment_amount "
        "FROM sitindw.dwd_trade_payment_di WHERE pt = '20260925' GROUP BY platform"
    )
    llm = StubLLM(sql=[wrong, right], intent={
        "metric": "payment_amount", "time": {"expr": "昨天"}, "dimensions": ["平台"],
    })

    result = pipeline.run(
        "昨天各平台的支付金额", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out,
    )

    assert result.ok, result.message
    assert "GROUP BY platform" in result.sql
    assert any("分组列" in prompt for prompt in llm.prompts), "必须把缺失的维度反馈给模型"


def test_显式区间能取数(kb, ds, out):
    """「X 到 Y」这种写法也要能用（fixture 覆盖 20260912~20260925）。"""
    # 用户没要求分组 → SQL 就是一个汇总值（护栏的 prompt 也是这么要求的）
    class _RangeLLM(_WindowLLM):
        def complete(self, system, user, *, model, max_tokens=2000):
            if "硬性约束" not in user:
                return super().complete(system, user, model=model, max_tokens=max_tokens)
            self.prompts.append(user)
            window = re.search(r"必须带分区字面量过滤：pt >= '(\d{8})' AND pt <= '(\d{8})'", user)
            return (
                "```sql\nSELECT sum(amount) AS payment_amount\n"
                "FROM sitindw.dwd_trade_payment_di\n"
                f"WHERE pt >= '{window.group(1)}' AND pt <= '{window.group(2)}'\n```"
            )

    llm = _RangeLLM(
        {"metric": "payment_amount", "entity": None,
         "time": {"expr": "2026-09-14到2026-09-16"}, "dimensions": []}
    )

    result = pipeline.run(
        "查一下2026-09-14到2026-09-16的收入",
        llm=llm, kb=kb, datasource=ds, today=date(2026, 9, 27), output_dir=out,
    )

    assert result.ok, result.message
    assert "pt >= '20260914' AND pt <= '20260916'" in result.sql
    assert result.result.row_count == 1, "没要求分组就是一个汇总值"


def test_按天汇总能取数(kb, ds, out):
    """按天粒度的表达式就是分区列本身（`pt AS stat_date`）。

    这条是回归：fixture 里 pt 是整数列，别名列会被"模型自己发明了指标列"那道检查
    误判——代码自己造的列必须排除在外。
    """
    llm = _WindowLLM(
        {"metric": "payment_amount", "entity": None,
         "time": {"expr": "2026-09-14到2026-09-16"}, "dimensions": ["天"]},
        group_expression="pt", alias="stat_date",
    )

    result = pipeline.run(
        "2026-09-14到2026-09-16 每天的收入",
        llm=llm, kb=kb, datasource=ds, today=date(2026, 9, 27), output_dir=out,
    )

    assert result.ok, result.message
    assert result.result.columns[0] == "stat_date"
    assert result.result.row_count == 3, "三天各一行"


def test_多表指标按月要明确说不支持(kb, ds, out):
    """求和类的多表指标**能**按月算（月度比率 = sum(分子)/sum(分母)）；
    去重计数类不能（把每天的去重人数加总毫无意义），那种要明确说不支持。"""
    llm = _WindowLLM(
        {"metric": "refund_rate", "entity": None, "time": {"expr": "2026年"},
         "dimensions": ["月"]}
    )

    result = pipeline.run(
        "2026年每月的退款率", llm=llm, kb=kb, datasource=ds, today=date(2026, 9, 27), output_dir=out
    )

    assert result.ok, result.message
    assert "coalesce(sum(refund), 0) / sum(payment)" in result.sql, "月度比率要从分量的合计重算"
    assert "GROUP BY substr(pt, 1, 6)" in result.sql
    # 月度值必须等于"月度分子 / 月度分母"，而不是每天比率的平均
    row = dict(zip(result.result.columns, result.result.rows[0], strict=False))
    assert row["refund_rate"] == pytest.approx(row["refund"] / row["payment"], rel=1e-9)


def test_去重计数类的多表指标不能换粒度(kb, ds, out):
    """去重计数类（分子分母靠明细关联后去重）把每天的值加总是错的，必须拦住。"""
    from src import multitable
    from src.models import (
        ComputeSpec,
        JoinSpec,
        MetricCard,
        MetricComponent,
    )

    card = MetricCard(
        metric="ring_ctr",
        aliases=["角色CTR"],
        domain="sitin",
        definition="进入页面的人数 / 曝光人数",
        layer="DWD",
        components=[
            MetricComponent(key="exposure", table="sitindw.dwd_byteplus_event_hi",
                            value="count(distinct uid)", filters=["event = 'exposure'"]),
            MetricComponent(key="entry", table="sitindw.dwd_byteplus_event_hi",
                            value="count(distinct uid)", filters=["event = 'entry'"]),
        ],
        join=JoinSpec(type="left", pre_aggregate=False, keys=["pt"], extra_keys=["uid"]),
        compute=ComputeSpec(expression="entry / exposure"),
    )

    reason = multitable.unsupported_grain_reason(card)
    assert "去重计数" in reason, reason


def test_总收入不会被路由成净营收(kb, ds, out):
    """「总收入」在支付金额的别名里，但模型偶尔会选净营收——而净营收是个**看着正常**的数
    （扣了退款），用户分不出来。代码按别名契约纠正，并把纠正写进过程里。"""

    class MisrouteLLM(_WindowLLM):
        """故意把「总收入」解析成 net_revenue（实测真模型会这么干，而且同一句两次结果不同）。"""

        def complete(self, system, user, *, model, max_tokens=2000):
            if "解析器" in system:
                return json.dumps(
                    {"metric": "net_revenue", "entity": None, "time": {"expr": "2026年"},
                     "dimensions": ["月"]},
                    ensure_ascii=False,
                )
            return super().complete(system, user, model=model, max_tokens=max_tokens)

    result = pipeline.run(
        "查一下2026年每个月的总收入，不分app，按月汇总就行",
        llm=MisrouteLLM({}), kb=kb, datasource=ds, today=date(2026, 9, 27), output_dir=out,
    )

    assert result.ok, result.message
    assert result.card.metric == "payment_amount", "别名契约：总收入 → 支付金额"
    assert any("别名契约" in s for s in result.steps), "纠正必须写进过程，可审计"


def test_带减法标记时不动模型的净类选择(kb, ds, out):
    """「扣掉退款后的收入」说得很清楚，模型选净营收是对的，代码不该纠正它。"""

    class NetLLM(_WindowLLM):
        def complete(self, system, user, *, model, max_tokens=2000):
            if "解析器" in system:
                return json.dumps(
                    {"metric": "net_revenue", "entity": None, "time": {"expr": "2026年"},
                     "dimensions": []},
                    ensure_ascii=False,
                )
            return super().complete(system, user, model=model, max_tokens=max_tokens)

    result = pipeline.run(
        "2026年扣掉退款后的收入",
        llm=NetLLM({}), kb=kb, datasource=ds, today=date(2026, 9, 27), output_dir=out,
    )

    assert result.ok, result.message
    assert result.card.metric == "net_revenue"
    assert not any("别名契约" in s for s in result.steps)


def test_结果被截断时必须说出来(kb, ds, out, monkeypatch):
    """行数顶到上限时，用户必须知道"这不是全量"。

    `truncated` 这个字段以前一直没人写：结果被 LIMIT 截断，而回答里的"合计"
    看起来是全量合计——正是这个系统最怕的"看起来正常但不对"。
    """
    from src.config import get_settings

    monkeypatch.setattr(get_settings(), "row_limit", 2)
    llm = StubLLM(
        sql=CALL_BY_APP_SQL,
        intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["app_name"],
        },
    )

    result = pipeline.run(
        "拆一下昨天各产品的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert result.ok, result.message
    assert result.result.truncated is True
    assert "行数上限" in result.message
    assert "只取了前 2 行" in result.message


def test_sql_自带_limit_但没顶到就不能报截断(kb, ds, out):
    """**假警报同样有害**：模型经常随手写 `LIMIT 1000`，而结果只有二十几行。

    以前只要看到模型写了小于上限的 LIMIT 就提示"只取了前 N 行、合计可能不是全量"，
    可那条结果其实是完整的。提示一多，真正截断时那句话就没人看了。
    """
    llm = StubLLM(
        sql=CALL_BY_APP_SQL + "\nLIMIT 1000",
        intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["app_name"],
        },
    )

    result = pipeline.run(
        "拆一下昨天各产品的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert result.ok, result.message
    assert result.result.row_count < 1000
    assert not result.result.truncated
    assert "只取了前" not in result.message
    assert "可能不是全量" not in result.message


def test_sql_自带_limit_且真顶到时必须说出来(kb, ds, out):
    """真顶到模型自己写的 LIMIT 时，仍然要说"合计可能不是全量"。"""
    llm = StubLLM(
        sql=CALL_BY_APP_SQL + "\nLIMIT 2",
        intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["app_name"],
        },
    )

    result = pipeline.run(
        "拆一下昨天各产品的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )

    assert result.ok, result.message
    assert result.result.row_count == 2
    assert result.result.truncated is True
    assert "只取了前 2 行" in result.message


# ---------------------------------------------------------------------------
# 分区检查失败（权限 / 网络）：不能谎报成"没产出"
# ---------------------------------------------------------------------------


def test_查不出分区状态时说的是查不出来而不是没数据(kb, out):
    """"分区没产出"和"查不出分区状态"要分成两句话。

    前者等一等就有，后者等多久都没有——以前数据源把任何异常都吞成 False，
    用户看到的是"分区还没有数据，请稍后再试"，然后一直等一个永远不会来的数，
    真实原因（AK 缺 list-partition 权限、表名写错、网络不通）只在服务端日志里。
    """
    from src.partition import PartitionCheckUnavailable

    class _UnavailableDS(FixtureDataSource):
        def partition_exists(self, table, partition_key, value, *, is_cancelled=None):
            raise PartitionCheckUnavailable(
                f"查不出分区状态（{table} {partition_key}={value}）：AccessDenied"
            )

    result = pipeline.run(
        "查一下 sitin 昨天的通话收入",
        llm=StubLLM(),
        kb=kb,
        datasource=_UnavailableDS(),
        today=TODAY,
        output_dir=out,
    )

    assert not result.ok
    assert "查不出分区状态" in result.message, "要如实说是查不出来"
    assert "工具执行出错" not in result.message, "这不是工具崩了，是环境问题"
    assert "未产出" not in result.message, "别把它说成「没数据」，那会让人一直等"


# ---------------------------------------------------------------------------
# 口径透明与截断：两条"数字看着正常但是错的"通道
# ---------------------------------------------------------------------------


def test_普通取数里多写的过滤条件要写在回答里(kb, ds, out):
    """十二类护栏只核"卡片声明的过滤有没有**漏**"，不核"有没有**多**"。

    模型在 WHERE 里多写一句 `AND app_name = 'sitin'`，用户以为在看全平台、
    实际看的是 sitin——数字全变而界面完全正常。这是项目自己认定的"最危险的失败"，
    而这条防线（`extra_filters`）此前**只接在归因那条路上**，普通单表取数
    （最常走的那条）反而没有任何检测。

    提示必须落在**正文**里：用户拿走的通常就是这段文字（粘文档、转群）。
    """
    sql = """
    SELECT app_name, sum(amount) AS call_revenue
    FROM sitindw.dwd_social_call_di
    WHERE pt = '20260925'
      AND status = 'PAID'
      AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
      AND app_name = 'sitin'
    GROUP BY app_name
    """
    result = pipeline.run(
        "查一下 sitin 昨天的通话收入",
        llm=StubLLM(sql),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert "附加筛选" in result.message
    assert "app_name = 'sitin'" in result.message


def test_没多写过滤条件时一句提示都不加(kb, ds, out):
    """反过来：正常 SQL 里不许冒出这句提示——假警报会训练用户忽略它。"""
    result = pipeline.run(
        "查一下 sitin 昨天的通话收入",
        llm=StubLLM(),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert "附加筛选" not in result.message


def test_sql_自带的_limit_也要标成截断(kb, ds, out):
    """截断有**两个**来源，只看"顶到 row_limit"会漏掉模型自己写的 LIMIT。

    `LIMIT 1` 时 `row_count` 根本没到上限（10000），`truncated` 却是误的——
    回答里的"合计"会被读成全量合计，实际上只是前 1 行。
    """
    result = pipeline.run(
        "查一下 sitin 昨天各产品的通话收入",
        llm=StubLLM(CALL_BY_APP_SQL + "\nLIMIT 1\n"),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert result.result is not None and result.result.truncated, "SQL 自己带 LIMIT 也算截断"
    assert "LIMIT 1" in result.message
    assert "合计可能不是全量" in result.message


def test_没写_limit_时不许无端说截断(kb, ds, out):
    """兜底的 `LIMIT 10000` 是我们自己补的，不能当成"模型写窄了"来报警。"""
    result = pipeline.run(
        "查一下 sitin 昨天的通话收入",
        llm=StubLLM(),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert result.result is not None and not result.result.truncated
    assert "可能不是全量" not in result.message


# ---------------------------------------------------------------------------
# 口径透明与截断：两条"数字看着正常但是错的"通道
# ---------------------------------------------------------------------------




def test_推送进度失败不影响取数(kb, ds, out):
    """`emit` 是调用方注入的（网页那条走 `loop.call_soon_threadsafe`），它抛异常不该
    把这一轮取数一起带走。

    进度推不到前端是小事；已经真金白银查到的数、算好的图和写好的解读丢了是大事——
    而这条链上的 `note` 有几十处，漏掉任何一处都会从"缺一步进度"升级成"整轮失败"。
    """
    llm = StubLLM()

    def boom(step: str, message: str) -> None:
        raise RuntimeError("推送进度炸了")

    result = pipeline.run(
        "昨天的通话收入", llm=llm, kb=kb, datasource=ds, emit=boom, today=TODAY, output_dir=out
    )

    assert result.ok, result.message
    assert result.result is not None, "数还在"
    assert result.steps, "步骤记录照样留了一份（它不依赖 emit）"


def test_空问题也要给调用方一个结果而不是_None():
    """工具的 `raw` 在"参数就不合法"那条路径上是 `None`。

    直接把它交出去，调用方会在下一次属性访问时炸出 `AttributeError: 'NoneType'
    object has no attribute …`——而真因只是"问题为空"，一句话能说清。
    """
    result = pipeline.run("   ")

    assert result is not None, "不许返回 None"
    assert not result.ok
    assert result.message, "要说清为什么没成"


def test_没有_group_by_的_limit_不算截断():
    """聚合查询最多返回一行，`LIMIT 1` 截不断它。

    条件面板上把「前 N 条」设成 1（或任何值），聚合结果只有一行却会挂一句
    "只取了前 1 行，下面的合计可能不是全量"——数字是全量的，提示是假的。
    实测：`select sum(amount) … limit 1` 返回 42,295.07，回答里却说不全。
    """
    from src.tools.query_metric import _written_limit

    assert _written_limit("select sum(amount) from t where pt = '20261117' limit 1", 10000) is None
    # 有 GROUP BY 才可能被截断，这时必须照旧报出来
    assert _written_limit(
        "select app_name, sum(amount) from t where pt = '20261117' group by app_name limit 3", 10000
    ) == 3
    # 比上限还大的 LIMIT 本来就不算"自己写的限制"（兜底会把它钳到上限）
    assert _written_limit(
        "select a, sum(x) from t group by a limit 99999", 10000
    ) is None


# ---------------------------------------------------------------------------
# R2 图表文件 I/O 失败不能丢掉已查到的数据
# ---------------------------------------------------------------------------


def test_图表文件写入失败时数据和_option_都要保留(kb, ds, out, monkeypatch):
    from src import chart

    def boom(*args, **kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(chart, "render_html", boom)
    result = pipeline.run(
        "查一下 sitin 昨天的通话收入",
        llm=StubLLM(), kb=kb, datasource=ds, today=TODAY, output_dir=out,
    )

    assert result.ok, "数已经查到了，磁盘写不进去不该把整轮判失败"
    assert result.result is not None and result.result.row_count > 0
    assert result.option is not None, "有效的图表配置要留着（网页靠它画内联图）"
    assert result.html_path is None
    assert "通话收入" in result.message and "统计范围" in result.message


# ---------------------------------------------------------------------------
# R4 驱动原文不能跨过公开边界
# ---------------------------------------------------------------------------


RAW_DRIVER_ERROR = (
    "ODPS-0420095: Access Denied endpoint=http://service.internal token=secret123"
)


class _LeakyDataSource(FixtureDataSource):
    def execute(self, sql, *, is_cancelled=None, deadline=0.0):
        raise RuntimeError(RAW_DRIVER_ERROR)


def test_驱动错误原文不能进进度_答复和历史(kb, out):
    from src.conversation import Conversation

    steps: list[str] = []
    conversation = Conversation()
    result = pipeline.run(
        "查一下 sitin 昨天的通话收入",
        llm=StubLLM(),
        kb=kb,
        datasource=_LeakyDataSource(),
        today=TODAY,
        output_dir=out,
        emit=lambda step, message: steps.append(message),
        conversation=conversation,
    )

    public_texts = [result.message, *steps]
    if conversation.turns:
        public_texts.append(conversation.turns[0].answer)
    joined = "\n".join(public_texts)
    assert "service.internal" not in joined, "内网 endpoint 泄露到公开输出"
    assert "secret123" not in joined, "凭证泄露到公开输出"
    # 状态与错误码要留着，否则用户分不清是权限还是语法问题
    assert "Access Denied" in result.message
    assert "ODPS-0420095" in result.message
    assert not result.ok


def test_数据源原生超时错误也要净化(kb, out):
    """`TimeoutError` 走的是独立分支（不重试），同样不能把驱动原文带给用户。

    凭证值故意带 `+ / =`：旧净化只按字符白名单截，整段会漏进终局和历史。
    """
    token = "ab+fixture/token=2026"

    class _TimeoutDataSource(FixtureDataSource):
        def execute(self, sql, *, is_cancelled=None, deadline=0.0):
            raise TimeoutError(
                f"查询超过 900 秒仍未完成 {{'token': '{token}', "
                f"'host': 'fixture-driver.invalid'}}"
            )

    result = pipeline.run(
        "查一下 sitin 昨天的通话收入",
        llm=StubLLM(),
        kb=kb,
        datasource=_TimeoutDataSource(),
        today=TODAY,
        output_dir=out,
    )

    assert not result.ok
    assert "不再重试" in result.message
    assert token not in result.message, f"超时终局泄露了凭证：{result.message!r}"
    assert "fixture-driver.invalid" not in result.message, "超时终局泄露了内网 host"


def test_分区检查失败的错误也要净化():
    import threading

    from src import datasource

    class _LeakyTable:
        def exist_partition(self, spec):
            raise RuntimeError(
                "AccessDenied: no permission to list partitions "
                "endpoint=http://service.internal token=secret123"
            )

    ds = datasource.OdpsDataSource.__new__(datasource.OdpsDataSource)
    ds._tables = {"dwd_x": _LeakyTable()}
    ds._tables_lock = threading.Lock()

    with pytest.raises(datasource.PartitionCheckUnavailable) as excinfo:
        ds.partition_exists("dwd_x", "pt", "20260925")

    message = str(excinfo.value)
    assert "service.internal" not in message
    assert "secret123" not in message
    assert "查不出分区状态" in message


def test_fixture_区间中间缺天时整轮失败且不生成_SQL(tmp_path, kb):
    """A1 的端到端形状：分区元数据缺一天 → 在生成/执行 SQL 之前失败。"""
    (tmp_path / "partitions.json").write_text(
        '{"dwd_social_call_di": ["20260922", "20260924", "20260925"]}',
        encoding="utf-8",
    )
    llm = StubLLM(
        intent={"metric": "call_revenue", "time": {"expr": "2026-09-23到2026-09-25"}}
    )
    result = pipeline.run(
        "2026-09-23到2026-09-25的通话收入",
        llm=llm,
        kb=kb,
        datasource=FixtureDataSource(tmp_path),
        today=TODAY,
        output_dir=tmp_path / "output",
    )

    assert not result.ok
    assert "缺少分区 20260923" in result.message
    assert result.sql == "" and result.result is None
    assert llm.calls == 0, "分区不完整时不该进入 SQL 生成"


def test_开口后缀_以来_端到端按起点到昨天取数(kb, ds, out):
    """C1：自然语言「9月12日以来」要查 09-12 ~ 09-25，并用独立 SUM 对账。"""
    sql = (
        "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt >= '20260912' AND pt <= '20260925' AND status = 'PAID' "
        "AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')"
    )
    result = pipeline.run(
        "9月12日以来的通话收入",
        llm=StubLLM(sql=sql, intent={"metric": "call_revenue", "time": {"expr": "9月12日以来"}}),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )

    assert result.ok, result.message
    assert "pt >= '20260912'" in result.sql and "pt <= '20260925'" in result.sql
    expected = ds.execute(
        "SELECT sum(amount) AS v FROM dwd_social_call_di "
        "WHERE pt >= '20260912' AND pt <= '20260925' AND status = 'PAID' "
        "AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')"
    ).iloc[0, 0]
    assert result.result.rows[0][0] == pytest.approx(float(expected))


def test_过去2月与过去30天在两窗之间确有分区时结果不同(tmp_path, kb):
    """报告验收项：不能因为样例数据只覆盖 09-12 起，就让两个窗口碰巧同值。

    造一个从 20260730 起的 fixture：07-30 有一笔、09-25 有一笔。
    「过去2月」被裁到 07-30 后包含两笔；「过去30天」只包含 09-25 那一笔。
    """
    from datetime import timedelta

    first = date(2026, 7, 30)
    last = date(2026, 9, 25)
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    (tmp_path / "partitions.json").write_text(
        '{"dwd_social_call_di": ['
        + ", ".join(f'"{day.strftime("%Y%m%d")}"' for day in days)
        + "]}",
        encoding="utf-8",
    )
    (tmp_path / "dwd_social_call_di.csv").write_text(
        "id,male_user_id,female_user_id,create_user_id,app_name,order_type,status,"
        "reason_type,call_duration,free_call_duration,amount,price,call_order_rank,"
        "created_at,updated_at,pt\n"
        "1,1,2,1,sitin,VIDEO_CALL,PAID,,60,0,10,0,1,0,0,20260730\n"
        "2,1,2,1,sitin,VIDEO_CALL,PAID,,60,0,5,0,1,0,0,20260925\n",
        encoding="utf-8",
    )
    source = FixtureDataSource(tmp_path)

    def _sum(question: str, expr: str, clause: str):
        sql = (
            "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
            f"WHERE {clause} AND status = 'PAID' "
            "AND order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')"
        )
        result = pipeline.run(
            question,
            llm=StubLLM(sql=sql, intent={"metric": "call_revenue", "time": {"expr": expr}}),
            kb=kb,
            datasource=source,
            today=TODAY,
            output_dir=tmp_path / f"out-{expr}",
        )
        assert result.ok, result.message
        return float(result.result.rows[0][0]), result

    two_months, two_result = _sum(
        "过去2月的通话收入", "过去2月", "pt >= '20260730' AND pt <= '20260925'"
    )
    thirty_days, _ = _sum(
        "过去30天的通话收入", "过去30天", "pt >= '20260827' AND pt <= '20260925'"
    )

    assert two_months == pytest.approx(15.0)
    assert thirty_days == pytest.approx(5.0)
    assert two_months != thirty_days, "两个窗口必须有可区分的数，否则这条验收没意义"
    assert "早于" in two_result.partition_note, "历史前缀裁剪要说明"
