"""全链路的数据契约。

这些模型就是"每一步都可验证"的载体——每一步的产物都是一个能被 pydantic 校验、
能被打印、能被测试断言的显式对象，而不是一段自由文本。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# 知识库：表结构（sync_schema.py 生成）
# ---------------------------------------------------------------------------


class ColumnSchema(BaseModel):
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")
    name: str
    type: str
    comment: str = ""


class PartitionSchema(BaseModel):
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")
    name: str
    type: str = "string"
    comment: str = ""


class TableSchema(BaseModel):
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")
    name: str
    comment: str = ""
    columns: list[ColumnSchema] = Field(default_factory=list)
    partitions: list[PartitionSchema] = Field(default_factory=list)

    @property
    def bare_name(self) -> str:
        """去掉 project/schema 前缀的表名，用于白名单比对。"""
        return self.name.split(".")[-1]

    @property
    def partition_key(self) -> str:
        return self.partitions[0].name if self.partitions else "pt"

    def render_columns(self, only: list[str] | None = None) -> str:
        """把字段清单渲染成注入 prompt 的文本。

        字段中文注释直接决定模型写得对不对，所以这里不做任何裁剪或省略。
        """
        cols = self.columns
        if only:
            wanted = {c.lower() for c in only}
            cols = [c for c in cols if c.name.lower() in wanted]
        return "\n".join(f"  {c.name:<24} {c.type:<12} -- {c.comment}" for c in cols)


# ---------------------------------------------------------------------------
# 知识库：指标卡片（手工维护，最有价值的一层）
# ---------------------------------------------------------------------------


class PartitionSpec(BaseModel):
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")
    key: str = "pt"
    format: str = "yyyymmdd"
    # 分区按哪个时区切。**默认美东**——sitindw 里除了投放表（北京时间），其余都是美东。
    # 写错会在日期边界上整体偏一天，而且查出来的数看着很正常，很难发现。
    # 新建卡片时如果表属于投放域，显式改成 Asia/Shanghai。
    timezone: str = "America/New_York"

    @field_validator("format")
    @classmethod
    def _only_supported_formats(cls, value: str) -> str:
        """分区值只支持 `yyyymmdd` / `yyyymmddhh`，其他取值在加载时就报错。

        `yyyymmddhh` 用于 BytePlus 埋点小时表（pt=yyyyMMddHH）：按天查询时
        代码仍返回 8 位日边界，渲染 SQL 时扩成当天 00~23 时。
        """
        normalized = (value or "").strip().lower()
        if normalized not in ("yyyymmdd", "yyyymmddhh"):
            raise ValueError(
                f"分区格式只支持 yyyymmdd 或 yyyymmddhh，收到 {value!r}。"
                f"写别的格式不会生效、只会静默查空"
            )
        return normalized

    @property
    def is_hourly(self) -> bool:
        return self.format == "yyyymmddhh"


class ComputeSpec(BaseModel):
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")
    expression: str
    note: str = ""
    # 这个指标是不是比率（分子/分母）？比率**不能跨行相加**——
    # 「近 7 天 ROAS」把每天的 ROAS 加起来是个没有含义的数，而它看着很正常。
    # 留空就按表达式里有没有除号自动判断；判断不了或判断错了，在这里显式写死。
    is_ratio: bool | None = None


class EntityColumn(BaseModel):
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")
    name: str
    desc: str = ""
    # 语义层：用户可能怎么称呼这一维（"系统" → platform），以及该维允许的取值。
    # Markdown 卡片可选；Ossie 模型会从数据集 dimensions 合并进来。
    synonyms: list[str] = Field(default_factory=list)
    values: list[str | int | float | bool] = Field(default_factory=list)
    # 计算维度：为空时这一维就是 name 对应的物理列；非空时用它作为 SQL 表达式
    # （例如金额档位 `case when amount >= 50 then 'high' ... end`）。
    expression: str = ""
    type: str = "string"
    is_time: bool = False


class MetricComponent(BaseModel):
    """多表指标的一个分量：在哪张表上、按什么条件、算出什么值。

    对应指标 wiki 里「分子 / 分母分别怎么算」。每个分量有自己的来源表和过滤条件——
    同一张表可以出两个分量（角色CTR 的曝光和进入页面都来自埋点表，靠 filter 区分事件）。
    """
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")

    key: str  # 分量标识，供 compute.expression 引用，如 refund / payment
    table: str
    value: str  # 聚合表达式，如 sum(amount)、count(distinct uid)
    filters: list[str] = Field(default_factory=list)
    # 本模式下**单表指标卡片**的规范 ID。写了它，组合卡的分量口径就不是自己
    # 再抄一遍，而是引用那张单表卡：服务端会核对来源表、聚合表达式、固定过滤和
    # 分区声明，任一处漂移都拒绝执行组合查询。产品维度只在两边都能核对上时才开放。
    metric_ref: str = ""
    # 这张分量表在区间内缺分区时怎么处理：
    #   fail（默认）：按「数据未就绪」拒绝执行，避免一边有数一边没数；
    #   zero：按 0 计（compute.expression 必须用 coalesce(·, 0) 兜底）。
    # 退款这类「某天确实可能没有发生」的分量表才能声明 zero——缺分区既可能是
    # 0 笔，也可能是 ETL 没跑完，只有卡片口径能判断该按哪种处理。
    missing: Literal["fail", "zero"] = "fail"

    @field_validator("key")
    @classmethod
    def _key_is_identifier(cls, value: str) -> str:
        """key 要被写进 SQL 当列别名，必须是合法标识符。"""
        import re

        if not re.fullmatch(r"[a-z][a-z0-9_]*", value or ""):
            raise ValueError(f"分量 key「{value}」必须是 snake_case 英文标识")
        return value


class JoinSpec(BaseModel):
    """分量之间怎么关联。

    关联规则是**口径的一部分，不是实现细节**。角色CTR 必须以曝光为左表、
    关联键 dt + agent_id + uid 一个都不能少——漏一个就退化成多对多匹配，
    人数虚高几倍，而结果看起来完全正常。所以这块由代码执行，不交给模型。
    """
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")

    type: Literal["left", "inner", "full"] = "full"
    # True：每个分量先在自己的表上聚合，再按 keys 关联。
    #   求和类必须这样——明细关联会把金额按匹配行数放大（一笔支付对三笔退款，金额翻三倍）。
    # False：分量出明细，按 keys + extra_keys 对齐后再聚合。
    #   去重计数类必须这样——count(distinct uid) 不能先聚合再关联，否则丢失用户级对齐。
    pre_aggregate: bool = True
    keys: list[str] = Field(default_factory=lambda: ["pt"])  # 关联键；pre_aggregate=True 时即产出维度
    extra_keys: list[str] = Field(default_factory=list)  # 仅明细关联：只用于对齐、不出现在结果里
    #: 空键口径声明（全外关联 + 预聚合）：`"unattributed"` = 两侧同时为 NULL 的
    #: 产出维度键归入同一「未归属」组，用同一种键编码合并成一行（外侧还原 NULL）。
    #: None 保留旧行为（等号不匹配 NULL，两侧各成一行）。只作用于**分组维度**——
    #: `extra_keys` 这类用于匹配订单的空业务键保持未匹配状态，不参与合并。
    null_key: Literal["unattributed"] | None = None


class MetricCard(BaseModel):
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")
    metric: str
    aliases: list[str] = Field(default_factory=list)
    # 这些词组里出现的别名不算命中：例如「业务利润」里的「利润」不能把
    # business_profit 的问题路由到 daily_profit。用于短别名（如「利润」）
    # 在更长的业务词里被误当成本指标的场合。
    alias_blockers: list[str] = Field(default_factory=list)
    domain: str = ""
    definition: str
    # 单表指标走 source_table；多表指标留空，改用 components + join
    source_table: str = ""
    # 单表指标的缺分区策略：zero = 该表没有分区时按 0 计（退款这种
    # 「某天确实可能没有发生」的口径）；多表指标用 components[].missing。
    missing: Literal["fail", "zero"] = "fail"
    components: list[MetricComponent] = Field(default_factory=list)
    join: JoinSpec | None = None
    layer: Literal["DWD", "DWS"]
    partition: PartitionSpec = Field(default_factory=PartitionSpec)
    compute: ComputeSpec
    entity_columns: list[EntityColumn] = Field(default_factory=list)
    # 底表的指标值是**近 N 天滚动窗口**（video_ring_ctr / female_reply_rate 这类）：
    # 相邻分区大面积重叠，跨多天求和会把同一批明细重复计入。跨天查询只允许按天分组
    # （每行是当天的滚动值），否则取数层会明确拒绝，别让 sum 跨分区跑。
    rolling_window: bool = False
    # 口径要求的固定过滤（如 status=5）不可遗漏，用户指定的额外筛选可在其基础上收窄。
    required_filters: list[str] = Field(default_factory=list)
    # 表里有该字段，但它不能用于这个指标的附加筛选。值为给用户的原因。
    blocked_filters: dict[str, str] = Field(default_factory=dict)
    # 已验证过的 SQL 写法，会作为例子进 prompt（单表指标）。
    # 用 {partition} 占位分区条件——**不能写死日期**，否则模型会照着抄一个过期日期，
    # 而那个日期恰好能跑通、恰好返回空结果，看起来像"那天没数据"。
    reference_sql: str = ""
    upstream: str = ""
    refresh: str = ""
    owner: str = ""
    caveats: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_shape(self) -> MetricCard:
        """单表和多表是互斥的两种形态，写混了要当场报错而不是运行时才发现。"""
        if self.components and self.source_table:
            raise ValueError(
                f"{self.metric}：source_table 和 components 只能有一个——"
                f"多表指标不要写 source_table"
            )
        if not self.components and not self.source_table:
            raise ValueError(f"{self.metric}：要么写 source_table（单表），要么写 components（多表）")
        if self.components and self.join is None:
            raise ValueError(
                f"{self.metric}：多表指标必须声明 join——关联规则是口径的一部分，"
                f"不写就等于让模型自由发挥，而关联错的表现是数字虚高、界面看不出来"
            )
        if not self.components and self.join is not None:
            raise ValueError(f"{self.metric}：单表指标不需要 join")
        if self.components and self.missing != "fail":
            raise ValueError(
                f"{self.metric}：多表指标的缺分区策略写在 components[].missing，"
                f"不要写顶层 missing"
            )
        optional = [component for component in self.components if component.missing == "zero"]
        if optional:
            if self.join is None or self.join.type != "full":
                raise ValueError(
                    f"{self.metric}：missing: zero 只适用于 full join——"
                    f"left/inner join 下缺的那一边会把整行丢掉或过滤掉，"
                    f"按 0 计也就无从谈起"
                )
            if len(optional) == len(self.components):
                raise ValueError(
                    f"{self.metric}：至少要有一个分量保持 missing: fail——"
                    f"所有分量都按 0 计时，整段没有任何表产出也无法与「真的都是 0」区分"
                )
        return self

    @property
    def is_multi_table(self) -> bool:
        return bool(self.components)

    @property
    def caliber(self) -> str:
        """口径版本：口径定义内容的短哈希。

        历史轮次按它核对「当时的数」是按哪个口径算的——定义文本、聚合式、
        固定过滤、关联规则（类型 / 键 / 空键口径）与来源表任何一处改动
        都会产生新版本。`resolved_time`（实际统计日期）+ `caliber`
        （口径版本）共同回答「这一轮的数字是什么时候、按什么口径算的」。
        """
        import hashlib

        parts = [
            self.definition, self.compute.expression, self.source_table,
            *self.required_filters,
        ]
        if self.missing != "fail":
            parts.append(self.missing)
        for component in self.components:
            parts += [component.table, component.value, *component.filters]
            if component.missing != "fail":
                parts.append(component.missing)
        if self.join:
            parts += [
                self.join.type, *self.join.keys, *self.join.extra_keys,
                self.join.null_key or "",
            ]
        for column in self.entity_columns:
            parts += [column.name, column.expression or ""]
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:12]

    @property
    def optional_tables(self) -> list[str]:
        """声明了「缺分区按 0 计」的分量表（去重保序）。"""
        seen: list[str] = []
        for component in self.components:
            if component.missing == "zero" and component.table not in seen:
                seen.append(component.table)
        return seen

    @property
    def tables(self) -> list[str]:
        """卡片涉及的所有表，去重保序。单表指标一张，多表指标是各分量表去重后的列表。"""
        if self.components:
            seen: list[str] = []
            for component in self.components:
                if component.table not in seen:
                    seen.append(component.table)
            return seen
        return [self.source_table] if self.source_table else []

    @property
    def qualified(self) -> str:
        """domain.metric，解决同名不同源（omigo.dau vs sugo.dau）。"""
        return f"{self.domain}.{self.metric}" if self.domain else self.metric

    @property
    def archive(self) -> dict[str, Any]:
        """跟着回答一起**留档**的那几个字段。

        它们和数字是一体的：用户要拿「口径 / 注意事项 / 来源表 / owner」判断这个数
        能不能用。而它们此前只活在当场那一屏——重开会话就只剩一个数字，
        正好撞上项目自己那条「两处不一致比两处都不给更糟」。

        目前进两处：会话历史（`Turn.meta`）与飞书的分享卡片。
        放在这里而不是各写一份，是为了加字段时不会只加到一个通道上。
        """
        return {
            "name": self.qualified,
            "metric": self.metric,
            "definition": self.definition,
            "tables": self.tables,
            "upstream": self.upstream,
            "refresh": self.refresh,
            "owner": self.owner,
            "caveats": list(self.caveats),
        }

    @property
    def entity_column_names(self) -> list[str]:
        return [c.name for c in self.entity_columns]

    def render_entity_columns(self) -> str:
        return "\n".join(f"  {c.name:<20} -- {c.desc}" for c in self.entity_columns)

    def render_required_filters(self) -> str:
        if not self.required_filters:
            return "  （无）"
        return "\n".join(f"  {f}" for f in self.required_filters)


# ---------------------------------------------------------------------------
# 业务字典（entities/*.yaml）
# ---------------------------------------------------------------------------


class EntityEntry(BaseModel):
    """一条实体映射：用户怎么说 → 库里哪一列等于什么值。"""
    # 字段拼错要**报错**，不能静默丢掉。实跑过：`MetricCard(..., totally_typo_field=123)`
    # 在默认配置下通过、字段被丢弃。而 `join.pre_aggregate` 写成 `preaggregate`
    # 会回落默认值 → 求和类指标按明细关联 → 金额按匹配行数翻倍，正是这个项目
    # 最怕的那类静默错数，而且加载卡片时一声不吭。
    model_config = ConfigDict(extra="forbid")

    key: str  # 用户可能的说法，如 haven
    column: str = ""  # 落到 SQL 里的列名，如 app_name
    value: str = ""  # 该列的取值；留空表示与 key 相同
    pkg_name: str = ""  # 兼容按包名过滤的表
    platform: str = ""
    # 仅用于目录展示/对账，不参与过滤；pkg_name 才是按包名过滤的语义字段。
    app_id: str = ""
    byteplus_id: str = ""
    package: str = ""
    note: str = ""

    def as_filter(self, default_column: str) -> dict[str, str]:
        column = self.column or ("pkg_name" if self.pkg_name else default_column)
        value = self.pkg_name if (column == "pkg_name" and self.pkg_name) else (self.value or self.key)
        return {column: value}


# ---------------------------------------------------------------------------
# 链路中间产物
# ---------------------------------------------------------------------------


class QueryFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    column: str = Field(min_length=1, max_length=128)
    op: Literal["=", "!=", ">", ">=", "<", "<=", "in", "not in", "like", "is null", "is not null"]
    value: str | int | float | bool | list[str | int | float | bool] | None = None

    @field_validator("value")
    @classmethod
    def _bounded_value(cls, value):
        values = value if isinstance(value, list) else [value]
        if len(values) > 100 or any(isinstance(item, str) and len(item) > 500 for item in values):
            raise ValueError("每个筛选最多 100 个值，每个值不能超过 500 字")
        return value


class AggregateFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    op: Literal["=", "!=", ">", ">=", "<", "<="]
    value: int | float


class QueryPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filters: list[QueryFilter] = Field(default_factory=list, max_length=20)
    having: list[AggregateFilter] = Field(default_factory=list, max_length=10)
    order_by: Literal["metric", "time", "dimension"] = "metric"
    descending: bool | None = None
    limit: int | None = Field(default=None, ge=1, le=10000)
    unsupported: str = ""

    @field_validator("filters", "having", mode="before")
    @classmethod
    def _empty_lists(cls, value):
        return [] if value is None else value


class TimeSlot(BaseModel):
    expr: str = ""
    resolved: str = ""  # yyyy-MM-dd
    is_range: bool = False
    range_start: str = ""
    range_end: str = ""
    # 首步理解的时间状态：explicit（本轮显式）/ inherited（继承上一轮）/
    # absent（确实没提）/ clarify（需要澄清，不执行 SQL）。空串表示旧数据/旧路径。
    # 单独存状态与**原话片段**，是为了让"模型把 9 月读成一段"这类问题能在
    # 服务端复核时被看见，而不是只留一个看起来合理的规范化表达式。
    status: str = ""
    fragment: str = ""
    # **这一段时间被代码替换过**时的说明（空 = 没替换过）。
    #
    # 用户问「今年」，而今天才 1 月 1 日——已产出的分区只到去年，代码会**退到上一个
    # 完整周期**。这时 `expr` 仍是"今年"（用户的说法），实际查的却是 2025 年。
    # 不把这件事说出来：图表标题会写"今年"、数据是去年，而正文里唯一的线索是那串
    # 分区字面量——等于让用户自己去比对日期。这个项目自己的原则是「两处不一致比
    # 两处都不给更糟」，静默换区间正是那条的反例。
    #
    # 会串进三处：SQL 生成的 prompt、回答正文、以及 `partition_note`（图表页会渲染它）。
    note: str = ""


class EntitySlot(BaseModel):
    type: str = ""  # app / channel / country ...
    value: str | list[str] = ""


class Intent(BaseModel):
    """[1] 意图解析的产物。字段缺失即槽位缺失，交给代码反问用户。"""

    metric: str = ""
    entity: EntitySlot | None = None
    time: TimeSlot = Field(default_factory=TimeSlot)
    dimensions: list[str] = Field(default_factory=list)
    # 用户的额外筛选原话，随追问保存；不把这些文本直接拼成 SQL。
    filters: list[str] = Field(default_factory=list)
    plan: QueryPlan | None = None
    # "为什么跌/涨""什么原因" 这类要归因的信号。
    # （曾经还有一个 `explain`——"问口径"的信号。它只有写入方、没有任何消费方，
    #   prompt 里那条"explain 填 true 当用户问口径"于是纯属空转，已删。）
    attribution: bool = False
    missing: list[str] = Field(default_factory=list)
    # 网页的查询模式（knowledge / ossie / mcs）。**放在 intent 里**是为了落库：
    # `turn.meta_json` 是可选的补列，老库补列被拒时整列不存在，模式会丢；
    # `intent_json` 是建表时就有的必填列，模式跟它一起走才能保证"重开历史
    # 仍按原模式复跑"。它不参与自然语言解析，喂给模型的上一轮槽位也会排除。
    query_mode: str = ""

    @field_validator("dimensions", "filters", mode="before")
    @classmethod
    def _coerce_dimensions(cls, v: object) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [v] if v.strip() else []
        return list(v)  # type: ignore[arg-type]


class QueryConditions(BaseModel):
    """可编辑、可保存的查询输入；来源表、表达式和分区仍由服务端查知识库决定。"""

    model_config = ConfigDict(extra="forbid")
    metric: str = Field(min_length=1, max_length=128)
    time: str = Field(default="昨天", max_length=200)
    entity: EntitySlot | None = None
    dimensions: list[str] = Field(default_factory=list, max_length=20)
    filters: list[str] = Field(default_factory=list, max_length=30)
    plan: QueryPlan | None = None

    @field_validator("dimensions", "filters")
    @classmethod
    def _bounded_text(cls, values):
        if any(len(value) > 500 for value in values):
            raise ValueError("每条维度或筛选不能超过 500 字")
        return values

    @field_validator("entity")
    @classmethod
    def _bounded_entity(cls, entity):
        if entity is not None:
            values = entity.value if isinstance(entity.value, list) else [entity.value]
            if len(values) > 50 or any(len(value) > 200 for value in values):
                raise ValueError("最多选择 50 个实体，每个名称不能超过 200 字")
        return entity

    def to_intent(self) -> Intent:
        phrases = list(self.filters)
        if self.plan and (self.plan.filters or self.plan.having):
            phrases = [
                f"明细筛选：{item.column} {item.op}" + (f" {item.value}" if item.value is not None else "")
                for item in self.plan.filters
            ]
            phrases.extend(f"汇总值 {item.op} {item.value}" for item in self.plan.having)
        return Intent(
            metric=self.metric, time=TimeSlot(expr=self.time),
            entity=self.entity.model_copy(deep=True) if self.entity else None,
            dimensions=list(self.dimensions), filters=phrases,
            plan=self.plan.model_copy(deep=True) if self.plan else None,
        )

    @classmethod
    def from_intent(cls, intent: Intent) -> QueryConditions:
        return cls(
            metric=intent.metric, time=intent.time.expr, entity=intent.entity,
            dimensions=intent.dimensions, filters=[phrase[:500] for phrase in intent.filters[:30]],
            plan=intent.plan,
        )


class GuardResult(BaseModel):
    """[6] 护栏校验结果。reason 会原样回灌给模型重试。"""

    ok: bool
    reason: str = ""
    #: 这次校验里**被断言且通过**的义务名：`partition` / `row_filter` / `group_by` / `measure`。
    #: 下游靠它区分"度量口径已核对过"和"这次根本没核"——`_invented_measures` 的
    #: "换个别名也是同一个度量"那条豁免，只有 `measure` 在里面时才敢放行。
    satisfied: frozenset[str] = frozenset()


class QueryResult(BaseModel):
    """[7] 执行产物。rows 是给图表和解读用的完整数据。"""

    sql: str
    table: str
    partition: str
    columns: list[str]
    rows: list[list[object]]
    row_count: int
    truncated: bool = False



class QueryRecord(BaseModel):
    """一次真实执行的查询，给用户看的「工具调用明细」。

    为什么单独存一份、而不是从 `note()` 的文本里捞：`note(step, message)` 把 `step`
    丢掉了（只留 message 进 `steps: list[str]`），而这个表的第一列就是类型；而「影响」
    这一列在全仓没有任何来源。归因一次要跑好几条 SQL，用户要能看清每条查的是什么、
    口径有没有被改动过——这是"数字为什么可信"的凭据，不是装饰。
    """

    kind: str  # 总计（序列）/ 维度拆解（维度 × 期矩阵）
    content: str  # 人话：指标 · 按什么维度 · 哪一段分区
    impact: str = ""  # 口径相关的影响说明（额外过滤、口径过滤完整…）
    sql: str = ""
    ok: bool = True
    error: str = ""
