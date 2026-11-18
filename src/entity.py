"""[3] 实体解析：把"Omigo"解析成 pkg_name。

**必须查字典，不允许模型猜。** 字典里没有就明确报错让用户确认；
绝不接受模型"推测"出一个包名——那种错误查出来的是别人的数据，比报错危险得多。
"""

from __future__ import annotations

import logging

from src.catalog import KnowledgeBaseError, MetricCatalog
from src.models import EntitySlot

logger = logging.getLogger(__name__)


def resolve_entity(slot: EntitySlot | None, kb: MetricCatalog) -> dict[str, str | list[str]]:
    """返回要注入 SQL 的过滤条件，如 {"pkg_name": "com.companion.omigo.android"}。

    返回空字典表示这次查询没有实体过滤（用户问的是全量）。
    """
    if slot is None or not slot.value:
        return {}

    if isinstance(slot.value, list):
        resolved = [
            resolve_entity(EntitySlot(type=slot.type, value=value), kb)
            for value in slot.value if value.strip()
        ]
        if not resolved:
            return {}
        columns = {column for filters in resolved for column in filters}
        if len(columns) != 1:
            raise KnowledgeBaseError("多个实体必须映射到同一筛选字段，请分别查询")
        column = next(iter(columns))
        return {column: list(dict.fromkeys(filters[column] for filters in resolved))}
    if not slot.value.strip():
        return {}

    kind = (slot.type or "app").strip() or "app"
    entry = kb.resolve_entity(kind, slot.value)
    filters = entry.as_filter(default_column=kind)
    logger.info("实体解析 %s=%s -> %s", kind, slot.value, filters)
    return filters


# 渠道是跨表枚举，大小写不统一：UG 表写 `Facebook`，XMP 表写 `facebook`。同一个渠道
# 在两张表里是两种写法，而 SQL 的字符串相等区分大小写——不归一的话「Facebook 的
# XMP 花费」查 0 行，回答只会说"分区里没有数据"，看不出是大小写。app 字典的取值
# 全是小写 slug，和表里一致，不需要这条。
_CASE_INSENSITIVE_COLUMNS = frozenset({"channel"})


def filter_fragments(filters: dict[str, str | list[str]]) -> list[str]:
    """每个条件单独成一个 SQL 片段。

    片段同时给两个地方用：prompt（要模型带上）和护栏（核对真的带上了）。
    逐个拆开是为了护栏能指出"漏的是哪一个"——合成 `a = 'x' AND b = 'y'` 的话，
    缺其中一个整条都对不上，报错指不出方向。
    """
    fragments: list[str] = []
    for column, value in (filters or {}).items():
        if isinstance(value, list):
            insensitive = column.strip().lower() in _CASE_INSENSITIVE_COLUMNS
            values = [_sql_literal(item.lower() if insensitive else item) for item in value]
            field = f"lower({column})" if insensitive else column
            fragments.append(f"{field} IN ({', '.join(values)})")
            continue
        literal = _sql_literal(value)
        if column.strip().lower() in _CASE_INSENSITIVE_COLUMNS:
            fragments.append(f"lower({column}) = lower({literal})")
        else:
            fragments.append(f"{column} = {literal}")
    return fragments


def _sql_literal(value: object) -> str:
    """SQL 字符串字面量：值里的单引号要写成两个。

    **当前不是活跃漏洞**——现有字典 68 个 app + 3 个 channel，值都是 slug，没有含
    单引号的。但这条路径同时喂 prompt（`generate.build_prompt` 里由模型照抄）、
    护栏（`required_filters` 那一路核对）和代码拼的 SQL（`_build_query_sql`），
    值一旦出现 `'` 就是语法错或语义改写，而这一层没有任何地方拦得住。
    `sync_schema` 写回 YAML 时早就用了同样的转义（`value.replace("'", "''")`）。
    """
    return "'" + str(value).replace("'", "''") + "'"


