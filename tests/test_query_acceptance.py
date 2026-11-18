"""CI 验证已标注条件的真实执行结果；自然语言理解由 evaluate_queries 的真实模型回放验收。"""

from datetime import date

import pytest

from scripts.evaluate_queries import compare_result, load_cases
from src import pipeline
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
