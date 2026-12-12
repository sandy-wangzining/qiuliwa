"""[8b] 解读：把数字写成结论。

**数字由代码写，模型只写解读。**

这条是踩过坑才定下来的：SQL 查出来是 96819.16，模型在解读里复述成了「11 万多」——
而用户是拿这个数去做决策的。取数系统里每个数字都要经得起对账，任何一次转述都可能出错，
所以数字一律由代码从结果集里直接拼出来，模型只负责讲趋势和结构。

解读本身的硬要求：**不编造数据里没有的因果关系**。数据不足以下结论时直接说不知道，
这比给一段听起来合理但没依据的分析有价值。
"""

from __future__ import annotations

import itertools
import logging
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlglot import exp

from src.llm import LLMClient
from src.models import QueryResult

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FormulaOverall:
    """组合卡整体值的重算说明：公式两侧在区间分量聚合上的线性形式。

    每侧是 ((列名, 系数), …)，列名为空串表示常数项。整体 = 分子线性值 / 分母
    线性值（列缺失或分母为 0 时不给整体）。`pay * refund` 这类乘积形状到不了
    这里：线性形式拆不出来时 `_ratio_hint` 返回 None，摘要退成逐行与范围。

    `numerator_node` / `denominator_node` 是公式两侧**原样函数形状**的 AST
    （见 `multitable.ratio_formula_nodes`）。有节点时整体与单行分量都按节点
    的 SQL 空值规则重算（`nullif(x, 0)` 在整段 x 为 0 时给 NULL）；没有节点
    时退回线性重算。
    """

    numerator: tuple[tuple[str, float], ...]
    denominator: tuple[tuple[str, float], ...]
    numerator_node: Any | None = None
    denominator_node: Any | None = None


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
【实际查询分区】{partition}
【数据】（共 {row_count} 行）
{data}

【要求】
- 结果只有 1 行、且用户问的是单日/单值：直接说明这个数是什么；不要谈最大值、最小值、趋势或排名。
- 结果有多行：只讲趋势和结构；最大值/最小值/合计已由系统给出，不要重复具体数字。
- 用户问题里的「昨天/今天/最近」可能因分区回退与实际日期不同：正文必须使用实际分区对应的日期，
  不能沿用相对说法。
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
    numeric: list[int] = []
    for index in range(len(result.columns)):
        if index == measure:
            continue
        values = [row[index] for row in result.rows if row[index] is not None]
        if not values:
            continue
        if any(is_number(v) for v in values):
            # 数值列默认不当标签；只有完全没有文本维度时，低基数数值列
            # （is_new_user 的 0/1、日期分段）才拿来给极值行做标签。
            if len(set(values)) <= 20:
                numeric.append(index)
            continue
        indexes.append(index)
    return indexes or numeric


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


def _ratio_part_labels(ratio_columns: tuple[str, str] | FormulaOverall) -> tuple[str, str]:
    """分子/分母列的展示名：普通形态就是列名，线性形式按分量列拼。

    有原样函数形状的节点时优先用公式文本（`2 * COALESCE(refund, 0)` 的值
    是 2×refund，标成「refund」会让「= 60」读不通）。
    """
    if isinstance(ratio_columns, FormulaOverall):
        if (
            ratio_columns.numerator_node is not None
            and ratio_columns.denominator_node is not None
        ):
            return (
                ratio_columns.numerator_node.sql(),
                ratio_columns.denominator_node.sql(),
            )
        numerator = "、".join(sorted({name for name, _ in ratio_columns.numerator if name}))
        denominator = "、".join(sorted({name for name, _ in ratio_columns.denominator if name}))
        return numerator or "分子", denominator or "分母"
    return ratio_columns[0], ratio_columns[1]


def _mul_scalar(node: exp.Mul) -> tuple[float, exp.Expression] | None:
    """乘法里一侧是数字常量时返回 (常量, 另一侧)；否则 None。"""
    if isinstance(node.this, exp.Literal) and not node.this.is_string:
        return float(node.this.this), node.expression
    if isinstance(node.expression, exp.Literal) and not node.expression.is_string:
        return float(node.expression.this), node.this
    return None


def _decimal_sum(values: list[Any]) -> Decimal | None:
    """按数仓十进制精度求和：每个数值先按最短往返十进制文本转成 Decimal
    再相加，没有数值时返回 None（SQL 的 SUM 空集 = NULL 语义）。

    不能用 float 求和：0.06 + 0.04 在 float 里是 0.09999999999999999，
    套进 `NULLIF(3 * payment - refund, 0)` 会得到一个 1e-17 级别的假分母，
    比率被算成 5.4×10¹⁵ 这种天文数字——整段按 SQL 语义明明是 NULL。
    """
    total: Decimal | None = None
    for value in values:
        if value is None or not is_number(value):
            continue
        decimal = Decimal(str(value))
        total = decimal if total is None else total + decimal
    return total


def _to_decimal(value: Any) -> Decimal:
    """数值统一成 Decimal（Decimal 原样保留，其余走最短往返十进制文本）。"""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _eval_formula_node(node: Any, values: dict[str, float | None]) -> Decimal | None:
    """按 SQL 空值规则把公式节点套在「整段分量值 / 单行分量值」上求值。

    `values` 是 列名(小写) → 该行分量值（单行）或行和（整段；整列全 NULL 时
    该列为 None）。加/减/乘/除遇 NULL 传播 NULL；`coalesce(x, 0)` 兜底成 0；
    `nullif(x, 0)` 在 x 为 NULL 或 0 时给 NULL——这正是「同一公式套在两个
    整段分量上」时独立 SQL 的空值语义（Q4：整段 refund = payment 时
    NULLIF(0, 0) = NULL，线性重算却会给出 0）。

    **全部用 Decimal 运算**（数仓十进制精度）：float 求和会把相抵的两项
    算出一个 1e-17 的残差，`NULLIF` 不再置空、比率爆炸成 5.4×10¹⁵；
    反过来 `Decimal × float` 直接抛 TypeError。B2 的
    `refund / NULLIF(3 * payment - refund, 0)` 两组支付 0.06、0.04、
    退款 0.12、0.18 时，整段分母按 Decimal 精确算出 0，整体标为未定义。
    """
    if isinstance(node, exp.Paren):
        return _eval_formula_node(node.this, values)
    if isinstance(node, exp.Add):
        left = _eval_formula_node(node.this, values)
        right = _eval_formula_node(node.expression, values)
        return None if left is None or right is None else left + right
    if isinstance(node, exp.Sub):
        left = _eval_formula_node(node.this, values)
        right = _eval_formula_node(node.expression, values)
        return None if left is None or right is None else left - right
    if isinstance(node, exp.Neg):
        value = _eval_formula_node(node.this, values)
        return None if value is None else -value
    if isinstance(node, exp.Mul):
        pair = _mul_scalar(node)
        if pair is None:
            return None  # 非标量乘积形状到不了这里（解析层已限定）
        scalar, other = pair
        value = _eval_formula_node(other, values)
        return None if value is None else _to_decimal(scalar) * value
    if isinstance(node, exp.Div):
        left = _eval_formula_node(node.this, values)
        right = _eval_formula_node(node.expression, values)
        if left is None or right is None or not right:
            return None  # 除 0 / 除 NULL：SQL 里都是 NULL
        return left / right
    if isinstance(node, exp.Coalesce):
        # 解析层只放行 `coalesce(x, 0)`（第二参为 0）与整体兜底
        value = _eval_formula_node(node.this, values)
        return Decimal(0) if value is None else value
    if isinstance(node, exp.Nullif):
        value = _eval_formula_node(node.this, values)
        return None if value is None or value == 0 else value
    if isinstance(node, exp.Column):
        value = values.get(node.name.lower())
        return None if value is None else _to_decimal(value)
    if isinstance(node, exp.Literal) and not node.is_string:
        return Decimal(str(node.this))
    return None


def _single_row_ratio_parts(
    result: QueryResult, ratio_columns: tuple[str, str] | FormulaOverall
) -> tuple[Decimal | None, str, Decimal | None, str, bool, bool]:
    """单行结果里比率两侧的分量值。

    返回 (分子值, 分子标签, 分母值, 分母标签, 原始分子是否在场, 原始分母是否在场)。
    分子缺失/分母缺失时对应值为 None；用 NULL 传播而不是跳行求和：haven 只有
    退款 30、没有支付时，分子 30、分母 None——摘要要说「分母缺失、比率未定义」，
    不能把整行说成没数据。

    有原样公式节点时按公式的空值规则求值（`coalesce(refund, 0)` 会把缺失的
    refund 兜成 0，`nullif(x, 0)` 会把相抵的 x 置成 NULL）。「值为 None」这时
    有两种：分量列本身缺失，或公式把在场的分量置成了 NULL——后者靠最后的
    原始在场标志区分，摘要说「按公式为 NULL」而不是「缺失」。
    """
    row = result.rows[0]
    columns = list(result.columns)
    if isinstance(ratio_columns, FormulaOverall):
        def linear(terms: tuple[tuple[str, float], ...]) -> Decimal | None:
            total = Decimal(0)
            for column, coefficient in terms:
                if not column:
                    total += _to_decimal(coefficient)
                    continue
                if column not in columns:
                    return None
                value = row[columns.index(column)]
                if value is None:
                    return None
                total += _to_decimal(coefficient) * _to_decimal(value)
            return total

        raw_numerator = linear(ratio_columns.numerator)
        raw_denominator = linear(ratio_columns.denominator)
        if (
            ratio_columns.numerator_node is not None
            and ratio_columns.denominator_node is not None
        ):
            values = {
                str(column).lower(): _to_decimal(cell) if is_number(cell) else None
                for column, cell in zip(columns, row, strict=False)
            }
            numerator = _eval_formula_node(ratio_columns.numerator_node, values)
            denominator = _eval_formula_node(ratio_columns.denominator_node, values)
        else:
            numerator, denominator = raw_numerator, raw_denominator
    else:
        numerator_name, denominator_name = ratio_columns
        numerator = None if numerator_name not in columns else row[columns.index(numerator_name)]
        denominator = None if denominator_name not in columns else row[columns.index(denominator_name)]
        numerator = None if numerator is None else float(numerator)
        denominator = None if denominator is None else float(denominator)
        raw_numerator, raw_denominator = numerator, denominator
    numerator_label, denominator_label = _ratio_part_labels(ratio_columns)
    return (
        numerator, numerator_label, denominator, denominator_label,
        raw_numerator is not None, raw_denominator is not None,
    )


def build_headline(
    result: QueryResult,
    definition: str,
    measure_name: str = "",
    is_ratio: bool = False,
    ratio_columns: tuple[str, str] | FormulaOverall | None = None,
    *,
    is_distinct_count: bool = False,
    can_sum: bool = True,
    additivity_unproven: bool = False,
    truncated: bool = False,
) -> str:
    """用代码拼出回答里的数字部分——不让模型经手。

    单值直接给数；多行给行数、整体/合计、最高最低（带维度值），够用户对账。

    `is_ratio` 标记这个度量是不是比率。比率**不能跨行相加**：「近 7 天退款率」
    把 7 天的比率加起来得到 0.0212，是个没有任何含义的数，而它看着很正常。
    `ratio_columns` 是能拿到分子分母列时的 (分子列, 分母列)，用来算真正有意义的
    整体值 sum(分子)/sum(分母)；组合卡带系数/常数时是 `FormulaOverall`，按公式在
    区间分量聚合上重算。
    `is_distinct_count` 表示每组独立去重，跨组求和会重复计数。
    `can_sum=False` 表示本次结果的度量**不许可跨行求和**（平均值、去重计数等
    不可加指标，由调用方按与 SQL 层同一判定传入）：只给各行、极值与范围说明，
    不给「合计」——常规解读与降级路径必须传同一个值。
    `additivity_unproven=True` 表示「不可加」只是系统白名单还没证明（行级 CASE
    后求和、cast 包裹的求和等），不是业务事实；措辞要用「暂未证明」，不能把
    事实上可加的金额写成「不能相加」。
    `truncated=True` 表示结果只取了前 N 行（顶到行数上限，或 SQL 自带 LIMIT）：
    首段必须说清「只针对已展示的行」，禁止把样本算出来的数称作全量整体/合计。
    """
    if result.row_count == 0:
        return f"{definition}：查不到数据"

    measure = _measure_column(result, measure_name)

    if result.row_count == 1:
        partial = "（结果被截断，只取了前 1 行，不一定是全量）" if truncated else ""
        metric_value = None if measure is None else result.rows[0][measure]
        if is_ratio and ratio_columns is not None and metric_value is None:
            # 单行比率但指标列是 NULL：不再笼统说「该条件下没有数据」——
            # 按分量区分分母缺失（haven 只有退款 30）、分母为 0、分子缺失、
            # 公式把在场的分量置成 NULL，把拿到的分量值留给用户对账。
            numerator, num_label, denominator, den_label, raw_num, raw_den = (
                _single_row_ratio_parts(result, ratio_columns)
            )
            if numerator is not None or denominator is not None:
                if denominator is None:
                    if raw_den:
                        return (
                            f"{definition}：{num_label} = {format_number(numerator)}，"
                            f"分母（{den_label}）按公式为 NULL，比率未定义{partial}"
                        )
                    return (
                        f"{definition}：{num_label} = {format_number(numerator)}，"
                        f"分母（{den_label}）缺失，比率未定义{partial}"
                    )
                if numerator is None:
                    if raw_num:
                        return (
                            f"{definition}：{den_label} = {format_number(denominator)}，"
                            f"分子（{num_label}）按公式为 NULL，比率未定义{partial}"
                        )
                    return (
                        f"{definition}：{den_label} = {format_number(denominator)}，"
                        f"分子（{num_label}）缺失，比率未定义{partial}"
                    )
                if not denominator:
                    return (
                        f"{definition}：{num_label} = {format_number(numerator)}，"
                        f"分母（{den_label}）为 0，比率未定义{partial}"
                    )
                return (
                    f"{definition}：{num_label} = {format_number(numerator)}，"
                    f"{den_label} = {format_number(denominator)}，"
                    f"比率未定义（公式结果为 NULL）{partial}"
                )
            # 两侧分量都拿不到，退回下面的空值说明
        if measure is None:
            pairs = "｜".join(
                f"{c} = {format_number(v)}" for c, v in zip(result.columns, result.rows[0], strict=False)
            )
            return f"{definition}：{pairs}{partial}"
        if metric_value is None:
            # 聚合 + 无命中数据时会返回**一行 NULL**（不是零行），以前这一格走
            # `format_number(None)` → 「（空）」，和真正的"零行"说法不一致，用户也
            # 分不清是"没数据"还是"算出来是空"。这里说清楚，且明确不是 0。
            return f"{definition}：该条件下没有数据（聚合值为空，不是 0）{partial}"
        return f"{definition}：{format_number(metric_value)}{partial}"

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
    partial = "（结果被截断，只针对已展示的行，不是全量）" if truncated else ""

    if is_ratio:
        overall = _overall_ratio(result, ratio_columns)
        # 认得出是比率但拿不到分子分母列（比如单表比率按维度拆过），
        # 那就干脆不给聚合值——总比给一个把比率加起来的假数强。
        # 明说一句为什么没有，免得用户以为是漏了
        if overall is _OVERALL_NULL:
            # Q4：公式套在整段分量上算出 NULL（NULLIF 置空、分母缺失/为 0）。
            # 这不是「没算」，是 SQL 的空值规则明说整体未定义——只给逐行。
            middle = "整体未定义（整段分量套同一公式为 NULL），逐行如下"
        elif overall is None:
            middle = "比率不跨行相加，逐行如下"
        elif truncated:
            # 只取到前 N 行时，sum(分子)/sum(分母) 只是这 N 行的比率，
            # 不能叫「整体」——全量里还有没取回的行。
            middle = f"已展示 {result.row_count} 行内的比率 {format_number(overall)}{partial}"
        else:
            middle = f"整体 {format_number(overall)}"
    elif is_distinct_count:
        middle = f"各组独立去重，整体去重数需汇总查询{partial}"
    elif not can_sum:
        # 不可加指标的多行值（平均值、去重计数、比率之外的其他不可加形状）：
        # 只给逐行值、极值与范围说明，绝不把各行加起来冒充整体。
        # 措辞要分清「业务上不可加」和「系统还没证明可加」：后者只是当前
        # 白名单没覆盖行级 CASE / cast 包裹的求和，不能把可加金额说成不能加。
        if additivity_unproven:
            middle = f"系统暂未证明该指标可跨行相加，逐行如下{partial}"
        else:
            middle = f"该指标不能跨行相加，逐行如下{partial}"
    elif truncated:
        middle = (
            f"已展示 {result.row_count} 行合计 "
            f"{format_number(_sum_values([r[measure] for r in present]))}{partial}"
        )
    else:
        middle = f"合计 {format_number(_sum_values([r[measure] for r in present]))}"

    top_label = _row_label(result, top, dims)
    low_label = _row_label(result, low, dims)
    top_suffix = f"（{top_label}）" if top_label != "—" else ""
    low_suffix = f"（{low_label}）" if low_label != "—" else ""
    return (
        f"{definition}：共 {result.row_count} 行，{middle}；"
        f"最高 {format_number(top[measure])}{top_suffix}，"
        f"最低 {format_number(low[measure])}{low_suffix}"
    )


def _linear_value(result: QueryResult, terms: tuple[tuple[str, float], ...]) -> Decimal | None:
    """线性形式在区间分量聚合上的值：常数项 + Σ 系数 × 该列的行和。列缺失返回 None。

    行和用 `_decimal_sum`（数仓十进制精度）：float 求和会留下 1e-17 级的
    残差，相抵的分母不再是 0，比率被算成天文数字（B2）。"""
    columns = list(result.columns)
    total = Decimal(0)
    for column, coefficient in terms:
        if not column:
            total += _to_decimal(coefficient)
            continue
        if column not in columns:
            return None
        index = columns.index(column)
        column_sum = _decimal_sum([row[index] for row in result.rows])
        # 与旧 float 实现一致：整列全空按 0 贡献（`_sum_values` 空列表返回 0），
        # 只有列不存在才返回 None。
        total += _to_decimal(coefficient) * (column_sum if column_sum is not None else Decimal(0))
    return total


#: 整体值**算出来了、但按公式的空值规则是 NULL**（与「形状不可证、
#: 拿不到整体」区分：后者连算都不能算，前者是 SQL 明说未定义）。
_OVERALL_NULL = object()


def _column_sums(result: QueryResult) -> dict[str, Decimal | None]:
    """数值列的行和（数仓十进制精度）；整列全 NULL（或整列缺失）时该列为
    None——对应 SQL 里 SUM 空集 = NULL，而不是 0。

    **每个数值先按最短往返十进制文本转成 Decimal 再求和**：B2 里两组支付
    0.06、0.04 的 float 行和是 0.09999999999999999，套进
    `NULLIF(3 * payment - refund, 0)` 后 NULLIF 不再置空，比率被算成
    5.4×10¹⁵；Decimal 行和是精确的 0.10，整段分母为 0、整体标为未定义。
    """
    sums: dict[str, Decimal | None] = {}
    for index, column in enumerate(result.columns):
        values = [row[index] for row in result.rows if row[index] is not None]
        sums[str(column).lower()] = (
            _decimal_sum(values)
            if values and all(is_number(value) for value in values)
            else None
        )
    return sums


def _overall_ratio(
    result: QueryResult, ratio_columns: tuple[str, str] | FormulaOverall | None
) -> Any:
    """整体比率 = sum(分子) / sum(分母)。

    这是唯一有意义的跨行聚合方式：它等价于按分母加权的平均，
    而不是各行比率的算术平均（那样会被小额行的极端比率带偏）。
    组合卡的 `FormulaOverall` 两侧各自是线性形式：整体按公式在区间分量
    聚合上重算（`2 * refund / payment` 是 2×sum(refund)/sum(payment)，
    而不是把行值 0.2/0.4/1.2 相加）。

    有原样公式节点时按节点的空值规则在**整段分量行和**上求值：Q4 的
    `nullif(refund - payment, 0)` 整段 refund = payment 时给 NULL（返回
    `_OVERALL_NULL`），线性重算会静默给出 0——两者不是同一个数。
    """
    if ratio_columns is None:
        return None
    if isinstance(ratio_columns, FormulaOverall):
        if (
            ratio_columns.numerator_node is not None
            and ratio_columns.denominator_node is not None
        ):
            sums = _column_sums(result)
            numerator = _eval_formula_node(ratio_columns.numerator_node, sums)
            denominator = _eval_formula_node(ratio_columns.denominator_node, sums)
            if numerator is None or denominator is None or not denominator:
                # 公式在整段分量上算出 NULL（NULLIF 置空、除 0/除 NULL）：
                # 与「形状不可证」不同，这里是 SQL 明说整体未定义。
                return _OVERALL_NULL
            return numerator / denominator
        numerator = _linear_value(result, ratio_columns.numerator)
        denominator = _linear_value(result, ratio_columns.denominator)
        if numerator is None or denominator is None or not denominator:
            return None
        return numerator / denominator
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


_LONG_FLOAT_RE = re.compile(r"-?\d+\.\d{7,}")
_EXTREME_WORDS = (("最高", "max"), ("最大", "max"), ("最低", "min"), ("最小", "min"))
_LOW_TREND_RE = re.compile(r"逐日走低|连续下降|持续下降|一路走低|未出现回升|没有回升|一天比一天低")
_UP_TREND_RE = re.compile(r"逐日走高|连续上升|持续上升|一路走高|未出现回落|没有回落|一天比一天高")


def _format_raw_floats(text: str) -> str:
    """把解读里逐字照抄的原始浮点（0.9514849806574911）压成两位小数。"""
    def replace(match: re.Match[str]) -> str:
        try:
            return f"{float(match.group(0)):.2f}"
        except ValueError:
            return match.group(0)

    return _LONG_FLOAT_RE.sub(replace, text)


def _commentary_conflicts(commentary: str, result: QueryResult, measure_name: str) -> bool:
    """模型解读与结果集矛盾时返回 True（丢弃解读，只保留代码给的数字）。

    实测「期内未出现回升，逐日走低」写在从 4,398 回升到 5,214 的数据上，
    「20260922 达到最高」与同一回答 headline 的「最高 20260919」并存——
    数字部分是对的，人话部分却给了相反的结论。极值标签和走势这类事实
    由代码确定性核对，模型只有"解释"的自由。
    """
    if result.row_count < 2:
        return False
    measure = _measure_column(result, measure_name)
    if measure is None:
        return False
    present = [row for row in result.rows if row[measure] is not None]
    if not present:
        return False
    dims = _dimension_columns(result, measure)
    labels = {_row_label(result, row, dims) for row in present} - {"—"}
    label_values: dict[str, Any] = {}
    for row in present:
        label_values.setdefault(_row_label(result, row, dims), row[measure])
    top = max(present, key=lambda row: row[measure])
    low = min(present, key=lambda row: row[measure])
    for sentence in re.split(r"[。；;，,\n]", commentary):
        for word, kind in _EXTREME_WORDS:
            word_at = sentence.find(word)
            if word_at < 0:
                continue
            nearest: tuple[int, str] | None = None
            for label in labels:
                position = sentence.find(label)
                if position < 0:
                    continue
                distance = 0 if position <= word_at < position + len(label) else min(
                    abs(word_at - position), abs(word_at - (position + len(label)))
                )
                if nearest is None or distance < nearest[0]:
                    nearest = (distance, label)
            if nearest is None or nearest[0] > 20:
                continue
            label = nearest[1]
            value = label_values.get(label)
            if value is None:
                continue
            extreme = top[measure] if kind == "max" else low[measure]
            # 并列（所有值相等）不是矛盾：只有被点名的值确实离极值更远时才丢弃。
            if kind == "max" and value < extreme:
                return True
            if kind == "min" and value > extreme:
                return True
    values = [row[measure] for row in present]
    if len(values) >= 2:
        rising = any(next_value > value for value, next_value in itertools.pairwise(values))
        falling = any(next_value < value for value, next_value in itertools.pairwise(values))
        if _LOW_TREND_RE.search(commentary) and rising:
            return True
        if _UP_TREND_RE.search(commentary) and falling:
            return True
    return False


def interpret(
    question: str,
    result: QueryResult,
    definition: str,
    llm: LLMClient,
    model: str,
    max_rows: int = 50,
    measure_name: str = "",
    is_ratio: bool = False,
    ratio_columns: tuple[str, str] | FormulaOverall | None = None,
    *,
    is_distinct_count: bool = False,
    can_sum: bool = True,
    truncated: bool = False,
) -> str:
    """最终回答 = 代码给的数字 + 模型的解读。

    `can_sum=False` 时数字摘要与模型解读用同一规则：不写任何合计/整体，
    解读提示里也明确禁止模型跨行相加。
    `truncated=True` 时首段只描述已展示的行，解读提示禁止把样本说成全量。
    """
    headline = build_headline(
        result, definition, measure_name, is_ratio, ratio_columns,
        is_distinct_count=is_distinct_count, can_sum=can_sum, truncated=truncated,
    )

    rows = result.rows[:max_rows]
    lines = [", ".join(str(c) for c in result.columns)]
    lines += [", ".join("" if v is None else str(v) for v in row) for row in rows]
    if result.row_count > max_rows:
        lines.append(f"...（其余 {result.row_count - max_rows} 行略）")

    prompt = PROMPT.format(
        question=question,
        definition=definition,
        partition=result.partition or "（未提供）",
        row_count=result.row_count,
        data="\n".join(lines),
    )
    if measure_name in ("refund_count", "refund_amount"):
        prompt += (
            "\n- 如果用户问「正常吗」且结果是单日零退款：直接说「正常，单日没有发生是"
            "常见波动」，不要再说「无法判断」；也不要声称做过历史对比。"
        )
    if truncated:
        prompt += (
            f"\n- 结果被截断，只取了前 {result.row_count} 行：上面的数字只针对已展示的行，"
            "不是全量。不要把已展示行的值说成全量结论。"
        )
    if is_distinct_count and result.row_count > 1:
        prompt += "\n- 各组独立去重。只比较各组结果，不能相加或推算整体去重数。"
    if not can_sum and result.row_count > 1:
        prompt += "\n- 这些行的数值不能跨行相加（合计没有意义）。只比较各行的值，不要写合计或整体。"
    commentary = llm.complete(SYSTEM, prompt, model=model, max_tokens=800).strip()
    commentary = _format_raw_floats(commentary)
    if _commentary_conflicts(commentary, result, measure_name):
        # 矛盾解读宁可不要：数字部分已经完整，留一段和它对冲的"人话"只会误导。
        logger.info("解读与结果集矛盾，已丢弃：chars=%d", len(commentary))
        return headline
    logger.info("解读完成 chars=%d", len(commentary))
    return f"{headline}\n\n{commentary}"
