"""知识库查询工具：问结构，不是要数字。

回答"这张表有哪些字段""有哪些指标可以用""这个指标怎么算""数据什么时候产出"这类问题。

三个设计点：

**① 纯本地查表，不产生任何 SQL。** 答案来自 `knowledge/tables/schema_cache.json`
和 `knowledge/metrics/*.yaml`——零扫描量、零等待、不需要 LLM。这和取数是两条完全不同的路：
取数要钱要时间，这个不要。

**② 参数是结构化的，不让工具自己解析人话。** 理解人话是 loop 那层 LLM 的活，
工具只负责"给定表名，把字段列出来"。分工清楚，工具才好测——不需要 LLM 就能跑测试。

**③ 参数取值容错。** 模型可能给 `dwd_social_call_di`，也可能给 `omigo_dw.dwd_social_call_di`
或只是个后缀。都认，认不到就列出相近的名字让它重试——比直接报错有用。
"""

from __future__ import annotations

import logging
from typing import Any

from src.harness.base import ToolContext, ToolResult
from src.harness.metrics import ERR_INVALID_CALL, ERR_TOOL_FAILED
from src.catalog import KnowledgeBaseError, MODE_LABELS, MetricCatalog, load_entities, metric_suggestions

logger = logging.getLogger(__name__)

NAME = "query_knowledge"

KIND_TABLES = "tables"
KIND_TABLE_FIELDS = "table_fields"
KIND_METRIC_LIST = "metric_list"
KIND_METRIC_DETAIL = "metric_detail"
KIND_CATALOG = "catalog"
KIND_APP_LIST = "app_list"

VALID_KINDS = (
    KIND_CATALOG, KIND_TABLES, KIND_TABLE_FIELDS, KIND_METRIC_LIST, KIND_METRIC_DETAIL,
    KIND_APP_LIST,
)


def _match_table(kb: MetricCatalog, target: str):
    """按 全名 → 裸名 → 后缀 → 包含 → 表注释 逐级放宽，候选必须唯一。"""
    needle = (target or "").strip().lower()
    if not needle:
        return None
    for name, schema in kb.schema.items():
        if name.lower() == needle:
            return schema
    for _name, schema in kb.schema.items():
        if schema.bare_name.lower() == needle:
            return schema
    hits = [
        schema for schema in kb.schema.values()
        if schema.bare_name.lower().endswith(needle) or needle.endswith(schema.bare_name.lower())
    ]
    if hits:
        return hits[0] if len(hits) == 1 else None
    # 最后一级是"随手写的半个表名"（`social_call` 这种）。**多个候选就不猜**：
    # 返回第一个等于随机挑一张表，而用户看到的是另一张表的字段清单——这种错
    # 没有任何信号。`kb.resolve_entity` 对实体也是这条纪律（字典里的 `af` 是
    # `afterpay` 的子串，裸子串会把 afterpay 静默解析成 af）。
    hits = [schema for name, schema in kb.schema.items() if needle in name.lower()]
    if not hits:
        # 用户常说「支付明细表」，对应的中文名称在表注释里。
        comment_needle = needle.removesuffix("表").strip()
        hits = [
            schema for schema in kb.schema.values()
            if comment_needle and comment_needle in schema.comment.lower()
        ]
    return hits[0] if len(hits) == 1 else None


def _match_card(kb: MetricCatalog, target: str):
    try:
        return kb.match_metric(target)
    except Exception:  # noqa: BLE001 — 匹配不到就走"相近提示"分支
        return None


def _suggest_tables(kb: MetricCatalog, target: str, limit: int = 5) -> str:
    needle = (target or "").strip().lower()
    tokens = [t for t in needle.replace("-", "_").split("_") if len(t) >= 3]
    hits = [n for n in kb.schema if any(t in n.lower() for t in tokens)]
    if not hits:
        hits = list(kb.schema)[:limit]
    return "、".join(n.split(".")[-1] for n in hits[:limit])


class QueryKnowledgeTool:
    """查知识库：表结构、字段含义、指标清单。"""

    name = NAME

    def spec(self) -> dict[str, Any]:
        return {
            "name": NAME,
            "description": (
                "查询知识库里的**结构信息**，不查数据、不产生任何查询开销。用于回答：\n"
                "- 有哪些表 / 某张表是干什么的 → kind=tables 或 catalog\n"
                "- 某张表有哪些字段、字段什么含义 → kind=table_fields，target=表名\n"
                "- 有哪些指标可以用 → kind=metric_list\n"
                "- 有哪些 app/应用 → kind=app_list\n"
                "- 某个指标的口径、在哪张表、怎么算 → kind=metric_detail，target=指标名\n"
                "如果用户要的是**具体数值**（如「昨天各渠道花费是多少」），用 query_metric。"
            ),
            "parameters": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": list(VALID_KINDS),
                            "description": "要查哪一类信息",
                        },
                        "target": {
                            "type": "string",
                            "description": "表名或指标名。kind=table_fields / metric_detail 时必填",
                        },
                    },
                    "required": ["kind"],
            },
        }

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        kind = str(args.get("kind") or "").strip()
        target = str(args.get("target") or "").strip()
        kb = ctx.kb
        if kb is None:
            return ToolResult(ok=False, message="知识库未初始化", error_type=ERR_TOOL_FAILED)
        # 表结构 / 指标卡片改了要立刻反映在回答里，不能等重启
        kb = kb.snapshot()
        if kind not in VALID_KINDS:
            return ToolResult(
                ok=False,
                message=f"不认识的 kind：{kind!r}，可选 {'/'.join(VALID_KINDS)}",
                error_type=ERR_INVALID_CALL,
            )

        handler = {
            KIND_CATALOG: self._catalog,
            KIND_TABLES: self._tables,
            KIND_TABLE_FIELDS: self._table_fields,
            KIND_METRIC_LIST: self._metric_list,
            KIND_METRIC_DETAIL: self._metric_detail,
            KIND_APP_LIST: self._app_list,
        }[kind]
        result = handler(kb, target)
        # 这个工具产出的就是完整回答（表清单、字段表），直接交付，不让模型复述
        if result.ok:
            result.is_final = True
        return result

    # ---- 各类查询：纯本地读 ----

    def _catalog(self, kb: MetricCatalog, target: str) -> ToolResult:
        # 子调用失败时不能把错误文案当"表清单"拼进一个成功的结果里——
        # 那会让模型（和用户）以为知识库是空的，而真正的原因（缓存没同步）被吞掉了
        tables = self._tables(kb, "")
        metrics = self._metric_list(kb, "")
        if not tables.ok or not metrics.ok:
            failed = metrics if not metrics.ok else tables
            return ToolResult(
                ok=False, message=failed.message, error_type=ERR_TOOL_FAILED, data=failed.data
            )
        return ToolResult(
            ok=True,
            message=f"{metrics.message}\n\n{tables.message}",
            data={"metric_count": len(kb.cards), "table_count": len(kb.schema)},
        )

    def _tables(self, kb: MetricCatalog, target: str) -> ToolResult:
        if not kb.schema:
            return ToolResult(
                ok=False,
                message="表结构缓存是空的，先跑 sync_schema 同步",
                error_type=ERR_TOOL_FAILED,
            )
        lines = [f"{MODE_LABELS[kb.mode]}里共 {len(kb.schema)} 张表：", ""]
        for _name, schema in sorted(kb.schema.items()):
            parts = "、".join(f"{p.name}" for p in schema.partitions) or "无分区"
            comment = schema.comment or "（无表注释）"
            lines.append(f"- {schema.bare_name}（{len(schema.columns)} 字段，分区 {parts}）：{comment}")
        return ToolResult(ok=True, message="\n".join(lines), data={"tables": sorted(kb.schema)})

    def _table_fields(self, kb: MetricCatalog, target: str) -> ToolResult:
        if not target:
            return ToolResult(ok=False, message="要查哪张表？请给表名", error_type=ERR_INVALID_CALL)
        schema = _match_table(kb, target)
        if schema is None:
            return ToolResult(
                ok=False,
                message=(
                    f"{MODE_LABELS[kb.mode]}里没有表「{target}」。相近的有：{_suggest_tables(kb, target)}。"
                    f"如果确实需要这张表，先把它同步进当前模式"
                ),
                error_type=ERR_TOOL_FAILED,
            )
        lines = [f"{schema.name}（{len(schema.columns)} 个字段）", schema.comment, ""]
        parts = "、".join(f"{p.name}（{p.comment or '无注释'}）" for p in schema.partitions)
        lines.append(f"分区：{parts or '无分区'}")
        lines.append("")
        lines.append("| 字段 | 类型 | 注释 |")
        lines.append("|---|---|---|")
        for col in schema.columns:
            lines.append(f"| {col.name} | {col.type} | {col.comment or '⚠️ 缺注释'} |")
        missing = [c.name for c in schema.columns if not c.comment.strip()]
        if missing:
            lines.append("")
            lines.append(f"注意：{'、'.join(missing)} 这几个字段没有注释，取数时容易用错。")
        return ToolResult(
            ok=True,
            message="\n".join(lines),
            data={"table": schema.name, "column_count": len(schema.columns)},
        )

    def _app_list(self, kb: MetricCatalog, target: str) -> ToolResult:
        try:
            _column, entries = load_entities("app")
        except KnowledgeBaseError as error:
            return ToolResult(ok=False, message=str(error), error_type=ERR_TOOL_FAILED)
        if not entries:
            return ToolResult(ok=False, message="业务字典里还没有 app", error_type=ERR_TOOL_FAILED)

        def details(entry, *, package: bool) -> str:
            parts = []
            if entry.platform:
                parts.append(f"平台：{entry.platform}")
            if entry.app_id:
                parts.append(f"app_id：{entry.app_id}")
            if entry.byteplus_id:
                parts.append(f"byteplus_id：{entry.byteplus_id}")
            if package and entry.package:
                parts.append(f"包名：{entry.package}")
            return f"（{'；'.join(parts)}）" if parts else ""

        needle = (target or "").strip().lower()
        if needle:
            hits = [
                entry for entry in entries
                if needle in {entry.key.lower(), str(entry.value).lower()}
            ]
            if not hits:
                return ToolResult(
                    ok=False,
                    message=(
                        f"业务字典里没有 app「{target}」。"
                        f"appid/包名不在业务字典里；按 app 取数时用业务字典里的名称。"
                    ),
                    error_type=ERR_TOOL_FAILED,
                    data={"apps": [entry.key for entry in entries]},
                )
            lines = [f"业务字典里匹配「{target}」的 app：", ""]
            for entry in hits:
                lines.append(f"- {entry.key} → {entry.value}{details(entry, package=True)}")
            return ToolResult(
                ok=True,
                message="\n".join(lines),
                data={"apps": [entry.key for entry in hits]},
            )
        lines = [f"业务字典里有 {len(entries)} 个 app：", ""]
        for entry in entries:
            lines.append(f"- {entry.key}{details(entry, package=False)}")
        lines.append("")
        if any(entry.app_id or entry.package for entry in entries):
            lines.append("app_id/byteplus_id/包名来自维表快照；按 app 取数时直接用上面的名称。")
        else:
            lines.append("appid/包名不在业务字典里；按 app 取数时直接用上面的名称。")
        return ToolResult(
            ok=True,
            message="\n".join(lines),
            data={"apps": [entry.key for entry in entries]},
        )

    def _metric_list(self, kb: MetricCatalog, target: str) -> ToolResult:
        if not kb.cards:
            return ToolResult(
                ok=False, message=f"{MODE_LABELS[kb.mode]}里还没有指标卡片",
                error_type=ERR_TOOL_FAILED,
            )
        lines = [f"已录入 {len(kb.cards)} 个指标：", ""]
        # 262 个指标全量列出有 5k+ 字符，聊天窗口读不完；给前 30 个 + 网页目录。
        shown = kb.cards[:30]
        for card in shown:
            lines.append(f"- {card.metric}：{card.definition}（来源 {' + '.join(card.tables)}）")
        if len(kb.cards) > len(shown):
            lines.append(f"…其余 {len(kb.cards) - len(shown)} 个见网页「指标目录」。")
        lines.append("")
        lines.append("问某个指标的详细口径，用 kind=metric_detail。")
        return ToolResult(
            ok=True, message="\n".join(lines), data={"metrics": [c.qualified for c in kb.cards]}
        )

    def _metric_detail(self, kb: MetricCatalog, target: str) -> ToolResult:
        if not target:
            return ToolResult(ok=False, message="要查哪个指标？请给指标名", error_type=ERR_INVALID_CALL)
        card = _match_card(kb, target)
        if card is None:
            suggestions = metric_suggestions(kb.cards, target)
            hint = (
                "相近的已录入指标：" + "、".join(suggestions) + "。"
                if suggestions else "没有找到相近的已录入指标。"
            )
            return ToolResult(
                ok=False,
                message=(
                    f"{MODE_LABELS[kb.mode]}里没有指标「{target}」。{hint}"
                    f"完整目录见网页「指标目录」。"
                ),
                error_type=ERR_TOOL_FAILED,
            )
        lines = [
            f"{card.metric}",
            f"口径：{card.definition}",
            f"来源表：{' + '.join(card.tables)}（{card.layer} 层）",
            f"计算方式：{card.compute.expression}",
        ]
        if card.is_multi_table:
            for component in card.components:
                condition = f"，过滤 {' AND '.join(component.filters)}" if component.filters else ""
                lines.append(
                    f"  分量 {component.key} = {component.value}，来自 {component.table}{condition}"
                )
            join = card.join
            links = " + ".join(join.keys + join.extra_keys)
            lines.append(
                f"  关联：{'/'.join(card.components[i].key for i in range(len(card.components)))}"
                f" 按 {links} {'LEFT JOIN' if join.type == 'left' else join.type.upper() + ' JOIN'}"
                f"，{'先各自聚合再关联' if join.pre_aggregate else '明细关联后再聚合'}"
            )
        if card.compute.note:
            lines.append(f"说明：{card.compute.note.strip()}")
        if card.entity_columns:
            def describe(column) -> str:
                details = [column.desc] if column.desc else []
                if column.synonyms:
                    details.append("也叫 " + "/".join(column.synonyms))
                if column.values:
                    details.append("取值 " + "/".join(str(value) for value in column.values))
                if column.expression:
                    details.append("计算 " + column.expression)
                return f"{column.name}（{'；'.join(details)}）" if details else column.name

            lines.append("可拆维度：" + "、".join(describe(column) for column in card.entity_columns))
        if card.required_filters:
            lines.append(f"固定过滤：{'；'.join(card.required_filters)}")
        if card.refresh:
            lines.append(f"产出时间：{card.refresh}")
        if card.caveats:
            lines.append("")
            lines.append("注意：")
            lines.extend(f"- {c}" for c in card.caveats)
        return ToolResult(ok=True, message="\n".join(lines), data={"metric": card.qualified})
