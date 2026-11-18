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

import json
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


@pytest.mark.parametrize("script_name", ["inline", "conditions"])
def test_内联脚本能过_node_语法检查(tmp_path, script_name):
    node = shutil.which("node")
    if node is None:
        pytest.skip("这台机器没装 node，跳过（它不是运行时依赖）")

    script = tmp_path / "inline.js"
    script.write_text(
        _inline_script() if script_name == "inline" else (ROOT / "static" / "conditions.js").read_text(
            encoding="utf-8",
        ), encoding="utf-8",
    )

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


_CSV_PROBE = r"""
// 把 index.html 里的纯函数抽出来真跑一遍：CSV / Markdown 的转义规则全在这儿钉住。
function grab(name) {
  const re = new RegExp(`(^|\\n)function ${name}\\([\\s\\S]*?\\n\\}`, 'm');
  const m = script.match(re);
  if (!m) throw new Error('没找到函数 ' + name);
  return m[0];
}
eval(grab('csvCell') + '\n' + grab('csvText') + '\n' + grab('markdownTable'));

const columns = ['app_name', 'amount', 'note'];
const rows = [
  ['haven', 1234.5, 'a,b'],              // 逗号：CSV 里必须加引号
  ['sugo', null, 'say "hi"'],            // 引号：要写两遍
  ['x', 3, 'L1\nL2'],                    // 换行：也要加引号，否则一个字段被拆成两行
];

const csv = csvText(columns, rows);
const md = markdownTable(columns, rows);

function want(condition, message) { if (!condition) throw new Error(message); }

// 期望值用拼的：源码里出现连续三个双引号会把上面那层三引号字符串截断
const escaped = '"' + 'say ' + '""' + 'hi' + '""' + '"';

want(csv.split('\r\n')[0] === 'app_name,amount,note', 'CSV 表头不对：' + csv);
want(csv.split('\r\n').length === 4, 'CSV 行数不对（换行没被引号包住？）：' + csv);
want(csv.includes('"a,b"'), '含逗号的字段没加引号：' + csv);
want(csv.includes(escaped), '引号没写成两个：' + csv);
want(csv.includes('"L1\nL2"'), '含换行的字段没加引号：' + csv);
want(csv.includes('sugo,,'), 'null 应该是空单元格：' + csv);

const mdLines = md.split('\n');
want(mdLines[0] === '| app_name | amount | note |', 'Markdown 表头不对：' + md);
want(mdLines[1] === '| --- | --- | --- |', 'Markdown 分隔行不对：' + md);
want(md.includes('| haven | 1234.5 | a,b |'), 'Markdown 数据行不对：' + md);
want(md.includes('| sugo |  | say "hi" |'), 'null 在 Markdown 里该是空单元格：' + md);
want(md.includes('| x | 3 | L1 L2 |'), '换行该换成空格（否则表格被拆散）：' + md);
want(!md.includes('\nL2'), '换行漏出去了：' + md);

// 竖线会拆散表格，必须转义
const piped = markdownTable(['a'], [['x|y']]);
want(piped.includes('x\\|y'), '竖线没转义：' + piped);

// ---- 防公式注入：= + @ 开头的单元格在 Excel 里会被当公式执行 ----
const risky = csvText(['v'], [['=1+1'], ['@x'], ['-cmd'], ['-1234.5'], ['+1234']]);
want(risky.includes("'=1+1"), '= 开头没加单引号（Excel 会当公式）：' + risky);
want(risky.includes("'@x"), '@ 开头没加单引号：' + risky);
want(risky.includes("'-cmd"), '- 后面不是数字时也要加单引号：' + risky);
want(risky.includes('\r\n-1234.5'), '**负数**不该加单引号（会变成不可计算的文本）：' + risky);
want(risky.includes("'+1234"), '+ 开头没加单引号：' + risky);
want(csvText(['v'], [['-1+cmd'], ['  =1']]).includes("'-1+cmd"), '数字开头的公式也要转义');
want(csvText(['v'], [['  =1']]).includes("'  =1"), '空格开头的公式也要转义');

console.log('OK');
"""


def test_复制与导出_转义规则(tmp_path):
    """「复制 Markdown / 导出 CSV」的两个纯函数要在 node 里真跑一遍。

    为什么不只扫源码：这两段逻辑全是**转义**（逗号 / 引号 / 换行 / 竖线 / null），
    而它们的失败形态是「看着导出了、粘进表格就错列」。后端测不到（它在网页里），
    扫源码也测不出规则对不对——只有真跑。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("这台机器没装 node，跳过（它不是运行时依赖）")

    script = tmp_path / "probe.js"
    script.write_text(
        "const script = " + repr(_inline_script()) + ";\n" + _CSV_PROBE, encoding="utf-8"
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
    assert result.returncode == 0, f"探针跑不起来：{result.stderr[:500]}"
    assert result.stdout.strip() == "OK", result.stdout[:500]


def test_复制导出_接线():
    """按钮要真的接上：数据表标题旁边两个按钮，分别调复制 / 下载，且用**全量**行。

    这条是源码扫描（DOM 行为要靠真浏览器，见 `tests/web_smoke.py` 那条路）——
    它拦的是「函数写了但没接上」「接上了却只导前 200 行」这类。
    """
    html = INDEX.read_text(encoding="utf-8")

    assert "复制 Markdown" in html and "导出 CSV" in html, "数据表旁边没有复制/导出入口"
    assert "copyText(text).then(" in html, "复制按钮没接到 copyText"
    assert "downloadText(base + '.csv'" in html, "导出按钮没接到 downloadText"
    # **全量**导出：`allRows` 而不是屏幕上截断的 200 行
    assert "csvText(columns, allRows)" in html, "导出只导了屏幕上那 200 行？"
    # BOM：不加的话 Excel 打开中文列名是乱码（Excel 正是这类文件的主要去处）
    assert "ufeff' + csvText" in html, "CSV 少了 BOM，Excel 里中文会乱码"
    # 剪贴板要留退路：`navigator.clipboard` 只在安全上下文里有，而这份服务常是 http://内网IP
    assert "navigator.clipboard && window.isSecureContext" in html
    assert "document.execCommand('copy')" in html, "非安全上下文下复制会失败"


_HISTORY_PROBE = r"""
const assert = require('node:assert/strict');
function grab(name) {
  const pattern = new RegExp('(?:^|\\n)(?:async )?function ' + name + '\\([\\s\\S]*?\\n\\}', 'm');
  return source.match(pattern)[0];
}

const pending = new Map();
const app = new Function('apiFetch', [
  'let conversationId = null, queryMode = "knowledge", title = "", selectionSeq = 0, busy = false;',
  'let inFlight = null;',
  'const field = {}, inner = {}, Q_PLACEHOLDER = "", $ = () => field;',
  'field.focus = () => {}; const apiError = async () => "", esc = String;',
  'const disposeCharts = () => {}, markActive = () => {}, setSidebarOpen = () => {}, scrollDown = () => {};',
  'const setConfirmedConditions = () => {}, loadCatalog = () => {}, loadHistory = () => {};',
  'const setEmpty = empty => { if (empty) title = "数据查询"; };',
  'const setSessionTitle = value => { title = value; };',
  'const setQueryMode = mode => { queryMode = mode; };',
  grab('startNew'), grab('openConversation'),
  'return {openConversation, startNew, state: () => [conversationId, queryMode, title]};',
].join('\n'))(url => new Promise(resolve => pending.set(url.split('/').pop(), resolve)));

function resolve(id, mode) {
  pending.get(id)({json: async () => ({found: true, query_mode: mode, title: id, messages: []})});
}

async function check() {
  const older = app.openConversation('older');
  const newer = app.openConversation('newer');
  resolve('newer', 'knowledge');
  await newer;
  resolve('older', 'ossie');
  await older;
  assert.deepEqual(app.state(), ['newer', 'knowledge', 'newer']);

  const late = app.openConversation('late');
  app.startNew();
  resolve('late', 'ossie');
  await late;
  assert.deepEqual(app.state(), [null, 'knowledge', '数据查询']);
}
check().catch(error => { console.error(error); process.exitCode = 1; });
"""


def test_较早打开的历史不能覆盖后续操作(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("这台机器没装 node")
    script = tmp_path / "history.js"
    script.write_text(
        "const source = " + json.dumps(_inline_script()) + ";\n" + _HISTORY_PROBE, encoding="utf-8",
    )
    result = subprocess.run(
        [node, str(script)], capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
