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

from src import parse, pipeline
from src.datasource import FixtureDataSource
from src.harness.base import ToolContext
from src.kb import KnowledgeBase
from src.ossie import OssieKnowledgeBase
from src.tools.query_metric import QueryMetricTool
from tests.test_multitable_products import (
    _avg_net_card,
    _detail_product_card,
    _trade_fixture,
    _row,
)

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


def test_date_锚定卡片的判据仍然可用(kb):
    """`{date}` 锚定的快照卡仍必须被识别——当前 dau 已改用埋点事件表，
    但机制保留给未来快照类卡片；这里用合成卡片钉住判据，不依赖某张真实卡。
    """
    from src.tools.query_metric import _date_anchored_card, _date_anchored_message

    card = kb.match_metric("payment_amount").model_copy(
        update={"required_filters": ["last_visit_date = '{date}'（必须锁当天）"]}
    )
    assert _date_anchored_card(card)
    assert "只能一天一天地问" in _date_anchored_message(card, attribution=False)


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
    # 本轮退款率开放了产品（app_name）；渠道仍是真正不支持的维度。
    assert "不支持按 渠道 拆分" in result.message
    assert result.sql == "", "被拒的一轮不该生成 SQL"


def test_退款表分区缺失时按0计而不是拒绝(kb, ds, out, monkeypatch):
    """退款分量声明了 missing: zero：某天没退款（或分区还没产出）按 0 计。

    以前一边有数一边没数就直接失败——但「某天没有退款」是正常业务状态，
    退款率应当是 0%，净营收就是当日支付金额。缺的日期必须在回答里注明。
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

    assert result.ok, result.message
    assert "dwd_trade_refund_di" in result.sql
    assert "按 0 计" in result.partition_note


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
        "昨天的支付金额和支付指数", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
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
        "昨天的支付金额和支付指数", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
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
    assert "coalesce(sum(refund), 0) / nullif(sum(payment), 0)" in result.sql, (
        "月度比率要从分量的合计重算，分母 0 必须走 nullif"
    )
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

    reason = multitable.unsupported_grain_reason(card, "week")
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


# ---------------------------------------------------------------------------
# 多表金额卡的产品分组 / 限定与去重卡的整体拒绝（设计 B / D / E）
# ---------------------------------------------------------------------------

_PRODUCT_INTENT = {
    "metric": "退款率",
    "entity": None,
    "time": {"expr": "近7天"},
    "dimensions": ["产品"],
    "filters": [],
}

_PRODUCT_REFERENCE = """
SELECT app_name, sum(p) AS payment, sum(r) AS refund,
       1.0 * coalesce(sum(r),0) / nullif(sum(p),0) AS refund_rate
FROM (
    SELECT app_name, amount AS p, NULL AS r FROM dwd_trade_payment_di
    WHERE pt BETWEEN '20260919' AND '20260925'
    UNION ALL
    SELECT app_name, NULL AS p, amount AS r FROM dwd_trade_refund_di
    WHERE pt BETWEEN '20260919' AND '20260925'
) events
GROUP BY app_name
ORDER BY app_name
"""


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_近7天各产品退款率_自然语言对账(kind, ds, out):
    """B 的自然语言入口：模型只给槽位，SQL 由代码按卡片声明拼装。"""
    result = pipeline.run(
        "近7天各产品的退款率是多少",
        llm=StubLLM(intent=_PRODUCT_INTENT),
        kb=kind(),
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    reference = ds.execute(_PRODUCT_REFERENCE)
    assert result.result.row_count == 9 == len(reference)
    columns = result.result.columns
    rate_index = columns.index("refund_rate")
    app_index = columns.index("app_name")
    actual = {row[app_index]: row[rate_index] for row in result.result.rows}
    for row in reference.itertuples():
        assert actual[row.app_name] == pytest.approx(row.refund_rate, rel=1e-9)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_近7天各产品净营收_自然语言对账(kind, ds, out):
    result = pipeline.run(
        "近7天各产品的净营收是多少",
        llm=StubLLM(intent={"metric": "净营收", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kind(),
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    reference = ds.execute("""
        SELECT app_name, coalesce(sum(p),0) - coalesce(sum(r),0) AS net_revenue
        FROM (
            SELECT app_name, amount AS p, NULL AS r FROM dwd_trade_payment_di
            WHERE pt BETWEEN '20260919' AND '20260925'
            UNION ALL
            SELECT app_name, NULL AS p, amount AS r FROM dwd_trade_refund_di
            WHERE pt BETWEEN '20260919' AND '20260925'
        ) events
        GROUP BY app_name
    """)
    assert result.result.row_count == 9 == len(reference)
    columns = result.result.columns
    actual = {row[columns.index("app_name")]: row[columns.index("net_revenue")]
              for row in result.result.rows}
    for row in reference.itertuples():
        assert actual[row.app_name] == pytest.approx(row.net_revenue, abs=1e-6)


def test_只看haven_不加产品分组_保留逐日口径(kb, ds, out):
    """产品限定和产品分组是两件事：只限定 haven 仍按原日口径出一天一行。"""
    result = pipeline.run(
        "近7天haven的退款率",
        llm=StubLLM(intent={"metric": "退款率", "entity": {"type": "app", "value": "haven"},
                            "time": {"expr": "近7天"}, "dimensions": [], "filters": []}),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert "pt" in result.result.columns, "未请求时间分组时保留原日口径的 pt 列"
    rows = result.result.rows
    assert len(rows) == len(ds.execute(
        "SELECT pt FROM dwd_trade_payment_di WHERE pt BETWEEN '20260919' AND '20260925'"
        " AND app_name='haven' GROUP BY pt"
    ))
    # 每一行都只可能是 haven 的数据：直接对账逐日 haven 的退款率
    reference = ds.execute("""
        SELECT coalesce(t1.pt, t2.pt) AS pt,
               coalesce(t1.refund, 0) / t2.payment AS refund_rate
        FROM (SELECT pt, sum(amount) AS refund FROM dwd_trade_refund_di
              WHERE pt BETWEEN '20260919' AND '20260925' AND app_name='haven' GROUP BY pt) t1
        FULL OUTER JOIN (SELECT pt, sum(amount) AS payment FROM dwd_trade_payment_di
              WHERE pt BETWEEN '20260919' AND '20260925' AND app_name='haven' GROUP BY pt) t2
        ON t1.pt = t2.pt
    """)
    columns = result.result.columns
    actual = {str(int(row[columns.index("pt")])): row[columns.index("refund_rate")]
              for row in rows}
    for row in reference.itertuples():
        assert actual[str(int(row.pt))] == pytest.approx(row.refund_rate, rel=1e-9)


def test_只看haven_并拆产品_只出haven一行(kb, ds, out):
    result = pipeline.run(
        "近7天haven的退款率",
        llm=StubLLM(intent={"metric": "退款率", "entity": {"type": "app", "value": "haven"},
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kb,
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert result.result.row_count == 1
    assert result.result.rows[0][result.result.columns.index("app_name")] == "haven"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_模型漏掉明确产品_按字典补回实体并只看haven(kind, ds, out):
    """V1-1：原话「只看 haven」而模型槽位没带实体时，不能静默查全平台。

    执行前用原话与业务字典核对，把明确点名的产品补进实体条件；
    结果必须与独立 SQL 的 haven 逐日退款率逐行一致。
    """
    result = pipeline.run(
        "近7天只看 haven 的退款率",
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": [], "filters": []}),
        kb=kind(),
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert "app_name = 'haven'" in result.sql, "两侧都要带产品筛选"
    columns = result.result.columns
    assert "pt" in columns
    assert result.result.row_count == 7
    reference = ds.execute("""
        SELECT coalesce(t1.pt, t2.pt) AS pt,
               coalesce(t1.refund, 0) / t2.payment AS refund_rate
        FROM (SELECT pt, sum(amount) AS refund FROM dwd_trade_refund_di
              WHERE pt BETWEEN '20260919' AND '20260925' AND app_name='haven' GROUP BY pt) t1
        FULL OUTER JOIN (SELECT pt, sum(amount) AS payment FROM dwd_trade_payment_di
              WHERE pt BETWEEN '20260919' AND '20260925' AND app_name='haven' GROUP BY pt) t2
        ON t1.pt = t2.pt
    """)
    actual = {str(int(row[columns.index("pt")])): row[columns.index("refund_rate")]
              for row in result.result.rows}
    for row in reference.itertuples():
        assert actual[str(int(row.pt))] == pytest.approx(row.refund_rate, rel=1e-9)
    # 补回的实体要落进可复跑条件，复跑时才能看到同一个口径。
    assert result.conditions.entity.type == "app"
    assert result.conditions.entity.value == "haven"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
@pytest.mark.parametrize(
    "question",
    [
        "近7天只看（haven）退款率",
        "近7天只要（haven）退款率",
        "近7天仅限（haven）退款率",
        "近7天筛选（haven）退款率",
    ],
)
def test_全角括号正向点名_模型漏填实体_按字典补回(kind, ds, out, question):
    """V3-1：全角括号先归一成半角再判语境——「只看（haven）」在模型漏填实体时
    必须像「只看 haven」一样补回实体并两侧筛选，不能静默查全平台。"""
    result = pipeline.run(
        question,
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": [], "filters": []}),
        kb=kind(),
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert "app_name = 'haven'" in result.sql, "两侧都要带产品筛选"
    assert result.result.row_count == 7
    assert result.conditions.entity.type == "app"
    assert result.conditions.entity.value == "haven"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_全角括号正向点名_槽位已给同一产品_不误报冲突(kind, ds, out):
    """V3-1 槽位已给分支：原话「只看（haven）」与槽位 haven 是同一套限定，
    括号归一化不能把它拆成两套报冲突，集合相等分支照常执行。"""
    result = pipeline.run(
        "近7天只看（haven）退款率",
        llm=StubLLM(intent={"metric": "退款率", "entity": {"type": "app", "value": "haven"},
                            "time": {"expr": "近7天"}, "dimensions": [], "filters": []}),
        kb=kind(),
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert result.result.row_count == 7
    assert "app_name = 'haven'" in result.sql


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_追问只看haven_模型漏填实体_按字典补回(kind, ds, out):
    """V1-1 追问：「那只看 haven 呢」模型没继承也没填实体，同样按字典补回。"""
    from src.conversation import Conversation

    conversation = Conversation()
    first = pipeline.run(
        "近7天各产品的退款率",
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kind(), datasource=ds, today=TODAY, output_dir=out, conversation=conversation,
    )
    assert first.ok, first.message
    followup = pipeline.run(
        "那只看 haven 呢",
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": [], "filters": []}),
        kb=kind(), datasource=ds, today=TODAY, output_dir=out, conversation=conversation,
    )
    assert followup.ok, followup.message
    assert followup.result.row_count == 7
    assert "app_name = 'haven'" in followup.sql
    # 追问去掉产品分组后回到逐日：pt 逐行，补回的实体落进可复跑条件。
    assert "pt" in followup.result.columns
    assert followup.conditions.entity.type == "app"
    assert followup.conditions.entity.value == "haven"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_模型给另一套产品与原话冲突_明确拒绝零执行(kind, ds, out):
    """原话点名 haven、模型槽位却给 sitin：拒绝并说明两套限定，不猜不静默。"""
    forbidden = lambda *args, **kwargs: pytest.fail("拒绝路径不该执行 SQL")  # noqa: E731
    datasource = FixtureDataSource()
    datasource.execute = forbidden
    result = pipeline.run(
        "近7天只看 haven 的退款率",
        llm=StubLLM(intent={"metric": "退款率", "entity": {"type": "app", "value": "sitin"},
                            "time": {"expr": "近7天"}, "dimensions": [], "filters": []}),
        kb=kind(),
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "两套不一致" in result.message and "haven" in result.message


# ---------------------------------------------------------------------------
# 超出本轮的维度与复杂参数：明确拒绝且零执行
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
@pytest.mark.parametrize(
    "intent,needle",
    [
        ({"metric": "退款率", "entity": None, "time": {"expr": "近7天"},
          "dimensions": ["渠道"], "filters": []}, "渠道"),
        ({"metric": "退款率", "entity": {"type": "channel", "value": "google pay"},
          "time": {"expr": "近7天"}, "dimensions": [], "filters": []}, "不支持"),
        ({"metric": "退款率", "entity": {"type": "app", "value": "nope_app"},
          "time": {"expr": "近7天"}, "dimensions": [], "filters": []}, "nope_app"),
        ({"metric": "退款率", "entity": None, "time": {"expr": "近7天"},
          "dimensions": ["天", "月"], "filters": []}, "多个不同的时间粒度"),
    ],
)
def test_多表产品卡_不支持的维度或限定_零执行(kind, ds, out, intent, needle):
    """被拒请求不得静默变成全量；execute 一旦被调用测试立刻失败。"""
    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError(f"拒绝路径不能执行 SQL：{args[:1]}")

    datasource.execute = forbidden
    result = pipeline.run(
        "各渠道的退款率",
        llm=StubLLM(intent=intent),
        kb=kind(),
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert needle in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
@pytest.mark.parametrize(
    "question",
    [
        "近7天各产品退款率，排除 haven",
        "除了 haven，近7天各产品的退款率",
        "近7天各产品的退款率，不含 haven",
        "近7天各产品的退款率，剔除 haven",
        # 回修轮 2 补的常用否定措辞：筛掉/筛选掉/不包括/除去/刨除/删除，
        # 以及括号包裹的「除了（haven）」和英文 except/excluding/without。
        "近7天各产品的退款率，筛选掉 haven",
        "近7天各产品的退款率，筛掉 haven",
        "近7天各产品的退款率，不包括 haven",
        "近7天各产品的退款率，除去 haven",
        "近7天各产品的退款率，刨除 haven",
        "近7天各产品的退款率，删除 haven",
        "近7天各产品的退款率，除了（haven）",
        "refund rate for the last 7 days except haven",
        "refund rate for the last 7 days excluding haven",
        "refund rate for the last 7 days without haven",
        # 回修轮 4（V1-1 + V2-1）：上轮点名的删掉/拿掉/除掉/除开，
        # 同类否定构词/省略式/词根（除…外/过滤掉/跳过/非/exclude/omit/skip/
        # other than/apart from/excepting），以及三路并入的
        # 不想要/不需要/不考虑/移除/忽略/not including/besides。
        "近7天各产品的退款率，删掉 haven",
        "近7天各产品的退款率，拿掉 haven",
        "近7天各产品的退款率，除掉 haven",
        "近7天各产品的退款率，除开 haven",
        "近7天各产品的退款率，除 haven 外",
        "近7天各产品的退款率，过滤掉 haven",
        "近7天各产品的退款率，跳过 haven",
        "近7天各产品的退款率，非 haven",
        "近7天各产品的退款率，不想要 haven",
        "近7天各产品的退款率，不需要 haven",
        "近7天各产品的退款率，不考虑 haven",
        "近7天各产品的退款率，移除 haven",
        "近7天各产品的退款率，忽略 haven",
        "refund rate for the last 7 days exclude haven",
        "refund rate for the last 7 days omit haven",
        "refund rate for the last 7 days skip haven",
        "refund rate for the last 7 days other than haven",
        "refund rate for the last 7 days apart from haven",
        "refund rate for the last 7 days excepting haven",
        "refund rate for the last 7 days not including haven",
        "refund rate for the last 7 days besides haven",
    ],
)
def test_负向产品限定_澄清且零执行(kind, ds, out, question):
    """待修 1（V1-1·否定式）：「排除/除了/不含/剔除」及筛掉、except 等
    常用否定措辞都不是正向选择，执行前必须澄清且零执行，
    绝不能反转成 `app_name = 'haven'` 静默错数。"""
    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError(f"负向产品限定不能执行 SQL：{args[:1]}")

    datasource.execute = forbidden
    result = pipeline.run(
        question,
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kind(),
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "haven" in result.message and "正向" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
@pytest.mark.parametrize(
    "question",
    [
        "近7天各产品退款率，排除 haven",
        "近7天各产品的退款率，筛选掉 haven",
        # 回修轮 4 并集回归：槽位已给 haven 的分支也要把上轮点名的否定式
        # 全部拦下——负向语境先于集合相等分支，绝不返回被排除的产品。
        "近7天各产品的退款率，删掉 haven",
        "近7天各产品的退款率，拿掉 haven",
        "近7天各产品的退款率，除掉 haven",
        "近7天各产品的退款率，除开 haven",
        "近7天各产品的退款率，除 haven 外",
        "近7天各产品的退款率，过滤掉 haven",
        "近7天各产品的退款率，跳过 haven",
        "近7天各产品的退款率，非 haven",
        "近7天各产品的退款率，不想要 haven",
        "近7天各产品的退款率，不需要 haven",
        "近7天各产品的退款率，不考虑 haven",
        "近7天各产品的退款率，移除 haven",
        "近7天各产品的退款率，忽略 haven",
        "refund rate for the last 7 days exclude haven",
        "refund rate for the last 7 days omit haven",
        "refund rate for the last 7 days skip haven",
        "refund rate for the last 7 days other than haven",
        "refund rate for the last 7 days apart from haven",
        "refund rate for the last 7 days excepting haven",
        "refund rate for the last 7 days not including haven",
        "refund rate for the last 7 days besides haven",
    ],
)
def test_负向产品限定_模型槽位已给该产品_同样拒绝(kind, ds, out, question):
    """待修 1：原话是负向限定而模型槽位给了 entity=haven 时，
    集合相等分支不能放行——负向语境必须照样澄清且零执行。"""
    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError("负向产品限定不能执行 SQL")

    datasource.execute = forbidden
    result = pipeline.run(
        question,
        llm=StubLLM(intent={"metric": "退款率", "entity": {"type": "app", "value": "haven"},
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kind(),
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "haven" in result.message and "正向" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
@pytest.mark.parametrize(
    "question",
    [
        "近7天各产品的退款率，haven 之前看过了，这次排除 haven",
        "近7天各产品的退款率，haven 之前看过了，这次不要 haven",
        "近7天各产品的退款率，之前看过 haven 的数据，这次除了 haven 都要",
    ],
)
def test_前文提过再排除的产品_模型漏填实体_澄清且零执行(kind, ds, out, question):
    """Q1：同一产品被多次提及（先中性提及、后明确排除）时，收集**全部**
    匹配位置并逐个判定语境——首次匹配的中性提及不能掩盖后文的排除，
    返回含 haven 的 9 行或只返回 haven 都是静默错数。"""
    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError(f"后文排除的产品不能执行 SQL：{args[:1]}")

    datasource.execute = forbidden
    result = pipeline.run(
        question,
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kind(),
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "haven" in result.message and "正向" in result.message, result.message
    assert result.conditions is None, "失败轮不能留下可复跑成成功取数的条件"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_前文提过再排除的产品_槽位已给该产品_同样拒绝(kind, ds, out):
    """Q1：负向语境先于实体集合相等分支——前文提及、后文排除的产品，
    即使模型槽位已经带上，也必须澄清且零执行，不能静默只返回它。"""
    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError("后文排除的产品不能执行 SQL")

    datasource.execute = forbidden
    result = pipeline.run(
        "近7天各产品的退款率，haven 之前看过了，这次排除 haven",
        llm=StubLLM(intent={"metric": "退款率", "entity": {"type": "app", "value": "haven"},
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kind(),
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "haven" in result.message and "正向" in result.message, result.message
    assert result.conditions is None, "失败轮不能留下可复跑成成功取数的条件"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_前文提过这次只看的产品_补回实体只出该产品(kind, ds, out):
    """Q1 正向对照：前文是中性提及、后文「这次只看 haven」——
    全部位置按语境判定后补回实体，只出 haven 一行，不误伤正向选择。"""
    result = pipeline.run(
        "近7天各产品的退款率，haven 之前看过了，这次只看 haven",
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kind(),
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert result.result.row_count == 1, "正向点名只出 haven 一行"
    assert result.result.rows[0][result.result.columns.index("app_name")] == "haven"
    assert "app_name = 'haven'" in result.sql


@pytest.fixture
def q3_fixture(tmp_path):
    """Q3：同一天两个产品各有同一个付费用户 u1；u1 在 haven 还有退款。"""
    return _trade_fixture(
        tmp_path,
        payments=[
            _row("u1", 1.0, "20260925", app="haven", pay_index=1),
            _row("u1", 1.0, "20260925", app="sitin", pay_index=2),
        ],
        refunds=[_row("u1", 0.5, "20260925", app="haven", pay_index=1)],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )


@pytest.fixture
def avg_net_fixture(tmp_path):
    """Q4：两天逐日值 180、80；行相加得 260，整段独立复算为 130——不是同一个数。"""
    return _trade_fixture(
        tmp_path,
        payments=[
            _row("u1", 200.0, "20260925", pay_index=1),
            _row("u2", 100.0, "20260926", pay_index=1),
        ],
        refunds=[
            _row("u3", 20.0, "20260925", pay_index=1),
            _row("u4", 20.0, "20260926", pay_index=1),
        ],
        ready={
            "dwd_trade_payment_di": ["20260925", "20260926"],
            "dwd_trade_refund_di": ["20260925", "20260926"],
        },
    )


def test_平均值组合卡_多行摘要不给合计(avg_net_fixture, out):
    """Q4 全链路：平均支付金额减平均退款金额的日值 180、80——正文不得给
    合计 260（整段独立复算不是 260），只给逐行、极值与范围说明。"""
    kb = OssieKnowledgeBase()
    kb.cards.append(_avg_net_card())
    source = FixtureDataSource(fixture_dir=avg_net_fixture)
    result = pipeline.run(
        "2026年9月25日到26日平均净营收",
        llm=StubLLM(intent={"metric": "avg_net_revenue", "entity": None,
                            "time": {"expr": "2026-09-25 到 2026-09-26"},
                            "dimensions": [], "filters": []}),
        kb=kb,
        datasource=source,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert "不能跨行相加" in result.message, result.message
    assert "合计" not in result.message, result.message
    assert "最高 180" in result.message and "最低 80" in result.message


@pytest.fixture
def q5_fixture(tmp_path):
    """Q5：同产品同日的反例——付费用户 u1、退款用户 u2 不是同一个人。"""
    return _trade_fixture(
        tmp_path,
        payments=[_row("u1", 1.0, "20260925", app="haven", pay_index=1)],
        refunds=[_row("u2", 0.5, "20260925", app="haven", pay_index=1)],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )


def test_明细产品卡_显式按天保留产品分组_自然语言入口(q3_fixture, out):
    """Q3 全链路：pt + app_name 的明细去重卡显式按天，投影保留 app_name 与分量列，
    付费人数不跨产品相加（u1 在两个产品各算 1 人），结果列含 stat_date。
    走 Ossie 模式（卡片的 metric_ref=refund_uv 在 ossie/extra.yaml 定义）。"""
    kb = OssieKnowledgeBase()
    kb.cards.append(_detail_product_card())
    source = FixtureDataSource(fixture_dir=q3_fixture)
    result = pipeline.run(
        "2026年9月25日明细关联退款用户率按天",
        llm=StubLLM(intent={"metric": "detail_product_refund_rate", "entity": None,
                            "time": {"expr": "2026-09-25"}, "dimensions": ["天"], "filters": []}),
        kb=kb,
        datasource=source,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    columns = result.result.columns
    assert "stat_date" in columns and "app_name" in columns
    rows = result.result.rows
    assert len(rows) == 2
    pay = {row[columns.index("app_name")]: row[columns.index("pay_uv")] for row in rows}
    assert pay == {"haven": 1, "sitin": 1}, "同一用户跨两个产品不能加成 2"


def test_明细产品卡_按产品分组_明确拒绝且零执行(q5_fixture, out):
    """Q5 全链路：明细关联卡请求产品分组时，产品能力判定按关联策略拒绝，
    执行 0 次、不产生可复跑条件。走 Ossie 模式（metric_ref=refund_uv 在
    ossie/extra.yaml 定义）。"""
    kb = OssieKnowledgeBase()
    kb.cards.append(_detail_product_card())
    datasource = FixtureDataSource(fixture_dir=q5_fixture)
    calls = 0

    def counting(sql, *args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError(f"明细关联卡的产品分组不能执行 SQL：{sql}")

    datasource.execute = counting
    result = pipeline.run(
        "2026年9月25日明细关联退款用户率按产品",
        llm=StubLLM(intent={"metric": "detail_product_refund_rate", "entity": None,
                            "time": {"expr": "2026-09-25"}, "dimensions": ["产品"], "filters": []}),
        kb=kb,
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "关联键" in result.message, result.message
    assert calls == 0
    assert result.conditions is None, "失败轮不能留下可复跑成成功取数的条件"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
@pytest.mark.parametrize(
    "question",
    [
        "refund rate for the last 7 days between apps",
        "refund rate season for the last 7 days",
        "refund rate wave for the last 7 days",
        "refund rate minutes for the last 7 days",
    ],
)
def test_英文常用词不在选择语境_不当产品点名(kind, ds, out, question):
    """待修 2：between/season/wave/minutes 在业务字典里，但没有正向选择语境
    （只看/只要/X 的）时不算产品点名，返回全平台产品拆分；
    不能把它们筛成 0 行「查不到数据」或静默返回单产品数字。"""
    result = pipeline.run(
        question,
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kind(),
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert result.result.row_count == 9, "没有产品限定时是全部 9 个产品的平台拆分"
    for word in ("between", "season", "wave", "minutes"):
        assert f"app_name = '{word}'" not in result.sql, result.sql
    assert result.conditions.entity is None, "没有选择语境的普通提及不落实体条件"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_产品槽位大小写差异_按字典归一不误报冲突(kind, ds, out):
    """待修 1 建议修法的一部分：原话 haven 与槽位「Haven」是同一产品，
    集合比较按字典条目归一，不能因为大小写误报两套限定。"""
    result = pipeline.run(
        "近7天只看 haven 的退款率",
        llm=StubLLM(intent={"metric": "退款率", "entity": {"type": "app", "value": "Haven"},
                            "time": {"expr": "近7天"}, "dimensions": [], "filters": []}),
        kb=kind(),
        datasource=ds,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert result.result.row_count == 7


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
@pytest.mark.parametrize(
    "plan,needle",
    [
        ({"limit": 3}, "Top N"),
        ({"order_by": "time"}, "排序"),
        ({"having": [{"op": ">", "value": 0.01}]}, "汇总筛选"),
        ({"filters": [{"column": "platform", "op": "=", "value": "ios"}]}, "产品"),
        # V3-2：模型没解析出来的限定不能静默丢——执行一个没带它的查询就是换口径。
        ({"unsupported": "模型没看懂渠道限定"}, "未解析"),
    ],
)
def test_多表产品卡_复杂参数零执行(plan, needle, kind, out):
    """条件编辑器送出的计划参数：产品限定以外的复杂参数明确拒绝且零执行。"""
    from src.models import QueryConditions

    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError("拒绝路径不能执行 SQL")

    datasource.execute = forbidden
    result = pipeline.run(
        "按条件查询",
        conditions=QueryConditions(
            metric="refund_rate", time="近7天", dimensions=["产品"], plan=plan,
        ),
        kb=kind(),
        datasource=datasource,
        llm=StubLLM(),
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert needle in result.message, result.message


def test_多表产品卡_计划里的产品等值折叠成实体并执行(kb, ds, out):
    """编辑器提交 `app_name =` 的 plan 与 entity 是同一个条件的两种入口。"""
    from src.models import QueryConditions

    result = pipeline.run(
        "按条件查询",
        conditions=QueryConditions(
            metric="refund_rate", time="近7天", dimensions=["产品"],
            plan={"filters": [{"column": "app_name", "op": "=", "value": "haven"}]},
        ),
        kb=kb,
        datasource=ds,
        llm=StubLLM(),
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    assert result.result.row_count == 1
    assert result.result.rows[0][result.result.columns.index("app_name")] == "haven"
    assert result.conditions.entity is not None, "产品限定要归一存回 entity"
    assert result.conditions.entity.value == "haven"
    assert result.conditions.plan.filters == [], "折叠后 plan 不再保留明细筛选"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_多表产品卡_未消费的原文筛选拒绝零执行(kind, out):
    """V3-3：plan 折叠不能吞掉 conditions.filters 里的原文筛选。

    `to_intent()` 在 plan 有 filters 时用计划短语整体替换 conditions.filters；
    折叠摘掉产品短语后，「新用户」这类原文筛选会静默消失、执行一个没带它的查询。
    折叠前必须核对原始 conditions，任何未消费项都按多表筛选规则拒绝。
    """
    from src.models import QueryConditions

    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError("未消费筛选必须在执行前拒绝")

    datasource.execute = forbidden
    result = pipeline.run(
        "按条件查询",
        conditions=QueryConditions(
            metric="refund_rate", time="近7天", dimensions=[],
            filters=["新用户"],
            plan={"filters": [{"column": "app_name", "op": "=", "value": "haven"}]},
        ),
        kb=kind(),
        datasource=datasource,
        llm=StubLLM(),
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "新用户" in result.message, result.message
    assert result.conditions is None, "失败轮不下发可复跑条件"


def test_多表产品卡_自然语言排名拒绝零执行(kb, out):
    """知识库自然语言首问的排名诉求走筛选原话拒绝，不静默变成全量。"""
    datasource = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError("拒绝路径不能执行 SQL")

    datasource.execute = forbidden
    result = pipeline.run(
        "近7天各产品的退款率排名前3",
        llm=StubLLM(intent={**_PRODUCT_INTENT, "filters": ["排名前3"]}),
        kb=kb,
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "排名" in result.message, result.message


def test_退款用户率_整体诉求拒绝_默认逐日可查(out):
    """「这段时间整体退款用户率」不能被抹成默认日序列；明确拒绝且零执行。"""
    datasource = FixtureDataSource()
    intent = {"metric": "退款用户率", "entity": None,
              "time": {"expr": "2026-09-21 到 2026-09-22"}, "dimensions": [], "filters": []}
    real = FixtureDataSource()

    def forbidden(*args, **kwargs):
        raise AssertionError("整段诉求拒绝路径不能执行 SQL")

    datasource.execute = forbidden
    result = pipeline.run(
        "这两天整体的退款用户率是多少",
        llm=StubLLM(intent=intent),
        kb=OssieKnowledgeBase(),
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "只能逐日" in result.message and "整体" in result.message, result.message
    # V2-1：拒答不产出可按空维度一键复跑成日序列的条件。
    assert result.conditions is None, result.conditions

    # V2-2：模型把「这两天整体」带上「天」粒度时，同样要先按原话拒绝——
    # 拒绝与否不能取决于模型漏没漏时间粒度。
    day_intent = {**intent, "dimensions": ["天"]}
    result = pipeline.run(
        "这两天整体的退款用户率是多少",
        llm=StubLLM(intent=day_intent),
        kb=OssieKnowledgeBase(),
        datasource=datasource,
        today=TODAY,
        output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert "只能逐日" in result.message and "整体" in result.message, result.message
    assert result.conditions is None, result.conditions

    # 同一区间不带「整体」：默认逐日两行。
    daily = pipeline.run(
        "这两天的退款用户率",
        llm=StubLLM(intent=intent),
        kb=OssieKnowledgeBase(),
        datasource=real,
        today=TODAY,
        output_dir=out,
    )
    assert daily.ok, daily.message
    assert daily.result.row_count == 2


# ---------------------------------------------------------------------------
# E 知数脱敏问法：净营收逐日（合成 C 数据，两模式自然语言入口）
# ---------------------------------------------------------------------------


@pytest.fixture
def zhishu_fixture(tmp_path):
    payments = [
        _row("a1", 60, "20260531", app="A", pay_index=1),
        _row("a2", 40, "20260531", app="A", pay_index=2),
        _row("b1", 50, "20260531", app="B", pay_index=1),
        _row("z1", 0, "20260531", app="Z", pay_index=1),
        _row("a1", 20, "20260601", app="A", pay_index=3),
        _row("b2", 10, "20260601", app="B", pay_index=2),
    ]
    refunds = [
        _row("a3", 3, "20260531", app="A", pay_index=1),
        _row("a4", 7, "20260531", app="A", pay_index=2),
        _row("c1", 5, "20260531", app="C", pay_index=1),
        _row("z2", 2, "20260531", app="Z", pay_index=1),
    ]
    ready = {
        "dwd_trade_payment_di": ["20260531", "20260601"],
        "dwd_trade_refund_di": ["20260531", "20260601"],
    }
    return _trade_fixture(tmp_path, payments, refunds, ready)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_知数净营收逐日问法_自然语言对账(kind, zhishu_fixture, out):
    """「5 月 31 日到 6 月 1 日，每天的净营收分别是多少？」→ 133、30。"""
    source = FixtureDataSource(fixture_dir=zhishu_fixture)
    result = pipeline.run(
        "5月31日到6月1日，每天的净营收分别是多少？",
        llm=StubLLM(intent={"metric": "净营收", "entity": None,
                            "time": {"expr": "2026年5月31日到2026年6月1日"},
                            "dimensions": ["天"], "filters": []}),
        kb=kind(),
        datasource=source,
        today=TODAY,
        output_dir=out,
    )
    assert result.ok, result.message
    columns = result.result.columns
    assert "stat_date" in columns, columns
    actual = {str(int(row[columns.index("stat_date")])): float(row[columns.index("net_revenue")])
              for row in result.result.rows}
    assert actual == {"20260531": pytest.approx(133), "20260601": pytest.approx(30)}


# ---------------------------------------------------------------------------
# 第三轮非阻断残留：明细/导出拒答、时序产品点名、退款记录别名契约
# ---------------------------------------------------------------------------


class _CountingSource(FixtureDataSource):
    """记录真实执行次数：拒答/澄清轮必须一次都不执行。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.executions = 0

    def execute(self, sql, *args, **kwargs):
        self.executions += 1
        return super().execute(sql, *args, **kwargs)


class _PlanStub(StubLLM):
    """Ossie 编译路径需要受限参数；空计划表示没有额外筛选/排序。"""

    def complete(self, system, user, **kwargs):
        if "语义查询参数" in system:
            return json.dumps({})
        return super().complete(system, user, **kwargs)


@pytest.mark.parametrize(
    "question",
    [
        "请从sitindw.dwd_trade_payment_di表中导出2026年9月的全部订单信息",
        "帮我导出2026年8月的数据",
        "把2026年8月的全部字段导出来",
        "导出为excel",
        "查一下上个月的退款明细",
    ],
)
def test_明细导出问法_模型映射指标也拒答零执行(question, out):
    """B-O1：即使用户问句被模型映射成单表指标，明细/导出类问法也不能执行聚合。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent={
            "metric": "payment_amount", "entity": None,
            "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
        }),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "明细/导出类问法必须零执行"
    assert "导出" in result.message and "指标" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "current"),
    [
        ("近7天各产品的退款率，上次只看 haven，这次只看 sitin", "sitin"),
        ("近7天各产品的退款率，上次看的是 haven，现在看 dora", "dora"),
    ],
)
def test_时序产品点名_只承接当前小句(kind, question, current, out):
    """B-O2A/B：「上次…这次…」只按当前小句过滤，不把过期产品并入结果。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent={
            "metric": "退款率", "entity": None,
            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": [],
        }),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    columns = result.result.columns
    apps = {row[columns.index("app_name")] for row in result.result.rows}
    assert apps == {current}, apps
    assert source.executions == 1
    assert f"app_name = '{current}'" in result.sql
    assert "app_name = 'haven'" not in result.sql, "过期产品不能带入本轮过滤"


@pytest.mark.parametrize("entity_value", ["haven", ["haven", "sitin"]])
def test_时序产品点名_历史槽位被当前选择覆盖(entity_value, out):
    """R1-续：首步模型仍填过期小句里的产品（历史槽位）时，当前明确的选择
    覆盖槽位——「上次只看 haven，这次只看 sitin」只查 sitin、执行 1 次。"""
    source = _CountingSource()
    result = pipeline.run(
        "近7天各产品的退款率，上次只看 haven，这次只看 sitin",
        llm=StubLLM(intent={
            "metric": "退款率", "entity": {"type": "app", "value": entity_value},
            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": [],
        }),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    apps = _all_products_result(result)
    assert apps == {"sitin"}, apps
    assert source.executions == 1
    assert "app_name = 'sitin'" in result.sql
    assert "haven" not in result.sql, "历史槽位不能进入本轮过滤"


@pytest.mark.parametrize("entity_value", ["wave", ["sitin", "wave"]])
def test_时序产品点名_原话未知产品澄清零执行(entity_value, out):
    """R1-续：模型带出原话里没出现过的产品时仍澄清、执行 0 次——历史槽位
    可以覆盖，另有所指的产品不能静默放行。"""
    source = _CountingSource()
    result = pipeline.run(
        "近7天各产品的退款率，上次只看 haven，这次只看 sitin",
        llm=StubLLM(intent={
            "metric": "退款率", "entity": {"type": "app", "value": entity_value},
            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": [],
        }),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "当前" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_退款记录问法_按笔数指标执行并带标注(kind, out):
    """C-5：退款记录 = 退款笔数（refund_count），不再被别名契约纠正成退款金额。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天一条退款记录都没有，正常吗？",
        llm=_PlanStub(
            sql="SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count"
    assert source.executions == 1
    assert result.result.columns == ["refund_count"]
    assert "退款笔数" in result.message, result.message
    assert "退款金额" not in result.message, result.message


def test_退款记录_模型选金额也按更长别名纠正(out):
    """别名契约反向：模型把「退款记录」选成 refund_amount 时，长别名纠正到笔数。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天一条退款记录都没有，正常吗？",
        llm=_PlanStub(
            sql="SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count"
    assert any("别名契约" in step for step in result.steps), result.steps
    assert source.executions == 1


def test_退款金额问法_不被纠正成笔数(out):
    """对照：「退款金额」命中的是金额卡自己的长别名，不能被反向纠正。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天的退款金额是多少",
        llm=StubLLM(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_amount"
    assert not any("别名契约" in step for step in result.steps), result.steps


def test_退款记录问法_模型写成金额SQL时执行前拦下(out):
    """对照：模型把退款记录写成 sum(amount) 时，护栏拒绝且一次都不执行。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天一条退款记录都没有，正常吗？",
        llm=StubLLM(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "金额 SQL 不能冒充退款笔数执行"


def test_退款记录_结构化条件路径按笔数执行(out):
    """结构化 conditions 路径：refund_count 编译成 count(1)，执行 1 次。"""
    from src.models import QueryConditions

    source = _CountingSource()
    result = pipeline.run(
        "昨天一条退款记录都没有，正常吗？",
        conditions=QueryConditions(metric="refund_count", time="昨天", plan={}),
        llm=StubLLM(intent={"metric": "refund_count", "time": {"expr": "昨天"}}),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.result.columns == ["refund_count"]
    assert "退款笔数" in result.message, result.message


def test_退款金额单日缺分区按0计(out, tmp_path):
    """退款是 missing: zero：昨天没有退款分区时给 0，不回退到前天。"""
    from src.models import QueryConditions

    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u1", 100.0, "20260925", pay_index=1)],
        refunds=[],
        ready={"dwd_trade_payment_di": ["20260925"], "dwd_trade_refund_di": []},
    )
    source = _CountingSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天退款金额",
        conditions=QueryConditions(metric="refund_amount", time="昨天", plan={}),
        llm=StubLLM(intent={"metric": "refund_amount", "time": {"expr": "昨天"}}),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.result.columns == ["refund_amount"]
    assert float(result.result.rows[0][0]) == 0.0
    assert "按 0 计" in result.message


def test_退款区间分组_末端缺分区不再整段拒绝(out, tmp_path):
    """最近30天按渠道看退款时，末端几天没产出不能把整段查询拒掉。

    实测（2026-12-12）真实问法「最近30天每一天的三个渠道的退款金额」被
    `20261211 分区还没有数据` 拒绝；退款声明 missing: zero，区间+分组也应
    保留请求区间，缺的日期按 0 计。
    """
    fixture = _trade_fixture(
        tmp_path,
        payments=[],
        refunds=[_row("u1", 10.0, "20260920")],
        ready={"dwd_trade_payment_di": [], "dwd_trade_refund_di": ["20260920"]},
    )
    source = _CountingSource(fixture_dir=fixture)
    from src.models import QueryConditions, QueryPlan

    result = pipeline.run(
        "最近7天每天各渠道的退款金额",
        conditions=QueryConditions(
            metric="refund_amount", time="最近7天", dimensions=["渠道"], plan=QueryPlan(),
        ),
        llm=StubLLM(intent={"metric": "refund_amount", "time": {"expr": "最近7天"}}),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert "按 0 计" in result.message, result.message


def test_退款金额分区存在但0行按0计(out, tmp_path):
    """分区存在但 0 行（20261107/08 的退款就是这样）且没有筛选时按 0 计。"""
    from src.models import QueryConditions

    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u1", 100.0, "20260925", pay_index=1)],
        refunds=[],
        ready={"dwd_trade_payment_di": ["20260925"], "dwd_trade_refund_di": ["20260925"]},
    )
    source = _CountingSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天退款金额",
        conditions=QueryConditions(metric="refund_amount", time="昨天", plan={}),
        llm=StubLLM(intent={"metric": "refund_amount", "time": {"expr": "昨天"}}),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert float(result.result.rows[0][0]) == 0.0
    assert "按 0 计" in result.message


def test_退款金额按产品缺分区仍拒绝(out, tmp_path):
    """按产品拆退款金额时缺分区意味着整组未知，不能凭空给所有产品补 0。"""
    from src.models import QueryConditions

    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u1", 100.0, "20260925", pay_index=1)],
        refunds=[],
        ready={"dwd_trade_payment_di": ["20260925"], "dwd_trade_refund_di": []},
    )
    source = _CountingSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天各产品的退款金额",
        conditions=QueryConditions(
            metric="refund_amount", time="昨天", dimensions=["app"], plan={},
        ),
        llm=StubLLM(intent={"metric": "refund_amount", "time": {"expr": "昨天"}, "dimensions": ["app"]}),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "dwd_trade_refund_di" in result.message and "20260925" in result.message


def test_退款金额跨天缺分区补0(out, tmp_path):
    """逐日退款金额：中间/末端缺分区的那天补 0，已有数据的天保留。"""
    from src.models import QueryConditions

    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u1", 100.0, "20260925", pay_index=1)],
        refunds=[
            _row("r0", 1.0, "20260923", pay_index=0),
            _row("r1", 5.0, "20260925", pay_index=1),
        ],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260923", "20260925"],
        },
    )
    source = _CountingSource(fixture_dir=fixture)
    result = pipeline.run(
        "2026-09-24到2026-09-25每天的退款金额",
        conditions=QueryConditions(
            metric="refund_amount", time="2026-09-24到2026-09-25", dimensions=["天"], plan={},
        ),
        llm=StubLLM(
            intent={
                "metric": "refund_amount",
                "time": {"expr": "2026-09-24到2026-09-25"},
                "dimensions": ["天"],
            }
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert source.executions == 1
    rows = {str(row[0]): row for row in result.result.rows}
    assert "20260924" in rows and float(rows["20260924"][1]) == 0.0
    assert "20260925" in rows and float(rows["20260925"][1]) == 5.0
    assert "按 0 计" in result.message


# ---------------------------------------------------------------------------
# 第四轮 codex 复核回修：R1 全部产品覆盖、R2 明细表来源聚合、R4 截断确定性摘要、
# R5 金额诉求不被「退款记录」名词覆盖
# ---------------------------------------------------------------------------


def _refund_rate_intent(entity=None):
    return {
        "metric": "退款率",
        "entity": entity,
        "time": {"expr": "近7天"},
        "dimensions": ["产品"],
        "filters": [],
    }


def _all_products_result(pipeline_result):
    result = pipeline_result.result
    columns = result.columns
    return {row[columns.index("app_name")] for row in result.rows}


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize("entity_value", [None, "haven"], ids=["槽位漏填", "槽位带历史haven"])
def test_历史产品限定_当前全部范围覆盖历史值(kind, entity_value, out):
    """R1：当前小句明确「所有产品」时，模型槽位（含历史继承的 haven）不能把它
    收窄成单产品；支付和退款两侧都不许出现 haven 等值，返回全部 9 个产品键。"""
    source = _CountingSource()
    result = pipeline.run(
        "近7天各产品的退款率，上次只看 haven，这次看所有产品",
        llm=StubLLM(intent=_refund_rate_intent(
            None if entity_value is None else {"type": "app", "value": entity_value},
        )),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    apps = _all_products_result(result)
    assert len(apps) == 9, apps
    assert source.executions == 1
    assert "app_name = 'haven'" not in result.sql, "历史 haven 不能进入任何一侧 SQL"
    assert "haven" not in result.sql, result.sql
    assert any("全部产品" in step for step in result.steps), result.steps


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_历史排除_当前只看sitin_不因过期排除拒绝(kind, out):
    """R1：过期小句里的「排除 haven」是历史口径，不能拦下当前明确的选择。"""
    source = _CountingSource()
    result = pipeline.run(
        "近7天各产品的退款率，上次排除 haven，这次只看 sitin",
        llm=StubLLM(intent=_refund_rate_intent()),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    apps = _all_products_result(result)
    assert apps == {"sitin"}, apps
    assert source.executions == 1
    assert "app_name = 'sitin'" in result.sql
    assert "haven" not in result.sql, "过期排除的产品不能带入本轮过滤"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_当前明确排除_时序问法仍拒绝零执行(kind, out):
    """R1：当前小句里的明确排除仍是 Q1 口径——「这次排除 haven」拒绝且零执行。"""
    source = _CountingSource()
    result = pipeline.run(
        "近7天各产品的退款率，haven 之前看过了，这次排除 haven",
        llm=StubLLM(intent=_refund_rate_intent()),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "排除" in result.message and "haven" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_取消筛选与当前点名冲突零执行(kind, out):
    """R1：当前小句同时点名产品和取消筛选，两者冲突，澄清且零执行。"""
    source = _CountingSource()
    result = pipeline.run(
        "近7天各产品的退款率，这次只看 sitin，取消产品筛选",
        llm=StubLLM(intent=_refund_rate_intent()),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "冲突" in result.message and "sitin" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "近7天各产品的退款率，上次只看 haven，这次平台不限",
        "近7天按产品看 haven 的退款率，平台不限",
    ],
)
def test_平台不限_不清掉产品限定(kind, question, out):
    """R1 反向对照：裸「不限」带的是平台维度，不是取消产品筛选——
    产品限定必须保留（haven），绝不放宽成全平台。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent=_refund_rate_intent(
            {"type": "app", "value": "haven"} if "上次" in question else None,
        )),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    apps = _all_products_result(result)
    assert apps == {"haven"}, apps
    assert source.executions == 1
    assert "app_name = 'haven'" in result.sql


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "近7天各产品的退款率，这次不是所有产品都看",
        "近7天各产品的退款率，上次只看 haven，这次不看所有产品",
    ],
)
def test_否定全部产品_未给范围澄清零执行(kind, question, out):
    """R1 反向对照：字面否定「所有产品」不是扩大范围；没给具体范围时
    澄清且执行 0 次，不能静默查全平台。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent=_refund_rate_intent(
            {"type": "app", "value": "haven"} if "上次" in question else None,
        )),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "否定" in result.message or "无法确认" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "entity_value"),
    [
        ("近7天各产品的退款率，这次不是所有产品都看，只看 sitin", None),
        ("近7天各产品的退款率，这次不是所有产品都看，只看 sitin", "haven"),
        ("近7天各产品的退款率，上次只看 haven，这次不是所有产品都看，只看 sitin", "haven"),
    ],
    ids=["槽位漏填", "槽位带haven", "历史haven"],
)
def test_否定全部_已点名产品按点名查(kind, question, entity_value, out):
    """V1-2：否定全量 + 当前点名 sitin 时，否定句里的「所有产品」不是正向
    取消筛选，不能和点名判冲突——只查 sitin、执行 1 次；槽位里的 haven
    （含上一轮历史值）是已淘汰的值，不能进入本轮过滤。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent=_refund_rate_intent(
            {"type": "app", "value": entity_value} if entity_value else None,
        )),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    apps = _all_products_result(result)
    assert apps == {"sitin"}, apps
    assert source.executions == 1
    assert "app_name = 'sitin'" in result.sql
    assert "haven" not in result.sql, "槽位/历史里的 haven 不能进入本轮过滤"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_历史排除_当前只看sitin_历史槽位不拦(kind, out):
    """R1-续：首步模型仍填过期排除的产品 haven 时，当前明确的选择覆盖
    已淘汰的历史槽位——只查 sitin、执行 1 次。"""
    source = _CountingSource()
    result = pipeline.run(
        "近7天各产品的退款率，上次排除 haven，这次只看 sitin",
        llm=StubLLM(intent=_refund_rate_intent({"type": "app", "value": "haven"})),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    apps = _all_products_result(result)
    assert apps == {"sitin"}, apps
    assert source.executions == 1
    assert "app_name = 'sitin'" in result.sql
    assert "haven" not in result.sql, "已淘汰的历史槽位不能进入本轮过滤"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_明细表作来源_聚合统计照常执行(kind, out):
    """R2：「请用退款明细表统计昨天的退款金额合计」要的是确定聚合，
    「明细表」只是来源名词，不能在执行前被当成导出明细拒掉。"""
    source = _CountingSource()
    result = pipeline.run(
        "请用退款明细表统计昨天的退款金额合计",
        llm=_PlanStub(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.card.metric == "refund_amount"
    assert result.result.rows[0][0] == pytest.approx(2.1396)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_查一下明细表金额合计_按聚合执行(kind, out):
    """V3-2：「查一下退款明细表的退款金额合计」与「请用退款明细表统计…」
    业务目的相同——要的是确定聚合，「明细表」只是来源名词，执行 1 次返回
    2.1396，不能按导出明细误拒。"""
    source = _CountingSource()
    result = pipeline.run(
        "查一下退款明细表的退款金额合计",
        llm=_PlanStub(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.card.metric == "refund_amount"
    assert result.result.rows[0][0] == pytest.approx(2.1396)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_统计退款明细行数_按笔数执行(kind, out):
    """R2 对照：统计明细行数是 count 聚合，不是原始行导出。"""
    source = _CountingSource()
    result = pipeline.run(
        "统计退款明细行数",
        llm=_PlanStub(
            sql="SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.card.metric == "refund_count"
    assert result.result.rows[0][0] == 1


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_列出明细再统计_混合诉求澄清零执行(kind, out):
    """R2-续：明确要列出原始行、又混着统计金额的混合诉求澄清、执行 0 次，
    不能静默只交付聚合。"""
    source = _CountingSource()
    result = pipeline.run(
        "请列出每条退款明细，再统计昨天的退款金额合计",
        llm=StubLLM(intent={
            "metric": "refund_amount", "entity": None,
            "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
        }),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "混合诉求必须澄清且零执行"
    assert "明细" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_用明细表查金额_按聚合执行(kind, out):
    """Q3：「用退款明细表查一下昨天的退款金额」——「明细表」在来源位置，
    用户要的是该表上的金额聚合。执行 1 次返回 2.1396，不能按导出明细误拒。"""
    source = _CountingSource()
    result = pipeline.run(
        "用退款明细表查一下昨天的退款金额",
        llm=_PlanStub(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.card.metric == "refund_amount"
    assert result.result.rows[0][0] == pytest.approx(2.1396)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "这个字段是不是不全，请导出一份2026年9月 l**********_p********_unified_"
        "payment_transactions_payment_orders_summary_data_store 表中涉及 onerway "
        "渠道完整字段的表格",
        "帮我导出一份 luncharity_payments_details_records_transactions_orders_"
        "summary_by_merchant_channel_platform_data_daily 表里 2026 年 8 月的所有数据",
    ],
    ids=["脱敏长表名", "长业务限定"],
)
def test_脱敏长表名导出_超90字符窗口仍拒答零执行(kind, question, out):
    """Q3：脱敏长表名把「导出」和「完整字段/所有数据」拉开到 90 字符以上。
    表名长度和业务限定不作为独立依据——只要导出动作与原始行对象同句出现，
    就按明细导出拒答、执行 0 次，即使模型映射出可执行的指标槽位。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(
            sql="SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "payment_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "脱敏长表名导出必须零执行"
    assert "导出" in result.message and "指标" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "谢谢你，先这样",
        "好的，谢谢",
        "好的谢谢，先这样吧",
    ],
)
def test_闲聊收尾句_模型给指标槽位也零执行(kind, question, out):
    """Q3：纯寒暄/收尾句整句没有任何取数依据，模型误判成指标查询、给出
    错误但可执行的指标槽位时也必须零执行——执行一条无关的 SUM 是最坏的
    那种"看着正常"的错误。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent={
            "metric": "payment_amount", "entity": None,
            "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
        }),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "闲聊/收尾必须零执行"
    assert "寒暄" in result.message, result.message


@pytest.mark.parametrize(
    "question",
    [
        "导出原始退款明细",
        "导出退款明细表并统计金额",
    ],
)
def test_导出明细类问法_仍拒答零执行(question, out):
    """R2 对照：导出措辞/混合诉求仍是导出请求，澄清且执行 0 次。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent={
            "metric": "refund_amount", "entity": None,
            "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
        }),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "导出/混合明细诉求必须零执行"
    assert "明细" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "这个字段是不是不全，请导出一份2026年9月 "
        "longtable_2026_09_payments_detail_data表中涉及onerway渠道完整字段的表格",
        "这个字段是不是不全，请导出一份2026年9月25日 "
        "longtable_2026_09_payments_detail_data表中涉及onerway渠道完整字段的表格",
    ],
    ids=["月份变体", "单日变体"],
)
def test_长表名导出问法_模型映射指标也拒答零执行(kind, question, out):
    """V3-1：导出动词与「完整字段的表格」被长表名/业务限定拉开 60+ 字符时，
    护栏同样识别成明细导出——即使模型映射出支付金额指标也拒答、执行 0 次、
    不返回无关的聚合数。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(
            sql="SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "payment_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "长表名导出问法必须零执行"
    assert "明细" in result.message, result.message


@pytest.fixture
def three_product_fixture(tmp_path):
    """同日 3 个产品：支付各 100，退款 10/20/60（整段退款率 90/300=0.3）。"""
    payments = [
        _row("pa", 100, "20260925", app="a", pay_index=1),
        _row("pb", 100, "20260925", app="b", pay_index=2),
        _row("pc", 100, "20260925", app="c", pay_index=3),
    ]
    refunds = [
        _row("ra", 10, "20260925", app="a", pay_index=1),
        _row("rb", 20, "20260925", app="b", pay_index=2),
        _row("rc", 60, "20260925", app="c", pay_index=3),
    ]
    ready = {
        "dwd_trade_payment_di": ["20260925"],
        "dwd_trade_refund_di": ["20260925"],
    }
    return _trade_fixture(tmp_path, payments, refunds, ready)


def _refund_rate_product_intent():
    return {
        "metric": "退款率",
        "entity": None,
        "time": {"expr": "昨天"},
        "dimensions": ["产品"],
        "filters": [],
    }


def test_截断结果_模型全量结论不进正文(three_product_fixture, out, monkeypatch):
    """R4：行数截断后即使模型输出「全量退款率为 15%」这类虚假整体结论，
    也复用确定性摘要——正文只描述已展示的行，模型解读不进入最终回答。"""
    from src.config import get_settings

    monkeypatch.setattr(get_settings(), "row_limit", 2)
    source = _CountingSource(fixture_dir=three_product_fixture)
    result = pipeline.run(
        "昨天各产品的退款率",
        llm=StubLLM(
            intent=_refund_rate_product_intent(),
            answer="全量退款率为 15%。",
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.result is not None and result.result.truncated
    assert result.result.row_count == 2
    assert "全量退款率" not in result.message, result.message
    assert "已展示 2 行内" in result.message, result.message
    assert "不是全量" in result.message, result.message


def test_完整结果保留正常解读(three_product_fixture, out):
    """R4 对照：没截断时模型解读照常进入正文，整体值按整段 sum/sum 给出。"""
    source = _CountingSource(fixture_dir=three_product_fixture)
    result = pipeline.run(
        "昨天各产品的退款率",
        llm=StubLLM(
            intent=_refund_rate_product_intent(),
            answer="三个产品里 c 的退款率最高。",
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.result is not None and not result.result.truncated
    assert "三个产品里 c 的退款率最高。" in result.message
    assert "整体 0.3" in result.message, result.message


def test_截断单行结果_明确不是全量(three_product_fixture, out, monkeypatch):
    """R4 对照：命中上限且只取回 1 行时，首段同样标清不是全量。"""
    from src.config import get_settings

    monkeypatch.setattr(get_settings(), "row_limit", 1)
    source = _CountingSource(fixture_dir=three_product_fixture)
    result = pipeline.run(
        "昨天各产品的退款率",
        llm=StubLLM(intent=_refund_rate_product_intent(), answer="这是全量。"),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.result is not None and result.result.truncated
    assert "这是全量。" not in result.message, result.message
    assert "只取了前 1 行" in result.message, result.message


def test_sql自带limit真顶到_首段同样标清不是全量(kb, ds, out):
    """R4 兼容路径：模型 SQL 自带 LIMIT 且真顶到时，首段按截断口径写，
    模型解读不进入正文（不能漏回「这是全量」这类结论）。"""
    llm = StubLLM(
        sql=CALL_BY_APP_SQL + "\nLIMIT 2",
        intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["app_name"],
        },
        answer="这是全量合计。",
    )
    result = pipeline.run(
        "拆一下昨天各产品的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out
    )
    assert result.ok, result.message
    assert result.result is not None and result.result.truncated
    assert "这是全量合计。" not in result.message, result.message
    assert "已展示 2 行合计" in result.message, result.message
    assert "不是全量" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_退款记录作来源_明确金额诉求不被纠正成笔数(kind, out):
    """R5：模型已正确识别 refund_amount 时，「退款记录」作为来源名词出现
    不能覆盖「退了多少钱」的明确金额诉求——仍按金额执行，不是 1 笔。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款记录一共退了多少钱",
        llm=_PlanStub(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_amount"
    assert source.executions == 1
    assert result.result.rows[0][0] == pytest.approx(2.1396)
    assert not any("别名契约" in step for step in result.steps), result.steps


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "昨天退款记录里的退款金额是多少",
        "昨天退款明细里一共退了多少钱",
    ],
)
def test_退款记录金额口径_对照问法返回金额(kind, question, out):
    """R5 控制组：金额口径的相近问法都正确返回 2.1396。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_amount"
    assert result.result.rows[0][0] == pytest.approx(2.1396)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_退款记录条数问法_仍按笔数执行(kind, out):
    """R5 对照：明确问条数仍按笔数，金额口径不抢笔数口径。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天有多少条退款记录",
        llm=_PlanStub(
            sql="SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count"
    assert source.executions == 1
    assert result.result.rows[0][0] == 1


def test_退款记录金额问法_模型写成笔数SQL执行前拦下(out):
    """R5 模型 SQL 兼容路径：指标选 refund_amount 但 SQL 写 count(1) 时，
    度量表达式护栏在执行前拦下，不静默返回 1 笔冒充金额。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款记录一共退了多少钱",
        llm=StubLLM(
            sql="SELECT count(1) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "count(1) 不能冒充退款金额执行"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_退款记录金额问法_错误笔数槽位被确定性纠正(kind, out):
    """R5-续：首步模型填 refund_count 时，明确金额诉求用同表金额卡确定性
    纠正——仍执行金额口径、返回 2.1396，不返回 1 笔。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款记录一共退了多少钱",
        llm=_PlanStub(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_amount"
    assert source.executions == 1
    assert result.result.rows[0][0] == pytest.approx(2.1396)
    assert any("纠正" in step for step in result.steps), result.steps


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_退款记录金额问法_错误笔数槽位配笔数SQL被护栏拦下(kind, out):
    """R5-续 防误执行：槽位填 refund_count 且 SQL 写 count(1) 时，纠正后的
    金额卡与 count SQL 度量不匹配，护栏在执行前拦下、执行 0 次。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款记录一共退了多少钱",
        llm=StubLLM(
            sql="SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "笔数 SQL 不能冒充金额执行"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_行数问法_错误金额槽位被确定性纠正(kind, out):
    """R5-续 对照：「统计退款明细行数」首步填 refund_amount 时，明确笔数
    诉求用同表行数卡纠正——执行 count(1)、返回 1 笔。"""
    source = _CountingSource()
    result = pipeline.run(
        "统计退款明细行数",
        llm=_PlanStub(
            sql="SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count"
    assert source.executions == 1
    assert result.result.rows[0][0] == 1
    assert any("纠正" in step for step in result.steps), result.steps


# ---------------------------------------------------------------------------
# 最终裁决回修：金额名词 + 裸「有多少」（V2-1 反方向残留 / V3-2，P1 错数）
# ---------------------------------------------------------------------------


_REFUND_AMOUNT_SQL = (
    "SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
    "WHERE pt = '20260925'"
)
_REFUND_AMOUNT_WEEK_SQL = (
    "SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
    "WHERE pt >= '20260919' AND pt <= '20260925'"
)
_REFUND_COUNT_SQL = (
    "SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
    "WHERE pt = '20260925'"
)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "time_expr", "sql", "want"),
    [
        ("昨天退款金额有多少", "昨天", _REFUND_AMOUNT_SQL, 2.1396),
        ("昨天的退款金额有多少", "昨天", _REFUND_AMOUNT_SQL, 2.1396),
        ("退款金额合计有多少", "昨天", _REFUND_AMOUNT_SQL, 2.1396),
        ("退款总金额有多少", "昨天", _REFUND_AMOUNT_SQL, 2.1396),
        ("总退款金额有多少", "昨天", _REFUND_AMOUNT_SQL, 2.1396),
        ("昨天退款额有多少", "昨天", _REFUND_AMOUNT_SQL, 2.1396),
        ("退款总额有多少", "昨天", _REFUND_AMOUNT_SQL, 2.1396),
        ("近7天退款金额有多少", "近7天", _REFUND_AMOUNT_WEEK_SQL, 658.9036),
    ],
)
def test_金额名词裸有多少_金额槽位按金额执行(kind, question, time_expr, sql, want, out):
    """V2-1 反方向残留 / V3-2：金额名词紧贴「有多少」是金额诉求（金额名词是
    疑问的对象，不是筛选词），模型已正确填 refund_amount 时不能被静默翻成
    笔数卡——执行 1 次、返回金额（昨天 2.1396、近 7 天 658.9036）。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(
            sql=sql,
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": time_expr}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_amount", result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == pytest.approx(want), result.result.rows
    assert not any("纠正" in step for step in result.steps), result.steps


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "time_expr", "want"),
    [
        ("昨天退款金额有多少", "昨天", 2.1396),
        ("退款金额合计有多少", "昨天", 2.1396),
        ("退款总金额有多少", "昨天", 2.1396),
        ("昨天退款额有多少", "昨天", 2.1396),
        ("退款总额有多少", "昨天", 2.1396),
        ("近7天退款金额有多少", "近7天", 658.9036),
    ],
)
def test_金额名词裸有多少_笔数槽位被确定性纠正为金额(kind, question, time_expr, want, out):
    """V2-1 反方向残留 / V3-2 双槽位：模型误填 refund_count 时，金额名词紧贴
    「有多少」仍按金额执行——同表金额卡确定性纠正，执行 1 次、返回金额，
    不能交付笔数 1。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(
            sql=_REFUND_COUNT_SQL,
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": time_expr}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_amount", result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == pytest.approx(want), result.result.rows
    assert any("纠正" in step for step in result.steps), result.steps


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "metric_in", "sql"),
    [
        # 明确笔数诉求不被金额名词纠正——「多少条」是笔数诉求。
        ("昨天有多少条退款记录", "refund_amount", _REFUND_AMOUNT_SQL),
        # 裸「有多少」前面是「笔数」（不是金额名词）时仍是笔数诉求。
        ("昨天退款笔数有多少", "refund_count", _REFUND_COUNT_SQL),
    ],
)
def test_金额名词裸有多少_笔数问法不被纠正为金额(kind, question, metric_in, sql, out):
    """V2-1/V3-2 对照：金额名词紧贴「有多少」的修复不能反噬明确的笔数问法——
    「多少条」仍按笔数，「笔数+有多少」仍是笔数口径。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(
            sql=sql,
            intent={
                "metric": metric_in, "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count", result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == 1, result.result.rows


_REFUND_COUNT_THRESHOLD_SQL = (
    "SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
    "WHERE pt = '20260925' AND amount > 10"
)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "退款记录里金额大于10的有多少记录",
        "退款金额大于10的退款记录有多少条",
    ],
)
def test_金额阈值_笔数诉求不纠正且SQL带谓词返回0条(kind, question, out):
    """V1-1：原话带单笔金额阈值、明确问记录条数时，笔数诉求优先（不被裸
    「金额」纠正成金额卡），阈值由代码补进受限参数——SQL 带 amount>10 谓词、
    返回 0 条。无阈值的 1 笔不是带阈值问法的正确结果。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(
            sql=_REFUND_COUNT_THRESHOLD_SQL,
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count"
    assert source.executions == 1
    assert result.result.rows[0][0] == 0, "带 amount>10 阈值的笔数是 0，不是无阈值 1 笔"
    assert "amount > 10" in result.sql, result.sql
    assert not any("纠正" in step for step in result.steps), result.steps


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_金额阈值_模型携带筛选同样带谓词返回0条(kind, out):
    """V1-1 携带筛选对照：模型已填 amount > 10 时结果一致——执行 1 次、
    返回 0 条、SQL 带谓词，不能退化成重试失败。"""
    source = _CountingSource()
    result = pipeline.run(
        "退款记录里金额大于10的有多少记录",
        llm=_PlanStub(
            sql=_REFUND_COUNT_THRESHOLD_SQL,
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": ["amount > 10"],
            },
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count"
    assert source.executions == 1
    assert result.result.rows[0][0] == 0
    assert "amount > 10" in result.sql, result.sql


def test_金额阈值_模型SQL漏谓词执行前拦下(out):
    """V1-1 防误执行：旧入口模型 SQL 漏写金额谓词时护栏拦下、执行 0 次——
    不能静默返回无阈值的 1 笔冒充带阈值的答案。"""
    source = _CountingSource()
    result = pipeline.run(
        "退款记录里金额大于10的有多少记录",
        llm=_PlanStub(
            sql="SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925'",
            intent={
                "metric": "refund_count", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "漏金额谓词的 COUNT 不能执行"


# ---------------------------------------------------------------------------
# Q1（本轮）：上界 / 区间 / 并列阈值 / 中文尾数 / 边界差异
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "needles", "want"),
    [
        # 上界：样本当天唯一退款 2.1396，小于 2 的笔数是 0，不是无阈值 1 笔。
        ("昨天退款金额小于 2 的退款记录有多少条", ["amount < 2"], 0),
        # 区间：在 3 到 10 之间按 >= 3 且 <= 10 落实，两个谓词缺一不可。
        ("昨天退款金额在 3 到 10 之间的退款记录有多少条",
         ["amount >= 3", "amount <= 10"], 0),
        # 并列：大于 1 且小于 2 两个条件同时生效（SQL 只保留 > 1 时是 1 笔错数）。
        ("昨天退款金额大于 1 且小于 2 的退款记录有多少条",
         ["amount > 1", "amount < 2"], 0),
        # 中文尾数：大于 1 万五 = 15000，不能因 `int("五")` 提前求值报错。
        ("昨天退款金额大于 1 万五的退款记录有多少条", ["amount > 15000"], 0),
    ],
)
def test_金额阈值_区间与上界完整进入查询(kind, question, needles, want, out):
    """Q1：上界、区间、并列阈值与中文尾数全部由代码补进受限参数——
    结构化编译路径的 SQL 必须带全部谓词，样本下笔数都是 0。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count", result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == want, result.result.rows
    for needle in needles:
        assert needle in result.sql, result.sql


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_金额阈值_模型漏填区间上界由代码补齐(kind, out):
    """Q1 模型漏填分支：问「大于1且小于2」但模型只填 amount > 1 时，
    上界 < 2 由代码补进最终参数，SQL 两条谓词都在，不能只保留 > 1 返回 1 笔。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款金额大于 1 且小于 2 的退款记录有多少条",
        llm=_PlanValueStub(
            sql=_REFUND_COUNT_THRESHOLD_SQL,
            intent=_REFUND_COUNT_INTENT,
            plan={"filters": [{"column": "amount", "op": ">", "value": 1}]},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert "amount > 1" in result.sql, result.sql
    assert "amount < 2" in result.sql, result.sql
    assert result.result.rows[0][0] == 0, result.result.rows


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_金额阈值_模型填错区间上界按原话数值替换(kind, out):
    """Q1 冲突核对分支：问「大于1且小于2」但模型把上界填成 amount < 50，
    以原话数值为准替换成 < 2，不能按模型的错误上界执行。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款金额大于 1 且小于 2 的退款记录有多少条",
        llm=_PlanValueStub(
            sql=_REFUND_COUNT_THRESHOLD_SQL,
            intent=_REFUND_COUNT_INTENT,
            plan={"filters": [{"column": "amount", "op": "<", "value": 50}]},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert "amount < 50" not in result.sql, result.sql
    assert "amount < 2" in result.sql, result.sql
    assert "amount > 1" in result.sql, result.sql
    assert result.result.rows[0][0] == 0, result.result.rows


def test_金额阈值_旧入口区间漏一个谓词执行前拦下(out):
    """Q1 旧入口护栏分支：模型 SQL 只带 amount > 1、漏掉 < 2 时护栏拦下、
    执行 0 次——不能静默按单边条件取数。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款金额大于 1 且小于 2 的退款记录有多少条",
        llm=_PlanStub(
            sql="SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925' AND amount > 1",
            intent=_REFUND_COUNT_INTENT,
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0, "区间只兑现一边谓词的 SQL 不能执行"


def test_金额阈值_旧入口区间两个谓词都在执行(out):
    """Q1 旧入口对照：模型 SQL 带全 amount > 1 AND amount < 2 时执行 1 次、
    返回 0 条——与结构化编译路径同值。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款金额大于 1 且小于 2 的退款记录有多少条",
        llm=_PlanStub(
            sql="SELECT count(1) AS refund_count FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925' AND amount > 1 AND amount < 2",
            intent=_REFUND_COUNT_INTENT,
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == 0, result.result.rows


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "needle", "want"),
    [
        # 边界差异：样本金额恰好 2.1396，< 与 <= 的答案必须不同。
        ("昨天退款金额小于 2.1396 的退款记录有多少条", "amount < 2.1396", 0),
        ("昨天退款金额小于等于 2.1396 的退款记录有多少条", "amount <= 2.1396", 1),
        # 正向对照：大于 1 执行 1 次返回 1 笔，产品与日期条件不受影响。
        ("昨天退款金额大于 1 的有多少笔", "amount > 1", 1),
    ],
)
def test_金额阈值_边界与正向对照(kind, question, needle, want, out):
    """Q1：金额恰好等于边界时 < 与 <= 答案不同；正向对照「大于 1」执行 1 次
    返回 1 笔，谓词、产品（sitin）与日期（20260925）条件同时落实。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count", result.message
    assert source.executions == 1
    assert needle in result.sql, result.sql
    assert "pt = '20260925'" in result.sql, result.sql
    assert result.result.rows[0][0] == want, result.result.rows


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_金额阈值_上下界矛盾澄清零执行(kind, out):
    """Q1：原话自己的条件互相矛盾（大于5且小于3）时明确澄清、执行 0 次。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款金额大于 5 且小于 3 的退款记录有多少条",
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "金额" in (result.message or ""), result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "昨天退款金额大于 3 或退款金额小于 10 的退款笔数",
        "昨天退款金额大于 3 或小于 10 的退款笔数",
    ],
)
def test_金额阈值_或连接澄清零执行(kind, question, out):
    """B1：两个金额条件用「或」连接时当前计划只支持 AND——既不能静默当
    AND 执行（返回 0 笔错数），也不能只留一边，必须澄清且执行 0 次。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "或" in (result.message or ""), result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_金额阈值_模型多加反向条件按原话整组替换(kind, out):
    """B1：问「大于 1」时模型多填的「小于 2」不能 AND 进去（否则唯一退款
    2.1396 被静默滤成 0 笔）——原话给出的整组金额谓词覆盖同一筛选槽，
    SQL 只留 amount > 1，执行 1 次返回 1 笔。"""
    source = _CountingSource()
    result = pipeline.run(
        "昨天退款金额大于 1 的退款笔数",
        llm=_PlanValueStub(
            sql=_REFUND_COUNT_THRESHOLD_SQL,
            intent=_REFUND_COUNT_INTENT,
            plan={"filters": [{"column": "amount", "op": "<", "value": 2}]},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert "amount > 1" in result.sql, result.sql
    assert "amount < 2" not in result.sql, result.sql
    assert result.result.rows[0][0] == 1, result.result.rows


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_金额阈值_阈值组与同列等值按原话同时保留(kind, out):
    """V2-1：阈值组存在时同列显式等值不能被静默丢弃——「大于 10 且等于
    93.2938」两条谓词同时生效，返回 93.2938；只按大于 10 会静默错成
    129.5555。"""
    source = _CountingSource()
    result = pipeline.run(
        "2026-09-23 退款金额大于 10 且退款金额等于 93.2938 的退款金额合计",
        llm=_PlanValueStub(
            sql=_REFUND_AMOUNT_SQL,
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "2026-09-23"}, "dimensions": [], "filters": [],
            },
            plan={"filters": [
                {"column": "amount", "op": ">", "value": 10},
                {"column": "amount", "op": "=", "value": 93.2938},
            ]},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert "amount > 10" in result.sql, result.sql
    assert "amount = 93.2938" in result.sql, result.sql
    assert result.result.rows[0][0] == pytest.approx(93.2938), result.result.rows


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_金额阈值_等值与阈值边界矛盾澄清零执行(kind, out):
    """V2-1 配套：等值金额不满足阈值边界（「大于 10 且等于 5」）没有任何金额
    能同时满足——澄清且执行 0 次，不能执行一个恒空的查询。"""
    source = _CountingSource()
    result = pipeline.run(
        "2026-09-23 退款金额大于 10 且退款金额等于 5 的退款金额合计",
        llm=_PlanValueStub(
            sql=_REFUND_AMOUNT_SQL,
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "2026-09-23"}, "dimensions": [], "filters": [],
            },
            plan={"filters": [{"column": "amount", "op": "=", "value": 5}]},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "矛盾" in result.message, result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_金额阈值_只改日期继承已确认条件(kind, out):
    """B1：首轮确认「大于 1」后，只把日期改成前天、不带任何新金额条件——
    已确认的 amount > 1 必须继承，不能退化成无阈值笔数。"""
    source = _CountingSource()
    first = pipeline.run(
        "昨天退款金额大于 1 的退款笔数",
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert first.ok and first.conditions is not None, first.message
    assert source.executions == 1
    conditions = first.conditions.model_copy(deep=True)
    conditions.time = "前天"
    replay = pipeline.run(
        "按条件重新查询退款笔数",
        conditions=conditions,
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out,
    )
    assert replay.ok, replay.message
    assert source.executions == 2
    assert "amount > 1" in replay.sql, replay.sql
    assert "pt = '20260924'" in replay.sql, replay.sql


# ---------------------------------------------------------------------------
# 交易域样板（PRD 设计验收 4）
# ---------------------------------------------------------------------------


@pytest.fixture
def trade_template_fixture(tmp_path):
    """两笔不同订单各支付 100（支付总额 200）；退款分区可配置是否就绪。"""
    payments = [
        _row("u1", 100.0, "20260925", app="haven", pay_index=1),
        _row("u2", 100.0, "20260925", app="haven", pay_index=2),
    ]
    ready = {
        "dwd_trade_payment_di": ["20260925"],
        "dwd_trade_refund_di": ["20260925"],
    }
    return _trade_fixture(tmp_path, payments, [], ready), ready


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_交易域样板_两笔不同订单各支付100合计200(kind, trade_template_fixture, out):
    """两笔不同订单各支付 100：支付总额是 200，不是按订单去重后的 100。"""
    fixture, _ = trade_template_fixture
    source = _CountingSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天支付金额",
        llm=_PlanStub(
            sql="SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925'",
            intent={"metric": "payment_amount", "entity": None,
                    "time": {"expr": "昨天"}, "dimensions": [], "filters": []},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == 200, result.result.rows


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_交易域样板_有支付退款就绪无事件返回0(kind, trade_template_fixture, out):
    """有支付、退款分区已就绪且无事件：退款率是 0%，不是「查不到数据」。"""
    fixture, _ = trade_template_fixture
    source = _CountingSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天退款率",
        llm=_PlanStub(
            sql="SELECT 1",
            intent={"metric": "退款率", "entity": None,
                    "time": {"expr": "昨天"}, "dimensions": [], "filters": []},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert float(result.result.rows[0][result.result.columns.index("refund_rate")]) == 0.0
    assert "查不到" not in result.message, "退款就绪且无事件是 0%，不是没数据"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_交易域样板_退款分区未就绪按0计并标明日期和来源(kind, trade_template_fixture, out):
    """退款分量声明了 missing: zero：退款分区未就绪时按 0 计，不整轮失败。

    支付是必需分量，退款缺分区只影响退款分母，必须在回答里标明来源表和日期。
    """
    import json as _json
    fixture, ready = trade_template_fixture
    ready["dwd_trade_refund_di"] = ["20260924"]
    (fixture / "partitions.json").write_text(_json.dumps(ready), encoding="utf-8")
    source = _CountingSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天退款率",
        llm=_PlanStub(
            sql="SELECT 1",
            intent={"metric": "退款率", "entity": None,
                    "time": {"expr": "昨天"}, "dimensions": [], "filters": []},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert float(result.result.rows[0][result.result.columns.index("refund_rate")]) == 0.0
    assert "dwd_trade_refund_di" in result.message, "要标明按 0 计的来源表"
    assert "20260925" in result.message, "要标明缺分区的日期"
    assert "按 0 计" in result.message, "要说明缺分区按 0 计"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_交易域样板_必需表分区未就绪仍明确失败(kind, trade_template_fixture, out):
    """支付是必需分量：缺分区仍然明确失败，标明来源表和日期，绝不降级成 0。"""
    import json as _json
    fixture, ready = trade_template_fixture
    ready["dwd_trade_payment_di"] = []
    (fixture / "partitions.json").write_text(_json.dumps(ready), encoding="utf-8")
    source = _CountingSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天退款率",
        llm=_PlanStub(
            sql="SELECT 1",
            intent={"metric": "退款率", "entity": None,
                    "time": {"expr": "昨天"}, "dimensions": [], "filters": []},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "dwd_trade_payment_di" in result.message, "要标明未就绪的来源表"
    assert "20260925" in result.message, "要标明未就绪的日期"


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_交易域样板_按新用户拆退款率澄清人群归属零执行(kind, trade_template_fixture, out):
    """「按新用户拆退款率」：两侧 is_new_user 分别按支付日/退款日定义，
    先澄清人群归属，业务 SQL 执行 0 次。"""
    fixture, _ = trade_template_fixture
    source = _CountingSource(fixture_dir=fixture)
    result = pipeline.run(
        "按新用户拆昨天的退款率",
        llm=_PlanStub(
            sql="SELECT 1",
            intent={"metric": "退款率", "entity": None,
                    "time": {"expr": "昨天"}, "dimensions": ["新用户"], "filters": []},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "支付日" in result.message and "退款日" in result.message, result.message
    assert "人群归属" in result.message, result.message


# ---------------------------------------------------------------------------
# 最终验收回修：V1-1 阈值写法 / V2-1 金额卡阈值 / V2-2 原始行+聚合混合
# ---------------------------------------------------------------------------


class _PlanValueStub(StubLLM):
    """编译参数返回指定 plan（用于「模型已填阈值」对照）。"""

    def __init__(self, sql, intent, plan):
        super().__init__(sql=sql, intent=intent)
        self.plan = plan

    def complete(self, system, user, **kwargs):
        if "语义查询参数" in system:
            return json.dumps(self.plan, ensure_ascii=False)
        return super().complete(system, user, **kwargs)


_REFUND_COUNT_INTENT = {
    "metric": "refund_count", "entity": None,
    "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
}
_REFUND_AMOUNT_INTENT = {
    "metric": "refund_amount", "entity": None,
    "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
}


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "op", "value"),
    [
        ("退款记录里金额大于十的有多少记录", ">", 10),
        ("退款记录里金额在10以上的有多少记录", ">=", 10),
        ("退款记录里金额大于一万的有多少记录", ">", 10000),
        ("退款记录里金额大于1万的有多少记录", ">", 10000),
        ("退款记录里金额大于10万的有多少记录", ">", 100000),
        ("退款记录里金额大于十万的有多少记录", ">", 100000),
        ("退款记录里金额大于1,000的有多少记录", ">", 1000),
        ("退款记录里金额大于1.5万的有多少记录", ">", 15000),
    ],
)
def test_金额阈值_单位与中文写法按原话数值解析(kind, question, op, value, out):
    """V1-1（最终验收）：阈值支持万/千/百/亿、中文数字与千分位写法，SQL 按
    原话数值兑现谓词——样本昨天唯一退款 2.1396，上述阈值下笔数都是 0，
    不能返回无阈值的 1 笔，也不能把「1万」截成 amount > 1。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count"
    assert source.executions == 1
    assert result.result.rows[0][0] == 0, "带阈值的笔数是 0，不是无阈值 1 笔"
    assert f"amount {op} {value}" in result.sql, result.sql


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "plan", "needle"),
    [
        ("退款记录里金额大于1万的有多少记录",
         {"filters": [{"column": "amount", "op": ">", "value": 10000}]},
         "amount > 10000"),
        ("退款记录里金额大于1,000的有多少记录",
         {"filters": [{"column": "amount", "op": ">", "value": 1000}]},
         "amount > 1000"),
    ],
)
def test_金额阈值_模型已填对的值不被截断重写(kind, question, plan, needle, out):
    """V1-1 回归：模型已经正确给出 amount > 10000 / 1000 时，
    `_enforce_amount_threshold` 不能把正确条件删掉按截断值重写。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanValueStub(sql=_REFUND_COUNT_THRESHOLD_SQL,
                           intent=_REFUND_COUNT_INTENT, plan=plan),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == 0
    assert needle in result.sql, result.sql


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_金额阈值_同一列其它比较条件保留(kind, out):
    """V1-1：`_enforce_amount_threshold` 只替换与阈值同方向的条件——
    「金额大于10且小于50」时模型填的区间上界（amount < 50）必须保留。"""
    source = _CountingSource()
    result = pipeline.run(
        "退款记录里金额大于10且小于50的有多少记录",
        llm=_PlanValueStub(
            sql=_REFUND_COUNT_THRESHOLD_SQL,
            intent=_REFUND_COUNT_INTENT,
            plan={"filters": [
                {"column": "amount", "op": ">", "value": 10},
                {"column": "amount", "op": "<", "value": 50},
            ]},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert "amount > 10" in result.sql, result.sql
    assert "amount < 50" in result.sql, result.sql
    assert result.result.rows[0][0] == 0


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "退款记录里金额大于几万的有多少记录",
        "退款记录里金额在多少以上",
    ],
)
def test_金额阈值_数值无法确定时澄清零执行(kind, question, out):
    """V1-1：原话提到「金额+比较词」但数值无法确定（几万/多少）时，
    不能执行无阈值查询把 1 笔当成带阈值的答案——澄清且执行 0 次。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "金额" in (result.message or ""), result.message


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "metric", "rows"),
    [
        # 金额卡：SQL 必须带 amount > 10，样本唯一退款 2.1396 被滤掉，SUM 为 NULL。
        ("退款记录里金额大于10的退款金额合计是多少", "refund_amount", [[None]]),
        # 笔数卡：裸「有多少」是笔数诉求，不能把阈值定语「金额」当成金额诉求
        # 纠正成金额卡；样本唯一退款 2.1396 被滤掉，COUNT 为 0。
        ("退款记录中金额大于10的有多少", "refund_count", [[0]]),
    ],
)
def test_金额卡阈值_谓词兑现返回空值(kind, question, metric, rows, out):
    """V2-1：金额阈值分别落到 refund_amount / refund_count——SQL 必须带
    amount > 10，样本唯一退款 2.1396 被滤掉，SUM 为 NULL、COUNT 为 0，
    不能静默返回无阈值的 2.1396 或 1 笔。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert result.card.metric == metric, result.message
    assert source.executions == 1
    assert "amount > 10" in result.sql, result.sql
    assert result.result.rows == rows, result.result.rows


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    "question",
    [
        "把所有字段都列出来，再统计退款金额合计",
        "请给我原始行，再统计昨天的退款金额合计",
        "把全部数据都列出来，还要统计退款金额合计",
    ],
)
def test_原始行加统计_混合诉求澄清零执行(kind, question, out):
    """V2-2：「所有字段/原始行 + 统计」混合诉求必须澄清且执行 0 次，
    不能只静默交付聚合结果。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_AMOUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert not result.ok and result.result is None, result.message
    assert source.executions == 0
    assert "明细" in (result.message or ""), result.message


# ---------------------------------------------------------------------------
# 最终验收回修：V1-1 残留（≥1e6 十进制字面量）/ V2-1 计数口径 / V2-2·V3-1 同方向替换
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "op", "literal"),
    [
        ("退款记录里金额大于100万的有多少记录", ">", "1000000"),
        ("退款记录里金额大于一亿的有多少记录", ">", "100000000"),
        ("退款记录里金额在100万以上的有多少记录", ">=", "1000000"),
    ],
)
def test_金额阈值_大额写成十进制字面量(kind, question, op, literal, out):
    """V1-1 残留：阈值 ≥1e6 时护栏片段必须写成十进制字面量（1000000），
    不能是 :g 的 1e+06——后者与 SQL token 永不相等，两模式 0 执行、
    用户只看到「SQL 校验未通过」。样本唯一退款 2.1396，这些阈值下笔数为 0。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == 0
    assert f"amount {op} {literal}" in result.sql, result.sql


def _refund_only_fixture(tmp_path, amounts):
    """只有退款表的合成 fixture：amounts 里每个值一行 20260925 的退款。"""
    return _trade_fixture(
        tmp_path,
        payments=[],
        refunds=[
            _row(f"u{index}", amount, "20260925")
            for index, amount in enumerate(amounts, start=1)
        ],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
def test_裸有多少_计数口径不被金额纠正(kind, tmp_path, out):
    """V2-1：裸「有多少」是笔数诉求——50 元退款 fixture 上「金额大于10的
    有多少」必须返回 COUNT=1，不能把阈值定语「金额」当成金额诉求、
    把模型正确选的笔数卡纠正成金额卡（SUM=50 是错数）。"""
    source = _CountingSource(fixture_dir=_refund_only_fixture(tmp_path, [50]))
    result = pipeline.run(
        "退款记录中金额大于10的有多少",
        llm=_PlanStub(sql=_REFUND_COUNT_THRESHOLD_SQL, intent=_REFUND_COUNT_INTENT),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_count", result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == 1
    assert "amount > 10" in result.sql, result.sql


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "plan_filters", "needle", "expected"),
    [
        # 「在10以上」是 >= 10；模型填了同方向但比较符不同的 amount > 10，
        # 必须整体替换，不能留下 (amount > 10) AND (amount >= 10) 把 10 滤掉。
        ("退款记录里金额在10以上的有多少记录",
         [{"column": "amount", "op": ">", "value": 10}], "amount >= 10", 4),
        # 「大于10」是 > 10；模型填了更严的 >= 100，同方向下界整体替换，
        # 20/50/100 三笔留下。
        ("退款记录里金额大于10的有多少记录",
         [{"column": "amount", "op": ">=", "value": 100}], "amount > 10", 3),
    ],
)
def test_金额阈值_同方向不同比较符整体替换(kind, question, plan_filters, needle, expected, tmp_path, out):
    """V2-2 / V3-1：模型填的同方向下界（比较符不同）必须整体替换成原话数值，
    不能与代码谓词求交后静默少算（3 vs 4、1 vs 3）。"""
    source = _CountingSource(fixture_dir=_refund_only_fixture(tmp_path, [10, 20, 50, 100]))
    result = pipeline.run(
        question,
        llm=_PlanValueStub(
            sql=_REFUND_COUNT_THRESHOLD_SQL,
            intent=_REFUND_COUNT_INTENT,
            plan={"filters": plan_filters},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == expected, result.result.rows
    assert needle in result.sql, result.sql


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("question", "plan_filters", "amounts", "expected"),
    [
        # 恰 10 元一笔：在10以上 = >= 10，金额卡 SUM=10（模型填 > 10 被整体替换）。
        ("退款记录里金额在10以上的退款金额合计",
         [{"column": "amount", "op": ">", "value": 10}], [10], 10.0),
        # 四值 fixture：大于10 + 模型 >= 100 被替换，SUM=20+50+100=170。
        ("退款记录里金额大于10的退款金额合计",
         [{"column": "amount", "op": ">=", "value": 100}], [10, 20, 50, 100], 170.0),
        # 区间：大于10且小于50，模型上界 < 50 保留，SUM=20。
        ("退款记录里金额大于10且小于50的退款金额合计",
         [{"column": "amount", "op": ">", "value": 10},
          {"column": "amount", "op": "<", "value": 50}], [10, 20, 50, 100], 20.0),
    ],
)
def test_金额卡_同方向替换与区间上界执行(kind, question, plan_filters, amounts, expected, tmp_path, out):
    """V2-2 / V3-1 金额卡：同方向下界替换后行级护栏必须豁免同一原话的阈值
    诉求（含区间上界），执行 1 次并按完整条件求和——不能把可执行查询误拒成
    0 执行。"""
    source = _CountingSource(fixture_dir=_refund_only_fixture(tmp_path, amounts))
    result = pipeline.run(
        question,
        llm=_PlanValueStub(
            sql=_REFUND_COUNT_THRESHOLD_SQL,
            intent=_REFUND_COUNT_INTENT,
            plan={"filters": plan_filters},
        ),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_amount", result.message
    assert source.executions == 1
    assert result.result.rows[0][0] == pytest.approx(expected), result.result.rows


# ---------------------------------------------------------------------------
# V1-1 回修：直接入口的「原话区间 vs 过期时间槽」回归
# ---------------------------------------------------------------------------
# 飞书 legacy（structured=False）与直接 structured 入口都没有首步理解的
# 「原话时间复核」——模型把「近7天」填成「昨天」时，以前会按过期槽位静默
# 执行单日（2.1396 而非区间合计 658.9036）。修复后原话显式时间窗口为权威：
# SQL 分区区间与合计值都按原话窗口执行；原话口径确定不了时 0 执行澄清。


class _WindowStub(_PlanStub):
    """V1-1 回归桩：intent 槽位固定「昨天」；knowledge 模式模型写 SQL 时
    按 prompt 里的分区硬性约束照抄（真模型照抄问题日期会被既有护栏拦下）。"""

    def __init__(self):
        super().__init__(
            sql="",
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        )

    def complete(self, system, user, **kwargs):
        if "硬性约束" in user:
            constraint = re.search(r"pt >= '(\d{8})' AND pt <= '(\d{8})'", user)
            if constraint:
                self.calls += 1
                return (
                    "```sql\nSELECT sum(amount) AS refund_amount "
                    "FROM sitindw.dwd_trade_refund_di "
                    f"WHERE pt >= '{constraint.group(1)}' AND pt <= '{constraint.group(2)}'\n```"
                )
        return super().complete(system, user, **kwargs)


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize("structured", [False, True], ids=["lark-direct", "structured-direct"])
@pytest.mark.parametrize(
    ("phrase", "p_start", "p_end", "want"),
    [
        ("近7天", "20260919", "20260925", 658.9036),
        ("近3天", "20260923", "20260925", 256.6442),
        # 本月（0901..0930）被分区存在性钳制到 fixture 数据范围 0912..0925，
        # 期望合计按执行区间计算。
        ("本月", "20260912", "20260925", 1382.644),
        ("上周", "20260914", "20260920", 687.4171),
    ],
)
def test_原话区间时间覆盖过期槽位_直接入口(kind, structured, phrase, p_start, p_end, want, out):
    """V1-1：原话「近7天/近N天/本月/上周」+ 槽位「昨天」必须按原话窗口执行。

    断言 SQL 分区区间与区间合计值（不能只断言不报错），且不能退化成过期
    槽位的单日分区。
    """
    source = _CountingSource()
    result = pipeline.run(
        f"{phrase}退款金额有多少",
        llm=_WindowStub(),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=structured,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_amount", result.message
    assert source.executions == 1
    assert f"'{p_start}'" in result.sql and f"'{p_end}'" in result.sql, result.sql
    assert "pt = '20260925'" not in result.sql, result.sql
    assert result.result.rows[0][0] == pytest.approx(want), result.result.rows


def test_原话近7天_模型SQL仍写单日_飞书入口被分区护栏拦截零执行(out):
    """V1-1 第二层保险：分区口径修正为近 7 天后，模型照抄过期槽位写单日 SQL
    的组合落到既有「SQL 分区与统计窗口不一致」护栏——0 次执行，而不是把
    2.1396 当区间合计交付。"""
    source = _CountingSource()
    result = pipeline.run(
        "近7天退款金额有多少",
        llm=StubLLM(
            sql=_REFUND_AMOUNT_SQL,
            intent={
                "metric": "refund_amount", "entity": None,
                "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
            },
        ),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out, structured=False,
    )
    assert not result.ok, result.message
    assert source.executions == 0, "单日 SQL 不能按过期槽位冒充区间合计"
    assert "没有覆盖算出来的统计区间 20260919~20260925" in result.message, result.message


# ---------------------------------------------------------------------------
# V2-1 回修：开口后缀（以来）只对覆盖到昨天（range_end == T-1）的区间跳过
# ---------------------------------------------------------------------------
# 上一轮 `skip_open_suffix` 只判 is_range，把「上周以来/上个月以来/去年以来」
# 静默收窄成「上周/上个月/去年」按封闭区间执行（上周以来 → 687.4171，而项目
# 口径是起点到 T-1 = 0914~0925 = 1125.5101 或澄清 0 执行）。修复判据：
# 仅当 resolve_time(span).range_end == T-1 时后缀不改变窗口（近7天/本周/本月/
# 今年）；否则与网页首步一致地拒绝。同根并入：直接入口复用首步的未定义时间词
# 护栏（「上周末」→ 上周）与多窗口护栏（「上周和近7天」不能只摘一个执行）。
# 网页首步对「近7天以来」等 range_end==T-1 的问法仍为澄清（第 6 轮记录差异
# O-6，非阻断）；直接入口执行的是与裸窗口完全相同的正确区间，绝不比裸窗口宽。


class _SlotWindowStub(_WindowStub):
    """V2-1 回归桩：intent 时间槽可参数化，覆盖「模型归一化成上周以来」与
    「原样保留」两种槽位；SQL 仍按 prompt 分区约束照抄。"""

    def __init__(self, slot: str):
        super().__init__()
        self.intent = {
            "metric": "refund_amount", "entity": None,
            "time": {"expr": slot}, "dimensions": [], "filters": [],
        }


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("phrase", "slot", "p_start", "p_end", "want"),
    [
        # range_end == T-1：「以来」不改变窗口，按裸窗口执行并核对 SQL 区间与合计值。
        ("近7天以来", "近7天以来", "20260919", "20260925", 658.9036),
        ("近7天以来", "昨天", "20260919", "20260925", 658.9036),
        ("本周以来", "本周以来", "20260921", "20260925", 438.093),
        # 本月/今年/最近一个月 起点早于 fixture 表史，被分区存在性钳制到 0912。
        ("本月以来", "本月以来", "20260912", "20260925", 1382.644),
        ("今年以来", "今年以来", "20260912", "20260925", 1382.644),
        ("今年以来", "昨天", "20260912", "20260925", 1382.644),
        ("最近一个月以来", "昨天", "20260912", "20260925", 1382.644),
    ],
)
def test_覆盖到昨天的区间_开口后缀不改变窗口_直接入口执行(kind, phrase, slot, p_start, p_end, want, out):
    """V2-1：range_end == T-1 的区间（近7天/本周/本月/今年）后面的「以来」
    不改变可执行窗口，跳过开口后缀护栏、按裸窗口执行——不能退化成过期槽位
    的单日分区。"""
    source = _CountingSource()
    result = pipeline.run(
        f"{phrase}退款金额有多少",
        llm=_SlotWindowStub(slot),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=False,
    )
    assert result.ok, result.message
    assert result.card.metric == "refund_amount", result.message
    assert source.executions == 1
    assert f"'{p_start}'" in result.sql and f"'{p_end}'" in result.sql, result.sql
    assert "pt = '20260925'" not in result.sql, result.sql
    assert result.result.rows[0][0] == pytest.approx(want), result.result.rows


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize(
    ("phrase", "slot"),
    [
        # range_end < T-1：「以来」要的是起点到 T-1，服务端读不全就必须澄清 0 执行，
        # 绝不能把「上周以来」静默收窄成「上周」按封闭区间执行。
        ("上周以来", "上周以来"),
        ("上周以来", "昨天"),
        ("上个月以来", "上个月以来"),
        ("上季度以来", "上季度以来"),
        ("去年以来", "去年以来"),
        # 未定义口径的时间词：直接入口与首步同判，不能取可解析前缀「上周」执行。
        ("上周末", "上周末"),
        ("上周末", "上周"),
        # Q2：未定义词与可解析窗口并列（中间隔着「和」）也要整句拒绝，
        # 不能把「上周末」摘成「上周」只答半句时间诉求。
        ("中秋和上周末", "上周末"),
        ("中秋和上周末", "上周"),
        # 单日 + 开口后缀仍无法确定窗口。
        ("今天以来", "今天以来"),
    ],
)
def test_过去封闭区间_开口后缀不跳过_直接入口澄清零执行(kind, phrase, slot, out):
    """V2-1：range_end < T-1 的区间（上周/上个月/上季度/去年）与未定义口径
    时间词（上周末）在直接入口澄清且 0 执行，与网页首步同判。"""
    source = _CountingSource()
    result = pipeline.run(
        f"{phrase}退款金额有多少",
        llm=_SlotWindowStub(slot),
        kb=kind(), datasource=source, today=TODAY, output_dir=out, structured=False,
    )
    assert not result.ok, result.message
    assert source.executions == 0, result.message
    assert "时间" in result.message, result.message


class _EntrySlotStub(StubLLM):
    """首步理解 + 取数 SQL 桩：request_type=data、退款金额、时间槽取 slot。"""

    def __init__(self, slot: str):
        super().__init__(sql="", intent={}, answer="退款金额是这个数。")
        self.slot = slot

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        if "解析器" in system:
            return json.dumps(
                {
                    "request_type": "data",
                    "metric": "退款金额",
                    "entity": {"type": "none", "value": ""},
                    "time": {"expr": self.slot, "status": "explicit",
                             "fragment": self.slot},
                    "dimensions": [], "filters": [], "attribution": False,
                    "knowledge": {"kind": "", "target": ""}, "reply": "",
                },
                ensure_ascii=False,
            )
        if "语义查询参数" in system:
            return "{}"
        if "可视化专家" in system or "数据分析师" in system:
            return StubLLM.complete(self, system, user, model=model, max_tokens=max_tokens)
        found = re.search(r"pt >= '(\d{8})' AND pt <= '(\d{8})'", user)
        if found:
            self.calls += 1
            return (
                "```sql\nSELECT sum(amount) AS refund_amount "
                "FROM sitindw.dwd_trade_refund_di "
                f"WHERE pt >= '{found.group(1)}' AND pt <= '{found.group(2)}'\n```"
            )
        self.calls += 1
        return (
            "```sql\nSELECT sum(amount) AS refund_amount "
            "FROM sitindw.dwd_trade_refund_di WHERE pt = '20260925'\n```"
        )


def _web_entry_run(question: str, slot: str, out) -> dict:
    """网页入口实际链路：parse.understand + QueryMetricTool（pre_intent）。"""
    kb = KnowledgeBase()
    llm = _EntrySlotStub(slot)
    try:
        understanding = parse.understand(question, llm=llm, model="m", kb=kb, today=TODAY)
    except parse.UnderstandingError as error:
        return {"ok": False, "exec": 0, "value": None, "message": str(error)}
    source = _CountingSource()
    ctx = ToolContext(
        kb=kb, datasource=source, llm=llm, today=TODAY, output_dir=out,
        parsed_intent=understanding.intent,
        parsed_is_followup=understanding.is_followup, structured=True,
    )
    result = QueryMetricTool().run({"question": question}, ctx)
    pr = result.raw
    return {
        "ok": bool(pr.ok),
        "exec": source.executions,
        "value": float(pr.result.rows[0][0]) if pr.ok and pr.result else None,
        "message": pr.message,
    }


@pytest.mark.parametrize(
    ("question", "slot", "expect", "needle"),
    [
        # 裸窗口：两入口执行同一窗口、同一合计值。
        ("上周退款金额有多少", "上周", ("exec", 687.4171), ""),
        ("近7天退款金额有多少", "昨天", ("exec", 658.9036), ""),
        # 过去封闭区间 + 以来 / 未定义时间词 / 单日 + 以来：两入口同为澄清 0 执行。
        ("上周以来退款金额有多少", "上周以来", ("reject", None), ""),
        ("上周以来退款金额有多少", "昨天", ("reject", None), ""),
        ("上个月以来退款金额有多少", "上个月以来", ("reject", None), ""),
        ("上季度以来退款金额有多少", "上季度以来", ("reject", None), ""),
        ("去年以来退款金额有多少", "去年以来", ("reject", None), ""),
        ("上周末退款金额有多少", "上周末", ("reject", None), ""),
        ("今天以来退款金额有多少", "今天以来", ("reject", None), ""),
        # Q2：未定义时间词（中秋）与可解析窗口（上周末→上周）并列时，
        # 两入口同为澄清 0 执行，消息要点名未定义的时间词。
        ("中秋和上周末的退款金额", "上周末", ("reject", None), "中秋"),
        ("中秋和上周末的退款金额", "上周", ("reject", None), "中秋"),
        # 多窗口：两入口同为澄清 0 执行，直接入口的消息要点名多个窗口。
        ("上周和近7天退款金额有多少", "上周", ("reject", None), "多个时间窗口"),
        ("本月和上个月退款金额有多少", "本月", ("reject", None), "多个时间窗口"),
        ("昨天和前天退款金额有多少", "昨天", ("reject", None), "多个时间窗口"),
    ],
)
def test_两入口同判_直接入口不比网页入口更宽(question, slot, expect, needle, out):
    """V2-1 收敛回归：直接 pipeline.run 与网页 parse.understand 对同一批问句
    必须同判——执行同值（executions 与合计值都一致）或同为澄清 0 执行。"""
    source = _CountingSource()
    direct = pipeline.run(
        question,
        llm=_SlotWindowStub(slot),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
        structured=False,
    )
    web = _web_entry_run(question, slot, out)
    mode, want = expect
    if mode == "exec":
        assert direct.ok, direct.message
        assert web["ok"], web["message"]
        assert source.executions == web["exec"] == 1
        assert direct.result.rows[0][0] == pytest.approx(want), direct.result.rows
        assert web["value"] == pytest.approx(want), web
    else:
        assert not direct.ok, direct.message
        assert source.executions == 0, direct.message
        assert not web["ok"], web["message"]
        assert web["exec"] == 0, web
    if needle:
        assert needle in direct.message, direct.message


# ---------------------------------------------------------------------------
# 2026-12-09 triage 回归：未录入指标、对比问法、粗粒度缺数、HAVING 边界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_metric", ["daily_profit", "net_revenue"])
def test_业务利润问法_未录入澄清且零执行(model_metric, out):
    """QH-01：「业务利润」不是 daily_profit 的别名，模型选谁都不能执行。"""
    source = _CountingSource()
    result = pipeline.run(
        "业务利润是多少",
        llm=StubLLM(intent={
            "metric": model_metric, "entity": None,
            "time": {"expr": "昨天"}, "dimensions": [],
        }),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok
    assert source.executions == 0, "未录入指标必须澄清，不能执行取数"
    assert "未录入" in result.message
    assert "业务利润" in result.message
    assert "daily_profit" not in result.message


def test_业务利润和收入并列_保留未录入短语且零执行(out):
    """QH-01：并列句不能删掉被 blocker 遮住的短语后静默只答收入。"""
    source = _CountingSource()
    result = pipeline.run(
        "业务利润和收入是多少",
        llm=StubLLM(intent={
            "metric": "payment_amount", "entity": None,
            "time": {"expr": "昨天"}, "dimensions": [],
        }),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok
    assert source.executions == 0
    assert "业务利润" in result.message
    assert "未录入" in result.message
    assert "payment_amount" in result.message
    assert "daily_profit" not in result.message


@pytest.mark.parametrize(
    "question",
    ["支付金额对比退款金额是多少", "支付金额vs退款金额", "支付金额比退款金额多多少"],
)
def test_对比问法零执行并列出两个指标(question, out):
    """QH-07：对比/差额问法只交付一个数会静默丢掉另一半。"""
    source = _CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent={
            "metric": "payment_amount", "entity": None,
            "time": {"expr": "昨天"}, "dimensions": [],
        }),
        kb=KnowledgeBase(), datasource=source, today=TODAY, output_dir=out,
    )
    assert not result.ok
    assert source.executions == 0
    assert "payment_amount" in result.message
    assert "refund_amount" in result.message


def test_多表按周汇总_必需分量某天0行必须拒绝(tmp_path, out):
    """QH-08：按天会拒绝的缺数，按周/月不能用 sum 把它当 0 吞掉。"""
    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u14", 100.0, "20260914"), _row("u16", 100.0, "20260916")],
        refunds=[_row("u15", 10.0, "20260915")],
        ready={
            "dwd_trade_payment_di": ["20260914", "20260915", "20260916"],
            "dwd_trade_refund_di": ["20260914", "20260915", "20260916"],
        },
    )
    ds = FixtureDataSource(fixture_dir=fixture)
    for dimension in ("周", "月"):
        result = pipeline.run(
            "退款率",
            llm=StubLLM(intent={
                "metric": "refund_rate", "entity": None,
                "time": {"expr": "2026-09-14到2026-09-16"}, "dimensions": [dimension],
            }),
            kb=KnowledgeBase(), datasource=ds, today=date(2026, 9, 27), output_dir=out,
        )
        assert not result.ok, f"按{dimension}汇总时必需分量缺数被吞成了 0：{result.message}"
        assert "必需分量" in result.message


@pytest.mark.parametrize(
    ("question", "intent"),
    [
        (
            "昨天各产品的净收入",
            {"metric": "net_revenue", "entity": None, "time": {"expr": "昨天"},
             "dimensions": ["产品"], "filters": []},
        ),
        (
            "昨天haven的净收入",
            {"metric": "net_revenue", "entity": {"type": "app", "value": "haven"},
             "time": {"expr": "昨天"}, "dimensions": [], "filters": []},
        ),
    ],
    ids=["按产品分组", "实体筛选"],
)
def test_多表分组路径_必需分量整列NULL必须拒绝(tmp_path, out, question, intent):
    """R-P0-02：支付分区声明就绪但 0 行时，分组/实体路径不能交付 -退款额。

    未分组路径原有「任意一行 NULL 即拒绝」；分组路径此前整段跳过检查，
    于是 haven 的支付整列为 NULL 仍交付 net_revenue=-10。单个分组没有支付
    可能只是该产品当天没有事件，不能误判；但所有行都为 NULL 是整侧分量缺数。
    """
    fixture = _trade_fixture(
        tmp_path,
        payments=[],
        refunds=[_row("u1", 10.0, "20260925")],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )
    ds = FixtureDataSource(fixture_dir=fixture)
    result = pipeline.run(
        question, llm=StubLLM(intent=intent), kb=KnowledgeBase(), datasource=ds,
        today=TODAY, output_dir=out, structured=True,
    )
    assert not result.ok and result.result is None, result.message
    assert "必需分量" in result.message and "pay" in result.message, result.message


def test_多表分组路径_可选分量0行按0计且支付有数正常交付(tmp_path, out):
    """R-P0-02 对照：退款声明 missing: zero，分组路径下 0 行补齐为 0 照常交付。"""
    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u1", 10.0, "20260925")],
        refunds=[],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )
    ds = FixtureDataSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天各产品的净收入",
        llm=StubLLM(intent={
            "metric": "net_revenue", "entity": None,
            "time": {"expr": "昨天"}, "dimensions": ["产品"], "filters": [],
        }),
        kb=KnowledgeBase(), datasource=ds, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    row = result.result.rows[0]
    columns = result.result.columns
    assert row[columns.index("app_name")] == "haven"
    # 可选分量的原始列保留 NULL（公式里 coalesce 按 0 计），净收入仍是 10。
    assert float(row[columns.index("net_revenue")]) == pytest.approx(10.0)


def test_单值_HAVING_不补0(tmp_path, out):
    """QH-09：被 HAVING 排除的空结果不能再按 missing: zero 补成 0。"""
    from src.models import QueryConditions

    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u1", 100.0, "20260924")],
        refunds=[_row("u1", 10.0, "20260924")],
        ready={
            "dwd_trade_payment_di": ["20260924", "20260925"],
            "dwd_trade_refund_di": ["20260924"],
        },
    )
    ds = FixtureDataSource(fixture_dir=fixture)
    conditions = QueryConditions(
        metric="refund_amount", time="2026-09-25",
        plan={"having": [{"op": ">", "value": 5}]},
    )
    result = pipeline.run(
        "2026-09-25退款金额大于5", conditions=conditions,
        llm=StubLLM(intent={"metric": "refund_amount", "time": {"expr": "昨天"}}),
        kb=KnowledgeBase(), datasource=ds, today=date(2026, 9, 26), output_dir=out,
    )
    assert not result.ok, "HAVING > 5 被 0 满足，交付了一个与条件矛盾的 0"
    assert result.result is None or result.result.rows != [[0]]


def test_按天_HAVING_不补0行(tmp_path, out):
    """QH-09：按天序列里，被 HAVING 排除的缺分区日不能补一行 0。"""
    from src.models import QueryConditions

    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u1", 100.0, "20260924")],
        refunds=[_row("u1", 10.0, "20260924")],
        ready={
            "dwd_trade_payment_di": ["20260924", "20260925"],
            "dwd_trade_refund_di": ["20260924"],
        },
    )
    ds = FixtureDataSource(fixture_dir=fixture)
    conditions = QueryConditions(
        metric="refund_amount", time="2026-09-24到2026-09-25", dimensions=["天"],
        plan={"having": [{"op": ">", "value": 5}]},
    )
    result = pipeline.run(
        "退款金额按天", conditions=conditions,
        llm=StubLLM(intent={
            "metric": "refund_amount", "time": {"expr": "2026-09-24到2026-09-25"},
        }),
        kb=KnowledgeBase(), datasource=ds, today=date(2026, 9, 26), output_dir=out,
    )
    assert result.ok, result.message
    labels = [str(row[0]) for row in result.result.rows]
    assert "20260925" not in labels, "被 HAVING 排除的 0 不能被补回序列"


def test_HAVING_不会把分区条件报成附加筛选(kb, ds, out):
    """QH-09：WHERE 段在 HAVING 处结束，正文只报 HAVING 一条附加筛选。"""
    from src.models import QueryConditions

    conditions = QueryConditions(
        metric="payment_amount", time="2026-09-25",
        plan={"having": [{"op": ">", "value": 100}]},
    )
    result = pipeline.run(
        "2026-09-25支付金额大于100", conditions=conditions,
        llm=StubLLM(intent={"metric": "payment_amount", "time": {"expr": "2026-09-25"}}),
        kb=kb, datasource=ds, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert "附加筛选：sum(amount) > 100" in result.message
    assert "附加筛选：(pt" not in result.message
    assert "附加筛选：（pt" not in result.message


# ---------------------------------------------------------------------------
# QW-04 追问/首问实体必须有原话证据
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
def test_追问模型凭空注入实体必须丢弃(kind, ds, out):
    """上一轮没有实体，「那这个呢」模型却返回 haven：不能继承这个凭空实体。"""
    from src.conversation import Conversation

    conversation = Conversation()
    first = pipeline.run(
        "近7天各产品的退款率",
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": []}),
        kb=kind(), datasource=ds, today=TODAY, output_dir=out, conversation=conversation,
    )
    assert first.ok, first.message
    injected = pipeline.run(
        "那这个呢",
        llm=StubLLM(intent={"metric": "退款率", "entity": {"type": "app", "value": "haven"},
                            "time": {"expr": ""}, "dimensions": None, "filters": None}),
        kb=kind(), datasource=ds, today=TODAY, output_dir=out, conversation=conversation,
    )
    assert injected.ok, injected.message
    assert "app_name = 'haven'" not in injected.sql, "注入的实体不能进 SQL"
    assert injected.intent.entity is None
    assert injected.conditions.entity is None
    # 后续追问继续干净
    later = pipeline.run(
        "换成上周",
        llm=StubLLM(intent={"metric": "退款率", "entity": None,
                            "time": {"expr": "上周"}, "dimensions": None, "filters": None}),
        kb=kind(), datasource=ds, today=TODAY, output_dir=out, conversation=conversation,
    )
    assert later.ok, later.message
    assert "app_name = 'haven'" not in later.sql


def test_指标词不会被当成首问实体(kb, ds, out):
    """模型把「收入」填进 entity 时不能报"业务字典里没有 收入"。"""
    result = pipeline.run(
        "收入",
        llm=StubLLM(
            sql="SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925'",
            intent={"metric": "payment_amount", "entity": {"type": "app", "value": "收入"},
                    "time": {"expr": "昨天"}, "dimensions": []},
        ),
        kb=kb, datasource=ds, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.intent.entity is None
    assert "业务字典里没有" not in result.message


# ---------------------------------------------------------------------------
# QW-09 missing: zero 补 0 必须让位于原话筛选
# ---------------------------------------------------------------------------


def test_筛选无命中不补0(out):
    """2026-09-25 分区存在，但 is_new_user=1 无命中：不能补成 0。"""
    result = pipeline.run(
        "2026-09-25 新用户的退款金额",
        llm=StubLLM(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260925' AND is_new_user = 1",
            intent={"metric": "refund_amount", "entity": None,
                    "time": {"expr": "2026-09-25"}, "dimensions": [], "filters": ["新用户"]},
        ),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.result.rows == [[None]], "筛选无命中的聚合值应保留 NULL"
    assert "不是 0" in result.message
    assert "没有命中行" not in result.message


def test_缺分区且带筛选也不补0(out):
    """2026-09-26 缺分区 + 原话筛选：同样不能把筛选无命中当成 0。"""
    result = pipeline.run(
        "2026-09-26 新用户的退款金额",
        llm=StubLLM(
            sql="SELECT sum(amount) AS refund_amount FROM sitindw.dwd_trade_refund_di "
                "WHERE pt = '20260926' AND is_new_user = 1",
            intent={"metric": "refund_amount", "entity": None,
                    "time": {"expr": "2026-09-26"}, "dimensions": [], "filters": ["新用户"]},
        ),
        kb=KnowledgeBase(), datasource=FixtureDataSource(), today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    assert result.result.rows == [[None]]
    assert "不是 0" in result.message
    assert "没有命中行" not in result.message


# ---------------------------------------------------------------------------
# QW-12 回答前置查询范围（实体/分组/区间/附加筛选）
# ---------------------------------------------------------------------------


def test_回答首段写清查询范围(kb, ds, out):
    result = pipeline.run(
        "近7天 haven 各产品的订阅收入",
        llm=StubLLM(
            sql="SELECT app_name, sum(amount) AS payment_amount "
                "FROM sitindw.dwd_trade_payment_di "
                "WHERE pt >= '20260919' AND pt <= '20260925' "
                "AND app_name = 'haven' AND product_type = 'subscription' "
                "GROUP BY app_name",
            intent={"metric": "payment_amount",
                    "entity": {"type": "app", "value": "haven"},
                    "time": {"expr": "近7天"}, "dimensions": ["产品"],
                    "filters": ["订阅"]},
        ),
        kb=kb, datasource=ds, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    scope, body = result.message.split("\n\n", 1)
    assert scope.startswith("查询范围：20260919~20260925")
    assert "app_name = haven" in scope, "实体必须写进范围行"
    assert "按 app_name" in scope, "分组必须写进范围行"
    assert "product_type = 'subscription'" in scope, "附加筛选必须写进范围行"
    assert "当日" not in body.split("\n\n")[0], "多天查询首句不能还写当日"


def test_单日查询的首段范围只写日期(kb, ds, out):
    result = pipeline.run(
        "2026-09-25 haven 的支付金额",
        llm=StubLLM(
            sql="SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925' AND app_name = 'haven'",
            intent={"metric": "payment_amount",
                    "entity": {"type": "app", "value": "haven"},
                    "time": {"expr": "2026-09-25"}, "dimensions": [], "filters": []},
        ),
        kb=kb, datasource=ds, today=TODAY, output_dir=out,
    )
    assert result.ok, result.message
    scope = result.message.split("\n\n", 1)[0]
    assert "查询范围：20260925" in scope and "haven" in scope


def test_多表实体筛选_单产品只有退款但支付表全局有数_正常交付(tmp_path, out):
    """R2-P1-01：不能因为当前产品只有退款就拒绝；支付表全局有别的产品即可。"""
    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u1", 10.0, "20260925")],
        refunds=[_row("u2", 7.0, "20260925", app="sitin")],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )
    ds = FixtureDataSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天 sitin 的净收入",
        llm=StubLLM(intent={
            "metric": "net_revenue",
            "entity": {"type": "app", "value": "sitin"},
            "time": {"expr": "昨天"}, "dimensions": [], "filters": [],
        }),
        kb=KnowledgeBase(), datasource=ds, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    rows = result.result.rows
    columns = result.result.columns
    assert float(rows[0][columns.index("net_revenue")]) == pytest.approx(-7.0)


def test_多表分组_退款专用产品不被误拒_与实体筛选一致(tmp_path, out):
    """同一份数据：按产品分组能看到 sitin=-7，实体筛选到 sitin 也不能拒绝。"""
    fixture = _trade_fixture(
        tmp_path,
        payments=[_row("u1", 10.0, "20260925")],
        refunds=[_row("u2", 7.0, "20260925", app="sitin")],
        ready={
            "dwd_trade_payment_di": ["20260925"],
            "dwd_trade_refund_di": ["20260925"],
        },
    )
    ds = FixtureDataSource(fixture_dir=fixture)
    result = pipeline.run(
        "昨天各产品的净收入",
        llm=StubLLM(intent={
            "metric": "net_revenue", "entity": None,
            "time": {"expr": "昨天"}, "dimensions": ["产品"], "filters": [],
        }),
        kb=KnowledgeBase(), datasource=ds, today=TODAY, output_dir=out, structured=True,
    )
    assert result.ok, result.message
    columns = result.result.columns
    rows = {row[columns.index("app_name")]: row for row in result.result.rows}
    assert float(rows["sitin"][columns.index("net_revenue")]) == pytest.approx(-7.0)
    assert float(rows["haven"][columns.index("net_revenue")]) == pytest.approx(10.0)
