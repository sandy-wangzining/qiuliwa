"""多表指标的 SQL 拼装。

单表指标的 SQL 交给模型写（护栏事后核对）；多表指标不——**这里的 SQL 由代码拼**。

理由是关联错误的表现形式太隐蔽，和本系统最怕的失败模式（跑通了但数不对）完全重合：

    求和类：退款表关联支付表算退款率，一笔支付对上三笔退款，
            sum(amount) 直接翻三倍，结果看着完全正常。
    去重类：角色CTR 的关联键是 dt + agent_id + uid 三个。漏掉 uid，
            一个用户曝光 3 个角色、进 1 个页面就匹配出 3 行；
            换成 sum() 计数就翻倍，用 count(distinct) 才侥幸不出错。

这两类错误在界面上没有任何异常信号——数字是通的、图是画得出来的。
所以拼装规则必须写死在代码里，模型没有插手的机会。卡片声明「分量 + 关联规则」，
代码负责生成，和知识库边界那条「约束留代码强制」是同一个道理。
"""

from __future__ import annotations

import re

from src.catalog import MetricCatalog
from src.models import MetricCard, MetricComponent
from src.partition import render_card_filters, time_grain_sql

# 分量在 SQL 里的表别名：t1、t2……
_ALIAS = "t{}"

# 标识符或字符串字面量。字面量整段跳过，避免把 'ios' 里的 ios 当成列名加上前缀。
_TOKEN = re.compile(r"'(?:[^']|'')*'|\b([A-Za-z_]\w*)\b")

# compute.expression 里出现的 SQL 关键字 / 类型名，不是分量引用。
# 校验器会把"不认识的标识符"当成分量写错，这类词得放过——
# 否则 `cast(refund as double)` 会被判错，逼着维护者删掉 cast。
_EXPRESSION_KEYWORDS = frozenset(
    {
        "as", "and", "or", "not", "null", "case", "when", "then", "else", "end", "is", "in",
        "interval", "distinct", "cast", "try_cast",
        "int", "bigint", "smallint", "tinyint", "double", "float", "decimal", "string",
        "varchar", "char", "boolean", "date", "datetime", "timestamp", "binary",
    }
)


def component_aliases(card: MetricCard) -> dict[str, str]:
    return {component.key: _ALIAS.format(i + 1) for i, component in enumerate(card.components)}


def output_dimensions(card: MetricCard) -> list[str]:
    """产出维度 = 关联键里去掉只用于对齐的 extra_keys。

    明细关联时 extra_keys（如 uid）参与 ON、参与去重，但不进 GROUP BY——
    按用户分组出来的结果没人要看，那不是指标的口径。
    """
    join = card.join
    return [key for key in join.keys if key not in join.extra_keys]


# ---------------------------------------------------------------------------
# 校验：写卡片时就该发现的问题，不要留到查数时才炸
# ---------------------------------------------------------------------------


def validate_card(card: MetricCard, kb: MetricCatalog) -> list[str]:
    """检查一张多表卡片写对没有。返回问题清单，空列表表示没问题。

    这些都是**写卡片时就能发现**的错误，但如果不检查，它们不会让程序崩，
    只会让某张卡片查不出数、或者更糟——查出来了但口径是错的。
    """
    if not card.is_multi_table:
        return []

    problems: list[str] = []
    join = card.join
    aliases = kb.allowed_table_names()
    known_keys = {component.key for component in card.components}

    if len(card.components) < 2:
        problems.append("多表指标至少要两个分量——只有一个分量的应该写成单表卡片")

    if len(known_keys) != len(card.components):
        problems.append("分量 key 有重复，compute 里引用哪个就说不清了")

    # compute.expression 里只该出现分量 key 和运算符。后面跟着 `(` 的标识符当函数
    # 放行（nullif(refund, 0) 这种写法是合理的），其余不认识的按写错算——
    # 拼不出这个 key 就会被原样留在 SQL 里，最后是一句语法错。
    #
    # SQL 关键字和类型名也要放行：`cast(refund as double)` 里的 `as` / `double`
    # 不是分量，以前会被判成"引用了不存在的分量"，维护者只好把 cast 删掉——
    # 那是把对的写法改成错的。
    identifiers = {
        match.group(1)
        for match in re.finditer(r"\b([A-Za-z_]\w*)\b(?!\s*\()", card.compute.expression)
        if match.group(1).lower() not in _EXPRESSION_KEYWORDS
    }
    unknown = identifiers - known_keys
    unused = known_keys - identifiers
    if unknown:
        problems.append(f"compute.expression 引用了不存在的分量：{'、'.join(sorted(unknown))}")
    if unused:
        problems.append(
            f"分量 {'、'.join(sorted(unused))} 定义了却没在 compute.expression 里用到——"
            f"要么是漏了，要么是多余的"
        )

    dimensions = output_dimensions(card)
    if not dimensions:
        problems.append("join.keys 去掉 extra_keys 之后没有产出维度了，至少要留一个")

    # extra_keys 只在**明细关联**（pre_aggregate=False）下有意义：预聚合时两个子查询
    # 只 SELECT 产出维度，ON 里再带上 extra_keys 就是引用不存在的列，
    # 线上直接 Invalid column——而这条在 SQL 里看得很正常，整条链路只会在执行时报错。
    if join.pre_aggregate and join.extra_keys:
        problems.append(
            "join.extra_keys 只在 pre_aggregate=false（明细关联）时能用："
            "预聚合的子查询只产出 join.keys 里的维度，ON 里带 extra_keys 会引用不存在的列。"
            "要么去掉 extra_keys，要么显式写 pre_aggregate: false"
        )

    if join.type == "full" and len(card.components) > 2:
        problems.append("full join 目前只支持两个分量——三个以上的全外连接语义不明确，别猜")

    by_table: dict[str, list[MetricComponent]] = {}
    for component in card.components:
        bare = component.table.split(".")[-1]
        if bare.lower() not in aliases:
            problems.append(
                f"分量 {component.key} 的表 {component.table} 不在知识库里，先跑 sync_schema 同步"
            )
            continue
        by_table.setdefault(bare.lower(), []).append(component)
        table = kb.table(component.table)
        columns = {column.name.lower() for column in table.columns}
        for key in join.keys + join.extra_keys:
            if key.lower() not in columns:
                problems.append(f"关联键 {key} 在 {table.bare_name} 里不存在")

    # 同一张表出两个分量时，必须靠 filters 区分口径——角色CTR 就是这张表取两个事件。
    # 两个分量的过滤条件一样（或都没写），算出来就是同一个值，比率恒等于 1，
    # 而且它会安静地返回 1，不报错、不告警。
    for bare, components in by_table.items():
        if len(components) < 2:
            continue
        seen: dict[tuple[str, ...], str] = {}
        for component in components:
            fingerprint = tuple(sorted(item.strip() for item in component.filters))
            if fingerprint in seen:
                problems.append(
                    f"分量 {seen[fingerprint]} 和 {component.key} 都取自 {bare} 且过滤条件相同——"
                    f"它们算的是同一个值，比值恒等于 1。要区分口径必须写不同的 filters"
                )
            seen[fingerprint] = component.key

    return problems


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------


def _qualify(expression: str, columns: set[str], alias: str) -> str:
    """把表达式里的裸列名加上表别名前缀。

    JOIN 之后两张表常常有同名列（pt、user_id、amount），不限定就是 ambiguous column。
    只替换该表真实存在的列名——函数名（count、sum、if）和字面量原样保留。
    """
    def replace(match: re.Match[str]) -> str:
        if match.group(0).startswith("'"):
            return match.group(0)  # 字符串字面量整段跳过
        word = match.group(1)
        return f"{alias}.{word}" if word.lower() in columns else word

    return _TOKEN.sub(replace, expression)


def _render_metric_expression(card: MetricCard, aliases: dict[str, str]) -> str:
    """把 compute.expression 里的分量 key 换成 SQL 里的引用（聚合后的列）。"""
    expression = card.compute.expression
    for key, alias in aliases.items():
        expression = re.sub(rf"\b{re.escape(key)}\b", f"{alias}.{key}", expression)
    return expression


def _render_inline_expression(
    card: MetricCard, aliases: dict[str, str], columns_by_key: dict[str, set[str]]
) -> str:
    """明细关联时的度量表达式：分量 key 直接内联成聚合式子。

    明细关联下分量没有独立别名可引用（它的值是在 JOIN 之后的行上现算的），
    所以只能把聚合式子原地展开：`chat_entry / exposure`
    → `count(distinct t2.uid) / count(distinct t1.uid)`。
    """
    expression = card.compute.expression
    for component in card.components:
        alias = aliases[component.key]
        inlined = _qualify(component.value, columns_by_key[component.key], alias)
        expression = re.sub(
            rf"\b{re.escape(component.key)}\b", f"({inlined})", expression
        )
    return expression


def _key_ref(card: MetricCard, aliases: dict[str, str], key: str) -> str:
    """产出维度列在 SQL 里怎么写。

    `full` 关联时**两边都可能缺**：某天只有一边有数据，另一边的关联键就是 NULL。
    直接写 `t1.pt` 会让那天的度量掉进 NULL 分组——按天看是多一行怪数据，
    按时间粒度汇总时那一行**直接消失**，比率静默算错（实测：某天只有支付、
    没有退款时，月度退款率从 0.033 变成 0.1，界面上看不出任何异常）。
    所以全外连接取第一个非空的。

    left / inner 不需要：左表恒定有值（左表是第一个分量，见 `_join_clause` 的说明）。
    """
    refs = [f"{aliases[component.key]}.{key}" for component in card.components]
    if len(refs) == 1 or card.join.type != "full":
        return refs[0]
    return f"coalesce({', '.join(refs)})"


def _join_clause(card: MetricCard, aliases: dict[str, str], subqueries: list[str]) -> str:
    """拼 FROM + JOIN 链。

    左表恒定取第一个分量——**左右表顺序是口径的一部分**：
    角色CTR 以曝光为左表才能保住没点击的曝光用户，换成进入页面为左表，
    分母就只剩下点过的人，CTR 直接变成 100%。
    """
    join = card.join
    keyword = {"left": "LEFT JOIN", "inner": "JOIN", "full": "FULL OUTER JOIN"}[join.type]
    on_keys = join.keys + join.extra_keys
    first = aliases[card.components[0].key]
    parts = [f"FROM {subqueries[0]} {first}"]
    for i in range(1, len(card.components)):
        right = aliases[card.components[i].key]
        on = " AND ".join(f"{first}.{key} = {right}.{key}" for key in on_keys)
        parts.append(f"{keyword} {subqueries[i]} {right} ON {on}")
    return "\n".join(parts)


def build_sql(
    card: MetricCard, partition_clause: str, kb: MetricCatalog, time_grain: str | None = None
) -> str:
    """拼出多表指标的完整 SQL。

    partition_clause 会原样出现在**每一个**分量的子查询里——关联的两边必须落在
    同一个分区区间上，否则算出来的比率是「今天的分子比昨天的分母」，数字毫无意义。
    """
    core = _build_core(card, partition_clause, kb)
    if not time_grain:
        return core
    return _wrap_by_time_grain(card, core, time_grain)


def _build_core(card: MetricCard, partition_clause: str, kb: MetricCatalog) -> str:
    """按关联键（通常是 pt）逐一对齐的那层 SQL——即"每天一行"的那份结果。"""
    join = card.join
    aliases = component_aliases(card)
    dimensions = output_dimensions(card)
    columns_by_key = {
        component.key: {column.name.lower() for column in kb.table(component.table).columns}
        for component in card.components
    }

    if join.pre_aggregate:
        # 先各自聚合，再按产出维度关联。求和类走这条路。
        subqueries = []
        for component in card.components:
            # **和护栏共用同一份渲染结果**：`{date}` / `{date_compact}` 在这里
            # 没换掉的话，SQL 里会留一个 `{date}` 字面量，而护栏拿渲染后的片段
            # 去核对必然对不上——一次本来正确的卡片配置会被判成"缺口径过滤"。
            filters = render_card_filters(component.filters, partition_clause)
            where = " AND ".join([partition_clause, *filters])
            group = ", ".join(dimensions)
            subqueries.append(
                f"(SELECT {group}, {component.value} AS {component.key}\n"
                f"   FROM {component.table} WHERE {where}\n"
                f"   GROUP BY {group})"
            )
        selects = [f"{_key_ref(card, aliases, key)} AS {key}" for key in dimensions]
        selects += [f"{aliases[c.key]}.{c.key}" for c in card.components]
        selects.append(f"{_render_metric_expression(card, aliases)} AS {card.metric}")
        return f"SELECT {', '.join(selects)}\n{_join_clause(card, aliases, subqueries)}"

    # 明细关联：分量出明细，对齐后再聚合。去重计数类走这条路。
    select_columns = dimensions + join.extra_keys
    columns_sql = ", ".join(select_columns)
    subqueries = []
    for component in card.components:
        filters = render_card_filters(component.filters, partition_clause)
        where = " AND ".join([partition_clause, *filters])
        subqueries.append(f"(SELECT {columns_sql}\n   FROM {component.table} WHERE {where})")

    selects = [f"{_key_ref(card, aliases, key)} AS {key}" for key in dimensions]
    for component in card.components:
        alias = aliases[component.key]
        value = _qualify(component.value, columns_by_key[component.key], alias)
        selects.append(f"{value} AS {component.key}")
    selects.append(f"{_render_inline_expression(card, aliases, columns_by_key)} AS {card.metric}")

    group_by = ", ".join(_key_ref(card, aliases, dimension) for dimension in dimensions)
    return (
        f"SELECT {', '.join(selects)}\n"
        f"{_join_clause(card, aliases, subqueries)}\n"
        f"GROUP BY {group_by}"
    )


def _outer_metric_expression(card: MetricCard) -> str:
    """外层聚合时的度量表达式：把每个分量 key 包成 `sum(...)`。

    「每月的退款率」的正确算法是 `sum(退款)/sum(支付)`——把每天的比率加起来是没有含义的
    （小额行的极端比率会把它带偏）。所以外层必须从**分量的合计**重算，
    而不是对内层的比率再取一次平均。
    """
    expression = card.compute.expression
    for component in card.components:
        expression = re.sub(
            rf"\b{re.escape(component.key)}\b", f"sum({component.key})", expression
        )
    return expression


def _wrap_by_time_grain(card: MetricCard, core_sql: str, time_grain: str) -> str:
    """把"每天一行"的结果再按时间粒度汇总一层。

    只在**求和类**卡片（`join.pre_aggregate=True`）上成立：那种情况下
    内层每个分量已经是当日聚合值，外层 `sum()` 得到的正是月度分子/分母。
    去重计数类（`pre_aggregate=False`）**不能这么干**——把"每天的去重人数"加总
    毫无意义，所以调用方要提前拦掉（见 `supports_time_grain`）。
    """
    key = card.partition.key
    expression, alias = time_grain_sql(time_grain, key)
    columns = [f"{expression} AS {alias}"]
    columns += [f"sum({component.key}) AS {component.key}" for component in card.components]
    columns.append(f"{_outer_metric_expression(card)} AS {card.metric}")
    return (
        f"SELECT {', '.join(columns)}\n"
        f"FROM (\n{core_sql}\n) per_day\n"
        f"GROUP BY {expression}\n"
        f"ORDER BY {alias}"
    )


def unsupported_grain_reason(card: MetricCard) -> str:
    """这张卡片能不能换时间粒度；不能就返回一句给人看的原因，能就返回空串。"""
    if not card.is_multi_table:
        return ""
    if not card.join.pre_aggregate:
        return (
            f"「{card.qualified}」是**去重计数类**指标（分子分母靠明细关联后去重计数），"
            f"把每天的去重人数加总成一个月是错的，所以不支持换时间粒度。"
            f"要支持得改卡片的关联规则（改成明细关联 + 月度去重）"
        )
    if card.partition.key.lower() not in {k.lower() for k in card.join.keys}:
        return (
            f"「{card.qualified}」的关联键里没有分区列 {card.partition.key}，"
            f"没法按时间粒度汇总"
        )
    return ""


def declared_filters(card: MetricCard, partition_clause: str = "") -> list[str]:
    """卡片声明的全部口径过滤，交给护栏核对。

    单表卡片把过滤写在 required_filters 里；多表卡片写在每个分量上。
    护栏只认前者，所以这里做一次搬运——不能因为「SQL 是代码生成的」
    就省掉这道核对，那是把保险丝拆了因为「反正不会短路」。

    顺手渲染 `{date}` 占位符：护栏要核对的是**最终进 SQL 的那个字符串**，
    拿带占位符的原文去核对，条件真实存在却永远匹配不上。
    """
    if card.is_multi_table:
        raw = [item for component in card.components for item in component.filters]
    else:
        raw = list(card.required_filters)
    return render_card_filters(raw, partition_clause)
