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
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from src.config import KB_DIR, ROOT
from src.models import ColumnSchema, PartitionSchema, TableSchema

logger = logging.getLogger(__name__)

SCHEMA_CACHE = KB_DIR / "tables" / "schema_cache.json"
DDL_DIR = KB_DIR / "tables" / "ddl"
ETL_DIR = KB_DIR / "tables" / "etl"
# DDL 来源目录由 --dir 或环境变量给。不写死路径——这个 harness 要在 Windows 和 Mac
# 上都能跑，写死一个 G: 盘路径在 Mac 上直接跑不起来。
DEFAULT_DDL_DIR = Path(os.environ.get("QIULIWA_DDL_DIR", ""))
ALLOWED_PREFIXES = ("dim_", "dwd_", "dws_")

_CREATE = re.compile(
    r"create\s+(?:external\s+)?table\s+(?:if\s+not\s+exists\s+)?([\w.`]+)\s*\(",
    re.IGNORECASE,
)
_TABLE_COMMENT = re.compile(r"^\s*comment\s*'((?:[^']|'')*)'", re.IGNORECASE | re.MULTILINE)
_PARTITIONED_BY = re.compile(r"partitioned\s+by\s*\(", re.IGNORECASE)
_COLUMN = re.compile(r"^\s*`?(\w+)`?\s+(.*?)\s+comment\s+'(.*)'\s*,?\s*$", re.IGNORECASE)


def _find_matching_paren(text: str, open_idx: int) -> int:
    """返回与 text[open_idx] 的 '(' 配对的 ')' 的下标；找不到返回 -1。"""
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i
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
        line = raw_line.strip().rstrip(",")
        if not line or line.startswith("--"):
            continue
        m = _COLUMN.match(raw_line)
        if m:
            columns.append(
                ColumnSchema(name=m.group(1), type=m.group(2).strip(), comment=_unescape(m.group(3)))
            )
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            columns.append(ColumnSchema(name=parts[0].strip("`"), type=parts[1].strip()))
    return columns


def parse_ddl_file(path: Path) -> TableSchema | None:
    """从一份 Hive 建表 SQL 里解析出表结构。解析不了就返回 None，由调用方报告。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    m = _CREATE.search(text)
    if not m:
        return None
    table_name = m.group(1).strip("`")
    open_idx = text.index("(", m.end() - 1)
    close_idx = _find_matching_paren(text, open_idx)
    if close_idx < 0:
        return None

    columns = _parse_columns(text[open_idx + 1 : close_idx])

    partitions: list[PartitionSchema] = []
    p_match = _PARTITIONED_BY.search(text, close_idx)
    if p_match:
        p_open = text.index("(", p_match.end() - 1)
        p_close = _find_matching_paren(text, p_open)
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
    tail = text[close_idx + 1 :]
    tc = _TABLE_COMMENT.search(tail)
    if tc:
        table_comment = _unescape(tc.group(1))

    return TableSchema(
        name=table_name, comment=table_comment, columns=columns, partitions=partitions
    )


def sync_from_ddl(ddl_dir: Path) -> tuple[dict[str, TableSchema], list[str]]:
    cache: dict[str, TableSchema] = {}
    skipped: list[str] = []
    for path in sorted(ddl_dir.glob("*.sql")):
        if not path.stem.startswith(ALLOWED_PREFIXES):
            continue
        schema = parse_ddl_file(path)
        if schema is None:
            skipped.append(path.name)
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

    latest = max(str(p.name).split("=")[-1].strip("'") for p in table.partitions)
    cols = {c.name.lower() for c in table.table_schema.columns}
    select_cols = [column] + (["platform"] if "platform" in cols else [])
    sql = f"SELECT {', '.join(select_cols)} FROM {dim_table} WHERE {partition_key} = '{latest}'"
    with o.execute_sql(sql).open_reader() as reader:
        rows = reader.to_pandas()

    entries = []
    for _, row in rows.iterrows():
        value = str(row[column]).strip()
        if not value or value.lower() == "nan":
            continue
        entry = {"key": value, "value": value}
        if "platform" in select_cols:
            entry["platform"] = str(row["platform"]).strip()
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
    latest = max(str(p.name).split("=")[-1].strip("'") for p in t.partitions)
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
        parts = [f"  - key: {entry['key']}", f"    value: {entry['value']}"]
        if entry.get("platform"):
            parts.append(f"    platform: {entry['platform']}")
        lines.append("\n".join(parts))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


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
        (out_dir / filename).write_text(header + code + "\n", encoding="utf-8")


def write_cache(cache: dict[str, TableSchema], out_path: Path = SCHEMA_CACHE) -> None:
    """写缓存。**原子写**：先写临时文件再 replace。

    直接 write_text 的话，同步中途被 Ctrl-C / OOM 打断会留下半截 JSON，
    而网页服务是在 **import 期**构造 KnowledgeBase 去读它的——缓存坏了服务直接起不来，
    报错还只是一句 JSON 解析错，看不出是缓存的事。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        name: schema.model_dump() for name, schema in sorted(cache.items())
    }
    # 记一次同步时间和表数：不然没人知道这份字段清单是三个月前还是昨天的（UTC）
    payload["_meta"] = {
        "synced_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tables": len(cache),
    }
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    tmp_path.replace(out_path)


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
        (out_dir / f"{name}.sql").write_text(
            header + format_ddl(ddl) + "\n", encoding="utf-8"
        )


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

    这个函数在 web.py 的 import 期被调用（构造 KnowledgeBase），所以它的异常会
    直接决定"服务能不能起来"——报错文案就是唯一的线索。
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
    parser.add_argument("--markdown", type=Path, default=None, help="同时输出人可读的表结构文档")
    parser.add_argument(
        "--entities",
        action="store_true",
        help="同时从维表 dim_pub_app_df 同步业务字典到 knowledge/entities/apps.yaml",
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
        cache, skipped = sync_from_odps(project, endpoint, prefixes)
        if args.entities:
            # 产品：有专门维表，直接读
            apps = sync_entities_from_odps(project, endpoint)
            apps_path = KB_DIR / "entities" / "apps.yaml"
            write_entities(apps, kind="app", column="app_name", path=apps_path)
            print(f"业务字典 app      {len(apps):3} 条 → {apps_path}")

            # 渠道：没有维表，从事实表取去重值
            try:
                channels = sync_distinct_values(
                    project, endpoint, "dwd_ug_ad_data_di", "channel"
                )
                ch_path = KB_DIR / "entities" / "channels.yaml"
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

    write_cache(cache, args.out)
    if args.markdown:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(
            render_markdown(cache, project=args.project or ""), encoding="utf-8"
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
