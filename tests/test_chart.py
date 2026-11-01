"""图表：option 是模型出的，所以它进 HTML 前必须过一遍代码。

这个模块以前一条测试都没有，几个真实问题因此活了下来：
  1. option 里的字符串（模型写的标题、**数据里的渠道名**）直接拼进 <script>，
     带 `</script>` 就能提前闭合脚本块——图表页落在公开的 /output/ 下
  2. 结果超过 200 行时，只画前 200 行却对外说"共 200 行"，图和明细表两套口径
  3. 校验只比点数不比数值——长度对、数全是自己编的 series 一路画到用户面前，
     图上每个数字都和查出来的对不上，而用户最容易相信图
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from src.chart import (
    _find_html_payload,
    _CHART_ROW_LIMIT,
    _json_for_script,
    make_option,
    render_html,
    render_meta,
    validate_option,
)
from src.llm import LLMError
from src.models import QueryResult


class _StubLLM:
    """按顺序吐出准备好的回复，并记下每次的 prompt。"""

    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        return self.replies.pop(0)


@pytest.mark.parametrize("scope", ["", "personal-folder"])
def test_artifact_script_resolves_to_static_for_each_directory_depth(tmp_path, monkeypatch, scope):
    import re
    from urllib.parse import urljoin

    from src import chart

    monkeypatch.setattr(chart, "OUTPUT_DIR", tmp_path)
    path = render_html("test", {}, "", "", tmp_path / scope / "chart.html")
    script = re.search(r'<script src="([^"]+)"', path.read_text(encoding="utf-8")).group(1)
    url = f"http://localhost/output/{scope + '/' if scope else ''}chart.html"
    assert urljoin(url, script) == "http://localhost/static/echarts.min.js"


def _result(rows: int, columns: list[str] | None = None) -> QueryResult:
    columns = columns or ["channel", "ug_spend"]
    data = [[f"c{i}", float(i)] for i in range(rows)]
    return QueryResult(
        sql="SELECT channel, sum(spend) FROM t WHERE pt = '20260925'",
        table="sitindw.dws_ug_level_stat_di",
        partition="pt = '20260925'",
        columns=columns,
        rows=data,
        row_count=rows,
    )


def _card():
    class Card:
        definition = "当日广告投放花费"
        upstream = "三渠道广告 API 明细按日汇总"
        refresh = "每日产出 T-1"

    return Card()


# ---------------------------------------------------------------------------
# option 进 HTML 的转义：这是一条 XSS 边界
# ---------------------------------------------------------------------------


def test_option_里的小于号不会提前闭合脚本块():
    """`</script>` 出现在标题里（模型写的）或渠道名里（数据来的）都不能 breakout。"""
    payload = {"title": {"text": "</script><img src=x onerror=alert(1)>"}}
    js = _json_for_script(payload)

    assert "</script>" not in js
    assert "<" not in js and ">" not in js, "尖括号必须转成 \\u003c 形式"
    # 转义后仍然是合法 JSON，语义不变
    import json

    assert json.loads(js) == payload


def test_渲染出的_html_里没有裸的_script_闭合标签(tmp_path):
    option = {"title": {"text": "x</script><script>alert(1)</script>"}, "series": []}
    out = render_html("t", option, "a", "<p>m</p>", tmp_path / "chart.html")

    html_text = out.read_text(encoding="utf-8")
    # 模板自己有 2 个 </script>（echarts 引入 + 脚本块），不能更多
    assert html_text.count("</script>") == 2
    # 注入的那一段必须被转义成 `\u003c/script\u003e`——不转的话它会把脚本块提前闭合，
    # 后面那半截就当成 JS 执行了。上面那行的 2 个 `</script>` 是模板自己的。
    assert "\\u003c/script" in html_text, "注入的 </script> 没被转义"


# ---------------------------------------------------------------------------
# option 校验：画的点数和数值都必须来自查询结果
# ---------------------------------------------------------------------------


def _sample(**columns) -> list[dict]:
    """make_option 送进 prompt 的那份样本（列名 → 值）——数值校验拿它当基准。"""
    return [dict(zip(columns, row, strict=False)) for row in zip(*columns.values(), strict=False)]


def test_数据点数对不上要拦下():
    reason = validate_option({"series": [{"data": [1, 2, 3]}]}, 5)
    assert "3" in reason and "5" in reason


def test_x轴刻度对不上也要拦下():
    option = {"series": [{"data": [1, 2]}], "xAxis": {"data": ["a", "b", "c"]}}
    assert "xAxis" in validate_option(option, 2)


def test_数值编造的_series_要拦下():
    """长度对、值全编——最危险的一种：图看着完全正常，每个数都和查出来的对不上。"""
    sample = _sample(channel=["sitin", "haven", "romi"], ug_spend=[10.0, 20.0, 30.0])

    reason = validate_option({"series": [{"type": "bar", "data": [100.0, 200.0, 300.0]}]}, 3, sample=sample)

    assert reason, "编的数必须拦下"
    assert "第 1 个点" in reason, "要说清是第几个点"
    assert "100.0" in reason and "10.0" in reason, "要说清实际值和期望值"


def test_只改其中一个点也要拦下():
    """逐点比对的意义：只比长度的话，这种图会一路画到用户面前。"""
    sample = _sample(channel=["sitin", "haven", "romi"], ug_spend=[10.0, 20.0, 30.0])

    reason = validate_option({"series": [{"type": "bar", "data": [10.0, 999.0, 30.0]}]}, 3, sample=sample)

    assert "第 2 个点" in reason and "999.0" in reason and "20.0" in reason


def test_数值正确就放行():
    sample = _sample(channel=["sitin", "haven", "romi"], ug_spend=[10.0, 20.0, 30.0])
    option = {"series": [{"type": "bar", "data": [10.0, 20.0, 30.0]}]}
    assert validate_option(option, 3, sample=sample) == ""


def test_浮点表示差异放行_截成整数不放行():
    """Decimal → JSON（default=str）→ 模型照抄回来，中间隔着字符串和浮点两跳，
    少抄两位小数也只是表示差异。**但截成整数已经是另一个数了**——
    这个项目的金额是 DECIMAL(19,4)，容差宽到"分"这一级就等于放行静默错数。"""
    sample = _sample(channel=["a", "b"], amount=[Decimal("4233.8536"), Decimal("0.0212345678")])

    # 字符串形态：Decimal 在 prompt 里本来就是 `"4233.8536"`
    assert validate_option({"series": [{"data": ["4233.8536", "0.0212345678"]}]}, 2, sample=sample) == ""
    # 浮点形态
    assert validate_option({"series": [{"data": [4233.8536, 0.0212345678]}]}, 2, sample=sample) == ""
    # 少抄两位小数：相对差 8.5e-7，还在 1e-6 里
    assert validate_option({"series": [{"data": [4233.85, 0.0212345678]}]}, 2, sample=sample) == ""
    # 截成整数：相对差 2e-4，那是编的
    assert validate_option({"series": [{"data": [4233, 0.0212345678]}]}, 2, sample=sample)


def test_空值不能用_0_顶替():
    """结果里是 NULL 时模型爱写 0——0 会被读成"这个值就是 0"，
    而分母为 0 的比率真实含义是"算不出来"。interpret 对同一种情况也是这个态度
    （报"全是空值"，不顺手回一个 0）。反向同理：结果是 0 就不能写成空。"""
    sample = _sample(channel=["sitin", "haven"], refund_rate=[None, 0.5])
    assert validate_option({"series": [{"data": [None, 0.5]}]}, 2, sample=sample) == ""
    reason = validate_option({"series": [{"data": [0, 0.5]}]}, 2, sample=sample)
    assert reason and "null" in reason

    sample_zero = _sample(channel=["sitin", "haven"], refund_rate=[0.0, 0.5])
    assert validate_option({"series": [{"data": [None, 0.5]}]}, 2, sample=sample_zero)


def test_整列都是空的度量列不算编数():
    """分母为 0 的比率整列都是 null，模型**照抄 null** 是完全正确的，不能判成编数。

    知识库自己写着这是设计行为（`knowledge/metrics/sitin.md`：分母为 0 时结果是
    null，不是 0；`nullif(...)` 的 CTR 同理）。以前这种列被 `_numeric_columns`
    排除出候选，于是**正确的那版图反而被拦**：回灌重写 → 3 次耗尽 → 图没了，
    那 3 次 LLM 调用也白花。

    反向仍要守住：结果里**有值**却整条画空（画空了）、整列 null 却写成 0
    （把"算不出来"说成 0），都还要拦。
    """
    all_null = _sample(channel=["sitin", "haven"], refund_rate=[None, None])
    assert validate_option({"series": [{"data": [None, None]}]}, 2, sample=all_null) == ""

    has_values = _sample(channel=["sitin", "haven"], refund_rate=[0.1, 0.2])
    assert validate_option({"series": [{"data": [None, None]}]}, 2, sample=has_values)

    reason = validate_option({"series": [{"data": [0, 0]}]}, 2, sample=all_null)
    assert reason and "null" in reason


def test_饼图的_name_和_value_都要来自结果():
    sample = _sample(channel=["sitin", "haven"], ug_spend=[10.0, 20.0])
    ok = {
        "series": [
            {"type": "pie", "data": [{"name": "sitin", "value": 10.0}, {"name": "haven", "value": 20.0}]}
        ]
    }
    assert validate_option(ok, 2, sample=sample) == ""

    # value 编的
    bad_value = {
        "series": [
            {"type": "pie", "data": [{"name": "sitin", "value": 50.0}, {"name": "haven", "value": 20.0}]}
        ]
    }
    assert validate_option(bad_value, 2, sample=sample)

    # name 编的：图例上写着"华东"，那一行却是 sitin。用户读饼图读的就是这个标签
    bad_name = {
        "series": [
            {"type": "pie", "data": [{"name": "华东", "value": 10.0}, {"name": "haven", "value": 20.0}]}
        ]
    }
    reason = validate_option(bad_name, 2, sample=sample)
    assert "name" in reason and "华东" in reason


def test_多_series_各自对一列():
    """多表卡片的结果里不止一个数值列（退款率会带出分子分母），一个 series 对一列。"""
    sample = _sample(stat_month=[202607, 202608], payment_amount=[100.0, 200.0], refund=[10.0, 20.0])
    ok = {
        "series": [
            {"name": "payment_amount", "data": [100.0, 200.0]},
            {"name": "refund", "data": [10.0, 20.0]},
        ]
    }
    assert validate_option(ok, 2, sample=sample) == ""

    bad = {
        "series": [
            {"name": "payment_amount", "data": [100.0, 200.0]},
            {"name": "refund", "data": [1.0, 2.0]},
        ]
    }
    reason = validate_option(bad, 2, sample=sample)
    assert "refund" in reason, "报错要说清是哪一列对不上"


def test_时间粒度列不会被误当成要画的度量列():
    """按月/按天汇总时结果里会多出 stat_month 这种数值列，它该在 xAxis 上而不是 series 里。
    校验只要求"这一串点等于结果里的某一列"，不按列序硬认——否则这种合法图会被拦掉。"""
    sample = _sample(stat_month=[202607, 202608], payment_amount=[100.0, 200.0])
    option = {"series": [{"data": [100.0, 200.0]}], "xAxis": {"data": ["2026-07", "2026-08"]}}
    assert validate_option(option, 2, sample=sample) == ""


def test_成对写法的点也要比数值():
    """xAxis.type = 'time' 时模型常写 [[时间, 值]]，取出来比的是那个值。"""
    sample = _sample(stat_date=["2026-07-01", "2026-07-02"], payment_amount=[100.0, 200.0])
    ok = {"series": [{"data": [["2026-07-01", 100.0], ["2026-07-02", 200.0]]}]}
    assert validate_option(ok, 2, sample=sample) == ""
    assert validate_option({"series": [{"data": [[1, 100.0], [2, 999.0]]}]}, 2, sample=sample)


def test_没有样本时只做形状校验():
    """老签名还在用（pipeline 那条集成用例直接调它）。不传样本就只核结构，
    不能装作核过数值——所以要调用方显式把样本交进来。"""
    assert validate_option({"series": [{"data": [1, 2, 3]}]}, 3) == ""


def test_校验失败要带着第几个点和期望值回灌给模型():
    """错误信息是写给模型看的：说不清"第几个点、期望多少"，它改不回来。"""
    result = _result(3)
    llm = _StubLLM(
        [
            '{"series": [{"data": [7, 8, 9]}]}',  # 长度对、数全是编的
            '{"series": [{"data": [0.0, 1.0, 2.0]}]}',  # 照抄结果（ug_spend 是 0.0/1.0/2.0）
        ]
    )
    option = make_option("各渠道花费", result, llm, "m")

    assert option["series"][0]["data"] == [0.0, 1.0, 2.0]
    feedback = llm.prompts[-1]
    assert "【上次失败】" in feedback
    assert "第 1 个点" in feedback and "7" in feedback and "0.0" in feedback


def test_一直编数就出不了图():
    """宁可没有图，也不给一张数不对的图——连续失败后抛错，由调用方降级成"只给数据"。"""
    result = _result(2)
    llm = _StubLLM(['{"series": [{"data": [7, 8]}]}'] * 3)
    with pytest.raises(LLMError):
        make_option("各渠道花费", result, llm, "m")


# ---------------------------------------------------------------------------
# 截断：图只画前 N 行时，必须说出来
# ---------------------------------------------------------------------------


def test_超过样本上限时_prompt_要说明这是样本():
    result = _result(_CHART_ROW_LIMIT + 50)
    # 点数对了还不够——校验会逐点比数值，所以这里照抄前 200 行的 ug_spend（0.0…199.0）
    real = ", ".join(str(float(i)) for i in range(_CHART_ROW_LIMIT))
    llm = _StubLLM([f'{{"series": [{{"data": [{real}]}}]}}'])
    make_option("各渠道花费", result, llm, "m")

    prompt = llm.prompts[0]
    assert f"共 {result.row_count} 行" in prompt, "真实行数要告诉模型"
    assert f"前 {_CHART_ROW_LIMIT} 行样本" in prompt, "必须说明这是样本，不然它会当成全量"


def test_没超过上限时不说样本():
    result = _result(5)
    llm = _StubLLM(['{"series": [{"data": [0.0, 1.0, 2.0, 3.0, 4.0]}]}'])
    make_option("各渠道花费", result, llm, "m")
    assert "样本" not in llm.prompts[0]


def test_meta_里要写明图只画了前多少行():
    meta = render_meta(_card(), _result(500), "", "每日产出 T-1")
    assert f"图表只绘制结果的前 {_CHART_ROW_LIMIT} 行" in meta
    assert "500 行" in meta

    small = render_meta(_card(), _result(3), "", "")
    assert "图表只绘制" not in small


# ---------------------------------------------------------------------------
# meta：数字怎么来的要能追溯
# ---------------------------------------------------------------------------


def test_meta_带上口径与_sql():
    meta = render_meta(_card(), _result(3), "20260925 分区尚未产出，已回退到 20260924", "每日产出 T-1")

    assert "当日广告投放花费" in meta
    assert "SELECT channel" in meta
    assert "20260925 分区尚未产出" in meta, "分区回退必须出现在图表页上"


# ---------------------------------------------------------------------------
# option 里的 HTML：ECharts 的 formatter / link 是**吃 HTML** 的，
# 而图表页和主站同源——一段 `<img onerror=…>` 就能读到 localStorage 里的令牌。
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "option,where",
    [
        (
            {"series": [{"data": [10.0]}], "tooltip": {"formatter": "<img src=x onerror=alert(1)>"}},
            "tooltip.formatter",
        ),
        (
            {"series": [{"data": [10.0]}], "title": {"text": "<script>alert(1)</script>"}},
            "title.text",
        ),
        (
            {"series": [{"data": [10.0]}], "title": {"link": "javascript:alert(1)"}},
            "title.link",
        ),
        (
            {"series": [{"data": [10.0], "label": {"formatter": "<iframe src=//evil>"}}]},
            "series[0].label.formatter（嵌在数组里）",
        ),
    ],
)
def test_option_里的_html_要拦下(option, where):
    """正常排版一个尖括号都不需要，所以带标签的字符串整个拦掉。

    覆盖整棵子树而不是只盯 formatter：注入面不止那一个字段，
    而"只防我想到的那处"是这类修复最常见的失效方式。
    """
    reason = validate_option(option, 1)
    assert reason, f"{where} 里塞的 HTML 没被拦下"
    assert "HTML" in reason, reason


@pytest.mark.parametrize("formatter", ["{b}: {c}", "{b}<br/>{c}", "{value}%", "收入 < 1000"])
def test_正当的_formatter_不受影响(formatter):
    """`<br/>` 换行、`{b}`/`{c}` 占位符都是 ECharts 的正当用法，不许误拦。

    `收入 < 1000` 也放行：标签名要**紧贴**尖括号才算（`<a href` 命中、`< 1000` 不命中）。
    """
    sample = _sample(channel=["sitin"], ug_spend=[10.0])
    option = {"series": [{"data": [10.0]}], "tooltip": {"formatter": formatter}}
    assert validate_option(option, 1, sample=sample) == "", formatter


def test_渲染出的独立图表页仍然转义标题和正文(tmp_path):
    """独立页那一份（`render_html`）也要转义——同一个内容两个通道不能两种安全性。"""
    out = render_html(
        title="<img src=x onerror=alert(1)>",
        option={"series": [{"data": [1]}]},
        answer="<script>alert(2)</script>",
        meta_html="<p>口径</p>",
        out_path=tmp_path / "chart.html",
    )
    page = out.read_text(encoding="utf-8")
    assert "<img src=x" not in page, "标题里的标签没被转义"
    assert "<script>alert(2)</script>" not in page, "正文里的标签没被转义"


def test_option_不是_JSON_时也会重试():
    """模型吐的不是 JSON 时同样要重试。

    它和"校验没过"是**两条分支**（`extract_json` 抛错 vs `validate_option` 返回理由），
    只测后一条会漏掉前一条——而"多写一句解释""少半个括号"恰恰是最常见的两种形态。
    """
    llm = _StubLLM(["这是一段解释，不是 JSON", '{"series": [{"data": [0.0]}]}'])
    result = _result(1)  # 唯一的 ug_spend 是 0.0

    option = make_option("昨天的投放花费", result, llm, model="stub", measure_name="ug_spend")

    assert option is not None, "第二次给了合法 JSON，应该拿到 option"
    assert len(llm.prompts) == 2, "第一次解析失败后要带着错误重试"
    assert "【上次失败】" in llm.prompts[1], "要把错在哪告诉模型"


@pytest.mark.parametrize(
    "payload",
    [
        "<script>alert(1)</script>",
        "<img src=x onerror=alert(1)>",
        # 这三条是黑名单漏掉的**普通标签**：换一个标签就能绕过去
        "<b onmouseover=alert(1)>x</b>",
        "<marquee onstart=alert(1)>x</marquee>",
        "<details open ontoggle=alert(1)>x</details>",
        "<svg/onload=alert(1)>",
        # 编码过的标签照样会被 innerHTML 解码回标签
        "&#60;script&#62;alert(1)&#60;/script&#62;",
        "&lt;b&gt;",
        "javascript:alert(1)",
    ],
)
def test_图表里的_HTML_一律拦下(payload):
    """`tooltip.formatter` 这类字符串会被 ECharts 当 HTML 插进 DOM。

    而产物页与主站**同源**，令牌就在同源的 localStorage 里——一次 XSS 等于
    令牌泄露 + 全量数据可读。所以这里**用白名单**（只放行 ECharts formatter
    的换行 `<br/>`），黑名单永远缺一个标签：上面那三种普通标签实测都能绕过旧版。
    """
    # **直接问那个谓词**，别断言 validate_option"有个理由"——那可能是别的结构检查
    # （比如"series 必须是非空数组"）给的，HTML 那关放行了也照样为真（第一版就是这么写的，
    # 换成黑名单实现仍然全绿，等于没测）。
    assert _find_html_payload({"title": {"text": payload}}) != "", f"放行了：{payload}"


@pytest.mark.parametrize(
    "text",
    [
        "营收 < 100 万",  # 比较符号不是标签开头
        "第一行<br/>第二行",  # 唯一的白名单标签
        "{b}: {c} 万",  # ECharts 占位符
        "A & B 公司",
        "<3 天",
    ],
)
def test_正常文案和排版一个都不误伤(text):
    """白名单要宽松到"正常排版都能写"——否则模型改写几次才发现是护栏在挡。

    直接问那个谓词（`validate_option` 还有别的结构检查，拿它测会被"series 不能为空"
    之类的理由挡住，看不出到底是谁拦的）。
    """
    assert _find_html_payload({"title": {"text": text}}) == ""
