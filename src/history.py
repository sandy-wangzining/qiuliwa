"""历史对话：存下来、列出来、能接着聊。

存在本地 SQLite 里（`data/history.db`）。理由：零部署、跨平台、重启不丢，
而且用户能直接拿 SQL 去看——取数工具的历史本身就是数据。

**要能"接着聊"，光存问答文本不够**：多轮追问靠的是上一轮的意图槽位
（`Conversation.last_intent()`）。所以每一轮都把 intent 一起存下来，
重新打开旧对话时能原样恢复，而不是退化成"新会话"。
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.conversation import Conversation, Turn
from src.models import Intent

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation (
    id          TEXT PRIMARY KEY,
    owner_id    TEXT NOT NULL DEFAULT 'local',
    title       TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS turn (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    question        TEXT NOT NULL DEFAULT '',
    message         TEXT NOT NULL DEFAULT '',
    sql             TEXT NOT NULL DEFAULT '',
    metric          TEXT NOT NULL DEFAULT '',
    metric_name     TEXT NOT NULL DEFAULT '',
    partition_clause TEXT NOT NULL DEFAULT '',
    resolved_time   TEXT NOT NULL DEFAULT '',
    chart_json      TEXT NOT NULL DEFAULT '',
    ok              INTEGER NOT NULL DEFAULT 0,
    is_followup     INTEGER NOT NULL DEFAULT 0,
    intent_json     TEXT NOT NULL DEFAULT '{}',
    queries_json    TEXT NOT NULL DEFAULT '[]',
    meta_json       TEXT NOT NULL DEFAULT '{}',
    created_at      REAL NOT NULL,
    UNIQUE (conversation_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_turn_conv ON turn (conversation_id, seq);
"""

# `CREATE TABLE IF NOT EXISTS` 对已存在的表是空操作，所以后加的列必须单独补。
# 格式是 (列名, 建列语句)——加列时往这里追加一条即可，不用手写迁移。
_ADDED_COLUMNS = (
    ("queries_json", "ALTER TABLE turn ADD COLUMN queries_json TEXT NOT NULL DEFAULT '[]'"),
    ("meta_json", "ALTER TABLE turn ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'"),
)

TITLE_MAX = 40


class ConversationAccessDenied(PermissionError):
    """会话不属于当前身份。"""


@dataclass
class ConversationMeta:
    """侧边栏要显示的东西——不带正文，列表才轻。"""

    id: str
    title: str
    created_at: float
    updated_at: float
    turn_count: int = 0

    @property
    def updated_at_text(self) -> str:
        return time.strftime("%m-%d %H:%M", time.localtime(self.updated_at))


def make_title(question: str) -> str:
    text = " ".join((question or "").split())
    return text[:TITLE_MAX] + ("…" if len(text) > TITLE_MAX else "") or "（空对话）"


def _loads_or_none(text: str, what: str = "图表配置") -> Any:
    """坏 JSON 退化成 None，而不是让整个接口 500。"""
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        logger.warning("会话里的%s不是合法 JSON，本次按空处理", what)
        return None


def _loads_list(text: str, what: str) -> list:
    """坏 JSON、或者 JSON 合法但不是数组（手工改过），都退化成空列表。

    一行脏数据不该让整个会话打不开——和 `chart` / `intent` 那两条同一个纪律。
    """
    data = _loads_or_none(text, what)
    return data if isinstance(data, list) else []


def _loads_dict(text: str, what: str) -> dict:
    """同上，但退化成空 dict（给 `meta_json` 用）。"""
    data = _loads_or_none(text, what)
    return data if isinstance(data, dict) else {}


class _ConversationLock:
    """会话锁的**租约**：`with` 出去时还掉，租期内不允许被淘汰。

    为什么不直接把 `threading.Lock` 交出去：淘汰 LRU 时只能看 `locked()`，而"刚返回、
    调用方还没 acquire"的那一瞬看起来也是没被持有——那一瞬被淘汰掉，同一会话就会落到
    **两把不同的锁**上，两个请求同时改同一份历史、后写的把先写的整轮盖掉。
    租约在 `lock_for` 里就登记（早于返回），调用方 `with` 结束时还掉。

    只实现 `with` 需要的那两个方法，供会话请求和删除共用。
    """

    __slots__ = ("_conversation_id", "_lock", "_store")

    def __init__(
        self, store: SqliteConversationStore, conversation_id: str, lock: threading.Lock
    ) -> None:
        self._store = store
        self._conversation_id = conversation_id
        self._lock = lock

    def __enter__(self) -> _ConversationLock:
        self._lock.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self._lock.release()
        self._store._release_lease(self._conversation_id)


class SqliteConversationStore:
    """会话的持久化。按 id 取回时会连着历史轮次一起恢复。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 网页入口在工作线程里跑取数，连接是主线程建的——关掉线程检查并加锁。
        # timeout 调大：默认 5 秒在"另一个进程正持着写锁"时不够（`run.py --reload`
        # 的 reloader 与工作进程、或将来起了多实例），超时的表现是 `database is locked`
        # 被上层吞成一条 warning——用户看到答案、历史里却没有，最难查的那种丢数据。
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            # WAL：读不挡写、写不挡读。默认的 delete 模式下，一次长读会让所有写请求
            # 排队等锁，而这张表是"每个请求读一次会话、每个回合写一次"。
            self._conn.execute("PRAGMA journal_mode=WAL")
        # 每个会话一把锁，防止同一个会话的并发请求互相覆盖（见 lock_for）
        # 按最近使用排序的会话锁表，超过 _max_locks 就淘汰最久没用过的那把
        self._conv_locks: OrderedDict[str, threading.Lock] = OrderedDict()
        # 已租出、还没还的会话（计数：同一会话可能有两个请求同时在等/在跑）
        self._leases: dict[str, int] = {}
        self._max_locks = 1024
        self._locks_guard = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """给老库补新列。调用方持锁。

        必须是独立的 ALTER：`SCHEMA` 里那些是 `CREATE TABLE IF NOT EXISTS`，
        对**已经存在**的 turn 表一点作用都没有。用户的库里已经有历史问答，
        不能要求删库重来。

        **补列失败不能拦住服务启动**。这个 store 是模块级构造的
        （`web.py` 的 `_conversations`），异常会一路穿出 import——历史读不了事小，
        整个服务起不来事大。两种真实会遇到的失败：

        - 两个实例同时首开一个老库：两边都看到缺列、都去 ALTER，后到的
          `duplicate column name`——那说明列已经补上了，正是想要的结果，吞掉；
        - 库文件只读：补不了列，但读历史照样能用。降级成警告。
        """
        try:
            have = {row["name"] for row in self._conn.execute("PRAGMA table_info(turn)")}
            for name, ddl in _ADDED_COLUMNS:
                if name in have:
                    continue
                try:
                    self._conn.execute(ddl)
                    logger.info("会话库补列：turn.%s", name)
                except sqlite3.OperationalError as e:
                    # `duplicate column name` = 别人抢先补好了，不是错
                    if "duplicate column" not in str(e).lower():
                        raise
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(conversation)")}
            if "owner_id" not in columns:
                try:
                    self._conn.execute(
                        "ALTER TABLE conversation ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'local'"
                    )
                    self._conn.execute("UPDATE conversation SET owner_id = id WHERE id GLOB 'lark:*'")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e).lower():
                        raise
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversation_owner ON conversation(owner_id, updated_at DESC)"
            )
        except sqlite3.Error as e:
            logger.warning("会话库补列失败（不影响读写已有历史）：%s", e)

    @contextlib.contextmanager
    def _write(self) -> Iterator[None]:
        """写事务：**成功才提交，出错一定回滚**。

        只在成功路径 `commit()` 是不够的：任何一条语句抛异常之后，`with self._lock`
        会释放锁、**而事务还开着**——那条连接一直持着写锁，别的进程要等到 `timeout`
        （这里是 30 秒）才失败。会撞上它的有：`run.py --reload` 期间并存的新旧进程、
        第二个实例、以及 README 明确鼓励的"用户自己拿 sqlite CLI 去看历史"。
        WAL 只解决"读挡写"，**写者之间仍然互斥**。

        更阴的一层：下一次写入成功时，会把**上一次以为失败了的那批**一起提交——
        日志说"落库失败"，库里其实有，两边对不上；而进程若在下次写入前退出，
        那批又真的丢了。
        """
        with self._lock, self._conn:
            yield

    def lock_for(self, conversation_id: str) -> _ConversationLock:
        """取该会话的互斥锁（拿到的是**租约**，用 `with` 用）。

        同一个会话的两个请求会各自从库里读出一份 `Conversation`，改完再整轮写回——
        后写的把先写的盖掉，用户看到的是"我上一句白问了"。锁按会话分，不按全局：
        不同会话之间没有理由互相等（一次取数要几十秒）。

        字典有上限：会话 id 是**客户端可控的任意字符串**（带 `conversation_id` 就能起
        一个新会话），无上限的字典就是一个外部可控的内存增长点。
        淘汰跳过两类：**正被持有**的、以及**已租出还没还**的（见 `_ConversationLock`）。
        都跳过的理由是同一个——被淘汰的锁，下一次会以**另一把**锁的身份回来，
        同一会话于是能有两个请求同时改同一份历史，后写的把先写的整轮盖掉。

        一个都淘汰不掉时**照常插入**（字典短暂超出上限）：宁可多占一点内存，
        也不能让同一会话落到两把锁上——那是不可逆的数据丢失。
        真到了那个量级该换的是 Redis 锁（见 README「还差什么」）。
        """
        with self._locks_guard:
            lock = self._conv_locks.get(conversation_id)
            if lock is None:
                if len(self._conv_locks) >= self._max_locks:
                    self._evict_locked_out(conversation_id)
                lock = self._conv_locks[conversation_id] = threading.Lock()
            else:
                self._conv_locks.move_to_end(conversation_id)
            # **租约从这一刻起生效**（不是等调用方 acquire）：淘汰是在 `locked()` 上
            # 判断"有没有人在用"的，而"刚返回、还没 acquire"的那一瞬看起来也是没人用。
            self._leases[conversation_id] = self._leases.get(conversation_id, 0) + 1
            return _ConversationLock(self, conversation_id, lock)

    def _evict_locked_out(self, keep: str) -> None:
        """按 LRU 淘汰，跳过正被持有与已租出的。调用方持 `_locks_guard`。"""
        for key in list(self._conv_locks):
            if len(self._conv_locks) < self._max_locks:
                return
            if key == keep or self._leases.get(key) or self._conv_locks[key].locked():
                continue
            del self._conv_locks[key]

    def _release_lease(self, conversation_id: str) -> None:
        with self._locks_guard:
            remaining = self._leases.get(conversation_id, 0) - 1
            if remaining > 0:
                self._leases[conversation_id] = remaining
            else:
                self._leases.pop(conversation_id, None)

    # ---- 读 ----

    def get_or_create(self, conversation_id: str | None, *, owner_id: str = "local") -> Conversation:
        if conversation_id:
            loaded = self.load(conversation_id, owner_id=owner_id)
            if loaded is not None:
                return loaded
        return Conversation(id=conversation_id or Conversation().id, owner_id=owner_id)

    def load(self, conversation_id: str, *, owner_id: str = "local") -> Conversation | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, owner_id, created_at, updated_at FROM conversation WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                return None
            if row["owner_id"] != owner_id:
                raise ConversationAccessDenied("会话不存在或无访问权限")
            turns = self._conn.execute(
                "SELECT * FROM turn WHERE conversation_id = ? ORDER BY seq",
                (conversation_id,),
            ).fetchall()

        conversation = Conversation(id=row["id"], owner_id=row["owner_id"])
        for item in turns:
            conversation.add(self._row_to_turn(item))
        conversation.updated_at = row["updated_at"]
        # **从库里读回来的轮次不算脏**：它们本来就在库里。不标这一下的话，
        # 每次"打开旧会话接着问"都会把整个会话重写一遍——`add()` 会把每一轮
        # 都记进 `_dirty`，于是增量写在这个最该生效的场景（追问）里反而失效。
        conversation.mark_saved()
        return conversation

    def _row_to_turn(self, row: sqlite3.Row) -> Turn:
        intent = Intent()
        raw = row["intent_json"] or "{}"
        try:
            intent = Intent.model_validate(json.loads(raw))
        except Exception:  # noqa: BLE001 — 老数据格式变了不该让整个会话打不开
            logger.warning(
                "会话 %s 第 %s 轮的 intent 解析失败，按空槽位处理",
                row["conversation_id"],
                row["seq"],
            )
        return Turn(
            question=row["question"],
            intent=intent,
            # 序号从库里读回来，不能重新编号——重新编号会让"重新加载再保存"
            # 把轮次写到错的行上（这正是以前长对话丢前几句的原因）
            seq=int(row["seq"]),
            metric=row["metric"],
            metric_name=row["metric_name"] or row["metric"],
            partition_clause=row["partition_clause"],
            resolved_time=row["resolved_time"],
            sql=row["sql"],
            chart_json=row["chart_json"],
            queries=_loads_list(row["queries_json"], "归因查询记录"),
            answer=row["message"],
            ok=bool(row["ok"]),
            is_followup=bool(row["is_followup"]),
            # **这个字段漏了会静默毁数据**，不只是"显示不出来"：`save()` 是**整轮
            # upsert**（每一轮都带 `meta_json = excluded.meta_json` 写回去），
            # 所以只要 `load()` 还原时漏掉它，追问一轮就会把**老轮次**的口径
            # 覆盖成 `{}`——不可逆，而且没有任何日志。
            # 前端拿它渲染口径卡片，丢了之后用户重开会话看到一条既没有口径、
            # 也没有任何解释的旧回答。
            meta=_loads_dict(row["meta_json"], "卡片元信息"),
        )

    def list_recent(self, limit: int = 50, *, owner_id: str = "local") -> list[ConversationMeta]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.id, c.title, c.created_at, c.updated_at,
                       (SELECT COUNT(1) FROM turn t WHERE t.conversation_id = c.id) AS turn_count
                FROM conversation c
                WHERE c.owner_id = ?
                -- `rowid` 是**并列时的兜底**：`updated_at` 存的是 `time.time()`，而
                -- Windows 上它的粒度约 15.6ms——连着写两次完全可能取到同一个值，
                -- 那时"谁更新"没有信息可依，返回顺序就成了随机（实测把同一条用例循环
                -- 400 次有 131 次红）。按插入顺序倒序排，至少是确定的：新会话在前。
                ORDER BY c.updated_at DESC, c.rowid DESC
                LIMIT ?
                """,
                (owner_id, limit),
            ).fetchall()
        return [
            ConversationMeta(
                id=r["id"],
                title=r["title"] or "（空对话）",
                created_at=r["created_at"],
                updated_at=r["updated_at"],
                turn_count=r["turn_count"],
            )
            for r in rows
        ]

    def meta(self, conversation_id: str, *, owner_id: str = "local") -> ConversationMeta | None:
        """单个会话的元信息。

        **别用 `list_recent(N)` 去找一个会话**：那是"最近 N 条"，第 N+1 条以前的
        会话会被判成"没有这个会话"，而它的数据还在库里——前端点了旧会话什么都不发生，
        用户以为数据丢了。
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT c.id, c.title, c.created_at, c.updated_at,
                       (SELECT COUNT(1) FROM turn t WHERE t.conversation_id = c.id) AS turn_count
                FROM conversation c
                WHERE c.id = ? AND c.owner_id = ?
                """,
                (conversation_id, owner_id),
            ).fetchone()
        if row is None:
            return None
        return ConversationMeta(
            id=row["id"],
            title=row["title"] or "（空对话）",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            turn_count=row["turn_count"],
        )

    def messages(
        self, conversation_id: str, limit: int = 500, *, owner_id: str = "local"
    ) -> list[dict[str, Any]]:
        """给前端渲染历史用的扁平结构：返回**最近 `limit` 轮**，按 seq 升序。

        **要有上限**：这些行里带着 `message` / `sql` / `chart_json` / `queries_json` /
        `meta_json`，一条长回答几 KB，几百轮就是几 MB——而前端是**一次性全渲染**的，
        给它一个没有上限的接口，等于把"一个会话能有多长"变成"进程内存能有多大"。
        500 轮远超任何真实会话（它主要防的是极端值），真到那个量级该做的是分页 UI，
        不是把整份历史塞进一次响应。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.* FROM turn t JOIN conversation c ON c.id = t.conversation_id "
                "WHERE c.id = ? AND c.owner_id = ? ORDER BY t.seq DESC LIMIT ?",
                (conversation_id, owner_id, max(1, int(limit))),
            ).fetchall()
        rows.reverse()  # 上面为了取"最近 N 轮"倒着查，这里转回升序——前端按下标渲染
        return [
            {
                "seq": r["seq"],
                "question": r["question"],
                "message": r["message"],
                "sql": r["sql"],
                # 归因那一轮每次查了什么、口径有没有被改窄——重开会话也要看得到，
                # 那是用户唯一的对账凭据
                "queries": _loads_list(r["queries_json"], "归因查询记录"),
                # 一行坏数据（写了一半、手工改过）不该让整个会话打不开
                "chart": _loads_or_none(r["chart_json"]),
                "metric": r["metric_name"] or r["metric"],
                # 卡片的口径 / 注意事项 / 来源表：重开会话时它们和数字一样重要
                # （没有它，同一个回答"实时看"和"事后看"内容不一样）
                "meta": _loads_dict(r["meta_json"], "卡片元信息"),
                "ok": bool(r["ok"]),
                "is_followup": bool(r["is_followup"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ---- 写 ----

    def save(self, conversation: Conversation) -> None:
        """整轮 upsert。按 `turn.seq` 写，所以重复保存同一轮是幂等的，
        也不会因为列表下标变了而把某一轮的正文写到别的行上。"""
        now = time.time()
        dirty = conversation.dirty_seqs()   # 只写这些轮次，别把整个会话重写一遍
        with self._write():
            cursor = self._conn.execute(
                """
                INSERT INTO conversation (id, owner_id, title, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at
                WHERE conversation.owner_id = excluded.owner_id
                """,
                (conversation.id, conversation.owner_id,
                 make_title(conversation.turns[0].question if conversation.turns else ""),
                 now, now),
            )
            if cursor.rowcount != 1:
                raise ConversationAccessDenied("会话不存在或无访问权限")
            for index, turn in enumerate(conversation.turns):
                # 正常情况下 add() 已经分配过序号；这个兜底是防调用方手工拼 Turn
                seq = turn.seq if turn.seq >= 0 else index
                if seq not in dirty:
                    continue        # 没变过的轮次跳过——见 `Conversation._dirty`
                self._conn.execute(
                    """
                    INSERT INTO turn (conversation_id, seq, question, message, sql, metric,
                                      metric_name, partition_clause, resolved_time, chart_json,
                                      ok, is_followup, intent_json, queries_json, meta_json,
                                      created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id, seq) DO UPDATE SET
                        question = excluded.question, message = excluded.message, sql = excluded.sql,
                        metric = excluded.metric, metric_name = excluded.metric_name,
                        partition_clause = excluded.partition_clause,
                        resolved_time = excluded.resolved_time,
                        chart_json = excluded.chart_json,
                        ok = excluded.ok, is_followup = excluded.is_followup,
                        intent_json = excluded.intent_json,
                        queries_json = excluded.queries_json,
                        meta_json = excluded.meta_json
                    """,
                    (
                        conversation.id,
                        seq,
                        turn.question,
                        turn.answer,
                        turn.sql,
                        turn.metric,
                        turn.metric_name or turn.metric,
                        turn.partition_clause,
                        turn.resolved_time,
                        turn.chart_json,
                        int(turn.ok),
                        int(turn.is_followup),
                        turn.intent.model_dump_json(),
                        json.dumps(turn.queries, ensure_ascii=False),
                        json.dumps(turn.meta, ensure_ascii=False),
                        now,
                    ),
                )
        # **写完才清脏**：写失败时保持脏，下一次 save 还会带上它（配合 `_write` 的
        # 回滚，不会出现"以为写了其实没写"）
        conversation.mark_saved()

    def delete(self, conversation_id: str, *, owner_id: str = "local") -> bool:
        with self.lock_for(conversation_id), self._write():
            cursor = self._conn.execute(
                "DELETE FROM conversation WHERE id = ? AND owner_id = ?", (conversation_id, owner_id)
            )
            if cursor.rowcount:
                self._conn.execute("DELETE FROM turn WHERE conversation_id = ?", (conversation_id,))
            return bool(cursor.rowcount)
