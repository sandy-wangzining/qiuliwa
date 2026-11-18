"""查询审计：**谁**、什么时候、问了什么、查到没有、花了多少。

为什么要有它（而不是只看日志）：日志是**滚动**的——重启就没了、也没法按人/按天查，
而"上周那笔数是谁查的、当时走的是哪条路"只有落库才答得上来。审计是上集群的硬前提
（合规和排障都要求可回溯），而且**它不能补录**：今天不记，今天这一批就永远没有。

记什么：问题原文、来源（网页是 IP、飞书是 chat_id、命令行标 cli）、会话 id、
终止原因（`final_answer` / 预算耗尽 / 工具没调……）、轮数、工具调用次数、错误分桶、
耗时、成功与否。

**不记 SQL 原文与结果数据**：那两样在 `history.db` 的 `turn` 表里。审计表回答的是
"谁查了什么"，再存一份数据副本只会带来两处不一致，还扩大泄露面。

写失败**绝不影响这一轮**：审计是旁路，磁盘满 / 库锁住都只该留一条告警
（同 `notify` 的处置：通知发不出去不能让取数挂掉）。
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path

from src.config import get_settings

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    at            REAL NOT NULL,
    source        TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    question      TEXT NOT NULL DEFAULT '',
    ok            INTEGER NOT NULL DEFAULT 0,
    termination   TEXT NOT NULL DEFAULT '',
    rounds        INTEGER NOT NULL DEFAULT 0,
    tool_calls    INTEGER NOT NULL DEFAULT 0,
    tool_errors   TEXT NOT NULL DEFAULT '{}',
    elapsed_ms    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS audit_at ON audit(at DESC);
"""

#: 保留多少行。审计要能回溯，但不是无限留——按"一问一行"算，两万行够看几个月，
#: 而 SQLite 里两万行只有几 MB。
DEFAULT_KEEP = 20000


class AuditLog:
    """一问一行。线程安全（网页那条路在工作线程里调）。"""

    def __init__(self, path: Path, keep: int = DEFAULT_KEEP) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._keep = keep
        self._lock = threading.Lock()
        # 关掉线程检查 + 加锁：连接在主线程建、写入在工作线程里发生（同 history）
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            # WAL：`python -m src.audit --recent` 是**另一个进程**在读，而服务那侧在写。
            # 不开的话两者会互相等（同 history 的取舍）。它是个持久属性，设一次就够。
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def record(
        self,
        *,
        question: str,
        source: str = "",
        conversation_id: str = "",
        ok: bool = False,
        termination: str = "",
        rounds: int = 0,
        tool_calls: int = 0,
        tool_errors: dict | None = None,
        elapsed_ms: int = 0,
    ) -> None:
        """记一轮。**任何异常都只告警**——审计是旁路，不能让它把取数带崩。"""
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    "INSERT INTO audit (at, source, conversation_id, question, ok, termination,"
                    " rounds, tool_calls, tool_errors, elapsed_ms)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        time.time(),
                        source,
                        conversation_id,
                        question,
                        1 if ok else 0,
                        termination,
                        int(rounds),
                        int(tool_calls),
                        json.dumps(tool_errors or {}, ensure_ascii=False),
                        int(elapsed_ms),
                    ),
                )
                self._prune_locked()
        except Exception as e:  # noqa: BLE001 - 审计写失败绝不能影响这一轮
            logger.warning("审计落库失败（不影响本次结果）：%s", e)

    def _prune_locked(self) -> None:
        """只留最近 `keep` 行。调用方持锁。

        **超限才删，而且按 id 阈值删。** 原先每次插入都跑一遍
        `DELETE ... WHERE id NOT IN (SELECT id ... ORDER BY id DESC LIMIT ?)`——
        那是 O(表大小) 的全表比较（实测 2 万行时 8.5ms/次；换成 id 阈值 0.48ms/次，
        约 18 倍）。本机 `commit` 慢（Temp 目录 + Defender，~56ms）把它掩盖了，
        但在 `commit` 快的环境（Linux 容器通常 ~1ms）它会反过来成为审计的主要开销。
        先 `COUNT` 一下再决定删不删：正常轮次（没超上限）只多一次计数。

        `keep <= 0` 表示**不剪枝**（同 `QIULIWA_OUTPUT_KEEP=0` 的约定：0 = 不清理）。
        """
        if self._keep <= 0:
            return
        total = int(self._conn.execute("SELECT COUNT(1) FROM audit").fetchone()[0])
        if total <= self._keep:
            return
        # 第 `keep` 新的那一行的 id；删掉比它旧的，正好留下最新 keep 行
        row = self._conn.execute(
            "SELECT id FROM audit ORDER BY id DESC LIMIT 1 OFFSET ?", (self._keep - 1,)
        ).fetchone()
        if row is not None:
            self._conn.execute("DELETE FROM audit WHERE id < ?", (row[0],))

    def recent(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
            ).fetchall()
        return [dict(row) for row in rows]

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(1) FROM audit").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()


#: 进程内共用一份（和 `web._conversations` 同一个取舍：懒建、进程级）。
_LOG: AuditLog | None = None
_LOG_LOCK = threading.Lock()


def default_log() -> AuditLog:
    """默认那份审计库：`data/audit.db`。懒建——import 期不碰磁盘。"""
    global _LOG
    with _LOG_LOCK:
        if _LOG is None:
            _LOG = AuditLog(get_settings().data_dir / "audit.db")
    return _LOG


def record_turn(
    *,
    question: str,
    result_metrics: dict | None,
    ok: bool,
    source: str = "",
    conversation_id: str = "",
    elapsed_ms: int = 0,
) -> None:
    """把一轮的结果按审计字段落库。`result_metrics` 就是 `AgentResult.metrics`。

    **谁都能调、谁都别怕调**：内部吞掉所有异常（见 `AuditLog.record`）。
    """
    metrics = result_metrics or {}
    try:
        log = default_log()
    except Exception as e:  # noqa: BLE001 - 审计初始化失败也不能丢掉已经查到的结果
        logger.warning("审计初始化失败（不影响本次结果）：%s", e)
        return
    log.record(
        question=question,
        source=source,
        conversation_id=conversation_id,
        ok=ok,
        termination=str(metrics.get("termination_reason") or ""),
        rounds=int(metrics.get("rounds") or 0),
        tool_calls=int(metrics.get("tool_calls_total") or 0),
        tool_errors=metrics.get("tool_error_counts") or {},
        elapsed_ms=elapsed_ms,
    )


def main(argv: list[str] | None = None) -> int:
    """`python -m src.audit --recent 20`：看最近查了什么。"""
    parser = argparse.ArgumentParser(description="看查询审计（谁在什么时候问了什么、查到没有）")
    parser.add_argument("--recent", type=int, default=20, help="看最近多少条（默认 20）")
    parser.add_argument("--db", type=Path, default=None, help="审计库路径（默认 data/audit.db）")
    args = parser.parse_args(argv)

    log = AuditLog(args.db) if args.db else default_log()
    rows = log.recent(args.recent)
    if not rows:
        print(f"审计库还是空的（{log.path}）")
        return 0
    print(f"共 {log.count()} 条，最近 {len(rows)} 条（{log.path}）：\n")
    for row in rows:
        when = time.strftime("%m-%d %H:%M:%S", time.localtime(row["at"]))
        flag = "✓" if row["ok"] else "✗"
        errors = json.loads(row["tool_errors"] or "{}")
        error_text = f" 错误={errors}" if errors else ""
        print(
            f"{flag} {when}  {row['elapsed_ms'] / 1000:5.1f}s  "
            f"{row['rounds']}轮/{row['tool_calls']}次  {row['termination'] or '-'}  "
            f"[{row['source'] or '-'}]{error_text}\n"
            f"    {row['question']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
