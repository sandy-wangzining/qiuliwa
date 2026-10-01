"""[2] 指标定位与上下文组装。

知识库的作用是**缩小搜索空间，不是提供答案**。几百张表不可能全塞进 prompt，
漏斗式收窄到最后只剩 1~2 张表的字段清单：

    全部表（几百张，来自元数据同步）
       ↓ 同步时按分层前缀过滤（只收 dws_ / dwd_）        ← sync_schema.py
       ↓ 指标卡片指定 source_table                        ← 本文件
       ↓ 只把这张表的字段清单 + 计算表达式塞进 prompt

检索质量决定生成质量，所以这一步是全链路最值得投入的地方。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from src import multitable
from src.kb import KnowledgeBase
from src.models import MetricCard
from src.partition import normalize_time_grain

logger = logging.getLogger(__name__)


@dataclass
class RetrievalContext:
    """[5] SQL 生成需要的全部上下文。四样东西凑齐才能填出 prompt。"""

    card: MetricCard
    table: str
    columns_text: str
    dimensions: list[str]
    extra_tables: list[str]
    # 时间粒度（day / week / month / quarter / year）。它不是卡片声明的业务维度，
    # 而是作用在分区列上的粒度——「按月汇总」不需要每张卡片再声明一遍
    time_grains: list[str] = field(default_factory=list)

    @property
    def dimension_hint(self) -> str:
        return "、".join(self.dimensions) if self.dimensions else ""


def locate_metric(metric_name: str, kb: KnowledgeBase) -> MetricCard:
    """指标名 → 卡片。确定性匹配，日志里能说清命中了哪张卡片、哪个别名。"""
    card = kb.match_metric(metric_name)
    logger.info(
        "指标定位 metric=%s -> %s table=%s layer=%s",
        metric_name,
        card.qualified,
        card.source_table,
        card.layer,
    )
    return card


@dataclass
class ResolvedDimensions:
    """用户说的"拆解要求"解析结果：业务维度 + 时间粒度，两类分开处理。

    为什么要分开：业务维度必须卡片声明过（防模型发明字段），而**时间粒度作用在分区列上**，
    分区列和格式卡片本来就声明了——所以「按月汇总」不该被"卡片没声明月"拦下来，
    那是最正常的取数需求之一。
    """

    columns: list[str] = field(default_factory=list)
    time_grains: list[str] = field(default_factory=list)


def resolve_dimensions(
    card: MetricCard, requested: list[str], kb: KnowledgeBase
) -> ResolvedDimensions:
    """"拆"的维度：业务维度必须是卡片声明过的字段（模型不能自己发明），时间粒度由代码认。

    用户说的是中文（国家、系统、按月），卡片里存的是英文字段名，这里做一次对齐。
    """
    columns: list[str] = []
    grains: list[str] = []
    for raw in requested or []:
        grain = normalize_time_grain(raw)
        if grain:
            if grain not in grains:
                grains.append(grain)
            continue
        column = _normalize_dimension(raw, card)
        if column:
            columns.append(column)
    # **把对齐结果打一行**：`_normalize_dimension` 是宽松匹配（剥掉「按/各/分」之后
    # 按子串认），认错的代价是"查出来的数看着正常，但拆的不是你要的那个维度"——
    # 而这条路径此前一句日志都没有，出问题时只能靠猜。映射错了能看日志，
    # 模型猜错了才只能看结果。
    if columns:
        logger.info(
            "维度对齐 原话=%s → 字段=%s 卡片=%s", requested, columns, card.qualified
        )
    return ResolvedDimensions(
        columns=kb.match_metric_for_dimensions(card, columns), time_grains=grains
    )


def _normalize_dimension(dim: str, card: MetricCard) -> str:
    """把用户原话（"产品""按国家"）映射到卡片声明的字段名。

    模型只负责把用户原话抄下来，字段映射由代码做——映射错了能查日志，
    模型猜错了只能看结果不对。所以这里做得宽一点，匹配不上再报错。
    """
    needle = (dim or "").strip().lower()
    if not needle:
        return ""
    # 已经是字段名
    for column in card.entity_columns:
        if column.name.lower() == needle:
            return column.name
    # 中文描述完全一致
    for column in card.entity_columns:
        if column.desc and column.desc.strip().lower() == needle:
            return column.name
    # 包含关系："产品" ⊂ "产品名称"；"按国家拆" ⊃ "国家"
    for column in card.entity_columns:
        desc = column.desc.strip().lower()
        if desc and (desc in needle or needle in desc):
            return column.name
    # 模型是个会说话的 LLM，它写出来的维度名常带三层"人话壳子"（实测）：
    #   「各平台」/「按平台拆」  —— 前缀「各/按/分/依/每」+ 后缀「拆/拆分」
    #                              （思语那边也专门写了一张「"按平台" → ["os"]」
    #                               的识别表来对付这个）
    #   「新老用户（is_new_user）」—— 括号里其实就写着字段名
    # 剥掉这几层再匹配一轮；再匹配不上才交给白名单去拒（"模型不能自己发明维度"那条
    # 白名单仍然守着，这里只是把"说得不一样"和"真没这个维度"分开）。
    stripped = re.sub(r"^[各按分依每]+", "", needle)
    stripped = re.sub(r"(拆|拆分)$", "", stripped.strip()).strip()
    for column in card.entity_columns:
        name = column.name.lower()
        # 「括号里就写着字段名」这一种（`新老用户（is_new_user）`）要走**词边界**匹配，
        # 不能用裸子串：`os` / `ct` / `id` 这种两字母列名会被 `cost`、`posts` 命中，
        # 静默映射到错误的拆解维度——数字看着正常，维度不是你问的那个。
        # 边界写法与 `kb.resolve_entity` 同款（那边防的是 `af` ⊂ `afterpay`）。
        if re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", needle) or re.search(
            rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", stripped
        ):
            return column.name
        desc = column.desc.strip().lower()
        if desc and (desc in stripped or stripped in desc):
            return column.name
    return dim


def build_multi_context(
    card: MetricCard, kb: KnowledgeBase, time_grains: list[str] | None = None
) -> RetrievalContext:
    """多表指标的上下文。

    和单表最大的不同是**产出维度不由用户决定**，而是关联规则决定的：
    关联必须按 keys 对齐，凭空少一个维度就对不上了。所以维度直接取卡片的声明，
    没有「用户要求拆什么维度」这一步。

    字段清单给的是所有分量表的并集——SQL 虽然是代码拼的，但解读和图表
    仍然要知道这些字段是什么意思。
    """
    dimensions = multitable.output_dimensions(card)
    blocks = [
        f"-- {table}\n{kb.table(table).render_columns()}" for table in card.tables
    ]
    return RetrievalContext(
        card=card,
        table=" + ".join(card.tables),
        columns_text="\n".join(blocks),
        dimensions=dimensions,
        extra_tables=card.tables[1:],
        time_grains=list(time_grains or []),
    )


def build_context(
    card: MetricCard,
    dimensions: list[str],
    kb: KnowledgeBase,
    time_grains: list[str] | None = None,
) -> RetrievalContext:
    """组装注入 prompt 的上下文。

    字段清单只列这张表的**全部字段**（含注释），不裁剪——字段中文注释是模型写对 SQL 的主要依据。
    维度字段额外确认一次存在性，因为它们会直接进 GROUP BY。
    """
    table = kb.table(card.source_table)

    for dim in dimensions:
        if not any(c.name.lower() == dim.lower() for c in table.columns):
            raise ValueError(
                f"卡片声明的维度 {dim} 在表 {table.name} 里不存在。"
                f"卡片和表结构对不上了——先核对 knowledge/metrics 下这张卡片的 entity_columns"
            )

    return RetrievalContext(
        card=card,
        table=table.name,
        columns_text=table.render_columns(),
        dimensions=dimensions,
        extra_tables=[],
        time_grains=list(time_grains or []),
    )
