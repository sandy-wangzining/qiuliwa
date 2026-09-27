"""前端（static/index.html 里的内联脚本）能过语法检查。

为什么值得一条测试：网页那部分没有 linter 兜底，而它出过的两次问题都很难从后端测试看到——
  - `gotResult` 用 `let` 声明在 `try` 块里，`finally` 里读它 → ReferenceError，
    于是"恢复发送按钮"那两行永远执行不到，用户聊一句之后就再也发不出去了
  - `send()` 里 `busy` 卡住、按钮一直禁用
这类错误 `node --check` 只能抓到语法层面的（作用域那类要真跑页面），但它是零依赖的第一道网：
语法都错了，页面一定白屏。

没有 node 的机器上跳过（它只在这条测试里用，不是运行时依赖）。
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "static" / "index.html"


def _inline_script() -> str:
    html = INDEX.read_text(encoding="utf-8")
    match = re.search(r"<script>\s*(.*?)\s*</script>", html, re.DOTALL)
    assert match, "index.html 里找不到内联 <script>"
    return match.group(1)


def test_内联脚本能过_node_语法检查(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("这台机器没装 node，跳过（它不是运行时依赖）")

    script = tmp_path / "inline.js"
    script.write_text(_inline_script(), encoding="utf-8")

    result = subprocess.run(
        [node, "--check", str(script)], capture_output=True, text=True, timeout=60, check=False
    )

    assert result.returncode == 0, f"index.html 内联脚本有语法错误：{result.stderr[:500]}"


def test_回答里有可见的数据表():
    """数据表以前只藏在「明细」折叠里，用户得点开才看得到——而表格恰恰是最想核对的部分。"""
    html = INDEX.read_text(encoding="utf-8")

    assert "dataTableHtml(" in html and "datatable" in html
    # 表格数字要格式化：网页和后端（飞书卡片、解读正文）得显示一致
    assert "fmtCell(" in html


def test_分区号这类整数字符串不会被加千分位():
    """`20260925` 是分区号也是字符串，加了千分位就成了 20,260,925——很难看也看不出问题。"""
    html = INDEX.read_text(encoding="utf-8")
    # 只对"带小数点的数字字符串"格式化
    assert r"/^(-?\d+)\.(\d+)$/" in html


def test_归因的查询明细要被渲染出来():
    """归因报告的数字是模型写的，这一块是**用户能对账的凭据**：
    每条查的是什么、SQL 有没有多出卡片没声明的过滤（那会让口径悄悄变窄，
    而数字看着完全正常）。所以它必须真的被渲染，不能只在 payload 里躺着。
    """
    html = INDEX.read_text(encoding="utf-8")

    assert "renderQueries(" in html
    assert "r.queries" in html
    # 表格仍走 dataTableHtml——样式和转义纪律跟着既有那条路走
    assert "dataTableHtml(" in html
