"""固定版本的 Ossie 交换格式：官方校验、旧格式迁移和字段名解析。"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

import sqlglot
import yaml
from jsonschema import Draft202012Validator
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from src.vendor.apache_ossie.loading import UniqueKeyLoader, unique_json_object

VERSION = "0.3.0.dev0"
UPSTREAM_COMMIT = "e4f545a4fd6aef1a98a8438c22e550d67a992e06"
SCHEMA_PATH = Path(__file__).with_name("vendor") / "apache_ossie" / "ossie-schema.json"
_IDENTIFIER = re.compile(r"^[a-zA-Z_]\w*$")


def load_document(path: Path) -> dict:
    document = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeyLoader)
    if not isinstance(document, dict):
        raise ValueError("Ossie 文档必须是对象")
    _check_json(document)
    return document


def _check_json(document: dict) -> None:
    try:
        json.dumps(document, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError("Ossie 文档必须可表示为 JSON，不能包含日期对象、循环别名或非有限数值") from error


def extension(node: dict) -> dict:
    entries = [item for item in node.get("nonportable_extensions", []) if item["vendor_name"] == "QIULIWA"]
    if len(entries) > 1:
        raise ValueError("同一个节点只能声明一个 QIULIWA 扩展")
    return copy.deepcopy(entries[0]["data"]) if entries else {}


def set_extension(node: dict, data: dict) -> None:
    entries = [item for item in node.get("nonportable_extensions", []) if item["vendor_name"] != "QIULIWA"]
    node["nonportable_extensions"] = [*entries, {"vendor_name": "QIULIWA", "data": data}]


def expression(node: dict) -> str:
    value = node.get("expression", {})
    variants = {}
    for item in value.get("dialects", []):
        dialect = item["dialect"].upper()
        if dialect in variants:
            raise ValueError(f"重复的表达式方言：{dialect}")
        variants[dialect] = item["expression"]
    # 明确的执行引擎变体优先；便携形式的 sql 必须覆盖同名 OSSIE_SQL_2026 变体。
    for dialect, text in (
        ("MAXCOMPUTE", variants.get("MAXCOMPUTE")), ("OSSIE_SQL_2026", value.get("sql")),
        ("OSSIE_SQL_2026", variants.get("OSSIE_SQL_2026")), ("ANSI_SQL", variants.get("ANSI_SQL")),
        ("DATABRICKS", variants.get("DATABRICKS")),
    ):
        if isinstance(text, str) and text.strip():
            if dialect in ("OSSIE_SQL_2026", "ANSI_SQL"):
                return parse_expression(text, dialect="").sql(dialect="hive")
            return text.strip()
    raise ValueError(f"{node.get('name', '表达式')} 没有当前执行器支持的 SQL 方言")


@lru_cache(maxsize=2048)
def parse_expression(text: str, *, field: bool = False, dialect: str = "hive") -> exp.Expression:
    try:
        statements = sqlglot.parse(text, read=dialect)
    except (ParseError, TokenError) as error:
        raise ValueError("语义表达式不是有效的受限 SQL 表达式") from error
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("语义表达式只能有一个标量表达式")
    tree = statements[0]
    if tree.find(exp.Query, exp.DDL, exp.DML, exp.Command, exp.Window, exp.Placeholder, exp.Parameter):
        raise ValueError("当前语义表达式不支持子查询、语句、窗口函数或参数占位符")
    if isinstance(tree, exp.Alias) or tree.find(exp.Agg):
        raise ValueError("当前执行器不支持表达式别名或 AGG；不能当作完整的 Ossie 查询引擎使用")
    if field and tree.find(exp.AggFunc):
        raise ValueError("Ossie field 必须是行级表达式，不能包含聚合")
    for column in tree.find_all(exp.Column):
        if not all(
            isinstance(part, exp.Identifier) and _IDENTIFIER.fullmatch(part.name) for part in column.parts
        ):
            raise ValueError("当前执行器只支持普通字段标识符")
    return tree


def rewrite_columns(text: str, tree: exp.Expression, replace: Callable[[exp.Column], str]) -> str:
    """只替换 AST 确认的列引用，保留原表达式、字符串常量和运算顺序。"""
    changes = []
    for column in tree.find_all(exp.Column):
        parts = column.parts
        changes.append((parts[0].meta["start"], parts[-1].meta["end"] + 1, replace(column)))
    for start, end, value in sorted(changes, reverse=True):
        text = text[:start] + value + text[end:]
    return text


def resolve_metric(
    text: str, fields: dict[str, dict[str, str]], *, scope: str = "", default_dataset: str = "",
) -> tuple[str, set[str]]:
    tree = parse_expression(text)
    used = set()
    folded = {name.lower(): name for name in fields}

    def replace(column: exp.Column) -> str:
        if scope:
            dataset = scope
            if column.table:
                if column.table.lower() != "source" or len(column.parts) != 2:
                    raise ValueError("dataset-scoped 指标不能引用其他数据集")
                if "source" in fields[dataset]:
                    raise ValueError("字段 source 遮蔽了 source.column 引用")
                used.add(dataset)
                return column.name
        else:
            if len(column.parts) != 2 or column.table.lower() not in folded:
                raise ValueError("model-scoped 指标必须使用已声明的 dataset.field 引用")
            dataset = folded[column.table.lower()]
        used.add(dataset)
        value = fields[dataset].get(column.name.lower())
        if value is None:
            raise ValueError(f"{dataset} 未声明字段 {column.name}，不能直接引用源表列")
        return value if _IDENTIFIER.fullmatch(value) else f"({value})"

    resolved = rewrite_columns(text, tree, replace)
    if not used:
        if not (scope or default_dataset):
            raise ValueError("无字段的指标需要声明所属数据集，不能猜测 COUNT(*) 的来源")
        used.add(scope or default_dataset)
    return lower_aggregate_filters(resolved), used


def lower_aggregate_filters(text: str) -> str:
    """把标准 FILTER 降为条件聚合；保留不满足条件的分组，不能挪到 WHERE。"""
    tree = parse_expression(text)
    if not tree.find(exp.Filter):
        return text

    def lower(node: exp.Expression) -> exp.Expression:
        if not isinstance(node, exp.Filter):
            return node
        aggregate = node.this.copy()
        if not isinstance(aggregate, (exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max)):
            raise ValueError("当前执行器只支持 SUM/COUNT/AVG/MIN/MAX 的 FILTER")
        payload = aggregate.this
        distinct = isinstance(payload, exp.Distinct)
        if distinct:
            if len(payload.expressions) != 1:
                raise ValueError("FILTER 暂不支持多字段 DISTINCT")
            value = payload.expressions[0]
        else:
            value = exp.Literal.number(1) if isinstance(payload, exp.Star) else payload
        case = exp.Case(ifs=[exp.If(this=node.expression.this.copy(), true=value.copy())])
        aggregate.set("this", exp.Distinct(expressions=[case]) if distinct else case)
        return aggregate

    return tree.transform(lower).sql(dialect="hive")


def _unique(items: list[dict], label: str) -> None:
    names = [item["name"].casefold() for item in items]
    if len(names) != len(set(names)):
        raise ValueError(f"{label} 的 name 必须唯一（不区分大小写）")


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def validate_document(document: dict) -> None:
    _check_json(document)
    errors = list(_validator().iter_errors(document))
    if errors:
        error = errors[0]
        where = ".".join(str(item) for item in error.absolute_path) or "root"
        raise ValueError(f"Ossie {VERSION} schema 校验失败（{where}）：{error.message}")
    datasets = document["datasets"]
    _unique(datasets, "datasets")
    _unique(document.get("metrics", []), "model metrics")
    _unique(document.get("relationships", []), "relationships")
    names = {item["name"].casefold(): item for item in datasets}
    for dataset in datasets:
        declared = {field["name"].casefold() for field in dataset.get("fields", [])}
        _unique([*dataset.get("fields", []), *dataset.get("metrics", [])], dataset["name"])
        for key in [dataset.get("primary_key", []), *dataset.get("unique_keys", [])]:
            if any(name.casefold() not in declared for name in key):
                raise ValueError(f"{dataset['name']} 的主键/唯一键必须引用已声明的 field，而不是源表列")
    for relationship in document.get("relationships", []):
        left, right = relationship["from_columns"], relationship["to_columns"]
        if len(left) != len(right) or not left:
            raise ValueError("relationship 的两侧字段数量必须相同且非空")
        for side, columns in (("from", left), ("to", right)):
            dataset = names.get(relationship[side].casefold())
            declared = {field["name"].casefold() for field in dataset.get("fields", [])} if dataset else set()
            if dataset is None or any(column.casefold() not in declared for column in columns):
                raise ValueError(f"relationship {relationship['name']} 引用了未声明的数据集或 field")


def normalize_document(document: dict, *, base: dict | None = None) -> dict:
    """兼容项目曾使用的 0.2 开发快照；只迁移结构，不修改指标计算口径。"""
    _check_json(document)
    document = copy.deepcopy(document)
    legacy = document.get("version") == "0.2.0.dev0"
    if document.get("version") not in ("0.2.0.dev0", VERSION):
        raise ValueError(f"需要 version: {VERSION} 的单个 Ossie 文档，兼容旧 0.2.0.dev0 快照")
    if legacy:
        document["version"] = VERSION

        def upgrade(node):
            if isinstance(node, dict):
                if "custom_extensions" in node:
                    if "nonportable_extensions" in node:
                        raise ValueError("不能同时声明新旧 extension 字段")
                    node["nonportable_extensions"] = node.pop("custom_extensions")
                    for item in node["nonportable_extensions"]:
                        if isinstance(item["data"], str):
                            item["data"] = json.loads(item["data"], object_pairs_hook=unique_json_object)
                for value in node.values():
                    upgrade(value)
            elif isinstance(node, list):
                for value in node:
                    upgrade(value)

        upgrade(document)
    # 旧项目把可查询维度放在数据集扩展；迁入标准 fields，扩展只保留枚举与查询范围约束。
    _unique(document.get("datasets", []), "datasets")
    _unique(document.get("metrics", []), "model metrics")
    for dataset in document.get("datasets", []):
        _unique([*dataset.get("fields", []), *dataset.get("metrics", [])], dataset["name"])
        metadata = extension(dataset)
        if "dimensions" not in metadata:
            if legacy:
                metadata.setdefault("query_dimensions", [])
                set_extension(dataset, metadata)
            continue
        dimensions = metadata.pop("dimensions")
        fields = {field["name"]: field for field in dataset.get("fields", [])}
        metadata["query_dimensions"] = [item.get("name") or item.get("column") for item in dimensions]
        for item in dimensions:
            name = item.get("name") or item.get("column")
            if name not in fields and not item.get("expression"):
                reference = next((item for item in (base or {}).get("datasets", [])
                                  if item["name"] == dataset["name"]), {})
                declared = next(
                    (field for field in reference.get("fields", []) if field["name"] == name), None,
                )
                if declared is None:
                    raise ValueError(f"数据集 {dataset['name']} 的维度 {name} 不在字段里")
                fields[name] = copy.deepcopy(declared)
            field = fields.setdefault(name, {"name": name, "expression": {"sql": name}})
            if item.get("expression"):
                field["expression"] = {"dialects": [
                    {"dialect": "MAXCOMPUTE", "expression": item["expression"]},
                ]}
            field.setdefault("label", item.get("description", name))
            context = field.setdefault("ai_context", {})
            if isinstance(context, dict):
                context["synonyms"] = list(dict.fromkeys([
                    *context.get("synonyms", []), *item.get("synonyms", []),
                ]))
            if item.get("values"):
                set_extension(field, {**extension(field), "values": item["values"]})
        dataset["fields"] = list(fields.values())
        set_extension(dataset, metadata)
    if legacy:
        fields = {}
        definitions = [*(base or {}).get("datasets", []), *document.get("datasets", [])]
        for dataset in definitions:
            fields.setdefault(dataset["name"], set()).update(
                field["name"].lower() for field in dataset.get("fields", [])
            )
        for metric in document.get("metrics", []):
            metadata = extension(metric)
            dataset = metadata.get("dataset")
            if not dataset:
                components = metadata.get("components", [])
                if components:
                    sources = {item["source"]: item["name"] for item in definitions if "source" in item}
                    aggregates = {}
                    for component in components:
                        owner = sources[component["table"]]

                        def qualify_component(column: exp.Column, owner=owner) -> str:
                            if column.table or column.name.lower() not in fields[owner]:
                                raise ValueError("旧分量表达式必须引用本数据集的已声明字段")
                            return f"{owner}.{column.name}"

                        value = component["value"]
                        aggregates[component["key"]] = rewrite_columns(
                            value, parse_expression(value), qualify_component,
                        )

                    def expand_component(column: exp.Column, aggregates=aggregates) -> str:
                        if column.table:
                            return column.sql()
                        if column.name not in aggregates:
                            raise ValueError(f"旧多表指标引用了未知分量 {column.name}")
                        return "(" + aggregates[column.name] + ")"

                    text = expression(metric)
                    text = rewrite_columns(text, parse_expression(text), expand_component)
                    metric["expression"] = {"dialects": [{"dialect": "MAXCOMPUTE", "expression": text}]}
                continue
            text = expression(metric)

            def qualify(column: exp.Column, dataset=dataset, metric_name=metric["name"]) -> str:
                if column.table:
                    return column.sql()
                if column.name.lower() not in fields.get(dataset, set()):
                    raise ValueError(f"旧指标 {metric_name} 引用了未知字段 {column.name}")
                return f"{dataset}.{column.name}"

            text = rewrite_columns(text, parse_expression(text), qualify)
            metric["expression"] = {"dialects": [{"dialect": "MAXCOMPUTE", "expression": text}]}
    return document
