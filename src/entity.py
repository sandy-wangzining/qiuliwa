"""[3] 实体解析：把"Omigo"解析成 pkg_name。

**必须查字典，不允许模型猜。** 字典里没有就明确报错让用户确认；
绝不接受模型"推测"出一个包名——那种错误查出来的是别人的数据，比报错危险得多。
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from src.kb import KnowledgeBase
from src.models import EntitySlot

logger = logging.getLogger(__name__)


def resolve_entity(slot: EntitySlot | None, kb: KnowledgeBase) -> dict[str, str]:
    """返回要注入 SQL 的过滤条件，如 {"pkg_name": "com.companion.omigo.android"}。

    返回空字典表示这次查询没有实体过滤（用户问的是全量）。
    """
    if slot is None or not slot.value.strip():
        return {}

    kind = (slot.type or "app").strip() or "app"
    entry = kb.resolve_entity(kind, slot.value)
    filters = entry.as_filter(default_column=kind)
    logger.info("实体解析 %s=%s -> %s", kind, slot.value, filters)
    return filters


def filter_fragments(filters: dict[str, str]) -> list[str]:
    """每个条件单独成一个 SQL 片段。

    片段同时给两个地方用：prompt（要模型带上）和护栏（核对真的带上了）。
    逐个拆开是为了护栏能指出"漏的是哪一个"——合成 `a = 'x' AND b = 'y'` 的话，
    缺其中一个整条都对不上，报错指不出方向。
    """
    return [f"{col} = '{value}'" for col, value in (filters or {}).items()]


def render_filter(filters: dict[str, str]) -> str:
    """把实体过滤渲染成 SQL 条件片段，供 prompt 引用。"""
    return " AND ".join(filter_fragments(filters))


def make_entity_parser(kb: KnowledgeBase) -> Callable[[EntitySlot | None], dict[str, str]]:
    def _parse(slot: EntitySlot | None) -> dict[str, str]:
        return resolve_entity(slot, kb)

    return _parse
