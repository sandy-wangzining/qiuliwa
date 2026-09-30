"""口语问法命中率探测：验证"别名清单喂给 LLM"到底值不值。

背景：指标定位本身是确定性匹配（不模糊匹配），所以用户的口语说法能不能命中卡片，
完全取决于步骤 [1] 的 LLM 有没有把话归一化到指标名上。而 LLM 只有知道别名才归一化得了。

这个脚本用同一组口语问法，对比"只给指标名"和"给出别名清单"两种情形。

判据有三档，**中间那档才是关键**：

    ✓ 命中且是对的
    ⚠ 命中了但是**错的卡片**——用户会拿到一个回答了别的问题的数，而界面上看不出异常
    ✗ 没命中（知识库里确实没有这个指标）

期望值是**按别名清单定的**：某个说法写在谁的 aliases 里，就期望命中谁。
「收入」在 payment_amount 的别名里、不在 net_revenue 里，所以期望是前者——
只判"命中了某张卡片"会把这种静默误路由算成通过。

用法：
    python tests/probe_retrieval.py
    python tests/probe_retrieval.py --bare   # 只给指标名，模拟改造前的行为
"""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 导入必须排在 `sys.path` 那两行之后——这个脚本要能在没装包的情况下直接跑起来，
# 所以它得先把仓库根塞进 path 才能 import src（E402 是这里唯一正确的写法）
from src.config import get_settings  # noqa: E402
from src.kb import KnowledgeBase, KnowledgeBaseError  # noqa: E402
from src.llm import build_llm  # noqa: E402
from src.parse import parse_intent  # noqa: E402

# (问法, 期望命中的指标)。期望值按别名清单定，不是拍脑袋。
PROBES = [
    ("昨天妹子们挣了多少", "call_revenue"),
    ("通话营收", "call_revenue"),
    ("昨天收入", "payment_amount"),
    ("多少钱进账", "payment_amount"),
    ("买量花了多少", "ug_spend"),
    ("广告花了多少钱", "ug_spend"),
    ("ROI 怎么样", "ug_roas"),
    ("充值情况", "payment_amount"),
    ("昨天付费用户数", "pay_uv"),
    ("通话订单数", "call_orders"),
]


class BareCards(list):
    """模拟改造前：LLM 只拿到指标名，看不到别名。"""

    def __init__(self, cards):
        super().__init__(type("C", (), {"metric": c.metric, "aliases": []})() for c in cards)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bare", action="store_true", help="只给指标名，不给别名")
    args = parser.parse_args()

    kb = KnowledgeBase()
    llm = build_llm()
    settings = get_settings()
    cards = BareCards(kb.cards) if args.bare else kb.cards
    model = settings.model_parse or settings.model_sql

    print(f"模式：{'只给指标名' if args.bare else '给出别名清单'}｜模型 {model}\n")
    hit = wrong = 0
    misroutes: list[str] = []
    misses: list[str] = []
    for probe, expected in PROBES:
        intent = parse_intent(probe, llm, model, cards)
        try:
            card = kb.match_metric(intent.metric)
        except KnowledgeBaseError:
            print(f"  ✗ {probe:16} -> 「{intent.metric}」 未录入知识库")
            misses.append(probe)
            continue
        if card.metric == expected:
            print(f"  ✓ {probe:16} -> {card.metric}")
            hit += 1
        else:
            print(f"  ⚠ {probe:16} -> {card.metric}（期望 {expected}）**误路由**")
            misroutes.append(f"{probe} → {card.metric}")
            wrong += 1

    print(f"\n命中 {hit}/{len(PROBES)}，误路由 {wrong}，未录入 {len(misses)}")
    if misroutes:
        print(f"误路由（最危险，用户看不出来）：{'、'.join(misroutes)}")
    if misses:
        print(f"未录入（内容缺口，不是检索缺口）：{'、'.join(misses)}")
    return 0 if not wrong else 1


if __name__ == "__main__":
    raise SystemExit(main())
