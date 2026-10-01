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
        [node, "--check", str(script)],
        capture_output=True,
        text=True,
        # 必须显式 utf-8：Windows 上默认按 GBK 解码子进程输出，而 node 的报错里
        # 常常带中文（脚本里就有中文标识符和文案）——解码一失败，stderr 变成 None，
        # 断言里的 `result.stderr[:500]` 自己抛 TypeError，真正的原因反而看不到了
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, f"index.html 内联脚本有语法错误：result={result.stderr}"


_MD_PROBE = r"""
// 把 index.html 里的纯函数抽出来真跑一遍，验证 markdown 渲染的结构与转义。
function grab(name) {
  const re = new RegExp(`(^|\\n)function ${name}\\([\\s\\S]*?\\n\\}`, 'm');
  const m = script.match(re);
  if (!m) throw new Error('抓不到函数: ' + name);
  return m[0];
}
const mod = {};
new Function('exports',
  ['esc', 'inlineMd', 'mdToHtml', 'looksLikeMarkdown', 'isToolMaterial'].map(grab).join('\n') +
  '\nexports.mdToHtml=mdToHtml;exports.looksLikeMarkdown=looksLikeMarkdown;' +
  'exports.isToolMaterial=isToolMaterial;')(mod);

const SAMPLE = [
  '## 标题 **加粗**',
  '',
  '| 维度值 | 本期 | 对照期 |',
  '| --- | --- | --- |',
  '| haven | 113.00 | 132.00 |',
  '',
  '### 一、haven 是主要拖累',
  '',
  '- 要点',
  '',
  '1. 编号项',
].join('\n');
const out = mod.mdToHtml(SAMPLE);
const evil = mod.mdToHtml('## <img src=x onerror=alert(1)>');
const problems = [];
if (!/<div class="md-table"><table><thead><tr><th>维度值<\/th>/.test(out)) problems.push('表格没渲染出来');
if (!out.includes('<td>haven</td>')) problems.push('数据行丢了');
if (out.includes('<td>---</td>')) problems.push('分隔行被当成数据行');
if (!/<div class="md-h" data-lv="4">一、haven/.test(out)) problems.push('小节标题层级不对');
if (!/<ul class="md-list"><li>要点<\/li><\/ul>/.test(out)) problems.push('列表没渲染');
if (!out.includes('<b>加粗</b>')) problems.push('加粗没渲染');
if (evil.includes('<img')) problems.push('未转义：模型写 HTML 会注入');
if (mod.looksLikeMarkdown('这个指标昨天是 103。')) problems.push('普通散文被误判成 markdown');
if (!mod.looksLikeMarkdown('| a |\n| --- |')) problems.push('有表格却没识别');
// 分隔行的**尾竖线可以省**（`| --- | ---` 是合法 markdown，模型常这么写）。
// 旧判据要求首尾都有 `|`，不匹配时整张表会退化成一行行竖线包着的文字——
// 而 looksLikeMarkdown 仍返回 true，于是它不走纯文本那条路，
// 用户看到的正是这个渲染器当初要解决的东西。
if (!/md-table/.test(mod.mdToHtml('| a | b\n| --- | ---\n| 1 | 2 |'))) {
  problems.push('无尾竖线的表格没渲染出来（退化成竖线文字了）');
}

// 工具给模型的**数据材料**不能当报告渲染：它里面有 `## 模板标题` 和表格行，
// 会被 looksLikeMarkdown 认成报告，于是占位符（`[根据用户问题填写标题]`）原样铺屏。
// 旧版本把材料当答案存进过历史，这一条是那条路上的兜底。
const material = '【统计范围】2026-09-12 ~ 2026-09-25（14 天）\\n\\n【本次数据】\\n\\n'
  + '## 📊 [根据用户问题填写标题]\\n\\n| 指标 | 数值 |\\n| --- | --- |\\n| 「指标」 | 「数值」 |';
if (!mod.isToolMaterial(material)) problems.push('材料没被认出来');
if (mod.looksLikeMarkdown(material)) problems.push('材料被当成报告渲染了');
if (mod.isToolMaterial('## 📊 支付金额下滑分析\\n\\n报告正文')) problems.push('模型写的正常报告被误判成材料');
// 只认「以【统计范围】开头」太宽：模型万一写出这样开头的正文，会被替换成
// 一句"报告没保存下来"——那是把一份好报告主动删掉，比不处理更糟。
// 所以要求第二个标记（【本次数据】）同时在场。
if (mod.isToolMaterial('【统计范围】我写了个报告开头，但这就是正文')) {
  problems.push('只凭开头一个标记就把正文判成材料');
}
if (!mod.isToolMaterial('【统计范围】x\\n\\n【本次数据】\\n| a |')) {
  problems.push('真材料没被认出来');
}
console.log(problems.length ? 'PROBLEMS:' + problems.join(' / ') : 'OK');
"""


def test_markdown_渲染器(tmp_path):
    """模型写的报告要渲染成**真表格**，而不是整段等宽文本。

    为什么值得一条真跑的测试：这段逻辑在网页里，后端测试看不到；而它出错的形态
    正好是"看着有内容、其实结构全丢了"——表格散成一行行竖线，用户读不出数据。

    顺带钉住注入面：模型写的内容先 esc() 再加标签，`<img onerror=...>` 必须原样转义。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("这台机器没装 node，跳过（它不是运行时依赖）")

    script = tmp_path / "probe.js"
    script.write_text(
        "const script = " + repr(_inline_script()) + ";\n" + _MD_PROBE, encoding="utf-8"
    )
    result = subprocess.run(
        [node, str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, f"渲染器探针跑不起来：{result.stderr[:500]}"
    assert result.stdout.strip() == "OK", result.stdout[:500]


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


def test_401_时弹出令牌输入框():
    """后端一配上 `QIULIWA_API_TOKEN`，浏览器这边必须有**输入入口**。

    以前只在报错文案里写「浏览器用户可在控制台执行 localStorage.setItem(…)」——
    对不写代码的使用者等于没有入口：**配上令牌就把本人挡在自己的服务门外**（实测）。
    """
    html = INDEX.read_text(encoding="utf-8")

    assert "function askToken(" in html, "没有令牌输入框"
    assert "if (resp.status === 401) askToken();" in html, (
        "401 时没弹出输入框——用户只会看到一句让人去控制台的报错"
    )
    # 存进 localStorage 的那个键，必须和 `authToken()` 读的是同一个
    assert "localStorage.setItem('qiuliwa_token'" in html
    assert "localStorage.getItem('qiuliwa_token')" in html
    # 别把令牌存到别处（cookie 那份是给独立页用的，值本来就是同一个）
    assert "sessionStorage" not in html
