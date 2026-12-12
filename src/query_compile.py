"""将各模式的受限查询参数编译为 SQL。"""

from __future__ import annotations

import json
import math
import re

from pydantic import ValidationError

from src.entity import filter_fragments
from src.guard import required_filter_fragments
from src.llm import complete_json
from src.models import ColumnSchema, MetricCard, QueryFilter, QueryPlan, TableSchema
from src.partition import render_card_filters, time_grain_sql
from src.sql_expression import bare_measure, parse_expression

# 度量列上的比较条件很可能是针对聚合结果的（HAVING），误放成行级筛选会悄悄缩小
# SUM 的范围。原话明确说「单笔 / 每笔 / 明细」时才当成真正的明细筛选。
_ROW_LEVEL_HINT = re.compile(r"单笔|每笔|逐笔|明细|每一条|每条")
_MEASURE_COMPARISON_OPS = frozenset({"=", ">", ">=", "<", "<=", "!="})


def _literal(value) -> str:
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)) and math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    raise ValueError("筛选值必须是有限数值、布尔值或字符串")


#: 数值列。布尔字面量落到这些列上要写成 1 / 0。
_NUMERIC_TYPES = frozenset(
    {"INT", "BIGINT", "SMALLINT", "TINYINT", "DOUBLE", "FLOAT", "DECIMAL", "NUMERIC"}
)


def _value_literal(value, column_type: str) -> str:
    """MaxCompute 不会隐式转换布尔和数值；数值字段用 1/0。"""
    if isinstance(value, bool):
        ctype = column_type.split("(")[0].strip().upper()
        if ctype in _NUMERIC_TYPES:
            return "1" if value else "0"
    return _literal(value)


def _value_keys(value) -> set[str]:
    """取值归一用的候选集合：大小写、布尔/0-1、数字补零都能对上。"""
    keys = {str(value).lower()}
    if isinstance(value, bool):
        keys.add(str(int(value)))
        return keys
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return keys
    if number.is_integer():
        keys.add(str(int(number)))
        keys.add(f"{int(number):02d}")
    return keys


def _match_domain_value(column: str, value, domain: list) -> object:
    """把模型写的取值归一成维度声明里的写法；不在枚举里就拒绝。"""
    candidates = _value_keys(value)
    for item in domain:
        if candidates & _value_keys(item):
            return item
    allowed = "、".join(str(item) for item in domain)
    raise ValueError(f"字段「{column}」只允许 {allowed}，收到 {value!r}")


def filter_columns(card: MetricCard, table: TableSchema) -> dict[str, ColumnSchema]:
    """页面和编译器使用同一组筛选字段，表达式优先于同名物理字段。"""
    columns = {column.name: column for column in table.columns}
    for column in card.entity_columns:
        physical = columns.get(column.name)
        if column.expression:
            columns[column.name] = ColumnSchema(name=column.name, type=column.type, comment=column.desc)
        elif physical is not None and column.desc:
            columns[column.name] = physical.model_copy(update={"comment": column.desc})
    blocked = {card.partition.key, *card.blocked_filters}
    return {name: column for name, column in columns.items() if name not in blocked}


def _enforce_platform(plan: QueryPlan, column: str, values: list[str]) -> None:
    """把原话里「只看 iOS」这类**明确的平台条件**写进受限参数。

    只处理等值 / IN：模型自己写了平台条件时，集合不一致就替换成用户明确要求的集合
    （用户说「只看 iOS」时不能返回 iOS+unknown）；完全不相交则说明模型理解成了
    另一个平台，属于矛盾，直接拒绝，不执行 SQL。
    """
    required = {str(value).strip().lower() for value in values if str(value).strip()}
    if not required:
        return
    equality = [
        predicate for predicate in plan.filters
        if predicate.column == column and predicate.op in ("=", "in")
    ]
    existing: set[str] = set()
    for predicate in equality:
        raw = predicate.value if isinstance(predicate.value, list) else [predicate.value]
        existing |= {str(value).strip().lower() for value in raw if value is not None}
    if existing and not (existing & required):
        raise ValueError(
            f"原话明确要求只看平台「{'、'.join(values)}」，但查询参数里的平台条件是"
            f"「{'、'.join(sorted(existing))}」，两者矛盾；请修正平台条件后再执行"
        )
    # 去掉模型的平台等值条件，统一换成用户原话要求的精确集合
    plan.filters = [
        predicate for predicate in plan.filters
        if not (predicate.column == column and predicate.op in ("=", "in"))
    ]
    for predicate in plan.filters:
        if predicate.column != column or predicate.op not in ("!=", "not in"):
            continue
        raw = predicate.value if isinstance(predicate.value, list) else [predicate.value]
        excluded = {str(value).strip().lower() for value in raw if value is not None}
        if required & excluded:
            raise ValueError(
                f"原话明确要求只看平台「{'、'.join(values)}」，但查询参数里又排除了其中"
                f"的取值；两者矛盾，请修正后再执行"
            )
    plan.filters.append(
        QueryFilter(
            column=column,
            op="in" if len(values) > 1 else "=",
            value=list(values) if len(values) > 1 else values[0],
        )
    )


def _enforce_amount_threshold(
    plan: QueryPlan, column: str, thresholds: list[tuple[str, float]]
) -> None:
    """把原话里「金额大于 N」「金额在 3 到 10 之间」这类**明确的单笔金额阈值**
    逐条写进受限参数。

    原话明确给出的整组金额谓词**覆盖同一筛选槽**：模型在该列上自填的**任何
    方向**的比较条件都不再可信——「大于 1」时模型多填的「小于 2」会被 AND
    进去，把本应命中的 1 笔静默滤成 0 笔。所以原话有阈值组时，该列的比较
    谓词以原话数值为准整体替换；用户明确说了「且」时区间两侧都在阈值组里，
    一并保留（区间上界由另一条阈值自己替换模型错填的上界），「且等于 N」的
    等值同样由阈值组解析带进来（阈值组外不另设等值豁免，模型自填的等值
    照旧被整组替换）。
    """
    plan.filters = [
        predicate for predicate in plan.filters
        if not (predicate.column == column and predicate.op in _MEASURE_COMPARISON_OPS)
    ]
    for op, value in thresholds:
        plan.filters.append(QueryFilter(column=column, op=op, value=value))


def compile_sql(
    question, ctx, intent, partition_clause, entity_filters, row_limit, llm, model, error_feedback="",
    *, table: TableSchema, previous_plan: QueryPlan | None = None,
    required_platform: tuple[str, list[str]] | None = None,
    required_amount_filter: list[tuple[str, str, float]] | None = None,
    required_rank: int | None = None,
    required_rank_descending: bool | None = None,
    clear_rank: bool = False, plan_confirmed: bool = False,
):
    """模型返回受限参数；表、字段、聚合、分区和 SQL 结构均取自已验证的语义声明。

    `required_platform` / `required_rank` 是**原话里明确的条件**，在模型参数之后
    确定性地补齐：模型漏掉平台筛选时不能静默查所有平台，漏掉/写错前 N 名时也不能
    把全量或错误排名当成用户答案。`required_amount_filter` 同理：漏掉单笔金额阈值
    时 COUNT 会静默返回无阈值的笔数。
    """
    dimension_expressions = {
        column.name: column.expression
        for column in ctx.card.entity_columns if column.expression
    }
    columns = filter_columns(ctx.card, table)
    allowed = columns.keys() - entity_filters.keys()
    domains = {
        column.name: column.values
        for column in ctx.card.entity_columns
        if column.values and column.name in allowed
    }
    measure = bare_measure(ctx.card.compute.expression)
    measure_columns = {
        column.name for column in table.columns
        if re.search(rf"\b{re.escape(column.name)}\b", measure, re.IGNORECASE)
    }
    measure_nodes = {node.sql(dialect="hive") for node in parse_expression(measure).walk()}
    measure_columns.update(
        column.name for column in ctx.card.entity_columns if column.expression
        and parse_expression(column.expression, field=True).sql(dialect="hive") in measure_nodes
    )
    row_level = any(_ROW_LEVEL_HINT.search(item) for item in [question, *intent.filters])
    time_dimensions = [column.name for column in ctx.card.entity_columns
                       if column.is_time and column.name in ctx.dimensions]
    schema = QueryPlan.model_json_schema()
    schema["$defs"]["QueryFilter"]["properties"]["column"]["enum"] = sorted(allowed)
    prompt = (
        "上游已经确定并验证了指标、分组、实体和统计分区。这些是本轮权威条件。"
        "不要按你自己的当前日期重算昨天，也不要因为原话是追问就要求重新确认指标或日期。"
        "你的任务仅是补充尚未固定的额外筛选、排序、Top N；没有额外要求时输出默认参数即可。\n"
        f"用户原话：{question}\n额外筛选：{json.dumps(intent.filters, ensure_ascii=False)}\n"
        f"本轮指标：{ctx.card.metric}；固定分组：{ctx.dimensions}；时间粒度：{ctx.time_grains}\n"
        f"标准时间字段分组：{time_dimensions}\n"
        f"已确认口径：{ctx.card.definition}；聚合表达式：{ctx.card.compute.expression}\n"
        f"指标使用说明与示例：{ctx.card.compute.note}\n"
        f"已固定分区：{partition_clause}；已固定实体：{json.dumps(entity_filters, ensure_ascii=False)}\n"
        "固定实体值为数组时表示任一值符合即可（IN），由代码处理，不得为数组元素再逐个添加等值筛选。\n"
        f"可筛选字段（只能选这些）：\n{ctx.columns_text}\n"
        f"允许额外筛选的字段：{sorted(allowed)}\n"
        "枚举字段取值（只能用这些；大小写按声明归一）："
        + json.dumps(domains, ensure_ascii=False) + "\n"
        "只输出 JSON 查询参数，没有额外要求时使用空筛选默认值：{\"filters\": [],"
        "\"having\":[],\"order_by\":\"metric\",\"descending\":null,"
        "\"limit\":null,\"unsupported\":\"\"}。\n"
        "filters 只放用户要求但尚未固定的行级筛选，不重复时间、实体或固定口径。多个条件按 AND，"
        "用户没有额外筛选时 filters 必须为空，不得自行缩小范围。"
        "原话明确列举维度值时也属于筛选，例如 ios和安卓分别多少必须 platform IN ('ios','android')，"
        "不能仅按平台分组并把 unknown 等其他值也返回。"
        "原话明确写 pay_source／支付来源／支付通道时，ios/安卓是支付来源，"
        "必须筛 pay_source，不得改写成 platform（用户主档平台）。"
        "问句出现 unified（如 ios，andriod和unified）时，这三个值都是 pay_source 的取值，"
        "必须用 pay_source IN (...)，platform 没有 unified。"
        "同一字段多个可选值使用 in / not in 数组。"
        "针对指标聚合结果的条件（如「支付金额超过200」）必须放 having；"
        "等于也一样：『各产品支付金额恰好等于12.34』应输出 having=[{\"op\":\"=\",\"value\":12.34}]，"
        "filters=[]，不能输出 amount=12.34 的行级筛选。"
        "只有原话明确说「单笔/每笔/明细」时，才允许在 filters 里比较度量用的明细列。"
        "op 仅允许 = != > >= < <= in not in like is null is not null。"
        "HAVING 只允许筛选本轮指标的聚合值，不能改成过滤明细金额。"
        "用户未要求聚合结果筛选时 having 必须为空，不得自行添加金额大于0、非空等条件。"
        "order_by 只能是 metric/time/dimension；时间趋势用 time 且 descending 省略或填 false，"
        "排名用 metric 且 descending 省略或填 true。"
        "用户明确指定前N名才填 limit，否则 null。只有额外条件信息不足、用户要求其他指标、复杂跨字段 OR 或"
        "无法用上述参数准确表达时，unsupported 写中文原因，不能丢掉条件。不要输出 SQL。"
        "原话为‘近7天呢’或‘回报呢’而上游已确定指标和分区时，不属于信息不足。\n"
        "必须符合此 JSON Schema：" + json.dumps(schema, ensure_ascii=False)
    )
    if previous_plan is not None:
        prompt += (
            "\n上一轮已确认的查询参数：" + previous_plan.model_dump_json()
            + "。这是连续追问，本轮没有要求修改的筛选、排序、Top N 应保留；"
            "本轮已合并槽位中明确修改或清除的条件以本轮为准。"
        )
    if ctx.card.blocked_filters:
        prompt += "\n本指标不支持的附加筛选：" + "；".join(
            f"{name}：{reason}" for name, reason in ctx.card.blocked_filters.items()
        )
    if error_feedback:
        prompt += "\n上次错误，请修正参数：" + error_feedback
    # **没有额外条件时不要为了拿默认 plan 再调一次模型。** 已确认条件、无筛选、
    # 无排名/平台/金额阈值时，默认参数完全由代码决定；模型这次调用只会增加
    # 一次失败点（返回非 JSON 时整轮直接失败）。
    simple = (
        plan_confirmed
        and intent.plan is None
        and not intent.filters
        and not row_level
        and not clear_rank
        and required_rank is None
        and required_platform is None
        and required_amount_filter is None
        and previous_plan is None
    )
    if simple:
        # 时间粒度用时间序；其余保持原来的默认（按度量值排序）。
        default_order = "time" if (ctx.time_grains or time_dimensions) else "metric"
        plan = QueryPlan(order_by=default_order)
    else:
        try:
            plan = intent.plan or QueryPlan.model_validate(complete_json(
                llm, system="你把自然语言转为 受限语义查询参数，只输出 JSON，不生成 SQL。",
                user=prompt, model=model, max_tokens=1200,
            ))
        except ValidationError as error:
            raise ValueError("查询参数不符合受限查询结构，请明确筛选条件后重试") from error
    if plan.unsupported:
        raise ValueError("需要明确查询条件：" + plan.unsupported)
    # **原话里明确的条件按代码补**：模型漏掉平台筛选 / 前 N 名时，它的参数照样
    # 能编译出语法正确的 SQL，只是数字回答的是另一个问题。补在最前面，
    # 后面所有一致性检查看到的都是**最终要执行的那份参数**。
    if required_platform is not None:
        _enforce_platform(plan, required_platform[0], required_platform[1])
    if required_amount_filter is not None:
        _enforce_amount_threshold(
            plan, required_amount_filter[0][0],
            [(op, value) for _, op, value in required_amount_filter],
        )
    if required_rank is not None:
        plan.limit = required_rank
        plan.order_by = "metric"
        # 用户明确说「升序 / 最低」时不能强制降序；没有方向词才沿用普通 Top N 的降序。
        plan.descending = True if required_rank_descending is None else required_rank_descending
    elif clear_rank:
        plan.limit = None
    # 首轮解析可能漏掉单笔条件；仅在原话明确且计划只含度量比较时补回声明。
    if (
        row_level and not any(_ROW_LEVEL_HINT.search(item) for item in intent.filters) and plan.filters
        and all(
            item.column in measure_columns and item.op in _MEASURE_COMPARISON_OPS for item in plan.filters
        )
    ):
        intent.filters = [*intent.filters, "单笔明细筛选"]
    if plan.having and not intent.filters:
        raise ValueError("本轮未声明聚合筛选，系统不会额外缩小结果范围，请重试。")
    if plan.filters and not intent.filters:
        raise ValueError("本轮未声明额外筛选，系统不会自行缩小结果范围，请重试。")
    if intent.filters and not plan.filters and not plan.having:
        raise ValueError("尚未完整解析本轮额外筛选，请明确筛选条件后重试。")
    if plan.order_by == "time" and not ctx.time_grains and not time_dimensions:
        raise ValueError("按时间排序需要先选择天、周、月等时间粒度")
    if plan.order_by == "dimension" and not ctx.dimensions:
        raise ValueError("按维度排序需要先选择产品、平台等业务维度")
    if not row_level:
        # 代码从原话解析出的单笔金额阈值（required_amount_filter）本身就是
        # 明确的行级明细筛选（「退款记录里金额大于10的退款金额合计」），
        # 不算模型把聚合条件误放成行级筛选；其余度量列比较照旧拦下。
        # 阈值列上的模型比较条件已被 _enforce_amount_threshold 按原话数值
        # 整体替换（整组金额谓词覆盖同一筛选槽），这里不再拦截。
        threshold_column = (
            required_amount_filter[0][0] if required_amount_filter is not None else None
        )
        offending = [
            predicate for predicate in plan.filters
            if predicate.column in measure_columns and predicate.op in _MEASURE_COMPARISON_OPS
            and predicate.column != threshold_column
        ]
        if offending:
            correction = json.dumps(
                [{"op": item.op, "value": item.value} for item in offending], ensure_ascii=False,
            )
            raise ValueError(
                f"「{'、'.join(item.column for item in offending)}」是计算指标所用的明细列，"
                "直接比较会悄悄改变聚合口径。"
                f"如果条件针对指标聚合结果，请从 filters 移除这些比较，改为 having={correction}；"
                "如果确实要筛选单笔明细，请在原话里写明「单笔」或「每笔」。"
            )
    # 实体过滤也要走计算维度：埋点表的 app_name 需要去掉 rangers_1952_ 前缀，
    # 直接写 `app_name = 'haven'` 会查 0 行。plan.filters 已经有这层包装，
    # entity_filters 以前漏了。
    rendered_entity_filters = {
        (f"({dimension_expressions[column]})" if column in dimension_expressions else column): value
        for column, value in entity_filters.items()
    }
    conditions = [partition_clause, *required_filter_fragments(render_card_filters(
        ctx.card.required_filters, partition_clause,
    )), *filter_fragments(rendered_entity_filters)]
    for predicate in plan.filters:
        if predicate.column in ctx.card.blocked_filters:
            raise ValueError(ctx.card.blocked_filters[predicate.column])
        if predicate.column not in allowed:
            raise ValueError(f"不允许筛选字段「{predicate.column}」或覆盖已固定的分区、实体")
        field, op, value = predicate.column, predicate.op, predicate.value
        field_type = columns[field].type
        expression = dimension_expressions.get(predicate.column)
        if expression:
            field = f"({expression})"
        domain = domains.get(predicate.column)
        if op in ("is null", "is not null"):
            conditions.append(f"{field} {op.upper()}")
            continue
        if op in ("in", "not in"):
            if not isinstance(value, list) or not value:
                raise ValueError("IN 筛选需要非空的值列表")
            if domain:
                value = [_match_domain_value(field, item, domain) for item in value]
            conditions.append(
                f"{field} {op.upper()} "
                f"({', '.join(_value_literal(item, field_type) for item in value)})"
            )
            continue
        if domain and value is not None:
            value = _match_domain_value(field, value, domain)
        conditions.append(f"{field} {op.upper()} {_value_literal(value, field_type)}")
    grains = [
        time_grain_sql(grain, ctx.card.partition.key, hourly=ctx.card.partition.is_hourly)
        for grain in ctx.time_grains
    ]
    select_dimensions, group_dimensions = [], []
    for dimension in ctx.dimensions:
        expression = dimension_expressions.get(dimension)
        if expression:
            select_dimensions.append(f"{expression} AS {dimension}")
            group_dimensions.append(expression)
        else:
            select_dimensions.append(dimension)
            group_dimensions.append(dimension)
    groups = [*group_dimensions, *(expression for expression, _ in grains)]
    projections = [*select_dimensions, *(f"{expression} AS {alias}" for expression, alias in grains)]
    projections.append(f"{measure} AS {ctx.card.metric}")
    sql = f"SELECT {', '.join(projections)}\nFROM {ctx.table}\nWHERE " + " AND ".join(
        f"({condition})" for condition in conditions
    )
    if groups:
        sql += "\nGROUP BY " + ", ".join(groups)
    if plan.having:
        sql += "\nHAVING " + " AND ".join(
            f"{measure} {item.op} {_literal(item.value)}" for item in plan.having
        )
    if groups:
        rank = bool(re.search(
            r"前\s*\d+|top\s*\d+|最高|最低|最大|最小|最多|最少|排名", question or "", re.I,
        ))
        # 原话明确要求按**值**排序（「按金额从高到低」）时保留指标排序。
        value_order = bool(re.search(
            r"按[^，。；]{0,12}(金额|收入|利润|退款|花费|成本|数量|笔数|人数|次数|值)"
            r"[^，。；]{0,6}(从高到低|从低到高|降序|升序|排序|排列)"
            r"|从高到低|从低到高",
            question or "",
        ))
        # 排名/明确按值排序/显式 Top N 都要求按指标排序；条件编辑器里用户
        # 明确选了 order_by=metric 时也不能被「时间趋势」覆盖。
        wants_value_order = (
            rank
            or value_order
            or required_rank is not None
            or plan.limit is not None
            or (plan_confirmed and plan.order_by == "metric")
        )
        time_order = [alias for _, alias in grains] or time_dimensions
        if plan.order_by == "time" and grains and not wants_value_order:
            order, default_descending = [alias for _, alias in grains], False
        elif plan.order_by == "time" and time_dimensions and not wants_value_order:
            order, default_descending = time_dimensions, False
        elif time_order and not wants_value_order and plan.order_by != "dimension":
            # 有时间粒度但原话没有排名/按值排序诉求时，日期轴必须按时间升序。
            # 模型默认的 order_by=metric 会把日期按金额大小打乱，趋势图就成了
            # 一根乱序的折线；排名（前 N / 最高 / 最低 / 最多 / 最少）和明确
            # 按值排序、显式 Top N 例外。
            order, default_descending = time_order, False
        elif plan.order_by == "dimension" and ctx.dimensions:
            order, default_descending = ctx.dimensions, True
        else:
            order, default_descending = [ctx.card.metric], True
        descending = default_descending if plan.descending is None else plan.descending
        sql += "\nORDER BY " + ", ".join(
            f"{item} {'DESC' if descending else 'ASC'}" for item in order
        )
    intent.plan = plan.model_copy(deep=True)
    return sql + f"\nLIMIT {min(plan.limit or row_limit, row_limit)}"
