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


def _source_files() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts)


def test_partition_exists_的调用点都传了_is_cancelled():
    """每个 `partition_exists(...)` 调用点都必须显式传 `is_cancelled=`。

    这个参数现在是**必填关键字**（漏传直接 TypeError），这条断言是第二道网：
    哪天有人为了"少改几处"给它加回默认值，这里会立刻红。
    为什么值得两道网：漏传的后果是**用户关掉页面之后还在花钱**——分区检查里
    最多 2 次重试往返照跑，而那条路没有任何别的护栏能拦。
    """
    offenders: list[str] = []
    for path in _source_files():
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\.partition_exists\(", text):
            # 取这次调用的参数，直到配对的右括号
            start = match.end()
            depth = 1
            index = start
            while index < len(text) and depth:
                if text[index] == "(":
                    depth += 1
                elif text[index] == ")":
                    depth -= 1
                index += 1
            call = " ".join(text[start : index - 1].split())
            if "is_cancelled" not in call:
                offenders.append(f"{path.relative_to(ROOT)}: .partition_exists({call[:60]}…)")
    assert not offenders, "这些调用点没传 is_cancelled：\n" + "\n".join(offenders)


def test_执行的那条_sql_就是校验过的那条():
    """护栏校验的字符串必须与真正执行的是同一条。

    这条最容易在"重构时多包一层"里失守：比如校验 `clean`（去过注释/字面量的版本）
    却把原文送进执行层——两者只要差一点，"校验通过"就不再意味着"执行的没问题"。
    判据看代码：执行调用拿到的变量名与护栏调用的是同一个。
    """
    text = (SRC / "tools" / "query_metric.py").read_text(encoding="utf-8")
    guard_match = re.search(r"verdict = check_sql\(\s*([A-Za-z_][\w.]*)\s*,", text)
    assert guard_match, "没找到 check_sql 的调用点，判据要跟着改"
    checked = guard_match.group(1)

    # 执行层拿到的 sql：`datasource.execute(<名字>` 或 `execute_sql(<名字>` 之类的入口
    executed = {
        m.group(1)
        for m in re.finditer(r"\.execute\(\s*([A-Za-z_][\w.]*)", text)
    }
    assert executed, "没找到执行入口，判据要跟着改"
    # **不留"只有一个调用点就算过"的后门**：那等于恒真。名字对不上就是没对上，
    # 该做的是看一眼"校验之后有没有把字符串换过"（换过就必须让护栏也校验新那条）。
    assert checked in executed, (
        f"校验的是 `{checked}`，执行入口拿到的是 {sorted(executed)} —— "
        f"两者必须是同一个字符串"
    )
