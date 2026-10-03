"""生成样例数据，供 fixture 模式下离线跑通全链路。

不是"假数据"，是**形状正确的小数据**：表名、字段名、类型、枚举取值、分区字段名（pt）
都对齐 sitindw 的真实表结构，这样生成的 SQL 能在 SQLite 上真跑，护栏和图表也验证得了。

产品名取自 dim_pub_app_df 的真实取值，不是编的。

用法：
    python tests/fixtures/make_fixtures.py
    python tests/fixtures/make_fixtures.py --end 2026-09-25 --days 14
"""

from __future__ import annotations

import argparse
import json
import random
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

HERE = Path(__file__).resolve().parent

# 取自 dim_pub_app_df，取真值避免样例与线上脱节
APPS = ["sitin", "haven", "gracechat", "wave", "lovia", "dora", "romi", "elara", "yula"]
APP_WEIGHTS = [18, 18, 14, 12, 10, 9, 8, 6, 5]
ORDER_TYPES = ["VIDEO_CALL", "MOCK_VIDEO"]
STATUSES = ["PAID", "MISS_CALL", "INIT"]
STATUS_WEIGHTS = [55, 30, 15]
REASON_MAP = {
    "PAID": "NORMAL",
    "MISS_CALL": "FEMALE_NO_RESPONSE",
    "INIT": "",
}

CHANNELS = ["Facebook", "Google", "TikTok"]
GATEWAY_CHANNELS = ["waffo", "onerway", "payer_max", "clink"]


def _call_rows(day: date, rng: random.Random, count: int) -> list[dict]:
    rows = []
    for i in range(count):
        status = rng.choices(STATUSES, weights=STATUS_WEIGHTS, k=1)[0]
        order_type = rng.choices(ORDER_TYPES, weights=[75, 25], k=1)[0]
        duration = rng.randint(30, 1800) if status == "PAID" else rng.randint(0, 20)
        free = rng.choice([0, 0, 0, 30, 60])
        price = round(rng.choice([0.99, 1.99, 2.99, 4.99]), 2)
        billable_minutes = max(0, duration - free) / 60
        amount = round(price * billable_minutes, 4) if status == "PAID" else 0.0
        rows.append(
            {
                "id": day.strftime("%Y%m%d") + f"{i:06d}",
                "male_user_id": 100000 + rng.randint(1, 4000),
                "female_user_id": 900000 + rng.randint(1, 600),
                "create_user_id": 100000 + rng.randint(1, 4000),
                "app_name": rng.choices(APPS, weights=APP_WEIGHTS, k=1)[0],
                "order_type": order_type,
                "status": status,
                "reason_type": REASON_MAP[status],
                "call_duration": duration,
                "free_call_duration": free,
                "amount": amount,
                "price": price,
                "call_order_rank": rng.choices([0, 1, 2, 3, 4, 5], weights=[30, 5, 10, 15, 20, 20], k=1)[0],
                "created_at": f"{day:%Y-%m-%d} "
                f"{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:00",
                "updated_at": f"{day:%Y-%m-%d} "
                f"{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:00",
                "pt": day.strftime("%Y%m%d"),
            }
        )
    return rows


def _payment_rows(day: date, rng: random.Random, count: int) -> list[dict]:
    rows = []
    for i in range(count):
        product_type = rng.choices(["coin", "subscription"], weights=[65, 35], k=1)[0]
        pay_source = rng.choices(["ios", "android", "unified"], weights=[35, 40, 25], k=1)[0]
        if pay_source == "ios":
            platform, channel, pay_method, currency = "ios", "apple pay", "", ""
        elif pay_source == "android":
            platform, channel, pay_method, currency = "android", "google pay", "", ""
        else:
            platform, channel = "unknown", rng.choice(GATEWAY_CHANNELS)
            pay_method, currency = rng.choice(["APPLE_PAY", "GOOGLE_PAY", "CREDIT_CARD"]), "USD"
        if product_type == "subscription":
            amount = round(rng.choice([4.99, 9.99, 19.99, 49.99, 99.99]), 4)
        else:
            amount = round(rng.choice([0.99, 4.99, 9.99, 19.99, 49.99]), 4)
        rows.append(
            {
                "record_id": day.strftime("%Y%m%d") + f"{i:06d}",
                "order_id": "TX" + day.strftime("%y%m%d") + f"{rng.randint(10**7, 10**8 - 1)}",
                "user_id": 100000 + rng.randint(1, 4000),
                "app_name": rng.choices(APPS, weights=APP_WEIGHTS, k=1)[0],
                "platform": platform,
                "product_id": f"{product_type}_{rng.randint(1, 20)}",
                "product_type": product_type,
                "pay_source": pay_source,
                "channel": channel,
                "pay_method": pay_method,
                "currency": currency,
                "amount": amount,
                "is_new_user": 1 if rng.random() < 0.22 else 0,
                "pay_time": f"{day:%Y-%m-%d} "
                f"{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:00",
                "pt": day.strftime("%Y%m%d"),
            }
        )
    return rows


def _refund_rows(day: date, rng: random.Random, payments: list[dict]) -> list[dict]:
    """从当天的支付单里抽一小部分作为退款。

    退款行**引用真实的 order_id**，不是为了好看——「某天支付的钱最终被退了多少」
    那个口径要靠 order_id 关联原订单才对得上。样例里如果 order_id 是随手编的，
    那条路径就没法验证，等真上生产才发现对不上。

    大约 4% 的订单当天退款，退掉原金额的 30%~100%。
    """
    rows = []
    for index, payment in enumerate(payments):
        if rng.random() >= 0.04:
            continue
        rows.append(
            {
                "record_id": "RF" + day.strftime("%Y%m%d") + f"{index:06d}",
                "order_id": payment["order_id"],
                "user_id": payment["user_id"],
                "app_name": payment["app_name"],
                "platform": payment["platform"],
                "product_id": payment["product_id"],
                "product_type": payment["product_type"],
                "pay_source": payment["pay_source"],
                "channel": payment["channel"],
                "pay_method": payment["pay_method"],
                "currency": payment["currency"],
                "amount": round(payment["amount"] * rng.uniform(0.3, 1.0), 4),
                "is_new_user": payment["is_new_user"],
                "refund_time": f"{day:%Y-%m-%d} "
                f"{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:00",
                "pt": day.strftime("%Y%m%d"),
            }
        )
    return rows


def _ug_rows(day: date, rng: random.Random) -> list[dict]:
    """三渠道广告各层明细。

    刻意让 account / campaign / adset 三层同时存在且数值可加总——
    这样"跨层求和会重复计算"这个坑在测试里能被真实触发。
    """
    rows: list[dict] = []
    for channel in CHANNELS:
        campaigns = []
        for c in range(2):
            adsets = []
            for a in range(2):
                spend = round(rng.uniform(80, 500), 2)
                adsets.append(spend)
                rows.append(_ug_row(day, rng, channel, "adset", f"{channel}-A{a}-{c}", spend))
            campaigns.append(adsets)
        for c, adsets in enumerate(campaigns):
            rows.append(_ug_row(day, rng, channel, "campaign", f"{channel}-C{c}", sum(adsets)))
        rows.append(
            _ug_row(day, rng, channel, "account", f"{channel}-acct", sum(sum(c) for c in campaigns))
        )
    return rows


def _ug_row(day: date, rng: random.Random, channel: str, level: str, name: str, spend: float) -> dict:
    impressions = int(spend * rng.uniform(180, 320))
    clicks = int(impressions * rng.uniform(0.008, 0.025))
    installs = int(clicks * rng.uniform(0.15, 0.4))
    revenue = round(spend * rng.uniform(0.4, 2.2), 2)
    purchase_cnt = int(installs * rng.uniform(0.05, 0.2))
    return {
        "channel": channel,
        "level": level,
        "level_id": f"{channel.lower()}_{name}",
        "level_name": name,
        "currency": "USD",
        "status": "1",
        "status_name": "ACTIVE",
        "spend": round(spend, 2),
        "impressions": impressions,
        "clicks": clicks,
        "ctr": round(clicks / impressions * 100, 4) if impressions else 0.0,
        "cpc": round(spend / clicks, 4) if clicks else 0.0,
        "cpm": round(spend / impressions * 1000, 4) if impressions else 0.0,
        "installs": installs,
        "conversions": float(installs),
        "purchase_cnt": purchase_cnt,
        "purchase_value": round(purchase_cnt * rng.uniform(4, 30), 2),
        "revenue": revenue,
        "roas": round(revenue / spend, 4) if spend else 0.0,
        "new_revenue": round(revenue * rng.uniform(0.5, 0.9), 2),
        "pt": day.strftime("%Y%m%d"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--end", default="", help="最后一天，默认昨天（美东）")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--seed", type=int, default=20260926)
    args = parser.parse_args()

    today = datetime.now(ZoneInfo("America/New_York")).date()
    end = date.fromisoformat(args.end) if args.end else today - timedelta(days=1)
    rng = random.Random(args.seed)

    calls, payments, refunds, ug_stats = [], [], [], []
    days: list[str] = []
    # 退款用独立的随机序列：并进主序列会让后面所有表的数据整体错位，
    # 已有的样例 CSV 和盯着它们的断言就全变了——加一张表不该动其他表的数据
    refund_rng = random.Random(args.seed + 7)
    for offset in range(args.days - 1, -1, -1):
        day = end - timedelta(days=offset)
        days.append(day.strftime("%Y%m%d"))
        calls.extend(_call_rows(day, rng, count=rng.randint(180, 240)))
        day_payments = _payment_rows(day, rng, count=rng.randint(110, 150))
        payments.extend(day_payments)
        refunds.extend(_refund_rows(day, refund_rng, day_payments))
        ug_stats.extend(_ug_rows(day, rng))

    for name, rows in (
        ("dwd_social_call_di", calls),
        ("dwd_trade_payment_di", payments),
        ("dwd_trade_refund_di", refunds),
        ("dws_ug_level_stat_di", ug_stats),
    ):
        pd.DataFrame(rows).to_csv(HERE / f"{name}.csv", index=False, encoding="utf-8")
        print(f"{name:26} {len(rows):>6} 行")

    tables = (
        "dwd_social_call_di",
        "dwd_trade_payment_di",
        "dwd_trade_refund_di",
        "dws_ug_level_stat_di",
    )
    (HERE / "partitions.json").write_text(
        json.dumps(dict.fromkeys(tables, days), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"日期范围 {days[0]} ~ {days[-1]}（分区字段 pt）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
