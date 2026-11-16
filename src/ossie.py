"""Ossie 语义模型接入：声明指标，模型只给查询参数，SQL 由代码编译。"""

from __future__ import annotations

import argparse
import json
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from src.cardfile import load_yaml
from src.config import ROOT
from src.entity import filter_fragments
from src.kb import KnowledgeBase, KnowledgeBaseError
from src.llm import complete_json
from src.models import ColumnSchema, MetricCard, PartitionSchema, TableSchema
from src.multitable import _qualify
from src.partition import render_card_filters, time_grain_sql
from src.guard import required_filter_fragments

MODEL_PATH = ROOT / "knowledge" / "ossie" / "sitin.yaml"
_IDENTIFIER = re.compile(r"^[a-zA-Z_]\w*$")
_SOURCE = re.compile(r"^[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*){0,2}$")
_OPS = Literal["=", "!=", ">", ">=", "<", "<=", "in", "not in", "like", "is null", "is not null"]
# 度量列上的比较条件很可能是针对聚合结果的（HAVING），误放成行级筛选会悄悄缩小
# SUM 的范围。原话明确说「单笔 / 每笔 / 明细」时才当成真正的明细筛选。
_ROW_LEVEL_HINT = re.compile(r"单笔|每笔|逐笔|明细|每一条|每条")
_MEASURE_COMPARISON_OPS = frozenset({">", ">=", "<", "<=", "!="})


class _Predicate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    column: str
    op: _OPS
    value: str | int | float | bool | list[str | int | float | bool] | None = None


class _Having(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    op: Literal["=", "!=", ">", ">=", "<", "<="]
    value: int | float


class QueryPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filters: list[_Predicate] = Field(default_factory=list, max_length=20)
    having: list[_Having] = Field(default_factory=list, max_length=10)
    order_by: Literal["metric", "time", "dimension"] = "metric"
    # 省略时按 order_by 取默认方向：时间趋势升序，排名降序。
    descending: bool | None = None
    limit: int | None = Field(default=None, ge=1, le=10000)
    unsupported: str = ""

    @field_validator("filters", "having", mode="before")
    @classmethod
    def _empty_lists(cls, value):
        return [] if value is None else value


def _expression(node: dict) -> str:
    for item in node.get("expression", {}).get("dialects", []):
        if item.get("dialect") in ("ANSI_SQL", "DATABRICKS", "OSSIE_SQL_2026"):
            text = item.get("expression")
            if isinstance(text, str) and text.strip():
                return text.strip()
    raise KnowledgeBaseError(f"Ossie 的 {node.get('name', '表达式')} 缺少受支持的 SQL 表达式")


def _extension(node: dict) -> dict:
    for extension in node.get("custom_extensions", []):
        if extension.get("vendor_name") == "QIULIWA":
            value = json.loads(extension["data"])
            if not isinstance(value, dict):
                raise ValueError("QIULIWA 扩展必须是 JSON 对象")
            return value
    return {}


def _extend(data: dict) -> list[dict]:
    return [{"vendor_name": "QIULIWA", "data": json.dumps(data, ensure_ascii=False)}]


def _bare_measure(expression: str) -> str:
    return re.sub(r"\s+AS\s+[a-zA-Z_]\w*\s*$", "", expression, flags=re.IGNORECASE)


def export_model(kb: KnowledgeBase, path: Path) -> None:
    """显式导出一次快照；运行 Ossie 查询时不读取 Markdown 指标卡片。"""
    datasets = []
    sources = {table.split(".")[-1]: table for card in kb.cards for table in card.tables}
    for _name, table in sorted(kb.schema.items()):
        datasets.append({
            "name": table.bare_name, "source": sources.get(table.bare_name, table.name),
            "description": table.comment,
            "fields": [
                {"name": column.name, "description": column.comment,
                 "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": column.name}]}}
                for column in table.columns
            ],
            "custom_extensions": _extend({
                "partitions": [part.model_dump() for part in table.partitions],
                "column_types": {column.name: column.type for column in table.columns},
            }),
        })
    metrics = []
    for card in kb.cards:
        expression = _bare_measure(card.compute.expression)
        metadata = card.model_dump(exclude={"metric", "aliases", "definition", "compute", "source_table"})
        metadata["compute_note"] = card.compute.note
        metadata["is_ratio"] = card.compute.is_ratio
        if card.is_multi_table:
            for component in sorted(card.components, key=lambda item: len(item.key), reverse=True):
                table = kb.table(component.table)
                aggregate = _qualify(
                    component.value, {c.name.lower() for c in table.columns}, table.bare_name,
                )
                expression = re.sub(
                    rf"\b{re.escape(component.key)}\b", lambda _, value=aggregate: value, expression,
                )
        else:
            table = kb.table(card.source_table)
            metadata["dataset"] = table.bare_name
            expression = _qualify(expression, {c.name.lower() for c in table.columns}, table.bare_name)
        metrics.append({
            "name": card.metric, "description": card.definition,
            "ai_context": {"synonyms": card.aliases},
            # 当前聚合子集与 Spark / MaxCompute 兼容，含 IF 时不谎报为 ANSI。
            "expression": {"dialects": [{"dialect": "DATABRICKS", "expression": expression}]},
            "custom_extensions": _extend(metadata),
        })
    document = {
        "version": "0.2.0.dev0", "name": "sitin", "description": "Sitin 自助取数语义模型",
        "datasets": datasets, "relationships": [], "metrics": metrics,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8",
    )


class OssieKnowledgeBase(KnowledgeBase):
    """把 Ossie 声明适配到共用的解析、护栏和呈现契约，SQL 编译走独立实现。"""

    def __init__(self, path: Path = MODEL_PATH):
        self.path = Path(path)
        try:
            self._model_stamp = self.path.stat().st_mtime_ns
        except OSError as error:
            raise KnowledgeBaseError(f"Ossie 模型 {self.path.name} 无法读取") from error
        cards, schema = self._read_model()
        super().__init__(cards=cards, schema=schema)

    def _read_model(self) -> tuple[list[MetricCard], dict[str, TableSchema]]:
        try:
            document = load_yaml(self.path.read_text(encoding="utf-8"))
            if not isinstance(document, dict) or document.get("version") != "0.2.0.dev0":
                raise ValueError("需要 version: 0.2.0.dev0 的单个 Ossie 模型文档")
            if not _IDENTIFIER.fullmatch(document.get("name", "")):
                raise ValueError("模型 name 必须是合法标识符")
            if document.get("relationships"):
                raise ValueError("当前接入仅支持独立数据集与声明了预聚合规则的多表指标")
            schema, datasets = {}, {}
            for dataset in document["datasets"]:
                name, source = dataset["name"], dataset["source"]
                if not _IDENTIFIER.fullmatch(name) or not _SOURCE.fullmatch(source):
                    raise ValueError("数据集必须引用物理表，不能使用任意 SQL source")
                bare = source.split(".")[-1]
                if name in datasets or bare in schema:
                    raise ValueError(f"重复的数据集或来源表：{name}")
                metadata = _extension(dataset)
                column_types = metadata.get("column_types", {})
                if not isinstance(column_types, dict):
                    raise ValueError(f"数据集 {name} 的 column_types 必须是对象")
                columns = []
                for field in dataset.get("fields", []):
                    if not _IDENTIFIER.fullmatch(field["name"]) or _expression(field) != field["name"]:
                        raise ValueError("当前接入的 field expression 必须是同名物理列")
                    columns.append(ColumnSchema(
                        name=field["name"],
                        type=column_types.get(field["name"], "string"),
                        comment=field.get("description", ""),
                    ))
                if len({c.name for c in columns}) != len(columns):
                    raise ValueError(f"数据集 {name} 有重复字段")
                schema[bare] = TableSchema(
                    name=source, comment=dataset.get("description", ""), columns=columns,
                    partitions=[PartitionSchema.model_validate(p) for p in metadata.get("partitions", [])],
                )
                datasets[name] = schema[bare]
            if not datasets or not document.get("metrics"):
                raise ValueError("模型需要非空的 datasets 和 metrics")
            cards = []
            for metric in document["metrics"]:
                if not isinstance(metric, dict) or not _IDENTIFIER.fullmatch(metric.get("name", "")):
                    raise ValueError("指标必须是带合法 name 标识符的对象")
                metadata = _extension(metric)
                expression = _expression(metric)
                components = metadata.get("components", [])
                if components:
                    aggregates = {}
                    for component in components:
                        table = schema[component["table"].split(".")[-1]]
                        if table.name != component["table"]:
                            raise ValueError("分量来源必须与数据集 source 一致")
                        dataset = next(key for key, value in datasets.items() if value is table)
                        aggregate = _qualify(
                            component["value"], {c.name.lower() for c in table.columns}, dataset,
                        )
                        if aggregate in aggregates:
                            raise ValueError("同源同表达式分量需要单独的逻辑数据集，当前接入暂不支持")
                        aggregates[aggregate] = component["key"]
                    for aggregate, key in sorted(
                        aggregates.items(), key=lambda item: len(item[0]), reverse=True,
                    ):
                        expression = expression.replace(aggregate, key)
                    # 只认 `别名.列名`，不能把 0.5 这类小数常量也判成未替换的限定引用。
                    if re.search(r"\b[A-Za-z_]\w*\.[A-Za-z_]\w*", expression):
                        raise ValueError(f"多表指标 {metric['name']} 的表达式与预聚合分量不一致")
                    source = ""
                else:
                    dataset = metadata.pop("dataset")
                    table = datasets[dataset]
                    source = table.name
                    expression = re.sub(rf"\b{re.escape(dataset)}\.", "", expression)
                note, ratio = metadata.pop("compute_note", ""), metadata.pop("is_ratio", None)
                context = metric.get("ai_context", {})
                aliases = context.get("synonyms", []) if isinstance(context, dict) else []
                cards.append(MetricCard(
                    **metadata, metric=metric["name"], aliases=aliases,
                    definition=metric.get("description", ""),
                    source_table=source, compute={"expression": expression, "note": note, "is_ratio": ratio},
                ))
            if len({card.metric for card in cards}) != len(cards):
                raise ValueError("模型中的指标名必须唯一")
            return cards, schema
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as error:
            # AttributeError：手工改过的模型把 expression / custom_extensions 写成了字符串
            # 之类的形状错误，也要报成"模型无法加载"，不能漏成 500。
            raise KnowledgeBaseError(f"Ossie 模型 {self.path.name} 无法加载：{error}") from error

    def refresh_if_changed(self) -> bool:
        try:
            stamp = self.path.stat().st_mtime_ns
        except OSError as error:
            raise KnowledgeBaseError(f"Ossie 模型 {self.path.name} 无法读取") from error
        if stamp == self._model_stamp:
            return False
        self._pair = self._read_model()
        self._model_stamp = stamp
        self.reloads += 1
        return True


@lru_cache
def get_ossie_kb() -> OssieKnowledgeBase:
    return OssieKnowledgeBase()


def _literal(value) -> str:
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)) and math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    raise ValueError("筛选值必须是有限数值、布尔值或字符串")


def compile_sql(
    question, ctx, intent, partition_clause, entity_filters, row_limit, llm, model, error_feedback="",
    *, columns: set[str],
):
    """模型返回受限参数；表、字段、聚合、分区和 SQL 结构均取自已验证的语义声明。"""
    allowed = columns - {ctx.card.partition.key} - set(entity_filters)
    schema = QueryPlan.model_json_schema()
    schema["$defs"]["_Predicate"]["properties"]["column"]["enum"] = sorted(allowed)
    prompt = (
        "上游已经确定并验证了指标、分组、实体和统计分区。这些是本轮权威条件。"
        "不要按你自己的当前日期重算昨天，也不要因为原话是追问就要求重新确认指标或日期。"
        "你的任务仅是补充尚未固定的额外筛选、排序、Top N；没有额外要求时输出默认参数即可。\n"
        f"用户原话：{question}\n额外筛选：{json.dumps(intent.filters, ensure_ascii=False)}\n"
        f"本轮指标：{ctx.card.metric}；固定分组：{ctx.dimensions}；时间粒度：{ctx.time_grains}\n"
        f"已确认口径：{ctx.card.definition}；聚合表达式：{ctx.card.compute.expression}\n"
        f"已固定分区：{partition_clause}；已固定实体：{json.dumps(entity_filters, ensure_ascii=False)}\n"
        "固定实体值为数组时表示任一值符合即可（IN），由代码处理，不得为数组元素再逐个添加等值筛选。\n"
        f"可筛选字段（只能选这些）：\n{ctx.columns_text}\n"
        f"允许额外筛选的字段：{sorted(allowed)}\n"
        "只输出 JSON 查询参数，没有额外要求时使用空筛选默认值：{\"filters\": [],"
        "\"having\":[],\"order_by\":\"metric\",\"descending\":null,"
        "\"limit\":null,\"unsupported\":\"\"}。\n"
        "filters 只放用户要求但尚未固定的行级筛选，不重复时间、实体或固定口径。多个条件按 AND，"
        "用户没有额外筛选时 filters 必须为空，不得自行缩小范围。"
        "原话明确列举维度值时也属于筛选，例如 ios和安卓分别多少必须 platform IN ('ios','android')，"
        "不能仅按平台分组并把 unknown 等其他值也返回。"
        "同一字段多个可选值使用 in / not in 数组。"
        "针对指标聚合结果的条件（如「支付金额超过200」）必须放 having；"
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
    if error_feedback:
        prompt += "\n上次错误，请修正参数：" + error_feedback
    try:
        plan = QueryPlan.model_validate(complete_json(
            llm, system="你把自然语言转为 Ossie 语义查询参数，只输出 JSON，不生成 SQL。",
            user=prompt, model=model, max_tokens=1200,
        ))
    except ValidationError as error:
        raise ValueError("Ossie 查询参数不符合受限查询结构，请明确筛选条件后重试") from error
    if plan.unsupported:
        raise ValueError("Ossie 需要明确查询条件：" + plan.unsupported)
    if plan.having and not intent.filters:
        raise ValueError("本轮未声明聚合筛选，Ossie 不会额外缩小结果范围，请重试。")
    if plan.filters and not intent.filters:
        raise ValueError("本轮未声明额外筛选，Ossie 不会自行缩小结果范围，请重试。")
    if intent.filters and not plan.filters and not plan.having:
        raise ValueError("Ossie 尚未完整解析本轮额外筛选，请明确筛选条件后重试。")
    measure = _bare_measure(ctx.card.compute.expression)
    measure_columns = {
        column for column in columns
        if re.search(rf"\b{re.escape(column)}\b", measure, re.IGNORECASE)
    }
    if not any(_ROW_LEVEL_HINT.search(item) for item in intent.filters):
        offending = [
            predicate.column for predicate in plan.filters
            if predicate.column in measure_columns and predicate.op in _MEASURE_COMPARISON_OPS
        ]
        if offending:
            raise ValueError(
                f"「{'、'.join(offending)}」是计算指标所用的明细列，直接比较会悄悄改变聚合口径。"
                "如果条件针对指标聚合结果（例如「支付金额超过200」），请放进 having；"
                "如果确实要筛选单笔明细，请在原话里写明「单笔」或「每笔」。"
            )
    conditions = [partition_clause, *required_filter_fragments(render_card_filters(
        ctx.card.required_filters, partition_clause,
    )), *filter_fragments(entity_filters)]
    for predicate in plan.filters:
        if predicate.column not in allowed:
            raise ValueError(f"Ossie 不允许筛选字段「{predicate.column}」或覆盖已固定的分区、实体")
        field, op, value = predicate.column, predicate.op, predicate.value
        if op in ("is null", "is not null"):
            conditions.append(f"{field} {op.upper()}")
        elif op in ("in", "not in"):
            if not isinstance(value, list) or not value:
                raise ValueError("IN 筛选需要非空的值列表")
            conditions.append(f"{field} {op.upper()} ({', '.join(_literal(item) for item in value)})")
        else:
            conditions.append(f"{field} {op.upper()} {_literal(value)}")
    grains = [time_grain_sql(grain, ctx.card.partition.key) for grain in ctx.time_grains]
    groups = [*ctx.dimensions, *(expression for expression, _ in grains)]
    projections = [*ctx.dimensions, *(f"{expression} AS {alias}" for expression, alias in grains)]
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
        if plan.order_by == "time" and grains:
            order, default_descending = [alias for _, alias in grains], False
        elif plan.order_by == "dimension" and ctx.dimensions:
            order, default_descending = ctx.dimensions, True
        else:
            order, default_descending = [ctx.card.metric], True
        descending = default_descending if plan.descending is None else plan.descending
        sql += "\nORDER BY " + ", ".join(
            f"{item} {'DESC' if descending else 'ASC'}" for item in order
        )
    return sql + f"\nLIMIT {min(plan.limit or row_limit, row_limit)}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="从现有指标卡片显式导出一次 Ossie 模型快照")
    parser.add_argument("--export", type=Path, required=True)
    arguments = parser.parse_args()
    export_model(KnowledgeBase(), arguments.export)
    print(f"已导出 Ossie 模型：{arguments.export}")
