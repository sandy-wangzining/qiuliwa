"""卡片静态 lint：校验表达式与过滤条件引用的列在来源表结构里存在。

只做**测试期 / CI 约束**，不接入运行时加载器（`KnowledgeBase._load` 保持原样）：
卡片热更新不应因为一条 lint 假阳性整体失败。等规则稳定后再决定是否 fail-fast。

已有的校验各管一段，但都不看列是否存在：
- `multitable.validate_card` 管分量、关联键、`missing` 口径；
- `guard` 把 `required_filters` 当需要核对的 SQL 片段，不核对表结构；
- `tests/test_kb_integrity.py` 只核对 `entity_columns` 的名字。

典型缺口：把 `daily_profit` 的 `pay` 分量写成 `sum(amout)`（该分量没有
`metric_ref` 可对照），`validate_card()` 返回空、护栏也放行，只有线上执行才报错。
这里用同一套 `sql_expression.parse_expression` 把列引用解析出来，和
`kb.table(...)` 的列清单对账；不执行 SQL、不联网。
"""

from __future__ import annotations

from sqlglot import exp

from src.catalog import KnowledgeBaseError, MetricCatalog
from src.guard import required_filter_fragments
from src.models import MetricCard
from src.partition import render_date_placeholders
from src.sql_expression import bare_measure, parse_expression

#: 只用于把 `{date}` / `{date_compact}` 渲染成一个确定日期，列检查与日期值无关。
_LINT_DATE = "20260925"


def _table_columns(
    kb: MetricCatalog, table: str, problems: list[str], owner: str
) -> set[str] | None:
    try:
        return {column.name.lower() for column in kb.table(table).columns}
    except KnowledgeBaseError:
        problems.append(f"{owner} 的来源表 {table} 不在表结构缓存里")
        return None


def _expression_columns(expression: str, *, allow_agg: bool) -> set[str]:
    tree = parse_expression(bare_measure(expression).strip(), allow_agg=allow_agg)
    return {column.name.lower() for column in tree.find_all(exp.Column)}


def _check_expression(
    expression: str, known: set[str], label: str, problems: list[str], *, allow_agg: bool = True,
) -> None:
    try:
        used = _expression_columns(expression, allow_agg=allow_agg)
    except ValueError as error:
        problems.append(f"{label} 无法解析：{error}")
        return
    unknown = used - known
    if unknown:
        problems.append(f"{label} 引用未知列：{'、'.join(sorted(unknown))}")


def _filter_fragments(filters: list[str]) -> list[str]:
    """渲染日期占位符、剥掉括号说明，只留真正会进 SQL 的片段。"""
    rendered = render_date_placeholders([str(item) for item in filters], _LINT_DATE)
    return required_filter_fragments(rendered)


def _check_filters(filters: list[str], known: set[str], label: str, problems: list[str]) -> None:
    for fragment in _filter_fragments(filters):
        try:
            tree = parse_expression(fragment, field=True)
        except ValueError as error:
            problems.append(f"{label} 无法解析：{error}｜片段：{fragment}")
            continue
        unknown = {column.name.lower() for column in tree.find_all(exp.Column)} - known
        if unknown:
            problems.append(f"{label} 引用未知列：{'、'.join(sorted(unknown))}")


def lint_card(card: MetricCard, kb: MetricCatalog) -> list[str]:
    """检查一张卡片的表达式/过滤条件列引用。返回问题清单，空列表表示没问题。"""
    problems: list[str] = []
    if card.is_multi_table:
        component_keys = {component.key.lower() for component in card.components}
        all_columns: set[str] = set()
        table_columns: dict[str, set[str] | None] = {}
        for component in card.components:
            if component.table not in table_columns:
                table_columns[component.table] = _table_columns(
                    kb, component.table, problems, f"分量 {component.key}",
                )
            columns = table_columns[component.table]
            _check_expression(
                component.value, columns or set(),
                f"分量 {component.key}.value", problems,
            )
            _check_filters(
                component.filters, columns or set(), f"分量 {component.key}.filters", problems,
            )
            all_columns |= columns or set()
        # compute.expression 用的不是物理列，而是分量 key（如 coalesce(pay, 0)）。
        _check_expression(card.compute.expression, component_keys, "compute.expression", problems)
        # 多表卡片的固定过滤按约定写在分量上（见 multitable.declared_filters）；
        # 若误写在卡片层，仍按所有分量表的列并集检查，不额外发明规则。
        _check_filters(card.required_filters, all_columns, "required_filters", problems)
        for column_name in card.blocked_filters:
            if column_name.lower() not in all_columns:
                problems.append(f"blocked_filters 引用未知列：{column_name}")
        entity_tables = list(table_columns.values())
    else:
        columns = _table_columns(kb, card.source_table, problems, f"卡片 {card.metric}")
        if columns is None:
            return problems
        _check_expression(card.compute.expression, columns, "compute.expression", problems)
        _check_filters(card.required_filters, columns, "required_filters", problems)
        for column_name in card.blocked_filters:
            if column_name.lower() not in columns:
                problems.append(f"blocked_filters 引用未知列：{column_name}")
        entity_tables = [columns]

    # 计算维度的表达式是行级 SQL；多表卡片的维度必须每张来源表都能算出来。
    for column in card.entity_columns:
        if not column.expression:
            continue
        for columns in entity_tables:
            if columns is None:
                continue
            _check_expression(
                column.expression, columns, f"维度 {column.name}", problems, allow_agg=False,
            )
    return problems


def lint_cards(kb: MetricCatalog) -> dict[str, list[str]]:
    """检查知识库里的全部卡片，返回 `指标名 -> 问题清单`（无问题为空 dict）。"""
    failures: dict[str, list[str]] = {}
    for card in kb.cards:
        problems = lint_card(card, kb)
        if problems:
            failures[card.metric] = problems
    return failures
