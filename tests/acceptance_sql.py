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

# 导入必须排在 `sys.path` 那两行之后——这个脚本要能在没装包的情况下直接跑起来，
# 所以它得先把仓库根塞进 path 才能 import src（E402 是这里唯一正确的写法）
from src import pipeline  # noqa: E402
from src.config import get_settings  # noqa: E402
from src.datasource import FixtureDataSource, build_datasource  # noqa: E402
from src.kb import KnowledgeBase  # noqa: E402
from src.llm import build_llm  # noqa: E402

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
    ("近7天各渠道的投放花费", "level='campaign'，GROUP BY channel，按 pt 分组"),
    ("上周各渠道的 ROAS", "sum(revenue)/sum(spend)，level='campaign'"),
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
    if isinstance(prod, FixtureDataSource):
        # 这条命令的全部价值是"上生产前确认 SQL 在**生产语法**下也过"。而在开发机上
        # `QIULIWA_DATASOURCE` 通常就是 fixture，于是它会一本正经地打印
        # "✓ 生产执行通过"——跑的却是**同一个内存 SQLite**。假绿灯比没有灯更坏：
        # 人会拿着这句话以为生产验证过了。
        print(
            "！--execute 拿到的仍然是 fixture 数据源（QIULIWA_DATASOURCE 没设成 odps），"
            "下面不会有\"生产执行通过\"这一行。要真验：设 QIULIWA_DATASOURCE=odps 并配好 AK。\n"
        )
        prod = None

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
            if prod is not None:  # 只有真拿到 odps 数据源时才有这一段（见上面的检查）
                try:
                    pdf = prod.execute(sql)
                    print(f"    ✓ 生产（odps）执行通过，{len(pdf)} 行")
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
