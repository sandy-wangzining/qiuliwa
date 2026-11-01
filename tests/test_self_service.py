"""自助取数交付：完整导出、账号公平性、目录与配置可发现性。"""

import csv
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import web
from src.chart import prune_artifacts
from src.conversation import Turn
from src.datasource import FixtureDataSource
from src.export import write_csv
from src.harness.loop import AgentResult
from src.history import SqliteConversationStore
from src.models import Intent, QueryResult
from src.tools.query_metric import PipelineResult


@pytest.fixture
def service(tmp_path, monkeypatch):
    store = SqliteConversationStore(tmp_path / "history.db")
    monkeypatch.setattr(web, "_conversations", store)
    monkeypatch.setattr(web, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(web, "_owner_slots", {})
    monkeypatch.setattr(web, "_ask_slots", threading.Semaphore(8))
    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(
        api_token="", api_tokens={"alice": "alice", "bob": "bob"}, datasource="fixture",
        llm_api_key="", model_sql="",
    ))
    return TestClient(web.app), store


def _payload(response):
    assert response.status_code == 200, response.text
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    return next(event for event in events if event.get("type") == "result")


def test_download_contains_all_returned_rows_and_remains_private_in_history(service, monkeypatch):
    client, store = service
    calls = []
    data = QueryResult(
        sql="SELECT x", table="table", partition="pt='20260925'", columns=["行", "金额"],
        rows=[[i, Decimal("1.2300")] for i in range(701)], row_count=701, truncated=True,
    )

    def answer(question, *, conversation, **kwargs):
        calls.append(question)
        conversation.add(Turn(question=question, intent=Intent(), ok=True, answer="结果"))
        raw = PipelineResult(ok=True, question=question, result=data)
        return AgentResult(ok=True, message="结果", raw=raw)

    monkeypatch.setattr(web.agent, "ask", answer)
    ah, bh = {"X-QIULIWA-Token": "alice"}, {"X-QIULIWA-Token": "bob"}
    result = _payload(client.post("/api/ask", headers=ah, json={"question": "查收入"}))
    assert len(result["data"]["rows"]) == 500
    assert result["export"]["truncated"] is True
    url = result["export"]["url"]
    download = client.get(url, headers=ah)
    assert download.status_code == 200
    assert download.content.startswith(b"\xef\xbb\xbf")
    assert "attachment" in download.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(download.content.decode("utf-8-sig"))))
    assert len(rows) == 702
    assert rows[-1] == ["700", "1.2300"]
    assert client.get(url, headers=bh).status_code == 404
    assert client.get(url).status_code == 401
    history = client.get(f"/api/conversations/{result['conversation_id']}", headers=ah).json()
    assert history["messages"][0]["meta"]["export"]["url"] == url
    restored = store.load(result["conversation_id"], owner_id="user:alice")
    assert restored.turns[0].meta["export"]["row_count"] == 701
    assert len(calls) == 1, "下载不得重新查询数仓"


def test_csv_does_not_execute_formulas_and_preserves_numeric_precision(tmp_path):
    values = ["=1+1", "-1+cmd", "  =1", "\n@SUM(1)", "+12", "-12.3400", Decimal("123.45678901"), None]
    result = QueryResult(
        sql="", table="", partition="", columns=["值"], rows=[[v] for v in values], row_count=8,
    )
    path = write_csv(result, tmp_path)
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
    assert rows[1:6] == [["'=1+1"], ["'-1+cmd"], ["'  =1"], ["'\n@SUM(1)"], ["'+12"]]
    assert rows[6:] == [["-12.3400"], ["123.45678901"], [""]]


def test_csv_retention_does_not_delete_html_or_other_accounts(tmp_path):
    for name in ("old.csv", "new.csv", "chart.html", "notes.txt"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    other = tmp_path / "another-account"
    other.mkdir()
    (other / "keep.csv").write_text("x", encoding="utf-8")
    assert prune_artifacts(tmp_path, keep=1, suffix=".csv") == 1
    assert (tmp_path / "chart.html").exists() and (tmp_path / "notes.txt").exists()
    assert (other / "keep.csv").exists()


def test_one_account_cannot_take_all_query_slots(service, monkeypatch):
    client, _ = service
    both = threading.Event()
    finish = threading.Event()
    lock = threading.Lock()
    entered = 0

    def answer(question, *, conversation, **kwargs):
        nonlocal entered
        if conversation.owner_id == "user:alice":
            with lock:
                entered += 1
                if entered == 2:
                    both.set()
            assert finish.wait(10)
        return AgentResult(ok=True, message="完成")

    monkeypatch.setattr(web.agent, "ask", answer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = [pool.submit(client.post, "/api/ask", headers={"X-QIULIWA-Token": "alice"},
                               json={"question": "查收入"}) for _ in range(2)]
        try:
            assert both.wait(5)
            denied = client.post("/api/ask", headers={"X-QIULIWA-Token": "alice"}, json={"question": "再查"})
            assert denied.status_code == 429 and denied.headers["retry-after"] == "5"
            bob = client.post("/api/ask", headers={"X-QIULIWA-Token": "bob"}, json={"question": "我的"})
            assert _payload(bob)["ok"]
        finally:
            finish.set()
        assert all(future.result().status_code == 200 for future in running)
    assert web._owner_slots == {}, "完成后应释放账号名额"


def test_catalog_refreshes_and_reports_missing_model_before_a_query(service, monkeypatch):
    from src.kb import KnowledgeBase

    client, _ = service
    knowledge = KnowledgeBase()
    refreshed = []
    monkeypatch.setattr(knowledge, "refresh_if_changed", lambda: refreshed.append(True))
    monkeypatch.setattr(web, "_kb", knowledge)
    monkeypatch.setattr(web, "_datasource", FixtureDataSource())
    response = client.get("/api/catalog", headers={"X-QIULIWA-Token": "alice"})
    assert response.status_code == 200
    catalog = response.json()
    assert refreshed == [True]
    assert catalog["query_ready"] is False
    revenue = next(m for m in catalog["metrics"] if m["metric"] == "call_revenue")
    assert revenue["example_date"] == "2026-09-25"
    assert revenue["dimensions"] and revenue["definition"]


def test_example_date_uses_latest_common_partition():
    source = FixtureDataSource()
    source._partitions = {"a": ["20260924", "20260925"], "b": ["20260923", "20260924"]}
    assert source.sample_date(["project.a", "project.b"]) == "2026-09-24"
    assert source.sample_date(["project.a", "missing"]) == ""
