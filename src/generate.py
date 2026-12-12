"""[5] SQL 生成。

prompt 不是手写的，是从知识库"填"出来的。四个来源拼在一起：

    指标卡片（口径 + 计算表达式）  ← knowledge/metrics/*.yaml，人工维护
    字段清单（含中文注释）         ← knowledge/tables/schema_cache.json，脚本同步
    意图槽位（时间/维度/实体）     ← src/parse.py
    代码算出的分区值与过滤条件     ← src/partition.py / src/entity.py

直接推论：知识库的质量 = prompt 的质量 = SQL 的质量。
"""

from __future__ import annotations

import logging

from src.entity import filter_fragments
from src.llm import LLMClient, extract_sql
from src.models import Intent, MetricCard
from src.partition import GRAIN_LABELS, render_card_filters, render_reference_sql, time_grain_sql
from src.retrieve import RetrievalContext

logger = logging.getLogger(__name__)

SYSTEM = """你是数仓 SQL 专家，专门生成 MaxCompute SQL。你只输出 SQL，不解释。"""


def _render_filters(filters: list[str], partition_clause: str) -> str:
    """渲染占位符 + 排版。空的时候给"（无）"，别让 prompt 里空一块。"""
    rendered = render_card_filters(filters, partition_clause)
    if not rendered:
        return "  （无）"
    return "\n".join(f"  {item}" for item in rendered)


def _render_reference(card: MetricCard, partition_clause: str) -> str:
    """参考 SQL 段落。

    给一个已验证的例子，比用文字描述口径强得多——但必须说清楚"按用户的要求调整"，
    否则模型会把 GROUP BY、过滤条件原样照抄，用户要汇总却拿到一堆分组明细。
    """
    if not card.reference_sql:
        return ""
    sql = render_reference_sql(card.reference_sql, partition_clause)
    return (
        "【参考 SQL】这张卡片验证过的写法，分区条件已经换成本次要查的。"
        "照它的口径和表，但**按用户的实际要求调整**——要不要分组、分哪些维度、"
        "有没有实体过滤，都以用户的问题为准，不要原样照抄：\n"
        f"```sql\n{sql}\n```\n"
    )

# 【用户问题】放在**最后**：它前面的卡片信息、字段清单、硬性约束对同一张卡片是固定的，
# 放前面的话问题一变、后面 1k+ token 的前缀缓存全部失效（实测同卡片换问法命中率掉到 0）。
# 放末尾则同卡片的所有问题共享同一段前缀。
PROMPT = """根据下面的信息生成一条 MaxCompute SQL。

【指标口径】{definition}
【指标名称】{metric}
【目标表】{table}（{layer} 层，分区字段 {partition_key}，格式 yyyyMMdd）
【计算方式】{compute}
【口径说明】{compute_note}
【固定过滤条件】口径要求必须带上的过滤：
{required_filters}
【可用字段】
{columns}
【可用分组维度】{entity_columns}
{dimension_hint}{entity_hint}{reference_hint}
【硬性约束】
1. 必须带分区字面量过滤：{partition_clause}
   **以这一条为准，照抄它**——问题正文里写的日期可能和它不一样（分区回退了一天、
   或者问的是一段区间而这一次查的是其中的某一期）。不要拿问题里的日期覆盖它：
   写错区间会多扫分区（按扫描量计费），而且数字也不对
2. 只允许 SELECT，禁止 DDL / DML，禁止 SELECT *，**禁止 WITH / CTE**
   （需要中间结果就写成派生表：`FROM (SELECT … WHERE pt = '…') a JOIN …`。
   护栏会直接拒掉 WITH，白烧一轮重试）
3. 只能使用上面列出的表和字段；固定过滤条件必须完整保留。
   用户明确提出的额外筛选必须落实，不要自行添加卡片和用户都没声明的过滤条件。
   对聚合结果的筛选（如「各产品收入少于1美元」「收入非零」）应在聚合后用 HAVING，
   不得改成按明细金额过滤，否则会改变每个产品的收入
4. **只算【指标名称】这一个度量。** 用户问题里可能还提到别的指标，那些没有卡片、
   口径未知，一律不要写进 SQL。不要用已知字段自己拼一个比率、增长率或汇总顶上——
   宁可少给一个数，也不要给一个口径是你当场发明的数：它和别的数长得一模一样，
   用户分不出来
5. **没有出现【分组要求】时就不要写 GROUP BY**。用户要的是一个汇总数字，
   写成一行一个值。上面那份【可用分组维度】只是"可以拆哪些维度"的说明，
   不是让你默认全用上——顺手加 GROUP BY 会让用户拿到一堆他没要的分组明细
6. 结果集不超过 {row_limit} 行
7. 多条数据按时间正序或数值降序排列，便于直接看趋势
8. 度量列的输出别名必须是 `{metric}`（写成 `AS {metric}`）。不要自己起
   `total` / `amount` 之类的名字——下游按这个名字认指标列，换名字会被当成
   多算了一个口径，白跑一轮
{sql_style_hint}

【用户问题】{question}
只输出 SQL，用 ```sql 代码块包裹。"""


def build_prompt(
    question: str,
    ctx: RetrievalContext,
    intent: Intent,
    partition_clause: str,
    entity_filters: dict[str, str | list[str]],
    row_limit: int,
    error_feedback: str = "",
) -> str:
    card = ctx.card
    dimension_hint = ""
    wants: list[str] = []
    for grain in ctx.time_grains:
        # 时间粒度的表达式由代码算好，模型照抄——它自己发挥的话，很容易在 WHERE 里
        # 也套一层函数，把分区裁剪弄没（那就是全表扫描）
        expression, alias = time_grain_sql(
            grain, card.partition.key, hourly=card.partition.is_hourly
        )
        wants.append(
            f"{GRAIN_LABELS.get(grain, grain)}（SELECT 里写 `{expression} AS {alias}`，"
            f"并 `GROUP BY {expression}`）"
        )
    if ctx.dimensions:
        wants.append("、".join(ctx.dimensions))
    if wants:
        dimension_hint = f"【分组要求】必须按 {'；'.join(wants)} 分组（GROUP BY）\n"

    entity_hint = ""
    if entity_filters:
        # 片段必须和护栏核对的是**同一份**（`filter_fragments` 的唯一实现）。
        # 这里以前自己拼 `col = 'value'`，改了归一化规则（如 channel 按小写比较）
        # 就会变成"提示词让写等值、护栏要求 lower()"，模型照着写也被拦。
        conditions = " 且 ".join(filter_fragments(entity_filters))
        entity_hint = f"【实体过滤】用户指定了实体，必须带上：{conditions}\n"

    # 卡片自己的注意事项接着硬性约束往下编号。以前固定写成 "6."，和约束 6
    # （结果集行数上限）撞号，模型看到两条 6 会以为是同一条的重复。
    caveat_hint = "\n".join(f"{9 + index}. {item}" for index, item in enumerate(card.caveats))
    if caveat_hint:
        caveat_hint += "\n"

    prompt = PROMPT.format(
        question=question + (
            "\n【本轮额外筛选，必须完整落实】" + "；".join(intent.filters) if intent.filters else ""
        ),
        definition=card.definition,
        metric=card.metric,
        table=ctx.table,
        layer=card.layer,
        partition_key=card.partition.key,
        # 不传 card.partition.format：分区值恒为 8 位数字（`format_partition` 只认这一种，
        # `PartitionSpec` 的校验器也把别的取值挡在卡片加载阶段了）。原样写进 prompt 会让
        # 模型以为分区字面量该带横线，而护栏只认 '\d{8}'——白烧一次重试
        compute=card.compute.expression,
        compute_note=card.compute.note,
        # 过滤条件里的 {date} 这类占位符要换成真实日期再进 prompt——
        # 换出来的字符串和护栏核对的是同一个，不存在"prompt 里是渲染过的、
        # 护栏查的是带占位符的原文"这种错位
        required_filters=_render_filters(card.required_filters, partition_clause),
        columns=ctx.columns_text,
        entity_columns=card.render_entity_columns() or "  （这张表没有声明可拆维度）",
        dimension_hint=dimension_hint,
        entity_hint=entity_hint,
        reference_hint=_render_reference(card, partition_clause),
        partition_clause=partition_clause,
        row_limit=row_limit,
        sql_style_hint=caveat_hint,
    )

    if error_feedback:
        prompt += (
            f"\n\n【上一次尝试失败，请针对性修正】\n{error_feedback}\n"
            f"请重新输出完整 SQL，不要只输出修改片段。"
        )
    return prompt


def generate_sql(
    question: str,
    ctx: RetrievalContext,
    intent: Intent,
    partition_clause: str,
    entity_filters: dict[str, str | list[str]],
    row_limit: int,
    llm: LLMClient,
    model: str,
    error_feedback: str = "",
) -> str:
    prompt = build_prompt(
        question, ctx, intent, partition_clause, entity_filters, row_limit, error_feedback
    )
    raw = llm.complete(SYSTEM, prompt, model=model, max_tokens=3000)
    sql = extract_sql(raw)
    logger.info("SQL 生成完成 rounds_feedback=%s sql_len=%d", bool(error_feedback), len(sql))
    return sql
