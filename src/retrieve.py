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
from src.catalog import KnowledgeBaseError, MetricCatalog, name_boundary_re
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


def locate_metric(metric_name: str, kb: MetricCatalog) -> MetricCard:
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
    card: MetricCard, requested: list[str], kb: MetricCatalog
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


def _contains(haystack: str, needle: str) -> bool:
    """子串包含判断。**ASCII 词按名字边界比**，中文按裸子串比。

    裸子串匹配在短英文词上会出错：`"pt" in "…subscription…"` 成立，
    于是「按 pt 拆」会静默落到 `product_type` 上（实测：返回 3 行商品类型，
    而用户要的是 7 天日期序列）。中文没有词边界，`"支付" in "支付渠道：…"` 正是想要的。

    英文那一支**复用 `catalog.name_boundary_re`**，不另写边界正则——那份实现是唯一的，
    `tests/test_invariants.py` 会扫描并拦下第二份（以前实体侧和维度侧各写一遍，
    漏了一个 `_`，四个轮次都没看出来）。
    """
    if not needle:
        return False
    if re.fullmatch(r"[a-z0-9_]+", needle):
        return name_boundary_re(needle).search(haystack) is not None
    return needle in haystack


def _normalize_dimension(dim: str, card: MetricCard) -> str:
    """把用户原话（"产品""按国家"）映射到卡片声明的字段名。

    模型只负责把用户原话抄下来，字段映射由代码做——映射错了能查日志，
    模型猜错了只能看结果不对。所以这里做得宽一点，匹配不上再报错。
    """
    needle = (dim or "").strip().lower()
    if not needle:
        return ""
    # **分区键不是可拆维度**：它只负责圈时间范围，拆它等于拆时间（那要走时间粒度）。
    # 不显式挡住的话，"pt" 会一路走到描述子串匹配——`"pt" in "…subscription…"` 命中
    # `product_type`，于是「按 pt 拆」静默变成「按商品类型拆」：3 行结果、数字看着
    # 正常、拆的不是你要的东西。原样返回，交给白名单去拒（那句报错会带上可拆清单）。
    if needle == str(card.partition.key).lower():
        return dim
    # 已经是字段名
    for column in card.entity_columns:
        if column.name.lower() == needle:
            return column.name
    # 中文描述完全一致
    for column in card.entity_columns:
        if column.desc and column.desc.strip().lower() == needle:
            return column.name
    # 包含关系放在**列名词边界匹配之后**统一处理（见下面"描述匹配"那段）。
    # 这里曾经有一段 `desc in needle or needle in desc` 就立即返回的裸子串匹配，
    # 它比列名匹配更早，而且命中就返回第一个——于是「支付」会静默命中列序靠前的
    # pay_source（而 pay_source / channel / pay_method 三条描述都含"支付"）。
    # 现在合并成"只在唯一命中时才认"。
    # 模型是个会说话的 LLM，它写出来的维度名常带三层"人话壳子"（实测）：
    #   「各平台」/「按平台拆」/「按平台分」—— 前缀「各/按/分/依/每」+ 后缀「拆/拆分/分」
    #                              （思语那边也专门写了一张「"按平台" → ["os"]」
    #                               的识别表来对付这个）
    #   「新老用户（is_new_user）」—— 括号里其实就写着字段名
    # 剥掉这几层再匹配一轮；再匹配不上才交给白名单去拒（"模型不能自己发明维度"那条
    # 白名单仍然守着，这里只是把"说得不一样"和"真没这个维度"分开）。
    stripped = re.sub(r"^[各按分依每]+", "", needle)
    # 后缀的 `分` 单独一项：日常说法就是「按 app 分」「按渠道分」，原来的
    # `拆|拆分` 漏了它，于是「按app分」剥完剩「app分」，一路匹配不上。
    stripped = re.sub(r"(拆分|拆|分)$", "", stripped.strip()).strip()
    # **剥完只剩空串就别再往下匹配了**：`stripped in desc` 在空串时恒真——「拆」「按」
    # 「拆分」这类空壳于是会静默落到**第一张能命中的列**上（只有一列的卡片，比如 dau，
    # 必中）。白名单拦不住它（命中的是卡片真声明过的列），拆错维度界面上看不出来。
    if not stripped:
        return dim
    # 剥掉「按/各/分」之后也要挡一次：`按pt` 剥完就是 `pt`。
    if stripped == str(card.partition.key).lower():
        return dim

    aliases = {
        "系统": "platform", "手机系统": "platform", "操作系统": "platform",
        "新老客": "is_new_user", "新老用户": "is_new_user", "新老客户": "is_new_user",
    }
    if any(column.name == aliases.get(stripped) for column in card.entity_columns):
        return aliases[stripped]

    # 语义层声明的维度别名（Ossie 模型里的 dataset dimensions）。与上面的硬编码
    # 兜底并存：旧卡片没有 synonyms 时行为不变，新模型可以把别名维护在 YAML 里。
    synonym_hits = [
        column for column in card.entity_columns
        if any(synonym and stripped == synonym.strip().lower() for synonym in column.synonyms)
    ]
    if len(synonym_hits) == 1:
        return synonym_hits[0].name
    if len(synonym_hits) > 1:
        choices = "、".join(column.name for column in synonym_hits)
        raise KnowledgeBaseError(f"维度「{dim}」有多个含义：{choices}。请明确要按哪一个拆分。")

    # 列名按**词边界**匹配：`os` / `ct` / `id` 这种两字母列名不能被 `cost`、`posts`
    # 命中——命中了就静默映射到错误的拆解维度，数字看着正常、维度不是你问的那个。
    # 边界用 `catalog.name_boundary_re`（与实体解析**共用同一份**，别在这里另写一个：
    # 以前两边各写一遍、实体那侧漏了 `_`，注释还都声称"同款"，四个轮次都没看出来）。
    named = [
        column
        for column in card.entity_columns
        if name_boundary_re(column.name).search(needle)
        or name_boundary_re(column.name).search(stripped)
    ]
    if len(named) == 1:
        return named[0].name
    if len(named) > 1:
        # 多个列名同时被命中：说不出是哪个。**宁可让白名单去拒**（那句报错会带上
        # "这张卡片能按什么拆"的清单），也不静默挑第一个——挑错了维度，界面看不出来。
        return dim

    # 列名**分段**匹配：用户说「按 app 分」，卡片上的列叫 `app_name`。
    # 上面两关都认不出来——`name_boundary_re` 把 `_` 当名字字符（不是边界），
    # 所以单独一个 `app` 匹配不到 `app_name`；而直接走到描述匹配的话，`app` 又会
    # 同时命中 `app_name` 的描述（`dim_pub_app_df`）和 `channel` 的描述（`apple pay`），
    # 唯一性判定失败 → 原样返回 → 白名单拒绝「不支持按 app 拆分」→ 快路径交接给
    # 循环重来（实测多花两次模型往返 + 一次失败的工具调用，同一句问题从 2 次
    # 工具调用涨到 3 次，41 秒）。
    # 只认**唯一命中**：`pay` 会同时命中 pay_source / pay_method，照旧交给白名单去拒。
    segmented = [
        column
        for column in card.entity_columns
        if needle in column.name.lower().split("_") or stripped in column.name.lower().split("_")
    ]
    if len(segmented) == 1:
        return segmented[0].name

    # 描述匹配：**只在唯一命中时才认**。
    # 以前这里是 `desc in stripped or stripped in desc` + 命中就返回第一个，于是
    # 「支付」这种短词会静默命中**列序靠前**的那一个——而这张卡片上 pay_source /
    # channel / pay_method 三条描述里都含"支付"，本来就分不出来。更麻烦的是命中的是
    # **卡片声明过的**维度，白名单拦不住：拆错维度，数字看着完全正常。
    described = [
        column
        for column in card.entity_columns
        if column.desc
        and (
            _contains(column.desc.strip().lower(), stripped)
            or _contains(stripped, column.desc.strip().lower())
        )
    ]
    if len(described) == 1:
        return described[0].name
    if len(described) > 1:
        choices = "、".join(f"{column.name}（{column.desc.split('：')[0]}）" for column in described)
        raise KnowledgeBaseError(f"维度「{dim}」有多个含义：{choices}。请明确要按哪一个拆分。")
    return dim


def build_multi_context(
    card: MetricCard,
    kb: MetricCatalog,
    time_grains: list[str] | None = None,
    dimensions: list[str] | None = None,
) -> RetrievalContext:
    """多表指标的上下文。

    和单表最大的不同是**产出维度不由用户决定**，而是关联规则决定的：
    关联必须按 keys 对齐，凭空少一个维度就对不上了。所以默认维度直接取卡片的
    声明；本轮批准的产品分组由调用方显式传入（不改共享卡对象的 join.keys）。

    字段清单给的是所有分量表的并集——SQL 虽然是代码拼的，但解读和图表
    仍然要知道这些字段是什么意思。
    """
    resolved = list(dimensions) if dimensions is not None else multitable.output_dimensions(card)
    blocks = [
        f"-- {table}\n{kb.table(table).render_columns()}" for table in card.tables
    ]
    return RetrievalContext(
        card=card,
        table=" + ".join(card.tables),
        columns_text="\n".join(blocks),
        dimensions=resolved,
        extra_tables=card.tables[1:],
        time_grains=list(time_grains or []),
    )


def build_context(
    card: MetricCard,
    dimensions: list[str],
    kb: MetricCatalog,
    time_grains: list[str] | None = None,
) -> RetrievalContext:
    """组装注入 prompt 的上下文。

    字段清单只列这张表的**全部字段**（含注释），不裁剪——字段中文注释是模型写对 SQL 的主要依据。
    维度字段额外确认一次存在性，因为它们会直接进 GROUP BY。
    """
    table = kb.table(card.source_table)
    declared = {column.name.lower(): column for column in card.entity_columns}

    for dim in dimensions:
        column = declared.get(dim.lower())
        if column is not None and column.expression:
            continue
        if not any(c.name.lower() == dim.lower() for c in table.columns):
            raise ValueError(
                f"卡片声明的维度 {dim} 在表 {table.name} 里不存在。"
                f"卡片和表结构对不上了——先核对 knowledge/metrics 下这张卡片的 entity_columns"
            )

    columns_text = table.render_columns(
        [column.name for column in table.columns if column.name not in card.blocked_filters]
        if card.blocked_filters else None
    )
    computed = [column for column in card.entity_columns if column.expression]
    if computed:
        lines = ["", "计算维度（按表达式分组，并用维度名作为列别名）："]
        for column in computed:
            note = f"  -- {column.desc}" if column.desc else ""
            lines.append(f"  {column.name} = {column.expression}{note}")
        columns_text += "\n".join(lines)

    return RetrievalContext(
        card=card,
        table=table.name,
        columns_text=columns_text,
        dimensions=dimensions,
        extra_tables=[],
        time_grains=list(time_grains or []),
    )
