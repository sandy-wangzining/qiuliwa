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
