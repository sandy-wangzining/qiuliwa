"""[8b] 解读：把数字写成结论。

**数字由代码写，模型只写解读。**

这条是踩过坑才定下来的：SQL 查出来是 96819.16，模型在解读里复述成了「11 万多」——
而用户是拿这个数去做决策的。取数系统里每个数字都要经得起对账，任何一次转述都可能出错，
所以数字一律由代码从结果集里直接拼出来，模型只负责讲趋势和结构。

解读本身的硬要求：**不编造数据里没有的因果关系**。数据不足以下结论时直接说不知道，
这比给一段听起来合理但没依据的分析有价值。
"""

from __future__ import annotations

import logging
import math
from decimal import Decimal, InvalidOperation
from typing import Any

from src.llm import LLMClient
from src.models import QueryResult

logger = logging.getLogger(__name__)


def is_number(value: Any) -> bool:
    """是不是数值。

    **`Decimal` 必须算数值**——MaxCompute 的 DECIMAL 列经 pandas 过来就是 Decimal，
    漏掉它会让「度量列」的识别跳到别的数字列上（比如把笔数当成金额求和），
    算出来的数看着正常，其实完全不是那个指标。
    """
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float, Decimal)):
        return True
    # numpy 的 int64/float64 不是内置类型，但 pandas 经常吐出来
    return type(value).__name__ in ("int64", "float64", "int32", "float32")

SYSTEM = "你是数据分析师。你只根据给出的数据说话，不补充数据以外的信息。"

PROMPT = """根据查询结果写一段简短解读（3 句以内，中文）。

【用户问题】{question}
【指标口径】{definition}
【数据】（共 {row_count} 行）
{data}

【要求】
- 指出最大值 / 最小值 / 明显的变化趋势；有分组时指出排名的头部和尾部
- **不要自己写具体数值。** 系统已经在回答里给出准确数字了，你复述一遍只会多一次出错的机会。
  要指代时用「最高」「最低」「排第一」这样的说法；确实需要引用数字时**逐字照抄**上面数据里的原文
- 不要编造数据里没有的因果关系。不要写"因为""这说明用户更喜欢"这类没有依据的推断
- 数据不足以下结论时，直接说"数据不足以判断"
- 只输出解读正文，不要标题，不要 markdown 表格"""


def _sum_values(values: list[Any]) -> Any:
    """求和，**容忍 Decimal 与 float 混在同一列里**。

    pyodps 在 `CASE WHEN … THEN amount ELSE 0 END` 这类写法下会产出 object 列，
    里面 Decimal 和 float 混着——而 `Decimal + float` 在 Python 里直接抛 TypeError。
    它会被上面的降级链吞掉，用户看到的是"摘要少了一句"，没人知道为什么。

    只有**全是** Decimal 时才保持精度求和；混着的时候按 float 走：这一刻要的是给人
    看的合计值，不是过账用的精密账目，而精度在 `format_number` 那层本来就按值决定。
    """
    values = [value for value in values if value is not None]
    if not values:
        return 0
    if all(isinstance(value, Decimal) for value in values):
        return sum(values)
    return sum(float(value) for value in values)


def _significant(value: float | Decimal) -> str:
    """小于 1 的数用有效数字写，不用定点小数。

    比率、占比、转化率这些指标天生小于 1，定点两位小数会把 0.0025 压成
    "0.00"——而它是 0.25%，不是 0。反过来，不压又是 0.002528012017456049
    这样一串没人读得下去的数字，两者都不对。
    """
    number = float(value)
    if number == 0:
        return "0"
    if abs(number) < 1e-6:
        return f"{number:.2e}"
    return f"{number:.4g}"


def format_number(value: Any) -> str:
    """按人读的方式写数字：去掉无意义的尾巴、加千分位。

    Decimal 保留它的精度（金额是 DECIMAL(19,4)，不能自作主张缩成两位），
    只把末尾多余的 0 去掉。
    """
    if value is None:
        return "（空）"
    if isinstance(value, bool):
        return str(value)

    if isinstance(value, Decimal):
        # NaN / Infinity 必须先拦：`Decimal('NaN') != 0` 这步自己就会抛 InvalidOperation，
        # 后面那个 try 根本轮不到。判"是不是有限数"比判大小便宜，放前面。
        if not value.is_finite():
            return str(value)
        # 小数走有效数字：比率类指标全在这个区间，定点写法要么压成 0，要么一串精度尾巴
        if value != 0 and abs(value) < 1:
            return _significant(value)
        try:
            text = format(value.normalize(), "f")
        except InvalidOperation:  # NaN / Infinity
            return str(value)
        negative = text.startswith("-")
        text = text.lstrip("-")
        int_part, _, frac = text.partition(".")
        if int_part.isdigit():
            int_part = f"{int(int_part):,}"
        body = f"{int_part}.{frac}" if frac else int_part
        return f"-{body}" if negative else body

    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        if value == int(value) and abs(value) < 1e15:
            return f"{int(value):,}"
        if abs(value) < 1:
            return _significant(value)
        return f"{value:,.2f}"

    if isinstance(value, int):
        return f"{value:,}"

    # numpy 标量等
    if type(value).__name__ in ("int64", "int32"):
        return f"{int(value):,}"
    if type(value).__name__ in ("float64", "float32"):
        return format_number(float(value))
    return str(value)


def _measure_column(result: QueryResult, measure_name: str = "") -> int | None:
    """找「度量列」。

    优先按**指标名匹配列名**：卡片里的 compute 写的是 `sum(amount) AS payment_amount`，
    生成的 SQL 一般会保留这个别名，所以列名就是指标名——这是最强的信号。

    匹配不上才退回「第一个数值列」。**不能取最后一个数值列**：
    `SELECT app_name, sum(amount) AS amt, count(1) AS cnt` 的最后一列是笔数，
    拿它当金额去求和会算出一个看着正常但完全不对的数。
    """
    if measure_name:
        for index, column in enumerate(result.columns):
            if str(column).lower() == measure_name.lower():
                return index
    for index in range(len(result.columns)):
        values = [row[index] for row in result.rows if row[index] is not None]
        if values and all(is_number(v) for v in values):
            return index
    return None


def _dimension_columns(result: QueryResult, measure: int | None) -> list[int]:
    """哪些列是维度（用来给极值行做标签）。

    只取非数值的列——把另一个数字列（比如笔数）当标签会写出
    「最高 4,337（buzzme · 39563.63）」这种读不通的东西。
    """
    indexes = []
    for index in range(len(result.columns)):
        if index == measure:
            continue
        values = [row[index] for row in result.rows if row[index] is not None]
        if values and not any(is_number(v) for v in values):
            indexes.append(index)
    return indexes


def _row_label(result: QueryResult, row: list[Any], dimension_indexes: list[int]) -> str:
    parts = [str(row[i]) for i in dimension_indexes]
    return " · ".join(parts[:2]) if parts else "—"


def measure_and_label_columns(
    result: QueryResult, measure_name: str = ""
) -> tuple[int | None, list[int]]:
    """度量列 + 标签列，一次找出来。归因要用（它得按维度值对齐两期的数）。

    开一个公开入口而不是让外部去 import `_measure_column`：那条判据
    （"优先按指标名匹配列名，匹配不上才退回第一个数值列，**不能取最后一个**"）
    是防"把笔数当金额求和"的，只该有一份。
    """
    measure = _measure_column(result, measure_name)
    return measure, _dimension_columns(result, measure)


def build_headline(
    result: QueryResult,
    definition: str,
    measure_name: str = "",
    is_ratio: bool = False,
    ratio_columns: tuple[str, str] | None = None,
    *,
    is_distinct_count: bool = False,
) -> str:
    """用代码拼出回答里的数字部分——不让模型经手。

    单值直接给数；多行给行数、整体/合计、最高最低（带维度值），够用户对账。

    `is_ratio` 标记这个度量是不是比率。比率**不能跨行相加**：「近 7 天退款率」
    把 7 天的比率加起来得到 0.0212，是个没有任何含义的数，而它看着很正常。
    `ratio_columns` 是能拿到分子分母列时的（分子列, 分母列），
    用来算真正有意义的整体值 sum(分子)/sum(分母)。
    `is_distinct_count` 表示每组独立去重，跨组求和会重复计数。
    """
    if result.row_count == 0:
        return f"{definition}：查不到数据"

    measure = _measure_column(result, measure_name)

    if result.row_count == 1:
        if measure is None:
            pairs = "｜".join(
                f"{c} = {format_number(v)}" for c, v in zip(result.columns, result.rows[0], strict=False)
            )
            return f"{definition}：{pairs}"
        value = result.rows[0][measure]
        if value is None:
            # 聚合 + 无命中数据时会返回**一行 NULL**（不是零行），以前这一格走
            # `format_number(None)` → 「（空）」，和真正的"零行"说法不一致，用户也
            # 分不清是"没数据"还是"算出来是空"。这里说清楚，且明确不是 0。
            return f"{definition}：该条件下没有数据（聚合值为空，不是 0）"
        return f"{definition}：{format_number(value)}"

    if measure is None:
        return f"{definition}：共 {result.row_count} 行"

    present = [r for r in result.rows if r[measure] is not None]
    if not present:
        # 全空是真会发生的：比率的分母为 0 时整列都是 null。
        # 报"全是空值"比抛异常强，更不能顺手回一个 0
        return f"{definition}：共 {result.row_count} 行，但这一列全是空值（分母可能为 0）"
    top = max(present, key=lambda r: r[measure])
    low = min(present, key=lambda r: r[measure])
    dims = _dimension_columns(result, measure)

    if is_ratio:
        overall = _overall_ratio(result, ratio_columns)
        # 认得出是比率但拿不到分子分母列（比如单表比率按维度拆过），
        # 那就干脆不给聚合值——总比给一个把比率加起来的假数强。
        # 明说一句为什么没有，免得用户以为是漏了
        middle = (
            f"整体 {format_number(overall)}"
            if overall is not None
            else "比率不跨行相加，逐行如下"
        )
    elif is_distinct_count:
        middle = "各组独立去重，整体去重数需汇总查询"
    else:
        middle = f"合计 {format_number(_sum_values([r[measure] for r in present]))}"

    return (
        f"{definition}：共 {result.row_count} 行，{middle}；"
        f"最高 {format_number(top[measure])}（{_row_label(result, top, dims)}），"
        f"最低 {format_number(low[measure])}（{_row_label(result, low, dims)}）"
    )


def _overall_ratio(result: QueryResult, ratio_columns: tuple[str, str] | None) -> Any:
    """整体比率 = sum(分子) / sum(分母)。

    这是唯一有意义的跨行聚合方式：它等价于按分母加权的平均，
    而不是各行比率的算术平均（那样会被小额行的极端比率带偏）。
    """
    if not ratio_columns:
        return None
    numerator_name, denominator_name = ratio_columns
    columns = list(result.columns)
    if numerator_name not in columns or denominator_name not in columns:
        return None
    numerator_index = columns.index(numerator_name)
    denominator_index = columns.index(denominator_name)

    # 走 `_sum_values`，不用裸 sum()：pyodps 在 `CASE WHEN … THEN amount ELSE 0 END`
    # 这类写法下会产出 Decimal/float 混列，而 `Decimal + float` 直接抛 TypeError
    # （`_sum_values` 的 docstring 写的就是这件事，合计分支早就用它了，**只有这里漏了**）。
    # 抛在这里的后果比"少一句摘要"重：`build_headline` 整条降级链会走到最后一层，
    # 用户看到"查询成功（N 行），但本次没能生成可读的摘要"——数已经查到，一个都没交付。
    numerator = _sum_values([row[numerator_index] for row in result.rows])
    denominator = _sum_values([row[denominator_index] for row in result.rows])
    if not denominator:
        # 分母为 0 就不给比率——0 是个看着合理的值，但这里根本算不出比率
        return None
    # 两边的类型也可能不一样：分子列全是 Decimal、分母列 Decimal/float 混着
    # （`_sum_values` 对混列返回 float）。那时候 `Decimal / float` **同样**抛 TypeError，
    # 所以要先统一。两边都是 Decimal 才保留精度——这个比值是给人看的，
    # 而精度在 `format_number` 那层本来就按值决定（和 `_sum_values` 同一个取舍）。
    if isinstance(numerator, Decimal) and isinstance(denominator, Decimal):
        return numerator / denominator
    return float(numerator) / float(denominator)


def interpret(
    question: str,
    result: QueryResult,
    definition: str,
    llm: LLMClient,
    model: str,
    max_rows: int = 50,
    measure_name: str = "",
    is_ratio: bool = False,
    ratio_columns: tuple[str, str] | None = None,
    *,
    is_distinct_count: bool = False,
) -> str:
    """最终回答 = 代码给的数字 + 模型的解读。"""
    headline = build_headline(
        result, definition, measure_name, is_ratio, ratio_columns, is_distinct_count=is_distinct_count,
    )

    rows = result.rows[:max_rows]
    lines = [", ".join(str(c) for c in result.columns)]
    lines += [", ".join("" if v is None else str(v) for v in row) for row in rows]
    if result.row_count > max_rows:
        lines.append(f"...（其余 {result.row_count - max_rows} 行略）")

    prompt = PROMPT.format(
        question=question, definition=definition, row_count=result.row_count, data="\n".join(lines),
    )
    if is_distinct_count and result.row_count > 1:
        prompt += "\n- 各组独立去重。只比较各组结果，不能相加或推算整体去重数。"
    commentary = llm.complete(SYSTEM, prompt, model=model, max_tokens=800).strip()
    logger.info("解读完成 chars=%d", len(commentary))
    return f"{headline}\n\n{commentary}"
