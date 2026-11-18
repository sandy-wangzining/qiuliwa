"""跨模块的不变量：用测试钉住，而不是用注释。

为什么单独一个文件：这个项目反复踩过一个模式——**同一个教训只落在第一次踩坑的调用点**
（`_sum_values` 的 Decimal/float、`is_cancelled` 透传、原子写、SQL 字面量转义四处都是
"同一个文件里隔几十行就有个正确实现"）。根因是那些不变量写在注释里，而注释不会被
`pytest` 检查：每加一个新调用点，就有一次忘记的机会。

这里放的是**扫源码**的判据（不跑业务逻辑），所以很快，而且新加调用点时会当场红。
已经钉在各自文件里的同类断言不再重复：
  - `write_text_atomic` 全覆盖 → `tests/test_sync_schema.py`
  - 终止原因枚举与产生点一一对应 → `tests/test_harness.py`
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

#: 取消回调必填的那两个入口（签名里不许有默认值）
_REQUIRED_KWARG_FUNCS = ("resolve_partition_or_raise", "resolve_partition_multi")


def _source_files() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts)


def _call_args(text: str, open_paren: int) -> str:
    """从 `(` 的下标开始，取这次调用的实参文本（按括号配对，跳过字符串字面量）。"""
    depth = 0
    index = open_paren
    while index < len(text):
        char = text[index]
        if char == "'":
            index = text.find("'", index + 1)
            index = len(text) if index < 0 else index + 1
            continue
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
            if depth == 0:
                return text[open_paren + 1 : index]
        index += 1
    return text[open_paren + 1 :]


def _split_args(args: str) -> list[str]:
    """按**顶层逗号**把一个参数列表切开（先去掉注释）。

    两件事都是踩过的：
      - 注释要去掉，否则参数列表里那段解释 `is_cancelled` 为什么必填的注释会和它
        拼成一段、`startswith("is_cancelled")` 认不出来（判据于是永远红）；
      - 方括号也要计深度：`is_cancelled: Callable[[], bool]` 里的逗号不是分隔符，
        只数圆括号的话会在这里切断，同样找不到那一段。
    """
    args = re.sub(r"#[^\n]*", "", args)
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    index = 0
    while index < len(args):
        char = args[index]
        if char == "'":
            close = args.find("'", index + 1)
            close = len(args) - 1 if close < 0 else close
            current.append(args[index : close + 1])
            index = close + 1
            continue
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def test_partition_exists_的调用点都传了_is_cancelled():
    """每个 `partition_exists(...)` 调用点都必须显式传 `is_cancelled=`。

    两道网，各管一半（只做前一半会给人"已经守住了"的错觉）：
      - 这条管**调用点**：漏传直接 TypeError，但有人可能顺手给参数加个默认值把它"修好"；
      - 下面 `test_取消回调在签名里是必填的` 管**签名**：默认值加不回来。
    为什么值得两道：漏传的后果是**用户关掉页面之后还在花钱**——分区检查里最多 2 次
    重试往返照跑，而那条路没有任何别的护栏能拦。
    """
    offenders: list[str] = []
    for path in _source_files():
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\.partition_exists\(", text):
            call = " ".join(_call_args(text, match.end() - 1).split())
            if "is_cancelled" not in call:
                offenders.append(f"{path.relative_to(ROOT)}: .partition_exists({call[:60]}…)")
    assert not offenders, "这些调用点没传 is_cancelled：\n" + "\n".join(offenders)


def test_取消回调在签名里是必填的():
    """`resolve_partition_or_raise` / `resolve_partition_multi` 的 `is_cancelled` 不许有默认值。

    与其"补上漏传的那两处"，不如把不变量钉进签名（漏传即 TypeError）。这条断言防的是
    **有人为了少改几处调用点把默认值加回来**——那会让上面那条测试变成永远绿。
    """
    text = (SRC / "partition.py").read_text(encoding="utf-8")
    for name in _REQUIRED_KWARG_FUNCS:
        match = re.search(rf"^def {name}\(", text, re.MULTILINE)
        assert match, f"没找到 {name} 的定义，判据要跟着改"
        params = _split_args(_call_args(text, match.end() - 1))
        # 按**参数**找，不按整段找：整段里别的参数也可能带 `=`（`fallback_days: int = 1`），
        # 拿它当"有没有默认值"的判据会恒真。
        target = [p for p in params if p.startswith("is_cancelled")]
        assert target, f"{name} 的 is_cancelled 不见了：{params}"
        assert "=" not in target[0], (
            f"{name} 的 is_cancelled 又有了默认值（{target[0]}）——漏传就变成静默失败，"
            f"请保持必填（调用方确实没有取消通道时显式传 None）"
        )


def test_执行的那条_sql_就是校验过的那条():
    """护栏校验的字符串必须与真正执行的是同一条。

    这条最容易在"重构时多包一层"里失守：比如校验 `clean`（去过注释/字面量的版本）
    却把原文送进执行层——两者只要差一点，"校验通过"就不再意味着"执行的没问题"。
    `_generate_guard_execute` 就是把 `ensure_limit` 提到校验**之前**来守这条的。

    判据是**全部**执行点（`== {checked}`），不是"存在一个"：后者抓不到"又加了一个
    执行点"——而那才是这类后门最常见的形态。
    """
    text = (SRC / "tools" / "query_metric.py").read_text(encoding="utf-8")
    guard_match = re.search(r"verdict = check_sql\(\s*([A-Za-z_][\w.]*)\s*,", text)
    assert guard_match, "没找到 check_sql 的调用点，判据要跟着改"
    checked = guard_match.group(1)

    executed = {
        m.group(1)
        for m in re.finditer(r"\.datasource\.execute\(\s*([A-Za-z_][\w.]*)", text)
    }
    assert executed, "没找到 datasource.execute 的调用点，判据要跟着改"
    assert executed == {checked}, (
        f"校验的是 `{checked}`，而 datasource.execute 拿到的是 {sorted(executed)} —— "
        f"每一个执行点都必须是校验过的那条 SQL"
    )


# ---------------------------------------------------------------------------
# 以下两条是"第四轮审查"补的：它们各自钉住一个**已经踩过、而且是静默错数**的坑
# ---------------------------------------------------------------------------

#: 名字边界里必须算作「名字字符」的集合。
#: `_` 与 `-` 在这套命名里是**名字分隔符**（`beth_android` / `haven_pwa` / `calai_usa`），
#: 不是边界；空格、中文、标点才是边界。
_NAME_CHARS = "a-z0-9_-"


def test_名字边界判据只有一份实现():
    """名字匹配的「词边界」必须只有一处实现，而且必须把 `_` / `-` 算进名字字符。

    为什么要钉这条：实体侧和维度侧**各自写过一遍**边界，实体那侧是 `(?<![a-z0-9])`
    （漏了 `_`）、维度那侧是 `(?<![a-z0-9_])`，而**两边的注释都声称"与对方同款"**。
    于是「`beth_ios` 静默解析成 `beth`」这个洞——查的是**另一个 app 的数**，
    而界面上完全看不出来——在四个审查轮次里都没被看出来。

    现在唯一实现是 `src/catalog.py::name_boundary_re`（`resolve_entity` 与
    `retrieve._normalize_dimension` 共用）。这条断言同时管两件事：
      1. 不许再冒出第二份边界写法（判据按字符串扫，改名字也逃不掉）；
      2. 那份实现必须还在 —— 否则这条会退化成永远绿。
    """
    found = 0
    offenders: list[str] = []
    for path in _source_files():
        text = path.read_text(encoding="utf-8")
        for literal in (f"(?<![{_NAME_CHARS}])", f"(?![{_NAME_CHARS}])"):
            found += text.count(literal)
        # 这些是"少算了名字字符"的历史写法，一个都不许再出现
        for wrong in ("(?<![a-z0-9])", "(?![a-z0-9])", "(?<![a-z0-9_])", "(?![a-z0-9_])"):
            if wrong in text:
                offenders.append(f"{path.relative_to(ROOT)}: {wrong}")
    assert found == 2, (
        f"`name_boundary_re` 里应当前后各一条边界（期望 2 条，实际 {found} 条）——"
        f"判据要跟着改，别让它变成永远绿"
    )
    assert not offenders, (
        "冒出了第二份名字边界实现（会与实体解析漂移，`beth_ios` 那类洞会回来）。"
        "请改用 `src.catalog.name_boundary_re`：\n" + "\n".join(offenders)
    )


def test_相对时间词要先于日期端点解析():
    """`resolve_time` 必须先试 `_match_relative`，再 `parse_range_endpoints`。

    顺序反过来的后果**不是风格问题，是静默错数**：`_DATE_TOKEN` 的裸 `cn_d`
    （`\\d{1,2}[日号]`）会把「近7日」里的「7日」当成日期端点，于是「近7日」被读成
    "当月 7 号"**一天** —— 数字偏小 1/N，而扫描量同步偏小（成本门控抓不到），
    SQL 合法、分区存在、图照出，界面上唯一的线索只有正文里那行分区字面量。

    `_PATTERNS` 全是 `^...$` 全串锚定，永远匹配不上区间写法（区间里要么有
    "到/~/至"，要么就是两端日期），所以"相对时间词排在前面"不会抢走任何区间。
    """
    text = (SRC / "partition.py").read_text(encoding="utf-8")
    body = text[text.index("def resolve_time(") :]
    end = body.find("\ndef ", 1)
    if end > 0:
        body = body[:end]

    relative = body.find("_match_relative(")
    endpoints = body.find("parse_range_endpoints(")
    assert relative > 0, "`resolve_time` 里没有调用 `_match_relative` —— 判据要跟着改"
    assert endpoints > 0, "`resolve_time` 里没有调用 `parse_range_endpoints` —— 判据要跟着改"
    assert relative < endpoints, (
        "`_match_relative` 必须排在 `parse_range_endpoints` **之前**："
        "否则「近7日」会被当成「当月 7 号」单日（数字偏小，且成本门控抓不到）"
    )


def test_两处就地改写只动解析出来的位置():
    """补表名前缀、替换 LIMIT 都是**改语义**的操作，只许动解析出来的那一段。

    真实事故：字符串字面量里的 `'from haven'` 被补成了 `'sitindw.haven'`——过滤值
    被静默改掉，查出来的数直接不同，而 SQL 看起来完全正常。这两处现在在改写前会断言
    "这一段没被掩码涂过"（`_assert_span_is_verbatim`），这条测试从**行为**上再钉一遍：
    字面量里的 `from` / `limit` 一个字符都不许动。
    """
    from src.guard import ensure_limit, qualify_tables

    # 字面量里的 from：不许被当成表名补前缀
    tricky = (
        "SELECT sum(amount) AS payment_amount FROM dwd_trade_payment_di "
        "WHERE pt = '20260925' AND note = 'from haven'"
    )
    out = qualify_tables(tricky, "sitindw")
    assert "'from haven'" in out, f"字面量被改写了：{out}"
    assert "sitindw.dwd_trade_payment_di" in out, "该补的表名没补上"

    # 字面量里的 limit：不许被当成 LIMIT 值替换
    sql = (
        "SELECT sum(amount) AS payment_amount FROM dwd_trade_payment_di "
        "WHERE pt = '20260925' AND note = 'limit 999999' LIMIT 500000"
    )
    out2 = ensure_limit(sql, 10000)
    assert "'limit 999999'" in out2, f"字面量被改写了：{out2}"
    assert out2.rstrip().endswith("LIMIT 10000"), out2

    # 而且改写前后的**非目标字符**逐字不变：只差前缀与数字
    assert tricky.replace("sitindw.", "") == out.replace("sitindw.", "")
