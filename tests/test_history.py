"""历史对话：存得下、列得出、**接着聊得动**。

最后一条是重点：多轮追问靠的是上一轮的意图槽位。如果只存问答文本，
重新打开旧对话再问「那近7天呢」，就退化成新会话了——用户以为在延续，其实不是。
"""

from __future__ import annotations

import sqlite3

import pytest

from src.conversation import Conversation, Turn
from src.gaps import GapLedger
from src.history import ConversationAccessDenied, SqliteConversationStore, make_title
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


def test_归因查询记录跟着轮次存取(store):
    """重开会话也要看得到「每次查了什么、口径有没有被改窄」。

    那是归因那一轮**唯一**的对账凭据：数字是模型写的、代码不校验，用户能核的
    就是这几条 SQL。只留在当场那一屏、重开就没了，等于没有。
    """
    queries = [
        {
            "kind": "按期序列",
            "content": "订单为什么跌",
            "impact": "口径过滤完整",
            "sql": "SELECT 1",
            "ok": True,
            "error": "",
        },
        {
            "kind": "维度拆解",
            "content": "各产品的通话订单数",
            "impact": "注：SQL 多加了 app_name = 'sitin'，口径比卡片声明的窄",
            "sql": "SELECT 2",
            "ok": True,
            "error": "",
        },
    ]
    conv = store.get_or_create(None)
    conv.add(_turn("订单为什么跌", queries=queries))
    store.save(conv)

    messages = store.messages(conv.id)
    assert [q["kind"] for q in messages[0]["queries"]] == ["按期序列", "维度拆解"]
    assert "口径比卡片声明的窄" in messages[0]["queries"][1]["impact"]
    # 读回会话本身（接着聊要走这条路）也要在
    assert store.get_or_create(conv.id).turns[0].queries == queries


def test_corrupt_queries_json_does_not_break_the_conversation(store):
    """坏 JSON、或者 JSON 合法但**不是数组**，都退化成空列表——和 chart / intent 一个纪律。"""
    conv = store.get_or_create(None)
    conv.add(_turn("一轮"))
    conv.add(_turn("二轮"))
    store.save(conv)
    with store._lock:
        store._conn.execute("UPDATE turn SET queries_json = '{坏掉的' WHERE seq = 0")
        store._conn.execute("UPDATE turn SET queries_json = '{\"不是\": \"数组\"}' WHERE seq = 1")
        store._conn.commit()

    messages = store.messages(conv.id)
    assert [m["queries"] for m in messages] == [[], []]
    assert [m["question"] for m in messages] == ["一轮", "二轮"]


def test_老库自动补列且不丢数据(tmp_path):
    """用户的库里已经有历史问答了：新列只能用 ALTER TABLE 补，不能要求删库重来。

    这里手写一份**修复前的建表语句**（没有 queries_json）。它故意不同步 `SCHEMA`——
    它的作用就是冻结"老库长什么样"这个事实。
    """
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE conversation (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE turn (id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL, seq INTEGER NOT NULL,
            question TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',
            sql TEXT NOT NULL DEFAULT '', metric TEXT NOT NULL DEFAULT '',
            metric_name TEXT NOT NULL DEFAULT '', partition_clause TEXT NOT NULL DEFAULT '',
            resolved_time TEXT NOT NULL DEFAULT '', chart_json TEXT NOT NULL DEFAULT '',
            ok INTEGER NOT NULL DEFAULT 0, is_followup INTEGER NOT NULL DEFAULT 0,
            intent_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL,
            UNIQUE (conversation_id, seq));
        """
    )
    conn.execute(
        "INSERT INTO conversation (id, title, created_at, updated_at) VALUES ('old', '老会话', 0, 0)"
    )
    conn.execute(
        "INSERT INTO turn (conversation_id, seq, question, message, metric, metric_name,"
        " intent_json, created_at)"
        " VALUES ('old', 0, '老问题', '老回答', 'ug_spend', 'sitin.ug_spend', '{}', 0)"
    )
    conn.commit()
    conn.close()

    store = SqliteConversationStore(path)  # 旧代码在这里就会因缺列而炸
    messages = store.messages("old")
    assert messages[0]["question"] == "老问题" and messages[0]["queries"] == []

    # 补完列之后照样能接着写
    conv = store.get_or_create("old")
    conv.add(_turn("新问题", queries=[{"kind": "维度拆解", "content": "x", "sql": "SELECT 1"}]))
    store.save(conv)
    assert [m["question"] for m in store.messages("old")] == ["老问题", "新问题"]
    assert store.messages("old")[1]["queries"][0]["kind"] == "维度拆解"


def test_老库开第二次不再补列(tmp_path):
    """迁移必须幂等，而且**补列失败不能拦住服务启动**。

    store 是模块级构造的（`web.py` 的 `_conversations`），异常会一路穿出 import
    ——历史读不了事小，整个服务起不来事大。真实会遇到两种：

    - 两个实例同时首开一个老库：两边都看到缺列、都去 ALTER，后到的拿
      `duplicate column name`——那说明列已经补上了，正是想要的结果；
    - 库文件只读：补不了列，但读已有历史照样该能用。
    """
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE conversation (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE turn (id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL, seq INTEGER NOT NULL,
            question TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',
            sql TEXT NOT NULL DEFAULT '', metric TEXT NOT NULL DEFAULT '',
            metric_name TEXT NOT NULL DEFAULT '', partition_clause TEXT NOT NULL DEFAULT '',
            resolved_time TEXT NOT NULL DEFAULT '', chart_json TEXT NOT NULL DEFAULT '',
            ok INTEGER NOT NULL DEFAULT 0, is_followup INTEGER NOT NULL DEFAULT 0,
            intent_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL,
            UNIQUE (conversation_id, seq));
        """
    )
    conn.execute(
        "INSERT INTO conversation (id, title, created_at, updated_at) VALUES ('old', '老会话', 0, 0)"
    )
    conn.execute(
        "INSERT INTO turn (conversation_id, seq, question, message, created_at)"
        " VALUES ('old', 0, '老问题', '老回答', 0)"
    )
    conn.commit()
    conn.close()

    first = SqliteConversationStore(path)
    assert first.messages("old")[0]["question"] == "老问题"
    # 第二次开同一个库：列已经在了，不该再 ALTER、更不该抛
    second = SqliteConversationStore(path)
    assert second.messages("old")[0]["queries"] == []
    first._conn.close()
    second._conn.close()


def test_补列失败也不拦住服务启动(tmp_path, monkeypatch):
    """补列本身失败（库只读、被别人锁住、列名撞上别的类型）时**降级成警告**。

    store 是模块级构造的（`web.py` 的 `_conversations`），异常会一路穿出 import
    ——历史读不了事小，整个服务起不来事大。这里用一条注定失败的 DDL 钉住这个契约
    （真去造一个只读库不可移植，Windows 上 chmod 挡不住写）。
    """
    from src import history as history_mod

    monkeypatch.setattr(
        history_mod,
        "_ADDED_COLUMNS",
        (("queries_json", "ALTER TABLE turn ADD COLUMN 这不是合法 SQL"),),
    )
    store = SqliteConversationStore(tmp_path / "x.db")  # 不该抛
    conv = store.get_or_create(None)
    conv.add(_turn("一轮"))
    store.save(conv)
    assert store.messages(conv.id)[0]["question"] == "一轮"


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


def test_写事务出错要回滚(tmp_path):
    """`_write` 的契约：**成功才提交，出错一定回滚**。

    只在成功路径 commit 的话，一条语句抛异常之后锁会释放、而**事务还开着**——
    那条连接一直持着写锁，别的进程要等到 timeout（30 秒）才失败，撞上它的是
    `run.py --reload` 期间并存的新旧进程、第二个实例、以及用户自己拿 sqlite CLI
    看历史。更阴的是下一次写入成功时会把上一次以为失败的那批一起提交：
    日志说"落库失败"，库里其实有。
    """
    store = SqliteConversationStore(tmp_path / "history.db")

    class _Boom(RuntimeError):
        pass

    with pytest.raises(_Boom), store._write():
        store._conn.execute(
            "INSERT INTO conversation (id, title, created_at, updated_at) "
            "VALUES ('half', '写了一半', 1, 1)"
        )
        raise _Boom("模拟中途失败（磁盘满 / 序列化炸了）")

    assert store.meta("half") is None, "失败的那批不该留在库里"
    assert not store._conn.in_transaction, "事务还开着 = 写锁没放，别的进程要等到超时"


@pytest.mark.parametrize("store_type", [SqliteConversationStore, GapLedger])
def test_commit_failure_rolls_back_transaction(tmp_path, store_type):
    store = store_type(tmp_path / "store.db")
    store._conn.execute("PRAGMA foreign_keys=ON")
    store._conn.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    store._conn.execute(
        "CREATE TABLE child (parent_id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)"
    )
    with pytest.raises(sqlite3.IntegrityError), store._write():
        store._conn.execute("INSERT INTO child VALUES (99)")

    assert not store._conn.in_transaction
    assert store._conn.execute("SELECT COUNT(*) FROM child").fetchone()[0] == 0
    with sqlite3.connect(str(store.path), timeout=0.1) as other:
        other.execute("INSERT INTO parent VALUES (1)")


def test_写事务成功要提交(tmp_path):
    """反向：正常路径不能因为加了 rollback 就不提交了。"""
    store = SqliteConversationStore(tmp_path / "history.db")
    with store._write():
        store._conn.execute(
            "INSERT INTO conversation (id, title, created_at, updated_at) VALUES ('ok', '正常', 1, 1)"
        )
    assert store.meta("ok") is not None


def test_口径跟着轮次一起存下来(store):
    """口径 / 注意事项 / 来源表要和数字一起留档。

    它们此前**只活在当场那一屏**：重开会话就只剩一个数字，而用户正是拿它们判断
    "这个数能不能用"。项目自己也写着「两处不一致比两处都不给更糟」。
    """
    conv = store.get_or_create(None)
    turn = _turn("昨天的通话收入")
    turn.meta = {
        "name": "sitin.call_revenue",
        "definition": "当日通话收入（美元）",
        "tables": ["sitindw.dwd_social_call_di"],
        "owner": "王某某",
        "caveats": ["只算 status = 'PAID' 的通话"],
    }
    conv.add(turn)
    store.save(conv)

    meta = store.messages(conv.id)[0]["meta"]
    assert meta["definition"] == "当日通话收入（美元）"
    assert meta["caveats"] == ["只算 status = 'PAID' 的通话"]
    assert meta["tables"] == ["sitindw.dwd_social_call_di"]


def test_没有_meta_的老轮次照样能读(store):
    """反向：老库里那些没有 meta 的行不能让会话打不开（`_loads_dict` 回落空 dict）。"""
    conv = store.get_or_create(None)
    conv.add(_turn("老问题"))
    store.save(conv)

    assert store.messages(conv.id)[0]["meta"] == {}


def test_追问一轮不能把老轮次的口径抹掉(store):
    """**往返**测试：`load() → 再 save()` 这条路上，老轮次的 meta 必须还在。

    这条测试此前缺席，而缺了它正好放走一个不可逆的 bug：`_row_to_turn` 漏了
    `meta=`，而 `save()` 是**整轮 upsert**（每轮都写 `meta_json`）——于是
    "重新加载再保存"会把老轮次的口径**覆盖成 `{}`**，库里的那份真没了。

    触发条件是产品的主推用法：打开昨天的会话、接着问一句（多轮追问）。
    """
    conv = store.get_or_create(None)
    turn = _turn("昨天的通话收入")
    turn.meta = {"definition": "当日通话收入", "caveats": ["只算 PAID"]}
    conv.add(turn)
    store.save(conv)

    # 重新加载（这一步以前会把 meta 丢掉）→ 追加一轮 → 再存
    reopened = store.get_or_create(conv.id)
    assert reopened.turns[0].meta.get("definition") == "当日通话收入", "load 就把 meta 丢了"
    reopened.add(_turn("那近7天呢", is_followup=True))
    store.save(reopened)

    messages = store.messages(conv.id)
    assert messages[0]["meta"].get("definition") == "当日通话收入", "追问一轮把老口径抹掉了"
    assert messages[0]["meta"].get("caveats") == ["只算 PAID"]
    assert messages[1]["meta"] == {}


def test_追问只写新轮次而不是重写整个会话(store):
    """`save()` 只写**新加的**轮次。

    每次追问都会 save 一次,而以前是整轮 upsert——161 轮的会话每问一句要重写
    161 行（实测 26 ms，随轮数线性涨）。全仓只有 `add()` 会改 `turns`，
    所以"只有新轮次是脏的"这条前提成立。

    **从库里读回来的轮次不算脏**——不标这一下的话，"打开旧会话接着问"这个
    最该生效的场景反而会退化成全量重写（实测过：111 轮时脏集合是 112 个）。
    """
    conv = store.get_or_create(None)
    for i in range(5):
        conv.add(_turn(f"第{i}问"))
    store.save(conv)

    reopened = store.get_or_create(conv.id)          # 载入旧会话
    assert reopened.dirty_seqs() == set(), "读回来的轮次不该被标成脏"
    reopened.add(_turn("那近7天呢", is_followup=True))
    assert reopened.dirty_seqs() == {5}, "只有新加那一轮该是脏的"

    store.save(reopened)
    assert reopened.dirty_seqs() == set(), "写完之后要清干净"
    assert [m["question"] for m in store.messages(conv.id)] == [
        "第0问", "第1问", "第2问", "第3问", "第4问", "那近7天呢",
    ]


def test_增量写不能漏掉轮次(store):
    """一轮一轮地存，每一轮都要真的落库（增量写最怕"以为写了其实没写"）。"""
    conv = store.get_or_create(None)
    for i in range(6):
        conv.add(_turn(f"第{i}问"))
        store.save(conv)
        assert len(store.messages(conv.id)) == i + 1, f"第{i}轮没落库"


def test_租出的会话锁不会被淘汰(store):
    """"刚返回、还没 acquire"的锁被 LRU 淘汰掉，同一会话就会落到**两把锁**上——
    两个请求同时改同一份历史，后写的把先写的整轮盖掉（用户："我上一句白问了"）。

    触发条件是把字典塞满（会话 id 客户端可任意指定，很容易攒），淘汰从 LRU 最旧往后扫，
    跳过正被持有的——"被持有的越多"反而更容易够到那把刚返回的锁。
    """
    import threading

    store._max_locks = 4
    # 塞满，并且都租出去（模拟"刚返回、还没进 with"的那一瞬）
    held = [store.lock_for(f"c{i}") for i in range(4)]
    assert len(store._conv_locks) == 4
    c0_lock = store._conv_locks["c0"]

    # 再要一个新的：一把都淘汰不掉（全在租期内），于是宁可超上限
    extra = store.lock_for("c-new")
    assert len(store._conv_locks) == 5, "把租出去的锁淘汰了——同一会话会拿到两把锁"
    assert store._conv_locks["c0"] is c0_lock, "已租出的锁被换成了另一把"
    assert extra is not None
    assert threading.Lock is not type(held[0]), "拿到的应该是租约对象，不是裸锁"

    # 还掉租约之后就能淘汰了
    for lock in held:
        with lock:
            pass
    store.lock_for("c-another")
    assert len(store._conv_locks) <= 4, "租约还掉之后应当恢复淘汰"


# ---------------------------------------------------------------------------
# R6 老库迁移：可选列补不上、归属回填失败都要能读能自愈
# ---------------------------------------------------------------------------


def _legacy_db(path, *, with_owner: bool) -> None:
    """造一份修复前的库：turn 没有 queries/meta 列；conversation 可选 owner。"""
    conn = sqlite3.connect(path)
    owner_ddl = ", owner_id TEXT NOT NULL DEFAULT 'local'" if with_owner else ""
    conn.executescript(
        f"""
        CREATE TABLE conversation (id TEXT PRIMARY KEY{owner_ddl}, title TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE turn (id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL, seq INTEGER NOT NULL,
            question TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',
            sql TEXT NOT NULL DEFAULT '', metric TEXT NOT NULL DEFAULT '',
            metric_name TEXT NOT NULL DEFAULT '', partition_clause TEXT NOT NULL DEFAULT '',
            resolved_time TEXT NOT NULL DEFAULT '', chart_json TEXT NOT NULL DEFAULT '',
            ok INTEGER NOT NULL DEFAULT 0, is_followup INTEGER NOT NULL DEFAULT 0,
            intent_json TEXT NOT NULL DEFAULT '{{}}', created_at REAL NOT NULL,
            UNIQUE (conversation_id, seq));
        """
    )
    owner_columns = ", owner_id" if with_owner else ""
    owner_values = ", 'local'" if with_owner else ""
    conn.execute(
        f"INSERT INTO conversation (id{owner_columns}, title, created_at, updated_at) "
        f"VALUES ('web1'{owner_values}, '网页会话', 0, 0)"
    )
    conn.execute(
        f"INSERT INTO conversation (id{owner_columns}, title, created_at, updated_at) "
        f"VALUES ('lark:oc_fixture'{owner_values}, '飞书会话', 0, 0)"
    )
    conn.execute(
        "INSERT INTO turn (conversation_id, seq, question, message, created_at)"
        " VALUES ('web1', 0, '网页问题', '网页回答', 0)"
    )
    conn.execute(
        "INSERT INTO turn (conversation_id, seq, question, message, created_at)"
        " VALUES ('lark:oc_fixture', 0, '飞书问题', '4233.85', 0)"
    )
    conn.commit()
    conn.close()


def _connect_with_authorizer(monkeypatch, deny):
    """把 history 模块的 sqlite3.connect 换成带 authorizer 的版本。"""
    import src.history as history_mod

    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_authorizer(deny)
        return conn

    monkeypatch.setattr(history_mod.sqlite3, "connect", connect)
    return real_connect


def test_拒绝补turn可选列时正文仍可读_归属迁移不被连累(tmp_path, monkeypatch):
    """一条 ALTER 被拒不能让后面的 owner_id 迁移一起跳过，更不能让列表报错。"""
    path = tmp_path / "old.db"
    _legacy_db(path, with_owner=False)

    def deny(action, arg1, arg2, dbname, trigger):
        if action == sqlite3.SQLITE_ALTER_TABLE and arg2 == "turn":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    _connect_with_authorizer(monkeypatch, deny)
    store = SqliteConversationStore(path)

    # 正文照常可读；缺失的可选列按空列表 / 空对象读，而不是 IndexError
    messages = store.messages("lark:oc_fixture", owner_id="lark:oc_fixture")
    assert messages[0]["message"] == "4233.85"
    assert messages[0]["queries"] == [] and messages[0]["meta"] == {}

    # 网页默认账号看不到飞书行（归属迁移真的跑了）
    assert [item.id for item in store.list_recent(owner_id="local")] == ["web1"]
    with pytest.raises(ConversationAccessDenied):
        store.load("lark:oc_fixture", owner_id="local")

    # 可选列补不上时，新轮次仍要能写进去（INSERT 里省略这两列）
    conversation = store.get_or_create(None, owner_id="local")
    conversation.add(_turn("可选列缺失时的新问题"))
    store.save(conversation)
    assert store.messages(conversation.id, owner_id="local")[0]["question"] == (
        "可选列缺失时的新问题"
    )


def test_归属回填被拒时旧飞书行对网页隐藏_权限恢复后自愈(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    _legacy_db(path, with_owner=True)

    def deny_update(action, arg1, arg2, dbname, trigger):
        if action == sqlite3.SQLITE_UPDATE and arg1 == "conversation" and arg2 == "owner_id":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    real_connect = _connect_with_authorizer(monkeypatch, deny_update)
    store = SqliteConversationStore(path)

    # 回填没跑成：owner_id 还是默认 local，但网页账号**不能**因此读到飞书行
    assert [item.id for item in store.list_recent(owner_id="local")] == ["web1"]
    with pytest.raises(ConversationAccessDenied):
        store.load("lark:oc_fixture", owner_id="local")
    with pytest.raises(ConversationAccessDenied):
        store.load("lark:oc_fixture", owner_id="lark:oc_fixture")
    # 网页自己的历史不受影响
    assert store.messages("web1", owner_id="local")[0]["question"] == "网页问题"
    store._conn.close()

    # 权限恢复后重开：即使列已经存在，回填也要重跑（不然错误归属会一直留着）
    import src.history as history_mod

    monkeypatch.setattr(history_mod.sqlite3, "connect", real_connect)
    reopened = SqliteConversationStore(path)
    assert [item.id for item in reopened.list_recent(owner_id="local")] == ["web1"]
    assert reopened.messages("lark:oc_fixture", owner_id="lark:oc_fixture")[0]["message"] == (
        "4233.85"
    )
    with pytest.raises(ConversationAccessDenied):
        reopened.load("lark:oc_fixture", owner_id="local")


def test_归属回填不改写已确认的显式归属(tmp_path):
    """M1：启动回填只碰仍是默认 local 的旧行，已确认的非默认 owner 必须原样保留。"""
    path = tmp_path / "old.db"
    _legacy_db(path, with_owner=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE conversation SET owner_id = 'lark:oc_explicit' WHERE id = 'lark:oc_fixture'"
    )
    conn.commit()
    conn.close()

    store = SqliteConversationStore(path)
    assert store.load("lark:oc_fixture", owner_id="lark:oc_explicit") is not None
    assert store.messages("lark:oc_fixture", owner_id="lark:oc_explicit")[0]["message"] == (
        "4233.85"
    )
    with pytest.raises(ConversationAccessDenied):
        store.load("lark:oc_fixture", owner_id="lark:oc_fixture")
    # 网页默认账号仍只能看到自己的会话
    assert [item.id for item in store.list_recent(owner_id="local")] == ["web1"]
    store._conn.close()

    # 每次启动都会重跑回填：已确认的归属在第二次启动后仍不能被改写
    reopened = SqliteConversationStore(path)
    assert reopened.load("lark:oc_fixture", owner_id="lark:oc_explicit") is not None
    with pytest.raises(ConversationAccessDenied):
        reopened.load("lark:oc_fixture", owner_id="lark:oc_fixture")


def test_拒绝补meta列时查询模式仍能落库并重开(tmp_path, monkeypatch):
    """R6：老库补不上 `meta_json` 时，模式必须从必填的 `intent_json` 里活下来。

    以前模式只写 `meta`，补列被拒的老库重开后 meta={} 被当成 knowledge，
    原 MCS/Ossie 条件复跑直接被 409 挡住。
    """
    path = tmp_path / "old.db"
    _legacy_db(path, with_owner=True)

    def deny_alter_turn(action, arg1, arg2, dbname, trigger):
        if action == sqlite3.SQLITE_ALTER_TABLE and arg2 == "turn":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    real_connect = _connect_with_authorizer(monkeypatch, deny_alter_turn)
    store = SqliteConversationStore(path)

    conversation = Conversation(id="mcs1", owner_id="local")
    conversation.add(
        Turn(
            question="按条件查 MCS",
            intent=Intent(query_mode="mcs"),
            answer="42",
            ok=True,
        )
    )
    store.save(conversation)

    messages = store.messages("mcs1", owner_id="local")
    assert messages[-1]["meta"] == {}, "这个老库确实没有 meta 列"
    assert messages[-1]["query_mode"] == "mcs", "模式要从必填列里读回来"
    store._conn.close()

    # 解除限制重开：可选列补上后，模式仍然一致（两种写法不打架）
    import src.history as history_mod

    monkeypatch.setattr(history_mod.sqlite3, "connect", real_connect)
    reopened = SqliteConversationStore(path)
    assert reopened.messages("mcs1", owner_id="local")[-1]["query_mode"] == "mcs"
    loaded = reopened.load("mcs1", owner_id="local")
    assert loaded.last_turn().intent.query_mode == "mcs"


def test_归属列补不上时读写都按拒绝处理(tmp_path, monkeypatch):
    """无法确认归属时 fail-closed：不列、不读、不写、不删。"""
    path = tmp_path / "old.db"
    _legacy_db(path, with_owner=False)

    def deny_alter(action, arg1, arg2, dbname, trigger):
        if action == sqlite3.SQLITE_ALTER_TABLE and arg2 == "conversation":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    _connect_with_authorizer(monkeypatch, deny_alter)
    store = SqliteConversationStore(path)

    assert store.list_recent(owner_id="local") == []
    assert store.messages("web1", owner_id="local") == []
    assert store.meta("web1", owner_id="local") is None
    assert store.delete("web1", owner_id="local") is False
    with pytest.raises(ConversationAccessDenied):
        store.load("web1", owner_id="local")

    conversation = Conversation(id="new", owner_id="local")
    conversation.add(_turn("写不进去"))
    with pytest.raises(ConversationAccessDenied):
        store.save(conversation)
