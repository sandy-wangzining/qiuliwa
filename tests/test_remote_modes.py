"""Cube / dbt 模式：**真的调用对方服务**，本地不编译 SQL。

测试用一个本地 HTTP 桩服务实现两家的协议形状：

- Cube：`POST /cubejs-api/v1/load`，返回 `{"data": [...]}`，列名是 `cube.member`
- dbt：GraphQL，`createQuery` 拿 queryId，`query` 轮询到 `SUCCESSFUL`，再取 `jsonResult`

桩服务收到的请求体也会被断言——「有没有按对方的调用方式发」才是这两个模式的重点，
只测"返回了一张表"证明不了这点。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import ClassVar

import pytest

from src import remote
from src.cube import CubeKnowledgeBase
from src.dbt import DbtKnowledgeBase
from src.models import MetricCard
from src.ossie import OssieKnowledgeBase
from src.tools import query_metric

CUBE_ROWS = [
    {"dwd_trade_payment_di.app_name": "waffle_android", "dwd_trade_payment_di.payment_amount": 10720.93},
    {"dwd_trade_payment_di.app_name": "prism", "dwd_trade_payment_di.payment_amount": 13.98},
]
DBT_TABLE = {
    "schema": {"fields": [{"name": "app_name"}, {"name": "payment_amount"}]},
    "data": [{"app_name": "waffle_android", "payment_amount": 10720.93},
             {"app_name": "prism", "payment_amount": 13.98}],
}


class _Handler(BaseHTTPRequestHandler):
    seen: ClassVar[list[dict]] = []

    def log_message(self, *args):  # 测试里不要访问日志
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        _Handler.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})

        if self.path == "/cubejs-api/v1/load":
            payload = {"data": CUBE_ROWS}
        elif self.path == "/api/graphql":
            query = body.get("query", "")
            if "createQuery" in query:
                payload = {"data": {"createQuery": {"queryId": "q-1"}}}
            else:
                payload = {"data": {"query": {
                    "status": "SUCCESSFUL", "error": None, "totalPages": 1,
                    "jsonResult": json.dumps(DBT_TABLE),
                }}}
        else:
            self.send_response(404)
            self.end_headers()
            return
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


@pytest.fixture(scope="module")
def stub():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _card(kb, metric="payment_amount") -> MetricCard:
    return kb.match_metric(metric)


def test_cube_查询按_cube_的协议发出去(stub):
    client = remote.CubeClient(stub, "cube-token")
    card = _card(CubeKnowledgeBase())
    query = remote.cube_query(
        card, dimensions=["app_name"], partition_key="pt", p_start="20261116", p_end="20261116",
        entity_filters={"platform": ["ios", "android"]}, limit=100,
    )
    result = client.load(query)

    sent = _Handler.seen[-1]
    assert sent["path"] == "/cubejs-api/v1/load"
    assert sent["auth"] == "cube-token"
    assert sent["body"]["queryType"] == "regular"
    body_query = sent["body"]["query"]
    assert body_query["measures"] == ["dwd_trade_payment_di.payment_amount"]
    assert body_query["dimensions"] == ["dwd_trade_payment_di.app_name"]
    assert body_query["timeDimensions"][0]["dimension"] == "dwd_trade_payment_di.pt"
    assert body_query["timeDimensions"][0]["dateRange"] == ["20261116", "20261116"]
    assert body_query["filters"] == [{
        "member": "dwd_trade_payment_di.platform", "operator": "equals",
        "values": ["ios", "android"],
    }]
    # 列名去掉 `cube.` 前缀，图表和表格按裸名对齐
    assert list(result.rows.columns) == ["app_name", "payment_amount"]
    assert result.rows["payment_amount"].sum() == pytest.approx(10734.91)


def test_dbt_查询走_createQuery_再轮询(stub):
    client = remote.DbtClient(f"{stub}/api/graphql", "dbt-token", "12345")
    card = _card(DbtKnowledgeBase())
    variables = remote.dbt_query(
        card, dimensions=["app_name"], partition_key="pt", p_start="20261116", p_end="20261116",
        entity_filters={}, limit=100, time_grain="day",
    )
    result = client.query(variables)

    create, fetch = _Handler.seen[-2], _Handler.seen[-1]
    assert "createQuery" in create["body"]["query"]
    assert create["auth"] == "Bearer dbt-token"
    assert create["body"]["variables"]["environmentId"] == "12345"
    assert create["body"]["variables"]["metrics"] == [{"name": "payment_amount"}]
    assert create["body"]["variables"]["groupBy"] == [
        {"name": "app_name"}, {"name": "metric_time", "grain": "DAY"},
    ]
    assert "TimeDimension('metric_time', 'day')" in create["body"]["variables"]["where"][0]["sql"]
    assert "2026-11-16" in create["body"]["variables"]["where"][0]["sql"]
    assert "queryId" in fetch["body"]["query"]
    assert fetch["body"]["variables"]["queryId"] == "q-1"
    assert list(result.rows.columns) == ["app_name", "payment_amount"]


def test_未配置时明确拒绝而不是退回本地编译(monkeypatch):
    monkeypatch.setattr(remote, "get_settings", lambda: SimpleNamespace(
        cube_api_url="", cube_api_token="", dbt_sl_url="", dbt_sl_token="",
        dbt_environment_id="", semantic_http_timeout_seconds=5,
    ))
    assert remote.get_cube_client() is None
    assert remote.get_dbt_client() is None

    spec = SimpleNamespace(kb=CubeKnowledgeBase())
    outcome = query_metric._remote_semantic_execute(spec)
    assert outcome.fatal and "还没配置" in outcome.fatal
    assert "QIULIWA_CUBE_API_URL" in outcome.fatal
    # 关键：没有产出 df，也没有本地 SQL 兜底
    assert outcome.df is None and outcome.sql == ""


def test_远程模式在取数流程里被分流到远程执行(monkeypatch):
    called = {}

    def fake_remote(spec):
        called["kb"] = type(spec.kb).__name__
        return query_metric._Outcome(sql="{}", df=None)

    monkeypatch.setattr(query_metric, "_remote_semantic_execute", fake_remote)
    spec = SimpleNamespace(kb=CubeKnowledgeBase())
    query_metric._generate_guard_execute(spec)
    assert called["kb"] == "CubeKnowledgeBase"


def test_远程模式不参与本地编译(monkeypatch):
    """Ossie 仍然走本地编译，只有 Cube/dbt 走远程——别把分支写反。"""
    def boom(spec):
        raise AssertionError("Ossie 模式不该走远程")

    def local_compile(*args, **kwargs):
        raise AssertionError("本地编译被调用")

    monkeypatch.setattr(query_metric, "_remote_semantic_execute", boom)
    monkeypatch.setattr(query_metric, "compile_semantic_sql", local_compile)
    kb = OssieKnowledgeBase()
    card = kb.match_metric("payment_amount")
    spec = SimpleNamespace(
        kb=kb, card=card, slice_sql="",
        ctx=SimpleNamespace(card=card, table="dwd_trade_payment_di"),
        question="q", intent=None, partition_clause="", entity_filters={}, row_limit=1,
        error_feedback="",
        llm=None, partition_key="pt", allowed=[], note=lambda *a: None, approve=None,
    )
    with pytest.raises(AssertionError, match="本地编译被调用"):
        query_metric._generate_guard_execute(spec)
