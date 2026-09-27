"""端到端：自然语言 → SQL → 结果 → 图表。

用桩 LLM 驱动，不需要真实模型也不需要网络。fixture 数据源是 SQLite，
模型生成的 SQL 会被**真实执行**，所以这些断言验的是真行为，不是我们以为的行为。

重点覆盖失败路径——正常路径只有一条，失败方式有十几种。
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import pytest

from src import pipeline
from src.datasource import FixtureDataSource
from src.kb import KnowledgeBase

TODAY = date(2026, 9, 26)  # 样例数据覆盖到 20260925

CALL_SQL = """
SELECT sum(amount) AS call_revenue
FROM sitindw.dwd_social_call_di
WHERE pt = '20260925' AND status = 'PAID'
"""
CALL_BY_APP_SQL = """
SELECT app_name, sum(amount) AS call_revenue
FROM sitindw.dwd_social_call_di
WHERE pt = '20260925' AND status = 'PAID'
GROUP BY app_name
ORDER BY call_revenue DESC
"""


class StubLLM:
    """按 system prompt 分派响应。sql_sequence 用来测重试：每次调用往后取一条。"""

    def __init__(self, sql: str | list[str] = CALL_SQL, intent: dict | None = None, answer: str = "昨天通话收入是这个数。"):
        self.sql_sequence = sql if isinstance(sql, list) else [sql]
        self.calls = 0
        self.intent = intent or {
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": [],
            "explain": False,
        }
        self.answer = answer
        self.prompts: list[str] = []

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        if "解析器" in system:
            return json.dumps(self.intent, ensure_ascii=False)
        if "可视化专家" in system:
            rows = int(re.search(r"共 (\d+) 行", user).group(1))
            return json.dumps(
                {
                    "title": "通话收入",
                    "xAxis": {"type": "category", "data": [f"c{i}" for i in range(rows)]},
                    "yAxis": {"type": "value"},
                    "series": [{"type": "bar", "data": [100 + i for i in range(rows)]}],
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
    result = pipeline.run("查一下 sitin 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert result.ok, result.message
    assert result.result is not None and result.result.row_count == 1
    assert result.result.rows[0][0] > 0
    assert result.card is not None and result.card.metric == "call_revenue"
    assert result.option is not None and result.option["series"]
    assert result.html_path is not None and Path(result.html_path).exists()
    assert "status = 'PAID'" in result.sql
    assert "pt = '20260925'" in result.sql


def test_dimension_split_produces_multiple_rows(kb, ds, out):
    llm = StubLLM(
        sql=CALL_BY_APP_SQL,
        intent={
            "metric": "call_revenue",
            "entity": None,
            "time": {"expr": "昨天"},
            "dimensions": ["app_name"],
            "explain": False,
        },
    )
    result = pipeline.run("拆一下 sitin 昨天各产品的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

    assert result.ok, result.message
    assert result.result.row_count > 1
    assert result.result.columns[0] == "app_name"
    assert any("按 app_name 分组" in p for p in llm.prompts)


def test_required_filter_is_injected_into_prompt(kb, ds, out):
    """卡片声明的固定过滤必须进 prompt——不加 status='PAID' 口径就错了。"""
    llm = StubLLM()
    pipeline.run("sitindw 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)
    sql_prompts = [p for p in llm.prompts if "硬性约束" in p]
    assert "status = 'PAID'" in sql_prompts[-1]
    assert "pt = '20260925'" in sql_prompts[-1]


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
            "explain": False,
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
    result = pipeline.run("sitin 2026-09-01 的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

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
            "explain": False,
        }
    )
    result = pipeline.run("不存在的应用 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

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
            "explain": False,
        }
    )
    result = pipeline.run("按国家拆 sitin 昨天的通话收入", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)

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


# ---------------------------------------------------------------------------
# 多表指标：SQL 由代码拼，模型不写
# ---------------------------------------------------------------------------

REFUND_RATE_INTENT = {
    "metric": "refund_rate",
    "entity": None,
    "time": {"expr": "昨天"},
    "dimensions": [],
    "explain": False,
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
    row = dict(zip(result.result.columns, result.result.rows[0]))
    assert row["refund"] == pytest.approx(refund_sum, rel=1e-9)
    assert row["payment"] == pytest.approx(payment_sum, rel=1e-9)
    assert row["refund_rate"] == pytest.approx(refund_sum / payment_sum, rel=1e-9)


def test_多表指标分子分母都进结果(kb, ds, out):
    """分子分母要能看到——只给一个率，用户没法判断它是不是离谱。"""
    llm = StubLLM(intent=REFUND_RATE_INTENT)
    result = pipeline.run("昨天的退款率", llm=llm, kb=kb, datasource=ds, today=TODAY, output_dir=out)
    assert {"refund", "payment", "refund_rate"} <= set(result.result.columns)


def test_分量表分区没产出时报错而不是给数(kb, ds, out, monkeypatch):
    """一边有数一边没数时算出来的比率看着正常，实际毫无意义。

    必须明确说"查不到"，不能报一个 0% —— 0% 是个看起来完全合理的值。
    """
    real = ds.partition_exists

    def only_payment(table, partition_key, value):
        if table.endswith("dwd_trade_refund_di"):
            return False
        return real(table, partition_key, value)

    monkeypatch.setattr(ds, "partition_exists", only_payment)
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
    "explain": False,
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
