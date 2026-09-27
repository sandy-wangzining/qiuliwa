"""图表：option 是模型出的，所以它进 HTML 前必须过一遍代码。

这个模块以前一条测试都没有，两个真实问题因此活了下来：
  1. option 里的字符串（模型写的标题、**数据里的渠道名**）直接拼进 <script>，
     带 `</script>` 就能提前闭合脚本块——图表页落在公开的 /output/ 下
  2. 结果超过 200 行时，只画前 200 行却对外说"共 200 行"，图和明细表两套口径
"""

from __future__ import annotations

from src.chart import (
    _CHART_ROW_LIMIT,
    _json_for_script,
    make_option,
    render_html,
    render_meta,
    validate_option,
)
from src.models import QueryResult


class _StubLLM:
    """按顺序吐出准备好的回复，并记下每次的 prompt。"""

    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        self.prompts.append(user)
        return self.replies.pop(0)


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
    assert "alert(1)" in html_text.replace("\\u003c", "<") or "alert(1)" in html_text


# ---------------------------------------------------------------------------
# option 校验：画的点数必须和给它的行数一致
# ---------------------------------------------------------------------------


def test_数据点数对不上要拦下():
    reason = validate_option({"series": [{"data": [1, 2, 3]}]}, 5)
    assert "3" in reason and "5" in reason


def test_x轴刻度对不上也要拦下():
    option = {"series": [{"data": [1, 2]}], "xAxis": {"data": ["a", "b", "c"]}}
    assert "xAxis" in validate_option(option, 2)


# ---------------------------------------------------------------------------
# 截断：图只画前 N 行时，必须说出来
# ---------------------------------------------------------------------------


def test_超过样本上限时_prompt_要说明这是样本():
    result = _result(_CHART_ROW_LIMIT + 50)
    llm = _StubLLM([f'{{"series": [{{"data": [{", ".join(["1"] * _CHART_ROW_LIMIT)}]}}]}}'])
    make_option("各渠道花费", result, llm, "m")

    prompt = llm.prompts[0]
    assert f"共 {result.row_count} 行" in prompt, "真实行数要告诉模型"
    assert f"前 {_CHART_ROW_LIMIT} 行样本" in prompt, "必须说明这是样本，不然它会当成全量"


def test_没超过上限时不说样本():
    result = _result(5)
    llm = _StubLLM(['{"series": [{"data": [1, 2, 3, 4, 5]}]}'])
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
