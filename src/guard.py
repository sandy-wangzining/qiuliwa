"""[6] 护栏：SQL 提交前的静态检查。

MaxCompute 按扫描量计费，被绕过的代价是真金白银，所以这一层不信任 prompt，
用代码硬拦。检查失败时返回的原因会原样回灌给模型重试——错误信息本身就是修复线索。

## 判据：在场 ≠ 生效（这是这个模块最重要的一条）

护栏里有一半检查回答的是「某个片段**在不在** SQL 里」（存在性检查）。这一类判据
可以被**同一布尔层级的兄弟条件**架空——片段仍在场，但它已经不起作用了：

    pt = '20260925' OR 1 = 1          → 分区字面量在场，分区裁剪却失效 → 全表扫描
    pt='x' AND status='PAID' OR app='sugo'   → 分区与口径都在场，第二个 OR 分支两个都没有
    NOT status = 'PAID'               → 口径片段在场，方向却是反的
    (status = 'PAID' OR status = 'REFUNDED')  → 口径片段在场，口径被污染
    sum(amount) * 100 AS payment_amount       → 别名在场，度量口径是编的

所以**存在性检查之外，还有一组约束性检查**：把义务写成 `WHERE ⇒ obligation`，在 DNF 下
即**每一个顶层析取分支都必须各自蕴含该义务**（∀ 分支，不是"存在某个分支"——只写 ∃ 会被
`(status='PAID' AND a=1) OR (b=2)` 绕过）。

所有单表查询都走严格档（`provenance="model"`），包括代码生成的汇总与归因切片。
`multitable.build_sql` 的多表查询走拼装档：它的过滤分散在各分量子查询中，
对它做 ∀ 会把每张多表卡片误拦（每个分量只满足自己那条过滤）。

## 检查清单

顺序即下文的执行顺序。前六条与最后一族是"结构"类，中间按 obligation 四族分组
（partition / row_filter / group_by / measure）——每条后面的方括号是它属于哪一族：

  1. 只允许单条语句（防多语句注入）                                       [结构]
  2. 只允许单条 SELECT，禁止 DDL / DML / **WITH（CTE）** —— CTE 一律要求     [结构]
     改写成派生表，见 `check_sql` 里那段说明
  3. 投影列表里禁止裸 `*`（含 `t.*`、`distinct a.*`、`all *`、`* EXCEPT (…)`；     [结构]
     `sum(x) AS y, *` 这种"星号在后面"同样算——列式存储下它扫的是全列）
  4. 必须有分区字面量过滤（成本风险）                                      [partition]
  5. 分区区间必须和代码算出来的一致（写宽多花钱，**写窄数字偏小**）           [partition]
  6. **分区义务必须在每个顶层析取分支里各自成立**（`pt='x' OR 1=1`）         [partition]
  7. 卡片声明的口径过滤不能漏（`status = 'PAID'`、`level = 'account'`）      [row_filter]
  8. **口径义务必须在每个顶层析取分支里各自成立**（`NOT status=…`、`(A OR B)`）[row_filter]
  9. 代码算好的时间粒度表达式必须是 `GROUP BY` 的**一等分组项**              [group_by]
 10. 多表分量层的 GROUP BY 键集合必须与本层期望**完全一致**                  [group_by]
     （多一个键粒度变细、少一个键分量错聚合）
 11. 最终 JOIN 的 ON 键集合与方向必须与卡片关联规则一致                       [结构]
     （少一个关联键，同一用户被重复计数）
 12. **度量表达式必须与卡片声明的口径一致**（禁 `*100`/`distinct`/换字段）   [measure]
 13. 禁止查询隐私字段（手机号 / 邮箱）                                     [结构]
 14. 禁止从 ADS / AL 层取数（取数只走 DWD / DWS）                          [结构]
 15. 引用的表必须都在知识库白名单内（防编表名）                             [结构]
 16. 多表时**每张表都要有分区过滤**（JOIN 的第二张表漏了就是全分区扫描）      [partition]
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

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
# 逗号隐式 join（FROM a, b）也要抓——只认 from/join 关键字的话，
# 第二张表既不进白名单也不做 ADS/AL 前缀校验，等于开了个口子。
# 但它不能并进这条正则：`SELECT t1.a, t2.b FROM ...` 里 SELECT 的逗号后面
# 也是 `a.b` 的形状，一刀切会把列引用当成表名（多表指标的 SQL 必然带表别名，
# 一写就踩）。所以逗号单独扫，只在 FROM 子句范围内认——见 _comma_join_tables。
_FROM_JOIN = re.compile(r"\b(?:from|join)\s+([`\w.]+)", re.IGNORECASE)
# 前边界是必须的：`SELECT afrom, b FROM t` 里 `afrom` 的结尾就是 `from`，
# 不带边界的话它会被当成 FROM 子句的开始，后面的列 `b` 被当成表名送进白名单校验
# ——一条正确的 SQL 被判成"表 b 不在知识库中"。
_FROM_WORD = re.compile(r"(?<![A-Za-z0-9_])from\b", re.IGNORECASE)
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
_PARTITION_EQ = r"{key}\s*=\s*'\d{{8}}(?:\d{{2}})?'"
_PARTITION_RANGE = (
    r"{key}\s*>=\s*'\d{{8}}(?:\d{{2}})?'\s*(?:and|,)\s*(?:[`\w]+\.)?{key}\s*<=\s*'\d{{8}}(?:\d{{2}})?'"
)
_PARTITION_BETWEEN = r"{key}\s+between\s+'?(\d{{8}}(?:\d{{2}})?)'?\s+and\s+'?(\d{{8}}(?:\d{{2}})?)'?"
_PARTITION_VALUE = r"{key}\s*(?:=|>=|<=|>|<)\s*'?(\d{{8}}(?:\d{{2}})?)'?"
# 只有一个取值的 IN 和等值完全等价（`pt in ('20260925')` = `pt = '20260925'`），
# 放行；多值的 IN 不认——那可能是一次跨很多分区的扫描，让错误信息引导模型改写。
_PARTITION_IN_ONE = r"{key}\s+in\s*\(\s*'?(\d{{8}}(?:\d{{2}})?)'?\s*\)"


def _partition_key(partition_key: str) -> str:
    """分区列名在 SQL 里可能的样子，给上面几条正则当 `{key}`。

    反引号：模型给标识符加反引号不罕见（它给表名加）。不认的话 `` `pt` = '20260925' ``
    会被当成"写了分区列却没写字面量"拦下来——又是一次"写对了却被拦、白烧一次重试"。

    边界：不卡边界的话，`script = '20260925'` 里也含 `pt = '20260925'`，
    于是一条**没有任何分区条件**的全表扫描会被判成"分区过滤写对了"，成本护栏等于没有。
    """
    return rf"(?<![A-Za-z0-9_])`?{re.escape(partition_key)}`?"


def _skip_literal(sql: str, start: int) -> int:
    """从 `start`（指向开引号）跳到字面量**之后**的下标。处理 `''` 转义。"""
    index = start + 1
    length = len(sql)
    while index < length:
        if sql[index] == "'":
            if index + 1 < length and sql[index + 1] == "'":
                index += 2
                continue
            return index + 1
        index += 1
    return length


#: 子查询前面紧跟着的 `FROM` / `JOIN` / `UNION [ALL|DISTINCT]` —— 说明它在"扫表的位置"
#: （派生表、UNION 的独立一支），而不是 WHERE 里的子查询。前边界要与 `_FROM_WORD` 一致：
#: 不写的话 `f_from(SELECT …)` / `arr_join(SELECT …)` 会被当成 FROM 位而不涂掉。
_FROM_POSITION = re.compile(
    r"(?<![A-Za-z0-9_])(?:from|join|union(?:\s+(?:all|distinct))?)\s*$", re.IGNORECASE
)


def _mask_subqueries(sql: str) -> str:
    """把**子查询**（含 SELECT 的括号段）涂成等长空白，只留最外层查询。

    义务检查问的是"**这条**查询有没有约束住扫描范围"，而子查询里的条件约束的是
    子查询自己。失守的形态是模型写的这一条：

        SELECT sum(amount) AS payment_amount FROM dwd_trade_payment_di
        WHERE uid IN (SELECT uid FROM dwd_trade_payment_di WHERE pt = '20260925')

    主表上**一个 pt 谓词都没有** → 全分区扫描、按扫描量计费；而分区检查在子查询
    文本里搜到了 `pt = '20260925'`，判定"写了分区过滤"。同样地，把 `status = 'PAID'`
    藏进那个子查询也能让口径义务被"认领"——`_where_clauses` 会把子查询的 WHERE
    也当成一个独立的段，而义务判据是 ∃ 段认领。数字随之被放大而界面毫无异常。

    只涂**含 SELECT 的括号**，不涂所有括号：`(pt = '20260925')` 这种"把条件括起来"
    的合法写法必须原样保留——涂掉它反而会误拦一条完全正确的 SQL。
    同样保留这三类**条件真的会生效**的括号：
      - **FROM / JOIN 位的派生表**（`JOIN (SELECT … WHERE pt='x') bb`）：那次扫描真的
        被裁了，涂掉会让分区义务少算一处、把完全合法的写法误拦；
      - **UNION [ALL] 后面那一支**（`… UNION ALL (SELECT …)`）：它是独立的一次扫描，
        涂掉的话整支从检查里消失，"这一支没写分区条件"就永远问不到。
    区分靠**位置**（`_FROM_POSITION`），不是"是不是子查询"。
    `provenance="assembled"`（代码拼的多表 SQL）不调用它：那种 SQL 的过滤本来
    就在各分量子查询里，涂掉会把每一张多表卡片都误拦。

    替换等长（调用方可能要拿它跟原串对偏移，见 `_mask_literals` 的同款说明）。
    """
    out = list(sql)
    stack: list[int] = []
    spans: list[tuple[int, int]] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char == "'":
            index = _skip_literal(sql, index)
            continue
        if char == "(":
            stack.append(index)
        elif char == ")" and stack:
            start = stack.pop()
            # **FROM / JOIN / UNION 位的括号不涂**：那些是"扫表的位置"（派生表、
            # UNION 的独立一支），里面的过滤真的裁了那次扫描。
            # 「子查询里的条件不算数」针对的是写在 WHERE 里的那些
            # （`uid IN (SELECT … WHERE pt='x')`）——它们不减少扫描量。
            # 两者只能靠**位置**区分：只看"是不是子查询"的话，
            # `JOIN (SELECT uid FROM b WHERE pt='x') bb` 这种完全合法的写法会被误拦
            # （分区义务那条计数就少一处），模型白烧一轮重试；
            # 而 `UNION ALL (SELECT … )` 那种写法则会**整支消失**，
            # "这一支没写分区条件"就永远问不到（实测放行过）。
            # 只看紧挨着括号的**一小段**：`sql[:start]` 这种切法每层括号都要扫一遍
            # 前缀，上千层嵌套就变成二次复杂度（实测 900 层要十几秒）。
            if _FROM_POSITION.search(sql[max(0, start - 24) : start]):
                continue
            if _SELECT_WORD.search(_strip_noise(sql[start + 1 : index])):
                spans.append((start, index + 1))
        index += 1
    for start, end in spans:
        out[start:end] = " " * (end - start)
    return "".join(out)


_NOT_WORD = re.compile(r"not\b", re.IGNORECASE)
# 一条条件的结束标志（`NOT <条件>` 涂到哪儿为止）
_CONDITION_END_WORD = re.compile(
    r"\b(?:and|or|group\s+by|order\s+by|having|limit|union|qualify|window)\b", re.IGNORECASE
)
_CONDITION_START_WORDS = frozenset({"and", "or", "where", "having", "on", "when", "case"})


def _starts_condition(text: str, position: int) -> bool:
    """`position` 处是不是"一条条件的起点"（决定这个 NOT 是不是取反整条条件）。"""
    index = position - 1
    while index >= 0 and text[index].isspace():
        index -= 1
    if index < 0:
        return True
    if text[index] == "(":
        return True
    end = index + 1
    while index >= 0 and (text[index].isalnum() or text[index] == "_"):
        index -= 1
    return text[index + 1 : end].lower() in _CONDITION_START_WORDS


def _negation_end(text: str, start: int) -> int:
    """`NOT` 之后那条条件的结束位置。"""
    index = start
    length = len(text)
    while index < length and text[index].isspace():
        index += 1
    if index < length and text[index] == "(":  # NOT (a = 1 OR b = 2)
        depth = 0
        while index < length:
            char = text[index]
            if char == "'":
                index = _skip_literal(text, index)
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    return index + 1
            index += 1
        return length
    depth = 0
    in_between = False
    while index < length:
        char = text[index]
        if char == "'":
            index = _skip_literal(text, index)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return index
            depth -= 1
        elif depth == 0:
            match = _CONDITION_END_WORD.match(text, index)
            if match:
                # `BETWEEN 'a' AND 'b'` 里那个 AND 是语法的一部分，不是条件的结束
                if not (in_between and match.group(0).lower() == "and"):
                    return index
                in_between = False
                index = match.end()
                continue
            if text.startswith("between", index) and (
                index + 7 >= length or not (text[index + 7].isalnum() or text[index + 7] == "_")
            ):
                in_between = True
        index += 1
    return length


def _mask_negated(text: str) -> str:
    """把 `NOT <条件>` 整段涂成等长空白。

    存在性检查认的是"片段在不在"，而 `NOT pt = '20260925'` 里 `pt = '20260925'`
    **在场**、方向却是反的：它要的是"除了这一天之外的所有分区"，一条 SQL 就把
    全历史分区扫一遍、按扫描量计费（fixture 上实测：同一张表 1 个分区 → 13 个分区，
    数字从 4233 变成 62137）。口径侧同理（`NOT status = 'PAID'`），数字被反过来算，
    而 SQL 跑得通、图照画，界面上看不出任何异常。

    只涂"对**整条条件**取反"的 NOT——即 NOT 前面是 AND / OR / WHERE / ON / `(` / 开头。
    `IS NOT NULL`（NOT 前面是 IS）和 `col NOT IN (…)`（前面是列名）**不动**：
    它们不是取反整条条件；而且分区列上的 `<>` / `NOT IN` 早就被 `_PARTITION_SHAPES`
    排除在"合法裁剪"之外，交给 `extra_filters` 去报。

    涂掉之后 `WHERE NOT pt = '20260925'` 连**分区列**都看不见了，于是
    `_check_partition` 会报"缺少分区字面量过滤"——那正是它该报的：这条 SQL 确实
    没有可用的分区裁剪。
    """
    out = list(text)
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "'":
            index = _skip_literal(text, index)
            continue
        if text.startswith("--", index):
            newline = text.find("\n", index)
            index = length if newline < 0 else newline
            continue
        match = _NOT_WORD.match(text, index)
        if match and _starts_condition(text, index):
            end = _negation_end(text, match.end())
            for position in range(index, end):
                out[position] = " "
            index = end
            continue
        index += 1
    return "".join(out)


def _strip_comments(sql: str) -> str:
    """只去注释、**保留字符串字面量**。分区检查要用它——字面量本身就是要检查的内容。

    不能直接用 `_COMMENT` 正则：它不认字面量，于是
    `... WHERE note = 'a--b' AND pt = '20260925'` 里的 `'a--b'` 被当成行注释的起点，
    **后面的分区过滤被一起砍掉**，一条正确的 SQL 被判成"缺少 pt 分区字面量"——
    白烧一次重试，而错误信息指向的是分区，不是那个连字符。

    这与 `_NOISE` 上面那条注释记的是**同一个 hazard**（那里是靠"合成一条正则、按最左优先"
    解决的），但分区检查走的是另一条路径，没享受到那次修复。所以这里改成逐字符扫描：
    进字面量整段照抄、注释整段丢弃、其余原样。

    输出长度与输入**不等**（注释被删），所以只可用于文本级判断，不能拿它取偏移。
    """
    out: list[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char == "'":
            end = _skip_literal(sql, index)
            out.append(sql[index:end])
            index = end
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = length if newline < 0 else newline
            out.append(" ")
            continue
        if sql.startswith("/*", index):
            close = sql.find("*/", index + 2)
            index = length if close < 0 else close + 2
            out.append(" ")
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _strip_noise(sql: str) -> str:
    """去掉注释与字符串字面量，供安全地做关键字和表名匹配。"""
    return _NOISE.sub(lambda m: "''" if m.group(0)[0] == "'" else " ", sql)


def _has_statement_separator(sql: str) -> bool:
    """去噪之后还剩不剩分号——用来判"是不是多条语句"。

    比 `";" in _strip_noise(sql)` 多跳开一样东西：**反引号标识符**。
    `` SELECT `a;b` FROM t `` 里的分号是列名的一部分，不是语句分隔符；用 `_strip_noise`
    判会把这条完全合法的 SQL 拦下来，而错误信息说的是"不要提交多条语句"——
    模型看不出问题在哪，只会把这条改写一遍再撞一次。
    """
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char == "'":
            index = _skip_literal(sql, index)
            continue
        if char == "`":
            close = sql.find("`", index + 1)
            index = length if close < 0 else close + 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = length if newline < 0 else newline
            continue
        if sql.startswith("/*", index):
            close = sql.find("*/", index + 2)
            index = length if close < 0 else close + 2
            continue
        if char == ";":
            return True
        index += 1
    return False


def _mask_literals(sql: str) -> str:
    """把字面量和注释换成**等长**空白。

    `_strip_noise` 把字面量换成 `''`，长度会变，所以它只能回答"有没有"；
    要按匹配位置回原 SQL 上切片（`qualify_tables` 就是这么干的），替换必须等长，
    否则偏移整体错位——改错位置比不改更糟。
    """
    return _NOISE.sub(lambda m: " " * (m.end() - m.start()), sql)


# 对外入口。这两件事（掩码字面量、取 CTE 名）在 `qualify_tables` 里已经各写过一遍，
# 别的模块（例如 fixture 数据源改写表名）需要同样的语义时应该复用，而不是再抄一份——
# 抄出来的那份一定会和这边走散。
mask_literals = _mask_literals


def cte_names(sql: str) -> set[str]:
    """SQL 里定义过的 CTE 名字（小写）。

    用**去噪版本**取名字：注释和字面量里的 `with x as (` 不算定义。
    只看名字、不用偏移，所以这里不需要等长掩码。
    """
    return {m.group(1).strip("`").lower() for m in _CTE_NAME.finditer(_strip_noise(sql))}


def _split_top_level_commas(text: str) -> list[str]:
    """按**括号外层**的逗号切（SELECT 列表、GROUP BY 列表）。字面量里的逗号不算。"""
    parts: list[str] = []
    depth = 0
    start = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "'":
            index = _skip_literal(text, index)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
        index += 1
    parts.append(text[start:])
    return [part for part in parts if part.strip()]


# 显式别名尾巴：`sum(amount) AS payment_amount`。
# 双引号别名也要认：`AS "payment_amount"` 在 Hive / MaxCompute 里是合法写法，
# 不认的话度量核对的 token 序列里会多出 `"` 与 `payment_amount"` 两个 token，
# 一条写法正确的 SQL 被判成"改写了度量口径"——又是一次白烧的重试。
_ALIAS_TAIL = re.compile(r'\s+as\s+(?:`[^`]+`|"[^"]+"|\w+)\s*$', re.IGNORECASE)
# 隐式别名尾巴：`sum(amount) total`。要求尾巴前面那段以 `)` / `'` / 标识符字符结尾，
# 这样 `sum(a) + b` 不会被误剥（`+` 不在那个集合里）。
_IMPLICIT_ALIAS_TAIL = re.compile(r"^(.*[)'\w])\s+[`\w]+$", re.DOTALL)


def _strip_alias(item: str) -> str:
    """剥掉 SELECT 项的列别名，只留表达式。

    别名**不是口径**：`sum(amount) AS call_revenue` 和 `sum(amount) AS total_amount`
    算的是同一个数。核对度量时必须先剥掉它，否则模型换个别名就会被误拦
    （而 prompt 里其实还要求它用指标名当别名，两种写法都合法）。
    """
    text = item.strip()
    explicit = _ALIAS_TAIL.sub("", text).strip()
    if explicit != text:
        return explicit
    implicit = _IMPLICIT_ALIAS_TAIL.match(text)
    if implicit:
        return implicit.group(1).strip()
    return text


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
        from_match = _FROM_WORD.match(sql, i)
        if from_match:
            in_from = True
            # 用 match.end() 而不是写死 `i += 4`：`_FROM_WORD` 现在带了前边界与 `\b`，
            # 长度由正则自己说了算，写死 4 会在改正则时静默错位。
            i = from_match.end()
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


def _assert_span_is_verbatim(sql: str, start: int, end: int, what: str) -> None:
    """要改写的那一段必须是**原样**的（没被掩码涂掉）。

    掩码（`_mask_literals`）是**等长**的，所以"掩码后的这一段"与"原文的同一段"必须逐字
    相同；不相同就说明偏移落进了字符串字面量或注释里——那正是真实踩过的事故形态：
    字面量里的 `'from haven'` 被补成了 `'sitindw.haven'`，过滤值被静默改掉、查出来的数
    直接不同。改写是**改语义**的操作，判错只是误拦，改错没人看得出来，所以这里当场炸。
    """
    if _mask_literals(sql)[start:end] != sql[start:end]:
        raise AssertionError(
            f"{what} 的改写位置落进了字面量/注释：{sql[start:end]!r}（这一段被掩码涂过）"
        )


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
        _assert_span_is_verbatim(sql, start, end, "补表名前缀")
        pieces.append(sql[cursor:start])
        pieces.append(f"{project}.{sql[start:end]}")
        cursor = end
    if not pieces:
        return sql
    pieces.append(sql[cursor:])
    out = "".join(pieces)
    # 再确认一次：补前缀只该改**名字的写法**，不该多出或少掉任何一张表
    before_names = sorted(t.split(".")[-1].lower() for t in extract_tables(sql))
    after_names = sorted(t.split(".")[-1].lower() for t in extract_tables(out))
    if before_names != after_names:
        raise AssertionError(f"补表名前缀改动了表清单：{before_names} → {after_names}")
    return out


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


# 口径过滤片段的分词。分三类：字符串字面量 / 标识符 / 数字，剩下的非空白字符
# （`(` `,` `)` `=` 这些）各自成一个 token。
#
# 为什么要分词而不是按空白切：按空白切的话，`('PAID','REFUNDED')` 是**一个** token，
# 于是 `( 'PAID' , 'REFUNDED' )` 这种写法就匹配不上了——同样是"语义一样、
# 只是标点旁边的空格不同"，却照样被拦。
_FRAGMENT_TOKEN = re.compile(r"'[^']*'|[A-Za-z_][A-Za-z0-9_.]*|\d+(?:\.\d+)?|\S")


def _check_required_filters(
    literal_sql: str, fragments: list[str], *, strip_qualifier: bool
) -> str:
    """卡片声明的固定过滤必须在最终 SQL 里**可被认领**。

    这是「跑通了但数不对」的第一道防线：`level = 'account'` 是投放表的命门
    （四个层级各存一份花费，不锁层直接求和会翻几倍），`status = 'PAID'` 是通话收入的命门。
    之前它们只写在 prompt 里——模型漏写，护栏不查、执行成功、图表照出，
    数字被放大数倍而界面上看不出任何异常。

    传进来的必须是**去过注释、保留字面量**的那一版（`check_sql` 里的 `literal_sql`）：
    写在 `--` 注释里不算满足；而换成去字面量的版本的话，`status = 'PAID'` 会被洗成
    `status = ''`，正常写法反而永远匹配不上。

    **判据是合取项级 token 相等（`_claims`），不是子串搜索。** 子串搜索两头都会出错：

    - **漏放**：`order_status = 'PAID'` 里含 `status = 'PAID'`，一个**不同列**的过滤
      会被当成已满足；
    - **误拦**：`status IN ('PAID')` 与 `status = 'PAID'` 完全等价，子串却匹配不上，
      一律判成"漏写"——白烧一次重试。

    归一化时统一处理空白/反引号/大小写/单值 IN，所以"写法不一样"一律放行，
    而"列名更长""集合取值不同"照样拦。

    **这条只管"出现过没有"，"生效了没有"交给 `_check_filters_in_every_branch`。**
    分工是踩出来的：这条原来用 `_claims`（整段蕴含）做否决，而 `_claims` 只按顶层 AND
    下钻、不进 OR 分支——于是「`WHERE (… AND status='PAID' …) OR (… AND status='PAID' …)`」
    （每个 OR 分支各自带括号、各自完整）被判成"缺少口径过滤"，而同一条 SQL 把分支括号
    去掉就放行：语义完全一样，因为括号位置得到相反结论，这是判据缺陷不是策略取舍。
    现在这条只问"整段里有没有出现过这个原子"（见 `_mentions`，任意层级的 AND/OR 叶子都算），
    真正的"每个顶层析取分支各自认领"由 `_check_filters_in_every_branch` 判——它本来就能
    正确处理带括号的分支，只是以前被这条提前否决、轮不到执行。
    """
    # **只认 WHERE 段**：`HAVING` 是分组之后再过滤，不减少扫描量，也没法表达"只统计满足
    # 该条件的明细行"——被过滤的列不在 GROUP BY 里时 MC 直接报语义错（白烧一次真实提交），
    # 恰好在 GROUP BY 里时结果形状又变成"按该列分组"（和用户问的不是同一件事）。
    clauses = _where_only_clauses(literal_sql)
    for fragment in fragments:
        # **这里只问"出现过没有"**，不是"整体认领了没有"——两层判据的分工见下面那段说明。
        if not any(_mentions(clause, fragment, strip_qualifier=strip_qualifier) for clause in clauses):
            return (
                f"缺少口径要求的过滤条件：{fragment}。"
                f"这个条件是卡片声明的口径，不能省略或改写——缺了它结果不对，但看起来是正常的"
            )
    return ""


_SELECT_WORD = re.compile(r"\bselect\b", re.IGNORECASE)
_GROUP_BY_WORD = re.compile(r"\bgroup\s+by\b", re.IGNORECASE)
_GROUP_BY_END = re.compile(
    r"\b(?:order\s+by|having|limit|union|qualify|window)\b", re.IGNORECASE
)


def _projection(sql: str) -> str:
    """最外层 SELECT 的投影列表（`SELECT` 与顶层 `FROM` 之间）。找不到返回空串。

    取**括号深度为 0 的第一个 `SELECT`**：`WITH x AS (SELECT ...) SELECT a, b FROM t`
    里 CTE 那两个 SELECT 都在括号里，要跳过——否则会把 CTE 的投影当成结果列去核对。
    """
    depth = 0
    index = 0
    length = len(sql)
    start = -1
    while index < length:
        char = sql[index]
        if char == "'":
            index = _skip_literal(sql, index)
            continue
        if char == "(":
            depth += 1
            index += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0:
            if start < 0:
                match = _SELECT_WORD.match(sql, index)
                if match:
                    start = match.end()
                    index = match.end()
                    continue
            elif _FROM_WORD.match(sql, index):
                return sql[start:index]
        index += 1
    return ""


def _group_by_list(sql: str) -> list[str] | None:
    """最外层 `GROUP BY` 的一等分组项。没有 GROUP BY 时返回 None。

    只看**括号深度为 0** 的 `GROUP BY`：子查询里的那个在括号内，不算。
    """
    depth = 0
    index = 0
    length = len(sql)
    found: list[str] | None = None
    while index < length:
        char = sql[index]
        if char == "'":
            index = _skip_literal(sql, index)
            continue
        if char == "(":
            depth += 1
            index += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0:
            match = _GROUP_BY_WORD.match(sql, index)
            if match:
                segment = sql[match.end():]
                end = _GROUP_BY_END.search(segment)
                if end:
                    segment = segment[: end.start()]
                found = _split_top_level_commas(segment)
                index = match.end()
                continue
        index += 1
    return found


def _check_required_expressions(
    sql: str, expressions: list[str], *, partition_key: str = "pt"
) -> str:
    """代码算好的**分组表达式**必须作为 `GROUP BY` 的**一等分组项**出现。

    为什么也要代码核：时间粒度是代码算好了交给模型照抄的（它只作用在分区列上，
    WHERE 里的分区裁剪才不会被破坏）。模型漏写、或者自己换个写法
    （`date_format(pt, 'yyyy-MM')`）的话，分出来的粒度就不是用户要的那个，
    而 SQL 照样跑得通、数字照样"看着正常"——正是这套东西一直在防的那类失败。

    两条判据：

    1. 表达式要是 `GROUP BY` 的一等分组项。只查"在不在 SQL 里"的话
       `GROUP BY substr(pt,1,6), pt` 也能过，而错误文案一直写的是"要在 GROUP BY
       里用同一个表达式"——文案和实现不一致本身就是缺陷。
    2. **裸的分区列不能同时出现**。粒度由**最细的那个键**决定：要求按月分组、
       却还写着 `GROUP BY …, pt`，结果会退回按天一行，而模型照样把它当"月度汇总"
       讲给用户听。要求按天分组时（表达式就是 `pt` 本身）不适用这条。
    """
    partition_tokens = _norm_atom(partition_key)
    for expression in expressions or []:
        wanted = _norm_atom(expression)
        group_by = _group_by_list(sql)
        if group_by is None:
            return (
                f"SQL 里没有 GROUP BY，但时间粒度要求按 `{expression}` 分组。"
                f"时间粒度必须用这个表达式（它只作用在分区列上，WHERE 里的分区裁剪才不会失效）"
            )
        if not any(_norm_atom(_strip_alias(item)) == wanted for item in group_by):
            return (
                f"SQL 里没有按代码算好的时间粒度分组：`GROUP BY` 里找不到 `{expression}`。"
                f"时间粒度必须用这个表达式（它只作用在分区列上，WHERE 里的分区裁剪才不会失效），"
                f"并且它要是 `GROUP BY` 的一等分组项——和别的列一起分组会让粒度退回更细的那一档"
            )
        if wanted != partition_tokens and any(
            _norm_atom(_strip_alias(item)) == partition_tokens for item in group_by
        ):
            return (
                f"`GROUP BY` 里同时出现了裸的分区列 `{partition_key}` 和要求的时间粒度 "
                f"`{expression}`。粒度由**最细的那个键**决定：这样分组的结果是"
                f"每个分区一行，不是你要的那一档——数字看着正常，粒度却是错的。"
                f"请去掉 `{partition_key}`"
            )
    return ""


def _check_group_by_exact(sql: str, expected: list[str]) -> str:
    """分量层的 GROUP BY 键集合必须与本层期望**完全一致**。

    期望键由生成器按卡片关联规则算好（时间粒度表达式 + 分组维度）。
    只查"期望键在场"挡不住多一个键（粒度变细）或少一个键（分量错聚合）：
    产品分组里把 `GROUP BY stat_date, app_name` 改成 `GROUP BY stat_date`
    后，两侧各自把产品加总、同一用户被重复计数，SQL 照样跑通。
    """
    group_by = _group_by_list(sql)
    if group_by is None:
        return f"本层 SQL 里没有 GROUP BY，但要求按「{'、'.join(expected)}」分组。"
    actual = {_norm_atom(_strip_alias(item)) for item in group_by}
    wanted = {_norm_atom(_strip_alias(item)) for item in expected}
    if actual == wanted:
        return ""
    missing = sorted(item for item in expected if _norm_atom(_strip_alias(item)) not in actual)
    extra = sorted(item for item in group_by if _norm_atom(_strip_alias(item)) not in wanted)
    parts: list[str] = []
    if missing:
        parts.append(f"缺分组键 {'、'.join(missing)}")
    if extra:
        parts.append(f"多出分组键 {'、'.join(extra)}")
    return (
        f"GROUP BY 的分组键与本层要求不一致（{'；'.join(parts)}），"
        f"要求是「{'、'.join(expected)}」。多一个键粒度变细、少一个键分量错聚合"
    )


def _check_join_shape(
    sql: str, expected_on: tuple[str, ...], expected_type: str
) -> str:
    """最终 JOIN 的 ON 键集合与方向必须和卡片关联规则一致。

    关联键是口径的一部分：ON 里少一个 user_id，两侧就按更粗的键对齐，
    同一用户被重复计数而界面完全正常（0% 静默变 100%）。用解析出的 JOIN
    结构核对（任意派生表深度）：每个 JOIN 的 ON 键集合 == 期望集合，
    JOIN 方向（left / inner / full）一致。任一侧解析失败都报错，不放行。
    """
    if not expected_on:
        return ""
    try:
        tree = sqlglot.parse_one(sql, read="hive")
    except (ParseError, TokenError) as error:
        return f"拼装 SQL 无法解析，无法核对 JOIN 键：{error}"
    joins = list(tree.find_all(exp.Join))
    if not joins:
        return (
            f"拼装 SQL 里没有 JOIN，但卡片关联规则要求 {expected_type} join 于"
            f"「{'、'.join(expected_on)}」。"
        )
    sides = {
        "left": ("LEFT",),
        "inner": ("", "INNER"),  # sqlglot 对裸 JOIN 给空 side
        "full": ("FULL",),
    }.get(expected_type)
    for join in joins:
        if sides is not None and join.side not in sides:
            return (
                f"JOIN 方向与卡片声明不一致：期望 {expected_type} join，"
                f"SQL 里是 {join.side or 'inner'} join。"
                f"左右表顺序是口径的一部分，换方向数字就变了"
            )
        on = join.args.get("on")
        if on is None:
            return f"JOIN 没有 ON 条件，期望按键「{'、'.join(expected_on)}」对齐。"
        names = {
            condition.expression.name
            for condition in on.find_all(exp.EQ)
            if isinstance(condition.expression, exp.Column)
        }
        if names != set(expected_on):
            missing = sorted(set(expected_on) - names)
            extra = sorted(names - set(expected_on))
            parts: list[str] = []
            if missing:
                parts.append(f"缺关联键 {'、'.join(missing)}")
            if extra:
                parts.append(f"多出关联键 {'、'.join(extra)}")
            return (
                f"JOIN 的 ON 键与卡片关联规则不一致（{'；'.join(parts)}），"
                f"要求是「{'、'.join(expected_on)}」。少一个关联键，同一用户会被重复计数"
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
    # 小时分区（pt=yyyyMMddHH）的 SQL 边界是 10 位；统计区间仍是 8 位日边界。
    # 按日前缀比较，否则 '2026121100' > '20261211' 会被误判成越界。
    if any(len(value) == 10 for value in literals):
        literals = [value[:8] for value in literals]
    # 先报"写宽"：它同时是成本问题和数字问题，比写窄更该先说
    outside = sorted(v for v in literals if not (start <= v <= end))
    if outside:
        return (
            f"SQL 里的分区值 {outside} 超出了统计区间 {start}~{end}——"
            f"多扫的分区会按扫描量计费，而且数字也不对"
        )
    missing = sorted({start, end} - set(literals))
    if missing:
        return (
            f"SQL 里的分区值只有 {sorted(literals)}，没有覆盖算出来的统计区间 {start}~{end}"
            f"（缺 {', '.join(missing)}）。区间写窄了不会多花钱，但数字会偏小、"
            f"而且界面上看不出来。请用 {partition_key} >= '{start}' AND {partition_key} <= '{end}'"
        )
    return ""


def _check_partition_in_every_branch(
    literal_sql: str, partition_key: str, *, strict: bool, allowed_tables: set[str]
) -> str:
    """分区义务必须在**每个 UNION 块、每个顶层析取分支**里各自成立。

    存在性检查（`_check_partition`）只问"分区列上有没有 8 位字面量"，于是
    `pt = '20260925' OR 1 = 1` 过关——分区裁剪失效、全表扫描，而字面量确实在场。
    更隐蔽的是模型最可能写出的那种形状：

        pt = '20260925' AND status = 'PAID' AND app_name = 'haven' OR app_name = 'sugo'

    按优先级它是 `(… AND app_name='haven') OR app_name='sugo'`：第二个分支既没有分区
    也没有口径，**两道核心护栏被同一个 OR 同时废掉**，而这一行 SQL 长得完全正常。

    判据就是这条：`WHERE` 蕴含"有分区裁剪"，等价于**每个顶层析取分支都有分区裁剪**。
    注意是 ∀（每个分支）而不是 ∃（存在某个分支）：只写 ∃ 会被
    `(a=1 AND b=2) OR c` 绕过——第一个分支确实带着条件，第二个什么都没有。

    **UNION 的每一块也要各自成立**：`… WHERE pt='x' UNION ALL SELECT … FROM t`
    的第二个分支压根没有 WHERE，于是连"段"都不存在、∀ 问不到它——而那一支是真扫全分区。
    所以遍历的单位是（UNION 块 × WHERE 段）：块里没有 WHERE 段就直接拦。

    `strict=False`（代码拼装的 SQL）直接放行：多表 SQL 的过滤在**各分量子查询**里，
    对整条语句做 ∀ 会把每一张多表卡片都误拦。
    """
    if not strict:
        return ""
    for label, piece, _, _ in _union_pieces(literal_sql):
        # 不扫真表的块跳过：时间脊柱那种
        # `SELECT 1 AS pt UNION ALL SELECT 2`（它一张表都不读）。
        texts = [piece]
        if not _has_base_table(texts, allowed_tables):
            continue
        # **只认 WHERE 段**：`HAVING` 在分组之后才过滤，它不减少扫描量——
        # 对它要求分区裁剪会误拦一条正确的 SQL（实测：`WHERE pt='x' GROUP BY pt
        # HAVING sum(amount) > 0` 被判成"这一段里没有分区裁剪"）。
        where_only = [
            clause
            for text in texts
            for kind, clause in _filter_clause_segments(text)
            if kind == "WHERE"
        ]
        # **这条只对 UNION 分支提**：分支各自扫各自的表，没有 WHERE 就是真扫全分区；
        # 而派生表 / CTE 正文那种块，过滤可以由外层给（谓词会下推进去）——
        # 实测过的假阳性：`FROM (SELECT uid, amount, pt, status FROM t) x
        # WHERE pt='…' AND status='PAID'` 被判成"子查询块里没有分区裁剪"。
        if not where_only and _is_union_branch(label):
            shown = " ".join(piece.split())[:120]
            return (
                f"{label}里没有分区裁剪（`{shown}`）——"
                f"每一条分支各自扫各自的表，只给其中一支写分区条件，另一支照样全分区扫描，"
                f"而 MaxCompute 按扫描量计费。请给**每条**分支都写上 {partition_key} 的字面量过滤"
            )
        for segment_index, clause in enumerate(where_only, start=1):
            branches = _split_top_level(clause, on=("OR",))
            if all(_has_partition_crop(b, partition_key) for b in branches):
                continue
            shown_all = " ".join(clause.split())[:120]
            # **措辞要分清"被 OR 架空"和"压根没写"**：两者都拦，但让模型去改的地方
            # 完全不同。只有一个分支、或哪个分支都没有分区裁剪时，说"被 OR 架空"
            # 会把模型引去改 OR——而那条 SQL 里可能连 OR 都没有。
            # （实测的形状：分区条件只写在 HAVING 里、只写在投影里、只写在 JOIN 的 ON 里，
            #   三条都被这里拦下，而报错当时都指向 OR 分支。）
            if len(branches) == 1 or not any(
                _has_partition_crop(b, partition_key) for b in branches
            ):
                return (
                    f"{label}的第 {segment_index} 段（WHERE）里没有分区裁剪"
                    f"（`{shown_all}`）——"
                    f"这条路径会扫全分区，而 MaxCompute 按扫描量计费。"
                    f"请在这一段里写上 {partition_key} 的字面量过滤（分区条件写在 WHERE 位的"
                    f"子查询里、HAVING、投影或 JOIN 的 ON 里都不算数，那些位置不减少扫描量；"
                    f"写在 FROM / JOIN 位的派生表里、或 UNION 的某一支里才算数）。"
                )
            branch_index = next(
                i
                for i, b in enumerate(branches, start=1)
                if not _has_partition_crop(b, partition_key)
            )
            shown = " ".join(branches[branch_index - 1].split())[:120]
            return (
                f"分区条件被 OR 架空了：{label}的 WHERE 第 {segment_index} 段的第 {branch_index} 个"
                f"分支里没有分区裁剪（`{shown}`）——走那条路径会扫全分区，"
                f"而 MaxCompute 按扫描量计费。请让**每个** OR 分支各自带上 "
                f"{partition_key} 条件，或者拆成两条查询分别取。"
            )
    return ""


def _check_filters_in_every_branch(
    literal_sql: str,
    fragments: list[str],
    *,
    strict: bool,
    strip_qualifier: bool,
    allowed_tables: set[str],
) -> str:
    """口径义务必须在某个 `WHERE` 段的**每个顶层析取分支**里各自成立。

    存在性检查（`_check_required_filters`）是子串搜索，于是下面四种写法全部过关——
    它们都是"片段在场、语义已变"，数字随之改变而界面完全正常：

        pt = 'x' AND NOT status = 'PAID'                      方向反了（反口径）
        pt = 'x' AND NOT (status = 'PAID')                    同上
        pt = 'x' AND (status = 'PAID' OR status = 'REFUNDED') 口径被污染
        pt = 'x' AND status = 'PAID' OR 1 = 1                 口径被架空

    末两条尤其危险：把退款也算进来、或者在 OR 的一支上挂恒真，都是模型很自然的写法。

    判据是 **∃ 段（∀ 分支）**，不是"每个段都要满足"：口径过滤完全可能只写在子查询里、
    或者只写在外层——`SELECT ... FROM (SELECT ... WHERE pt='x' AND status='PAID') a
    WHERE a.app_name = 'sitin'` 是合法且常见的形状，要求"每一段都带口径"会把它误拦。
    而"∀ 分支"必须保住：只在 OR 的一支上写、另一支不写，就是口径被架空的形状。

    在它之上再加一条：**UNION 的每条分支各自认领**。
    `… WHERE status='PAID' UNION ALL SELECT … WHERE status='REFUNDED'` 里，第一支的
    认领让整句的 ∃ 成立，而第二支把退款也算进来了——数字被污染、界面上看不出来。
    实测过的两种逃逸：第二支换个口径、第二支多 JOIN 一张表（表集合变了，按表分组
    就漏了），所以这里按**分支**逐个问，不看表。

    只对"自己扫真表"的分支提这个要求：从 CTE 读结果的那一支，口径在 CTE 正文里
    已经加过（`WITH c AS (… WHERE status='PAID') SELECT … FROM c UNION ALL …` 是
    合法形状）；时间脊柱那种不扫表的分支更不该要求。

    一条**豁免**：外层对整个 UNION 的结果再过滤一遍时，数字是对的（实测的合法形状：
    CTE 里 union、外层统一 WHERE），所以"分支认领不了"要看**分支之外**有没有人认领
    （见 `_outside_union`）。顶层 UNION 没有外层块，豁免自然不成立——那种形状下
    分支漏口径就是真漏。

    `strip_qualifier` 只在**单表** SQL 上为真：`t.status` 要去掉前缀才认得出是同一列，
    而 `a.status` / `b.status` 在 JOIN 下归一后同形，多表时不能去。
    """
    if not strict or not fragments:
        return ""
    pieces = _union_pieces(literal_sql)
    branch_spans = [(s, e) for label, _, s, e in pieces if _is_union_branch(label)]
    branches: list[tuple[str, list[str]]] = []
    for label, text, _, _ in pieces:
        if _is_union_branch(label) and _has_base_table([text], allowed_tables):
            branches.append((label, [text]))
    for fragment in fragments:
        # 判据一：整句里 ∃ 一个段，该段的每个 OR 分支都认领（OR 稀释用的就是这条）。
        failure = _unclaimed_reason(
            [literal_sql], fragment, "", strip_qualifier=strip_qualifier
        )
        if failure:
            return _diluted(failure)
        # 判据二：每条 UNION 分支各自认领——第一支认领了，第二支不能蒙混过关。
        outside = _outside_union(literal_sql, pieces, branch_spans)
        for label, texts in branches:
            failure = _unclaimed_reason(
                texts, fragment, f"{label}的 ", strip_qualifier=strip_qualifier
            )
            if not failure:
                continue
            # 分支之外（祖先块）认领了就不算漏：那是"对合并结果再过滤一遍"的写法。
            if not _unclaimed_reason(
                [outside], fragment, "", strip_qualifier=strip_qualifier
            ):
                continue
            return _diluted(failure, union_branch=True)
    return ""


def _outside_union(
    sql: str, pieces: list[tuple[str, str, int, int]], branch_spans: list[tuple[int, int]]
) -> str:
    """把"与 UNION 分支无关的括号正文"和分支自身涂掉，剩下的就是能兜住它们的文本。

    用途：分支认领不了口径时，先看**分支之外**有没有人认领（那是"对合并结果再过滤
    一遍"的写法，数字是对的）。但"之外"必须限定在**祖先**上——只留包含这批分支的
    那条括号链（外层 WHERE 就在链上），把旁支整个涂掉。不限定的话，同一句里另一个
    CTE 的条件（比如 `WITH paid AS (… status='PAID'), d AS (… UNION ALL …)` 里的
    `paid`）会替分支背书——那个 CTE 只是被 JOIN 了一下，挡不住退款行，而 sum 已经
    把 REFUNDED 算进去了（实测放行过）。

    顶层 UNION 没有祖先括号，涂完只剩 UNION 关键字——"外层兜住"永远不成立，
    分支必须自己认领（这正是要的）。
    """
    if not branch_spans:
        return sql
    low = min(start for start, _ in branch_spans)
    high = max(end for _, end in branch_spans)
    blank = list(branch_spans)
    for label, _, start, end in pieces:
        # 旁支的括号正文：不包含这批分支的那些整块涂掉
        if label == "子查询块" and not (start <= low and high <= end):
            blank.append((start, end))
    out = list(sql)
    for start, end in blank:
        for index in range(max(0, start), min(end, len(out))):
            out[index] = " "
    return "".join(out)


def _diluted(failure: str, *, union_branch: bool = False) -> str:
    """把"哪一块哪一段没认领"拼成给模型看的口径报错。"""
    fix = ""
    if union_branch:
        fix = (
            "\n每条 UNION 分支各自扫各自的表，请在每一支的 WHERE 里各写一遍"
            "（外层对合并结果再过滤一遍不算）。"
        )
    return (
        f"口径过滤被架空了：{failure}。\n"
        f"这个条件是卡片声明的口径，必须在**每个** OR 分支、**每条** UNION 分支里"
        f"各自成立——写在 OR 的一条分支上、只写在 UNION 的一支上、用 NOT 取反、"
        f"或者被 `(A OR B)` 稀释，都会让数字变掉而看起来完全正常。" + fix
    )


def _unclaimed_reason(
    texts: list[str], fragment: str, label: str, *, strip_qualifier: bool
) -> str:
    """这几段文本里**有没有**一段的每个 OR 分支都认领该口径；有则空串。

    收列表而不是一整段：多段互不相干的查询拼起来，会让前一段最后一个 WHERE 段的
    边界消失（`_claims` 拿到被污染的合取式，本该认领的判成没认领）。

    返回的是"某个段的某个 OR 分支认不出来"的描述，`label` 是给报错加的定位前缀。
    """
    clauses = [clause for text in texts for clause in _where_only_clauses(text)]
    if not clauses:
        return f"{label}里没有任何 WHERE 段能认领 `{fragment}`"
    failure = ""
    for segment_index, clause in enumerate(clauses, start=1):
        branches = _split_top_level(clause, on=("OR",))
        unclaimed = [
            (index, branch)
            for index, branch in enumerate(branches, start=1)
            if not _claims(branch, fragment, strip_qualifier=strip_qualifier)
        ]
        if not unclaimed:
            return ""
        if not failure:
            index, branch = unclaimed[0]
            shown = " ".join(branch.split())[:120]
            failure = (
                f"{label}WHERE 第 {segment_index} 段的第 {index} 个分支里"
                f"没有可认领的 `{fragment}`（`{shown}`）"
            )
    return failure


# 投影项是不是"裸星号"：`*`、`t.*`、`` `t`.* ``，以及 MaxCompute 的 `* EXCEPT (a, b)`。
# 别名要能跟在后面（`* AS x` 虽怪但语法合法），所以不锚定结尾。
_SELECT_ITEM_STAR = re.compile(r"^[\w.`]*\*(\s+except\b.*)?$", re.IGNORECASE | re.DOTALL)
# 投影项开头的 `ALL` / `DISTINCT` 是限定词，不是表达式的一部分——`SELECT ALL *`
# 在 Hive / MaxCompute 里合法，剥掉限定词才看得出它是个裸星号。
_SELECT_ITEM_QUANTIFIER = re.compile(r"^(?:all|distinct)\s+", re.IGNORECASE)
# **任意嵌套层**里的裸星号（`*` 或 `t.*`）。顶层用逐项判据（`_SELECT_ITEM_STAR`），
# 这条补的是 CTE / 子查询里的：
#     WITH x AS (SELECT * FROM t WHERE pt='…') SELECT uid FROM x WHERE pt='…'
# 列式存储下那次扫描同样是全列展开。
# 只认"投影项形态"：星号必须在 `SELECT` 之后、或在逗号之后的**项开头**
# （可选一个 `t.` 限定名）。不这么写的话 `SELECT amount * rate AS x` 这种算术
# 会被误判成星号——那是**误拦一条正确 SQL**，比漏放更伤。
_NESTED_STAR_ITEM = re.compile(
    r"(?:\bselect\s+(?:all\s+|distinct\s+)?|,)\s*(?:[`\w]+\.)*\*(?=\s|,|$|\))",
    re.IGNORECASE,
)


def _check_select_star(clean_sql: str) -> str:
    """投影列表里不许出现裸 `*`（含 `t.*`、`* EXCEPT`）。

    以前只认"SELECT 之后**紧跟**的那个星号"（`_SELECT_STAR`），于是

        SELECT sum(amount) AS payment_amount, * FROM dwd_trade_payment_di WHERE …

    整条放行——而 SQL 语法允许 `*` 出现在投影列表的**任意位置**。列式存储下，
    写不写这个星号决定的是一列还是全列，直接关系 MaxCompute 的扫描量计费。

    判据一**逐项**看投影列表：`count(*)` 是聚合、不是全列展开（它是括号里的一整个
    token，不会被 `_split_top_level_commas` 切开）。

    判据二是整句扫（`_NESTED_STAR_ITEM`），管**任意嵌套层**里星号——CTE 定义、
    派生表、`UNION` 的每一支。以前只有判据一，`WITH x AS (SELECT * …) SELECT …`
    与 `SELECT a FROM (SELECT * …) c` 都放行（不是回归，是一直没管过：那两处的星号
    同样是全列展开，列式存储下扫的列数由它决定）。
    """
    reason = "禁止 SELECT *，必须显式列出需要的字段"
    projection = _projection(clean_sql)
    if projection:
        for item in _split_top_level_commas(projection):
            item = _SELECT_ITEM_QUANTIFIER.sub("", item.strip())
            if _SELECT_ITEM_STAR.match(item):
                return reason
    if _NESTED_STAR_ITEM.search(clean_sql):
        return reason
    return ""


def _check_measure(sql: str, required_measure: str, *, strip_qualifier: bool = False) -> str:
    """SELECT 里的度量表达式必须与卡片声明的口径**同形**。

    这是护栏体系里整块缺失的一层：`required_filters` 管 WHERE、`required_expressions`
    管 GROUP BY，**没有人管 SELECT 的度量**。于是下面这些全部放行——

        sum(amount) * 100      AS payment_amount
        sum(distinct amount)   AS payment_amount
        count(amount)          AS payment_amount
        sum(shipping_fee)      AS payment_amount
        coalesce(sum(amount),0) AS payment_amount

    ——因为别名是 prompt 硬性约束要求写成 `card.metric` 的，而 `_invented_measures`
    只看**列名**。"留着别名、改了写法"这一整类错数，此前无人拦。

    判据：投影列表里存在一个项，**剥掉别名后**的 token 序列与卡片声明**恰好相等**。
    这一条同时放行空白 / 反引号 / 大小写 / 换行 / 别名不同（别名不是口径），
    而拦住加系数、加减、加去 `distinct`、换字段、多套一层函数。

    `strip_qualifier`（单表时为真）：`sum(t.amount)` 与 `sum(amount)` 是同一个度量，
    单表下加表别名完全合法。不剥的话模型一给表起别名就会判成"改写了度量口径"，
    白烧一次重试——而错误信息只说"不要改写度量口径"，它照不出问题在哪，
    最坏连烧三次后回"重试仍未成功"。多表时不能剥：`a.amount` / `b.amount` 归一后同形。
    """
    if not required_measure:
        return ""
    wanted = _norm_atom(_strip_alias(required_measure), strip_qualifier=strip_qualifier)
    if not wanted:
        return ""
    projection = _projection(sql)
    if not projection:
        return (
            "没解析出最外层 SELECT 的投影列表，没法核对度量表达式。"
            "请把查询写成一条平整的 SELECT（不要在 SELECT 里嵌子查询）"
        )
    for item in _split_top_level_commas(projection):
        if _norm_atom(_strip_alias(item), strip_qualifier=strip_qualifier) == wanted:
            return ""
    return (
        f"SELECT 的度量表达式和卡片声明的不一致：卡片要求 `{required_measure}`，"
        f"而这条 SQL 的投影里找不到它。\n"
        f"**不要改写度量口径**——加系数、加/去 `distinct`、外面套 `coalesce`、换一个字段，"
        f"都会让数字变掉，而 SQL 照样跑得通、图照样画得出来，用户分不出来。"
        f"要算别的指标就另说（知识库里没有的，如实说没录入）"
    )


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


_WHERE_CLAUSE = re.compile(r"\b(?:WHERE|HAVING)\b", re.IGNORECASE)
# WHERE 段到哪里为止：再往后就不是过滤条件了（GROUP BY 的表达式不该算成"过滤"）。
# HAVING 也算结束：`WHERE pt='x' HAVING sum(amount)>5` 里 HAVING 是独立的一段，
# 不切开的话 WHERE 段会把 HAVING 条件一起吞进去，报成「附加筛选：pt=… HAVING …」。
_WHERE_END = re.compile(
    r"\b(?:GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|UNION|QUALIFY|WINDOW)\b", re.IGNORECASE
)
# `JOIN ... ON` 段到哪里为止：再往后就是下一个 join 或 WHERE。
# 内连接下 ON 与 WHERE 等价，所以 ON 里多写的过滤同样是"悄悄改窄了口径"的通道。
_ON_WORD = re.compile(r"(?<![A-Za-z0-9_])on\b", re.IGNORECASE)
_ON_END = re.compile(
    r"\b(?:join|on|where|group\s+by|having|order\s+by|limit|union|qualify|window|"
    r"left|right|inner|full|cross)\b",
    re.IGNORECASE,
)
# "带字面量的条件"：`a.app_name = 'sitin'`、`amount > 100`。
# 用来把 ON 段里的**关联键**（`t1.uid = t2.uid`，列对列的比较）排除掉。
_LITERAL_IN_CONDITION = re.compile(r"'[^']*'|\b\d+(?:\.\d+)?\b")


def _where_only_clauses(sql: str) -> list[str]:
    """**只** WHERE 段（不含 HAVING）——口径义务只认这个。

    为什么和 `_where_clauses` 分开：口径义务要的是"过滤明细行"，`HAVING` 是分组之后再
    过滤——它不减少扫描量，也没法表达"只统计满足该条件的行"。被过滤的列不在 GROUP BY 里
    时 MaxCompute 直接报语义错（白烧一次真实提交）；恰好在 GROUP BY 里时结果形状又变成
    "按该列分组"（与用户问的不是同一件事）。而"多写的过滤"那条告警（`extra_filters`）
    仍然要认 HAVING：那里只是提示"你多写了一个条件"，反过来漏掉更糟。
    """
    return [text for kind, text in _filter_clause_segments(sql) if kind == "WHERE"]


def mentions_where_filter(sql: str, fragment: str) -> bool:
    """识别单表历史 SQL 中保存的固定筛选，兼容表别名与单值 IN。"""
    return any(
        _mentions(clause, fragment, strip_qualifier=True)
        for clause in _where_only_clauses(_strip_comments(sql))
    )


def _where_clauses(sql: str) -> list[str]:
    """所有 WHERE / HAVING 段的文本。

    段的作用域要按**每一段**算，不能假设"只有顶层那一个 WHERE"，也不能一路扫到句子末尾：

    - **UNION 是另一个轴**：
      `... WHERE pt = 'x' AND status = 'PAID' UNION ALL SELECT ... WHERE pt = '20200101'`
      的第二段同样要被约束（`_WHERE_END` 已经把 UNION 当成段的结束）；
    - **闭合括号也要当结束**：`(SELECT ... WHERE pt='x' AND status='PAID') a JOIN (...) b`
      里第一段的结尾是那个 `)`，不认它的话段文本会把后面的 `JOIN`、`ON`、
      甚至第二个段的别名全卷进来，于是 `status = 'PAID'` 后面跟着一串垃圾 token，
      认领失败——一条完全正确的 SQL 被判成"口径过滤被架空"。
    """
    return [text for _, text in _filter_clause_segments(sql)]


def _filter_clause_segments(sql: str) -> list[tuple[str, str]]:
    """同上，但带上**关键字**：`[("WHERE"|"HAVING", 段文本)]`。

    分区义务那条只认 `WHERE`：`HAVING` 在分组**之后**才过滤，它不减少扫描量——
    对它要求"有分区裁剪"是**误拦一条正确的 SQL**（实测：`WHERE pt='x' GROUP BY pt
    HAVING sum(amount) > 0` 被判成"这一段里没有分区裁剪"）。
    口径义务**也只认 `WHERE`**（A3，2026-10-03）：`HAVING` 是分组之后再过滤，不减少扫描量，
    也没法表达"只统计满足该条件的明细行"——被过滤列不在 `GROUP BY` 里时 MC 直接报语义错
    （白烧一次真实提交），恰好在里面时结果形状又变成"按该列分组"（与用户问的不是同一件事）。
    所以 `HAVING` 只在"多写的过滤"那条告警（`extra_filters`）里参与——那里漏掉更糟。
    """
    clauses: list[tuple[str, str]] = []
    for match in _WHERE_CLAUSE.finditer(sql):
        depth = 0
        index = match.end()
        length = len(sql)
        while index < length:
            char = sql[index]
            if char == "'":
                index = _skip_literal(sql, index)
                continue
            if char == "(":
                depth += 1
                index += 1
                continue
            if char == ")":
                if depth == 0:
                    break  # 这一段所在的括号闭合了（子查询 / CTE 结束）
                depth -= 1
                index += 1
                continue
            if depth == 0 and _WHERE_END.match(sql, index):
                break
            index += 1
        clauses.append((match.group(0).upper(), sql[match.end():index]))
    return clauses


def has_having_clause(sql: str) -> bool:
    """这条 SQL 里有没有 HAVING 段（任意层级）。

    补 0 的确定性兜底只看 `intent.plan.having` 不够：自然语言路径没有 plan，
    模型可以在 SQL 里自己写 HAVING（「金额大于 5 的退款」）。HAVING 过滤掉的
    行如果又被补成 0，交付的数字就与用户的条件矛盾。
    先做等长掩码：字面量/注释里的 "HAVING" 不是子句。
    """
    return any(
        kind == "HAVING"
        for kind, _text in _filter_clause_segments(_mask_literals(_strip_comments(sql)))
    )


def _on_clauses(sql: str) -> list[str]:
    """所有 `JOIN ... ON ...` 段里的条件文本。"""
    clauses: list[str] = []
    for match in _ON_WORD.finditer(sql):
        segment = sql[match.end():]
        end = _ON_END.search(segment)
        if end:
            segment = segment[: end.start()]
        clauses.append(segment)
    return clauses


def _filter_segments(sql: str) -> list[tuple[str, bool]]:
    """过滤条件的段列表：`[(段文本, 这个段是否只认带字面量的条件)]`。

    `WHERE` / `HAVING` 段全认；`JOIN ... ON` 段**只认带字面量的条件**——
    ON 里 `t1.uid = t2.uid` 这类列对列的关联键不是过滤条件，全认的话每次 join
    都会报一堆假警报；而这一列（"口径被悄悄改窄了"）的全部价值就在于**报了就是真的**，
    假警报会训练用户忽略它，比不报更坏。
    """
    return [(clause, False) for clause in _where_clauses(sql)] + [
        (clause, True) for clause in _on_clauses(sql)
    ]
_COMPARISON = re.compile(
    r"<=|>=|<>|!=|(?<!<)=(?!=)|<|>|\bIN\b|\bLIKE\b|\bIS\b|\bBETWEEN\b", re.IGNORECASE
)
# 条件开头的「列 运算符」，用来判"这是不是分区裁剪"
_LEADING_COMPARE = re.compile(
    r"`?([A-Za-z_][A-Za-z0-9_.]*)`?\s*"
    r"(<=|>=|<>|!=|=|<|>|\bIN\b|\bLIKE\b|\bBETWEEN\b|\bIS\b)",
    re.IGNORECASE,
)
# 分区裁剪的合法形状。`<>` / `!=` / `NOT IN` **不在**里面——
# 它们在分区列上只会**收窄**范围（`pt <> '20260910'` 少查一天），
# 而那种条件 check_sql 拦不住（它只核"该查的在不在"，多出来的字面量收不齐）。
# 所以它们必须被报出来，而不是当成"分区裁剪"跳过。
_PARTITION_SHAPES = {"=", ">=", "<=", ">", "<", "BETWEEN", "IN"}


# 左边界的否定环视**不能少**：`_split_top_level` 是逐字符 `.match()` 扫的，
# 只写右边界的话，标识符里嵌的 `and`/`or` 会被当成连接词从中间切开——
# `device_brand = 'apple'` 会被切成 `device_br` 和 `= 'apple'`，
# 于是护栏报「分区条件被 OR 架空了（`= 'apple'`）」把一条正确的 SQL 拦下，
# 白烧 3 次重试；`extra_filters` 同理会返回一个假的"多写的过滤"。
_BOOL_TOKEN = re.compile(r"(?<![A-Za-z0-9_])(?:AND|OR|BETWEEN)\b", re.IGNORECASE)


def _split_top_level(segment: str, on: tuple[str, ...] = ("AND", "OR")) -> list[str]:
    """按**括号外层**的 AND / OR 切条件。`on` 限定切哪几个（默认两个都切）。

    三处不能切：
    - 括号里的 `AND`（`a IN ('x','y')` 不算），切开每一半都缺语义；
    - `BETWEEN x AND y` 里那个 `AND` 是语法的一部分，切开会得到两个都不含比较符的碎片，
      于是整条过滤被当成"不是过滤条件"静默丢掉；
    - **字符串字面量里的**（`WHERE note = 'a OR b' AND pt = 'x'`）。那是个值不是连接词，
      切开之后前半段没有分区条件，一条完全正确的 SQL 会被判成"分区条件被 OR 架空"——
      假警报，而这一列的全部价值就在"报了就是真的"。

    所以是逐字符扫（要跳过字面量），不是一条正则在整段上 finditer。

    `on` 是给 DNF 展开用的：算析取分支时只切 OR（`on=("OR",)`），算合取项时只切 AND。
    `BETWEEN` 的跟踪只在 AND 参与切分时才有意义。
    """
    split_on = {token.upper() for token in on}
    parts: list[str] = []
    index = 0
    length = len(segment)
    depth = 0
    start = 0
    in_between = False
    while index < length:
        char = segment[index]
        if char == "'":
            index = _skip_literal(segment, index)
            continue
        if char == "(":
            depth += 1
            index += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0:
            match = _BOOL_TOKEN.match(segment, index)
            if match:
                token = match.group(0).upper()
                if token == "BETWEEN":
                    in_between = True
                elif token in split_on and not in_between:
                    parts.append(segment[start:index])
                    start = match.end()
                else:
                    in_between = False
                index = match.end()
                continue
        index += 1
    parts.append(segment[start:])
    return parts


def _unwrap(text: str) -> str:
    """剥掉**包住整条条件**的外层括号。

    `(pt >= 'x' AND pt <= 'y')` 是模型很自然会写的形状（只是把区间括起来），
    不剥的话取到的"首 token"是 `(`，会被当成"多出来的过滤"报出去——
    而那是假警报，比不报更坏：它训练用户忽略这一列，而这一列是发现真问题的唯一入口。
    """
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        wraps_all = True
        for index, char in enumerate(text):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0 and index != len(text) - 1:
                    wraps_all = False
                    break
        if not wraps_all:
            break
        text = text[1:-1].strip()
    return text


#: `UNION` / `UNION ALL` / `UNION DISTINCT` 的分支起点。
_UNION_TOKEN = re.compile(r"(?<![A-Za-z0-9_])union\b", re.IGNORECASE)


def _union_pieces(sql: str) -> list[tuple[str, str, int, int]]:
    """把 SQL 拆成"各自扫表的查询块"：按 `UNION` 切，且**在同一嵌套层内**切。

    两件事都得做：
    - **按 `UNION` 切**：每块各自扫各自的表，义务必须逐块成立。不切的话漏的是最贵的
      形态——`… WHERE pt='x' UNION ALL SELECT … FROM t`（第二支压根没写 WHERE，
      于是连"段"都不存在，两道 ∀ 都问不到它）。
    - **按层切**：`WITH d AS (A UNION ALL B) SELECT … FROM d` 里 A、B 是 d 的两条分支，
      末尾那段 SELECT 属于**外层**。不按层切的话 B 会和外层黏成一块，"这块里没有
      WHERE"那类判据就问不到 B（实测：B 没写分区条件、外层写了，于是照常放行）。

    切出来的块**互相重叠**（外层块仍包含内层块的正文）：外层块的义务本来就该把它扫的
    一切条件都算上，内层块再单独看一遍是为了问"内层自己有没有"。
    只有**含 SELECT 的括号段**算查询块：`WHERE (a = 1 OR b = 2) AND pt = 'x'`
    那种括号必须留在原块里——拆出去会让原块少一个 OR 分支，一条正确的 SQL 会被判成
    "分区条件被架空"。

    不在字符串字面量、反引号标识符里切：`WHERE note = 'a UNION b'` 与 `` `union` ``
    分别是值和一个列名。**调用方要先去注释**（`check_sql` 就是这么调的）——这里不认
    注释，`-- UNION` 会被当成分隔符。

    返回 `[(标签, 文本, 起点, 终点)]`：标签进报错，要能说准是**哪一类位置**
    （`最外层` / `子查询块` / `UNION 第 N 条分支`）——**块数不等于分支数**
    （一条没有 UNION 的 CTE 也会切出好几块），
    把"第 2 块"说成"UNION 第 2 条分支"会让模型去数不存在的分支。两个子查询里各有一段
    UNION 时标签会重名（都是"子查询里的 UNION 第 1 条分支"），定位靠报错里带的原文片段。
    """
    pieces: list[tuple[str, str, int, int]] = []
    starts = [0]  # 各层的"当前这块"起点
    cuts = [0]  # 各层已经切出几条分支（进报错用）
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char == "'":
            index = _skip_literal(sql, index)
            continue
        if char == "`":
            end = sql.find("`", index + 1)
            index = length if end < 0 else end + 1
            continue
        if char == "(":
            starts.append(index + 1)
            cuts.append(0)
        elif char == ")":
            if len(starts) > 1:
                start = starts.pop()
                # 这一层里切过 UNION，说明剩下的这段是**最后一条分支**而不是"一整块"：
                # `(A UNION ALL B)` 的 B 也要按分支对待（"这块没有 WHERE"那类判据
                # 只对分支提要求，标成"子查询块"就漏了）。
                made = cuts.pop()
                body = sql[start:index]
                if _SELECT_WORD.search(_strip_noise(body)):
                    label = (
                        f"子查询里的 UNION 第 {made + 1} 条分支" if made else "子查询块"
                    )
                    pieces.append((label, body, start, index))
        else:
            match = _UNION_TOKEN.match(sql, index)
            if match:
                depth = len(starts) - 1
                cuts[depth] += 1
                label = (
                    f"UNION 第 {cuts[depth]} 条分支"
                    if depth == 0
                    else f"子查询里的 UNION 第 {cuts[depth]} 条分支"
                )
                pieces.append((label, sql[starts[depth] : index], starts[depth], index))
                starts[depth] = match.end()
                index = match.end()
                continue
        index += 1
    tail = sql[starts[0] :]
    if tail.strip():
        # 顶层被 UNION 切过的话，剩下的这段本身就是最后一条分支（`starts[0]` 已经推到
        # UNION 之后）；没切过才是"整条语句"。
        if starts[0] != 0:
            cuts[0] += 1
            pieces.append((f"UNION 第 {cuts[0]} 条分支", tail, starts[0], len(sql)))
        else:
            pieces.append(("最外层", tail, starts[0], len(sql)))
    return pieces


def _is_union_branch(label: str) -> bool:
    """这块是 UNION 切出来的**分支**，还是 `最外层` / `子查询块` 那种容器。

    两者的义务范围不一样：UNION 的分支各自扫各自的表、各自出各自的行，
    义务必须逐支成立；而派生表 / CTE 正文那种块，它的过滤可以由外层提供
    （`FROM (SELECT uid, amount FROM t) x WHERE pt='…'` 是合法且常见的写法，
    谓词会下推进去），拿"你自己得带 WHERE"去要求它是误拦。
    """
    return label.startswith(("UNION", "子查询里的 UNION"))


def _has_base_table(texts: list[str], allowed_tables: set[str]) -> bool:
    """这几段文本里有没有**白名单里的真表**——没有就说明这一块不扫东西（时间脊柱那种）。

    只认 `FROM / JOIN <名字>`：比 `extract_tables` 省掉一次逗号 join 的字符级扫描，
    而这里只要"找到一个就够"。
    """
    return any(_table_names_fast(text) & allowed_tables for text in texts)


def _table_names_fast(text: str) -> set[str]:
    """只认 `FROM / JOIN <名字>` 的表名（小写裸名），不扫逗号 join。

    `_table_matches` 里还带着一次逗号 join 的字符级扫描，而这里会被逐块调用
    （畸形输入下上千块），那份开销会变成二次的（实测 900 层嵌套十几秒）。
    """
    return {
        match.group(1).strip("`").split(".")[-1].lower()
        for match in _FROM_JOIN.finditer(_strip_noise(text))
    }


def _norm_atom(text: str, *, strip_qualifier: bool = False) -> tuple[str, ...]:
    """把一条条件归一化成 token 序列，供**整体相等**比较。

    归一化四件事，每一件都对应作者踩过的一次"写对了却被拦"：

    1. **反引号先整段去掉**：`` `t`.`status` `` 和 `t.status` 是同一个引用。不去的话
       反引号会被 `\\S` 当成独立 token，`t` `.` `status` 三个 token 拼不回带点的那种写法，
       两种写法就永远对不上。
    2. **标识符小写**：`STATUS = 'PAID'` 和 `status = 'PAID'` 是同一个条件。
       字符串字面量原样保留——大小写在值上有意义。
    3. **单值 `IN` 归一成等值**：`status IN ('PAID')` ≡ `status = 'PAID'`。
       多值 `IN` 不动，那是另一个集合，语义不同。分区侧早就认这个等价
       （`_PARTITION_IN_ONE`），这里不认就成了"同一个 SQL 里两套规矩"。
    4. **可选去表限定前缀**（`strip_qualifier=True`，`t.status` → `status`）。
       **只在单表 SQL 上可以这么做**：`a.status` / `b.status` 归一后同形，
       JOIN 下会认错表，所以调用方必须先确认"这条 SQL 只有一张表"。别默认打开。

    多表查询必须保留限定前缀，避免把不同来源的同名列认作同一个条件。
    """
    tokens: list[str] = []
    for token in _FRAGMENT_TOKEN.findall((text or "").replace("`", "")):
        if token == "`":  # 上一行的 replace 之后不该再有；留着不碍事
            continue
        if token.startswith("'"):
            tokens.append(token)
            continue
        token = token.lower()
        if strip_qualifier and "." in token and re.match(r"[a-z_]", token):
            token = token.split(".")[-1]
        tokens.append(token)
    return _collapse_single_in(tuple(tokens))


def _collapse_single_in(tokens: tuple[str, ...]) -> tuple[str, ...]:
    """`col in ( 'v' )` → `col = 'v'`；多值集合按取值排序（顺序不影响语义）。"""
    if (
        len(tokens) == 5
        and tokens[1] == "in"
        and tokens[2] == "("
        and tokens[3].startswith("'")
        and tokens[4] == ")"
    ):
        return (tokens[0], "=", tokens[3])
    # 多值 `IN`：模型换个取值顺序（`('B','A')` vs `('A','B')`）语义完全一样。不归一的话
    # 正确的 SQL 会被判成"缺少口径过滤"，白烧一轮重试——`order_type IN (...)` 这种
    # 三值白名单最容易撞上。只排字符串字面量；混进别的 token 就不动。
    if len(tokens) >= 7 and tokens[1] == "in" and tokens[2] == "(" and tokens[-1] == ")":
        inner = tokens[3:-1]
        values, separators = inner[0::2], inner[1::2]
        if (
            len(values) == len(separators) + 1
            and all(value.startswith("'") for value in values)
            and all(separator == "," for separator in separators)
        ):
            ordered = sorted(values)
            rebuilt: list[str] = [ordered[0]]
            for value in ordered[1:]:
                rebuilt.extend([",", value])
            return (tokens[0], "in", "(", *rebuilt, ")")
    return tokens


def _is_partition_crop(condition: str, key: str) -> bool:
    """这条条件是不是"分区裁剪"（合法的 `pt = / >= / <= / BETWEEN / IN`）。"""
    match = _LEADING_COMPARE.match(condition)
    if not match:
        return False
    column = match.group(1).lower().split(".")[-1]
    return column == key and match.group(2).upper() in _PARTITION_SHAPES


def _has_partition_crop(text: str, partition_key: str) -> bool:
    """这段文本里有没有"绑在该分区列上的裁剪"（四种写法，与 `_check_partition` 同一套正则）。

    与 `_is_partition_crop` 的分工：那个判**一条条件**是不是裁剪（给 `extra_filters`
    做认领用），这个判**一段文本**里有没有裁剪（给义务检查用）。后者必须"能往下看"：
    `WHERE x = 1 AND y IN (SELECT ... WHERE pt = '20260925')` 里分区条件在子查询里，
    对这条 SQL 而言它确实在约束扫描范围，不该被误拦。
    """
    key = _partition_key(partition_key)
    for pattern in (_PARTITION_EQ, _PARTITION_RANGE, _PARTITION_BETWEEN, _PARTITION_IN_ONE):
        if re.search(pattern.format(key=key), text, re.IGNORECASE):
            return True
    return False


def _contains_atom(condition: str, wanted: tuple[str, ...], *, strip_qualifier: bool) -> bool:
    """这段条件里有没有一个**合取叶子**与 `wanted` 完全同形（token 序列相等）。

    为什么要**下钻括号里的 AND**：`(status = 'PAID' AND app_name = 'haven')` 是模型
    很自然的写法——它是一个"括起来的合取组"，两个条件语义上都在 AND 层，必须能被认领。

    为什么**不下钻 OR**：`(status = 'PAID' OR status = 'REFUNDED')` 里两个取值是**二选一**，
    认下它就等于承认口径被污染了——那是"漏放却没拦住"，比误拦严重得多。
    只按顶层 AND 下钻，恰好把这两件事分开。
    """
    inner = _unwrap(condition)
    if not inner:
        return False
    if _norm_atom(inner, strip_qualifier=strip_qualifier) == wanted:
        return True
    conjuncts = _split_top_level(inner, on=("AND",))
    if len(conjuncts) > 1:
        return any(
            _contains_atom(part, wanted, strip_qualifier=strip_qualifier) for part in conjuncts
        )
    return False


def _atom_leaves(condition: str) -> list[str]:
    """把一条条件拆到**原子级**：任意层级的 AND / OR 都下钻，返回最细的那些条件。"""
    inner = _unwrap(condition)
    if not inner:
        return []
    parts = _split_top_level(inner, on=("AND", "OR"))
    if len(parts) > 1:
        leaves: list[str] = []
        for part in parts:
            leaves.extend(_atom_leaves(part))
        return leaves
    return [inner]


def _mentions(condition: str, fragment: str, *, strip_qualifier: bool) -> bool:
    """这段条件里**出现过**这个口径吗——任意层级的 AND / OR 叶子都算。

    与 `_claims` 的分工：`_claims` 问"这一段**整体蕴含**该条件吗"（逐分支判定用）；
    这里只问"有没有出现过"，**故意宽松**：口径写在 OR 的一支里、被 `(A OR B)` 稀释、
    方向被 NOT 反了——那些都不是"缺少"，该由 `_check_filters_in_every_branch` 给出
    更准的报错（"被架空了"而不是"缺少"）。反过来，只要这里说"没有"，就是真的没写。
    """
    wanted = _norm_atom(fragment, strip_qualifier=strip_qualifier)
    leaves = [
        _norm_atom(leaf, strip_qualifier=strip_qualifier) for leaf in _atom_leaves(condition)
    ]
    if wanted in leaves:
        return True
    # 口径本身是合取（`a = 1 AND b = 2`）时，要求每一项都出现过
    parts = _split_top_level(_unwrap(fragment), on=("AND",))
    if len(parts) > 1:
        return all(
            _norm_atom(part, strip_qualifier=strip_qualifier) in leaves for part in parts
        )
    return False


def _claims(condition: str, fragment: str, *, strip_qualifier: bool) -> bool:
    """`condition` 里能不能**认领** `fragment`（卡片声明的口径过滤）。

    两级判据，与 `_unclaimed` 的两级同构：
      1. **整条相等**：某个合取叶子的 token 序列等于 fragment 的
         （`(a = 1 AND b = 2)` 这种"整组被括起来"的写法要能认）；
      2. 整条不等时，把 **fragment 自己**按顶层 AND 拆开，要求它的每个合取项都能被认领
         （SQL 把 `a = 1 AND b = 2` 摊平写成两层 AND 时要能认）。
    """
    if _contains_atom(
        condition,
        _norm_atom(fragment, strip_qualifier=strip_qualifier),
        strip_qualifier=strip_qualifier,
    ):
        return True
    parts = _split_top_level(_unwrap(fragment), on=("AND",))
    if len(parts) > 1:
        return all(
            _contains_atom(
                condition,
                _norm_atom(part, strip_qualifier=strip_qualifier),
                strip_qualifier=strip_qualifier,
            )
            for part in parts
        )
    return False


def _unclaimed(condition: str, known_tokens: set[tuple[str, ...]], key: str,
               depth: int = 0, *, strip_qualifier: bool = False) -> list[str]:
    """把一条条件拆到原子级，返回**没被认领**的那些。整条/整组都被认领 → 返回空。

    两层的判据是分开的，缺一不可：

    - **先整条比**：卡片声明了复合过滤 `a = 1 and b = 2`、SQL 写成 `(a = 1 AND b = 2)`
      时，整条是同一个条件，要认下来；
    - **整条不匹配再拆开逐条比**：`(status = 'PAID' AND app_name = 'sitin')` 整条不等于
      卡片声明的 `status = 'PAID'`，那就得拆开——拆开后口径过滤被认领、
      `app_name = 'sitin'` 被报出来。

    只做前者会把后者整组放行（用户以为在看全平台，实际是 sitin）；
    只做后者会把前者的合法写法误报成"多出来的过滤"（假警报同样有害——
    它训练用户忽略这一列，而这一列是发现真问题的唯一入口）。
    """
    inner = _unwrap(condition)
    if not inner:
        return []
    tokens = _norm_atom(inner, strip_qualifier=strip_qualifier)
    if tokens in known_tokens:
        return []
    if _is_partition_crop(inner.replace("`", ""), key):
        return []
    if depth < 4:
        parts = _split_top_level(inner)
        if len(parts) > 1:
            found: list[str] = []
            for part in parts:
                found.extend(_unclaimed(
                    part, known_tokens, key, depth + 1, strip_qualifier=strip_qualifier,
                ))
            return found
        if inner != condition:
            return _unclaimed(inner, known_tokens, key, depth + 1, strip_qualifier=strip_qualifier)
    if not _COMPARISON.search(inner):
        return []
    return [" ".join(inner.split())]


def extra_filters(
    sql: str,
    *,
    partition_key: str = "pt",
    required_filters: list[str] | None = None,
    entity_filters: list[str] | None = None,
    extra_allowed: list[str] | None = None,
    strip_qualifier: bool = False,
) -> list[str]:
    """SQL 里出现了、但**没被任何东西认领**的过滤条件。

    这是个真实存在的静默错数通道：模型在 WHERE 里多写一句 `AND app_name = 'sitin'`，
    十二类护栏一条都不会拦（它们只核"卡片声明的过滤有没有漏"，不核"有没有多"），
    而用户以为在看全平台、实际看的是 sitin——**取数系统最危险的失败不是报错，
    是跑通了但数不对**。

    认领者有四类：分区裁剪（`pt` 上的合法区间写法）、卡片声明的口径过滤、用户指定的
    实体过滤、代码算好交给模型照抄的分组表达式。剩下的原样返回（人话片段）。

    保留字面量、忽略注释；仅在单表查询中允许 strip_qualifier，忽略字段的表限定符。
    """
    known = [
        *(required_filter_fragments(required_filters) or []),
        *(entity_filters or []),
        *(extra_allowed or []),
    ]
    known_tokens = {
        _norm_atom(fragment, strip_qualifier=strip_qualifier) for fragment in known if fragment
    }
    key = partition_key.strip().strip("`").lower()
    found: list[str] = []
    for segment, literal_only in _filter_segments(_strip_comments(sql)):
        for part in _split_top_level(segment):
            condition = part.strip()
            # ON 段里不带字面量的比较是关联键（`t1.uid = t2.uid`），不是过滤条件
            if literal_only and not _LITERAL_IN_CONDITION.search(condition):
                continue
            found.extend(_unclaimed(condition, known_tokens, key, strip_qualifier=strip_qualifier))
    return found


def literal_comparisons(sql: str) -> dict[str, list[str]]:
    """SQL 谓词里 `列 = '值'` / `列 <> '值'` / `列 IN ('值', …)` 的字符串字面量。

    只给业务字典/枚举值校验用：列名去表限定符并转小写，字符串字面量保留原值。
    解析失败返回空 dict——语法错误由其它护栏负责，不在这里重复报。
    """
    try:
        tree = sqlglot.parse_one(_strip_comments(sql), read="hive")
    except (ParseError, TokenError):
        return {}
    found: dict[str, list[str]] = {}

    def collect(node, values) -> None:
        if not isinstance(node, exp.Column):
            return
        strings = [
            value.this for value in values
            if isinstance(value, exp.Literal) and value.is_string
        ]
        if not strings:
            return
        found.setdefault(node.name.lower(), []).extend(strings)

    for node in tree.find_all(exp.EQ, exp.NEQ):
        collect(node.this, [node.expression])
    for node in tree.find_all(exp.In):
        collect(node.this, list(node.expressions))
    return found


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


def _count_table_scans(sql: str, allowed_tables: set[str]) -> int:
    """数"扫了几次真表"：每个 `FROM / JOIN <真表>` 算一次，**同表扫两次算两次**。

    不能用 `extract_tables` 的**去重**结果当分母：`FROM T a JOIN (SELECT … FROM T
    WHERE pt='x') c JOIN S b` 里 T 出现两次、去重后只剩 2 张表，而实际有 **3 次扫描**
    ——"T 在派生表里带了分区条件"于是替 "S b 没带"顶了名额，第三张表照样全分区扫描
    （实测放行过）。

    传进来的 SQL 必须是**没掩码过的**：掩码会把 WHERE 子查询整个涂成空白，那里面有
    几次扫描就数不出来了——而分母偏小会让整条检查被跳过（`scans <= 1`），子查询里
    那张全分区扫描的表就没人管了（实测放行过）。
    """
    count = 0
    for _, _, raw in _table_matches(_strip_noise(sql)):
        name = raw.split(".")[-1].strip("`").lower()
        if name and name in allowed_tables:
            count += 1
    return count


def _check_partition_binding(
    literal_sql: str, partition_key: str, tables: list[str], scans: int
) -> str:
    """多表时，**每次扫表都要有分区过滤**。

    为什么需要：`WHERE a.pt = '20260925' AND a.status = 'PAID'` 就把 JOIN 的第二张表放过去了——
    那张表会被全分区扫描，按扫描量计费，而这正是这条护栏存在的理由。单表时不需要它
    （一条过滤就够），所以只查多表。

    判据仍是计数启发式：按**查询块 + 限定名**归并过滤，等值、单值 IN 或一对上下界
    才算覆盖一次扫描。重复写同一列不能凑数；不同分量子查询的裸 `pt`、UNION 两支
    复用的同一别名分别计数，再要求覆盖数 ≥ 扫描次数。

    分母用扫描次数而不是去重表数，是因为**条数能凑**：派生表里的分区条件会被算进来，
    拿它去顶另一张表的名额就漏了（实测：`FROM T a JOIN (SELECT … FROM T WHERE pt='x') c
    JOIN S b` 会被判成"都覆盖了"，而 `S b` 一个分区条件都没有）。

    启发式的边界说清楚：一条不带限定名的 `pt = '...'` 同时约束两张表（join on pt）时
    会被判成"只覆盖一张"，需要模型写明 `a.pt = ... AND b.pt = ...`。这个方向是故意的——
    误拦一次只是白烧一次重试，漏放是真的扫全表。
    """
    if scans <= 1:
        return ""
    # 分区列要用 `_partition_key` 带上**标识符前边界**：不带的话 `a.receipt = '20260925'`
    # 里的 `pt` 会被计成一处分区过滤，于是"第二张表根本没写分区条件"被判成写好了——
    # 而那条路径是全分区扫描，按扫描量计费。作者已经为"是否存在分区字面量"那条
    # 加过这个边界（`_partition_key` 就是为它写的），这条漏了。
    pattern = re.compile(
        rf"(?:(?P<qual>[`\w]+)\.)?{_partition_key(partition_key)}\s*"
        rf"(?:(?:=|>=|<=|>|<)\s*'?\d{{8}}(?:\d{{2}})?'?|"
        rf"between\s+'?\d{{8}}(?:\d{{2}})?'?\s+and\s+'?\d{{8}}(?:\d{{2}})?'?|in\s*\(\s*'?\d{{8}}(?:\d{{2}})?'?\s*\))",
        re.IGNORECASE,
    )
    # 同一查询块里，同一分区列重复写、或上下界各写一次，都只能覆盖一次扫描。
    # 查询块也要入键：两个分量子查询都写 `pt=...`，以及 UNION 两支复用别名，仍各算一次。
    scopes = [(start, end) for _, _, start, end in _union_pieces(literal_sql)]
    masked = _mask_literals(literal_sql)
    bindings: dict[tuple[tuple[int, int], str], list[str]] = {}
    for match in pattern.finditer(literal_sql):
        if masked[match.start()].isspace():
            continue
        scope = min(
            (span for span in scopes if span[0] <= match.start() and match.end() <= span[1]),
            key=lambda span: span[1] - span[0],
            default=(0, len(literal_sql)),
        )
        qualifier = match.group("qual") or ""
        predicate = match.group(0)[len(qualifier) + 1:] if qualifier else match.group(0)
        binding = (scope, qualifier.strip("`").lower())
        bindings.setdefault(binding, []).append(predicate)
    covered = sum(
        _has_partition_crop(" AND ".join(predicates), partition_key) for predicates in bindings.values()
    )
    if covered >= scans:
        return ""
    return (
        f"扫了 {scans} 次表（{'、'.join(tables)}），但只有 {covered} 处分区过滤。"
        f"每张表都要有自己的分区条件（同一张表被扫两次就写两处），"
        f"否则那张表会被全分区扫描（按扫描量计费）。"
        f"请写成 {partition_key} 带表别名的形式，例如 a.{partition_key} = '20260925' "
        f"AND b.{partition_key} = '20260925'"
    )


# ---- obligation（义务）名 ----
# 守卫结果里带回"哪些义务被断言且通过"。下游（`_invented_measures`）靠它决定兜底网
# 要不要收紧——用字符串常量而不是布尔，以后加一类义务，下游不用跟着加参数。
OB_PARTITION = "partition"
OB_ROW_FILTER = "row_filter"
OB_GROUP_BY = "group_by"
OB_MEASURE = "measure"


def check_sql(
    sql: str,
    allowed_tables: set[str],
    partition_key: str = "pt",
    required_filters: list[str] | None = None,
    partition_range: tuple[str, str] | None = None,
    required_expressions: list[str] | None = None,
    required_measure: str = "",
    provenance: str = "model",
    required_group_by: list[str] | None = None,
    required_join_on: tuple[str, ...] | None = None,
    required_join_type: str | None = None,
) -> GuardResult:
    """十六类检查（见模块文档的清单）。allowed_tables 用小写裸表名（不含 project.schema 前缀）。

    四个 obligation 参数说的是"这条 SQL 必须满足什么"：
      `partition_range`      —— 分区区间必须和代码算出来的一致（写宽多花钱、写窄数字偏小）
      `required_filters`     —— 卡片声明的口径过滤
      `required_expressions` —— 代码算好的时间粒度表达式（必须是 GROUP BY 的一等分组项）
      `required_measure`     —— 卡片的度量表达式（`sum(amount) AS payment_amount` 那一截）

    `required_group_by` / `required_join_on` / `required_join_type` 是多表拼装的
    结构义务：分量层的完整分组键集合、最终 JOIN 的 ON 键集合与方向。缺省时
    不检查（单表模型 SQL 没有这些结构）。

    `provenance` 决定**严格档**开不开：
      `"model"`     —— 单表取数，包括代码拼装。分区与口径两个义务要**在每个顶层析取
                       分支里各自成立**，否则一个 `OR` 就能把它们一起架空。
      `"assembled"` —— 多表 SQL 由代码拼。谓词只有"代码算的分区 + 卡片声明的
                       口径 + 用户指定的实体"三个来源，没有绕过的可能；而多表 SQL 的过滤在
                       **各分量子查询**里，对它做 ∀ 会把每一张多表卡片都误拦。走宽松档。
    """
    statement = (sql or "").strip()
    if not statement:
        return GuardResult(ok=False, reason="SQL 为空")

    # 去掉结尾分号后不应再有分号，防止多语句注入
    body = statement.rstrip().rstrip(";")
    if _has_statement_separator(body):
        return GuardResult(ok=False, reason="只允许提交单条 SQL，检测到多条语句")

    clean = _strip_noise(body)

    if _FORBIDDEN.search(clean):
        hit = _FORBIDDEN.search(clean)
        return GuardResult(
            ok=False, reason=f"只允许 SELECT 查询，检测到非只读语句：{hit.group(0) if hit else ''}"
        )

    # **不许用 CTE**（`WITH x AS (…)`）。有意收紧，理由三条：
    #   1. 本项目根本不需要——卡片的参考 SQL、代码拼的多表 SQL 与切片 SQL 全都不用
    #      CTE（`grep` 可验），派生表 `FROM (SELECT …) x` 能表达同样的事情，
    #      而它是**内联**的，不需要"名字解析"这一步。
    #   2. 判据的复杂度几乎全花在"这个名字指向的那段查询"上：分区条件算不算数、
    #      口径有没有生效、UNION 的某一支到底扫了什么——都得先解析名字。多轮对抗
    #      复验抓到的洞**全部**出在这条线上（CTE 里没写分区、分支把口径换成 REFUNDED、
    #      被 JOIN 的 CTE 条件替分支背书、包一层派生表就解析不到……）。
    #   3. 代价只有一次重试，而且报错直接说清改成什么。
    # 宁可让模型重写一次，也不要留一套需要名字解析才能判对的义务系统。
    # **不只看语句开头**：有的引擎允许在派生表里写 `WITH`（`FROM (WITH x AS (…) SELECT …) t`），
    # 那种写法绕开"开头"这一层、把名字解析的复杂度整个带回来（实测本护栏会放行）。
    # 所以 `with` 作为关键字出现在**任何位置**都拒——`clean` 已经去过注释与字符串字面量，
    # `pt_within` 这类标识符有词边界挡着不会误伤；唯一会被误判的是反引号包着的
    # `` `with` ``（现实中不存在这种列名）。
    if re.search(r"(?<![A-Za-z0-9_])with\b", clean, re.IGNORECASE):
        return GuardResult(
            ok=False,
            reason=(
                "不要用 WITH / CTE。把每个子查询直接写成派生表，例如 "
                "`FROM (SELECT uid, amount FROM t WHERE pt = '20260925') a JOIN …`——"
                "分区条件与口径过滤都要写在**读那张表的那个子查询内部**"
            ),
        )
    if not re.match(r"^\s*select\b", clean, re.IGNORECASE):
        return GuardResult(ok=False, reason="只允许 SELECT 查询语句")

    select_star_reason = _check_select_star(clean)
    if select_star_reason:
        return GuardResult(ok=False, reason=select_star_reason)

    # 分区检查要在"只去注释、保留字面量"的版本上做；被 NOT 取反的条件先涂掉——
    # 它在场但方向是反的（`NOT pt = 'x'` 要的是"除这一天之外的**所有**分区"）。
    literal_sql = _mask_negated(_strip_comments(body))
    strict = provenance == "model"
    # 严格档（模型写的 SQL）在**真正要扫的那段查询**上核义务：`_mask_subqueries` 把
    # WHERE 位的子查询涂掉（`uid IN (SELECT … WHERE pt='…')` 里的条件不裁扫描量，
    # 却能被"在场"判据认领），**保留"扫表位置"的括号**——FROM / JOIN 位的派生表、
    # UNION 的独立一支、CTE 定义（它们的过滤真的作用在那次扫描上）。
    # 代码拼的多表 SQL（宽松档）不掩码：过滤本来就在各分量子查询里，原样核。
    # 「条件只写在子查询里」那两条提示只在掩过码的前提下成立：掩码之后顶层认领不到、
    # 原文却认领得到，才说明是位置问题。
    masked = strict
    scope_sql = _mask_subqueries(literal_sql) if strict else literal_sql

    # "分区条件只在子查询里"要先单独报：下一行的 `_check_partition` 只会说
    # "缺少分区字面量过滤"，而模型明明写了——那条错误信息会把它引到错的方向上。
    if (
        masked
        and not _has_partition_crop(scope_sql, partition_key)
        and _has_partition_crop(literal_sql, partition_key)
    ):
        return GuardResult(
            ok=False,
            reason=(
                f"分区条件写在子查询里了，对最外层要扫描的那张表不生效——它会被全分区扫描"
                f"（MaxCompute 按扫描量计费）。请把 {partition_key} 条件写在最外层的 WHERE 里"
            ),
        )

    partition_reason = _check_partition(scope_sql, partition_key)
    if partition_reason:
        return GuardResult(ok=False, reason=partition_reason)

    # 用 `scope_sql` 而不是 `literal_sql`：区间核的是"**要扫的那些表**上绑的区间"，
    # 而子查询里的字面量不约束外层的扫描范围。读原文的话，
    # `WHERE pt='20260925' AND uid IN (SELECT uid FROM t WHERE pt>='20260901' AND pt<='20260925')`
    # 会拿子查询的两个端点把外层那一天的区间"凑齐"，判成通过了——
    # 而外层只扫了一天、用户以为查的是整段（数字偏小，界面上看不出来）。
    range_reason = _check_partition_range(scope_sql, partition_key, partition_range)
    if range_reason:
        return GuardResult(ok=False, reason=range_reason)

    tables = extract_tables(clean)
    # 只有"单表 + 模型写的 SQL"才允许去掉表限定前缀：`a.status` / `b.status` 归一后同形，
    # JOIN 下会认错表，多表时不能去。
    strip_qualifier = strict and len(tables) <= 1

    branch_reason = _check_partition_in_every_branch(
        scope_sql, partition_key, strict=strict, allowed_tables=allowed_tables
    )
    if branch_reason:
        return GuardResult(ok=False, reason=branch_reason)

    fragments = required_filter_fragments(required_filters)
    filter_reason = _check_required_filters(
        scope_sql, fragments, strip_qualifier=strip_qualifier
    )
    if filter_reason and masked and not _check_required_filters(
        literal_sql, fragments, strip_qualifier=strip_qualifier
    ):
        # 顶层认领不到、全文能认领到 → 条件被写进了子查询。这比"缺少口径过滤"更该说清楚：
        # 模型确实写了那个条件，只是位置不对，而后果是数字被放大、界面毫无异常。
        filter_reason = (
            "口径过滤写在了子查询里，对最外层要查的数据不生效——数字会变大而看起来正常。"
            "请把它写在最外层的 WHERE 里"
        )
    if filter_reason:
        return GuardResult(ok=False, reason=filter_reason)

    filter_branch_reason = _check_filters_in_every_branch(
        scope_sql,
        fragments,
        strict=strict,
        strip_qualifier=strip_qualifier,
        allowed_tables=allowed_tables,
    )
    if filter_branch_reason:
        return GuardResult(ok=False, reason=filter_branch_reason)

    expression_reason = _check_required_expressions(
        literal_sql, required_expressions or [], partition_key=partition_key
    )
    if expression_reason:
        return GuardResult(ok=False, reason=expression_reason)

    # 多表拼装的结构义务：分量层 GROUP BY 键集合、最终 JOIN 键与方向。
    # 篡改这两处的 SQL 在执行前就被拦下——生成器、护栏和结果校验读同一份约束。
    if required_group_by:
        group_by_reason = _check_group_by_exact(literal_sql, required_group_by)
        if group_by_reason:
            return GuardResult(ok=False, reason=group_by_reason)
    if required_join_on:
        join_reason = _check_join_shape(
            literal_sql, required_join_on, required_join_type or ""
        )
        if join_reason:
            return GuardResult(ok=False, reason=join_reason)

    # 单表就去表限定前缀：`sum(t.amount)` 与 `sum(amount)` 是同一个度量（见 `_check_measure`）
    measure_reason = _check_measure(
        literal_sql, required_measure, strip_qualifier=len(tables) <= 1
    )
    if measure_reason:
        return GuardResult(ok=False, reason=measure_reason)

    privacy_reason = _check_privacy(body)
    if privacy_reason:
        return GuardResult(ok=False, reason=privacy_reason)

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

    # 这两条要拿到表清单才能判：每次扫表都要有分区过滤；没被引用的 CTE 不算数。
    # 放在表白名单校验**之后**：表名本身不合法更根本，先报那条更有用。
    # **用 `literal_sql`（未掩码）**：分子（分区条件的条数）和分母（扫描次数）必须在
    # 同一个世界里。拿掩码后的文本当分母会数漏 WHERE 子查询里的表（掩码把它们涂成空白），
    # 于是 `scans <= 1` 让整条检查被跳过——子查询里那张全分区扫描的表就没人管了
    # （实测放行过）。而掩码后当分子又会漏掉派生表里那些**真的生效**的分区条件
    # （代码拼的多表 SQL 全靠它）。
    binding_reason = _check_partition_binding(
        literal_sql, partition_key, tables, _count_table_scans(literal_sql, allowed_tables)
    )
    if binding_reason:
        return GuardResult(ok=False, reason=binding_reason)

    # 走到这里说明上面全都过了。记下"这次被断言过的义务"，供下游区分
    # "度量口径已核对"与"这次没核"——`_invented_measures` 的改名豁免靠它。
    satisfied: set[str] = set()
    if _has_partition_crop(scope_sql, partition_key):
        satisfied.add(OB_PARTITION)
    if fragments:
        satisfied.add(OB_ROW_FILTER)
    if required_expressions:
        satisfied.add(OB_GROUP_BY)
    if required_measure:
        satisfied.add(OB_MEASURE)
    return GuardResult(ok=True, satisfied=frozenset(satisfied))


_LIMIT_VALUE = re.compile(r"\blimit\s+(\d+)", re.IGNORECASE)


def ensure_limit(sql: str, limit: int, partition_key: str = "pt") -> str:
    """给查询一个 LIMIT 上限。

    兜底，不是性能优化：模型偶尔会忘记写，而结果集大小直接进内存。

    **每一个** LIMIT 都要看，不只是第一个。以前用 `search` 只取第一个，于是

        SELECT a, b FROM (SELECT a, b FROM t WHERE pt='…' LIMIT 5) x LIMIT 500000

    里内层那个小的让外层 500000 原样留下——`row_limit`（默认 10000）形同虚设，
    50 万行照样进 pandas。带子查询的 SQL（去重、取 topN）里这种形状很常见。
    比上限**小**的 LIMIT 不动：那是模型/卡片有意写窄的。
    """
    # `strip()` 已经去掉了尾部空白，后面那个 `rstrip()` 是空操作（逐行读时发现的多余调用）
    body = sql.strip().rstrip(";")
    # 子查询的 LIMIT 不限制外层 JOIN / UNION 的结果；引号里的括号和关键字不参与层级计算。
    masked = re.sub(r'`[^`]*`|"[^"]*"', lambda m: " " * len(m.group(0)), _mask_literals(body))
    depth = 0
    has_outer_limit = False
    for token in re.finditer(r"[()]|\blimit\b", masked, re.IGNORECASE):
        if token.group(0) == "(":
            depth += 1
        elif token.group(0) == ")":
            depth -= 1
        elif depth == 0:
            has_outer_limit = True
    pieces: list[str] = []
    cursor = 0
    changed = False
    for match in _LIMIT_VALUE.finditer(masked):
        if int(match.group(1)) <= limit:
            continue
        _assert_span_is_verbatim(body, match.start(1), match.end(1), "替换 LIMIT")
        pieces.append(body[cursor : match.start(1)])
        pieces.append(str(limit))
        cursor = match.end(1)
        changed = True
    if changed:
        pieces.append(body[cursor:])
        body = "".join(pieces)
    return body if has_outer_limit else f"{body}\nLIMIT {limit}"
