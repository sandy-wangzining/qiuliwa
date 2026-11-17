"""Cube 语义层模式：读 Cube schema（cubes / dimensions / measures），编译交给共用实现。

## 文件是什么

`knowledge/cube/cubes.yml` 是按 **Cube schema 的写法**组织的语义层：一张物理表一个
`cube`，列是 `dimensions`（物理列 `sql` 就是列名，计算维度写表达式），每个指标是一个
`measures` 条目。由 `python -m src.cube --export` 从现有语义模型（Ossie 的
`sitin.yaml` + `extra.yaml`）生成，别手改——改了下次导出会被覆盖。

## Cube 表达不了的部分

单表指标的聚合表达式是任意 SQL（`sum(if(...))`、`sum(a)/count(1)` 这类），Cube 的
`type: sum/count/...` 表达不了，所以统一声明成 `type: number`，`sql` 就是完整聚合
表达式——Cube 支持 `number` 度量接聚合表达式。而多表指标（净营收、退款率）需要
在 Cube 里建 join 或派生度量，本模式暂不建模，这些指标只在知识库 / Ossie 模式可选。

分区键（`pt`）、口径过滤（`required_filters`）、维度别名与枚举值这些 Cube 没有概念，
放在 `meta.qiuliwa` 里。**编译以 `meta.qiuliwa` 为准**：库里能跑出什么数，取决于它。

## 校验

转换出来的文档走的还是 `SemanticKnowledgeBase._read_model()`：数据集必须是物理表、
指标表达式引用的列必须存在、分区键必须在表里、口径过滤必须能认领。Cube 文件写错
不会变成一条乱跑的 SQL，而是加载期就报"语义模型无法加载"。
"""

from __future__ import annotations

import argparse
from functools import lru_cache
from pathlib import Path

import yaml

from src.config import ROOT
from src.ossie import (
    MODEL_PATH,
    SemanticKnowledgeBase,
    _VERSION,
    _expression,
    _extend,
    _extension,
)
from src.cardfile import load_yaml

CUBE_PATH = ROOT / "knowledge" / "cube" / "cubes.yml"


# 指标 metadata 里真正要被编译用到的键。caveats / upstream / reference_sql 这些
# 长篇说明留在 Markdown 卡片和 Ossie 快照里，不重复塞进 Cube/dbt 文件。
_KEPT_METADATA = frozenset(
    {
        "dataset",
        "partition",
        "entity_columns",
        "required_filters",
        "is_ratio",
        "compute_note",
        "domain",
        "layer",
        "rolling_window",
        "owner",
        "refresh",
    }
)


def _trim(metadata: dict) -> dict:
    return {key: value for key, value in metadata.items() if key in _KEPT_METADATA}


def _columns(dataset: dict) -> list[dict]:
    """数据集里的列清单：Cube 的 dimensions 只覆盖可拆的列，校验还需要全部列。"""
    metadata = _extension(dataset)
    types = metadata.get("column_types", {}) or {}
    return [
        {
            "name": field["name"],
            "type": types.get(field["name"], "string"),
            "comment": field.get("description", ""),
        }
        for field in dataset.get("fields", [])
    ]


def export_cube(document: dict, path: Path) -> int:
    """把内部文档写成 Cube schema。返回写出的指标数。

    多表指标跳过（见模块说明），单表指标按 `metadata.dataset` 挂到对应 cube 上。
    """
    datasets = {}
    for dataset in document["datasets"]:
        metadata = _extension(dataset)
        dimensions = []
        declared = {
            (item.get("name") or item.get("column")) for item in metadata.get("dimensions", [])
        }
        partition_key = next(
            (part.get("key", "pt") for part in metadata.get("partitions", [])), "pt"
        )
        if partition_key not in declared:
            # 分区列必须可被查询引用，否则 `timeDimensions` / `filters` 里的成员名不存在。
            # 它是 yyyymmdd 字符串，按 string 声明（不谎报成 time，避免 Cube 侧做日期解析）。
            dimensions.append({
                "name": partition_key,
                "sql": partition_key,
                "type": "string",
                "description": f"分区键（{partition_key}，yyyyMMdd 字符串）",
                "meta": {"synonyms": [], "values": [], "computed": False,
                         "qiuliwa_partition": True},
            })
        for item in metadata.get("dimensions", []):
            name = item.get("name") or item.get("column")
            sql = str(item.get("expression") or name)
            dimensions.append(
                {
                    "name": name,
                    "sql": sql,
                    "type": "string",
                    "description": item.get("description", ""),
                    "meta": {
                        "synonyms": list(item.get("synonyms", [])),
                        "values": list(item.get("values", [])),
                        "computed": bool(item.get("expression")),
                    },
                }
            )
        datasets[item_name(dataset)] = {
            "name": item_name(dataset),
            "sql_table": dataset["source"],
            "description": dataset.get("description", ""),
            "meta": {
                "qiuliwa": {
                    "columns": _columns(dataset),
                    "partitions": metadata.get("partitions", []),
                }
            },
            "dimensions": sorted(dimensions, key=lambda entry: entry["name"]),
            "measures": [],
        }

    skipped, written = [], 0
    for metric in document["metrics"]:
        metadata = _extension(metric)
        if metadata.get("components"):
            skipped.append(metric["name"])
            continue
        dataset = metadata.get("dataset")
        if dataset not in datasets:
            raise ValueError(f"指标 {metric['name']} 的数据集 {dataset!r} 不在文档里")
        datasets[dataset]["measures"].append(
            {
                "name": metric["name"],
                "description": metric.get("description", ""),
                # Cube 的聚合类型表达不了任意 SQL，这里统一用 number + 完整表达式。
                "type": "number",
                "sql": _expression(metric),
                "meta": {
                    "qiuliwa": {
                        "expression": _expression(metric),
                        "aliases": list((metric.get("ai_context") or {}).get("synonyms", [])),
                        "metadata": _trim(metadata),
                    }
                },
            }
        )
        written += 1

    for cube in datasets.values():
        cube["measures"].sort(key=lambda entry: entry["name"])

    header = (
        "# 由 `python -m src.cube --export` 生成，别手改。\n"
        "# 指标口径以每个 measure 的 meta.qiuliwa.expression 为准；type/number 只是\n"
        "# Cube 侧的声明形式。多表指标（净营收、退款率）不在本文件里。\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(
        {"cubes": [datasets[name] for name in sorted(datasets)]},
        allow_unicode=True,
        sort_keys=False,
        width=110,
    )
    path.write_text(header + body, encoding="utf-8")
    return written


def item_name(dataset: dict) -> str:
    return dataset["name"]


class CubeKnowledgeBase(SemanticKnowledgeBase):
    """Cube schema 文件 → 内部文档。"""

    def __init__(self, path: Path = CUBE_PATH):
        super().__init__(path=path)

    def _load_document(self) -> dict:
        data = load_yaml(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("cubes"), list):
            raise ValueError("Cube 模型需要 cubes 数组")
        datasets, metrics = [], []
        for cube in data["cubes"]:
            if not isinstance(cube, dict):
                raise ValueError("cubes 的每一项必须是对象")
            meta = (cube.get("meta") or {}).get("qiuliwa") or {}
            columns = meta.get("columns")
            if not isinstance(columns, list) or not columns:
                raise ValueError(f"cube {cube.get('name')} 缺少 meta.qiuliwa.columns")
            dimensions = []
            for item in cube.get("dimensions") or []:
                name = item.get("name")
                sql = str(item.get("sql") or "").strip() or name
                entry = {
                    "name": name,
                    "description": item.get("description", ""),
                    "synonyms": list((item.get("meta") or {}).get("synonyms", [])),
                    "values": list((item.get("meta") or {}).get("values", [])),
                }
                if sql and sql != name:
                    entry["expression"] = sql
                dimensions.append(entry)
            datasets.append(
                {
                    "name": cube["name"],
                    "source": cube.get("sql_table", ""),
                    "description": cube.get("description", ""),
                    "fields": [
                        {
                            "name": column["name"],
                            "description": column.get("comment", ""),
                            "expression": {
                                "dialects": [
                                    {"dialect": "ANSI_SQL", "expression": column["name"]},
                                ]
                            },
                        }
                        for column in columns
                    ],
                    "custom_extensions": _extend(
                        {
                            "column_types": {
                                column["name"]: column.get("type", "string") for column in columns
                            },
                            "partitions": meta.get("partitions", []),
                            "dimensions": dimensions,
                        }
                    ),
                }
            )
            for measure in cube.get("measures") or []:
                qiuliwa = (measure.get("meta") or {}).get("qiuliwa") or {}
                expression = qiuliwa.get("expression") or measure.get("sql")
                if not expression:
                    raise ValueError(f"度量 {measure.get('name')} 缺 expression")
                metrics.append(
                    {
                        "name": measure["name"],
                        "description": measure.get("description", ""),
                        "ai_context": {"synonyms": list(qiuliwa.get("aliases", []))},
                        "expression": {
                            "dialects": [
                                {"dialect": "DATABRICKS", "expression": expression},
                            ]
                        },
                        "custom_extensions": _extend(dict(qiuliwa.get("metadata") or {})),
                    }
                )
        return {
            "version": _VERSION,
            "name": "sitin",
            "description": "Sitin 语义层（Cube 格式）",
            "datasets": datasets,
            "relationships": [],
            "metrics": metrics,
        }


@lru_cache
def get_cube_kb() -> CubeKnowledgeBase:
    return CubeKnowledgeBase()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="从现有语义模型导出 Cube schema")
    parser.add_argument("--export", type=Path, default=CUBE_PATH)
    arguments = parser.parse_args()
    source = SemanticKnowledgeBase(MODEL_PATH)._load_document()
    count = export_cube(source, arguments.export)
    print(f"已导出 Cube 模型：{arguments.export}（{count} 个单表指标）")
