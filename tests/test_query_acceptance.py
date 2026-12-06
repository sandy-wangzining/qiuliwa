"""CI 验证已标注条件的真实执行结果；自然语言理解由 evaluate_queries 的真实模型回放验收。"""

import json
import os
import sys
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

from scripts import evaluate_queries
from scripts.evaluate_queries import compare_result, load_cases
from src import audit, ossie, pipeline
from src.datasource import FixtureDataSource
from src.kb import KnowledgeBase
from src.models import QueryConditions
from src.ossie import OssieKnowledgeBase
from tests.test_pipeline import TODAY
from tests.test_query_conditions import PresentationOnly

SAMPLES = [
    (case["id"], turn, sample)
    for case in load_cases(date(2026, 9, 25), ["haven", "sitin"])
    for turn, sample in enumerate([case, *case.get("followups", [])])
]


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase])
@pytest.mark.parametrize("case_id,turn,sample", SAMPLES, ids=[f"{key}-{turn}" for key, turn, _ in SAMPLES])
def test_confirmed_business_cases_match_reference_sql(kind, case_id, turn, sample, tmp_path):
    source = FixtureDataSource()
    result = pipeline.run(
        sample["question"], conditions=QueryConditions.model_validate(sample["conditions"]),
        kb=kind(), datasource=source, llm=PresentationOnly(), today=TODAY, output_dir=tmp_path,
    )
    if sample.get("expect") == "refuse":
        assert not result.ok and result.result is None, result.message
    else:
        expected = source.execute(sample["reference"])
        assert compare_result(result, expected, sample["metric"], ordered=sample.get("ordered", False)), (
            case_id, turn, result.message, result.sql,
        )


def test_ossie_replay_compares_the_configured_model(tmp_path, monkeypatch):
    document = yaml.safe_load(ossie.MODEL_PATH.read_text(encoding="utf-8"))
    metric = next(item for item in document["metrics"] if item["name"] == "payment_amount")
    metric["expression"]["dialects"][0]["expression"] += " * 2"
    configured = tmp_path / "replay-model.yaml"
    configured.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    report_path = tmp_path / "report.json"
    monkeypatch.setattr(ossie, "get_settings", lambda: SimpleNamespace(ossie_model_path=configured))
    monkeypatch.setattr(evaluate_queries, "os", SimpleNamespace(environ=dict(os.environ)))
    monkeypatch.setattr(audit, "_LOG", audit.AuditLog(tmp_path / "audit.db"))
    monkeypatch.setattr("src.llm.build_llm", PresentationOnly)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "argv", [
        "evaluate_queries.py", "--mode", "ossie", "--cases", "payment_total", "--report", str(report_path),
    ])
    run = pipeline.run

    def run_confirmed(question, **kwargs):
        return run(
            question, conditions=QueryConditions(metric="payment_amount", time="2026-09-25", plan={}),
            **kwargs,
        )

    monkeypatch.setattr(pipeline, "run", run_confirmed)
    assert evaluate_queries.main() == 1
    record, = json.loads(report_path.read_text(encoding="utf-8"))["cases"]
    assert record["outcome"] == "failed" and " * 2" in record["sql"]
    assert record["rows"][0][0] == pytest.approx(record["expected_rows"][0]["payment_amount"] * 2)


def test_mcs_replay_rejects_an_explicitly_selected_case_for_an_unconfigured_metric(monkeypatch):
    monkeypatch.setattr(evaluate_queries, "os", SimpleNamespace(environ=dict(os.environ)))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "argv", [
        "evaluate_queries.py", "--mode", "mcs", "--cases", "unsupported_multitable_dimension",
    ])
    monkeypatch.setattr("src.llm.build_llm", PresentationOnly)
    with pytest.raises(SystemExit) as error:
        evaluate_queries.main()
    assert error.value.code == 2


# ---------------------------------------------------------------------------
# B4 · 回放把 SQL 执行失败误判成拒答通过
# ---------------------------------------------------------------------------


class _ReplayLLM:
    """evaluate_queries 回放用的模型桩：解析器给固定意图，编译给空计划。"""

    def __init__(self, intent):
        self.intent = intent

    def complete(self, system, user, **kwargs):
        import re
        if "解析器" in system:
            return json.dumps(self.intent, ensure_ascii=False)
        if "语义查询参数" in system:
            return json.dumps({})
        if "可视化专家" in system:
            rows = int(re.search(r"共 (\d+) 行", user).group(1))
            payload = json.loads(re.search(r"^(\[.*\])$", user, re.M).group(1))
            key = list(payload[0])[-1]
            return json.dumps(
                {"title": "t", "xAxis": {"type": "category",
                 "data": [f"c{i}" for i in range(rows)]},
                 "yAxis": {"type": "value"},
                 "series": [{"type": "bar", "data": [row[key] for row in payload]}]},
                ensure_ascii=False,
            )
        if "数据分析师" in system:
            return "ok"
        return "```sql\nSELECT 1\n```"


def _run_evaluate(tmp_path, monkeypatch, cases, llm):
    monkeypatch.setattr(evaluate_queries, "os", SimpleNamespace(environ=dict(os.environ)))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    report_path = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", [
        "evaluate_queries.py", "--mode", "knowledge", "--cases", *cases,
        "--report", str(report_path),
    ])
    monkeypatch.setattr("src.llm.build_llm", lambda: llm)
    code = evaluate_queries.main()
    return code, json.loads(report_path.read_text(encoding="utf-8"))["cases"]


def test_预期空结果也检查ok_执行失败不算空结果():
    """B4：预期空结果也检查状态——pipeline 的契约是「空结果是明确的失败，
    不是 0」：ok=False 且带说明才算空结果通过；执行器失败（result 为 None）
    或把 0 行当成功（ok=True）都不能被「预期空」放过。"""
    empty = pd.DataFrame({"refund_count": []}, dtype="int64")

    def fake(ok, result, message=""):
        return SimpleNamespace(ok=ok, result=result, message=message,
                               card=SimpleNamespace(metric="refund_count"))

    empty_result = SimpleNamespace(sql="", table="", partition="",
                                   columns=["refund_count"], rows=[], row_count=0)
    assert compare_result(fake(False, empty_result, "查不到数据"), empty, "refund_count")
    assert not compare_result(fake(True, empty_result, ""), empty, "refund_count"), (
        "把 0 行当成功结果汇报不能通过"
    )
    assert not compare_result(fake(False, None, "取数失败"), empty, "refund_count"), (
        "执行器失败（无结果行）不是空结果"
    )


def test_拒答回放_执行器调用后失败不是拒答(tmp_path, monkeypatch):
    """B4：结构化链路注入数据源异常——execute 1 次、ok=False 且无结果。
    旧判定把它当拒答通过；现在业务 SQL 执行次数 > 0，标执行失败。"""
    llm = _ReplayLLM({"metric": "refund_rate", "entity": None,
                      "time": {"expr": "2026-09-25"}, "dimensions": ["渠道"], "filters": []})
    real_run = pipeline.run

    def run_and_fail(question, **kwargs):
        kwargs["datasource"].execute("SELECT 1")  # 执行器被调用一次后失败
        return SimpleNamespace(ok=False, result=None, message="取数失败", sql="", conditions=None)

    monkeypatch.setattr(pipeline, "run", run_and_fail)
    code, records = _run_evaluate(tmp_path, monkeypatch, ["unsupported_multitable_dimension"], llm)
    monkeypatch.setattr(pipeline, "run", real_run)
    record, = records
    assert code == 1
    assert record["outcome"] == "execution_failure" and not record["passed"], record
    assert record["executions"] == 1, record


def test_拒答回放_澄清状态与零执行同时成立(tmp_path, monkeypatch):
    """B4 正向对照：真拒答是澄清状态（ok=False、无结果、有说明）**且**
    业务 SQL 执行 0 次，参考 SQL 也没有执行。"""
    llm = _ReplayLLM({"metric": "refund_rate", "entity": None,
                      "time": {"expr": "2026-09-25"}, "dimensions": ["渠道"], "filters": []})
    code, records = _run_evaluate(tmp_path, monkeypatch, ["unsupported_multitable_dimension"], llm)
    record, = records
    assert code == 0
    assert record["outcome"] == "refused" and record["passed"], record
    assert record["executions"] == 0, record
    assert record["reference_executions"] == 0, record
    assert record["message"], "澄清必须带说明"


def test_成功取数_记录执行次数并核对分区谓词(tmp_path, monkeypatch):
    """B4：成功取数检查状态、实际分区/谓词（与参考 SQL 的 WHERE 叶子谓词对账）、
    逐组结果与状态；业务 SQL 与参考 SQL 的执行次数分开记。"""
    llm = _ReplayLLM({"metric": "payment_amount", "entity": None,
                      "time": {"expr": "2026-09-25"}, "dimensions": [], "filters": []})
    code, records = _run_evaluate(tmp_path, monkeypatch, ["payment_total"], llm)
    record, = records
    assert code == 0
    assert record["outcome"] == "correct" and record["passed"], record
    assert record["executions"] == 1, record
    assert record["reference_executions"] == 1, record
    assert record["missing_predicates"] == [], record
    assert record["rows"][0][0] == pytest.approx(record["expected_rows"][0]["payment_amount"])


def test_谓词核对_漏分区或筛选不算通过():
    """B4：谓词核对按参考 SQL 的 WHERE 叶子谓词逐个兑现——SQL 漏掉 pt 分区
    或筛选照样能跑出数，不能只对逐组结果。"""
    needles = evaluate_queries._where_leaf_needles(
        "SELECT sum(amount) AS payment_amount FROM dwd_trade_payment_di "
        "WHERE pt='20260925' AND is_new_user=1"
    )
    assert "pt = '20260925'" in needles, needles
    assert "is_new_user = 1" in needles, needles
    executed = (
        "SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
        "WHERE (pt = '20260925') AND (is_new_user = 1) LIMIT 10000"
    )
    assert all(evaluate_queries._sql_contains(executed, needle) for needle in needles)
    missing_partition = executed.replace("pt = '20260925'", "pt = '20260924'")
    assert not evaluate_queries._sql_contains(missing_partition, "pt = '20260925'")
    missing_filter = executed.replace("AND (is_new_user = 1)", "")
    assert not evaluate_queries._sql_contains(missing_filter, "is_new_user = 1")
    # 卡片声明的枚举过滤渲染成 IN 列表：值覆盖视为同一谓词兑现。
    assert evaluate_queries._sql_contains(
        "SELECT 1 WHERE order_type IN ('VIDEO_CALL', 'VOICE_CALL')",
        "order_type = 'VIDEO_CALL'",
    )
    # IN 列表逗号后有无空格都是同一个谓词。
    assert evaluate_queries._sql_contains(
        "SELECT 1 WHERE platform IN ('ios','android')",
        "platform IN ('ios', 'android')",
    )
