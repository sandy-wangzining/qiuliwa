"""[8a] 图表：LLM 只出 ECharts option，HTML 骨架由代码套模板。

比"让模型写整页 HTML"强的地方有两个：
  1. option 是 JSON，能 json.loads 直接检出错误并重试；模型写整页 HTML 经常漏标签
  2. option 的结构能校验——series 的数据点数必须等于结果行数，
     这条能拦住模型编数、截断、或多吐几个点

echarts.min.js 引本地路径，不用 CDN：内网环境 CDN 大概率不通，图会是一片空白。
路径是 `../static/echarts.min.js`——HTML 落在 `output/`，**HTTP 访问和 file:// 打开
都要能加载到**：HTTP 下解析成 `/static/echarts.min.js`，file:// 下解析成同级的 static 目录。
写死 `echarts.min.js` 会变成 `/output/echarts.min.js`（404），独立图表页和飞书出图都会没有图。
"""

from __future__ import annotations

import html
import json
import logging
from pathlib import Path
from typing import Any

from src.llm import LLMClient, LLMError, extract_json
from src.models import QueryResult

logger = logging.getLogger(__name__)

SYSTEM = "你是数据可视化专家。你只输出一个合法的 ECharts option JSON 对象。"

OPTION_PROMPT = """根据下面的数据生成一个 ECharts option 对象。

【用户问题】{question}
【数据】（共 {row_count} 行，字段：{columns}）{sample_note}
{data_json}
{measure_hint}
【要求】
- 只输出 JSON，不要解释文字，不要 markdown 代码块
- 标题用中文，写清指标和时间范围
- 时间序列用折线图（xAxis.type = 'category' 或 'time'），分类对比用柱状图，占比用饼图
- series[].data 的元素个数必须恰好是 {row_count} 个，且值必须来自上面的数据，不要自己算或补
- 不要引入数据里没有的数值

必须是合法 JSON 对象。"""

# 画图最多用多少行。这只是**呈现层**的样本上限，不改变取数结果：
# 结果集另有 row_limit 兜底。
_CHART_ROW_LIMIT = 200


def _truncate_rows(result: QueryResult, limit: int = _CHART_ROW_LIMIT) -> list[list[Any]]:
    """送给模型的样本行。超过上限时只给前若干行——但校验用的是实际参与绘制的行数，
    所以模型如果只用了样本的一部分，validate_option 会拦住。"""
    return result.rows[:limit]


def _json_for_script(value: Any) -> str:
    """把 JSON 转义成"塞进 <script> 里也安全"的形式。

    `json.dumps` 只保证 JSON 合法（转义引号和反斜杠），`<` `>` `&` 原样留着——
    值里出现 `</script>` 就能提前闭合脚本块。而 option 里的字符串既来自模型
    （标题）也来自数据（渠道名、广告系列名这类维度值），两条都是外部输入。
    转成 JS 的 `\\u003c` 形式，JSON 语义不变，脚本上下文安全。
    """
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def validate_option(option: dict[str, Any], row_count: int) -> str:
    """校验 option 的结构。返回空字符串表示通过，否则返回可直接回灌模型的错误原因。

    重点校验数据点数——模型最危险的失败不是画得丑，是画的数和查出来的数对不上。
    """
    if not isinstance(option, dict):
        return "option 必须是 JSON 对象"
    series = option.get("series")
    if not isinstance(series, list) or not series:
        return "option.series 必须是非空数组"
    for index, item in enumerate(series):
        if not isinstance(item, dict):
            return f"series[{index}] 必须是对象"
        data = item.get("data")
        if not isinstance(data, list) or not data:
            return f"series[{index}].data 必须是非空数组"
        if len(data) != row_count:
            return (
                f"series[{index}].data 有 {len(data)} 个点，但查询结果有 {row_count} 行。"
                f"数据点个数必须与结果行数一致，且值必须来自查询结果"
            )
    x_axis = option.get("xAxis")
    # ECharts 的 xAxis 既可以是对象，也可以是数组（多轴）。以前只认对象，
    # `xAxis: [{...}]` 这种写法下"刻度数必须等于行数"这条核对被整段跳过。
    axes = x_axis if isinstance(x_axis, list) else [x_axis]
    for axis in axes:
        if not isinstance(axis, dict):
            continue
        axis_data = axis.get("data")
        # category 轴的刻度数要么等于行数，要么由 series 决定（不给 data）
        if isinstance(axis_data, list) and axis_data and len(axis_data) != row_count:
            return (
                f"xAxis.data 有 {len(axis_data)} 个刻度，但查询结果有 {row_count} 行，两者必须一致"
            )
    return ""


def make_option(
    question: str,
    result: QueryResult,
    llm: LLMClient,
    model: str,
    retries: int = 3,
    measure_name: str = "",
) -> dict[str, Any]:
    rows = _truncate_rows(result)
    payload = [dict(zip(result.columns, row)) for row in rows]
    # 多表指标的结果里不止一个数值列（退款率那张卡片会带出分子和分母）。
    # 不说清楚的话，模型可能画的是分子——图看着没问题，画的却不是用户要的指标。
    measure_hint = ""
    if measure_name and measure_name in result.columns:
        measure_hint = f"【要画的指标】{measure_name}（其余数值列是它的组成部分，不是结果本身）\n"
    # 结果比样本多时要说出来：不然模型会把"前 200 行"当全量，
    # 在图标题里写"共 200 行"或声称覆盖了整个区间——那是拿样本冒充全量。
    sample_note = (
        f"（结果共 {result.row_count} 行，这里只给了前 {len(payload)} 行样本，图也只画这 {len(payload)} 行）"
        if len(payload) < result.row_count
        else ""
    )
    prompt = OPTION_PROMPT.format(
        question=question,
        row_count=len(payload),
        columns="、".join(result.columns),
        data_json=json.dumps(payload, ensure_ascii=False, default=str),
        measure_hint=measure_hint,
        sample_note=sample_note,
    )

    last_error = ""
    for attempt in range(retries):
        raw = llm.complete(SYSTEM, prompt if not last_error else f"{prompt}\n\n【上次失败】{last_error}", model=model, max_tokens=3000)
        try:
            option = extract_json(raw)
        except LLMError as e:
            last_error = str(e)
            logger.warning("图表 option 解析失败，第 %d 次重试：%s", attempt + 1, e)
            continue
        reason = validate_option(option, len(payload))
        if not reason:
            return option
        last_error = reason
        logger.warning("图表 option 校验不通过，第 %d 次重试：%s", attempt + 1, reason)

    raise LLMError(f"连续 {retries} 次没能拿到合法且数据一致的图表配置：{last_error}")


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{title}</title>
<script src="{echarts_src}"></script>
<style>
  body {{ font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
          margin: 0; padding: 28px 32px; color: #1f2328; background: #fff; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  .answer {{ font-size: 15px; line-height: 1.7; margin: 12px 0 20px; white-space: pre-wrap; }}
  #chart {{ width: 100%; height: 460px; }}
  .meta {{ margin-top: 24px; padding-top: 16px; border-top: 1px solid #e4e8ed;
           color: #59636e; font-size: 13px; line-height: 1.8; }}
  .meta h2 {{ font-size: 13px; margin: 14px 0 6px; color: #1f2328; }}
  .meta pre {{ background: #f6f8fa; border: 1px solid #e4e8ed; border-radius: 8px;
               padding: 12px 14px; overflow-x: auto; font-size: 12.5px; margin: 6px 0; }}
  table {{ border-collapse: collapse; font-size: 13px; margin: 8px 0; }}
  th, td {{ border: 1px solid #d1d9e0; padding: 6px 10px; text-align: left; }}
  th {{ background: #f6f8fa; }}
</style>
</head>
<body>
<h1>{title}</h1>
<div class="answer">{answer}</div>
<div id="chart"></div>
<div class="meta">{meta}</div>
<script>
  var chart = echarts.init(document.getElementById('chart'));
  chart.setOption({option});
  window.addEventListener('resize', function () {{ chart.resize(); }});
</script>
</body>
</html>
"""


def render_html(
    title: str,
    option: dict[str, Any],
    answer: str,
    meta_html: str,
    out_path: Path,
    echarts_src: str = "../static/echarts.min.js",
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        HTML_TEMPLATE.format(
            echarts_src=echarts_src,
            # 标题和解读里带的是模型生成 + 数据里的文本，直接拼进 HTML 等于把
            # `<script>` 当标签执行——网页那边（static/index.html）一直老老实实转义，
            # 独立图表页这份以前没有，同一个内容两个通道两种安全性。
            title=html.escape(title),
            answer=html.escape(answer),
            option=_json_for_script(option),
            # meta 是渲染好的 HTML（口径 / SQL / 明细表），逐段在 render_meta 里转义
            meta=meta_html,
        ),
        encoding="utf-8",
    )
    return out_path


def render_table_html(result: QueryResult, max_rows: int = 30) -> str:
    head = "".join(f"<th>{html.escape(str(c))}</th>" for c in result.columns)
    body_rows = result.rows[:max_rows]
    body = "".join(
        "<tr>"
        + "".join(f"<td>{'' if v is None else html.escape(str(v))}</td>" for v in row)
        + "</tr>"
        for row in body_rows
    )
    more = (
        f"<p>（共 {result.row_count} 行，此处展示前 {max_rows} 行）</p>"
        if result.row_count > max_rows
        else ""
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>{more}"


def render_meta(card, result: QueryResult, partition_note: str, refresh: str) -> str:
    """口径 / 实现链路 / SQL / 数据来源 / 产出时间——用户看图时能同时看到数字怎么来的。

    这是"可解释取数"的落点，也是这个系统区别于裸 Text-to-SQL 的地方。
    """
    parts = [
        f"<h2>口径</h2><p>{html.escape(card.definition)}</p>",
        f"<h2>实现链路</h2><p>{html.escape(card.upstream or '（卡片未记录上游血缘）')}</p>",
        f"<h2>数据来源</h2><p>{html.escape(result.table)}，分区 {html.escape(result.partition)}"
        + (f"（{html.escape(partition_note)}）" if partition_note else "")
        + "</p>",
    ]
    if refresh:
        parts.append(f"<h2>产出时间</h2><p>{html.escape(refresh)}</p>")
    parts.append(f"<h2>实际执行的 SQL</h2><pre>{html.escape(result.sql)}</pre>")
    # 结果比画图样本多时明说：图只画前 N 行，别让人以为图看完了全部数据
    chart_note = (
        f"<p>图表只绘制结果的前 {_CHART_ROW_LIMIT} 行（这是一张 {result.row_count} 行的结果）。</p>"
        if result.row_count > _CHART_ROW_LIMIT
        else ""
    )
    parts.append(f"<h2>结果（{result.row_count} 行）</h2>{chart_note}{render_table_html(result)}")
    return "".join(parts)
