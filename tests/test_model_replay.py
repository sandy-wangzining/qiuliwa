"""首步解析的离线回放网：真实模型录制一次，CI 只回放。

覆盖历史静默错数高发区：指标选择（利润复合、pay_source）、时间解析、实体槽位。
录制见 `scripts/record_replay.py`；卡片或解析提示词改了会 ReplayMiss，按提示重录。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from src.kb import KnowledgeBase
from src.parse import understand
from tests.replay_llm import RecordedLLM, ReplayMiss

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "tests" / "cases" / "replay_manifest.json"
RESPONSES = ROOT / "tests" / "cases" / "model_responses.jsonl"

QUESTIONS = {
    "profit_week": "最近一周的每日净收入和投放花费都是多少，每天能盈利多少钱",
    "pay_source_ios": "2026年9月 pay_source 为 ios 的支付金额",
    "refund_three_sources": "ios，andriod和unified最近30天的退款金额数据给我列出来",
    "dau_yesterday": "昨天的日活是多少",
    "clink_payment": "2026年8月 clink 渠道的支付金额合计",
    "refund_zero_normal": "昨天一条退款记录都没有，正常吗？",
}


@pytest.fixture(scope="module")
def replay() -> RecordedLLM:
    return RecordedLLM(RESPONSES)


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def _parse(replay: RecordedLLM, manifest: dict, question: str):
    return understand(
        question,
        llm=replay,
        model=manifest["model"],
        kb=KnowledgeBase(),
        previous=None,
        today=date.fromisoformat(manifest["today"]),
    )


def test_利润复合问法在首步归一成daily_profit(replay, manifest):
    result = _parse(replay, manifest, QUESTIONS["profit_week"])
    assert result.request_type == "data"
    assert result.intent.metric == "daily_profit"
    assert result.intent.time.expr in ("近7天", "最近一周")
    assert result.intent.dimensions == ["天"]


def test_pay_source留在筛选里不被丢掉(replay, manifest):
    result = _parse(replay, manifest, QUESTIONS["pay_source_ios"])
    assert result.intent.metric == "payment_amount"
    assert any("pay_source" in item for item in result.intent.filters)


def test_退款三来源保留完整实体列表(replay, manifest):
    result = _parse(replay, manifest, QUESTIONS["refund_three_sources"])
    assert result.intent.metric == "refund_amount"
    assert result.intent.entity is not None
    assert set(result.intent.entity.value) == {"ios", "android", "unified"}


def test_昨天的日活解析成dau和昨天(replay, manifest):
    result = _parse(replay, manifest, QUESTIONS["dau_yesterday"])
    assert result.intent.metric == "dau"
    assert result.intent.time.expr == "昨天"


def test_支付渠道clink解析成实体(replay, manifest):
    result = _parse(replay, manifest, QUESTIONS["clink_payment"])
    assert result.intent.metric == "payment_amount"
    assert result.intent.entity is not None
    assert result.intent.entity.value == "clink"


def test_零退款问法解析成退款笔数(replay, manifest):
    result = _parse(replay, manifest, QUESTIONS["refund_zero_normal"])
    assert result.intent.metric == "refund_count"


def test_改了问题会ReplayMiss而不是让模型现编(replay, manifest):
    with pytest.raises(ReplayMiss):
        _parse(replay, manifest, QUESTIONS["dau_yesterday"] + "？")
