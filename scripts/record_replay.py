"""用真实模型录制首步解析输出，供 CI 离线回放。

只录 `parse.understand`（自然语言 → 请求类型/指标/时间/实体/筛选）这一层；
CI 回放不联网、不需要密钥。卡片或解析提示词改了以后回放会 miss，按提示重录。

用法：
    .venv/Scripts/python.exe scripts/record_replay.py
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import get_settings  # noqa: E402
from src.kb import KnowledgeBase  # noqa: E402
from src.llm import build_llm  # noqa: E402
from src.parse import understand  # noqa: E402
from tests.replay_llm import RecordingLLM  # noqa: E402

TODAY = date(2026, 12, 13)
OUT = ROOT / "tests" / "cases" / "model_responses.jsonl"
MANIFEST = ROOT / "tests" / "cases" / "replay_manifest.json"

CASES = [
    ("profit_week", "最近一周的每日净收入和投放花费都是多少，每天能盈利多少钱"),
    ("pay_source_ios", "2026年9月 pay_source 为 ios 的支付金额"),
    ("refund_three_sources", "ios，andriod和unified最近30天的退款金额数据给我列出来"),
    ("dau_yesterday", "昨天的日活是多少"),
    ("clink_payment", "2026年8月 clink 渠道的支付金额合计"),
    ("refund_zero_normal", "昨天一条退款记录都没有，正常吗？"),
]


def main() -> int:
    settings = get_settings()
    model = settings.model_parse or settings.model_sql
    if not model:
        print("没有配置 QIULIWA_MODEL_PARSE / MODEL_SQL", file=sys.stderr)
        return 1
    real = build_llm()
    try:
        real.complete(
            "你是连通性探针，只回复 OK。", "只回复 OK",
            model=model, max_tokens=4,
        )
    except Exception as error:  # noqa: BLE001 — 录制前必须先确认真实模型可用
        print(f"preflight 失败，未写任何录制：{error}", file=sys.stderr)
        return 1

    kb = KnowledgeBase()
    records: list[dict[str, str]] = []
    done: list[str] = []
    for case_id, question in CASES:
        recorder = RecordingLLM(real)
        try:
            understand(
                question, llm=recorder, model=model, kb=kb,
                previous=None, today=TODAY,
            )
        except Exception as error:  # noqa: BLE001 — 解析澄清/模型输出不合法都如实记录
            print(f"{case_id}: parse 未成功（仍保留 raw 录制）：{error}")
        for item in recorder.records:
            item["case"] = case_id
            item["turn"] = "0"
            records.append(item)
        done.append(case_id)
        print(f"{case_id}: 记录 {len(recorder.records)} 次模型调用")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    records.sort(key=lambda item: (item["case"], item["model"], item["system_sha256"], item["user_sha256"]))
    OUT.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
        encoding="utf-8",
    )
    MANIFEST.write_text(
        json.dumps(
            {
                "schema": 1,
                "recorded_at": TODAY.isoformat(),
                "model": model,
                "today": TODAY.isoformat(),
                "cases": done,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    print(f"写入 {len(records)} 条录制：{OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
