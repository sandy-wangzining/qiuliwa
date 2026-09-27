"""历史对话：存得下、列得出、**接着聊得动**。

最后一条是重点：多轮追问靠的是上一轮的意图槽位。如果只存问答文本，
重新打开旧对话再问「那近7天呢」，就退化成新会话了——用户以为在延续，其实不是。
"""

from __future__ import annotations

import pytest

from src.conversation import Turn
from src.history import SqliteConversationStore, make_title
from src.models import Intent


@pytest.fixture
def store(tmp_path) -> SqliteConversationStore:
    return SqliteConversationStore(tmp_path / "history.db")


def _turn(question: str, **kw) -> Turn:
    base = {
        "question": question,
        "intent": Intent(metric="ug_spend", time={"expr": "昨天"}, dimensions=["渠道"]),
        "metric": "ug_spend",
        "metric_name": "sitin.ug_spend",
        "sql": "SELECT 1",
        "answer": "3 行",
        "ok": True,
    }
    base.update(kw)
    return Turn(**base)


def test_title_from_first_question():
    assert make_title("昨天各渠道的投放花费") == "昨天各渠道的投放花费"
    assert make_title("  多余   空白  ") == "多余 空白"
    long = make_title("问" * 60)
    assert len(long) == 41 and long.endswith("…")
    assert make_title("") == "（空对话）"


def test_save_and_list(store):
    conv = store.get_or_create(None)
    conv.add(_turn("昨天各渠道的投放花费"))
    store.save(conv)

    items = store.list_recent()
    assert len(items) == 1
    assert items[0].id == conv.id
    assert items[0].title == "昨天各渠道的投放花费"
    assert items[0].turn_count == 1


def test_reopen_restores_intent_so_followup_still_works(store):
    """**核心断言**：重开旧对话后，上一轮的槽位要能恢复。

    恢复不了的话，「那近7天呢」会被当成全新问题——用户以为在延续对话，其实不是。
    """
    conv = store.get_or_create(None)
    conv.add(_turn("昨天各渠道的投放花费"))
    store.save(conv)

    reopened = store.get_or_create(conv.id)
    assert len(reopened.turns) == 1
    previous = reopened.last_intent()
    assert previous is not None
    assert previous.metric == "ug_spend"
    assert previous.dimensions == ["渠道"]
    assert previous.time.expr == "昨天", "时间存的是表达式不是算好的日期"


def test_later_turns_do_not_duplicate(store):
    """同一会话追加轮次时，前面的不能重复插入。"""
    conv = store.get_or_create(None)
    conv.add(_turn("问题一"))
    store.save(conv)
    conv.add(_turn("问题二", is_followup=True))
    store.save(conv)

    items = store.list_recent()
    assert len(items) == 1 and items[0].turn_count == 2
    assert [m["question"] for m in store.messages(conv.id)] == ["问题一", "问题二"]


def test_long_conversation_keeps_its_earliest_turns(store):
    """问过 5 句以上时，最早那几轮不能被覆盖掉。

    以前 `save()` 拿"列表下标"当轮次序号，而会话列表被截到最近 5 轮，
    于是第 6 轮开始 seq 0..4 被后面的轮次覆盖写——用户在侧边栏重新打开
    一个长对话，会发现最开始的几个问题不见了。
    """
    conv = store.get_or_create(None)
    for i in range(1, 8):
        conv.add(_turn(f"第{i}问"))
        store.save(conv)

    assert [m["question"] for m in store.messages(conv.id)] == [f"第{i}问" for i in range(1, 8)]
    assert store.list_recent()[0].turn_count == 7

    # 重新加载出来的会话再续一轮，也不能把已有轮次写串
    reopened = store.get_or_create(conv.id)
    assert [t.question for t in reopened.turns] == [f"第{i}问" for i in range(1, 8)]
    reopened.add(_turn("第8问", is_followup=True))
    store.save(reopened)
    assert [m["question"] for m in store.messages(conv.id)] == [f"第{i}问" for i in range(1, 9)]


def test_corrupt_chart_json_does_not_break_the_conversation(store):
    """一行坏数据（写了一半、手工改过）不该让整个会话打不开。"""
    conv = store.get_or_create(None)
    conv.add(_turn("一轮", chart_json='{"title": "好"}'))
    store.save(conv)
    with store._lock:
        store._conn.execute("UPDATE turn SET chart_json = '{坏掉的'")
        store._conn.commit()

    messages = store.messages(conv.id)
    assert len(messages) == 1
    assert messages[0]["chart"] is None
    assert messages[0]["question"] == "一轮"


def test_failed_turn_is_kept(store):
    """失败的轮次也存——用户回来要能看到"上次为什么没成"。"""
    conv = store.get_or_create(None)
    conv.add(_turn("昨天的付费率", ok=False, metric="", metric_name="", answer="该指标还没录入知识库"))
    store.save(conv)

    messages = store.messages(conv.id)
    assert messages[0]["ok"] is False
    assert "还没录入" in messages[0]["message"]


def test_list_is_newest_first(store):
    first = store.get_or_create(None)
    first.add(_turn("早的"))
    store.save(first)

    second = store.get_or_create(None)
    second.add(_turn("晚的"))
    store.save(second)

    assert [m.title for m in store.list_recent()] == ["晚的", "早的"]


def test_delete_removes_turns_too(store):
    conv = store.get_or_create(None)
    conv.add(_turn("要被删掉的"))
    store.save(conv)
    store.delete(conv.id)
    assert store.list_recent() == []
    assert store.messages(conv.id) == []


def test_unknown_id_returns_none(store):
    assert store.load("不存在的会话") is None
    assert store.get_or_create("不存在的会话").turns == []


def test_survives_corrupt_intent(store):
    """老数据里的 intent 格式变了，不该让整个会话打不开。"""
    conv = store.get_or_create(None)
    conv.add(_turn("一轮"))
    store.save(conv)
    with store._lock:
        store._conn.execute("UPDATE turn SET intent_json = '不是 JSON'")
        store._conn.commit()

    reopened = store.get_or_create(conv.id)
    assert len(reopened.turns) == 1, "坏数据不该让整个会话打不开"
    previous = reopened.last_intent()
    # 退化成空槽位：下一轮照着"没有可继承的东西"处理，而不是崩掉
    assert previous is not None
    assert previous.metric == "", "解析不出来就当空槽位，不要拿半截数据去继承"
