"""CI 验证已标注条件的真实执行结果；自然语言理解由 evaluate_queries 的真实模型回放验收。"""

import json
import os
import sys
from datetime import date
from types import SimpleNamespace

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
