"""把 mcs v0.18.3 的本地 OSI 0.2 导出映射到取数目录。"""

from __future__ import annotations

import argparse
import json
import logging
import re
import threading
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlglot import exp

from src.catalog import KnowledgeBaseError, MetricCatalog, normalize_name
from src.config import ROOT, get_settings
from src.models import (
    ColumnSchema, EntityColumn, MetricCard, PartitionSchema, PartitionSpec, TableSchema,
)
from src.ossie_format import lower_aggregate_filters, rewrite_columns
from src.sql_expression import parse_expression
from src.vendor.apache_ossie.loading import UniqueKeyLoader, unique_json_object

_IDENTIFIER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_SOURCE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*){1,2}")
RULES_NAME = "rules.yaml"
logger = logging.getLogger(__name__)


class MetricRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    aliases: list[str] = Field(default_factory=list)
    required_filters: list[str]  # 必须明确写出；空列表表示确认没有固定筛选。
    blocked_filters: dict[str, str] = Field(default_factory=dict)
    dimension_labels: dict[str, str] = Field(default_factory=dict)
    rolling_window: bool = False
    is_ratio: bool | None = None


class PartitionRule(PartitionSpec):
    key: str
    format: str
    timezone: str


class QueryRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    partitions: dict[str, PartitionRule]
    metrics: dict[str, MetricRules]


def _load_yaml(path: Path) -> dict:
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeyLoader)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 必须是 YAML 对象")
    return data


def _source_name(value: str) -> str:
    if not isinstance(value, str) or not _SOURCE.fullmatch(value):
        raise ValueError("来源必须是 MaxCompute 的 project.table 或 project.schema.table")
    parts = value.lower().split(".")
    # mcs 导出总带 schema；默认 schema 的两段写法也能在未开启 schema 的项目执行。
    if len(parts) == 3 and parts[1] == "default":
        parts.pop(1)
    return ".".join(parts)


def _sql(node: dict) -> str:
    variants = node["expression"]["dialects"]
    if len(variants) != 1 or variants[0]["dialect"] != "ANSI_SQL":
        raise ValueError("仅接受 mcs v0.18.3 导出的单一 SQL 表达式")
    text = variants[0]["expression"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("SQL 表达式必须是非空字符串")
    return text.strip()


def _field_metadata(node: dict) -> dict:
    entries = [item for item in node.get("custom_extensions", [])
               if item["vendor_name"] == "MAXCOMPUTE_SEMANTIC"]
    if not entries:
        return {}
    if len(entries) != 1:
        raise ValueError("同一字段不能重复声明 MAXCOMPUTE_SEMANTIC 扩展")
    metadata = json.loads(entries[0]["data"], object_pairs_hook=unique_json_object)
    if not isinstance(metadata, dict):
        raise ValueError("MAXCOMPUTE_SEMANTIC 字段扩展必须是 JSON 对象")
    return metadata


def _table(dataset: dict, source: str, partition: PartitionSpec) -> tuple[TableSchema, list[EntityColumn]]:
    try:
        ZoneInfo(partition.timezone)
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ValueError(f"{source} 的分区时区无效：{partition.timezone}") from error
    columns, dimensions, partitions, seen = {}, [], [], set()
    for field in dataset["fields"]:
        name = field["name"]
        if not _IDENTIFIER.fullmatch(name) or parse_expression(_sql(field), field=True) != exp.column(name):
            raise ValueError(f"{source} 的 {name} 不是 mcs 支持的同名物理字段")
        name = name.lower()
        if name in seen:
            raise ValueError(f"{source} 的字段重名：{name}")
        seen.add(name)
        metadata = _field_metadata(field)
        kind = metadata.get("physical_type")
        if not kind:
            # mcs 不导出未标注字段的类型。它们不能安全地用于筛选或计算。
            continue
        comment = field.get("description", "")
        columns[name] = ColumnSchema(name=name, type=kind, comment=comment)
        if metadata.get("is_partition") is True:
            partitions.append(name)
        elif metadata.get("semantic_role") == "dimension":
            dimensions.append(EntityColumn(name=name, type=kind, desc=comment))
    key = partition.key
    if partitions != [key] or columns[key].type.upper() != "STRING":
        raise ValueError(f"{source} 需要唯一的 STRING 日期分区 {key}，并在 mcs 导出中标记为分区")
    table = TableSchema(
        name=source, comment=dataset.get("ai_context", ""),
        columns=list(columns.values()),
        partitions=[PartitionSchema(name=key, type=columns[key].type)],
    )
    return table, dimensions


def _metric_expression(
    text: str, table: TableSchema, *, dataset: str, predicate: bool = False,
) -> str:
    tree = parse_expression(text, field=predicate)
    if any(node.comments for node in tree.walk()):
        raise ValueError("指标表达式和固定筛选中不能含 SQL 注释")
    if predicate:
        if not isinstance(tree.unnest(), (exp.Predicate, exp.Connector, exp.Not, exp.Boolean)):
            raise ValueError("固定筛选必须是 SQL 条件")
    elif not tree.find(exp.AggFunc):
        raise ValueError("指标必须包含聚合表达式")
    columns = {col.name for col in table.columns}
    source = table.name.split(".")
    physical = ".".join(source)
    qualifiers = {source[-1], dataset.lower(), physical}
    if len(source) == 2:
        qualifiers.update({f"{source[0]}.default.{source[1]}", f"{source[0]}__default.{source[1]}"})
    else:
        qualifiers.add(f"{source[0]}__{source[1]}.{source[2]}")

    def replace(column: exp.Column) -> str:
        qualifier = ".".join(part.name.lower() for part in column.parts[:-1])
        name = column.name.lower()
        if (qualifier and qualifier not in qualifiers) or name not in columns:
            raise ValueError(f"{column.sql()} 不是 {physical} 中已声明类型的字段")
        if not predicate and not column.find_ancestor(exp.AggFunc, exp.Filter):
            raise ValueError(f"指标表达式不能直接输出未聚合字段 {name}")
        return name

    resolved = rewrite_columns(text, tree, replace)
    return resolved if predicate else lower_aggregate_filters(resolved)


def _build_catalog(export: dict, rules: QueryRules) -> tuple[list[MetricCard], dict[str, TableSchema]]:
    models = export.get("semantic_model")
    if export.get("version") != "0.2.0.dev0" or not isinstance(models, list) or len(models) != 1:
        raise ValueError("需要 mcs profile export --osi 生成的单模型 OSI 0.2.0.dev0 文件")
    model, = models
    metrics, datasets = {}, {}
    names = set()
    for metric in model.get("metrics", []):
        name = metric["name"]
        if not _IDENTIFIER.fullmatch(name) or name != name.lower() or name in metrics:
            raise ValueError(f"指标名必须是唯一的小写标识符：{name}")
        metrics[name] = metric
    for dataset in model["datasets"]:
        source = _source_name(dataset["source"])
        dataset_name = dataset["name"]
        if source in datasets or not _IDENTIFIER.fullmatch(dataset_name) or dataset_name.lower() in names:
            raise ValueError(f"数据集重名或名称无效：{source}")
        names.add(dataset_name.lower())
        datasets[source] = dataset
    missing = rules.metrics.keys() - metrics.keys()
    if not rules.metrics:
        raise ValueError("rules.yaml 必须明确启用至少一个指标")
    if missing:
        raise ValueError("mcs 导出缺少已启用的指标：" + "、".join(sorted(missing)))
    partitions = {_source_name(source): spec for source, spec in rules.partitions.items()}
    if len(partitions) != len(rules.partitions):
        raise ValueError("同一张表不能重复声明分区")
    cards, schema, dimensions, aliases = [], {}, {}, dict.fromkeys(rules.metrics)
    for name, rule in rules.metrics.items():
        metric = metrics[name]
        source = _source_name(rule.source)
        if source not in datasets or source not in partitions:
            raise ValueError(f"{name} 的来源 {source} 必须同时出现在 mcs 导出和 rules.yaml 的分区声明中")
        dataset, spec = datasets[source], partitions[source]
        bare = source.rsplit(".", 1)[-1]
        if bare not in schema:
            schema[bare], dimensions[bare] = _table(dataset, source, spec)
        table = schema[bare]
        if table.name != source:
            raise ValueError(f"当前目录不能同时加载不同 schema 下的同名表 {bare}")
        if rule.dimension_labels.keys() - {item.name for item in dimensions[bare]}:
            raise ValueError(f"{name} 的 dimension_labels 必须指向 mcs 已声明的维度")
        if rule.blocked_filters.keys() - {item.name for item in table.columns}:
            raise ValueError(f"{name} 的 blocked_filters 必须指向 mcs 已声明类型的字段")
        for alias in rule.aliases:
            key = normalize_name(alias)
            if not key or (key in aliases and aliases[key] != name):
                raise ValueError(f"{name} 使用了空别名或已被占用的别名：{alias}")
            aliases[key] = name
        try:
            expression = _metric_expression(_sql(metric), table, dataset=dataset["name"])
            required = [
                _metric_expression(text, table, dataset=dataset["name"], predicate=True)
                for text in rule.required_filters
            ]
        except ValueError as error:
            raise ValueError(f"{name}：{error}") from error
        cards.append(MetricCard(
            metric=name, domain="maxcompute", aliases=rule.aliases,
            definition=metric.get("description") or name,
            source_table=source, layer="DWS" if bare.startswith("dws_") else "DWD",
            partition=spec, rolling_window=rule.rolling_window,
            compute={"expression": f"{expression} AS {name}", "note": metric.get("ai_context", ""),
                     "is_ratio": rule.is_ratio},
            entity_columns=[item.model_copy(update={"desc": rule.dimension_labels.get(item.name, item.desc)})
                            for item in dimensions[bare]],
            required_filters=required, blocked_filters=rule.blocked_filters,
        ))
    return cards, schema


class McsCatalog(MetricCatalog):
    def __init__(self, path: Path):
        self.path = Path(path)
        self.rules_path = self.path.with_name(RULES_NAME)
        self._lock = threading.Lock()
        self._stamp = ()
        super().__init__([], {}, mode="mcs")
        self.reloads = 0
        self.reload_failures = 0
        self._failed_stamp = None
        self.refresh_if_changed()

    def _files_stamp(self) -> tuple[tuple[int, int], ...]:
        info = [path.stat() for path in (self.path, self.rules_path)]
        return tuple((item.st_mtime_ns, item.st_size) for item in info)

    def refresh_if_changed(self) -> bool:
        # `_stamp == ()` 表示还没有成功加载过：构造时的首次失败必须抛出去
        # （配置错要在启动时就暴露）。已经有可用版本后，热更新失败只记日志、
        # 保留旧版继续服务——文件可能正写到一半，也可能是手改出了语法错误。
        with self._lock:
            stamp = None
            try:
                stamp = self._files_stamp()
                if stamp == self._stamp or stamp == self._failed_stamp:
                    return False
                export = _load_yaml(self.path)
                rules = QueryRules.model_validate(_load_yaml(self.rules_path))
                pair = _build_catalog(export, rules)
                if self._files_stamp() != stamp:
                    raise ValueError("语义包正在更新，请重试")
            except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError,
                    RecursionError) as error:
                detail = str(error)
                if isinstance(error, FileNotFoundError) and error.filename:
                    detail = f"缺少 {Path(error.filename).name}"
                elif isinstance(error, ValidationError):
                    first = error.errors(include_input=False)[0]
                    location = ".".join(map(str, first["loc"]))
                    detail = f"配置 {location} 无效：{first['msg']}"
                message = f"MaxCompute 本地语义包 {self.path.name} 无法加载：{detail}"
                if self._stamp == ():
                    raise KnowledgeBaseError(message) from error
                if stamp is not None:
                    self._failed_stamp = stamp
                self.reload_failures += 1
                level = logging.WARNING if self.reload_failures < 3 else logging.ERROR
                logger.log(
                    level,
                    "MaxCompute 语义包更新失败，继续使用已验证版本（第 %d 次）：%s "
                    "keyword=mcs_reload_failed",
                    self.reload_failures, message,
                )
                return False
            self._pair, self._stamp = pair, stamp
            self._failed_stamp = None
            self.reloads += 1
            self.reload_failures = 0
            logger.info(
                "MaxCompute 语义包已热更新 指标=%d 表=%d keyword=mcs_reloaded",
                len(self.cards), len(self.schema),
            )
            return True


_catalog_lock = threading.Lock()


@lru_cache(maxsize=1)
def _load_mcs_catalog(path: Path) -> McsCatalog:
    return McsCatalog(path)


def get_mcs_catalog() -> McsCatalog:
    with _catalog_lock:
        return _load_mcs_catalog(ROOT / get_settings().mcs_model_path)


def main() -> int:
    parser = argparse.ArgumentParser(description="离线校验 mcs OSI 导出和同目录的 rules.yaml")
    parser.add_argument("--model", type=Path, help="默认使用 QIULIWA_MCS_MODEL_PATH")
    args = parser.parse_args()
    try:
        catalog = McsCatalog(args.model) if args.model else get_mcs_catalog()
    except KnowledgeBaseError as error:
        parser.exit(1, f"{error}\n")
    print(f"MaxCompute 本地语义包：{len(catalog.cards)} 个指标，{len(catalog.schema)} 张表")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
