"""从散文和参考 SQL 起草卡片的 yaml 字段。

    python -m src.card_draft knowledge/metrics/sitin.md          # 看看哪几节缺字段块
    python -m src.card_draft knowledge/metrics/sitin.md --write  # 起草并写回文件

## 工作流

在文件里新开一节，写 `#### 口径` 和 `#### 参考 SQL`，然后跑这个工具：

    ### pay_rate 付费率

    #### 口径
    当日付费用户数 / 当日支付笔数。

    #### 参考 SQL
    ```sql
    select count(distinct user_id) / count(1) as pay_rate
    from sitindw.dwd_trade_payment_di
    where {partition}
    ```

工具据此起草 yaml 块，**你核对后再落盘**。

## 为什么是"起草"不是"自动生成"

口径对不对只有你知道——工具不知道「付费率」的分母该是 DAU 还是支付笔数。
全自动管道（写完 md 直接生效）会退回到"模型从散文里抽字段"，
抽错了不报错、只是数字不对，正是这套东西一直在防的。

工具真正省事的地方在于：**参考 SQL 里已经把答案写明白了**——查哪张表、
怎么聚合、过滤什么、按什么分组。把这些翻译成结构化字段是确定性的活，
外加让模型补别名和维度说明。剩下的判断留给人。

起草结果会先过一遍 MetricCard 校验和关联规则校验，不合法当场报出来，
不会把一张坏卡片写进知识库。
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from pathlib import Path

import yaml

from src.cardfile import extract_yaml_block, split_metrics, split_subsections
from src.config import KB_DIR
from src.kb import KnowledgeBase
from src.llm import LLMClient, build_llm, extract_sql
from src.models import MetricCard

logger = logging.getLogger(__name__)

SYSTEM = """你是数据知识库的维护助手，负责把分析师写好的指标说明整理成结构化字段。
你只输出 YAML，不解释、不加代码块。"""

PROMPT = """下面是一个指标的说明和它的参考 SQL。请据此填出卡片的结构化字段。

【指标节标题】{title}

【说明正文】
{prose}

【参考 SQL】
```sql
{sql}
```

【涉及的表的字段清单】
{columns}

【示例卡片的结构化字段】
{example}

【要求】
- 只输出 YAML，字段和上面示例一致，**不要输出正文部分**（口径、坑那些由人写）
- `metric` 用标题里的英文标识（{metric}）
- `source_table` / `components` + `join` 从 SQL 的 FROM / JOIN 读出来。
  两张表以上必须用 components + join，不要写 source_table
- `compute.expression` 从 SQL 的 SELECT 读出来，**保留原样**，不要改写法
- `required_filters` 是 WHERE 里除分区之外的过滤条件（SQL 片段 + 括号里一句人话说明）。
  分区不要放进来。需要按取数日期过滤时用 {{date}} 占位符
- `entity_columns` 从 SQL 的 GROUP BY 读出来，desc 参考字段清单里的中文注释
- `aliases` 尽量多想几种用户的说法，这是最影响可用性的一栏
- 字段清单里没有的字段不要写
- `caveats` 不要写（正文里有），`reference_sql` 不要写（会自动带上）"""

_EXAMPLE = """metric: my_metric
aliases: [中文说法, 别称]
domain: sitin
definition: 一句话口径
source_table: sitindw.dwd_xxx_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(amount) AS my_metric"}
entity_columns:
- {name: app_name, desc: 产品名称}
required_filters:
- "status = 'PAID'（只有已支付才算）"
refresh: 每日产出 T-1
owner: 待口径 owner 确认"""


def _metric_name_from_title(title: str) -> str:
    """标题一般写成「metric_name 中文名」，取第一个词。"""
    head = title.split()[0] if title.split() else ""
    return head if re.fullmatch(r"[a-z][a-z0-9_]*", head) else ""


def _tables_in(sql: str) -> list[str]:
    from src.guard import extract_tables

    return extract_tables(sql)


def draft_block(title: str, content: str, kb: KnowledgeBase, llm: LLMClient, model: str) -> dict:
    """给一个还没写字段块的指标节起草字段。"""
    # 先确认它确实缺字段块——已经有了就不用起草
    try:
        extract_yaml_block(content, name="草稿", title=title)
    except ValueError:
        pass  # 缺字段块，正是要起草的对象
    else:
        raise ValueError(f"「{title}」已经有 yaml 块了，不用起草")

    sql = extract_sql(content)
    if not sql:
        raise ValueError(f"「{title}」里没有 SQL 代码块——参考 SQL 是起草的依据，先写上")

    tables = _tables_in(sql)
    blocks = []
    for table in tables:
        try:
            blocks.append(f"-- {table}\n{kb.table(table).render_columns()}")
        except Exception:  # noqa: BLE001 — 表不在缓存里就先不列字段，交给校验去报
            blocks.append(f"-- {table}（不在 schema 缓存里，先跑 sync_schema）")

    prose = "\n".join(
        sub_content for sub_title, sub_content in split_subsections(content)
        if not any(k in sub_title for k in ("SQL", "sql", "参考"))
    )

    raw = llm.complete(
        SYSTEM,
        PROMPT.format(
            title=title,
            prose=prose.strip() or "（没有写说明）",
            sql=sql,
            columns="\n".join(blocks),
            example=_EXAMPLE,
            metric=_metric_name_from_title(title) or "（从标题读不出来，自己起一个）",
        ),
        model=model,
        max_tokens=2000,
    )
    data = yaml.safe_load(_strip_fence(raw))
    if not isinstance(data, dict):
        raise TypeError(f"模型没吐出合法的 YAML：{raw[:200]}")
    return data


def _strip_fence(text: str) -> str:
    lines = text.strip().splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines)


def verify(data: dict, kb: KnowledgeBase, sql: str) -> list[str]:
    """起草结果先自检一遍——**不合法的不许写进知识库**。

    这里复用运行时那套校验（卡片模型 + 多表关联规则），所以工具认可的结果，
    取数时也一定加载得起来。
    """
    problems: list[str] = []
    data["reference_sql"] = sql
    try:
        card = MetricCard.model_validate(data)
    except Exception as e:  # noqa: BLE001
        return [f"卡片字段不合法：{e}"]

    from src import multitable

    problems.extend(multitable.validate_card(card, kb))

    for table in card.tables:
        if table.split(".")[-1] not in kb.schema:
            problems.append(f"表 {table} 不在 schema 缓存里，先跑 sync_schema")
    for column in card.entity_columns:
        for table in card.tables:
            if table.split(".")[-1] in kb.schema:
                names = {c.name.lower() for c in kb.table(table).columns}
                if column.name.lower() not in names:
                    problems.append(f"维度 {column.name} 在 {table.split('.')[-1]} 里不存在")
    return problems


def render_block(title: str, data: dict) -> str:
    """把起草结果拼成一个可以直接贴进文件的指标节。"""

    class Dumper(yaml.SafeDumper):
        pass

    Dumper.add_representer(
        str,
        lambda d, s: d.represent_scalar("tag:yaml.org,2002:str", s, style="|" if "\n" in s else None),
    )
    body = yaml.dump(
        data, Dumper=Dumper, allow_unicode=True, sort_keys=False,
        default_flow_style=None, width=100,
    ).rstrip()
    return f"### {title}\n\n```yaml\n{body}\n```"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从参考 SQL 起草卡片的 yaml 字段")
    parser.add_argument("path", nargs="?", default="", help="指标文件路径，不传则扫描整个 metrics 目录")
    parser.add_argument("--write", action="store_true", help="起草后直接写回文件（默认只打印）")
    parser.add_argument("--model", default="", help="用的模型，默认取配置里的 model_sql")
    args = parser.parse_args(argv)

    from src.config import get_settings

    # Windows 控制台默认 GBK，打不出 ✓ / ⚠ 这类符号，整个命令会崩在最后一步——
    # 草稿都算出来了却打印失败，比算不出来还气人
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    settings = get_settings()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    kb = KnowledgeBase()
    try:
        llm = build_llm()
    except Exception as e:  # noqa: BLE001 — 配置缺失时给一句人话，别甩 provider 的栈
        print(f"跑不起来：{e}", file=sys.stderr)
        return 1
    model = args.model or settings.model_sql

    paths = [Path(args.path)] if args.path else sorted(
        p for p in (KB_DIR / "metrics").glob("*.md") if not p.name.startswith("_")
    )

    drafted = 0
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for title, content in split_metrics(text):
            if not content.strip():
                continue
            try:
                data = draft_block(title, content, kb, llm, model)
            except ValueError as e:
                logger.debug("%s 跳过：%s", title, e)
                continue
            except Exception as e:  # noqa: BLE001 — provider 不通就没法继续起草
                print(f"\n「{title}」起草失败：{e}", file=sys.stderr)
                return 1

            sql = extract_sql(content)
            problems = verify(data, kb, sql)
            block = render_block(title, data)
            print(f"\n{'=' * 70}\n{path.name} :: {title}\n{'=' * 70}\n{block}\n")
            if problems:
                print("⚠ 有问题，先解决再落盘：")
                for problem in problems:
                    print(f"  · {problem}")
                continue

            print("✓ 校验通过。核对无误后，把上面的 ```yaml 块贴进指标节里。")
            drafted += 1
            if args.write:
                # 走到这里的节一定是"没有字段块"的（有的会在 draft_block 里抛错跳过），
                # 所以 content 整个就是散文。字段块拼到它前面即可
                new_content = block.split("\n", 2)[2] + "\n\n" + content.strip() + "\n"
                text = text.replace(content, new_content, 1)
                path.write_text(text, encoding="utf-8")

    if not drafted and not args.write:
        print("\n没有需要起草的节（有 yaml 块的会跳过）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
