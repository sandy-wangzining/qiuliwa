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
from src.models import Intent, QueryConditions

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


def _row_value(row: sqlite3.Row, name: str, default: Any) -> Any:
    """读一行里**可能不存在**的列。

    老库补列失败（只读、被拒）时 `SELECT *` 的行里没有 `queries_json` /
    `meta_json`，直接 `row["…"]` 会抛 IndexError，整个会话打不开。可选列缺了
    就按空列表 / 空对象读——历史正文还能看，比整页 500 好。
    """
    try:
        return row[name]
    except (IndexError, KeyError):
        return default


def _row_query_mode(row: sqlite3.Row) -> str:
    """这一轮属于哪种查询模式（knowledge / ossie / mcs）。

    `meta_json` 是可选的补列，老库补列被拒时不存在；模式因此在写入时也放进了
    必填的 `intent_json`（见 `Intent.query_mode`）。读的时候两边都认：
    `meta` 是新一代写法，`intent` 是补列失败时的兜底。老库（模式功能之前）
    两边都没有 → 空串，调用方按 knowledge 处理。
    """
    meta = _loads_dict(_row_value(row, "meta_json", "{}"), "卡片元信息")
    mode = meta.get("query_mode")
    if mode:
        return str(mode)
    try:
        intent = json.loads(row["intent_json"] or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(intent, dict):
        return ""
    return str(intent.get("query_mode") or "")


def _row_conditions(row: sqlite3.Row) -> tuple[dict[str, Any] | None, bool]:
    """这一轮的已确认查询条件，以及"取数回答却恢复不了条件"的标记。

    条件优先取 `meta_json.query_conditions`（首轮 SSE 返回的就是它）。老库补列
    被拒时那一列整列不存在，条件会丢——但 `intent_json` 是建表就有的必填列，
    而首轮 SSE 里的条件本身就是 `QueryConditions.from_intent(intent)` 的产物，
    所以从持久化的 intent 还原的是**同一份条件**：过滤、排序、LIMIT、时间口径
    都能照原样复跑，滚动时间还会按执行日重算。

    这一轮明明是取数回答（`turn.metric` 非空）、又不是归因轮，却两边都还原不出
    条件时返回 `lost=True`，让前端明确提示"不能一键复跑"，而不是把用户送进
    一个空条件编辑器。
    """
    meta = _loads_dict(_row_value(row, "meta_json", "{}"), "卡片元信息")
    conditions = meta.get("query_conditions")
    if isinstance(conditions, dict) and conditions.get("metric"):
        return conditions, False
    if not (row["metric"] or row["metric_name"]):
        return None, False
    # 失败轮不能从 intent 兜底还原条件：整段拒答这类轮次一旦还原出逐日条件，
    # 历史里就能「一键复跑」出与拒答相反的结果。失败轮自己就是答案，不给条件。
    if not row["ok"]:
        return None, False
    try:
        intent = Intent.model_validate(json.loads(row["intent_json"] or "{}"))
    except Exception:  # noqa: BLE001 — 坏 intent 不该让会话打不开，按"条件丢失"处理
        return None, True
    if intent.attribution:
        # 归因轮的凭据是 queries 对账区，本来就没有单一可复跑条件。
        return None, False
    if not intent.metric:
        return None, True
    try:
        return QueryConditions.from_intent(intent).model_dump(), False
    except Exception:  # noqa: BLE001 — 校验不过就明确降级，不猜
        return None, True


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

        **每一步都独立兜底**，不能一处失败就跳过后面的迁移：
        `turn` 的可选列补不上（只读、被 authorizer 拒绝）时，`conversation.owner_id`
        仍然必须补——否则后面所有按归属过滤的读写都会报 `no such column`。

        归属迁移是**可重试**的：`owner_id` 列可能在上一次启动时已经加上，但
        `UPDATE ... owner_id` 被拒，旧飞书行停在默认的 `'local'`。每次启动都重跑
        这条幂等回填（权限恢复后即可自愈），并在读出时把「id 是 `lark:*`、
        归属却还是 `local`」的行当作**归属未确认**，对网页账号一律隐藏。

        **补列失败不能拦住服务启动**。这个 store 是模块级构造的
        （`web.py` 的 `_conversations`），异常会一路穿出 import——历史读不了事小，
        整个服务起不来事大。
        """
        self._owner_ready = False
        self._owner_backfill_ok = False
        self._turn_columns: set[str] = set()

        try:
            self._turn_columns = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(turn)")
            }
        except sqlite3.Error as e:
            logger.warning("会话库读取 turn 表结构失败：%s", e)

        for name, ddl in _ADDED_COLUMNS:
            if name in self._turn_columns:
                continue
            try:
                self._conn.execute(ddl)
                self._turn_columns.add(name)
                logger.info("会话库补列：turn.%s", name)
            except sqlite3.Error as e:
                # `duplicate column name` = 别人抢先补好了，不是错
                if "duplicate column" in str(e).lower():
                    self._turn_columns.add(name)
                else:
                    logger.warning("会话库补列失败 turn.%s（该列按空值读）：%s", name, e)

        columns: set[str] = set()
        try:
            columns = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(conversation)")
            }
        except sqlite3.Error as e:
            logger.warning("会话库读取 conversation 表结构失败：%s", e)
        if "owner_id" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE conversation ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'local'"
                )
                columns.add("owner_id")
            except sqlite3.Error as e:
                if "duplicate column" in str(e).lower():
                    columns.add("owner_id")
                else:
                    logger.warning(
                        "会话库补列失败 conversation.owner_id（归属未确认，"
                        "历史读写按拒绝处理）：%s",
                        e,
                    )
        if "owner_id" in columns:
            self._owner_ready = True
            # **每次启动都回填**，不只在新加列时：上一次 UPDATE 可能被权限拒绝，
            # 旧飞书行的 owner_id 停在默认 'local'。幂等，且只碰**仍是默认归属**的
            # `lark:*` 行——已经显式确认过的 owner 不能被这次回填改写。
            try:
                self._conn.execute(
                    "UPDATE conversation SET owner_id = id "
                    "WHERE id GLOB 'lark:*' AND owner_id = 'local'"
                )
                self._owner_backfill_ok = True
            except sqlite3.Error as e:
                logger.warning(
                    "飞书会话归属回填失败（旧飞书历史暂不可访问）：%s", e
                )
        try:
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversation_owner "
                "ON conversation(owner_id, updated_at DESC)"
            )
        except sqlite3.Error as e:
            logger.warning("会话库创建归属索引失败（不影响读写）：%s", e)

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
        if not self._owner_ready:
            # 归属列补不上 = 归属未确认。**拒绝访问**，不能退回"谁都能读"——
            # 那正好会把旧飞书历史暴露给网页默认账号。
            raise ConversationAccessDenied("会话归属未确认，暂不能读取历史")
        with self._lock:
            row = self._conn.execute(
                "SELECT id, owner_id, created_at, updated_at FROM conversation WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                return None
            if row["owner_id"] != owner_id:
                raise ConversationAccessDenied("会话不存在或无访问权限")
            if row["owner_id"] == "local" and row["id"].startswith("lark:"):
                # 归属回填没跑完（例如上一次启动时 UPDATE 被拒）：
                # 这行的真实归属还没确认，网页默认账号不能读、更不能接着问。
                raise ConversationAccessDenied("会话归属未确认，暂不能读取历史")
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
            queries=_loads_list(_row_value(row, "queries_json", "[]"), "归因查询记录"),
            answer=row["message"],
            ok=bool(row["ok"]),
            is_followup=bool(row["is_followup"]),
            # **这个字段漏了会静默毁数据**，不只是"显示不出来"：`save()` 是**整轮
            # upsert**（每一轮都带 `meta_json = excluded.meta_json` 写回去），
            # 所以只要 `load()` 还原时漏掉它，追问一轮就会把**老轮次**的口径
            # 覆盖成 `{}`——不可逆，而且没有任何日志。
            # 前端拿它渲染口径卡片，丢了之后用户重开会话看到一条既没有口径、
            # 也没有任何解释的旧回答。
            meta=_loads_dict(_row_value(row, "meta_json", "{}"), "卡片元信息"),
        )

    def list_recent(self, limit: int = 50, *, owner_id: str = "local") -> list[ConversationMeta]:
        if not self._owner_ready:
            return []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.id, c.title, c.created_at, c.updated_at,
                       (SELECT COUNT(1) FROM turn t WHERE t.conversation_id = c.id) AS turn_count
                FROM conversation c
                WHERE c.owner_id = ?
                  -- 归属回填没跑完的飞书行（owner 还是默认 local）对网页账号隐藏；
                  -- 正确回填后 owner_id = id，只有飞书自己按 id 查得到。
                  AND NOT (c.owner_id = 'local' AND c.id GLOB 'lark:*')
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
        if not self._owner_ready:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT c.id, c.title, c.created_at, c.updated_at,
                       (SELECT COUNT(1) FROM turn t WHERE t.conversation_id = c.id) AS turn_count
                FROM conversation c
                WHERE c.id = ? AND c.owner_id = ?
                  AND NOT (c.owner_id = 'local' AND c.id GLOB 'lark:*')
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
        if not self._owner_ready:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.* FROM turn t JOIN conversation c ON c.id = t.conversation_id "
                "WHERE c.id = ? AND c.owner_id = ? "
                "AND NOT (c.owner_id = 'local' AND c.id GLOB 'lark:*') "
                "ORDER BY t.seq DESC LIMIT ?",
                (conversation_id, owner_id, max(1, int(limit))),
            ).fetchall()
        rows.reverse()  # 上面为了取"最近 N 轮"倒着查，这里转回升序——前端按下标渲染
        messages = []
        for r in rows:
            conditions, conditions_lost = _row_conditions(r)
            messages.append(
                {
                    "seq": r["seq"],
                    "question": r["question"],
                    "message": r["message"],
                    "sql": r["sql"],
                    # 归因那一轮每次查了什么、口径有没有被改窄——重开会话也要看得到，
                    # 那是用户唯一的对账凭据
                    "queries": _loads_list(_row_value(r, "queries_json", "[]"), "归因查询记录"),
                    # 一行坏数据（写了一半、手工改过）不该让整个会话打不开
                    "chart": _loads_or_none(r["chart_json"]),
                    "metric": r["metric_name"] or r["metric"],
                    # 卡片的口径 / 注意事项 / 来源表：重开会话时它们和数字一样重要
                    # （没有它，同一个回答"实时看"和"事后看"内容不一样）
                    "meta": _loads_dict(_row_value(r, "meta_json", "{}"), "卡片元信息"),
                    # 可复跑的已确认条件：meta 丢了也要从 intent 还原等价条件，
                    # 否则老库重开只能按默认模式继续，过滤 / 排序 / LIMIT 全丢。
                    "query_conditions": conditions,
                    "conditions_lost": conditions_lost,
                    # 实际统计日期（「昨天」被解析成的具体日期）：前端「按原日期
                    # 重查」动作用它把滚动时间词钉回原来的日子。
                    "resolved_time": r["resolved_time"],
                    # 模式：meta 丢失（老库补列被拒）时从 intent 兜底，重开历史
                    # 不能把 MCS/Ossie 会话误判成 knowledge。
                    "query_mode": _row_query_mode(r),
                    "ok": bool(r["ok"]),
                    "is_followup": bool(r["is_followup"]),
                    "created_at": r["created_at"],
                }
            )
        return messages

    # ---- 写 ----

    def save(self, conversation: Conversation) -> None:
        """整轮 upsert。按 `turn.seq` 写，所以重复保存同一轮是幂等的，
        也不会因为列表下标变了而把某一轮的正文写到别的行上。

        老库补列失败时，**可选列从 INSERT 里省略**（按数据库默认值），正文照样
        能落库；归属未确认时整条写入拒绝——不能让一个未确认归属的会话先写进去、
        之后再被默认账号读到。
        """
        if not self._owner_ready:
            raise ConversationAccessDenied("会话归属未确认，暂不能写入历史")
        if conversation.owner_id == "local" and conversation.id.startswith("lark:"):
            raise ConversationAccessDenied("会话归属未确认，暂不能写入历史")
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
                row_optional = [
                    (name, value)
                    for name, value in (
                        ("queries_json", json.dumps(turn.queries, ensure_ascii=False)),
                        ("meta_json", json.dumps(turn.meta, ensure_ascii=False)),
                    )
                    if name in self._turn_columns
                ]
                columns = [
                    "conversation_id", "seq", "question", "message", "sql", "metric",
                    "metric_name", "partition_clause", "resolved_time", "chart_json",
                    "ok", "is_followup", "intent_json", "created_at",
                    *(name for name, _ in row_optional),
                ]
                values = [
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
                    now,
                    *(value for _, value in row_optional),
                ]
                updates = [
                    "question = excluded.question", "message = excluded.message",
                    "sql = excluded.sql", "metric = excluded.metric",
                    "metric_name = excluded.metric_name",
                    "partition_clause = excluded.partition_clause",
                    "resolved_time = excluded.resolved_time",
                    "chart_json = excluded.chart_json",
                    "ok = excluded.ok", "is_followup = excluded.is_followup",
                    "intent_json = excluded.intent_json",
                    *(f"{name} = excluded.{name}" for name, _ in row_optional),
                ]
                self._conn.execute(
                    f"INSERT INTO turn ({', '.join(columns)}) "
                    f"VALUES ({', '.join('?' * len(columns))}) "
                    f"ON CONFLICT(conversation_id, seq) DO UPDATE SET {', '.join(updates)}",
                    tuple(values),
                )
        # **写完才清脏**：写失败时保持脏，下一次 save 还会带上它（配合 `_write` 的
        # 回滚，不会出现"以为写了其实没写"）
        conversation.mark_saved()

    def delete(self, conversation_id: str, *, owner_id: str = "local") -> bool:
        if not self._owner_ready:
            return False
        with self.lock_for(conversation_id), self._write():
            cursor = self._conn.execute(
                "DELETE FROM conversation WHERE id = ? AND owner_id = ? "
                "AND NOT (owner_id = 'local' AND id GLOB 'lark:*')",
                (conversation_id, owner_id),
            )
            if cursor.rowcount:
                self._conn.execute("DELETE FROM turn WHERE conversation_id = ?", (conversation_id,))
            return bool(cursor.rowcount)
