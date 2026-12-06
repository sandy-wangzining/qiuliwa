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
  'let catalogState = "ready", lastHistoryMessage = null, historyReplayNote = null;',
  'const refreshHistoryReplayNote = () => {};',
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


CONDITIONS = ROOT / "static" / "conditions.js"

#: R6：打开旧历史时，只有**足够复跑**的条件才显示编辑器。
#: 功能引入前的单表轮只有筛选原话、没有 plan，必须提示「不能一键复跑」；
#: 多表轮的分组与关联由卡片定义，无 plan 也能复跑，不能误报。
#: 目录加载中 / 加载失败时还不能判断多表与否，必须显示目录的真实状态，
#: 不能把「暂时判不出来」说成「条件丢了」；重试成功后按真实结果更新。
_CONDITIONS_HISTORY_PROBE = r"""
const assert = require('node:assert/strict');
function grab(source, name) {
  const pattern = new RegExp('(?:^|\\n)(?:async )?function ' + name + '\\([\\s\\S]*?\\n\\}', 'm');
  const match = source.match(pattern);
  if (!match) throw new Error('missing function ' + name);
  return match[0];
}

const children = [];
const fields = new Map();
function element(tag) {
  return {
    tagName: tag, className: '', id: '', textContent: '', innerHTML: '', hidden: false,
    value: '', open: false, dataset: {}, style: {}, onclick: null, oninput: null,
    classList: {toggle() {}},
    appendChild(node) { this.children.push(node); }, replaceChildren() {},
    removeAttribute() {}, setAttribute() {},
    querySelectorAll() { return []; },
    querySelector() { return element('button'); },
    remove() { const index = children.indexOf(this); if (index >= 0) children.splice(index, 1); },
    children: [],
  };
}
function field(id) {
  if (!fields.has(id)) fields.set(id, element('div'));
  return fields.get(id);
}
const inner = {
  _html: '',
  get innerHTML() { return this._html; },
  set innerHTML(value) { this._html = value; children.length = 0; },
  appendChild(node) { children.push(node); },
};
const document = {
  createElement(tag) { return element(tag); },
  querySelector() { return null; },
  body: {insertBefore() {}, firstChild: null},
};
const $ = id => field(id);

const build = new Function(
  'sourceIndex', 'sourceConditions', 'field', 'children', 'inner', 'document', '$', `
  let conversationId = null, queryMode = 'knowledge', selectionSeq = 0, inFlight = null;
  let confirmedConditions = null, catalogMetrics = [], queryReady = false;
  let catalogSeq = 0, catalogState = 'unknown';
  let lastHistoryMessage = null, historyReplayNote = null;
  const esc = String;
  const metricCategory = () => '其他指标';
  const apiError = async () => '';
  const updateComposer = () => {};
  const fillQuestion = () => {};
  const disposeCharts = () => {}, markActive = () => {}, setSidebarOpen = () => {},
        scrollDown = () => {}, setEmpty = () => {}, setSessionTitle = () => {};
  const setQueryMode = mode => { queryMode = mode; };
  const loadHistory = () => {};
  const addUser = () => {}, addAssistant = () => ({render() {}});
  const sentConditions = [];
  const send = conditions => { sentConditions.push(conditions); };
  const responses = {};
  let catalogRequest = null;
  const apiFetch = url => {
    if (url.startsWith('/api/catalog')) {
      return new Promise((resolve, reject) => { catalogRequest = {resolve, reject}; });
    }
    return Promise.resolve({json: async () => responses[url.split('/').pop()]});
  };
  ${grab(conditionsSource, 'conditionMetric')}
  ${grab(conditionsSource, 'fillConditionDimensions')}
  ${grab(conditionsSource, 'setConfirmedConditions')}
  ${grab(indexSource, 'refreshHistoryReplayNote')}
  ${grab(indexSource, 'acceptTerminalConditions')}
  ${grab(indexSource, 'openConversation')}
  ${grab(indexSource, 'loadCatalog')}
  return {
    openConversation, loadCatalog, setConfirmedConditions, acceptTerminalConditions,
    seq() { return selectionSeq; },
    respond(id, data) { responses[id] = data; },
    setCatalog(metrics) { catalogMetrics = metrics; },
    resolveCatalog(data) { catalogRequest.resolve({json: async () => data}); catalogRequest = null; },
    rejectCatalog(error) { catalogRequest.reject(error); catalogRequest = null; },
    editorHidden() { return field('conditionEditor').hidden; },
    notes() { return children.filter(node => node.id === 'historyReplayNote'); },
    noteText() {
      const note = children.find(node => node.id === 'historyReplayNote');
      return note ? note.textContent : '';
    },
    sentConditions() { return sentConditions; },
  };
`);

function message(extra) {
  return Object.assign({question: '旧问题', ok: true, message: '结果', sql: '', chart: null,
    queries: [], meta: {}, is_followup: false}, extra);
}
function history(id, messages, mode = 'knowledge') {
  return {found: true, id, title: id, query_mode: mode, messages};
}
function catalog(metrics, mode = 'knowledge') {
  return {query_mode: mode, query_ready: true, datasource: 'fixture', metrics};
}
const SINGLE = {metric: 'payment_amount', label: '支付金额', definition: '', multi_table: false};
const MULTI = {metric: 'refund_rate', label: '退款率', definition: '', multi_table: true};

const app = build(indexSource, conditionsSource, field, children, inner, document, $);

async function check() {
  // -1) 目录还没开始加载（unknown）：显示未加载状态，不能误报条件丢失。
  app.respond('old-multi-unknown', history('old-multi-unknown', [message({
    query_conditions: {metric: 'refund_rate', time: '2026-09-25', filters: [], plan: null},
  })]));
  await app.openConversation('old-multi-unknown');
  assert.equal(app.editorHidden(), true);
  assert.ok(app.noteText().includes('尚未加载'), '未知状态要如实显示：' + app.noteText());
  assert.ok(!app.noteText().includes('没有保存完整的查询条件'),
    '目录未知时不能误报条件丢失：' + app.noteText());

  // 0) 目录先正常加载一次，进入 ready 状态。
  const initial = app.loadCatalog();
  app.resolveCatalog(catalog([SINGLE, MULTI]));
  await initial;

  // 1) 旧单表轮：intent 还原出条件但没有 plan（功能引入前的有效记录）→ 不能一键复跑。
  app.respond('old-single', history('old-single', [message({
    query_conditions: {metric: 'payment_amount', time: '2026-09-25',
      filters: ['产品=haven'], plan: null},
  })]));
  await app.openConversation('old-single');
  assert.equal(app.editorHidden(), true, '缺 plan 的单表条件不该显示编辑器');
  assert.equal(app.notes().length, 1, '缺 plan 的旧单表轮要提示不能一键复跑');

  // 2) 多表轮：没有 plan 是合法语义（分组与关联由卡片定义）→ 可编辑、不提示。
  app.setCatalog([MULTI]);
  app.respond('old-multi', history('old-multi', [message({
    query_conditions: {metric: 'refund_rate', time: '2026-09-25', filters: [], plan: null},
  })]));
  await app.openConversation('old-multi');
  assert.equal(app.editorHidden(), false, '多表轮无 plan 也要能按条件复跑');
  assert.equal(app.notes().length, 0, '多表轮不能误报不可复跑');

  // 3) 现代单表结构化条件（有 plan）→ 可编辑、不提示。
  app.setCatalog([SINGLE]);
  app.respond('new-single', history('new-single', [message({
    query_conditions: {metric: 'payment_amount', time: '2026-09-25', filters: [],
      plan: {filters: [], having: [], order_by: 'metric', descending: null, limit: null}},
  })]));
  await app.openConversation('new-single');
  assert.equal(app.editorHidden(), false, '有 plan 的单表条件应可编辑');
  assert.equal(app.notes().length, 0, '可复跑的轮次不该提示');

  // 4) 完全恢复不出条件（conditions_lost）→ 仍要提示。
  app.respond('lost', history('lost', [message({query_conditions: null, conditions_lost: true})]));
  await app.openConversation('lost');
  assert.equal(app.editorHidden(), true);
  assert.equal(app.notes().length, 1, 'conditions_lost 的提示不能丢');

  // 5) 目录加载中打开「无 plan 的多表轮」：判不出多表，不能断言条件丢了。
  const loading = app.loadCatalog();
  app.respond('old-multi-wait', history('old-multi-wait', [message({
    query_conditions: {metric: 'refund_rate', time: '2026-09-25', filters: [], plan: null},
  })]));
  await app.openConversation('old-multi-wait');
  assert.equal(app.editorHidden(), true, '目录未就绪时编辑器先隐藏');
  assert.ok(app.noteText().includes('目录'), '目录加载中要显示真实状态：' + app.noteText());
  assert.ok(!app.noteText().includes('没有保存完整的查询条件'),
    '目录没加载完不能误报条件丢失：' + app.noteText());
  app.resolveCatalog(catalog([MULTI]));
  await loading;
  assert.equal(app.editorHidden(), false, '目录回来后多表条件应恢复可编辑');
  assert.equal(app.notes().length, 0, '目录回来后要撤回临时提示');

  // 6) 目录加载失败：显示失败/重试状态，同样不能误报条件丢失。
  const failing = app.loadCatalog();
  app.respond('old-multi-fail', history('old-multi-fail', [message({
    query_conditions: {metric: 'refund_rate', time: '2026-09-25', filters: [], plan: null},
  })]));
  await app.openConversation('old-multi-fail');
  app.rejectCatalog(new TypeError('offline'));
  await failing;
  assert.equal(app.editorHidden(), true);
  assert.ok(app.noteText().includes('加载失败'), '目录失败要显示重试状态：' + app.noteText());
  assert.ok(!app.noteText().includes('没有保存完整的查询条件'),
    '目录失败不能误报条件丢失：' + app.noteText());

  // 7) 重试成功：按真实 multi_table 恢复编辑并撤回提示。
  const retry = app.loadCatalog();
  app.resolveCatalog(catalog([MULTI]));
  await retry;
  assert.equal(app.editorHidden(), false, '重试成功后多表条件可编辑');
  assert.equal(app.notes().length, 0, '重试成功后临时提示要撤回');

  // 8) 真正恢复不出条件的历史，目录加载中也要提示条件丢失。
  const loadingLost = app.loadCatalog();
  app.respond('lost-wait', history('lost-wait', [message({
    query_conditions: null, conditions_lost: true,
  })]));
  await app.openConversation('lost-wait');
  assert.ok(app.noteText().includes('没有保存完整的查询条件'),
    'conditions_lost 不能被目录状态盖掉：' + app.noteText());
  app.resolveCatalog(catalog([SINGLE]));
  await loadingLost;
  assert.ok(app.noteText().includes('没有保存完整的查询条件'), '目录就绪后仍应提示丢失');

  // 9) 跨模式打开历史：目录请求由 openConversation 自己发起，等待期间不误报。
  app.respond('old-multi-cross', history('old-multi-cross', [message({
    query_conditions: {metric: 'refund_rate', time: '2026-09-25', filters: [], plan: null},
  })], 'ossie'));
  await app.openConversation('old-multi-cross');
  assert.equal(app.editorHidden(), true, '跨模式目录未到时编辑器先隐藏');
  assert.ok(app.noteText().includes('正在加载'), '跨模式加载中要显示真实状态：' + app.noteText());
  assert.ok(!app.noteText().includes('没有保存完整的查询条件'),
    '跨模式目录等待时不能误报条件丢失：' + app.noteText());
  app.resolveCatalog(catalog([MULTI], 'ossie'));
  await new Promise(resolve => setTimeout(resolve, 0));
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(app.editorHidden(), false, '跨模式目录回来后多表条件可编辑');
  assert.equal(app.notes().length, 0, '跨模式目录回来后临时提示要撤回');

  // 10) 目录就绪、但当前语义包已不再提供历史指标：条件本身是完整的，
  //     要说「目录不再提供该指标」，不能笼统说成「没有保存完整的查询条件」。
  app.respond('old-multi-gone', history('old-multi-gone', [message({
    query_conditions: {metric: 'refund_rate', time: '2026-09-25', filters: [], plan: null},
  })]));
  await app.openConversation('old-multi-gone');   // query_mode 回到 knowledge，触发目录请求
  app.resolveCatalog(catalog([SINGLE], 'knowledge'));
  await new Promise(resolve => setTimeout(resolve, 0));
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(app.editorHidden(), true, '目录缺历史指标时编辑器不该显示');
  assert.ok(app.noteText().includes('已经没有'), '要说明目录不再提供该指标：' + app.noteText());
  assert.ok(!app.noteText().includes('没有保存完整的查询条件'),
    '条件并未丢失，不能误报：' + app.noteText());

  // 11) 目录重试/切换后指标回来：条件恢复可编辑，提示撤回。
  const restore = app.loadCatalog();
  app.resolveCatalog(catalog([MULTI]));
  await restore;
  assert.equal(app.editorHidden(), false, '指标回来后多表条件恢复可编辑');
  assert.equal(app.notes().length, 0, '指标回来后提示要撤回');

  // 12) 同一轮历史在目录 ready 且含该指标时可编辑；重新加载成缺该指标的目录后
  //     必须转为「目录不再提供」，不能把完整条件说成「没有保存完整」。
  app.respond('old-multi-reload', history('old-multi-reload', [message({
    query_conditions: {metric: 'refund_rate', time: '2026-09-25', filters: [], plan: null},
  })]));
  await app.openConversation('old-multi-reload');
  assert.equal(app.editorHidden(), false, '目录含该指标时先恢复编辑');
  const gone = app.loadCatalog();
  app.resolveCatalog(catalog([SINGLE]));
  await gone;
  assert.equal(app.editorHidden(), true, '重新加载后目录缺指标，编辑器要隐藏');
  assert.ok(app.noteText().includes('已经没有'), '要说明目录不再提供该指标：' + app.noteText());
  assert.ok(!app.noteText().includes('没有保存完整的查询条件'),
    '条件并未丢失，不能误报：' + app.noteText());

  // 13) 从旧历史进入新查询：同一会话收到新的有效终局并写入 query_conditions 后，
  //     旧历史那轮「不能一键复跑」的提示必须同步撤掉（编辑器已可用）。
  app.setCatalog([SINGLE]);
  app.respond('old-then-new', history('old-then-new', [message({
    query_conditions: {metric: 'payment_amount', time: '2026-09-25',
      filters: ['产品=haven'], plan: null},
  })]));
  await app.openConversation('old-then-new');
  assert.equal(app.notes().length, 1, '缺 plan 的旧单表轮先提示不能复跑');
  app.setConfirmedConditions({metric: 'payment_amount', time: '2026-09-25',
    dimensions: [], filters: [], plan: {filters: [], having: [], order_by: 'metric',
      descending: null, limit: null}});
  app.acceptTerminalConditions({metric: 'payment_amount', time: '2026-09-25',
    filters: [], plan: {filters: [], having: [], order_by: 'metric', descending: null, limit: null}},
    app.seq());
  assert.equal(app.notes().length, 0, '新终局带回条件后要撤掉旧提示');
  assert.equal(app.editorHidden(), false, '新终局的条件应让编辑器可用');

  // 14) 重新打开旧历史：旧提示应当重新出现（不是被永久清掉）。
  await app.openConversation('old-then-new');
  assert.equal(app.notes().length, 1, '重新打开旧历史要恢复不能复跑的提示');

  // 15) 切换会话后，旧 SSE 终局不能清掉当前会话的提示。
  const staleSeq = app.seq();
  app.respond('switched-old', history('switched-old', [message({
    query_conditions: {metric: 'payment_amount', time: '2026-09-25',
      filters: ['产品=haven'], plan: null},
  })]));
  await app.openConversation('switched-old');
  assert.equal(app.notes().length, 1);
  app.acceptTerminalConditions({metric: 'payment_amount', time: '2026-09-25',
    filters: [], plan: {filters: [], having: [], order_by: 'metric', descending: null, limit: null}},
    staleSeq);
  assert.equal(app.notes().length, 1, '旧 SSE 终局不能清掉所选另一会话的提示');

  // 16) 没有条件的终局（失败/知识回答）不能清掉旧提示。
  const currentSeq = app.seq();
  app.setConfirmedConditions(null);
  await app.openConversation('switched-old');
  app.acceptTerminalConditions(null, currentSeq);
  assert.equal(app.notes().length, 1, '没有 query_conditions 的终局不该清提示');

  // 17) 历史轮带 resolved_time、时间词是「昨天」：只给「按原日期重查」，
  //     把滚动时间词钉回当时实际统计的那一天；点击后按原日期发起重查。
  app.setCatalog([MULTI]);
  app.respond('pinned', history('pinned', [message({
    query_conditions: {metric: 'refund_rate', time: '昨天', filters: [], plan: null},
    resolved_time: '2026-09-25',
  })]));
  await app.openConversation('pinned');
  assert.equal(app.notes().length, 1, '有 resolved_time 的可复跑轮要显示重查动作');
  const pinnedNote = children.find(node => node.id === 'historyReplayNote');
  const pinnedRow = pinnedNote.children.find(node => node.className === 'hist-actions');
  const pinnedLabels = pinnedRow.children.map(btn => btn.textContent);
  assert.deepEqual(pinnedLabels, ['按原日期重查'], '「昨天」轮只提供按原日期重查');
  assert.ok(pinnedRow.children[0].title.includes('2026-09-25'), '按钮要说明钉回的实际日期');
  pinnedRow.children[0].onclick();
  assert.equal(app.sentConditions().length, 1, '点击重查要发起一次请求');
  assert.equal(app.sentConditions()[0].time, '2026-09-25', '按原日期重查要钉回实际日期');
  assert.equal(app.sentConditions()[0].metric, 'refund_rate', '重查要保留原指标');

  // 18) 历史轮带 resolved_time、时间词是绝对日期：resolved_time 与时间表达式
  //     相同（真实绝对日期轮就是这样），没有跨天漂移——不挂任何动作，
  //     时间直接在编辑器里改；绝不能给「按今天更新」把绝对日期改成昨天。
  app.respond('abs-date', history('abs-date', [message({
    query_conditions: {metric: 'refund_rate', time: '2026-09-20', filters: [], plan: null},
    resolved_time: '2026-09-20',
  })]));
  await app.openConversation('abs-date');
  assert.equal(app.notes().length, 0, '绝对日期轮没有漂移，不该挂重查动作');

  // 19) 历史轮没有 resolved_time（滚动时间词没被解析过）：不加动作按钮，
  //     时间直接在编辑器里改，不额外打扰。
  app.respond('no-actions', history('no-actions', [message({
    query_conditions: {metric: 'refund_rate', time: '昨天', filters: [], plan: null},
  })]));
  await app.openConversation('no-actions');
  assert.equal(app.notes().length, 0, '没有 resolved_time 的轮次不该挂重查按钮');

  // 20) 区间轮（近7天）带 resolved_time 完整区间：两个动作都在——按原日期
  //     重查钉回完整区间（周口径，不是收窄成单日），按今天更新重发原始
  //     滚动时间词让后端按今天的日历重解。
  app.respond('week-range', history('week-range', [message({
    query_conditions: {metric: 'refund_rate', time: '近7天', filters: [], plan: null},
    resolved_time: '2026-09-19 到 2026-09-25',
  })]));
  await app.openConversation('week-range');
  assert.equal(app.notes().length, 1, '区间轮带 resolved_time 要显示重查动作');
  const weekNote = children.find(node => node.id === 'historyReplayNote');
  const weekRow = weekNote.children.find(node => node.className === 'hist-actions');
  assert.deepEqual(weekRow.children.map(btn => btn.textContent),
    ['按原日期重查', '按今天更新'], '区间轮两个动作都要提供');
  assert.ok(weekRow.children[0].title.includes('2026-09-19 到 2026-09-25'),
    '按原日期重查要说明钉回的完整区间：' + weekRow.children[0].title);
  const weekSentBefore = app.sentConditions().length;
  weekRow.children[0].onclick();
  assert.equal(app.sentConditions().length, weekSentBefore + 1, '点击按原日期重查要发起一次请求');
  assert.equal(app.sentConditions()[weekSentBefore].time, '2026-09-19 到 2026-09-25',
    '按原日期重查要钉回完整区间，不是收窄成单日');
  weekRow.children[1].onclick();
  assert.equal(app.sentConditions().length, weekSentBefore + 2, '点击按今天更新要发起一次请求');
  assert.equal(app.sentConditions()[weekSentBefore + 1].time, '近7天',
    '按今天更新要重发原始滚动时间词按今天日历重解');
}
check().catch(error => { console.error(error); process.exitCode = 1; });
"""


def test_旧单表历史缺plan时提示不能一键复跑(tmp_path):
    """R6：历史条件能还原但没有结构化 plan 时，编辑器是隐藏的——必须说明原因。

    第 3 轮只对 `conditions_lost=true` 显示提示；功能引入前的单表轮由 intent 还原出
    `plan=null` 的条件，接口返回 `conditions_lost=false`，于是页面上编辑器悄悄消失，
    用户不知道这一轮为什么不能改条件复跑。多表轮没有 plan 是合法语义，不能误报。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("这台机器没装 node")
    script = tmp_path / "conditions_history.js"
    script.write_text(
        "const indexSource = " + json.dumps(_inline_script()) + ";\n"
        + "const conditionsSource = " + json.dumps(CONDITIONS.read_text(encoding="utf-8")) + ";\n"
        + _CONDITIONS_HISTORY_PROBE,
        encoding="utf-8",
    )
    result = subprocess.run(
        [node, str(script)], capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr


#: D.2 条件编辑器按多表产品卡能力受限：粒度只开放日 / 周 / 月，汇总筛选收起，
#: 产品筛选只给等值与 in；无业务分组时条件条显示「按日」而不是「汇总」。
_CONDITIONS_PRODUCT_PROBE = r"""
const assert = require('node:assert/strict');
function grab(source, name) {
  const pattern = new RegExp('(?:^|\\n)(?:async )?function ' + name + '\\([\\s\\S]*?\\n\\}', 'm');
  const match = source.match(pattern);
  if (!match) throw new Error('missing function ' + name);
  return match[0];
}
function element(tag) {
  return {
    tagName: (tag || 'div').toUpperCase(), className: '', id: '', textContent: '', innerHTML: '',
    hidden: false, value: '', open: false, dataset: {}, style: {}, onclick: null, onchange: null,
    children: [], selectedOptions: [], options: [],
    classList: {toggle() {}},
    appendChild(node) { this.children.push(node); },
    removeAttribute() {}, setAttribute() {},
    querySelectorAll() { return []; },
    querySelector() { return element('button'); },
    remove() {},
  };
}
const children = [];
const fields = new Map();
function field(id) {
  if (!fields.has(id)) fields.set(id, element('div'));
  return fields.get(id);
}
const document = {
  createElement(tag) { return element(tag); },
  querySelector() { return null; },
  body: {insertBefore() {}, firstChild: null},
};
const $ = id => field(id);
const build = new Function('sourceConditions', 'field', 'children', 'document', '$', `
  let catalogMetrics = [], catalogState = 'unknown';
  const esc = String;
  const updateComposer = () => {};
  ${grab(conditionsSource, 'conditionMetric')}
  ${grab(conditionsSource, 'conditionOptions')}
  ${grab(conditionsSource, 'fillConditionDimensions')}
  ${grab(conditionsSource, 'addConditionFilter')}
  ${grab(conditionsSource, 'setConfirmedConditions')}
  return {setCatalog: metrics => { catalogMetrics = metrics; }, setConfirmedConditions,
          fillConditionDimensions, addConditionFilter};
`);
const app = build(conditionsSource, field, children, document, $);
const PLAN = {filters: [], having: [], order_by: 'metric', descending: null, limit: null};
const PRODUCT = {metric: 'refund_rate', label: '退款率', multi_table: true,
  time_grains: ['天', '周', '月'], filter_ops: ['=', 'in'], allow_having: false,
  filter_options: [{name: 'app_name', label: '产品', type: 'string'}], dimension_options: []};
const SINGLE = {metric: 'payment_amount', label: '支付金额', multi_table: false};
app.setCatalog([PRODUCT, SINGLE]);

// 无业务分组的旧多表条件：条件条显示「按日」，不能显示成「汇总」。
app.setConfirmedConditions({metric: 'refund_rate', time: '2026-09-25', dimensions: [], plan: PLAN});
const daily = field('conditionSummary').textContent;
assert.ok(daily.includes('按日'), '多表无分组要显示按日：' + daily);
assert.ok(!daily.includes('汇总'), '多表无分组不能显示汇总：' + daily);

// 产品分组在条件条里显示成「产品」。
app.setConfirmedConditions({metric: 'refund_rate', time: '2026-09-25', dimensions: ['app_name'], plan: PLAN});
assert.ok(field('conditionSummary').textContent.includes('产品'));

// 粒度控件只开放日 / 周 / 月。
app.setConfirmedConditions({metric: 'refund_rate', time: '2026-09-25', dimensions: [], plan: PLAN});
const dims = field('conditionDimensions').innerHTML;
for (const grain of ['按天', '按周', '按月']) {
  assert.ok(dims.includes(grain), '缺 ' + grain + '：' + dims);
}
assert.ok(!dims.includes('按季'), '产品卡不该开放季粒度：' + dims);
assert.ok(!dims.includes('按年'), '产品卡不该开放年粒度：' + dims);

// 单表卡不受限：无分组显示「汇总」，粒度完整。
app.setConfirmedConditions({metric: 'payment_amount', time: '2026-09-25', dimensions: [], plan: PLAN});
assert.ok(field('conditionSummary').textContent.includes('汇总'));
app.fillConditionDimensions([]);
const singleDims = field('conditionDimensions').innerHTML;
assert.ok(singleDims.includes('按季') && singleDims.includes('按年'), singleDims);

// 筛选控件：多表产品卡收起汇总范围、操作符只剩 = / in。
$('conditionMetric').value = 'refund_rate';
app.addConditionFilter();
const filtersField = field('conditionFilters');
assert.equal(filtersField.children.length, 1, '应生成一条筛选行');
const rowHtml = filtersField.children[0].innerHTML;
assert.ok(rowHtml.includes('type="hidden"'), '产品卡不应提供汇总范围选择：' + rowHtml);
assert.ok(!rowHtml.includes('aggregate'), '产品卡不应提供汇总范围选择：' + rowHtml);
assert.ok(rowHtml.includes('value="in"'), '产品卡应保留 in 操作符：' + rowHtml);
assert.ok(!rowHtml.includes('value="!="'), '产品卡不应提供 != 操作符：' + rowHtml);
assert.ok(!rowHtml.includes('value="like"'), '产品卡不应提供 like 操作符：' + rowHtml);

// 单表卡仍提供汇总范围与完整操作符。
$('conditionMetric').value = 'payment_amount';
app.addConditionFilter();
assert.equal(filtersField.children.length, 2);
const singleRowHtml = filtersField.children[1].innerHTML;
assert.ok(singleRowHtml.includes('aggregate'), '单表卡要保留汇总值条件：' + singleRowHtml);
assert.ok(singleRowHtml.includes('value="like"'), '单表卡要保留完整操作符：' + singleRowHtml);
"""


def test_条件编辑器按多表产品卡能力受限(tmp_path):
    """D.2 前端控件：产品卡只开放日 / 周 / 月，收起汇总筛选与多余操作符，
    无业务分组时条件条显示「按日」；单表卡不受影响。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("这台机器没装 node")
    script = tmp_path / "conditions_product.js"
    script.write_text(
        "const conditionsSource = " + json.dumps(CONDITIONS.read_text(encoding="utf-8")) + ";\n"
        + _CONDITIONS_PRODUCT_PROBE,
        encoding="utf-8",
    )
    result = subprocess.run(
        [node, str(script)], capture_output=True, encoding="utf-8", errors="replace",
        timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
