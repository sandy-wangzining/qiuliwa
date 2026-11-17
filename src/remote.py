"""Cube / dbt 语义层的**远程调用**：语义查询发给对方服务算，本地不拼 SQL。

两个模式的产物是"语义查询"，不是 SQL：

- **Cube**：`POST {CUBE_API_URL}/cubejs-api/v1/load`，body `{"query": {...}}`，
  `measures` / `dimensions` / `timeDimensions` / `filters` 用 Cube 的成员名。
- **dbt**：GraphQL `createQuery` 拿 `queryId`，轮询 `query` 到 `SUCCESSFUL`，
  再取 `jsonResult(encoded: false)`。

## 为什么不再自己编译

自己拼 SQL 只能证明"语义层文件写得对"，证明不了对方服务真的这么算。这两个模式存在的
意义就是**跟治理层对齐**：口径由 Cube/dbt 的模型定义，数由它们的执行引擎出。

## 未配置时

`get_cube_client()` / `get_dbt_client()` 返回 None，调用方必须**明确拒绝**，
不能退回本地编译——两条路径出来的数字来源不同，静默切换等于换了口径还不告诉人。
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

import pandas as pd

from src.config import get_settings
from src.models import MetricCard


class RemoteSemanticError(RuntimeError):
    """远程语义层调用失败（未配置、HTTP 错误、查询失败、结果无法解析）。"""


@dataclass
class RemoteResult:
    rows: pd.DataFrame
    #: 真正发出去的语义查询，原样回显给用户看（等价于"最后一版 SQL"那一栏）
    payload: str
    #: 对方返回的 query id / 耗时等，进审计
    detail: str = ""


def _post(url: str, body: dict, headers: dict[str, str], timeout: float) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:400]
        raise RemoteSemanticError(f"HTTP {error.code}：{detail}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RemoteSemanticError(f"连不上语义层服务：{error}") from error
    try:
        return json.loads(payload)
    except json.JSONDecodeError as error:
        raise RemoteSemanticError(f"语义层返回的不是 JSON：{payload[:200]}") from error


# ---------------------------------------------------------------------------
# Cube
# ---------------------------------------------------------------------------


def cube_configured() -> bool:
    settings = get_settings()
    return bool(settings.cube_api_url and settings.cube_api_token)


def cube_query(
    card: MetricCard,
    *,
    dimensions: list[str],
    partition_key: str,
    p_start: str,
    p_end: str,
    entity_filters: dict[str, str | list[str]],
    limit: int,
    time_grain: str = "",
) -> dict:
    """把一次取数翻译成 Cube 的 query 对象。

    member 名前缀用**表名**（我们的 Cube 文件里 cube 名就是表名），指标名就是 measure。
    ``pt`` 在我们的语义层里是字符串日分区，Cube 侧当时间维度用 `dateRange` 传，
    粒度按用户要的粒度给（不指定就不分组）。
    """
    cube = card.source_table.split(".")[-1]
    query: dict[str, Any] = {
        "measures": [f"{cube}.{card.metric}"],
        "dimensions": [f"{cube}.{name}" for name in dimensions],
        "limit": limit,
    }
    if partition_key and time_grain:
        # 只有要按时间粒度分组时才用 timeDimensions——它要求该成员是日期类型；
        # 我们的 pt 是 yyyymmdd 字符串，所以仅在显式要粒度时才交给 Cube 去解析。
        query["timeDimensions"] = [{
            "dimension": f"{cube}.{partition_key}",
            "dateRange": [p_start, p_end],
            "granularity": time_grain,
        }]
    filters = []
    for column, value in entity_filters.items():
        # Cube 的 `equals` 配多个 values 就是 IN 语义，不需要单独判断单值/多值。
        filters.append({
            "member": f"{cube}.{column}",
            "operator": "equals",
            "values": [value] if isinstance(value, str) else [str(item) for item in value],
        })
    if partition_key and not time_grain and p_start and p_end:
        # 按分区过滤用 `in` 枚举，而不是 dateRange：pt 是字符串，交给 Cube 做日期解析
        # 在不同数据源上行为不一致。超过一年的区间退回 dateRange（枚举太长）。
        partitions = _date_range(p_start, p_end)
        if partitions:
            filters.append({
                "member": f"{cube}.{partition_key}", "operator": "in", "values": partitions,
            })
        else:
            query["timeDimensions"] = [{
                "dimension": f"{cube}.{partition_key}", "dateRange": [p_start, p_end],
            }]
    for fragment in card.required_filters:
        parsed = _parse_simple_filter(fragment)
        if parsed is not None:
            column, value = parsed
            filters.append({"member": f"{cube}.{column}", "operator": "equals", "values": [value]})
    if filters:
        query["filters"] = filters
    return query


def _date_range(p_start: str, p_end: str, cap: int = 366) -> list[str]:
    """`20261101`~`20261116` → 逐日分区号列表；解析不了或区间过长返回空。"""
    from datetime import date, timedelta

    def parse(text: str) -> date | None:
        text = str(text)
        if len(text) != 8 or not text.isdigit():
            return None
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))

    start, end = parse(p_start), parse(p_end)
    if start is None or end is None or end < start:
        return []
    days = (end - start).days + 1
    if days > cap:
        return []
    return [(start + timedelta(days=offset)).strftime("%Y%m%d") for offset in range(days)]


def _parse_simple_filter(fragment: str) -> tuple[str, str] | None:
    """把 `dry_run = FALSE` / `status = 'PAID'` 这类**最简口径过滤**转成 (列, 值)。

    括号说明先剥掉；`IN (...)` 这类复合条件不猜——猜错就是把口径改窄了，
    宁可漏一条过滤也不要编一条。漏掉的会是空实现：Cube 侧照它的模型算。
    """
    text = str(fragment).split("（")[0].split("(")[0].strip().rstrip(";")
    if "=" not in text or "!=" in text or ">" in text or "<" in text:
        return None
    column, _, value = text.partition("=")
    column = column.strip().split(".")[-1]
    value = value.strip().strip("'\"")
    if not column or not value or " " in column:
        return None
    return column, value


class CubeClient:
    def __init__(self, base_url: str, token: str, timeout: float = 60):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def load(self, query: dict) -> RemoteResult:
        body = {"query": query, "queryType": "regular"}
        payload = _post(
            f"{self.base_url}/cubejs-api/v1/load",
            body,
            {"Authorization": self.token},
            self.timeout,
        )
        if payload.get("error"):
            raise RemoteSemanticError(f"Cube 查询失败：{payload['error']}")
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise RemoteSemanticError(f"Cube 返回里没有 data 数组：{str(payload)[:200]}")
        frame = pd.DataFrame(rows)
        # Cube 的列名是 `cube.member`（`dwd_trade_payment_di.payment_amount`），
        # 展示与图表都按裸名走，这里统一去掉前缀。
        frame.columns = [str(column).rsplit(".", 1)[-1] for column in frame.columns]
        return RemoteResult(rows=frame, payload=json.dumps(body, ensure_ascii=False, indent=2))


def get_cube_client() -> CubeClient | None:
    settings = get_settings()
    if not (settings.cube_api_url and settings.cube_api_token):
        return None
    return CubeClient(
        settings.cube_api_url, settings.cube_api_token, settings.semantic_http_timeout_seconds
    )


# ---------------------------------------------------------------------------
# dbt Semantic Layer（GraphQL）
# ---------------------------------------------------------------------------

_CREATE_QUERY = """
mutation CreateQuery($environmentId: BigInt!, $metrics: [MetricInput!]!, $groupBy: [GroupByInput!],
                     $where: [WhereFilterInput!], $orderBy: [OrderByInput!], $limit: Int) {
  createQuery(environmentId: $environmentId, metrics: $metrics, groupBy: $groupBy,
              where: $where, orderBy: $orderBy, limit: $limit) {
    queryId
  }
}
"""

_FETCH_QUERY = """
query FetchQuery($environmentId: BigInt!, $queryId: String!) {
  query(environmentId: $environmentId, queryId: $queryId) {
    status
    error
    totalPages
    jsonResult(encoded: false)
  }
}
"""

_GRAIN = {"day": "DAY", "week": "WEEK", "month": "MONTH", "quarter": "QUARTER", "year": "YEAR"}


def dbt_configured() -> bool:
    settings = get_settings()
    return bool(settings.dbt_sl_url and settings.dbt_sl_token and settings.dbt_environment_id)


def dbt_query(
    card: MetricCard,
    *,
    dimensions: list[str],
    partition_key: str,
    p_start: str,
    p_end: str,
    entity_filters: dict[str, str | list[str]],
    limit: int,
    time_grain: str = "",
) -> dict:
    """把一次取数翻译成 dbt 的 createQuery 变量。

    dbt 的成员名是**模型里声明的维度名**（与我们生成的 semantic_models 一致）；
    时间维度统一用 `metric_time`，筛选走 `Dimension()` / `TimeDimension()` 模板。
    """
    group_by: list[dict] = [{"name": name} for name in dimensions]
    if partition_key:
        entry: dict[str, Any] = {"name": "metric_time"}
        if time_grain:
            entry["grain"] = _GRAIN.get(time_grain, time_grain.upper())
        group_by.append(entry)
    where: list[dict] = []
    if partition_key:
        # pt 是 yyyymmdd 字符串：用 Dimension 做字符串区间比较，不逼对方把 time 维度
        # 转成日期类型（TimeDimension 会要求 grain，且对字符串分区不成立）。
        where.append({"sql": (
            f"{{{{ Dimension('{partition_key}') }}}} between "
            f"'{p_start}' and '{p_end}'"
        )})
    for column, value in entity_filters.items():
        values = [value] if isinstance(value, str) else list(value)
        joined = ", ".join(f"'{item}'" for item in values)
        where.append({"sql": f"{{{{ Dimension('{column}') }}}} in ({joined})"})
    for fragment in card.required_filters:
        parsed = _parse_simple_filter(fragment)
        if parsed is not None:
            column, value = parsed
            where.append({"sql": f"{{{{ Dimension('{column}') }}}} = '{value}'"})
    variables: dict[str, Any] = {
        "metrics": [{"name": card.metric}],
        "groupBy": group_by or None,
        "where": where or None,
        "limit": limit,
    }
    return variables


def _iso(partition: str) -> str:
    """`20261116` → `2026-11-16`。dbt 的时间维度是日期，不是我们的字符串分区。"""
    text = str(partition)
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


class DbtClient:
    def __init__(self, url: str, token: str, environment_id: str, timeout: float = 60):
        self.url = url
        self.token = token
        self.environment_id = environment_id
        self.timeout = timeout

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def _graphql(self, query: str, variables: dict) -> dict:
        payload = _post(
            self.url,
            {"query": query, "variables": variables},
            self._headers,
            self.timeout,
        )
        if payload.get("errors"):
            message = "; ".join(str(item.get("message")) for item in payload["errors"])
            raise RemoteSemanticError(f"dbt 语义层报错：{message}")
        return payload.get("data") or {}

    def query(self, variables: dict) -> RemoteResult:
        created = self._graphql(_CREATE_QUERY, {**variables, "environmentId": self.environment_id})
        query_id = ((created.get("createQuery") or {}).get("queryId"))
        if not query_id:
            raise RemoteSemanticError(f"dbt 没有返回 queryId：{str(created)[:200]}")
        deadline = time.monotonic() + self.timeout
        delay = 0.5
        while True:
            fetched = self._graphql(
                _FETCH_QUERY, {"environmentId": self.environment_id, "queryId": query_id}
            ).get("query") or {}
            status = str(fetched.get("status") or "").upper()
            if status == "SUCCESSFUL":
                return RemoteResult(
                    rows=_dbt_frame(fetched.get("jsonResult")),
                    payload=json.dumps(variables, ensure_ascii=False, indent=2),
                    detail=f"queryId={query_id} pages={fetched.get('totalPages')}",
                )
            if status in ("FAILED", "CANCELLED"):
                raise RemoteSemanticError(
                    f"dbt 查询 {query_id} 失败：{fetched.get('error') or status}"
                )
            if time.monotonic() > deadline:
                raise RemoteSemanticError(f"dbt 查询 {query_id} 超时（{self.timeout}s 未完成）")
            time.sleep(delay)
            delay = min(delay * 2, 5)


def _dbt_frame(json_result: Any) -> pd.DataFrame:
    """dbt 的 jsonResult 是 pandas 的 table schema（或裸数组），统一成 DataFrame。"""
    if isinstance(json_result, dict):
        rows = json_result.get("data")
        if isinstance(rows, list):
            return pd.DataFrame(rows)
        raise RemoteSemanticError(f"dbt 返回的 jsonResult 无法解析：{str(json_result)[:200]}")
    if isinstance(json_result, str):
        text = json_result
        if text and not text.lstrip().startswith(("{", "[")):
            try:
                text = base64.b64decode(text).decode("utf-8")
            except Exception as error:
                raise RemoteSemanticError("dbt 返回的 jsonResult 既不是 JSON 也不是 base64") from error
        try:
            return _dbt_frame(json.loads(text))
        except json.JSONDecodeError as error:
            raise RemoteSemanticError("dbt 返回的 jsonResult 不是合法 JSON") from error
    raise RemoteSemanticError("dbt 没有返回结果（jsonResult 为空）")


def get_dbt_client() -> DbtClient | None:
    settings = get_settings()
    if not (settings.dbt_sl_url and settings.dbt_sl_token and settings.dbt_environment_id):
        return None
    return DbtClient(
        settings.dbt_sl_url,
        settings.dbt_sl_token,
        str(settings.dbt_environment_id),
        settings.semantic_http_timeout_seconds,
    )


def column_names(card: MetricCard, dimensions: list[str]) -> list[str]:
    """结果列顺序：先维度后度量，和本地编译的 SELECT 顺序一致，图表才对得上。"""
    return [*dimensions, card.metric]


__all__ = [
    "CubeClient",
    "DbtClient",
    "RemoteResult",
    "RemoteSemanticError",
    "column_names",
    "cube_configured",
    "cube_query",
    "dbt_configured",
    "dbt_query",
    "get_cube_client",
    "get_dbt_client",
]


# ---------------------------------------------------------------------------
# 连通性自检：拿到地址与令牌后，先跑这一条
# ---------------------------------------------------------------------------

_CUBE_META = "/cubejs-api/v1/meta"
_DBT_ENV = "{ environmentInfo(environmentId: %s) { dialect } }"


def check(verbose: bool = True) -> int:
    """检查两边的配置与连通性。返回非 0 表示至少一边不可用。

    Cube 侧还会核对"我们模型里的 cube 名在对方服务上是否存在"——名字对不上时，
    查询会一直报 member not found，而报错信息看不出是模型没部署。
    """
    from src.cube import CubeKnowledgeBase

    problems = 0
    settings = get_settings()

    cube = get_cube_client()
    if cube is None:
        if verbose:
            print("Cube   : 未配置（QIULIWA_CUBE_API_URL / QIULIWA_CUBE_API_TOKEN）")
        problems += 1
    else:
        try:
            meta = _get_json(
                f"{cube.base_url}{_CUBE_META}", {"Authorization": cube.token}, cube.timeout
            )
        except RemoteSemanticError as error:
            if verbose:
                print(f"Cube   : 连不上 —— {error}")
            problems += 1
        else:
            remote_cubes = {item.get("name") for item in meta.get("cubes", [])}
            local_cubes = {cube.name for cube in CubeKnowledgeBase().schema.values()}
            missing = sorted(local_cubes - remote_cubes)
            if verbose:
                print(f"Cube   : 通了，对方有 {len(remote_cubes)} 个 cube")
                if missing:
                    print(
                        f"         缺 {len(missing)} 个：{'、'.join(missing[:5])}"
                        f"{' …' if len(missing) > 5 else ''}"
                        f"（把 knowledge/cube/cubes.yml 部署到 Cube 再重试）"
                    )
                    problems += 1
                else:
                    print("         模型里的 cube 名都能在对方服务上找到")

    dbt = get_dbt_client()
    if dbt is None:
        if verbose:
            print("dbt    : 未配置（QIULIWA_DBT_SL_URL / QIULIWA_DBT_SL_TOKEN / "
                  "QIULIWA_DBT_ENVIRONMENT_ID）")
        problems += 1
    else:
        try:
            data = _graphql(dbt, _DBT_ENV % dbt.environment_id)
        except RemoteSemanticError as error:
            if verbose:
                print(f"dbt    : 连不上 —— {error}")
            problems += 1
        else:
            dialect = ((data.get("environmentInfo") or {}).get("dialect"))
            if verbose:
                print(f"dbt    : 通了，对方 dialect = {dialect}")
            if not dialect:
                problems += 1
                if verbose:
                    print("         environmentInfo 没返回 dialect，检查 environmentId 是否正确")

    if verbose:
        print("\n结论：" + ("两边都可用" if problems == 0 else f"{problems} 项待处理"))
    if verbose:
        print(f"当前配置：datasource={settings.datasource}")
    return problems


def _get_json(url: str, headers: dict[str, str], timeout: float) -> dict:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        raise RemoteSemanticError(f"HTTP {error.code}：{detail}") from error
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
        raise RemoteSemanticError(str(error)) from error


def _graphql(client: "DbtClient", query: str) -> dict:
    payload = _post(client.url, {"query": query}, client._headers, client.timeout)
    if payload.get("errors"):
        message = "; ".join(str(item.get("message")) for item in payload["errors"])
        raise RemoteSemanticError(message)
    return payload.get("data") or {}


if __name__ == "__main__":
    import argparse
    import logging

    logging.basicConfig(level=logging.WARNING)
    parser = argparse.ArgumentParser(description="检查 Cube / dbt 语义层的配置与连通性")
    parser.add_argument("--check", action="store_true", help="执行连通性自检")
    arguments = parser.parse_args()
    if arguments.check:
        raise SystemExit(check())
    parser.print_help()
