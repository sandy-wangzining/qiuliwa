"""[6] 护栏：SQL 提交前的静态检查。

MaxCompute 按扫描量计费，被绕过的代价是真金白银，所以这一层不信任 prompt，
用代码硬拦。检查失败时返回的原因会原样回灌给模型重试——错误信息本身就是修复线索。

九类检查（对应 knowledge/boundaries/README.md 的硬边界），顺序即下文的执行顺序：
  1. 只允许单条语句（防多语句注入）
  2. 只允许 SELECT / WITH，禁止 DDL / DML
  3. 禁止 SELECT *（含 `t.*`、`distinct a.*`）
  4. 必须有分区字面量过滤（成本风险）
  5. 分区区间必须和代码算出来的一致（`pt >= '20200101'` 是两年分区）
  6. 卡片声明的口径过滤不能漏（`status = 'PAID'`、`level = 'account'`）
  7. 禁止查询隐私字段（手机号 / 邮箱）
  8. 引用的表必须都在知识库白名单内（防编表名）
  9. 禁止从 ADS / AL 层取数（取数只走 DWD / DWS）
"""

from __future__ import annotations

import re

from src.models import GuardResult

# 注释：分区检查要在"保留字面量"的版本上做（`_strip_comments` 只用它）
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
# 字符串字面量与注释，一次扫完。合成一条正则才按"最左优先"判定——分两趟替换的话，
# `'a--b'`（字面量里含 --）会被后一趟当成注释砍掉，`-- it's fine` 里的引号又会被
# 前一趟当成字面量开头。做关键字/表名匹配时用它。
_NOISE = re.compile(r"'(?:[^'\\]|\\.)*'|--[^\n]*|/\*.*?\*/", re.DOTALL)

_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|truncate|create|alter|grant|revoke|merge|load|"
    r"unload|msck|analyze|set|use|add|describe|show)\b",
    re.IGNORECASE,
)
# 也要拦带别名/前缀的写法：SELECT t.* / SELECT DISTINCT a.* ——
# 模型在带别名的 SQL 里写 t.* 很常见，只拦裸的 SELECT * 等于没拦
_SELECT_STAR = re.compile(r"\bselect\s+(?:distinct\s+)?[\w.]*\*", re.IGNORECASE)
# 逗号隐式 join（FROM a, b）也要抓——只认 from/join 关键字的话，
# 第二张表既不进白名单也不做 ADS/AL 前缀校验，等于开了个口子。
# 但它不能并进这条正则：`SELECT t1.a, t2.b FROM ...` 里 SELECT 的逗号后面
# 也是 `a.b` 的形状，一刀切会把列引用当成表名（多表指标的 SQL 必然带表别名，
# 一写就踩）。所以逗号单独扫，只在 FROM 子句范围内认——见 _comma_join_tables。
_FROM_JOIN = re.compile(r"\b(?:from|join)\s+([`\w.]+)", re.IGNORECASE)
_FROM_WORD = re.compile(r"from\b", re.IGNORECASE)
# FROM 子句的结束标志。碰到它们就不再认逗号——否则 GROUP BY a, b 会被当成表。
#
# `join` / `on` / `left` / `right` / `full` / `inner` / `cross` **不能算结束**：
# `... JOIN b ON a.x = b.x, c` 里 `c` 也是 FROM 子句里的一张表，把它们当结束标志的话，
# 逗号后面那张表既不过白名单也不查 ADS 前缀——这个口子真能塞进 `ads_` 表。
_CLAUSE_END = re.compile(
    r"\b(where|group|having|order|limit|union|distribute|sort|cluster|window)\b",
    re.IGNORECASE,
)
_COMMA_NAME = re.compile(r"\s*([`\w]+\.[`\w.]+|`?\w+`?)")
_CTE_NAME = re.compile(r"(?:\bwith\b|,)\s*([`\w]+)\s+as\s*\(", re.IGNORECASE)
# ADS / AL 都拦：取数只走公共层（DWD / DWS）。
#
# 理由：ADS 是报表的最终产物，口径为单张报表定制、可能含看不见的过滤；
# AL 更是报表成品的落地表，报表下线表就没了。
#
# **看 ETL ≠ 可以取。** 线上脚本可以用来核对口径（写卡片时参照它的算法），
# 但知识库里不能出现 ADS 表——否则等于把某张报表的口径偷偷继承进自助取数体系，
# 用户拿到一个"看着正常但含义是别人定的"数。
_ADS_PREFIX = re.compile(r"\b(?:ads_|al_|mid_al_)\w*", re.IGNORECASE)
# 分区字面量：等值 pt='20260923'，或左右皆字面量的闭区间
# 只认**绑定在该分区列上**的写法。以前这里的 range 检查是"全文抓 8 位数字"，
# 于是一个业务字段 `ext_id = '20240101'` 也会被当成分区值判成"超出统计区间"，
# 把正确的 SQL 误拦下来——所以值必须从这些 key 绑定的正则里取。
_PARTITION_EQ = r"{key}\s*=\s*'\d{{8}}'"
_PARTITION_RANGE = r"{key}\s*>=\s*'\d{{8}}'\s*(?:and|,)\s*{key}\s*<=\s*'\d{{8}}'"
_PARTITION_BETWEEN = r"{key}\s+between\s+'?(\d{{8}})'?\s+and\s+'?(\d{{8}})'?"
_PARTITION_VALUE = r"{key}\s*(?:=|>=|<=|>|<)\s*'?(\d{{8}})'?"
# 只有一个取值的 IN 和等值完全等价（`pt in ('20260925')` = `pt = '20260925'`），
# 放行；多值的 IN 不认——那可能是一次跨很多分区的扫描，让错误信息引导模型改写。
_PARTITION_IN_ONE = r"{key}\s+in\s*\(\s*'?(\d{{8}})'?\s*\)"


def _partition_key(partition_key: str) -> str:
    """分区列名在 SQL 里可能的样子，给上面几条正则当 `{key}`。

    反引号：模型给标识符加反引号不罕见（它给表名加）。不认的话 `` `pt` = '20260925' ``
    会被当成"写了分区列却没写字面量"拦下来——又是一次"写对了却被拦、白烧一次重试"。

    边界：不卡边界的话，`script = '20260925'` 里也含 `pt = '20260925'`，
    于是一条**没有任何分区条件**的全表扫描会被判成"分区过滤写对了"，成本护栏等于没有。
    """
    return rf"(?<![A-Za-z0-9_])`?{re.escape(partition_key)}`?"


def _strip_comments(sql: str) -> str:
    """只去注释。分区检查要用它——字面量本身就是要检查的内容，不能抠掉。"""
    return _COMMENT.sub(" ", sql)


def _strip_noise(sql: str) -> str:
    """去掉注释与字符串字面量，供安全地做关键字和表名匹配。"""
    return _NOISE.sub(lambda m: "''" if m.group(0)[0] == "'" else " ", sql)


def _mask_literals(sql: str) -> str:
    """把字面量和注释换成**等长**空白。

    `_strip_noise` 把字面量换成 `''`，长度会变，所以它只能回答"有没有"；
    要按匹配位置回原 SQL 上切片（`qualify_tables` 就是这么干的），替换必须等长，
    否则偏移整体错位——改错位置比不改更糟。
    """
    return _NOISE.sub(lambda m: " " * (m.end() - m.start()), sql)


# 敏感字段黑名单。prompt 里已经明令禁止，但那是"管模型的嘴"——
# 这一层是"管真正的执行"：模型漏写、被绕、或者用户硬要，都在这里拦死。
#
# 名单按 sitindw 实际存在的字段取（dws_user_profile_df 里就有 phone_number / email）。
_SENSITIVE_COLUMNS = frozenset(
    {
        "phone", "mobile", "telephone", "cell_phone", "phone_number", "contact_phone",
        "email", "e_mail", "mail", "user_email", "contact_email", "email_address",
    }
)
_SENSITIVE_REF = re.compile(
    r"\b(" + "|".join(sorted(_SENSITIVE_COLUMNS)) + r")\b", re.IGNORECASE
)


def _comma_join_tables(sql: str) -> list[tuple[int, int, str]]:
    """扫出逗号隐式 join 的表，返回 (起, 止, 表名)。

    按括号作用域和子句边界扫，而不是一条正则：`SELECT t1.a, t2.b FROM ...` 里
    SELECT 的逗号后面也跟 `a.b` 形状的东西，但它引用的是列不是表；子查询里的
    `FROM a, b` 又是**另一层** FROM 子句，只看"顶层"会把它整段漏掉。

    所以维护一个"进括号前的状态"栈：遇 `(` 压栈并按"不在 FROM 里"进入（子查询有
    自己的 FROM），遇 `)` 弹回。这样 `FROM (SELECT ... FROM x, y) t, z` 里 x、y、z
    三张表都会被扫到。

    顺带跳过字符串字面量——`WHERE tag = 'a,b'` 里的逗号不是分隔符。
    """
    found: list[tuple[int, int, str]] = []
    in_from = False
    saved: list[bool] = []
    i = 0
    length = len(sql)
    while i < length:
        char = sql[i]
        if char == "'":
            # 整段跳过字面量，处理 '' 转义
            j = i + 1
            while j < length:
                if sql[j] == "'":
                    if j + 1 < length and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            i = j + 1
            continue
        if char == "(":
            saved.append(in_from)
            in_from = False
            i += 1
            continue
        if char == ")":
            in_from = saved.pop() if saved else False
            i += 1
            continue
        if _FROM_WORD.match(sql, i):
            in_from = True
            i += 4
            continue
        if in_from and _CLAUSE_END.match(sql, i):
            in_from = False
        elif in_from and char == ",":
            match = _COMMA_NAME.match(sql, i + 1)
            if match:
                found.append((match.start(1), match.end(1), match.group(1).strip("`")))
                i = match.end()
                continue
        i += 1
    return found


def _table_matches(sql: str) -> list[tuple[int, int, str]]:
    """SQL 里所有表引用及其位置。

    带位置是因为 qualify_tables 要按位置替换——靠字符串替换会把同名的子串
    （列名、字面量）一起改掉。
    """
    matches = [
        (m.start(1), m.end(1), m.group(1).strip("`")) for m in _FROM_JOIN.finditer(sql)
    ]
    matches.extend(_comma_join_tables(sql))
    matches.sort()
    return matches


def extract_tables(sql: str) -> list[str]:
    """抽出 SQL 里真正引用的表名，排除 CTE 名和子查询。"""
    clean = _strip_noise(sql)
    cte_names = {m.group(1).strip("`").lower() for m in _CTE_NAME.finditer(clean)}
    tables: list[str] = []
    for _, _, raw in _table_matches(clean):
        if not raw or raw.lower() in cte_names:
            continue
        if raw not in tables:
            tables.append(raw)
    return tables


def qualify_tables(sql: str, project: str) -> str:
    """把裸表名补成全限定名（`dwd_x` → `sitindw.dwd_x`）。

    模型经常只写表名不写项目前缀。在本项目里跑能通，但**用户拿着这条 SQL 去别处复现就失败**，
    而且和知识库里登记的表名长得不一样，对账时容易看错表。

    匹配位置从 `_mask_literals` 后的文本上取，替换回原 SQL 上做——这一点是必须的：
    直接对原 SQL 匹配的话，`remark = 'from haven'` 会变成 `remark = 'from sitindw.haven'`，
    过滤值被静默改掉、查出来的数直接不同；注释里的表名也会被改。
    掩码替换是等长的，所以位置可以直接用。

    CTE 名不能补——`WITH daily AS (...)` 里的 `daily` 是临时名字，
    补成 `sitindw.daily` 直接语法错。
    """
    if not project:
        return sql
    # CTE 名从不含字面量的版本里取；只借名字不用它的偏移（去字面量会改变长度）
    cte_names = {m.group(1).strip("`").lower() for m in _CTE_NAME.finditer(_strip_noise(sql))}

    pieces: list[str] = []
    cursor = 0
    for start, end, name in _table_matches(_mask_literals(sql)):
        if not name or "." in name or name.lower() in cte_names:
            continue
        pieces.append(sql[cursor:start])
        pieces.append(f"{project}.{sql[start:end]}")
        cursor = end
    if not pieces:
        return sql
    pieces.append(sql[cursor:])
    return "".join(pieces)


# 卡片里跟在口径片段后面的说明：`status = 'PAID'（只有已接通并计费的通话才算）`。
#
# 判据是"这个括号像人话、不像 SQL"：括号里得有空白或中文，且不含引号和逗号。
# 为什么不能一见 `(` 就切：SQL 片段自己也会带括号（`status in ('PAID','REFUNDED')`），
# 切了之后片段退化成 `status in`，核对只剩"有没有这个形状"，集合里写什么都放行——
# 那是"漏写口径却没拦住"，比误拦严重得多。
# 为什么要允许 ASCII 括号的说明：`status = 'PAID'(only paid)` 也是人话，
# 不认的话它会被当成 SQL 片段的一部分，那张卡片就永远核对不过。
_NOTE = re.compile(r"[（(](?=[^)）]*[\s一-鿿])[^)）'\",]*[)）]")


def required_filter_fragments(required_filters: list[str] | None) -> list[str]:
    """把卡片里 `required_filters` 的说明剥掉，只留 SQL 片段。

    卡片写的是 `"level = 'account'（必须锁单层…）"`，真正要核对的是括号前那截。
    """
    fragments: list[str] = []
    for item in required_filters or []:
        fragment = _NOTE.split(str(item), maxsplit=1)[0].strip()
        if fragment:
            fragments.append(fragment)
    return fragments


_NEVER_MATCH = re.compile(r"(?!x)x")

# 口径过滤片段的分词。分三类：字符串字面量 / 标识符 / 数字，剩下的非空白字符
# （`(` `,` `)` `=` 这些）各自成一个 token。
#
# 为什么要分词而不是按空白切：按空白切的话，`('PAID','REFUNDED')` 是**一个** token，
# 于是 `( 'PAID' , 'REFUNDED' )` 这种写法就匹配不上了——同样是"语义一样、
# 只是标点旁边的空格不同"，却照样被拦。
_FRAGMENT_TOKEN = re.compile(r"'[^']*'|[A-Za-z_][A-Za-z0-9_.]*|\d+(?:\.\d+)?|\S")


def _filter_pattern(fragment: str) -> re.Pattern[str]:
    """把卡片里的口径过滤片段编译成一条正则。

    判据是**语义一样就放行**：token 之间的空白随便怎么写——`status = 'PAID'`、
    `status='PAID'`、`status  =  'PAID'`、`status in ( 'A' , 'B' )` 都算写对了。
    以前做的是归一化后的子串比对，**写对了却被判成漏写**，白烧一次重试
    （三次重试里少了三分之一）。

    为什么也不能把空白全删掉再比：`order_status='PAID'` 删掉空白后包含
    `status='PAID'`，一个**不同列**的过滤会被当成已满足——那是"漏写却没拦住"，
    比误判严重得多。所以两头都要求标识符边界。

    边界只排除 `[A-Za-z0-9_]`、不排除 `.`：`t.status = 'PAID'` 这种带表别名
    的写法是在过滤同一列，必须算数。

    token 之间还允许反引号：`` `level` = 'account' `` 和 `level = 'account'`
    是同一列，分区列那边已经认反引号了，这里不认就成了"同一个 SQL 里两套规矩"，
    模型被挡一次就得重写一轮。
    """
    tokens = _FRAGMENT_TOKEN.findall(fragment or "")
    if not tokens:
        return _NEVER_MATCH
    body = r"`?\s*`?".join(re.escape(token) for token in tokens)
    return re.compile(rf"(?<![A-Za-z0-9_]){body}(?![A-Za-z0-9_])", re.IGNORECASE)


def _check_required_filters(sql: str, fragments: list[str]) -> str:
    """卡片声明的固定过滤必须在最终 SQL 里出现。

    这是「跑通了但数不对」的第一道防线：`level = 'account'` 是投放表的命门
    （四个层级各存一份花费，不锁层直接求和会翻几倍），`status = 'PAID'` 是通话收入的命门。
    之前它们只写在 prompt 里——模型漏写，护栏不查、执行成功、图表照出，
    数字被放大数倍而界面上看不出任何异常。

    传进来的必须是**去过注释、保留字面量**的那一版（`check_sql` 里的 `literal_sql`）：
    写在 `--` 注释里不算满足；而换成去字面量的版本的话，`status = 'PAID'` 会被洗成
    `status = ''`，正常写法反而永远匹配不上。
    """
    for fragment in fragments:
        if not _filter_pattern(fragment).search(sql):
            return (
                f"缺少口径要求的过滤条件：{fragment}。"
                f"这个条件是卡片声明的口径，不能省略或改写——缺了它结果不对，但看起来是正常的"
            )
    return ""


def _check_privacy(sql: str) -> str:
    """拦住手机号 / 邮箱这类隐私字段。

    先抠掉字符串字面量再匹配——否则 `where country = 'mail@x.com'` 会被误判。
    反过来，只要字段名出现在 SQL 里就拦，**宁可误伤不可漏**：这类数据一旦查出来
    就进了对话历史和落盘结果，收不回来。
    """
    hit = _SENSITIVE_REF.search(_strip_noise(sql))
    if hit:
        return (
            f"禁止查询用户隐私字段（检测到 {hit.group(1)}）：手机号、邮箱一律不可查询或导出。"
            f"如需按用户维度分析，请改用 uid 等非敏感标识"
        )
    return ""


def _check_partition_range(
    literal_sql: str, partition_key: str, expected: tuple[str, str] | None
) -> str:
    """SQL 里写的分区值必须和代码算出来的一致——两个方向都要查。

    只查"有没有 8 位数字字面量"挡不住 `pt >= '20200101'`——那是两年分区。

    反过来，**写窄**同样要拦：`pt = '20260925'` 落在区间端点内、也不多扫一个分区，
    但"近 7 天"会变成一个数——数字偏小、界面正常，是这套系统最怕的那类错。
    所以端点必须**都出现**，而不是"有交集就行"。

    绑在该分区列上是前提：全文抓 8 位数字会把别的字段上的值（`ext_id = '20240101'`）
    也算进来，把正确的 SQL 误拦。
    """
    if not expected:
        return ""
    literals = _partition_literals(literal_sql, partition_key)
    start, end = expected
    if not literals:
        return ""
    # 先报"写宽"：它同时是成本问题和数字问题，比写窄更该先说
    outside = sorted(v for v in literals if not (start <= v <= end))
    if outside:
        return (
            f"SQL 里的分区值 {outside} 超出了统计区间 {start}~{end}——"
            f"多扫的分区会按扫描量计费，而且数字也不对"
        )
    missing = sorted({start, end} - literals)
    if missing:
        return (
            f"SQL 里的分区值只有 {sorted(literals)}，没有覆盖算出来的统计区间 {start}~{end}"
            f"（缺 {', '.join(missing)}）。区间写窄了不会多花钱，但数字会偏小、"
            f"而且界面上看不出来。请用 {partition_key} >= '{start}' AND {partition_key} <= '{end}'"
        )
    return ""


def _partition_literals(sql: str, partition_key: str) -> set[str]:
    """抽出**绑在该分区列上**的 8 位字面量。

    等值 / 比较 / BETWEEN 三种写法都认；不认的写法（比如 `pt IN (...)`）留给
    `_check_partition` 去报"必须用字面量过滤"，错误信息比这里猜错更有用。
    """
    key = _partition_key(partition_key)
    values = set(re.findall(_PARTITION_VALUE.format(key=key), sql, re.IGNORECASE))
    values.update(re.findall(_PARTITION_IN_ONE.format(key=key), sql, re.IGNORECASE))
    for start, end in re.findall(_PARTITION_BETWEEN.format(key=key), sql, re.IGNORECASE):
        values.update((start, end))
    return values


def _check_partition(clean_sql: str, partition_key: str) -> str:
    key = _partition_key(partition_key)
    eq = re.search(_PARTITION_EQ.format(key=key), clean_sql, re.IGNORECASE)
    if eq:
        return ""
    rng = re.search(_PARTITION_RANGE.format(key=key), clean_sql, re.IGNORECASE)
    if rng:
        return ""
    # BETWEEN 是合法且等价的闭区间写法，模型偶尔会这么写。以前它被当成
    # "没写分区字面量"拦下来，白烧一次重试——认它，不是放宽成本护栏：
    # 左右两端仍然是字面量，分区裁剪照样生效。
    if re.search(_PARTITION_BETWEEN.format(key=key), clean_sql, re.IGNORECASE):
        return ""
    if re.search(_PARTITION_IN_ONE.format(key=key), clean_sql, re.IGNORECASE):
        return ""
    if re.search(rf"\b{re.escape(partition_key)}\b", clean_sql, re.IGNORECASE):
        # 出现了分区列但没写成字面量——多半是被函数包住或用了日期表达式，会导致分区裁剪失效
        return (
            f"分区列 {partition_key} 必须用字面量过滤，例如 {partition_key}='20260923' 或 "
            f"{partition_key}>='20260901' and {partition_key}<='20260923'。"
            f"不要用 date_sub、to_date 等函数包住分区列，那会让分区裁剪失效、全表扫描"
        )
    return f"缺少 {partition_key} 分区字面量过滤（MaxCompute 按扫描量计费，这是成本风险）"


def check_sql(
    sql: str,
    allowed_tables: set[str],
    partition_key: str = "pt",
    required_filters: list[str] | None = None,
    partition_range: tuple[str, str] | None = None,
) -> GuardResult:
    """九类检查（见模块文档的清单）。allowed_tables 用小写裸表名（不含 project.schema 前缀）。

    `required_filters` 是卡片声明的口径过滤（必须真的出现在 SQL 里）；
    `partition_range` 是代码已经算好的分区区间，用来核对 SQL 写的范围没跑偏——
    只检查"有没有 8 位数字"是不够的，写个 20200101 照样扫两年。
    """
    statement = (sql or "").strip()
    if not statement:
        return GuardResult(ok=False, reason="SQL 为空")

    # 去掉结尾分号后不应再有分号，防止多语句注入
    body = statement.rstrip().rstrip(";")
    if ";" in _strip_noise(body):
        return GuardResult(ok=False, reason="只允许提交单条 SQL，检测到多条语句")

    clean = _strip_noise(body)

    if _FORBIDDEN.search(clean):
        hit = _FORBIDDEN.search(clean)
        return GuardResult(
            ok=False, reason=f"只允许 SELECT 查询，检测到非只读语句：{hit.group(0) if hit else ''}"
        )

    if not re.match(r"^\s*(select|with)\b", clean, re.IGNORECASE):
        return GuardResult(ok=False, reason="只允许 SELECT 或 WITH 开头的查询语句")

    if _SELECT_STAR.search(clean):
        return GuardResult(ok=False, reason="禁止 SELECT *，必须显式列出需要的字段")

    # 分区检查要在"只去注释、保留字面量"的版本上做
    literal_sql = _strip_comments(body)
    partition_reason = _check_partition(literal_sql, partition_key)
    if partition_reason:
        return GuardResult(ok=False, reason=partition_reason)

    range_reason = _check_partition_range(literal_sql, partition_key, partition_range)
    if range_reason:
        return GuardResult(ok=False, reason=range_reason)

    filter_reason = _check_required_filters(literal_sql, required_filter_fragments(required_filters))
    if filter_reason:
        return GuardResult(ok=False, reason=filter_reason)

    privacy_reason = _check_privacy(body)
    if privacy_reason:
        return GuardResult(ok=False, reason=privacy_reason)

    tables = extract_tables(clean)
    if not tables:
        return GuardResult(ok=False, reason="没解析出 FROM/JOIN 的表名，请检查 SQL")

    for table in tables:
        if _ADS_PREFIX.match(table.split(".")[-1]):
            return GuardResult(
                ok=False,
                reason=(
                    f"禁止从 ADS / AL 层取数：{table}。这类表是报表的最终产物，口径为单张报表"
                    f"定制、可能含看不见的过滤，且报表下线表就没了。请改用 DWD / DWS 层"
                ),
            )

    unknown = [t for t in tables if t.split(".")[-1].lower() not in allowed_tables]
    if unknown:
        return GuardResult(
            ok=False,
            reason=(
                f"表 {', '.join(unknown)} 不在知识库中。只能使用知识库里登记过的表，"
                f"不要推测表名；如果确实需要这张表，先把它加进知识库"
            ),
        )

    return GuardResult(ok=True)


_LIMIT_PRESENT = re.compile(r"\blimit\b", re.IGNORECASE)
_LIMIT_VALUE = re.compile(r"\blimit\s+(\d+)", re.IGNORECASE)


def ensure_limit(sql: str, limit: int, partition_key: str = "pt") -> str:
    """给查询一个 LIMIT 上限。

    这是兜底，不是性能优化：模型偶尔会忘记写，而结果集大小直接进内存。

    已经有 LIMIT 的也要看一眼数值：模型写 `LIMIT 500000` 的话，行数上限就被它自己
    架空了（`row_limit` 形同虚设，50 万行照样进 pandas）。写超了就改写成本身的 limit。
    """
    body = sql.strip().rstrip().rstrip(";")
    match = _LIMIT_VALUE.search(_mask_literals(body))
    if match is None:
        # 有 LIMIT 但不是数字（`LIMIT ?` 之类），不动它
        return body if _LIMIT_PRESENT.search(_strip_noise(body)) else f"{body}\nLIMIT {limit}"
    if int(match.group(1)) <= limit:
        return body
    return body[: match.start(1)] + str(limit) + body[match.end(1) :]
