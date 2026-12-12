"""表结构同步：把表清单、字段、类型、中文注释、分区拉成本地缓存。

两种来源：
  --source ddl  --dir <bigdata_job/omigo_dw/sql>  离线引导，解析 Hive DDL
  --source odps                                   真实 MaxCompute 元数据

表结构不手工维护——它的质量由数仓的 COMMENT 决定，不由本文件决定。
默认只收 dim_ / dwd_ / dws_ 前缀，**ADS / AL / mid_al_ 都不收**。

这条规矩和护栏是一致的：ADS 是报表的最终产物，口径为单张报表定制、可能含看不见的
过滤，报表下线表也没了；AL（`al_superset_*`）更是报表成品。`src/guard.py` 里有
一条硬拦，知识库里出现 ADS 表也会被拒。

**「看 ETL」和「可以取」是两件事**：`--etl` 把线上脚本拉下来是为了核对口径
（写卡片时照着它抄算法），不代表它可以作为取数来源。理由见
`knowledge/boundaries/README.md`。

用法：
    python -m src.sync_schema --source odps
    python -m src.sync_schema --source odps --markdown ddl/sitindw_schema.md
    python -m src.sync_schema --source ddl --dir <含建表 SQL 的目录>
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from src.cardfile import load_yaml
from src.config import ENTITIES_DIR, KB_DIR, ROOT
from src.models import ColumnSchema, PartitionSchema, TableSchema

logger = logging.getLogger(__name__)

SCHEMA_CACHE = KB_DIR / "tables" / "schema_cache.json"
DDL_DIR = KB_DIR / "tables" / "ddl"
ETL_DIR = KB_DIR / "tables" / "etl"
# DDL 来源目录由 --dir 或环境变量给。不写死路径——这个 harness 要在 Windows 和 Mac
# 上都能跑，写死一个 G: 盘路径在 Mac 上直接跑不起来。
DEFAULT_DDL_DIR = Path(os.environ.get("QIULIWA_DDL_DIR", ""))
ALLOWED_PREFIXES = ("dim_", "dwd_", "dws_")
# 临时备份表（如 dwd_trade_waffo_settlement_di_bak_20261020）不是数仓模型的一部分：
# 口径与主表相同、通常没有注释，收进数据字典只会让 agent 把备份当正式表去查。
_BACKUP_TABLE = re.compile(
    r"(?:^|_)(?:bak|backup)(?:_\d{8})?(?:_|$)", re.IGNORECASE,
)
# 影子/临时测试表（如 dws_x_wf_test_20261207、..._wf_shadow_test_20261207）
# 也不是数仓模型：它们通常没有注释、口径随时会变，收进来只会污染路由。
_TEST_TABLE = re.compile(
    r"(?:^|_)(?:test|shadow_test|tmp|temp)(?:_\d{8})?(?:_|$)", re.IGNORECASE,
)

_CREATE = re.compile(
    r"create\s+(?:external\s+)?table\s+(?:if\s+not\s+exists\s+)?([\w.`]+)\s*\(",
    re.IGNORECASE,
)
_TABLE_COMMENT = re.compile(r"^\s*comment\s*'((?:[^']|'')*)'", re.IGNORECASE | re.MULTILINE)
_PARTITIONED_BY = re.compile(r"partitioned\s+by\s*\(", re.IGNORECASE)
_COLUMN = re.compile(r"^\s*`?(\w+)`?\s+(.*?)\s+comment\s+'(.*)'\s*,?\s*$", re.IGNORECASE)
# 兜底分支（没有 comment 的行）认列名的依据。反引号可选，和 Hive 里 `id` 的写法一致
_IDENTIFIER = re.compile(r"`?[A-Za-z_][A-Za-z0-9_]*`?")
# 表级约束 / 表属性的起始词。它们开头的行同样长得像"名字 类型"
# （`primary key (id) disable novalidate` → `primary` + 剩下的一串），得靠这个词表排掉
_NON_COLUMN_LEADING = frozenset(
    {
        "primary", "constraint", "unique", "index", "foreign", "clustered",
        "partition", "row", "stored", "location", "serde", "using", "tblproperties",
        "lifecycle",
    }
)


def skip_string_literal(text: str, index: int) -> int:
    """从 `index`（指向开引号）跳到字面量**之后**。处理 `''` 转义。"""
    i = index + 1
    while i < len(text):
        if text[i] == "'":
            if i + 1 < len(text) and text[i + 1] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return len(text)


def strip_line_comments(text: str) -> str:
    """把 `--` 行注释换成**等长空白**（换行原样保留），返回新串。

    等长是刻意的：调用方要拿剥离后的文本去原文上取下标（括号配对、列块切片），
    长度一变那些下标就全错位了。

    **必须跳过字符串字面量**：`comment '见需求 -- 注意'` 里的 `--` 是注释正文，
    按注释切掉等于把列的注释改掉——而列注释是"模型写得对不对"的能力上限。
    """
    out = list(text)
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            i = skip_string_literal(text, i)
            continue
        if ch == "-" and text.startswith("--", i):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            for k in range(i, end):
                out[k] = " "
            i = end
            continue
        i += 1
    return "".join(out)


def _find_matching_paren(text: str, open_idx: int) -> int:
    """返回与 text[open_idx] 的 '(' 配对的 ')' 的下标；找不到返回 -1。

    **必须跳过字符串字面量**：列注释里带括号是常态（`comment '金额(不含税)'`），
    而只数括号字符的话，注释里那个 `)` 会被当成列的结束——它后面**所有列被静默丢掉**，
    而 `parse_ddl_file` 照样返回一个"成功"的 TableSchema。错得没有任何信号，
    是这一类里最危险的一种（字段清单驱动 prompt，模型只能照着猜）。
    """
    depth = 0
    i = open_idx
    while i < len(text):
        ch = text[i]
        if ch == "'":
            i = skip_string_literal(text, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _unescape(value: str) -> str:
    return value.replace("''", "'").strip()


def _parse_columns(block: str) -> list[ColumnSchema]:
    """解析 DDL 里的一段字段定义。

    先找 comment，再切名字和类型——这样类型里的逗号（decimal(10,2)、map<string,int>）
    不会把行切坏。没有 comment 的行按"名字 类型"处理。
    """
    columns: list[ColumnSchema] = []
    for raw_line in block.splitlines():
        # 行尾注释要先剥：`id bigint, -- 主键` 会让 `_COLUMN` 整体失配、落到兜底分支，
        # 于是 type 解析成 `bigint, -- 主键`、comment 变成空——错的字段清单进 prompt，
        # 模型照着它写出来的 SQL 直接语法错。
        line = strip_line_comments(raw_line).strip().rstrip(",")
        # 整行注释剥完就是空白，走上面这条 not line 即可，不用再单判 `--`
        if not line:
            continue
        m = _COLUMN.match(line)
        if m:
            columns.append(
                ColumnSchema(name=m.group(1), type=m.group(2).strip(), comment=_unescape(m.group(3)))
            )
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        head = parts[0]
        # 兜底分支只该收"名字 类型"。`primary key (id) disable novalidate` 切出来的
        # 第一段 `primary` 也是合法标识符，所以要再排掉表级约束的起始词——
        # 否则它会变成一条名叫 primary、类型是 `key (id) disable novalidate` 的假列，
        # 写进 schema_cache.json 并进 prompt。
        if not _IDENTIFIER.fullmatch(head) or head.strip("`").lower() in _NON_COLUMN_LEADING:
            logger.debug("跳过认不出的列定义行：%s", line)
            continue
        columns.append(ColumnSchema(name=head.strip("`"), type=parts[1].strip()))
    return columns


def parse_ddl_file(path: Path) -> TableSchema | None:
    """从一份 Hive 建表 SQL 里解析出表结构。解析不了就返回 None，由调用方报告。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    # 搜索和括号配对在**剥过注释**的文本上做。两件事都在防同一个场景：文件里保留
    # 改表前的历史 DDL 是常见做法，而那段注释掉的定义里同样有 `create table` 和括号——
    # 直接 search 会命中它，解析出一张**列全空**的假表进缓存和白名单，看起来完全正常。
    # 剥离是等长的，下标回原文切片照样准；行尾注释留给 `_parse_columns` 逐行处理。
    search_text = strip_line_comments(text)
    m = _CREATE.search(search_text)
    if not m:
        return None
    # 反引号逐个去掉而不是只 strip 首尾：Hive 允许逐段加（`` `sitindw`.`dwd_x` ``），
    # 只去首尾的话裸表名会带着一个反引号，前缀过滤和按裸名查表都会落空
    table_name = m.group(1).replace("`", "")
    open_idx = search_text.index("(", m.end() - 1)
    close_idx = _find_matching_paren(search_text, open_idx)
    if close_idx < 0:
        return None

    columns = _parse_columns(text[open_idx + 1 : close_idx])

    partitions: list[PartitionSchema] = []
    p_match = _PARTITIONED_BY.search(search_text, close_idx)
    if p_match:
        p_open = search_text.index("(", p_match.end() - 1)
        p_close = _find_matching_paren(search_text, p_open)
        if p_close > 0:
            for col in _parse_columns(text[p_open + 1 : p_close]):
                partitions.append(
                    PartitionSchema(name=col.name, type=col.type, comment=col.comment)
                )

    # 分区列并进 columns：pyodps 的 `schema.columns` 本来就含分区列（现网的
    # schema_cache.json 里 `pt` 就在 columns 里）。ddl 源不并的话两个源的字段集不同——
    # 多表卡片的关联键校验（join.keys 里就是 pt）会判"这张表里不存在"，
    # card_draft 也会对每张表报"表不在 schema 缓存里"。
    columns = columns + [
        ColumnSchema(name=p.name, type=p.type, comment=p.comment) for p in partitions
    ]

    table_comment = ""
    # 表注释也要从剥过注释的文本上找：`-- comment '旧口径'` 这种留痕同样会被误命中
    tail = search_text[close_idx + 1 :]
    tc = _TABLE_COMMENT.search(tail)
    if tc:
        table_comment = _unescape(tc.group(1))

    return TableSchema(
        name=table_name, comment=table_comment, columns=columns, partitions=partitions
    )


def sync_from_ddl(ddl_dir: Path) -> tuple[dict[str, TableSchema], list[str]]:
    """从目录里的建表 SQL 收表。

    **按解析出来的表名过滤，不看文件名**：文件名是"当年谁建的这份文件"，
    表名才是"这份 DDL 到底建了哪张表"。按文件名过滤两个方向都会错——
    `ads_report.sql` 里建的 `dim_hidden` 被静默丢掉（该收的没收），
    `dwd_fake.sql` 里建的 `ads_secret` 被收进缓存（不该收的收了，
    而护栏的表白名单就来自缓存）。
    """
    cache: dict[str, TableSchema] = {}
    skipped: list[str] = []
    for path in sorted(ddl_dir.glob("*.sql")):
        schema = parse_ddl_file(path)
        if schema is None:
            skipped.append(path.name)
            continue
        if not schema.bare_name.startswith(ALLOWED_PREFIXES):
            continue
        if _BACKUP_TABLE.search(schema.bare_name) or _TEST_TABLE.search(schema.bare_name):
            continue
        # 用裸表名当 key，和 odps 源、和现网的 schema_cache.json 保持一致——
        # 用 DDL 里的 `sitindw.xxx` 当 key 会让所有按裸名查表的地方
        # （kb.table / 完整性测试 / card_draft）都找不到表
        cache[schema.bare_name] = schema
    return cache, skipped


def sync_from_odps(project: str, endpoint: str, prefixes: tuple[str, ...] = ALLOWED_PREFIXES):
    """真实 MaxCompute：走元数据 API，不手工维护。需要 AK/SK 环境变量。"""
    import os

    from odps import ODPS

    o = ODPS(
        access_id=os.environ["ALIYUN_AK_ID"],
        secret_access_key=os.environ["ALIYUN_AK_SECRET"],
        project=project,
        endpoint=endpoint,
    )
    cache: dict[str, TableSchema] = {}
    for prefix in prefixes:
        for t in o.list_tables(prefix=prefix):
            if _BACKUP_TABLE.search(t.name) or _TEST_TABLE.search(t.name):
                continue
            schema = o.get_table(t.name)
            cache[schema.name] = TableSchema(
                name=schema.name,
                comment=schema.comment or "",
                columns=[
                    ColumnSchema(name=c.name, type=str(c.type), comment=c.comment or "")
                    for c in schema.table_schema.columns
                ],
                partitions=[
                    PartitionSchema(name=p.name, type=str(p.type))
                    for p in schema.table_schema.partitions
                ],
            )
    return cache, []


def _partition_text(partition) -> str:
    """取一个分区的文本形态。

    优先 `partition_spec`（`pt='20260925',hh='10'`）——它的拼法一直没变过；
    `name` 的拼法在 pyodps 各版本之间变过（`pt=20260925/hour=10`），所以才要
    两种形态都认。
    """
    spec = getattr(partition, "partition_spec", None)
    if spec:
        return str(spec)
    return str(getattr(partition, "name", ""))


def parse_partition_spec(spec: str) -> dict[str, str]:
    """把分区串解析成 {分区键: 值}，键名统一小写。

    两种形态都要认：`pt=20260925/hour=10`（pyodps 按路径拼的 name）和
    `pt='20260925',hh='10'`（partition_spec，值带引号）。MaxCompute 的分区值里
    不会出现 `/` 和 `,`（它们是路径和 spec 的分隔符），所以按这两个字符切是安全的。
    """
    pairs: dict[str, str] = {}
    for chunk in re.split(r"[/,]", spec or ""):
        key, sep, value = chunk.partition("=")
        if not sep:
            continue  # 没有 `=` 的整串是裸值，交给调用方兜底
        pairs[key.strip().strip("`").lower()] = value.strip().strip("'\"")
    return pairs


def latest_partition_value(table, partition_key: str) -> str:
    """取多级分区表里**第一级**分区的最新值。

    `p.name` 在多级分区下是整条分区路径（`pt=20260925/hour=10`）：
    `split("=")[-1]` 取到的是最后一级（小时 `10`），拿它去拼 `WHERE pt = '10'`
    查到的是空分区——业务字典会**静默变成空表**。空字典比报错难查得多：
    表现是实体解析查不到词，而用户已经说过一遍了。
    """
    partitions = list(getattr(table, "partitions", None) or [])
    if not partitions:
        name = getattr(table, "name", "") or "这张表"
        # `max()` 的 "max() arg is an empty sequence" 指不出是哪张表、下一步干什么
        raise RuntimeError(
            f"{name} 一个分区都没有（table.partitions 为空），取不到最新快照。"
            f"先确认表名没写错、以及上游 ETL 今天有没有把分区产出——"
            f"分区还没产出时表里没有数据，同步出来的业务字典也会是空的。"
        )
    wanted = (partition_key or "").strip().lower()
    values: list[str] = []
    for p in partitions:
        text = _partition_text(p)
        pairs = parse_partition_spec(text)
        if pairs:
            # 键名对不上（调用方传错、或表换过分区列）时退到分区定义的第一级，
            # 也比拿最后一级的值去拼 SQL 强
            values.append(pairs[wanted] if wanted in pairs else next(iter(pairs.values())))
        else:
            values.append(text.strip().strip("'\""))
    return max(values)


def sync_entities_from_odps(
    project: str, endpoint: str, dim_table: str = "dim_pub_app_df", column: str = "app_name"
) -> list[dict[str, str]]:
    """从维表生成业务字典。

    设计文档把"业务实体映射"列为需要手工维护的两样之一，但补了一句：
    如果应用信息本身在维表里，就从维表同步生成。sitindw 有 dim_pub_app_df，
    所以产品的字典也不该手写——手写的迟早和线上脱节。
    """
    import os

    from odps import ODPS

    o = ODPS(
        access_id=os.environ["ALIYUN_AK_ID"],
        secret_access_key=os.environ["ALIYUN_AK_SECRET"],
        project=project,
        endpoint=endpoint,
    )
    table = o.get_table(dim_table)
    partition_key = table.table_schema.partitions[0].name if table.table_schema.partitions else ""
    if not partition_key:
        raise RuntimeError(f"{dim_table} 没有分区字段，无法取最新快照")

    latest = latest_partition_value(table, partition_key)
    cols = {c.name.lower() for c in table.table_schema.columns}
    extra_cols = [
        name for name in ("platform", "app_id", "byteplus_id", "app_package")
        if name in cols
    ]
    select_cols = [column, *extra_cols]
    sql = f"SELECT {', '.join(select_cols)} FROM {dim_table} WHERE {partition_key} = '{latest}'"
    with o.execute_sql(sql).open_reader() as reader:
        rows = reader.to_pandas()

    def _text(value: object) -> str:
        text = str(value).strip()
        return "" if text.lower() in ("nan", "none", "<na>") else text

    entries = []
    for _, row in rows.iterrows():
        value = _text(row[column])
        if not value:
            continue
        entry = {"key": value, "value": value}
        if "platform" in extra_cols:
            entry["platform"] = _text(row["platform"])
        if "app_id" in extra_cols:
            entry["app_id"] = _text(row["app_id"])
        if "byteplus_id" in extra_cols:
            entry["byteplus_id"] = _text(row["byteplus_id"])
        if "app_package" in extra_cols:
            entry["package"] = _text(row["app_package"])
        entries.append(entry)
    return sorted(entries, key=lambda e: e["key"])


def sync_distinct_values(
    project: str, endpoint: str, table: str, column: str, partition_key: str = "pt"
) -> list[dict[str, str]]:
    """从某张表里取某个字段的去重取值，生成业务字典。

    渠道（Facebook / Google / TikTok）这类枚举值散在事实表里，没有一个专门的维表，
    但同样是"用户会说、必须精确匹配"的东西——猜错渠道名查出来的是别的渠道的数据。
    """
    import os

    from odps import ODPS

    o = ODPS(
        access_id=os.environ["ALIYUN_AK_ID"],
        secret_access_key=os.environ["ALIYUN_AK_SECRET"],
        project=project,
        endpoint=endpoint,
    )
    t = o.get_table(table)
    latest = latest_partition_value(t, partition_key)
    sql = (
        f"SELECT DISTINCT {column} FROM {table} "
        f"WHERE {partition_key} = '{latest}' AND {column} IS NOT NULL"
    )
    with o.execute_sql(sql).open_reader() as reader:
        rows = reader.to_pandas()

    entries = []
    for value in rows[column].tolist():
        text = str(value).strip()
        if text and text.lower() != "nan":
            entries.append({"key": text, "value": text})
    return sorted(entries, key=lambda e: e["key"])


def _yaml_scalar(value: str) -> str:
    """把一个值渲染成 YAML 标量，该加引号的加引号。

    渠道名之类的值来自**广告明细表的自由文本**：`Facebook #1` 里的 `#` 会被当成
    注释（值被静默截成 `Facebook`）、`a: b` 会被读成嵌套映射、`[x]` 直接解析报错、
    `123` 会被读成数字——而实体解析是**精确匹配**，存错的值等于查不出数据
    （甚至查出别人的数据）。

    不需要引号的值保持裸标量（`key: Facebook`）：这份文件是给人看、给人改的，
    全量加引号会让它难读。
    """
    if not value:
        return "''"
    # 控制字符（含换行、Tab）和首尾空白走双引号风格：单引号风格会把换行折成空格、
    # 某些解析器还会吃掉首尾空白，值就被改了
    if any(ord(ch) < 0x20 for ch in value) or value != value.strip():
        return json.dumps(value, ensure_ascii=False)
    try:
        # 用解析器自己跑一遍往返：解析回来不等于原值（被 `#` 截断 / 读成数字、布尔、
        # 列表、映射）就必须引号。比自己列黑名单可靠——漏掉一个就是又一次静默丢数据。
        if load_yaml(value) == value:
            return value
    except yaml.YAMLError:
        pass  # 压根解析不了的（`a: b` 之类）走到下面加引号
    return "'" + value.replace("'", "''") + "'"


def _illegal_entity_value(value: str) -> str:
    """字典值里**不该出现**的字符，返回第一个命中的（没有则空串）。

    值会原样进 SQL 字面量（`col = 'value'`）、进提示词、进护栏的核对片段。单引号会把
    字面量提前闭合（语义被改写）、换行/制表符会让"一个值"跨行（YAML 里也要额外处理）。
    合法值是 slug（`haven`、`beth_android`、`facebook`），这些字符一个都不需要。
    """
    for char in (chr(39), chr(34), chr(10), chr(13), chr(9)):
        if char in (value or ""):
            return char
    return ""


def write_entities(entries: list[dict[str, str]], kind: str, column: str, path: Path) -> None:
    lines = [
        "# 业务字典：用户怎么说 → 库里哪一列等于什么值。",
        "# 由 src.sync_schema.py --entities 从维表自动生成，**不要手工编辑**。",
        "# 实体解析只查这里，查不到就报错让用户确认——绝不允许模型推测名称，",
        "# 猜错的后果是查出别人的数据，比报错危险得多。",
        f"kind: {kind}",
        f"column: {column}",
        "entries:",
    ]
    for entry in entries:
        # **同步这一层就挡住非法值**：字典里的值会同时进三处——提示词（模型照抄）、
        # 护栏（`required_filters` 核对）、代码拼的 SQL（`_build_query_sql`）。值里带
        # 单引号/换行就是语法错或语义改写，而这一层没有任何地方拦得住（护栏只看形状）。
        # 现在字典里的值都是 slug 所以没暴露，但"靠运气"和"钉住"是两回事：宁可在这里
        # 跳过并告警，也不要写进一份会让取数静默出错的字典。
        bad = _illegal_entity_value(entry.get("value", ""))
        if bad:
            logger.warning(
                "跳过业务字典里的一条：%s=%r 含非法字符 %r（会进 SQL 字面量/提示词），"
                "keyword=entity_value_rejected",
                entry.get("key", ""),
                entry.get("value", ""),
                bad,
            )
            continue
        parts = [
            f"  - key: {_yaml_scalar(entry['key'])}",
            f"    value: {_yaml_scalar(entry['value'])}",
        ]
        if entry.get("platform"):
            parts.append(f"    platform: {_yaml_scalar(entry['platform'])}")
        for field in ("app_id", "byteplus_id", "package"):
            if entry.get(field):
                parts.append(f"    {field}: {_yaml_scalar(entry[field])}")
        lines.append("\n".join(parts))
    # 原子写：这份字典被截断的话，**所有带实体的取数全挂**（见 write_text_atomic）
    write_text_atomic(path, "\n".join(lines) + "\n")


def collect_nodes(fetch_page, *, page_size: int = 100, max_pages: int = 50) -> list[dict]:
    """把 DataWorks 的节点列表**按页取完**。

    以前只取第 1 页（`PageSize=100, PageNumber=1`）。项目里 49 个节点时看不出来，
    一旦超过 100 个，多出来的节点会被**静默漏掉**——ETL 是口径的权威来源，
    少拉一个节点就是少一份口径依据，而没有任何地方会报错。

    `fetch_page(page) -> (本页节点, 总数)`，抽成回调是为了不用真的连 DataWorks 就能测。
    `max_pages` 是兜底：接口报了错的总数时不要在这里死循环。
    """
    nodes: list[dict] = []
    for page in range(1, max_pages + 1):
        batch, total = fetch_page(page)
        nodes.extend(batch)
        if len(batch) < page_size:  # 最后一页（不满一页）
            break
        if total and len(nodes) >= total:  # 接口给了总数就按总数停
            break
    return nodes


def sync_etl_from_dataworks(
    project_id: int, region: str = "us-west-1", env: str = "PROD"
) -> dict[str, str]:
    """从 DataWorks 拉线上 ETL 脚本。

    这是**口径的权威来源**——表结构告诉你"有哪些字段"，ETL 告诉你"这个字段怎么算出来的"。
    写指标卡片时对照它的注释块（很多节点头部就写着口径和坑）。

    走 DataWorks OpenAPI（不是 MaxCompute）：Data Studio 里的节点才是人写的脚本，
    MaxCompute 只存执行结果。需要 AK 所属的 RAM 账号是该项目成员。
    """
    import os

    from aliyunsdkcore.client import AcsClient
    from aliyunsdkcore.request import CommonRequest

    client = AcsClient(os.environ["ALIYUN_AK_ID"], os.environ["ALIYUN_AK_SECRET"], region)

    def call(action: str, **params):
        request = CommonRequest()
        request.set_domain(f"dataworks.{region}.aliyuncs.com")
        request.set_version("2020-05-18")
        request.set_action_name(action)
        request.set_method("POST")
        for key, value in params.items():
            request.add_query_param(key, value)
        return json.loads(client.do_action_with_exception(request))

    def fetch_page(page: int) -> tuple[list[dict], int]:
        data = call(
            "ListNodes", ProjectId=project_id, ProjectEnv=env, PageSize=100, PageNumber=page
        )
        body = data.get("Data") or {}
        return (body.get("Nodes") or [], int(body.get("TotalCount") or 0))

    nodes = collect_nodes(fetch_page)
    logger.info("DataWorks 节点拉全：%d 个（project_id=%s）", len(nodes), project_id)

    result: dict[str, str] = {}
    for node in nodes:
        name, node_id = node.get("NodeName"), node.get("NodeId")
        for attempt in range(3):
            try:
                code = call("GetNodeCode", NodeId=node_id, ProjectEnv=env).get("Data") or ""
                result[name] = code
                break
            except Exception as e:  # noqa: BLE001
                # DataWorks 对同一账号有 QPS 限制，撞上了退避重试
                if attempt == 2:
                    result[name] = f"-- 拉取失败：{str(e)[:200]}"
                else:
                    time.sleep(3)
    return result


_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_filename(name: str, fallback: str = "node") -> str:
    """把 DataWorks 的节点名变成能落盘的文件名。

    节点名是**人手起的**，里面完全可能出现 `/`（"支付/订单合并"）或 `:`。
    Windows 上 `/` 会被当成路径分隔符——写到不存在的子目录里，抛
    FileNotFoundError，整批 ETL 一条都没落盘，而错误信息只说"路径不存在"。
    原始名字不会丢：它照样写在文件头的 `-- {name}` 里。
    """
    cleaned = _UNSAFE_FILENAME.sub("_", (name or "").strip()).strip(". ")
    return cleaned or fallback


def write_etl(etl_map: dict[str, str], out_dir: Path, project: str = "sitindw") -> None:
    """把 ETL 节点脚本落盘。

    文件名会把 `/` `:` 这类字符换成 `_`，所以**两个不同的节点可能撞成同一个文件名**
    （"支付/订单合并" 和 "支付:订单合并"）——后写的静默覆盖先写的，
    丢掉一份口径权威文件而命令行还说"ETL 脚本 2 个"。这里显式撞名检测 +
    给出唯一后缀，并把冲突打到 stderr。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    used: dict[str, str] = {}  # 文件名 -> 原始节点名（用来报冲突）
    for name, code in sorted(etl_map.items()):
        filename = f"{safe_filename(name)}.sql"
        if filename in used and used[filename] != name:
            original = safe_filename(name)
            suffix = 2
            while f"{original}_{suffix}.sql" in used:
                suffix += 1
            print(
                f"注意：ETL 节点「{used[filename]}」和「{name}」的文件名都是 {filename}，"
                f"后者写成 {original}_{suffix}.sql（同名会互相覆盖，丢掉一份口径依据）",
                file=sys.stderr,
            )
            filename = f"{original}_{suffix}.sql"
        used[filename] = name
        header = (
            f"-- {name}\n"
            f"-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 {project}），"
            f"**不要手工编辑**。\n"
            f"-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。\n\n"
        )
        write_text_atomic(out_dir / filename, header + code + "\n")


def write_text_atomic(path: Path, text: str) -> None:
    """原子写文本：先写临时文件再 `replace`（同一个目录内，`replace` 是原子的）。

    直接 `write_text` 的话，中途被 Ctrl-C / OOM 打断会留下**截断的文件**，
    后果按文件不同：缓存坏了服务直接起不来（它是在 import 期被读的）；
    `apps.yaml` 被截断 → `load_entities` 抛错 → **所有带实体的取数全挂**；
    截在行边界上最阴——静默少几个条目，用户收到「业务字典里没有「haven」」
    而字典其实还在。

    临时文件名里带 pid 和随机数：固定名 `.tmp` 只在一个人跑的时候没事，
    两个人同时同步会往同一个临时文件里写，replace 出来的可能是 A 的前半截 +
    B 的后半截。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(path)
    except BaseException:
        # Ctrl-C 也是 BaseException，中途退出同样要清：不然知识库目录里会攒下
        # 一个个半截文件，下次排查时还会被当成正常产物去读
        tmp_path.unlink(missing_ok=True)
        raise


def write_cache(cache: dict[str, TableSchema], out_path: Path = SCHEMA_CACHE) -> None:
    """写缓存。**原子写**（见 `write_text_atomic`）：同步中途被 Ctrl-C / OOM 打断
    会留下半截 JSON，而网页服务是在 **import 期**构造 KnowledgeBase 去读它的——
    缓存坏了服务直接起不来，报错还只是一句 JSON 解析错，看不出是缓存的事。
    """
    payload: dict[str, object] = {
        name: schema.model_dump() for name, schema in sorted(cache.items())
    }
    # 记一次同步时间和表数：不然没人知道这份字段清单是三个月前还是昨天的（UTC）
    payload["_meta"] = {
        "synced_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tables": len(cache),
    }
    write_text_atomic(
        out_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    )


def sync_ddl_from_odps(project: str, endpoint: str, tables: list[str]) -> dict[str, str]:
    """拉每张表的真实建表语句。

    用 `show create table` 而不是自己从元数据拼——拼出来的会丢 STORED AS、
    TBLPROPERTIES、LIFECYCLE 这些信息，而排查问题时恰恰要看这几项。

    注意 pyodps 的坑：`open_reader().to_pandas()` 对多行文本结果会把 DDL 的每一行
    读成列名、行数为 0。所以走 `instance.get_task_results()` 拿原始字符串。
    """
    import os

    from odps import ODPS

    o = ODPS(
        access_id=os.environ["ALIYUN_AK_ID"],
        secret_access_key=os.environ["ALIYUN_AK_SECRET"],
        project=project,
        endpoint=endpoint,
    )
    out: dict[str, str] = {}
    for name in tables:
        bare = name.split(".")[-1]
        try:
            results = o.execute_sql(f"show create table {bare}").get_task_results()
            out[bare] = "\n".join(str(v) for v in results.values()).strip()
        except Exception as e:  # noqa: BLE001
            # 单张表拉不到不该让整批失败，但要在文件里留痕
            out[bare] = f"-- 拉取失败：{str(e)[:200]}"
    return out


def format_ddl(ddl: str) -> str:
    """把 MaxCompute 返回的单行长 DDL 拆成一行一个字段，便于阅读。

    只做缩进和换行，不改任何一个字符的内容——注释里的逗号、括号都不会被切到
    （只在括号深度为 0 的逗号处断开）。
    """
    open_idx = ddl.find("(")
    if open_idx < 0:
        return ddl
    depth = 0
    close_idx = -1
    for i in range(open_idx, len(ddl)):
        if ddl[i] == "(":
            depth += 1
        elif ddl[i] == ")":
            depth -= 1
            if depth == 0:
                close_idx = i
                break
    if close_idx < 0:
        return ddl

    head, body, tail = ddl[:open_idx], ddl[open_idx + 1 : close_idx], ddl[close_idx:]

    fields: list[str] = []
    buf: list[str] = []
    depth = 0
    in_str = False
    for ch in body:
        if ch == "'":
            in_str = not in_str
        if not in_str:
            if ch in "(<":
                depth += 1
            elif ch in ")>":
                depth -= 1
            elif ch == "," and depth == 0:
                fields.append("".join(buf).strip())
                buf = []
                continue
        buf.append(ch)
    if "".join(buf).strip():
        fields.append("".join(buf).strip())

    rendered = ",\n".join(f"    {f}" for f in fields)
    tail = tail.replace(") PARTITIONED BY (", ")\nPARTITIONED BY (\n    ").replace(
        ") STORED AS", "\n)\nSTORED AS"
    )
    return f"{head}(\n{rendered}\n{tail}"


def write_ddl(ddl_map: dict[str, str], out_dir: Path = DDL_DIR, project: str = "") -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, ddl in sorted(ddl_map.items()):
        header = (
            f"-- {name}\n"
            f"-- 由 src.sync_schema.py --ddl 从 {project or 'MaxCompute'} 拉取，"
            f"**不要手工编辑**。\n"
            f"-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。\n"
            f"-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。\n\n"
        )
        write_text_atomic(out_dir / f"{name}.sql", header + format_ddl(ddl) + "\n")


def render_markdown(cache: dict[str, TableSchema], project: str = "") -> str:
    """人可读的表结构文档：按层分组，字段带注释，便于评审和补注释。"""
    layers: dict[str, list[TableSchema]] = {}
    for schema in cache.values():
        layers.setdefault(schema.bare_name.split("_")[0], []).append(schema)

    title = f"# {project} 表结构" if project else "# 表结构"
    lines = [
        title,
        "",
        (
            f"由 `python -m src.sync_schema --source odps` 从 MaxCompute 元数据生成，"
            f"共 {len(cache)} 张表。**不要手工编辑**——改注释请改数仓，然后重新同步。"
        ),
        "",
    ]

    order = {"dim": 0, "dwd": 1, "dws": 2}
    for layer in sorted(layers, key=lambda k: (order.get(k, 9), k)):
        tables = sorted(layers[layer], key=lambda s: s.bare_name)
        lines += [f"## {layer.upper()}（{len(tables)} 张）", ""]
        for schema in tables:
            missing = sum(1 for c in schema.columns if not c.comment)
            lines += [f"### `{schema.name}`", ""]
            if schema.comment:
                lines += [schema.comment, ""]
            parts = ", ".join(
                f"`{p.name}`" + (f"（{p.comment}）" if p.comment else "")
                for p in schema.partitions
            )
            lines += [f"分区：{parts or '（无分区）'}", ""]
            lines += ["| 字段 | 类型 | 注释 |", "|---|---|---|"]
            for col in schema.columns:
                comment = col.comment or "⚠️ 缺注释"
                lines.append(f"| `{col.name}` | {col.type} | {comment} |")
            if missing:
                lines += [
                    "",
                    (
                        f"> ⚠️ 有 {missing} 个字段没有注释，模型只能靠猜。"
                        f"字段注释是取数 agent 的能力上限，建议回数仓补齐。"
                    ),
                ]
            lines.append("")
    return "\n".join(lines) + "\n"


def load_cache(path: Path = SCHEMA_CACHE) -> dict[str, TableSchema]:
    """读缓存。损坏时给一句能照着做的错，而不是一句 JSON 解析错。

    知识库模式首次查询或热更新时使用。Ossie 模式从自己的模型读取表结构。
    """
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(
            f"schema 缓存读不出来（{path}）：{e}。"
            f"重新同步一次即可：python -m src.sync_schema --source odps"
            f"（或 --source ddl --dir <建表语句目录>）"
        ) from e
    if not isinstance(raw, dict):
        raise TypeError(f"schema 缓存的结构不对（{path}）：顶层应该是对象")
    # `_meta` 是同步时间这类元信息，不是表；早期版本没有这个键
    raw.pop("_meta", None)
    return {name: TableSchema.model_validate(body) for name, body in raw.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="同步表结构到 kb/schema_cache.json")
    parser.add_argument("--source", choices=["ddl", "odps"], default="ddl")
    parser.add_argument(
        "--dir",
        type=Path,
        default=DEFAULT_DDL_DIR,
        help="DDL 来源目录（--source ddl 时必填，也可用环境变量 QIULIWA_DDL_DIR）",
    )
    parser.add_argument("--project", default="", help="odps 源：MaxCompute project（默认取 MC_PROJECT）")
    parser.add_argument("--endpoint", default="", help="odps 源：MaxCompute endpoint（默认取 MC_ENDPOINT）")
    parser.add_argument(
        "--prefix",
        default="",
        help="只收这些前缀，逗号分隔（默认 dim_,dwd_,dws_；ADS / AL 一律不收，护栏也拦）",
    )
    parser.add_argument("--out", type=Path, default=SCHEMA_CACHE)
    parser.add_argument(
        "--force",
        action="store_true",
        help="这次一张表都没解析出来时，也允许覆盖已有缓存（默认拒绝，见 main 里的说明）",
    )
    parser.add_argument("--markdown", type=Path, default=None, help="同时输出人可读的表结构文档")
    parser.add_argument(
        "--entities",
        action="store_true",
        help="同时从维表 dim_pub_app_df 同步业务字典到 entities/apps.yaml",
    )
    parser.add_argument(
        "--etl",
        action="store_true",
        help="同时从 DataWorks 拉线上 ETL 脚本到 knowledge/tables/etl/",
    )
    parser.add_argument(
        "--dw-project-id",
        type=int,
        default=280924,
        help="DataWorks 项目 ID（默认 sitindw）",
    )
    parser.add_argument(
        "--ddl",
        action="store_true",
        help="同时把每张表的建表语句拉到 knowledge/tables/ddl/",
    )
    args = parser.parse_args(argv)

    prefixes = (
        tuple(p.strip() for p in args.prefix.split(",") if p.strip())
        if args.prefix
        else ALLOWED_PREFIXES
    )

    if args.source == "ddl":
        if not str(args.dir) or str(args.dir) == ".":
            print(
                "--source ddl 需要 --dir 指定含建表 SQL 的目录"
                "（或设环境变量 QIULIWA_DDL_DIR）。"
                "接真实 MaxCompute 一般不需要它——用 --source odps 直接拉元数据",
                file=sys.stderr,
            )
            return 1
        if not args.dir.exists():
            print(f"DDL 目录不存在：{args.dir}", file=sys.stderr)
            return 1
        # 这两个参数在 ddl 源下不生效（前缀是写死的，字典要从维表读元数据）。
        # 静默忽略会让维护者以为"限定了前缀/同步了字典"，退出码还是 0——
        # 说一声，别让他拿着一个没生效的配置去查问题。
        if args.prefix:
            print(
                f"注意：--prefix 只在 --source odps 下生效，本次按默认前缀 "
                f"{','.join(ALLOWED_PREFIXES)} 收表",
                file=sys.stderr,
            )
        if args.entities:
            print(
                "注意：--entities 需要从维表读元数据，只在 --source odps 下生效，本次没同步业务字典",
                file=sys.stderr,
            )
        cache, skipped = sync_from_ddl(args.dir)
    else:
        import os

        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
        project = args.project or os.environ.get("MC_PROJECT", "")
        endpoint = args.endpoint or os.environ.get("MC_ENDPOINT", "")
        if not project or not endpoint:
            print(
                "--source odps 需要 project 和 endpoint：写进 .env（MC_PROJECT / MC_ENDPOINT）"
                "或用 --project / --endpoint 传入",
                file=sys.stderr,
            )
            return 1
        # 这一整段都走网络。以前没有异常边界：AK 没配时 pyodps 抛的是裸
        # `KeyError: 'ALIYUN_AK_ID'`，维护者看到的是四十行调用链，而真实含义
        # 只是"你的 .env 没填"。和 cli / agent / card_draft 的"给一句人话"保持一致。
        try:
            cache, skipped = sync_from_odps(project, endpoint, prefixes)
            if args.entities:
                # 产品：有专门维表，直接读
                apps = sync_entities_from_odps(project, endpoint)
                apps_path = ENTITIES_DIR / "apps.yaml"
                write_entities(apps, kind="app", column="app_name", path=apps_path)
                print(f"业务字典 app      {len(apps):3} 条 → {apps_path}")

                # 渠道：没有维表，从事实表取去重值
                try:
                    channels = sync_distinct_values(
                        project, endpoint, "dwd_ug_ad_data_di", "channel"
                    )
                    ch_path = ENTITIES_DIR / "channels.yaml"
                    write_entities(channels, kind="channel", column="channel", path=ch_path)
                    print(f"业务字典 channel  {len(channels):3} 条 → {ch_path}")
                except Exception as e:  # noqa: BLE001
                    print(f"警告：渠道字典同步失败（{str(e)[:120]}）", file=sys.stderr)
            if args.etl:
                etl_map = sync_etl_from_dataworks(args.dw_project_id)
                write_etl(etl_map, ETL_DIR, project=project)
                failed = [n for n, c in etl_map.items() if c.startswith("-- 拉取失败")]
                print(f"ETL 脚本 {len(etl_map)} 个 → {ETL_DIR}")
                if failed:
                    print(f"警告：{len(failed)} 个拉取失败：{', '.join(failed)}", file=sys.stderr)
            if args.ddl:
                ddl_map = sync_ddl_from_odps(project, endpoint, list(cache))
                write_ddl(ddl_map, project=project)
                failed = [n for n, d in ddl_map.items() if d.startswith("-- 拉取失败")]
                print(f"建表语句 {len(ddl_map)} 张 → {DDL_DIR}")
                if failed:
                    print(f"警告：{len(failed)} 张拉取失败：{', '.join(failed)}", file=sys.stderr)
        except KeyError as e:
            # 缺哪个键就报哪个：`.env.example` 里所有键的名字都能对上，
            # 照着抄一遍就能跑起来
            missing = str(e).strip("'\"")
            print(
                f"跑不起来：AK 没配（缺 {missing}）。复制 .env.example 为 .env，"
                f"填好 ALIYUN_AK_ID / ALIYUN_AK_SECRET / MC_PROJECT / MC_ENDPOINT 再跑一次",
                file=sys.stderr,
            )
            return 1
        except Exception as e:  # noqa: BLE001 — 网络不通、没权限同理，别甩栈
            print(f"从 MaxCompute 同步失败：{str(e)[:300]}", file=sys.stderr)
            return 1

    # **空缓存不许覆盖已有缓存。**
    #
    # 一次"目录选错了 / 全部解析失败"的同步会把生产缓存清成 `{}`，而护栏的表白名单
    # 就来自它——服务随即对**所有**取数报「表 X 不在知识库中」，排查方向完全错
    # （没人会想到是同步工具干的）。而这次同步的退出码还是 0、stderr 只有一行
    # "跳过 N 个解析失败的文件"。
    #
    # 要真的清空（重建知识库那种）显式给 `--force`。
    if not cache and args.out.exists() and not args.force:
        print(
            f"\n这次一张表都没解析出来，**没有覆盖**已有的 {args.out}。\n"
            f"  先确认 --dir 指对了地方（ETL 脚本目录里没有 create table）。\n"
            f"  确实要清空重建，加 --force 再跑一次。",
            file=sys.stderr,
        )
        return 1

    write_cache(cache, args.out)
    if args.markdown:
        write_text_atomic(
            args.markdown, render_markdown(cache, project=args.project or "")
        )
        print(f"表结构文档 → {args.markdown}")
    total_cols = sum(len(s.columns) for s in cache.values())
    empty_comments = sum(1 for s in cache.values() for c in s.columns if not c.comment)
    print(f"已缓存 {len(cache)} 张表 / {total_cols} 个字段 → {args.out}")
    if skipped:
        print(f"跳过 {len(skipped)} 个解析失败的文件：{', '.join(skipped)}", file=sys.stderr)
    if empty_comments:
        print(
            f"警告：{empty_comments} 个字段没有注释。字段注释直接决定模型写得对不对，"
            f"建议回数仓补齐（见 README「知识库」一节）。",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
