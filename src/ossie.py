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
from src.multitable import _EXPRESSION_KEYWORDS, _qualify, validate_card
from src.partition import render_card_filters, time_grain_sql
from src.guard import mask_literals, required_filter_fragments

MODEL_PATH = ROOT / "knowledge" / "ossie" / "sitin.yaml"
# 内部文档的版本号。三种语义层格式（Ossie / Cube / dbt）转换后都用它。
_VERSION = "0.2.0.dev0"
# 手写的语义层增量：与导出的主模型同目录。重新导出主模型不会覆盖它。
OVERRIDES_NAME = "extra.yaml"
_IDENTIFIER = re.compile(r"^[a-zA-Z_]\w*$")
_SOURCE = re.compile(r"^[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*){0,2}$")
_OPS = Literal["=", "!=", ">", ">=", "<", "<=", "in", "not in", "like", "is null", "is not null"]
# 度量列上的比较条件很可能是针对聚合结果的（HAVING），误放成行级筛选会悄悄缩小
# SUM 的范围。原话明确说「单笔 / 每笔 / 明细」时才当成真正的明细筛选。
_ROW_LEVEL_HINT = re.compile(r"单笔|每笔|逐笔|明细|每一条|每条")
_MEASURE_COMPARISON_OPS = frozenset({">", ">=", "<", "<=", "!="})
# 数据集维度的初始语义。导出时写进数据集扩展，之后可直接改 YAML 维护。
_DIMENSION_SYNONYMS = {
    "app_name": ["产品", "应用", "app", "产品名称"],
    "platform": ["系统", "操作系统", "手机系统", "平台"],
    "product_type": ["商品类型", "产品类型", "付费类型"],
    "pay_source": ["支付来源", "来源"],
    "channel": ["支付渠道", "渠道"],
    "pay_method": ["支付方式", "付款方式"],
    "is_new_user": ["新老用户", "新老客", "新老客户", "用户类型"],
}
_DIMENSION_VALUES = {
    "platform": ["ios", "android", "unknown"],
    "product_type": ["subscription", "coin"],
    "pay_source": ["ios", "android", "unified"],
    "is_new_user": [0, 1],
}
# 表达式校验用：函数名后面带 `(`，不算字段；这些是 SQL 关键字 / 类型名 / 字面量。
_EXPRESSION_WORDS = {word.lower() for word in _EXPRESSION_KEYWORDS} | {
    "true", "false", "null", "year", "quarter", "month", "week", "day", "hour", "minute", "second",
}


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
            value = extension["data"]
            # 导出的模型用 JSON 字符串（Ossie 标准写法）；手写的增量文件允许直接写
            # YAML 对象，省掉一层转义。
            if isinstance(value, str):
                value = json.loads(value)
            if not isinstance(value, dict):
                raise ValueError("QIULIWA 扩展必须是 JSON 对象")
            return value
    return {}


def _extend(data: dict) -> list[dict]:
    return [{"vendor_name": "QIULIWA", "data": json.dumps(data, ensure_ascii=False)}]


def _bare_measure(expression: str) -> str:
    return re.sub(r"\s+AS\s+[a-zA-Z_]\w*\s*$", "", expression, flags=re.IGNORECASE)


def _merge_documents(base: dict, overlay: dict) -> dict:
    """把手写增量合并进导出快照：数据集维度追加/覆盖，指标新增/覆盖。

    主模型由 Markdown 卡片导出；知识库没有、但语义层能表达的维度和指标写在
    增量文件里，重新导出主模型不会丢。
    """
    if not isinstance(overlay, dict):
        raise ValueError("增量文件必须是对象")
    if overlay.get("version") != base.get("version"):
        raise ValueError("增量文件的 version 必须与主模型一致")
    if overlay.get("name") and overlay["name"] != base.get("name"):
        raise ValueError("增量文件的 name 必须与主模型一致")
    if overlay.get("relationships"):
        raise ValueError("增量文件不支持 relationships；跨表指标请用 components + join 声明")
    datasets = {item["name"]: item for item in base.get("datasets", [])}
    for patch in overlay.get("datasets", []):
        name = patch.get("name") if isinstance(patch, dict) else None
        if not name or name not in datasets:
            raise ValueError(f"增量文件引用了主模型里没有的数据集：{name}")
        target = datasets[name]
        target_metadata = _extension(target)
        patch_metadata = _extension(patch)
        dimensions = target_metadata.get("dimensions", [])
        overrides = {
            (item.get("name") or item.get("column")): item
            for item in patch_metadata.get("dimensions", [])
        }
        dimensions = [
            item for item in dimensions
            if (item.get("name") or item.get("column")) not in overrides
        ]
        dimensions.extend(overrides.values())
        target_metadata["dimensions"] = dimensions
        for key, value in patch_metadata.items():
            if key != "dimensions":
                target_metadata[key] = value
        for extension in target.get("custom_extensions", []):
            if extension.get("vendor_name") == "QIULIWA":
                extension["data"] = json.dumps(target_metadata, ensure_ascii=False)
                break
        else:
            target.setdefault("custom_extensions", []).append(_extend(target_metadata)[0])
    metrics = {item["name"]: item for item in base.get("metrics", [])}
    for metric in overlay.get("metrics", []):
        name = metric.get("name") if isinstance(metric, dict) else None
        if not name:
            raise ValueError("增量指标必须带 name")
        metrics[name] = metric
    document = dict(base)
    document["datasets"] = list(datasets.values())
    document["metrics"] = list(metrics.values())
    return document


def _dimension_seeds(kb: KnowledgeBase) -> dict[str, dict[str, dict]]:
    """每张表上被任一指标声明为可拆维度的列，带上别名与枚举取值。

    语义层按**数据集**描述维度，指标只声明自己允许用哪些列。同一列在多个
    卡片里出现时合并别名/取值，描述统一取表结构里的字段注释。
    """
    dimensions: dict[str, dict[str, dict]] = {}
    for card in kb.cards:
        for table_name in card.tables:
            bucket = dimensions.setdefault(table_name.split(".")[-1], {})
            for column in card.entity_columns:
                item = bucket.setdefault(column.name, {
                    "column": column.name,
                    "description": column.desc,
                    "synonyms": list(_DIMENSION_SYNONYMS.get(column.name, [])),
                    "values": list(_DIMENSION_VALUES.get(column.name, [])),
                })
                item["synonyms"] = list(dict.fromkeys([*item["synonyms"], *column.synonyms]))
                item["values"] = list(dict.fromkeys([*item["values"], *column.values]))
    return dimensions


def export_model(kb: KnowledgeBase, path: Path) -> None:
    """显式导出一次快照；运行 Ossie 查询时不读取 Markdown 指标卡片。"""
    datasets = []
    sources = {table.split(".")[-1]: table for card in kb.cards for table in card.tables}
    dimension_seeds = _dimension_seeds(kb)
    for _name, table in sorted(kb.schema.items()):
        columns_by_name = {column.name: column for column in table.columns}
        dimensions = []
        for name, dimension in sorted(dimension_seeds.get(table.bare_name, {}).items()):
            column = columns_by_name.get(name)
            if column is None:
                raise KnowledgeBaseError(
                    f"指标卡片把「{name}」声明成了 {table.bare_name} 的维度，但表结构里没有这一列"
                )
            dimensions.append({**dimension, "description": column.comment or dimension["description"]})
        extension = {
            "partitions": [part.model_dump() for part in table.partitions],
            "column_types": {column.name: column.type for column in table.columns},
        }
        if dimensions:
            extension["dimensions"] = dimensions
        datasets.append({
            "name": table.bare_name, "source": sources.get(table.bare_name, table.name),
            "description": table.comment,
            "fields": [
                {"name": column.name, "description": column.comment,
                 "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": column.name}]}}
                for column in table.columns
            ],
            "custom_extensions": _extend(extension),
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
        "version": _VERSION, "name": "sitin", "description": "Sitin 自助取数语义模型",
        "datasets": datasets, "relationships": [], "metrics": metrics,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8",
    )


def _read_dimensions(name: str, metadata: dict, columns: list[ColumnSchema]) -> dict[str, dict]:
    raw = metadata.get("dimensions", [])
    if not isinstance(raw, list):
        raise ValueError(f"数据集 {name} 的 dimensions 必须是数组")
    column_names = {column.name for column in columns}
    dimensions: dict[str, dict] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(f"数据集 {name} 的维度必须是对象")
        dimension_name = item.get("name") or item.get("column")
        if not _IDENTIFIER.fullmatch(dimension_name or ""):
            raise ValueError(f"数据集 {name} 的维度必须带合法 name 或 column")
        expression = str(item.get("expression") or "").strip()
        if expression:
            unknown = _expression_columns(expression) - {name.lower() for name in column_names}
            unknown -= _EXPRESSION_WORDS
            if unknown:
                raise ValueError(
                    f"数据集 {name} 的计算维度 {dimension_name} 引用了未知字段："
                    f"{'、'.join(sorted(unknown))}"
                )
        elif dimension_name not in column_names:
            raise ValueError(f"数据集 {name} 的维度 {dimension_name} 不在字段里")
        synonyms = item.get("synonyms", [])
        values = item.get("values", [])
        if not isinstance(synonyms, list) or not all(isinstance(value, str) for value in synonyms):
            raise ValueError(f"维度 {dimension_name} 的 synonyms 必须是字符串数组")
        if not isinstance(values, list) or any(isinstance(value, (list, dict)) for value in values):
            raise ValueError(f"维度 {dimension_name} 的 values 必须是标量数组")
        if dimension_name in dimensions:
            raise ValueError(f"数据集 {name} 的维度 {dimension_name} 重复")
        dimensions[dimension_name] = {
            **item, "name": dimension_name, "expression": expression,
        }
    return dimensions


def _merge_dimensions(
    metadata: dict, tables: list[TableSchema], dimensions_by_table: dict[str, dict[str, dict]],
    *, inherit: bool,
) -> None:
    """把数据集级维度语义合并到指标声明的可拆维度上。

    单表指标的 `inherit=True`：数据集声明的维度都可以拆，没在卡片里列出的
    （例如增量文件里的计算维度）会补进来。多表指标的产出维度由 join 决定，
    不能这样加。
    """
    available: dict[str, dict] = {}
    for table in tables:
        for name, dimension in dimensions_by_table.get(table.bare_name, {}).items():
            available.setdefault(name, dimension)
    columns = metadata.setdefault("entity_columns", [])
    if inherit:
        existing = {column.get("name") for column in columns}
        for name, dimension in available.items():
            if name in existing:
                continue
            columns.append({
                "name": name,
                "desc": dimension.get("description", ""),
                "synonyms": list(dimension.get("synonyms", [])),
                "values": list(dimension.get("values", [])),
                "expression": dimension.get("expression", ""),
            })
    for column in columns:
        dimension = available.get(column.get("name", ""))
        if dimension is None:
            continue
        if not column.get("desc"):
            column["desc"] = dimension.get("description", "")
        if dimension.get("expression"):
            column["expression"] = dimension["expression"]
        column["synonyms"] = list(dict.fromkeys([
            *column.get("synonyms", []), *dimension.get("synonyms", []),
        ]))
        column["values"] = list(dict.fromkeys([
            *column.get("values", []), *dimension.get("values", []),
        ]))


def _expression_columns(expression: str) -> set[str]:
    text = mask_literals(_bare_measure(expression))
    return {match.group(1).lower() for match in re.finditer(r"\b([A-Za-z_]\w*)\b(?!\s*\()", text)}


def _validate_filter_column(fragment: str, columns: set[str], label: str) -> None:
    match = re.match(
        r"\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)\s*"
        r"(?:=|!=|>=|<=|>|<|\bin\b|\bnot\b|\blike\b|\bis\b)",
        str(fragment), re.IGNORECASE,
    )
    if match and match.group(1).lower() not in columns:
        raise ValueError(f"{label}的口径过滤引用了未知字段 {match.group(1)}")


def _validate_metric(
    name: str, metadata: dict, expression: str, tables: list[TableSchema], is_multi: bool,
) -> None:
    columns_by_table = {table.bare_name: {c.name.lower() for c in table.columns} for table in tables}
    all_columns = set().union(*columns_by_table.values())
    partition_key = (metadata.get("partition") or {}).get("key", "pt").lower()
    for bare, columns in columns_by_table.items():
        if partition_key not in columns:
            raise ValueError(f"指标 {name} 的分区字段 {partition_key} 不在 {bare} 里")
    for column in metadata.get("entity_columns", []):
        column_expression = column.get("expression", "")
        if column_expression:
            unknown = _expression_columns(column_expression) - all_columns - _EXPRESSION_WORDS
            if unknown:
                raise ValueError(
                    f"指标 {name} 的计算维度 {column.get('name')} 引用了未知字段："
                    f"{'、'.join(sorted(unknown))}"
                )
        elif column.get("name", "").lower() not in all_columns:
            raise ValueError(f"指标 {name} 的维度 {column.get('name')} 不在来源表里")
    if is_multi:
        for component in metadata.get("components", []):
            table_columns = columns_by_table[component["table"].split(".")[-1]]
            for fragment in component.get("filters", []):
                _validate_filter_column(fragment, table_columns, f"指标 {name} 的分量")
        return
    unknown = _expression_columns(expression) - all_columns - _EXPRESSION_WORDS
    if unknown:
        raise ValueError(f"指标 {name} 的表达式引用了未知字段：{'、'.join(sorted(unknown))}")
    for fragment in metadata.get("required_filters", []):
        _validate_filter_column(fragment, all_columns, f"指标 {name}")


class SemanticKnowledgeBase(KnowledgeBase):
    """语义层基类：声明式模型 → 卡片/表结构 + 受限查询编译。

    目前三个模式共用它：Ossie（`sitin.yaml`）、Cube（`cubes.yml`）、dbt
    （`semantic_models.yml`）。差别只在**文件格式**——各自实现 `_load_document()`
    把原生格式转成这里统一的内部文档，之后的校验、维度归一、SQL 编译全是同一套，
    所以三个模式的口径与护栏强度天然一致。
    """

    def __init__(self, path: Path = MODEL_PATH):
        self.path = Path(path)
        self.overrides_path = self.path.with_name(OVERRIDES_NAME)
        self._model_stamp = self._model_files_stamp()
        cards, schema = self._read_model()
        super().__init__(cards=cards, schema=schema)

    def _model_files_stamp(self) -> tuple[int, int]:
        try:
            base = self.path.stat().st_mtime_ns
        except OSError as error:
            raise KnowledgeBaseError(f"语义模型 {self.path.name} 无法读取") from error
        try:
            overlay = self.overrides_path.stat().st_mtime_ns
        except OSError:
            overlay = 0
        return base, overlay

    def _load_document(self) -> dict:
        """读一份内部文档（version/name/datasets/metrics）。子类按各自格式实现。"""
        document = load_yaml(self.path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("version") != _VERSION:
            raise ValueError(f"需要 version: {_VERSION} 的单个语义模型文档")
        if self.overrides_path.exists():
            try:
                overlay = load_yaml(self.overrides_path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError) as error:
                raise ValueError(f"{self.overrides_path.name} 无法读取：{error}") from error
            document = _merge_documents(document, overlay)
        return document

    def _read_model(self) -> tuple[list[MetricCard], dict[str, TableSchema]]:
        try:
            document = self._load_document()
            if not _IDENTIFIER.fullmatch(document.get("name", "")):
                raise ValueError("模型 name 必须是合法标识符")
            if document.get("relationships"):
                raise ValueError("当前接入仅支持独立数据集与声明了预聚合规则的多表指标")
            schema, datasets, dimensions_by_table = {}, {}, {}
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
                dimensions_by_table[bare] = _read_dimensions(name, metadata, columns)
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
                    card_tables = [
                        schema[component["table"].split(".")[-1]] for component in components
                    ]
                else:
                    dataset = metadata.pop("dataset")
                    table = datasets[dataset]
                    source = table.name
                    expression = re.sub(rf"\b{re.escape(dataset)}\.", "", expression)
                    card_tables = [table]
                _merge_dimensions(
                    metadata, card_tables, dimensions_by_table, inherit=not components,
                )
                _validate_metric(metric["name"], metadata, expression, card_tables, bool(components))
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
            validation_kb = KnowledgeBase(cards=cards, schema=schema)
            for card in cards:
                if not card.is_multi_table:
                    continue
                try:
                    problems = validate_card(card, validation_kb)
                except KnowledgeBaseError as error:
                    raise ValueError(str(error)) from error
                if problems:
                    raise ValueError(
                        f"多表指标 {card.metric} 的声明不完整：{'；'.join(problems)}"
                    )
            return cards, schema
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as error:
            # AttributeError：手工改过的模型把 expression / custom_extensions 写成了字符串
            # 之类的形状错误，也要报成"模型无法加载"，不能漏成 500。
            raise KnowledgeBaseError(f"语义模型 {self.path.name} 无法加载：{error}") from error

    def refresh_if_changed(self) -> bool:
        stamp = self._model_files_stamp()
        if stamp == self._model_stamp:
            return False
        self._pair = self._read_model()
        self._model_stamp = stamp
        self.reloads += 1
        return True


class OssieKnowledgeBase(SemanticKnowledgeBase):
    """Ossie 格式（`knowledge/ossie/sitin.yaml` + `extra.yaml`）。

    格式转换由基类的 `_load_document()` 完成——Ossie 的原生结构几乎就是内部文档，
    只多一层 `custom_extensions` 的 QIULIWA 扩展。
    """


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


def compile_sql(
    question, ctx, intent, partition_clause, entity_filters, row_limit, llm, model, error_feedback="",
    *, columns: set[str],
):
    """模型返回受限参数；表、字段、聚合、分区和 SQL 结构均取自已验证的语义声明。"""
    dimension_expressions = {
        column.name: column.expression
        for column in ctx.card.entity_columns if column.expression
    }
    allowed = (
        set(columns) | set(dimension_expressions)
    ) - {ctx.card.partition.key} - set(entity_filters)
    domains = {
        column.name: column.values
        for column in ctx.card.entity_columns
        if column.values and column.name in allowed
    }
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
        "枚举字段取值（只能用这些；大小写按声明归一）："
        + json.dumps(domains, ensure_ascii=False) + "\n"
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
            conditions.append(f"{field} {op.upper()} ({', '.join(_literal(item) for item in value)})")
            continue
        if domain and value is not None:
            value = _match_domain_value(field, value, domain)
        conditions.append(f"{field} {op.upper()} {_literal(value)}")
    grains = [time_grain_sql(grain, ctx.card.partition.key) for grain in ctx.time_grains]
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
