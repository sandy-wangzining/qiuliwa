"""Ossie 语义模型接入：声明指标，模型只给查询参数，SQL 由代码编译。"""

from __future__ import annotations

import argparse
import logging
import re
import threading
from collections import Counter
from functools import lru_cache
from pathlib import Path

import yaml
from sqlglot import exp

from src.catalog import KnowledgeBaseError, MetricCatalog
from src.config import OSSIE_MODEL_PATH, ROOT, get_settings, load_settings
from src.models import ColumnSchema, MetricCard, PartitionSchema, TableSchema
from src.ossie_format import (
    VERSION, expression as _expression, extension as _extension, load_document, normalize_document,
    resolve_metric, set_extension, validate_document,
)
from src.multitable import _EXPRESSION_KEYWORDS, _qualify, validate_card
from src.guard import mask_literals
from src.sql_expression import bare_measure, parse_expression

MODEL_PATH = OSSIE_MODEL_PATH
logger = logging.getLogger(__name__)

# 手写的语义层增量：与导出的主模型同目录。重新导出主模型不会覆盖它。
OVERRIDES_NAME = "extra.yaml"
_IDENTIFIER = re.compile(r"^[a-zA-Z_]\w*$")
_SOURCE = re.compile(r"^[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*){0,2}$")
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


def _extend(data: dict) -> list[dict]:
    return [{"vendor_name": "QIULIWA", "data": data}]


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
    if set(overlay) - {"version", "name", "description", "ai_context", "datasets", "metrics",
                       "relationships", "nonportable_extensions"}:
        raise ValueError("增量文件含有不支持的顶层属性")
    if overlay.get("relationships"):
        raise ValueError("增量文件不支持 relationships；跨表指标请用 components + join 声明")
    datasets = {item["name"]: item for item in base.get("datasets", [])}
    for collection in ("datasets", "metrics"):
        names = [item["name"].casefold() for item in overlay.get(collection, [])]
        if len(names) != len(set(names)):
            raise ValueError(f"增量文件的 {collection} 名称重复")
    for patch in overlay.get("datasets", []):
        name = patch.get("name") if isinstance(patch, dict) else None
        if not name or name not in datasets:
            raise ValueError(f"增量文件引用了主模型里没有的数据集：{name}")
        allowed_keys = {"name", "source", "fields", "metrics", "nonportable_extensions",
                        "description", "ai_context", "primary_key", "unique_keys"}
        if set(patch) - allowed_keys:
            raise ValueError(f"数据集增量有不支持的属性：{sorted(set(patch) - allowed_keys)}")
        target = datasets[name]
        target_metadata = _extension(target)
        patch_metadata = _extension(patch)
        for collection in ("fields", "metrics"):
            values = {item["name"]: item for item in target.get(collection, [])}
            values.update({item["name"]: item for item in patch.get(collection, [])})
            if values:
                target[collection] = list(values.values())
        if "source" in patch and patch["source"] != target["source"]:
            raise ValueError("增量文件不能替换数据集物理来源")
        for key in ("description", "ai_context", "primary_key", "unique_keys"):
            if key in patch:
                target[key] = patch[key]
        target.setdefault("nonportable_extensions", []).extend(
            item for item in patch.get("nonportable_extensions", []) if item["vendor_name"] != "QIULIWA"
        )
        for key, value in patch_metadata.items():
            if key == "query_dimensions":
                target_metadata[key] = list(dict.fromkeys([*target_metadata.get(key, []), *value]))
            else:
                target_metadata[key] = value
        set_extension(target, target_metadata)
    metrics = {item["name"]: item for item in base.get("metrics", [])}
    for metric in overlay.get("metrics", []):
        name = metric.get("name") if isinstance(metric, dict) else None
        if not name:
            raise ValueError("增量指标必须带 name")
        metrics[name] = metric
    document = dict(base)
    document["datasets"] = list(datasets.values())
    document["metrics"] = list(metrics.values())
    if "ai_context" in overlay:
        document["ai_context"] = overlay["ai_context"]
    if overlay.get("nonportable_extensions"):
        document["nonportable_extensions"] = [
            *document.get("nonportable_extensions", []), *overlay["nonportable_extensions"],
        ]
    return document


def _dimension_seeds(kb: MetricCatalog) -> dict[str, dict[str, dict]]:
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


def export_model(kb: MetricCatalog, path: Path) -> None:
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
            # 空列表也要显式写：官方模型里缺失 query_dimensions 表示"全部字段可拆"，
            # 导出的快照必须把"这张表没有可拆维度"钉死成空列表，不能靠缺失表达。
            "dimensions": dimensions,
        }
        datasets.append({
            "name": table.bare_name, "source": sources.get(table.bare_name, table.name),
            "description": table.comment,
            "fields": [
                {"name": column.name, "description": column.comment,
                 "datatype": _logical_type(column.type),
                 "expression": {"sql": column.name},
                 **({"dimension": {"is_time": True}}
                    if any(part.name == column.name for part in table.partitions) else {})}
                for column in table.columns
            ],
            "nonportable_extensions": _extend(extension),
        })
    metrics = []
    for card in kb.cards:
        expression = bare_measure(card.compute.expression)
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
            "expression": {"dialects": [{"dialect": "MAXCOMPUTE", "expression": expression}]},
            "nonportable_extensions": _extend(metadata),
        })
    document = {
        "version": VERSION, "name": "sitin", "description": "Sitin 自助取数语义模型",
        "datasets": datasets, "relationships": [], "metrics": metrics,
    }
    document = normalize_document(document)
    validate_document(document)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8",
    )


def _logical_type(physical: str) -> str:
    kind = re.split(r"[<(]", physical.lower(), maxsplit=1)[0]
    if kind in ("tinyint", "smallint", "int", "bigint"):
        return "Integer"
    return {
        "string": "String", "varchar": "String", "char": "String", "boolean": "Boolean",
        "decimal": "Decimal", "float": "Float", "double": "Float", "date": "Date",
        "timestamp": "DateTime", "datetime": "DateTime",
    }.get(kind, "Opaque")


_PHYSICAL_TYPES = {
    "Integer": "bigint", "String": "string", "Decimal": "decimal", "Float": "double",
    "Boolean": "boolean", "Date": "date", "Time": "string", "DateTime": "timestamp",
    "DateTimeTz": "timestamp", "Opaque": "string",
}


def _read_fields(dataset: dict, metadata: dict) -> tuple[list[ColumnSchema], dict[str, str]]:
    column_types = metadata.get("column_types", {})
    if not isinstance(column_types, dict):
        raise ValueError(f"数据集 {dataset['name']} 的 column_types 必须是对象")
    columns = {name: ColumnSchema(name=name, type=kind) for name, kind in column_types.items()}
    physical_names = {name.casefold(): name for name in columns}
    if len(physical_names) != len(columns):
        raise ValueError("物理字段名称不能仅大小写不同")
    fields = {}
    for field in dataset.get("fields", []):
        if not _IDENTIFIER.fullmatch(field["name"]):
            raise ValueError("当前执行器的 field name 必须是普通标识符")
        text = _expression(field)
        tree = parse_expression(text, field=True)
        for column in tree.find_all(exp.Column):
            if column.table:
                raise ValueError("field expression 只能读取源表列，不能引用其他 field 或 dataset")
            if column_types and column.name.casefold() not in physical_names:
                raise ValueError(f"数据集 {dataset['name']} 的字段表达式引用了未知字段 {column.name}")
            physical = physical_names.setdefault(column.name.casefold(), column.name)
            columns.setdefault(physical, ColumnSchema(
                name=physical, type=_PHYSICAL_TYPES.get(field.get("datatype"), "string"),
                comment=field.get("description", ""),
            ))
            if text.casefold() == column.name.casefold():
                columns[physical].comment = field.get("description", "")
        fields[field["name"].lower()] = text
    return list(columns.values()), fields


def _read_dimensions(name: str, metadata: dict, fields: list[dict]) -> dict[str, dict]:
    # 官方 0.3.0 模型没有 query_dimensions 概念：字段本身就是可查询维度。
    # 导出的快照由 `export_model` **无条件**写 `dimensions`（空列表也写），
    # 所以「缺失 = 全部字段」不会再把 user_id/经纬度/度量列漏成可拆维度；
    # 这里保留官方语义，避免把手写模型的所有维度都封死。
    allowed = metadata.get("query_dimensions")
    if allowed is not None and (
        not isinstance(allowed, list) or any(not isinstance(value, str) for value in allowed)
    ):
        raise ValueError(f"数据集 {name} 的 query_dimensions 必须是字段名数组")
    if allowed is not None and set(allowed) - {field["name"] for field in fields}:
        raise ValueError(f"数据集 {name} 的查询维度必须引用已声明 field")
    dimensions: dict[str, dict] = {}
    for field in fields:
        dimension_name = field["name"]
        if allowed is not None and dimension_name not in allowed:
            continue
        context = field.get("ai_context", {})
        synonyms = context.get("synonyms", []) if isinstance(context, dict) else []
        values = _extension(field).get("values", [])
        if not isinstance(values, list) or any(isinstance(value, (list, dict)) for value in values):
            raise ValueError(f"维度 {dimension_name} 的 values 必须是标量数组")
        text = _expression(field)
        dimensions[dimension_name] = {
            "name": dimension_name, "description": field.get("label") or field.get("description", ""),
            "synonyms": list(dict.fromkeys([*synonyms, *([field['label']] if field.get('label') else [])])),
            "values": values, "expression": text if text != dimension_name else "",
            "type": _PHYSICAL_TYPES.get(field.get("datatype"), metadata.get("column_types", {}).get(
                dimension_name, "string",
            )),
            "is_time": field.get("dimension", {}).get(
                "is_time", field.get("datatype") in ("Date", "Time", "DateTime", "DateTimeTz"),
            ),
        }
    return dimensions


def _merge_dimensions(
    metadata: dict, tables: list[TableSchema], dimensions_by_table: dict[str, dict[str, dict]],
    *, inherit: bool,
) -> None:
    """把数据集级维度语义合并到指标声明的可拆维度上。

    单表指标的 `inherit=True`：卡片显式声明了 `entity_columns` 时只补数据集里的
    **计算维度**（增量文件里的 amount_band/pay_hour 这类表达式维度）；未声明
    `entity_columns` 的增量指标才继承数据集声明的全部维度。多表指标的产出维度
    由 join 决定，不能这样加。
    """
    available: dict[str, dict] = {}
    for table in tables:
        for name, dimension in dimensions_by_table.get(table.bare_name, {}).items():
            available.setdefault(name, dimension)
    declared = "entity_columns" in metadata
    columns = metadata.setdefault("entity_columns", [])
    if inherit:
        existing = {column.get("name") for column in columns}
        for name, dimension in available.items():
            if name in existing:
                continue
            if declared and not dimension.get("expression"):
                continue
            columns.append({
                "name": name,
                "desc": dimension.get("description", ""),
                "synonyms": list(dimension.get("synonyms", [])),
                "values": list(dimension.get("values", [])),
                "expression": dimension.get("expression", ""),
                "type": dimension.get("type", "string"),
                "is_time": dimension.get("is_time", False),
            })
    for column in columns:
        dimension = available.get(column.get("name", ""))
        if dimension is None:
            continue
        if not column.get("desc"):
            column["desc"] = dimension.get("description", "")
        if dimension.get("expression"):
            column["expression"] = dimension["expression"]
        column["type"] = dimension.get("type", "string")
        column["is_time"] = dimension.get("is_time", False)
        column["synonyms"] = list(dict.fromkeys([
            *column.get("synonyms", []), *dimension.get("synonyms", []),
        ]))
        column["values"] = list(dict.fromkeys([
            *column.get("values", []), *dimension.get("values", []),
        ]))


def _expression_columns(expression: str) -> set[str]:
    text = mask_literals(bare_measure(expression))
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


class OssieKnowledgeBase(MetricCatalog):
    """把独立的 Ossie 模型映射到共用指标目录。"""

    def __init__(self, path: Path = MODEL_PATH):
        self.path = Path(path)
        self.overrides_path = self.path.with_name(OVERRIDES_NAME)
        self._reload_lock = threading.Lock()
        self._model_stamp = self._model_files_stamp()
        self.document, cards, schema = self._read_version(self._model_stamp)
        super().__init__(cards, schema, mode="ossie")
        self.reloads = 0
        self.reload_failures = 0
        self._failed_stamp = None

    def _model_files_stamp(self) -> tuple[tuple[int, int], tuple[int, int] | None]:
        def stamp(path: Path) -> tuple[int, int]:
            info = path.stat()
            return info.st_mtime_ns, info.st_size

        try:
            base = stamp(self.path)
            try:
                overlay = stamp(self.overrides_path)
            except FileNotFoundError:
                overlay = None
        except OSError as error:
            raise KnowledgeBaseError(
                f"Ossie 模型文件 {self.path.name} 或 {OVERRIDES_NAME} 无法读取"
            ) from error
        return base, overlay

    def _read_version(
        self, stamp: tuple[tuple[int, int], tuple[int, int] | None],
    ) -> tuple[dict, list[MetricCard], dict[str, TableSchema]]:
        result = self._read_model(has_overlay=stamp[1] is not None)
        if self._model_files_stamp() != stamp:
            raise KnowledgeBaseError("Ossie 模型正在更新，请重试")
        return result

    def _read_model(self, *, has_overlay: bool) -> tuple[dict, list[MetricCard], dict[str, TableSchema]]:
        try:
            document = normalize_document(load_document(self.path))
            validate_document(document)
            if has_overlay:
                try:
                    overlay = normalize_document(load_document(self.overrides_path), base=document)
                except (OSError, yaml.YAMLError) as error:
                    raise ValueError(f"{self.overrides_path.name} 无法读取：{error}") from error
                document = _merge_documents(document, overlay)
            validate_document(document)
            if not _IDENTIFIER.fullmatch(document.get("name", "")):
                raise ValueError("模型 name 必须是合法标识符")
            if document.get("relationships"):
                raise ValueError("当前接入仅支持独立数据集与声明了预聚合规则的多表指标")
            schema, datasets, dimensions_by_table, field_expressions, dataset_definitions = {}, {}, {}, {}, {}
            for dataset in document["datasets"]:
                name, source = dataset["name"], dataset["source"]
                if not _IDENTIFIER.fullmatch(name) or not _SOURCE.fullmatch(source):
                    raise ValueError("数据集必须引用物理表，不能使用任意 SQL source")
                bare = source.split(".")[-1]
                if name in datasets or bare in schema:
                    raise ValueError(f"重复的数据集或来源表：{name}")
                metadata = _extension(dataset)
                columns, field_expressions[name] = _read_fields(dataset, metadata)
                dimensions_by_table[bare] = _read_dimensions(name, metadata, dataset.get("fields", []))
                schema[bare] = TableSchema(
                    name=source, comment=dataset.get("description", ""), columns=columns,
                    partitions=[PartitionSchema.model_validate(p) for p in metadata.get("partitions", [])],
                )
                datasets[name] = schema[bare]
                dataset_definitions[name] = dataset
            metric_entries = [(metric, "") for metric in document.get("metrics", [])]
            metric_entries.extend(
                (metric, dataset["name"]) for dataset in document["datasets"]
                for metric in dataset.get("metrics", [])
            )
            if not datasets or not metric_entries:
                raise ValueError("模型需要非空的 datasets 和 metrics")
            counts = Counter(metric["name"].lower() for metric, _ in metric_entries)
            cards = []
            for metric, scope in metric_entries:
                if not isinstance(metric, dict) or not _IDENTIFIER.fullmatch(metric.get("name", "")):
                    raise ValueError("指标必须是带合法 name 标识符的对象")
                metadata = _extension(metric)
                expression = _expression(metric)
                parse_expression(expression)
                components = metadata.get("components", [])
                if components:
                    if scope:
                        raise ValueError("dataset-scoped 指标不能声明跨数据集分量")
                    resolve_metric(expression, field_expressions)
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
                    expected = metadata.pop("dataset", "")
                    expression, used = resolve_metric(
                        expression, field_expressions, scope=scope, default_dataset=expected,
                    )
                    if len(used) != 1:
                        raise ValueError(
                            "跨数据集指标需要已验证的预聚合 components + join，当前不支持自由关联"
                        )
                    dataset = next(iter(used))
                    if expected and expected != dataset:
                        raise ValueError("指标标准字段引用与 QIULIWA 声明的数据集不一致")
                    table = datasets[dataset]
                    source = table.name
                    card_tables = [table]
                    if "partition" not in metadata:
                        partition = _extension(dataset_definitions[dataset]).get("partition")
                        if not partition or not partition.get("timezone"):
                            raise ValueError(f"数据集 {dataset} 缺少执行所需的分区和时区声明")
                        metadata["partition"] = partition
                metadata.setdefault("domain", document["name"])
                metadata.setdefault("layer", "DWS" if card_tables[0].bare_name.startswith("dws_") else "DWD")
                _merge_dimensions(
                    metadata, card_tables, dimensions_by_table, inherit=not components,
                )
                _validate_metric(metric["name"], metadata, expression, card_tables, bool(components))
                note, ratio = metadata.pop("compute_note", ""), metadata.pop("is_ratio", None)
                context = metric.get("ai_context", {})
                aliases = context.get("synonyms", []) if isinstance(context, dict) else []
                if scope:
                    aliases = [*aliases, f"{scope}.{metric['name']}"]
                notes = [note]
                contexts = [document, metric]
                if not components:
                    contexts.extend(dataset_definitions[table_name] for table_name in used)
                for node in contexts:
                    context = node.get("ai_context", {})
                    notes.append(context.get("instructions", "") if isinstance(context, dict) else context)
                    if isinstance(context, dict):
                        notes.extend(context.get("examples", []))
                note = "\n".join(part for part in notes if part)
                metric_name = (
                    f"{scope}__{metric['name']}"
                    if scope and counts[metric['name'].lower()] > 1 else metric["name"]
                )
                cards.append(MetricCard(
                    **metadata, metric=metric_name, aliases=aliases,
                    definition=metric.get("description", ""),
                    source_table=source, compute={"expression": expression, "note": note, "is_ratio": ratio},
                ))
            if len({card.metric for card in cards}) != len(cards):
                raise ValueError("模型中的指标名必须唯一")
            validation_kb = MetricCatalog(cards, schema, mode="ossie")
            for card in cards:
                if not card.is_multi_table:
                    continue
                try:
                    problems = validate_card(card, validation_kb, include_references=False)
                except KnowledgeBaseError as error:
                    raise ValueError(str(error)) from error
                if problems:
                    raise ValueError(
                        f"多表指标 {card.metric} 的声明不完整：{'；'.join(problems)}"
                    )
            return document, cards, schema
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as error:
            # AttributeError：手工改过的模型把 expression / nonportable_extensions 写成了字符串
            # 之类的形状错误，也要报成"模型无法加载"，不能漏成 500。
            raise KnowledgeBaseError(f"Ossie 模型 {self.path.name} 无法加载：{error}") from error

    def refresh_if_changed(self) -> bool:
        # 热更新失败不能把已在服务的模型一起弄丢：文件可能正被写到一半，
        # 也可能是手改出了语法错误。保留上一份**已验证**的 _pair/_stamp，
        # snapshot() 继续服务旧版；构造时的首次加载仍然 fail-fast（见 __init__）。
        with self._reload_lock:
            stamp = None
            try:
                stamp = self._model_files_stamp()
                if stamp == self._model_stamp or stamp == self._failed_stamp:
                    return False
                document, cards, schema = self._read_version(stamp)
            except (KnowledgeBaseError, OSError, TypeError, ValueError) as error:
                if stamp is not None:
                    self._failed_stamp = stamp
                self.reload_failures += 1
                level = logging.WARNING if self.reload_failures < 3 else logging.ERROR
                logger.log(
                    level,
                    "Ossie 模型更新失败，继续使用已验证版本（第 %d 次）：%s keyword=ossie_reload_failed",
                    self.reload_failures, error,
                )
                return False
            self.document = document
            self._pair = cards, schema
            self._model_stamp = stamp
            self._failed_stamp = None
            self.reloads += 1
            self.reload_failures = 0
            logger.info(
                "Ossie 模型已热更新 指标=%d 数据集=%d keyword=ossie_reloaded",
                len(cards), len(schema),
            )
            return True


_ossie_load_lock = threading.Lock()


@lru_cache(maxsize=1)
def _load_ossie_kb(path: Path) -> OssieKnowledgeBase:
    return OssieKnowledgeBase(path)


def get_ossie_kb() -> OssieKnowledgeBase:
    with _ossie_load_lock:
        return _load_ossie_kb(ROOT / get_settings().ossie_model_path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="校验、迁移和导出 Ossie 语义模型")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--export", type=Path, help="从 Markdown 卡片导出新的标准模型")
    action.add_argument("--validate", action="store_true", help="校验模型格式与当前执行器的全部约束")
    action.add_argument("--dump", type=Path, help="导出已合并增量的标准模型，保留独立维护的指标")
    parser.add_argument("--model", type=Path, help="完整主模型路径，默认取配置的 Ossie 模型")
    arguments = parser.parse_args()
    if arguments.export:
        from src.kb import KnowledgeBase

        export_model(KnowledgeBase(), arguments.export)
        print(f"已导出 Ossie {VERSION} 模型：{arguments.export}")
    else:
        model_path = arguments.model or ROOT / load_settings().ossie_model_path
        model = OssieKnowledgeBase(model_path)
        if arguments.dump:
            arguments.dump.parent.mkdir(parents=True, exist_ok=True)
            arguments.dump.write_text(
                yaml.safe_dump(model.document, allow_unicode=True, sort_keys=False, width=110),
                encoding="utf-8",
            )
            print(f"已导出合并模型：{arguments.dump}")
        else:
            print(f"Ossie {VERSION} 校验通过：{len(model.cards)} 个指标，{len(model.schema)} 个数据集")
