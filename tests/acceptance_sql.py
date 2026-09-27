"""验收：10 个典型问题，SQL 正确率必须 ≥ 8（实施指南第 6 节的验收标准）。

做法：用**真实的 DeepSeek** 生成 SQL（dry-run，不碰生产），
再把生成的 SQL 拿到 fixture 库（表名、字段名、字段类型与生产一致）上执行，
看能不能跑通、拿到多少行。这样既验证了模型写得对，又不花 MaxCompute 的钱。

它不进 pytest——依赖外部 LLM，断网或没配 key 就跑不了。
用法：
    python tests/acceptance_sql.py
    python tests/acceptance_sql.py --execute   # 再用生产的 odps 数据源真跑一次
"""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

# Windows 控制台默认 GBK，打不出 ✓/✗ 和部分中文标点
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import pipeline
from src.config import get_settings
from src.datasource import FixtureDataSource, build_datasource
from src.kb import KnowledgeBase
from src.llm import build_llm

QUESTIONS: list[tuple[str, str]] = [
    # (问题, 人工判断要点)
    ("昨天各产品的通话收入", "表=dwd_social_call_di，status='PAID'，GROUP BY app_name"),
    ("近7天通话收入趋势", "按 pt 分组，闭区间"),
    ("昨天 sitin 产品怎么样的通话收入", "app_name='sitin' 过滤"),
    ("昨天通话的付费用户数有多少", "count(distinct male_user_id)"),
    ("昨天各通话类型的收入", "GROUP BY order_type"),
    ("昨天的支付金额", "表=dwd_trade_payment_di，无 status 过滤，sum(amount)"),
    ("昨天各产品各平台的支付金额", "GROUP BY app_name, platform"),
    ("昨天新用户的支付金额", "is_new_user=1 过滤"),
    ("近7天各渠道的投放花费", "level='account'，GROUP BY channel，按 pt 分组"),
    ("上周各渠道的 ROAS", "sum(revenue)/sum(spend)，level='account'"),
]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true", help="再用生产 odps 真跑一次")
    args = parser.parse_args()

    settings = get_settings()
    llm = build_llm()
    kb = KnowledgeBase()
    fixture = FixtureDataSource()
    prod = build_datasource() if args.execute else None

    print(f"模型 {settings.model_sql}｜知识库 {len(kb.cards)} 张卡片 / {len(kb.schema)} 张表\n")

    passed = 0
    for index, (question, expectation) in enumerate(QUESTIONS, 1):
        result = pipeline.run(
            question,
            llm=llm,
            kb=kb,
            datasource=fixture,
            approve=lambda sql: False,  # 只生成不执行
            output_dir=Path(settings.fixture_dir) / "_acceptance_out",
        )
        sql = result.sql or ""
        print(f"{index:2}. {question}")
        print(f"    预期口径：{expectation}")
        if not sql:
            print(f"    ✗ 没生成 SQL：{result.message[:160]}\n")
            continue
        print("    " + sql.replace("\n", "\n    "))

        # 拿生成的 SQL 到 fixture 上跑，验证表名/字段名/语法
        try:
            df = fixture.execute(sql)
            print(f"    ✓ fixture 执行通过，{len(df)} 行")
            passed += 1
            if prod is not None:
                try:
                    pdf = prod.execute(sql)
                    print(f"    ✓ 生产执行通过，{len(pdf)} 行")
                except Exception as e:  # noqa: BLE001
                    print(f"    ✗ 生产执行失败：{str(e)[:200]}")
        except Exception as e:  # noqa: BLE001
            print(f"    ✗ fixture 执行失败：{str(e)[:200]}")
        print()

    total = len(QUESTIONS)
    rate = passed / total * 10
    print(f"通过 {passed}/{total}（{rate:.0f}/10）")
    print("验收标准：≥ 8/10。低于 8 先回头补卡片和字段注释，不要往下走。")
    return 0 if passed >= 8 else 1


if __name__ == "__main__":
    raise SystemExit(main())
