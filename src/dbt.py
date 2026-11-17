"""dbt 语义层模式：读 dbt 的 `semantic_models` + `metrics`，编译交给共用实现。

## 文件是什么

`knowledge/dbt/semantic_models.yml` 按 **dbt Semantic Layer 的写法**组织：一张物理表
一个 `semantic_model`（`dimensions` 描述可拆维度、`measures` 描述聚合、`entities`
描述关联键），指标写在 `metrics` 里用 `type: simple` 引用对应的 measure。由
`python -m src.dbt --export` 从现有语义模型生成，别手改。

## dbt 表达不了的部分

我们的指标是任意聚合 SQL（`sum(if(...))`、`sum(a)/count(1)`）。dbt 的 measure 只有
`agg` + `expr` 这个粒度，比率类指标要么拆成分子/分母两个 measure，要么用派生度量——
那是另一次建模工作。本版的处理：**指标口径放在 `metrics[].meta.qiuliwa.expression`**，
`measures` 里的 `agg`/`expr` 只做尽力镜像（能解析成 sum/count/count_distinct 的就写
对应形式，否则退回 sum），读文件的人能看懂形状，qiuliwa 编译时以 meta 为准。

多表指标（净营收、退款率）需要 dbt 的 join/派生度量建模，本模式暂不覆盖。

分区键、口径过滤、维度别名与枚举值同样放在 `meta.qiuliwa`。
"""

from __future__ import annotations

import argparse
import re
from functools import lru_cache
from pathlib import Path

import yaml

from src.cardfile import load_yaml
from src.config import ROOT
from src.cube import _trim
from src.ossie import (
    MODEL_PATH,
    SemanticKnowledgeBase,
    _VERSION,
    _expression,
    _extend,
    _extension,
)

DBT_PATH = ROOT / "knowledge" / "dbt" / "semantic_models.yml"

_SUM = re.compile(r"^sum\((.*)\)$", re.IGNORECASE | re.DOTALL)
_COUNT = re.compile(r"^count\(1\)$", re.IGNORECASE)
_COUNT_DISTINCT = re.compile(r"^count\(\s*distinct\s+(.*)\)$", re.IGNORECASE | re.DOTALL)


def _measure_shape(expression: str) -> tuple[str, str]:
    """尽力把聚合表达式映射成 dbt 的 (agg, expr)；映射不了就退回 sum + 完整表达式。"""
    text = " ".join(expression.split())
    match = _COUNT_DISTINCT.match(text)
    if match:
        return "count_distinct", match.group(1)
    if _COUNT.match(text):
        return "count", "1"
    match = _SUM.match(text)
    if match:
        return "sum", match.group(1)
    return "sum", f"({text})"


def export_dbt(document: dict, path: Path) -> int:
    """把内部文档写成 dbt semantic_models + metrics。返回写出的指标数。"""
    models, metric_entries = {}, {}
    for dataset in document["datasets"]:
        metadata = _extension(dataset)
        name = dataset["name"]
        columns = [
            {
                "name": field["name"],
                "type": (metadata.get("column_types") or {}).get(field["name"], "string"),
                "comment": field.get("description", ""),
            }
            for field in dataset.get("fields", [])
        ]
        partition_key = next((part.get("key", "pt") for part in metadata.get("partitions", [])), "pt")
        dimensions = []
        declared = {
            (item.get("name") or item.get("column")) for item in metadata.get("dimensions", [])
        }
        if partition_key not in declared:
            # dbt 的 `defaults.agg_time_dimension` 必须指向一个**真实存在的 time 维度**。
            # 之前只在卡片自己声明了 pt 时才生成，于是 50 个模型全都悬空引用 pt，
            # dbt 侧解析就过不去。这里无条件补上分区维度。
            dimensions.append({
                "name": partition_key,
                "type": "time",
                "expr": partition_key,
                "description": f"分区键（{partition_key}，yyyyMMdd 字符串；按它切日）",
                "type_params": {"time_granularity": "day"},
                "meta": {
                    "synonyms": [],
                    "values": [],
                    "computed": False,
                    "qiuliwa_partition": True,
                },
            })
        for item in metadata.get("dimensions", []):
            dimension_name = item.get("name") or item.get("column")
            expr = str(item.get("expression") or dimension_name)
            entry = {
                "name": dimension_name,
                "type": "categorical",
                "expr": expr,
                "description": item.get("description", ""),
                "meta": {
                    "synonyms": list(item.get("synonyms", [])),
                    "values": list(item.get("values", [])),
                    "computed": bool(item.get("expression")),
                },
            }
            if dimension_name == partition_key:
                entry["type"] = "time"
                entry["type_params"] = {"time_granularity": "day"}
            dimensions.append(entry)
        models[name] = {
            "name": name,
            "model": f"ref('{name}')",
            "description": dataset.get("description", ""),
            "defaults": {"agg_time_dimension": partition_key},
            "meta": {
                "qiuliwa": {
                    "source": dataset["source"],
                    "columns": columns,
                    "partitions": metadata.get("partitions", []),
                }
            },
            "entities": [],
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
        if dataset not in models:
            raise ValueError(f"指标 {metric['name']} 的数据集 {dataset!r} 不在文档里")
        expression = _expression(metric)
        agg, expr = _measure_shape(expression)
        models[dataset]["measures"].append(
            {
                "name": metric["name"],
                "agg": agg,
                "expr": expr,
                "description": metric.get("description", ""),
            }
        )
        metric_entries[metric["name"]] = {
            "name": metric["name"],
            "description": metric.get("description", ""),
            "type": "simple",
            "type_params": {"measure": metric["name"]},
            "meta": {
                "qiuliwa": {
                    "expression": expression,
                    "dataset": dataset,
                    "aliases": list((metric.get("ai_context") or {}).get("synonyms", [])),
                    "metadata": _trim(metadata),
                }
            },
        }
        written += 1

    for model in models.values():
        model["measures"].sort(key=lambda entry: entry["name"])

    header = (
        "# 由 `python -m src.dbt --export` 生成，别手改。\n"
        "# 指标口径以 metrics[].meta.qiuliwa.expression 为准；measures 的 agg/expr 是\n"
        "# 尽力镜像。多表指标（净营收、退款率）不在本文件里。\n"
    )
    body = yaml.safe_dump(
        {
            "semantic_models": [models[name] for name in sorted(models)],
            "metrics": [metric_entries[name] for name in sorted(metric_entries)],
        },
        allow_unicode=True,
        sort_keys=False,
        width=110,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + body, encoding="utf-8")
    return written


class DbtKnowledgeBase(SemanticKnowledgeBase):
    """dbt semantic_models / metrics 文件 → 内部文档。"""

    def __init__(self, path: Path = DBT_PATH):
        super().__init__(path=path)

    def _load_document(self) -> dict:
        data = load_yaml(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("semantic_models"), list):
            raise ValueError("dbt 模型需要 semantic_models 数组")
        if not isinstance(data.get("metrics"), list):
            raise ValueError("dbt 模型需要 metrics 数组")
        datasets = []
        for model in data["semantic_models"]:
            meta = (model.get("meta") or {}).get("qiuliwa") or {}
            columns = meta.get("columns")
            if not isinstance(columns, list) or not columns:
                raise ValueError(f"semantic_model {model.get('name')} 缺少 meta.qiuliwa.columns")
            source = meta.get("source")
            if not source:
                raise ValueError(f"semantic_model {model.get('name')} 缺少 meta.qiuliwa.source")
            dimensions = []
            for item in model.get("dimensions") or []:
                name = item.get("name")
                expr = str(item.get("expr") or "").strip() or name
                entry = {
                    "name": name,
                    "description": item.get("description", ""),
                    "synonyms": list((item.get("meta") or {}).get("synonyms", [])),
                    "values": list((item.get("meta") or {}).get("values", [])),
                }
                if expr and expr != name:
                    entry["expression"] = expr
                dimensions.append(entry)
            datasets.append(
                {
                    "name": model["name"],
                    "source": source,
                    "description": model.get("description", ""),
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
        metrics = []
        for metric in data["metrics"]:
            qiuliwa = (metric.get("meta") or {}).get("qiuliwa") or {}
            expression = qiuliwa.get("expression")
            if not expression:
                raise ValueError(f"指标 {metric.get('name')} 缺少 meta.qiuliwa.expression")
            metrics.append(
                {
                    "name": metric["name"],
                    "description": metric.get("description", ""),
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
            "description": "Sitin 语义层（dbt 格式）",
            "datasets": datasets,
            "relationships": [],
            "metrics": metrics,
        }


@lru_cache
def get_dbt_kb() -> DbtKnowledgeBase:
    return DbtKnowledgeBase()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="从现有语义模型导出 dbt semantic models")
    parser.add_argument("--export", type=Path, default=DBT_PATH)
    arguments = parser.parse_args()
    source = SemanticKnowledgeBase(MODEL_PATH)._load_document()
    count = export_dbt(source, arguments.export)
    print(f"已导出 dbt 模型：{arguments.export}（{count} 个单表指标）")
