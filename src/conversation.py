"""会话状态：支撑"接着上一轮问"。

设计要点（照实施指南 2.6 节）：**多轮澄清靠会话管理，不靠 agent 循环。**
把上一轮的意图槽位存下来，用户接着问时做"槽位合并"而不是从零解析——
"近7天呢"这种句子单独看没有指标，接上上一轮才有意义。

两个容易做错的地方：

1. **存 `time.expr`（"昨天"）而不是 `resolved`（"20260924"）。**
   用户两天后再问"昨天"，指的是另一天。每次都用当前时间重新解析表达式，
   才不会拿到过期的日期。

2. **历史明细不进上下文。** 只留意图槽位和结论摘要。上一轮查回来的 20 行数据
   对下一轮没用（下一轮会重新查），留着只会每轮重复计费。

3. **"上下文窗口"和"历史保留"是两件事，不能共用一个常量。**
    追问只用到**最后一轮**的槽位（见 `last_intent()`），所以上下文本来就不需要
    截断；而 `turns` 同时是历史对话的事实来源。以前这里按 `MAX_TURNS_KEPT=5`
    把 `turns` 截断，落库又按下标当序号写，于是一旦问过 5 句以上，
    **最早的几轮被覆盖着丢掉**——用户在侧边栏再打开那个会话，前几句就不见了。
    现在 `turns` 全量保留，序号用 `Turn.seq` 显式记录。
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field

from src.models import Intent

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 3600  # 一小时没动静就忘掉


@dataclass
class Turn:
    question: str
    intent: Intent
    # 这一轮在会话里的**绝对**序号（从 0 开始，只增不减）。落库按它 upsert。
    #
    # 不能用"列表下标"当序号：下标只在"列表从第 0 轮开始且中间不断档"时才等于
    # 序号，而列表会因为加载（只取后 N 轮）或清理而不再从 0 开始——那时按下标
    # 写回就会把第 7 轮的正文覆盖到第 1 行上。序号必须自带在轮次上。
    seq: int = -1
    metric: str = ""
    metric_name: str = ""
    dimensions: list[str] = field(default_factory=list)
    partition_clause: str = ""
    resolved_time: str = ""  # "昨天"解析成了哪一天；区间轮记完整区间（2026-09-19 到 2026-09-25）
    sql: str = ""
    # 图表配置（ECharts option 的 JSON）。存下来，重开历史对话时图还在
    chart_json: str = ""
    # 归因那一轮的查询记录（`QueryRecord.model_dump()` 出来的 dict 列表）。
    # 存下来是因为「每次查了什么、口径有没有被悄悄改窄」是用户**唯一的对账凭据**：
    # 只留在当场那一屏、重开会话就没了，等于没有。
    # 保持 dict（和 `chart_json` 一样是这个类型的"线上形状"），不在这一层引入
    # pydantic 校验——历史里读到坏数据时按空列表处理就够了。
    queries: list[dict] = field(default_factory=list)
    answer: str = ""
    ok: bool = False
    is_followup: bool = False
    # 卡片的口径 / 注意事项 / 来源表（`MetricCard.archive` 那个 dict）。
    #
    # 它们和数字是一体的——用户要拿它们判断这个数能不能用，而此前**只活在当场那一屏**：
    # 重开会话就只剩一个数字，正好撞上项目自己那条「两处不一致比两处都不给更糟」。
    # 保持 dict（和 `queries` 一样是这个类型的线上形状），不在这一层引入 pydantic 校验。
    meta: dict = field(default_factory=dict)


@dataclass
class Conversation:
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    owner_id: str = "local"
    turns: list[Turn] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)
    # 下一个待分配的序号。`reset()` 不把它归零：新话题的轮次应该**追加**在
    # 历史后面，归零会让落库把旧轮次整片覆盖掉。
    _next_seq: int = 0
    # **还没落库的轮次序号。** 让 `save()` 只写这些，而不是把整个会话逐轮 upsert——
    # 每次追问都会 save 一次，161 轮的会话原本每问一句要重写 161 行（实测 26 ms，
    # 而它随轮数线性涨）。全仓只有 `add()` 会改 `turns`，所以"只有新轮次是脏的"
    # 这条前提成立。
    _dirty: set[int] = field(default_factory=set)

    def last_turn(self) -> Turn | None:
        return self.turns[-1] if self.turns else None

    def last_intent(self) -> Intent | None:
        """上一轮可继承的意图槽位。

        判据是**有没有定位到指标**，不是这一轮成没成功：
        - 指标没定位到（没录入、没听出来）→ 没什么可继承的，下一轮从零解析
        - 定位到了但 SQL 跑失败 / 分区没产出 / 用户取消了 → 槽位本身是好的，
          应该继承。用户看到"查不到数据"接着说"那看近 7 天"，指的还是同一个指标。

        用 `ok` 判断会把"用户取消执行"也当成失败，上下文就永远传不下去。
        """
        turn = self.last_turn()
        if turn is None or not turn.metric:
            return None
        return turn.intent

    def add(self, turn: Turn) -> None:
        if turn.seq < 0:
            turn.seq = self._next_seq
        self._next_seq = max(self._next_seq, turn.seq + 1)
        self.turns.append(turn)
        self._dirty.add(turn.seq)
        self.updated_at = time.time()

    def dirty_seqs(self) -> set[int]:
        """还没写进库的轮次序号（`SqliteConversationStore.save` 用它做增量写）。"""
        return set(self._dirty)

    def mark_saved(self) -> None:
        """标记"都写进去了"。**写完才调**——写失败时保持脏，下次还会重试。"""
        self._dirty.clear()

    def reset(self) -> None:
        """清空上下文。**历史轮次本身不在这里删**——它是对外的事实来源，
        删除要显式走 `SqliteConversationStore.delete()`。"""
        self.turns.clear()
        self.updated_at = time.time()


class ConversationStore:
    """进程内会话表。

    单实例够用；多实例部署前要换成 Redis（与 siyu 家族的站内通知是同一个坑：
    进程内状态在水平扩容时会话就丢了）。
    """

    def __init__(self, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        self._items: dict[str, Conversation] = {}
        self._ttl = ttl_seconds

    def get_or_create(self, conversation_id: str | None) -> Conversation:
        self._evict_expired()
        if conversation_id and conversation_id in self._items:
            return self._items[conversation_id]
        conv = Conversation(id=conversation_id or uuid.uuid4().hex[:12])
        self._items[conv.id] = conv
        return conv

    def get(self, conversation_id: str) -> Conversation | None:
        return self._items.get(conversation_id)

    def _evict_expired(self) -> None:
        now = time.time()
        expired = [k for k, v in self._items.items() if now - v.updated_at > self._ttl]
        for key in expired:
            self._items.pop(key, None)
        if expired:
            logger.debug("清理过期会话 %d 个", len(expired))
