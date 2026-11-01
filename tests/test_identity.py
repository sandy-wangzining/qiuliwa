"""身份必须同时约束历史、追问、写入和独立图表页。"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src import web
from src.config import Settings
from src.conversation import Conversation, Turn
from src.harness.loop import AgentResult
from src.history import ConversationAccessDenied, SqliteConversationStore
from src.models import Intent
from src.tools.query_metric import PipelineResult


@pytest.fixture
def identity_app(tmp_path, monkeypatch):
    settings = SimpleNamespace(api_token="legacy", api_tokens={"alice": "alice-key", "bob": "bob-key"})
    store = SqliteConversationStore(tmp_path / "history.db")
    output = tmp_path / "output"
    output.mkdir()
    calls = []

    def answer(question, *, conversation, output_dir, **kwargs):
        calls.append(conversation.owner_id)
        conversation.add(Turn(question=question, intent=Intent(), answer=conversation.owner_id))
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "same-name.html"
        path.write_text(conversation.owner_id, encoding="utf-8")
        raw = PipelineResult(ok=True, question=question, html_path=path, conversation_id=conversation.id)
        return AgentResult(ok=True, message=conversation.owner_id, raw=raw)

    monkeypatch.setattr(web, "get_settings", lambda: settings)
    monkeypatch.setattr(web, "_conversations", store)
    monkeypatch.setattr(web, "OUTPUT_DIR", output)
    monkeypatch.setattr(web.agent, "ask", answer)
    return TestClient(web.app, client=("10.0.0.1", 1234)), store, calls, output, settings


def _ask(client, token, **kwargs):
    import json

    response = client.post(
        "/api/ask", headers={"X-QIULIWA-Token": token}, json={"question": "查收入", **kwargs}
    )
    assert response.status_code == 200, response.text
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    return next(event for event in events if event["type"] == "result")


def test_two_accounts_cannot_read_continue_delete_or_download_each_others_data(identity_app):
    client, store, calls, output, _ = identity_app
    alice = _ask(client, "alice-key")
    bob = _ask(client, "bob-key", owner_id="user:alice")
    ah = {"X-QIULIWA-Token": "alice-key"}
    bh = {"X-QIULIWA-Token": "bob-key"}

    assert calls == ["user:alice", "user:bob"]
    assert [item["id"] for item in client.get("/api/conversations", headers=ah).json()["items"]] == [
        alice["conversation_id"]
    ]
    assert client.get(f"/api/conversations/{alice['conversation_id']}", headers=bh).json()["found"] is False
    deleted = client.delete(f"/api/conversations/{alice['conversation_id']}", headers=bh).json()["deleted"]
    assert deleted is False
    denied = client.post(
        "/api/ask", headers=bh, json={"question": "近7天呢", "conversation_id": alice["conversation_id"]}
    )
    assert denied.status_code == 404
    assert len(calls) == 2, "未授权的追问不能进入取数"
    assert client.get(alice["html_url"], headers=ah).text == "user:alice"
    assert "no-store" in client.get(alice["html_url"], headers=ah).headers["cache-control"]
    assert "no-store" in client.get("/api/conversations", headers=ah).headers["cache-control"]
    assert client.get(alice["html_url"], headers=bh).status_code == 404
    assert client.get(bob["html_url"], headers=bh).text == "user:bob"
    assert alice["html_url"] != bob["html_url"]
    assert store.meta(alice["conversation_id"], owner_id="user:alice") is not None

    (output / "legacy.html").write_text("old result", encoding="utf-8")
    assert client.get("/output/legacy.html", headers=ah).status_code == 404
    assert client.get("/output/legacy.html", headers={"X-QIULIWA-Token": "legacy"}).text == "old result"


def test_personal_tokens_disable_unauthenticated_loopback_and_survive_rotation(identity_app):
    client, _, _, _, settings = identity_app
    alice = _ask(client, "alice-key")
    settings.api_tokens["alice"] = "new-key"
    headers = {"X-QIULIWA-Token": "new-key"}
    assert client.get(f"/api/conversations/{alice['conversation_id']}", headers=headers).json()["found"]
    assert client.get("/api/me", headers=headers).json() == {"id": "user:alice"}
    assert client.get("/api/me", headers={"X-QIULIWA-Token": "alice-key"}).status_code == 401
    settings.api_token = ""
    local = TestClient(web.app, client=("127.0.0.1", 1234))
    assert local.get("/api/conversations").status_code == 401


def test_store_rejects_forged_owner_on_load_and_upsert(tmp_path):
    store = SqliteConversationStore(tmp_path / "history.db")
    alice = store.get_or_create(None, owner_id="user:alice")
    alice.add(Turn(question="private", intent=Intent(), answer="original"))
    store.save(alice)
    forged = Conversation(id=alice.id, owner_id="user:bob")
    forged.add(Turn(question="overwrite", intent=Intent(), answer="bad"))
    with pytest.raises(ConversationAccessDenied):
        store.get_or_create(alice.id, owner_id="user:bob")
    with pytest.raises(ConversationAccessDenied):
        store.save(forged)
    assert store.messages(alice.id, owner_id="user:bob") == []
    assert store.meta(alice.id, owner_id="user:bob") is None
    assert store.messages(alice.id, owner_id="user:alice")[0]["message"] == "original"
    assert not store._conn.in_transaction


@pytest.mark.parametrize(
    "tokens", [{"alice": "same", "bob": "same"}, {"": "key"}, {"alice": ""}, {"alice": "legacy"}]
)
def test_ambiguous_or_empty_personal_credentials_are_rejected(tokens):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, api_token="legacy", api_tokens=tokens)
