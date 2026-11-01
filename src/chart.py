"""[8a] 图表：LLM 只出 ECharts option，HTML 骨架由代码套模板。

比"让模型写整页 HTML"强的地方有两个：
  1. option 是 JSON，能 json.loads 直接检出错误并重试；模型写整页 HTML 经常漏标签
  2. option 的结构和数值都能校验——series 的数据点数必须等于结果行数，
     而且每个点必须**逐点等于**查询结果里的那一行。只比点数拦不住
     "长度对、数全是自己编的"那张图：它看着完全正常，数字却和查出来的对不上

echarts.min.js 引本地路径，不用 CDN：内网环境 CDN 大概率不通，图会是一片空白。
路径按 `output/` 下的目录深度计算——HTML 无论位于根目录还是个人子目录，**HTTP 访问和 file:// 打开
都要能加载到**：HTTP 下解析成 `/static/echarts.min.js`，file:// 下解析成同级的 static 目录。
写死 `echarts.min.js` 会变成 `/output/echarts.min.js`（404），独立图表页和飞书出图都会没有图。
"""

from __future__ import annotations

import html
import json
import logging
import math
import os
import re
from pathlib import Path
from typing import Any

from src import interpret
from src.config import OUTPUT_DIR, get_settings
from src.llm import LLMClient, LLMError, extract_json
from src.models import QueryResult

logger = logging.getLogger(__name__)

# option 里**不许出现**的 HTML 片段。ECharts 的 `tooltip.formatter` / `label.formatter`
# / `title.link` 这些字段既吃模板字符串、也吃 HTML——模型（或者被数据/问题诱导的模型）
# 写一段 `<img src=x onerror=…>` 就能在图表页上执行脚本。而图表页与主站**同源**，
# 那个脚本读得到 localStorage 里的访问令牌。
#
# 正常的排版一个尖括号都不需要：formatter 用 `{b}` `{c}` 这类占位符，换行用 `<br/>`。
# 所以这里**用白名单**：除了那个换行标签，任何"浏览器会当成标签开头"的 `<` 一律拒绝。
# 黑名单永远缺一个标签——实测 `<b onmouseover=…>`、`<marquee onstart=…>`、
# `<details ontoggle=…>` 都能从旧版名单里绕过去。
_OK_BR = re.compile(r"<br\s*/?>", re.IGNORECASE)
#: 浏览器认的标签开头：`<` 后面紧跟字母 / `/` / `!` / `?`。
#: `<-1`、`< 100`、`<3` 这些比较符号不算（浏览器也当文本），免得误伤正常文案。
_TAG_OPEN = re.compile(r"</?[a-zA-Z!?]")
#: 会解码回 `<` 的实体：`&lt;` / `&#60;` / `&#x3c;`。赋给 `innerHTML` 时它们
#: 照样变成标签，所以编码过的标签同样要拦。
_ESCAPED_LT = re.compile(r"&(?:lt|#0*60|#x0*3c);", re.IGNORECASE)


def _has_html(value: str) -> bool:
    """这个字符串里有没有会被当 HTML 解析的东西。"""
    if "javascript:" in value.lower():
        return True
    text = _OK_BR.sub("", value)
    return bool(_TAG_OPEN.search(text) or _ESCAPED_LT.search(text))


def _find_html_payload(value: Any, path: str = "option") -> str:
    """递归找第一个带 HTML 的字符串，返回它的位置（没有就返回空串）。

    覆盖整棵子树而不是只看 formatter：注入面不止那一个字段，而"只防我想到的那处"
    是这类修复最常见的失效方式。
    """
    if isinstance(value, str):
        return f"{path} = {value[:80]!r}" if _has_html(value) else ""
    if isinstance(value, dict):
        for key, item in value.items():
            found = _find_html_payload(item, f"{path}.{key}")
            if found:
                return found
        return ""
    if isinstance(value, list):
        for index, item in enumerate(value):
            found = _find_html_payload(item, f"{path}[{index}]")
            if found:
                return found
    return ""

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


#: 数值比对的相对容差。**只吸收"表示差异"，不吸收"编数"**：
#: 结果里的 Decimal 是经 `json.dumps(default=str)` 写进 prompt 的，模型照抄回来
#: 中间隔了字符串和浮点两跳；它也可能少抄几位小数（4233.8536 → 4233.85）。
#: 1e-6 容得下这些，容不下 4233.8536 → 4233（差 2e-4）。
#: 不能放到 1e-2 那种量级：这个项目的金额是 DECIMAL(19,4)，interpret 专门用
#: Decimal 保精度——容差宽到"分"这一级，等于放行一个静默错数。
_REL_TOLERANCE = 1e-6

#: 取不出数值的点（形状不认识）。用它而不是 None：None 是"空值"，有含义
_UNSUPPORTED = object()


def _as_number(value: Any) -> float | None:
    """把结果里的值或模型写的点转成 float 用于比对；不是数返回 None。

    字符串要收：度量列里的 Decimal 在 prompt 里就是字符串形态（见 `_REL_TOLERANCE`），
    模型照着抄回来就是 `"4233.8536"`。`True`/`False` 不收——JSON 里它们是布尔。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _same_number(actual: Any, expected: Any) -> bool:
    """一个点是不是"就是结果里的那个数"。

    空值只跟空值相等：结果里是 NULL 而模型用 0 顶替，要拦下。比率的分母为 0 时
    整列都是 null，写成 0 会被读成"这个值就是 0"，而它的真实含义是"算不出来"——
    interpret.build_headline 对同一种情况也是这个态度（报"全是空值"，不顺手回个 0）。
    """
    if expected is None or actual is None:
        return expected is None and actual is None
    left, right = _as_number(actual), _as_number(expected)
    if left is None or right is None:
        # 一边不是数。候选列都是数值列，正常走不到这里
        return False
    if math.isnan(left) and math.isnan(right):
        return True
    if left == right:
        return True
    if math.isinf(left) or math.isinf(right):
        return False
    # 相对容差：金额和比率量级能差十几个数量级，绝对容差没法同时容下两侧
    return abs(left - right) <= _REL_TOLERANCE * max(abs(left), abs(right))


def _point_value(point: Any) -> Any:
    """从一个数据点里取出"要跟结果表逐点比的那个数"；取不出来返回 `_UNSUPPORTED`。

    ECharts 的点有好几种写法，模型都可能写：
      1. 裸数值——柱 / 折线最常见的写法
      2. `{name, value}`——饼图（name 是维度、value 是度量），给单个点加样式也是这个形状
      3. `[时间, 值]` 这种成对写法——xAxis.type = 'time' 时常见
    **不能默默跳过认不出的形状**：那等于给"编数"留了一个绕开校验的后门。
    """
    if isinstance(point, dict):
        if "value" not in point:
            return _UNSUPPORTED
        return _point_value(point["value"])
    if isinstance(point, (list, tuple)):
        if not point:
            return _UNSUPPORTED
        return _point_value(point[-1])
    return point


def _numeric_columns(sample: list[dict[str, Any]]) -> list[str]:
    """样本里哪些列是数值列——图上的点只能来自这些列。

    判据用 interpret.is_number（它认识 Decimal 和 numpy 标量）：MaxCompute 的
    DECIMAL 列经 pandas 过来就是 Decimal，自己写个 isinstance(v, (int, float))
    会把金额类指标一个点都认不出来，反过来把所有图都判成"编数"。
    """
    columns: list[str] = []
    for name in sample[0]:
        present = [row.get(name) for row in sample if row.get(name) is not None]
        # **整列都是空的列也算数值列。** 分母为 0 的比率就长这样——知识库明确写着
        # 「分母为 0 时结果是 null，不是 0」（退款率、`nullif(...)` 的 CTR 都是）。
        # 以前这种列被排除出候选，于是模型**逐点照抄 null**（完全正确）反而被判成
        # "编数"：回灌重写 → 3 次耗尽 → 图没了，那 3 次 LLM 调用也白花。
        # 让它留在候选里，后面的比对自然成立——`_same_number` 的原则本来就是
        # 「空值只跟空值相等」，模型写 null、结果也是 null，两边对得上。
        if not present or all(interpret.is_number(value) for value in present):
            columns.append(name)
    return columns


def _matches_column(points: list[Any], column: str, sample: list[dict[str, Any]]) -> bool:
    return all(_same_number(actual, row.get(column)) for actual, row in zip(points, sample, strict=False))


def _target_column(
    index: int, item: dict[str, Any], candidates: list[str], measure_name: str
) -> str:
    """报错时该说"期望值是多少"的那一列。

    只用来措辞：认列的顺序是 series.name（prompt 里给了字段名，模型常直接拿它当
    legend 名）→ 卡片声明的度量列 → 按列序。**判定通不通过不依赖它**（见
    `_check_series_values`）。
    """
    name = item.get("name")
    if isinstance(name, str) and name.strip():
        for column in candidates:
            if column.lower() == name.strip().lower():
                return column
    if measure_name:
        for column in candidates:
            if column.lower() == measure_name.lower():
                return column
    return candidates[min(index, len(candidates) - 1)]


def _show(value: Any) -> str:
    """错误信息里怎么写一个值：JSON 形态最好认——模型自己写的就是 JSON。"""
    return json.dumps(value, ensure_ascii=False, default=str)


def _point_error(index: int, row: int, column: str, expected: Any, actual: Any) -> str:
    return (
        f"series[{index}].data 第 {row} 个点是 {_show(actual)}，"
        f"但查询结果第 {row} 行 {column} 列是 {_show(expected)}。"
        f"图上的每个点都必须逐点照抄查询结果，不能自己编，也不能只改其中几个点"
    )


def _dimension_values(sample: list[dict[str, Any]], row: int, numeric: set[str]) -> list[Any]:
    """这一行里非数值列的值——饼图的 name 只能来自它们。

    图例上写着"华东"而那一行是"华南"，同样是"图上的东西和查出来的对不上"：
    用户读饼图读的就是标签和它的占比。
    """
    return [
        value
        for column, value in sample[row].items()
        if column not in numeric and value is not None
    ]


def _check_series_values(
    index: int,
    item: dict[str, Any],
    sample: list[dict[str, Any]],
    candidates: list[str],
    measure_name: str,
) -> str:
    """series[index].data 必须逐点等于结果里的某一行。返回空串表示通过。"""
    numeric = set(candidates)
    points: list[Any] = []
    for position, point in enumerate(item["data"], start=1):
        value = _point_value(point)
        if value is _UNSUPPORTED:
            return (
                f"series[{index}].data 第 {position} 个点的形状看不懂：{_show(point)}。"
                f"每个点要么是数值，要么是 {{name, value}}（饼图），要么是 [时间, 值]"
            )
        points.append(value)
        if isinstance(point, dict) and "name" in point:
            labels = _dimension_values(sample, position - 1, numeric)
            # 这一行的维度值全是空（或维度列本身也是数值列）时无从比对，放过；
            # 编一个标签出来在那种结果上也没有意义
            if labels and not any(
                point["name"] == label or str(point["name"]) == str(label) for label in labels
            ):
                return (
                    f"series[{index}].data 第 {position} 个点的 name 是 "
                    f"{_show(point['name'])}，但查询结果第 {position} 行的维度值是 "
                    f"{_show(labels)}。饼图的 name 必须逐点来自查询结果的维度列"
                )

    target = _target_column(index, item, candidates, measure_name)
    if _matches_column(points, target, sample):
        return ""
    if any(_matches_column(points, column, sample) for column in candidates if column != target):
        # 对上了结果里的另一列。**这不算编数**：值是真的、逐点都对得上，
        # 只是没画在我们猜的那一列上。硬按列序认会误伤——结果里常常还有时间粒度列
        # （stat_month 就是数值列），它该在 xAxis 上，series 对的是度量列；
        # 模型给度量列换个别名也是被允许的（见 query_metric._invented_measures）。
        # "画的到底是不是用户要的那个指标"由 prompt 的 measure_hint 管，这里只管数对不对。
        return ""
    # 一列都对不上 → 报首选那一列的第一个不符点，模型照着改得回来
    for row, (actual, expected_row) in enumerate(zip(points, sample, strict=False), start=1):
        if not _same_number(actual, expected_row.get(target)):
            return _point_error(index, row, target, expected_row.get(target), actual)
    return ""  # 到不了：上面刚确认过没有任何一列逐点对得上


def validate_option(
    option: dict[str, Any],
    row_count: int,
    *,
    sample: list[dict[str, Any]] | None = None,
    measure_name: str = "",
) -> str:
    """校验 option 的结构与数值。返回空字符串表示通过，否则返回可直接回灌模型的错误原因。

    重点校验数据——模型最危险的失败不是画得丑，是画的数和查出来的数对不上。
    形状（点数 / 刻度数）之外还要**逐点比数值**：只比点数拦不住"长度对、数全是
    自己编的"或者"只改了其中几个点"的那张图。`sample` 就是送进 prompt 的那份数据
    （列名 → 值），逐点比对拿它当基准；不传就只做形状校验（历史调用点还在用这个签名）。

    已知边界：样本里一列数值列都没有时（比如度量列被 cast 成了字符串）没有可比的对象，
    这一层跳过——此时行为与升级前一致。
    """
    if not isinstance(option, dict):
        return "option 必须是 JSON 对象"
    payload = _find_html_payload(option)
    if payload:
        return (
            f"option 里带了 HTML 片段（{payload}）。图表配置只用来渲染，"
            f"里面不需要也不允许出现标签——tooltip / label 的 formatter 用 "
            f"`{{b}}`、`{{c}}` 这类占位符就够了（换行可以写 `<br/>`）。"
            f"HTML 会被原样执行，而图表页和主站同源"
        )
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
    if not sample or not isinstance(sample[0], dict):
        return ""
    candidates = _numeric_columns(sample)
    if not candidates:
        return ""
    for index, item in enumerate(series):
        # 行数对不上是调用方给的样本不对（形状那一步已经核过点数），别拿它当基准
        if len(item["data"]) != len(sample):
            continue
        reason = _check_series_values(index, item, sample, candidates, measure_name)
        if reason:
            return reason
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
    payload = [dict(zip(result.columns, row, strict=False)) for row in rows]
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
        user = prompt if not last_error else f"{prompt}\n\n【上次失败】{last_error}"
        raw = llm.complete(SYSTEM, user, model=model, max_tokens=3000)
        try:
            option = extract_json(raw)
        except LLMError as e:
            last_error = str(e)
            logger.warning("图表 option 解析失败，第 %d 次重试：%s", attempt + 1, e)
            continue
        # 把送给模型的那份样本一起给它：校验要逐点比数值，只比点数拦不住编的数
        reason = validate_option(option, len(payload), sample=payload, measure_name=measure_name)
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


def prune_artifacts(directory: Path, keep: int | None = None, *, suffix: str = ".html") -> int:
    """清目录内指定类型的产物，只留最新的 `keep` 个（0 = 不清理）。

    **写在产物写完之后调用**（`render_html` 自己调）：只在服务启动时扫一遍的话，
    长驻进程两次重启之间 `output_keep` 完全不生效——而这些产物每次取数新增一个、
    从不过期（实测 49 个 / ~292KB 起，只增不减）。

    严格有界，绝不误删：
      - 只清指定的 HTML 或 CSV，**不做递归**——临时文件与子目录一律不碰；
      - 按 mtime 从新到旧，保留前 `keep` 个，其余 `unlink()`；
      - 取 mtime 时被并发删掉的文件直接跳过，不放弃整次清理。
    """
    if suffix not in {".html", ".csv"}:
        raise ValueError("只能清理 HTML 或 CSV 产物")
    if keep is None:
        keep = get_settings().output_keep
    if keep <= 0:
        return 0
    stamped: list[tuple[float, Path]] = []
    for path in directory.glob(f"*{suffix}"):
        try:
            stamped.append((path.stat().st_mtime, path))
        except OSError:
            # glob 与 stat 之间被别的请求删掉了（清理是热路径，会并发）：
            # 那个文件本来就不该留，跳过它继续，而不是把整次清理放弃掉
            continue
    stamped.sort(reverse=True)
    removed = 0
    for _, path in stamped[keep:]:
        try:
            path.unlink()
            removed += 1
            logger.info("清理 output 产物 %s", path.name)
        except OSError as e:  # 单个文件删不掉（被占用等）不该影响其余文件
            logger.warning("清理 output 产物失败（跳过）%s：%s", path.name, e)
    if removed:
        logger.info(
            "清理 output 产物 %d 个（保留最新 %d 个）keyword=output_pruned", removed, keep
        )
    return removed


def render_html(
    title: str,
    option: dict[str, Any],
    answer: str,
    meta_html: str,
    out_path: Path,
    echarts_src: str = "../static/echarts.min.js",
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if echarts_src == "../static/echarts.min.js" and out_path.is_relative_to(OUTPUT_DIR):
        # 个人产物多一层目录，HTTP 与本地打开都要仍能找到同一份静态脚本。
        echarts_src = "../" * len(out_path.relative_to(OUTPUT_DIR).parts) + "static/echarts.min.js"
    payload = HTML_TEMPLATE.format(
        echarts_src=echarts_src,
        # 标题和解读里带的是模型生成 + 数据里的文本，直接拼进 HTML 等于把
        # `<script>` 当标签执行——网页那边（static/index.html）一直老老实实转义，
        # 独立图表页这份以前没有，同一个内容两个通道两种安全性。
        title=html.escape(title),
        answer=html.escape(answer),
        option=_json_for_script(option),
        # meta 是渲染好的 HTML（口径 / SQL / 明细表），逐段在 render_meta 里转义
        meta=meta_html,
    )
    # **原子写**：直接 write_text 的话，进程被 SIGKILL / OOM / `--reload` 打断会留下
    # 半截 HTML，而它和正常产物看起来没区别——`_prune_output` 按 mtime 把它当正常
    # 产物保留、`/output/{name}` 只判 `is_file()` 就返回，用户拿到的是截断的图表页。
    # 临时文件 + `replace` 是原子的（`sync_schema.write_cache` 是同一个套路）。
    tmp_path = out_path.with_name(f"{out_path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        tmp_path.replace(out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    # 写完顺手清一次（保留上限见 `output_keep`）。清理失败绝不能影响这次取数：
    # 图已经落盘了，用户要的东西是拿到了的。
    try:
        prune_artifacts(out_path.parent)
    except Exception as e:  # noqa: BLE001
        logger.warning("清理 output 产物时出错（已忽略，不影响本次取数）：%s", e)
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
