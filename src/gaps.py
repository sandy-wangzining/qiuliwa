"""缺口台账：没录入的指标被问了几次、什么时候问的。

知识库里该有哪些指标，**是用户问出来的**。但没有台账时每一次"未录入"都是孤立的——
同一个指标被问 5 次和被问 1 次看起来一模一样，"先补哪个"只能拍脑袋。
有了台账，优先级是算出来的：按被问次数排。

存在 SQLite 里（和对话历史同一个 `data/` 目录），理由是**重启不丢**：
"被问过几次"是个跨天累积的判断，进程内的计数器一重启就归零，
而这个数字恰恰要跨天才有意义。

同一个指标被反复问也只推一次通知（节流），但**每一次都会计数**——
节流管的是别刷屏，计数管的是优先级，两件事。
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS missing_metric (
    metric        TEXT PRIMARY KEY,
    hits          INTEGER NOT NULL DEFAULT 0,
    first_seen    REAL NOT NULL,
    last_seen     REAL NOT NULL,
    last_question TEXT NOT NULL DEFAULT '',
    last_notified REAL NOT NULL DEFAULT 0
);
"""

# 同一个指标多久之内不重复推。一小时够用了——真要高频，说明它确实该建卡片。
THROTTLE_SECONDS = 3600


@dataclass
class GapEntry:
    metric: str
    hits: int
    first_seen: float
    last_seen: float
    last_question: str

    @property
    def is_repeat(self) -> bool:
        return self.hits > 1


def _normalize(metric: str) -> str:
    """归一化到能合并的程度：去空白、大小写统一。

    再往深的合并（「付费率」vs「付费比率」）要靠语义判断，这里不做——
    宁可留两条让维护者自己合，也不要合并错了把一个真实需求吞掉。
    """
    return " ".join((metric or "").split()).lower()


class GapLedger:
    """未录入指标的计数器。失败一律吞掉——它只是个辅助记录，不能影响取数。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False：通知在守护线程里发，连接可能在主线程建。
        # timeout 调大 + WAL，与 `history.py` 同一套理由：默认的 5 秒在
        # "另一个进程持着写锁"时不够，而超时会被这一层吞成一条 warning——
        # 台账丢了几笔，排"先补哪个指标"的时候就少算了几票，没人会注意到。
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ---- 写 ----

    @contextlib.contextmanager
    def _write(self) -> Iterator[None]:
        """写事务：**成功才提交，出错一定回滚**（与 `history.py` 同一套理由）。

        只在成功路径 commit 的话，一条语句抛异常之后锁会释放、**事务却还开着**：
        连接一直持着写锁，别的进程要等到 `timeout`（30 秒）才失败。
        而且下一次写入成功时会把上一次以为失败的那批一起提交——
        "记账失败"的日志和库里的实际内容对不上。
        """
        with self._lock:
            try:
                yield
            except BaseException:
                self._conn.rollback()
                raise
            else:
                self._conn.commit()

    def record(self, metric: str, question: str = "") -> int:
        """记一次"没录入"，返回累计被问次数。"""
        key = _normalize(metric)
        if not key:
            return 0
        now = time.time()
        with self._write():
            self._conn.execute(
                """
                INSERT INTO missing_metric (metric, hits, first_seen, last_seen, last_question)
                VALUES (?, 1, ?, ?, ?)
                ON CONFLICT(metric) DO UPDATE SET
                    hits = hits + 1,
                    last_seen = excluded.last_seen,
                    last_question = excluded.last_question
                """,
                (key, now, now, question[:500]),
            )
            row = self._conn.execute(
                "SELECT hits FROM missing_metric WHERE metric = ?", (key,)
            ).fetchone()
        return int(row["hits"]) if row else 0

    def mark_notified(self, metric: str, at: float | None = None) -> None:
        """记下"推过了"。`at` 可以指定时间——测试要模拟"一小时前推过"。"""
        with self._write():
            self._conn.execute(
                "UPDATE missing_metric SET last_notified = ? WHERE metric = ?",
                (time.time() if at is None else at, _normalize(metric)),
            )

    # ---- 读 ----

    def should_notify(self, metric: str, throttle: float = THROTTLE_SECONDS) -> bool:
        """最近推过就不推。节流只管刷屏，不影响计数。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT last_notified FROM missing_metric WHERE metric = ?",
                (_normalize(metric),),
            ).fetchone()
        if not row:
            return True
        return time.time() - float(row["last_notified"]) >= throttle

    def entry(self, metric: str) -> GapEntry | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM missing_metric WHERE metric = ?", (_normalize(metric),)
            ).fetchone()
        return _to_entry(row) if row else None

    def backlog(self, resolved: set[str] | None = None, limit: int = 20) -> list[GapEntry]:
        """还没补上的缺口，按被问次数排。

        `resolved` 是知识库现在认识的名字（指标名 + 别名）。补完卡片之后，
        旧记录会从这里消失——不然台账会越积越多，真正该补的反而看不见了。
        """
        known = {_normalize(name) for name in (resolved or set())}
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM missing_metric ORDER BY hits DESC, last_seen DESC"
            ).fetchall()
        return [entry for row in rows if (entry := _to_entry(row)).metric not in known][:limit]

    def reset(self) -> int:
        """清空台账，返回清掉了几条。

        什么时候该用：调试、跑测试、或者换了一批指标要重新开始攒。
        清的是**全部**记录，包括计数和历史——补过的卡片本来就不该还挂在这里。
        """
        with self._write():
            cursor = self._conn.execute("DELETE FROM missing_metric")
        return cursor.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _to_entry(row: sqlite3.Row) -> GapEntry:
    return GapEntry(
        metric=row["metric"],
        hits=int(row["hits"]),
        first_seen=float(row["first_seen"]),
        last_seen=float(row["last_seen"]),
        last_question=row["last_question"] or "",
    )


_LEDGER: GapLedger | None = None
_LEDGER_LOCK = threading.Lock()


def get_ledger() -> GapLedger | None:
    """进程内单例。建不起来就返回 None——台账是辅助，不该拖垮取数。"""
    global _LEDGER
    if _LEDGER is not None:
        return _LEDGER
    with _LEDGER_LOCK:
        if _LEDGER is None:
            try:
                from src.config import get_settings

                # 走配置里的 data_dir：测试/冒烟时指到临时目录，不污染使用者的真实台账
                _LEDGER = GapLedger(get_settings().data_dir / "gaps.db")
            except Exception as e:  # noqa: BLE001
                logger.warning("缺口台账初始化失败，本次不记录：%s", e)
                return None
    return _LEDGER
