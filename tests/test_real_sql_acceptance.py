"""真实模型生成的 SQL —— 护栏的**误拦回归样本**。

## 这个文件为什么存在

护栏判据从「片段在场」升级成「约束成立」之后，最大的风险不再是漏放，而是**误拦**：
被拦下的 SQL 会带着错误信息回灌、让模型重写一遍，白烧一次调用；拦得多了，
用户体感就是「这东西老是说我的问题写错了」。

而 `tests/test_guard.py` 里的用例全是**人构造的**，只能证明「我们想到的形状是对的」。
真正该防的是「真实模型写的 SQL 被拦」——所以这里把**实测采集到的真实 SQL** 钉住：
它们必须全部通过护栏。

## 样本怎么来的

2026-09-29，用真实模型（DeepSeek）跑 10 个典型问题、fixture 数据源，采集
`PipelineResult.sql` 原文（只统一了换行）。当时的结果是 **误拦 0/10**。

补样本的方式：改卡片 / prompt / 护栏之后，用 `tests/acceptance_sql.py`（需要真模型）
重新采一批，把**新出现的形状**补进来。

**不要为了让某条样本过而放宽护栏。** 先看它是不是真的写错了——真写错了就该拦，
那就把这条样本删掉，而不是把判据改松。
"""

from __future__ import annotations

import pytest

from src.guard import check_sql
from src.kb import KnowledgeBase

#: 每个元素是 (问句, 模型生成的 SQL, 卡片声明的度量表达式, 这一问的分区区间)。
#: 度量表达式取自 `knowledge/metrics/sitin.md` 对应卡片的 `compute.expression`；
#: 多表卡片的投影由代码重写，不核度量表达式（与生产一致，传空串）。
REAL_SQL = [
    (
        "sitin 昨天的通话收入",
        "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID' AND app_name = 'sitin' LIMIT 10000",
        "sum(amount) AS call_revenue",
        ("20260925", "20260925"),
    ),
    (
        "昨天各产品的支付金额",
        # 注意 `SUM(amount)` 是大写：卡片里写的是小写 `sum(amount)`。
        # 判据必须容忍这种写法差异——真实模型就是这么写的，拦下来只是白烧一次重试。
        "SELECT app_name, SUM(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
        "WHERE pt = '20260925' GROUP BY app_name ORDER BY payment_amount DESC LIMIT 10000",
        "sum(amount) AS payment_amount",
        ("20260925", "20260925"),
    ),
    (
        "近 7 天的通话收入",
        "SELECT SUM(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt >= '20260919' AND pt <= '20260925' AND status = 'PAID' LIMIT 10000",
        "sum(amount) AS call_revenue",
        ("20260919", "20260925"),
    ),
    (
        "按月的支付金额",
        "SELECT substr(pt, 1, 6) AS stat_month, sum(amount) AS payment_amount "
        "FROM sitindw.dwd_trade_payment_di WHERE pt = '20260925' "
        "GROUP BY substr(pt, 1, 6) ORDER BY stat_month LIMIT 10000",
        "sum(amount) AS payment_amount",
        ("20260925", "20260925"),
    ),
    (
        "昨天各渠道的投放花费",
        "SELECT channel, sum(spend) AS ug_spend FROM sitindw.dws_ug_level_stat_di "
        "WHERE pt = '20260925' AND level = 'account' GROUP BY channel LIMIT 10000",
        "sum(spend) AS ug_spend",
        ("20260925", "20260925"),
    ),
    (
        "2026-09-25 的付费笔数",
        "SELECT count(1) AS pay_count FROM sitindw.dwd_trade_payment_di "
        "WHERE pt = '20260925' LIMIT 10000",
        "count(1) AS pay_count",
        ("20260925", "20260925"),
    ),
    (
        "上周的支付金额",
        "SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
        "WHERE pt >= '20260914' AND pt <= '20260920' LIMIT 10000",
        "sum(amount) AS payment_amount",
        ("20260914", "20260920"),
    ),
    (
        "haven 昨天的通话收入",
        "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID' AND app_name = 'haven' LIMIT 10000",
        "sum(amount) AS call_revenue",
        ("20260925", "20260925"),
    ),
    (
        "昨天的退款率(多表, SQL 由代码拼)",
        "SELECT pt AS pt, t1.refund / t2.payment AS refund_rate FROM "
        "(SELECT pt, sum(amount) AS refund FROM sitindw.dwd_trade_refund_di "
        " WHERE pt = '20260925' AND status = 'PAID' GROUP BY pt) t1 "
        "FULL OUTER JOIN (SELECT pt, sum(amount) AS payment FROM sitindw.dwd_trade_payment_di "
        " WHERE pt = '20260925' GROUP BY pt) t2 ON t1.pt = t2.pt LIMIT 10000",
        "",
        ("20260925", "20260925"),
    ),
]


@pytest.fixture(scope="module")
def allowed() -> set[str]:
    return KnowledgeBase().allowed_table_names()


@pytest.mark.parametrize(
    "question,sql,measure,partition_range", REAL_SQL, ids=lambda value: str(value)[:22]
)
def test_真实模型写的_sql_不许被误拦(allowed, question, sql, measure, partition_range):
    """判据升级最大的风险是**误拦**：多拦一次 = 白烧一次模型重写。

    这些 SQL 是真实模型的原文，不是人构造的。它们必须全过。
    """
    # 多表 SQL 是代码拼的 → 走宽松档，与生产一致
    provenance = "assembled" if measure == "" else "model"
    result = check_sql(
        sql,
        allowed,
        partition_key="pt",
        required_measure=measure,
        partition_range=partition_range,
        provenance=provenance,
    )
    assert result.ok, f"真实模型写的 SQL 被拦了（{question}）：{result.reason}"


@pytest.mark.parametrize(
    "sql",
    [
        # 样本的**同义改写**：模型换个写法也得放行，否则等于把误拦搬到了另一条路上
        "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND STATUS = 'PAID' LIMIT 10000",
        "SELECT sum(  amount  ) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID' LIMIT 10000",
        "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE `pt` = '20260925' AND status = 'PAID' LIMIT 50",
        "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID'",
        "SELECT sum(amount) AS total_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID' LIMIT 10000",
    ],
)
def test_同义改写也要放行(allowed, sql: str):
    """别名不是口径：`AS total_revenue` 和 `AS call_revenue` 算的是同一个数。"""
    result = check_sql(
        sql,
        allowed,
        required_measure="sum(amount) AS call_revenue",
        partition_range=("20260925", "20260925"),
    )
    assert result.ok, result.reason
