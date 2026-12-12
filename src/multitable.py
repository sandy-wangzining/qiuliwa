"""多表指标的 SQL 拼装。

单表指标的 SQL 交给模型写（护栏事后核对）；多表指标不——**这里的 SQL 由代码拼**。

理由是关联错误的表现形式太隐蔽，和本系统最怕的失败模式（跑通了但数不对）完全重合：

    求和类：退款表关联支付表算退款率，一笔支付对上三笔退款，
            sum(amount) 直接翻三倍，结果看着完全正常。
    去重类：角色CTR 的关联键是 dt + agent_id + uid 三个。漏掉 uid，
            一个用户曝光 3 个角色、进 1 个页面就匹配出 3 行；
            换成 sum() 计数就翻倍，用 count(distinct) 才侥幸不出错。

这两类错误在界面上没有任何异常信号——数字是通的、图是画得出来的。
所以拼装规则必须写死在代码里，模型没有插手的机会。卡片声明「分量 + 关联规则」，
代码负责生成，和知识库边界那条「约束留代码强制」是同一个道理。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlglot import exp

from src.catalog import MetricCatalog
from src.models import MetricCard, MetricComponent, QueryConditions
from src.partition import render_card_filters, time_grain_sql
from src.sql_expression import _IDENTIFIER, bare_measure, parse_expression

# 本轮开放的产品维度。它必须是**两侧来源表都有的物理字符串列**，
# 且组合卡与引用的单表卡都显式声明，才允许用它分组或筛选。
PRODUCT_DIMENSION = "app_name"
# 只在产品组合下开放的时间粒度：日、周、月。季/年仍可纯按时间看，
# 但和产品组合时的周期去重/重算路径不在本轮交付范围。
PRODUCT_TIME_GRAINS = frozenset({"day", "week", "month"})

#: 全外关联合并双侧空键用的哨兵值（Q5）。MaxCompute 的 JOIN 不允许 OR
#: 条件（ODPS-0130252），两侧各自把 NULL 键映射到这个哨兵再按等号对齐，
#: 外侧 NULLIF 还原成 NULL。前缀选得很偏，正常产品键不会撞上。
_NULL_JOIN_KEY = "__qiuliwa_null_key__"

_STRING_TYPES = frozenset({"string", "varchar", "char"})


@dataclass(frozen=True)
class ProductSupport:
    """组合卡能不能按产品分组/筛选，以及为什么不能。

    `problems` 是**双侧核对**失败（引用漂移、缺声明等）：会连默认查询一起
    拦住（validate_card 把它并入卡片问题）。
    `group_problems` 是**分组路径**的限制（如明细关联卡的两侧独立聚合编译器
    未实现）：默认口径仍可查，只是按产品拆解在执行前明确拒绝。
    """

    declared: bool = False
    problems: tuple[str, ...] = ()
    group_problems: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return self.declared and not self.problems

    @property
    def group_enabled(self) -> bool:
        return self.enabled and not self.group_problems

    @property
    def reason(self) -> str:
        return "；".join(self.problems)

    @property
    def group_reason(self) -> str:
        return "；".join([*self.problems, *self.group_problems])


@dataclass(frozen=True)
class ComponentLayer:
    """组合 SQL 里**真正聚合的那个分量查询**，供护栏逐层核对。"""

    key: str
    sql: str
    filters: tuple[str, ...] = ()
    time_expressions: tuple[str, ...] = ()
    # 本层 GROUP BY 的**完整**目标键（时间粒度表达式 + 分组维度）：
    # 护栏要求分组键集合与之一致——多一个键粒度变细、少一个键分量错聚合。
    group_by: tuple[str, ...] = ()


@dataclass(frozen=True)
class AssembledSql:
    """组合卡拼装结果：完整 SQL + 各分量层（旧形状没有层）。"""

    sql: str
    layers: tuple[ComponentLayer, ...] = ()
    # 显式按天时 SQL 是**投影**（外层无 GROUP BY，日期列改名 stat_date），
    # 护栏对它的时间粒度义务（GROUP BY 一等分组项）不适用。
    projected_day: bool = False
    # 最终 JOIN 的期望形状：护栏核对 ON 键集合与方向（少一个关联键，
    # 同一用户被重复计数而界面完全正常——这是最贵的那类错误）。
    join_on: tuple[str, ...] = ()
    join_type: str = ""

# 分量在 SQL 里的表别名：t1、t2……
_ALIAS = "t{}"

# 标识符或字符串字面量。字面量整段跳过，避免把 'ios' 里的 ios 当成列名加上前缀。
_TOKEN = re.compile(r"'(?:[^']|'')*'|\b([A-Za-z_]\w*)\b")

# compute.expression 里出现的 SQL 关键字 / 类型名，不是分量引用。
# 校验器会把"不认识的标识符"当成分量写错，这类词得放过——
# 否则 `cast(refund as double)` 会被判错，逼着维护者删掉 cast。
_EXPRESSION_KEYWORDS = frozenset(
    {
        "as", "and", "or", "not", "null", "case", "when", "then", "else", "end", "is", "in",
        "interval", "distinct", "cast", "try_cast",
        "int", "bigint", "smallint", "tinyint", "double", "float", "decimal", "string",
        "varchar", "char", "boolean", "date", "datetime", "timestamp", "binary",
    }
)


def component_aliases(card: MetricCard) -> dict[str, str]:
    return {component.key: _ALIAS.format(i + 1) for i, component in enumerate(card.components)}


def output_dimensions(card: MetricCard) -> list[str]:
    """产出维度 = 关联键里去掉只用于对齐的 extra_keys。

    明细关联时 extra_keys（如 uid）参与 ON、参与去重，但不进 GROUP BY——
    按用户分组出来的结果没人要看，那不是指标的口径。
    """
    join = card.join
    return [key for key in join.keys if key not in join.extra_keys]


def _normalized_equivalent_tree(node: exp.Expression) -> exp.Expression:
    """规范可安全规范的部分后返回**副本**：顶层输出别名解包、已声明的普通标识符
    （含表限定与引号标记）与 Anonymous 函数名统一小写。

    其余语义参数全部保留，靠 sqlglot 节点自身的结构相等比较：字面量类型与字符
    （`'1'` ≠ `1`、`'IOS'` ≠ `'ios'`）、CAST 目标类型（bigint ≠ double）、
    函数名（不同 Anonymous 函数 ≠）、布尔值（TRUE ≠ FALSE）都参与比较——
    逐类型手工列举必然漏项（此前通用分支丢 `Boolean.this` 与 `Literal.is_string`，
    把过滤漂移判成一致）。
    """
    tree = node.copy()
    if isinstance(tree, exp.Alias):
        return _normalized_equivalent_tree(tree.this)
    for column in tree.find_all(exp.Column):
        for part in column.parts:
            if isinstance(part, exp.Identifier) and _IDENTIFIER.fullmatch(part.name):
                part.set("this", part.name.lower())
                part.set("quoted", False)
    for function in tree.find_all(exp.Anonymous):
        if isinstance(function.this, str) and _IDENTIFIER.fullmatch(function.this):
            function.set("this", function.this.lower())
    return tree


def equivalent_sql(left: str, right: str) -> bool:
    """两个受限 SQL 表达式在语法上是否等价（解析成 AST 再比较）。

    只规范**可安全规范的**标识符与语法：标识符大小写（`PAY_SOURCE` 与 `pay_source`
    是同一列）、函数名大小写（`SUM` 与 `sum` 是同一聚合）、空白和输出别名
    （`sum(amount) AS pay` 与 `sum(amount)` 是同一个聚合式）。
    字符串字面量按解析后的**实际字符与类型**比较——大小写、内嵌空白、转义都有
    业务含义（`pay_source = 'IOS'` 与 `'ios'` 是两个口径，旧实现的整串小写会把它们
    判成一致而放行一个错的组合）。CAST 目标类型、函数名、布尔值同样按节点本身
    比较（`cast(amount as bigint)` ≠ `cast(amount as double)`、`TRUE` ≠ `FALSE`）。
    任一侧解析失败都返回 False：宁可报差异拒绝组合查询，也不做会误判一致的
    字符串近似比较。
    """
    try:
        left_tree = parse_expression(left, allow_agg=True)
        right_tree = parse_expression(right, allow_agg=True)
    except ValueError:
        return False
    return _normalized_equivalent_tree(left_tree) == _normalized_equivalent_tree(right_tree)


def _equivalent_filters(left: list[str], right: list[str]) -> bool:
    """固定过滤清单按 AST 逐条等价。条数与顺序即口径的一部分，与旧实现一致。"""
    return len(left) == len(right) and all(
        equivalent_sql(a, b) for a, b in zip(left, right, strict=True)
    )


def expression_additivity(expression: str) -> tuple[bool, str]:
    """一个聚合表达式能不能跨不相交分组做二次求和（共享判定）。

    只认两种**可证明可加**的形状：
      - 普通顶层 `SUM(物理列)`；
      - 无条件的 `COUNT(1)` / `COUNT(*)`——它们数的是行，互斥分区上的行数
        直接相加就是总数。

    其余形状（条件求和、coalesce 包裹、带distinct、多个列运算、平均值、
    `COUNT(物理列)` 等未证实的计数）一律不证可加。宁可对一张可加的卡
    保守地只给逐日，也不能给一个看着正常的错数。
    """
    text = bare_measure(expression).strip()
    try:
        tree = parse_expression(text, allow_agg=True)
    except ValueError:
        return False, f"聚合式 `{text}` 不是可验证的受限表达式"
    # `cast(sum(...) as decimal(19,4))` 只是精度包装：跨组求和后 cast 与
    # 先 cast 再相加最多差最后一位的四舍五入，不影响可加性。
    while isinstance(tree, exp.Cast):
        tree = tree.this
    if isinstance(tree, exp.Count) and not tree.find(exp.Distinct):
        if isinstance(tree.this, exp.Star):
            return True, ""
        # `count(1)` 是行数；字符串字面量或别的列不在这里放行。
        if (
            isinstance(tree.this, exp.Literal)
            and not tree.this.is_string
            and str(tree.this.this).strip() == "1"
        ):
            return True, ""
        return False, f"聚合式 `{text}` 不是可验证的计数（只认 count(1)/count(*)）"
    if not isinstance(tree, exp.Sum):
        shape = type(tree).__name__.lower()
        return False, f"聚合式 `{text}` 不是普通求和（{shape}）"
    if tree.find(exp.Distinct):
        return False, f"聚合式 `{text}` 带 DISTINCT，不能跨组相加"
    if tree.this.find(exp.AggFunc) or tree.this.find(exp.Window):
        return False, f"聚合式 `{text}` 的求和参数里还有聚合/窗口函数，不能跨组相加"
    # 行级表达式（coalesce、case、算术）逐行求值后求和，跨不相交分组天然可加。
    return True, ""


def component_additivity(component: MetricComponent) -> tuple[bool, str]:
    """分量能不能跨不相交分组做二次求和。

    这是**关联阶段之外**的一层判定：即使 `pre_aggregate=True` 已经先聚合再关联，
    聚合表达式本身也可能不可加（`count(distinct user_id)`、`sum(distinct x)`、
    平均值等）。把每天的去重人数加总成一周，得到的是「按天相加的人数」，
    而正确值要在原始明细里重新去重——两者不一样，后者才是口径。
    """
    addable, reason = expression_additivity(component.value)
    if addable:
        return True, ""
    return False, f"分量 {component.key} 的{reason}"


def metric_row_additivity(card: MetricCard) -> tuple[bool, str]:
    """卡片度量的**多行结果**能不能跨行求和（摘要与 SQL 层读同一判定）。

    比率走 sum(分子)/sum(分母)、去重计数各自独立，这里只管普通度量：
    多表看全部分量（与 `_build_product_core` 等编译器共用 `non_additive_components`），
    单表看 compute.expression。摘要只有在能证明可加时才给「合计」。
    """
    if card.is_multi_table:
        problems = non_additive_components(card)
        if problems:
            return False, "；".join(reason for _, reason in problems)
        expression = bare_measure(card.compute.expression).strip()
        is_ratio = card.compute.is_ratio
        if is_ratio is None:
            is_ratio = "/" in expression
        if is_ratio:
            # 比率整体值走 _ratio_hint 的 sum(分子)/sum(分母)（拿不到就逐行），
            # 这里只判普通度量的行和。声明 is_ratio=False 的卡即使含「/」也按
            # 普通度量走线性判定，不能靠字符串里的斜杠直接批准行和。
            return True, ""
        keys = {component.key for component in card.components}
        form = linear_component_form(expression, keys)
        if form is None:
            return False, (
                f"公式 `{expression}` 不是线性形式，行值不能跨行相加；"
                f"整体需按公式在整段分量上重算，摘要只给逐行与范围"
            )
        terms, unsafe = form
        if terms.get("", 0.0) != 0.0:
            # 带非零常数项：每行都减同一个常数，行和 = 公式在分量聚合上的值
            # − 常数 × (行数 − 1)，两者不等（`pay + 2 * refund - 3` 三行合计
            # 471，整段套公式是 477）。不证可加，只给逐行与范围。
            return False, (
                f"公式 `{expression}` 带非零常数项，行和与整段套公式不一致，"
                f"不能跨行相加；摘要只给逐行与范围"
            )
        if unsafe:
            # 全外关联下支付独有键会留下 NULL 分量：没被直接 coalesce(·, 0)
            # 兜底的每次出现（裸引用、nullif 包装、整体兜底的内部分量）都会
            # 让行值丢掉或扩散，行和与整段套公式不一致（`payment + refund`
            # 两行 110/NULL 行和 110，整段是 210）。不证 NULL 安全，只给逐行。
            return False, (
                f"公式 `{expression}` 的分量 {'、'.join(sorted(unsafe))} 存在没有"
                f"直接 coalesce(·, 0) 兜底的引用（裸引用/nullif/整体兜底），"
                f"NULL 行的行值会丢掉或扩散，行和与整段套公式不一致；摘要只给逐行与范围"
            )
        return True, ""
    addable, reason = expression_additivity(card.compute.expression)
    if addable:
        return True, ""
    return False, f"度量表达式 `{card.compute.expression}` 不能跨行相加：{reason}"


class _UnsupportedForm(Exception):
    """表达式形状不在「系数 × 分量 + 常数」的安全范围内。"""


def _literal_float(node: exp.Literal) -> float:
    try:
        return float(node.this)
    except (TypeError, ValueError):
        raise _UnsupportedForm from None


def _is_zero_literal(node: exp.Expression) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and _literal_float(node) == 0.0


def _scalar_operand(node: exp.Mul) -> tuple[float | None, exp.Expression | None]:
    """乘法里一侧是数字常量时返回 (常量, 另一侧)；否则 (None, None)。"""
    if isinstance(node.this, exp.Literal) and not node.this.is_string:
        return _literal_float(node.this), node.expression
    if isinstance(node.expression, exp.Literal) and not node.expression.is_string:
        return _literal_float(node.expression), node.this
    return None, None


def _walk_linear_form(
    node: exp.Expression,
    sign: float,
    keys: set[str] | None,
    terms: dict[str, float],
    unsafe: set[str] | None = None,
) -> None:
    """把 AST 节点按线性形式折算进 terms（{分量 key: 系数, "": 常数}）。

    只认 Add/Sub/Mul(数字常量)/Div(数字常量)/Neg/括号、`coalesce(x, 0)` /
    `nullif(x, 0)` 零兜底、分量 key 列和数字字面量；其余形状
    （其它函数、两列相乘、嵌套除号、case 等）抛 `_UnsupportedForm`——
    这些形状的行和与「公式套在整段分量聚合上」不相等，不能证明整体可算。

    NULL 安全按**每一次出现**独立判定，只认直接 `coalesce(分量, 0)` 一种保护：
    - 裸引用（`payment + refund`、`… + refund` 的第三个加项）：NULL 行的行值
      要么整行丢掉要么扩散，行和 ≠ 整段套公式；
    - `nullif(分量, 0)` **不是**保护——它自己会引入 NULL（分量为 0 或 NULL
      都是 NULL），行和同样不可证；
    - `coalesce(复合式, 0)` 整体兜底不保护内部分量。
    不安全的每次出现都进 `unsafe` 集合；只有它为空才允许普通行和。
    """
    if isinstance(node, exp.Paren):
        _walk_linear_form(node.this, sign, keys, terms, unsafe)
        return
    if isinstance(node, exp.Add):
        _walk_linear_form(node.this, sign, keys, terms, unsafe)
        _walk_linear_form(node.expression, sign, keys, terms, unsafe)
        return
    if isinstance(node, exp.Sub):
        _walk_linear_form(node.this, sign, keys, terms, unsafe)
        _walk_linear_form(node.expression, -sign, keys, terms, unsafe)
        return
    if isinstance(node, exp.Neg):
        _walk_linear_form(node.this, -sign, keys, terms, unsafe)
        return
    if isinstance(node, exp.Mul):
        scalar, other = _scalar_operand(node)
        if scalar is None or other is None:
            raise _UnsupportedForm
        _walk_linear_form(other, sign * scalar, keys, terms, unsafe)
        return
    if isinstance(node, exp.Div):
        if isinstance(node.expression, exp.Literal) and not node.expression.is_string:
            _walk_linear_form(node.this, sign / _literal_float(node.expression), keys, terms, unsafe)
            return
        raise _UnsupportedForm
    if isinstance(node, exp.Coalesce):
        # `coalesce(x, 0)` 的零兜底不改变线性形状；只认「一个参数 + 第二参为 0」。
        # sqlglot 里 `this` 是第一个参数，其余在 `expressions` 里。
        if len(node.expressions) == 1 and _is_zero_literal(node.expressions[0]):
            if isinstance(node.this, exp.Column):
                # 直接 `coalesce(分量, 0)`：唯一被认作 NULL 安全的行和形态。
                name = node.this.name.lower()
                if keys is not None and name not in keys:
                    raise _UnsupportedForm
                terms[name] = terms.get(name, 0.0) + sign
                return
            # 整体兜底（coalesce(复合式, 0)）不是分量级保护，内部分量按裸引用计。
            _walk_linear_form(node.this, sign, keys, terms, unsafe)
            return
        raise _UnsupportedForm
    if isinstance(node, exp.Nullif):
        # `nullif(x, 0)`：二元函数，第二参在 `expression` 里。它自己会引入
        # NULL（x 为 0 或 NULL 时），**不**是行和意义上的保护。
        if _is_zero_literal(node.expression):
            _walk_linear_form(node.this, sign, keys, terms, unsafe)
            return
        raise _UnsupportedForm
    if isinstance(node, exp.Column):
        name = node.name.lower()
        if keys is not None and name not in keys:
            raise _UnsupportedForm
        terms[name] = terms.get(name, 0.0) + sign
        if unsafe is not None:
            unsafe.add(name)
        return
    if isinstance(node, exp.Literal) and not node.is_string:
        terms[""] = terms.get("", 0.0) + sign * _literal_float(node)
        return
    raise _UnsupportedForm


def linear_component_form(
    expression: str, component_keys: set[str] | None = None,
) -> tuple[dict[str, float], set[str]] | None:
    """表达式能否拆成「系数 × 分量 + 常数」的线性形式；不能返回 None。

    返回 (系数表, 不安全分量集合)：`unsafe` 收集每一处**没有直接
    `coalesce(分量, 0)` 兜底**的分量出现（含裸引用与 nullif 包装）。这是组合卡
    「行值能不能直接相加」的共享判定：线性、无常数、全部分量出现都 NULL 安全时，
    行和才等于公式套在整段分量聚合上的值；`pay * refund` 这类乘积形状两者不等，
    无法证明整体可算，只能展示逐行与范围。
    """
    try:
        tree = parse_expression(bare_measure(expression).strip())
    except ValueError:
        return None
    terms: dict[str, float] = {}
    unsafe: set[str] = set()
    try:
        _walk_linear_form(tree, 1.0, component_keys, terms, unsafe)
    except _UnsupportedForm:
        return None
    return terms, unsafe


def ratio_linear_forms(
    expression: str, component_keys: set[str]
) -> tuple[dict[str, float], dict[str, float]] | None:
    """比率表达式两侧能否各自拆成线性形式；返回 (分子, 分母)，不能返回 None。

    顶层必须是 `A / B`，或数字常量 × `(A / B)`（系数并入分子）。除号只允许
    出现在最外层：嵌套除号（`a / (b / c)`）或两侧带其它函数/乘积形状时，
    整体值不能按「区间分量聚合套公式」证明，退成逐行展示。
    """
    try:
        tree = parse_expression(bare_measure(expression).strip())
    except ValueError:
        return None
    coefficient = 1.0
    if isinstance(tree, exp.Paren):
        tree = tree.this
    numerator: dict[str, float] = {}
    denominator: dict[str, float] = {}
    try:
        if isinstance(tree, exp.Div):
            numerator_node, denominator_node = tree.this, tree.expression
        elif isinstance(tree, exp.Mul):
            scalar, other = _scalar_operand(tree)
            if other is not None and isinstance(other, exp.Paren):
                other = other.this
            if scalar is None or not isinstance(other, exp.Div):
                return None
            coefficient = scalar
            numerator_node, denominator_node = other.this, other.expression
        else:
            return None
        _walk_linear_form(numerator_node, 1.0, component_keys, numerator)
        _walk_linear_form(denominator_node, 1.0, component_keys, denominator)
    except _UnsupportedForm:
        return None
    if coefficient != 1.0:
        numerator = {key: value * coefficient for key, value in numerator.items()}
    return numerator, denominator


def ratio_formula_nodes(
    expression: str,
) -> tuple[exp.Expression, exp.Expression] | None:
    """比率表达式的 (分子节点, 分母节点)，保留原样的函数形状。

    `ratio_linear_forms` 只拿「系数 × 分量 + 常数」的线性系数，`nullif(x, 0)`
    和 `coalesce(x, 0)` 都被摊平成同一列。整体值要「复用同一公式套在整段
    分量上」，线性系数丢掉的空值规则（Q4：整段 refund = payment 时
    `nullif(refund - payment, 0)` 给 NULL，线性重算却给 0）只有原 AST 才
    保留得住——摘要层用这套节点按 SQL 空值语义重算整体与单行分量。

    形状约定与 `ratio_linear_forms` 完全一致：顶层 `A / B`，或常量 × `(A / B)`
    （系数折进分子节点），其余返回 None。
    """
    try:
        tree = parse_expression(bare_measure(expression).strip())
    except ValueError:
        return None
    if isinstance(tree, exp.Paren):
        tree = tree.this
    if isinstance(tree, exp.Div):
        return tree.this, tree.expression
    if isinstance(tree, exp.Mul):
        scalar, other = _scalar_operand(tree)
        if other is not None and isinstance(other, exp.Paren):
            other = other.this
        if scalar is not None and isinstance(other, exp.Div):
            coefficient = exp.Literal.number(f"{scalar:g}")
            return exp.Mul(this=coefficient, expression=other.this), other.expression
    return None


def non_additive_components(card: MetricCard) -> list[tuple[str, str]]:
    """卡片的不可加分量清单 [(key, 原因)]。空列表表示全部可二次求和。"""
    problems: list[tuple[str, str]] = []
    for component in card.components:
        addable, reason = component_additivity(component)
        if not addable:
            problems.append((component.key, reason))
    return problems


def _additivity_unproven(component: MetricComponent) -> bool:
    """这个「不可加」是系统还没证明，还是业务事实？

    `cast(sum(...))`、行级 CASE 后求和这类聚合式在互斥分区上其实是可加的，
    只是当前白名单没覆盖；回答里必须说「系统暂未证明可跨行相加」，不能把
    可加金额写成「不能相加」。去重计数、`sum(distinct)`、平均值则是业务上
    真的不可加，措辞反过来不能弱化成「未证明」。
    """
    text = bare_measure(component.value).strip()
    try:
        tree = parse_expression(text, allow_agg=True)
    except ValueError:
        # 解析不了就按最保守的「未证明」说话，不能断言业务上不可加。
        return True
    # Hive 方言把 `cast(...)` 解析成 TryCast（`exp.Cast` 的子类）：先剥掉
    # 这层类型转换，再判断里面是不是可加的求和。`cast(sum(...))` 在互斥分区
    # 上可加，只是白名单还没证明，不能算成业务事实上的不可加。
    while isinstance(tree, (exp.Cast, exp.Paren)):
        tree = tree.this
    if isinstance(tree, exp.Count):
        return tree.find(exp.Distinct) is None
    if isinstance(tree, exp.Sum):
        if tree.find(exp.Distinct):
            return False
        return not isinstance(tree.this, exp.Column)
    return False


def unproven_additivity(card: MetricCard) -> bool:
    """不可加分量是否**全部**属于「系统还没证明可加」的形态。

    只要有一个分量是业务事实上不可加（去重计数、平均值等），整张卡片就不能
    说成「未证明」——那种情况「不能相加」才是准确描述。
    """
    problems = non_additive_components(card)
    if not problems:
        return False
    keys = {key for key, _ in problems}
    return all(
        _additivity_unproven(component)
        for component in card.components
        if component.key in keys
    )


def _string_column(schema, column: str) -> bool:
    for item in getattr(schema, "columns", []) or []:
        if item.name.lower() == column.lower():
            return str(item.type).split("<", 1)[0].strip().lower() in _STRING_TYPES
    return False


def product_capability(card: MetricCard, kb: MetricCatalog) -> ProductSupport:
    """组合卡按产品取数的能力（声明并双侧核对通过才开放）。

    只有两种信号都具备才进入核对：分量写了 `metric_ref`，或组合卡显式把
    `app_name` 写进了 entity_columns。旧的无引用卡不反向猜测指标，保持原能力。
    核对失败时**只禁用产品路径**，其他单表仍可加载和执行；查询层会把
    具体差异说给人看，不静默退回一个别的口径。
    """
    if not card.is_multi_table:
        return ProductSupport()
    declared = any(component.metric_ref for component in card.components) or any(
        column.name == PRODUCT_DIMENSION for column in card.entity_columns
    )
    if not declared:
        return ProductSupport()

    problems: list[str] = []
    group_problems: list[str] = []
    combined = next(
        (column for column in card.entity_columns if column.name == PRODUCT_DIMENSION), None
    )
    if combined is None:
        problems.append(f"组合卡没有在 entity_columns 声明 {PRODUCT_DIMENSION}")
    elif combined.expression:
        problems.append(f"组合卡的 {PRODUCT_DIMENSION} 必须是物理列，不能是计算维度")

    # 产品分组走「两侧先按目标键聚合、再按完整共享键关联」的编译器，它只对
    # **可独立聚合**的组合卡成立（pre_aggregate=true）。明细关联卡先按业务键
    # （含 user_id 等 extra_keys）对齐再去重计数：按产品分组会把两侧各自聚合、
    # 丢掉关联键，同一用户在产品间被重复计数（0% 能静默变成 100%）。
    # 对应编译路径未实现前，明确拒绝而不是换一个口径执行——但这只是**分组**
    # 限制：默认的明细关联口径不受影响（见 ProductSupport 的说明）。
    if not card.join.pre_aggregate:
        group_problems.append(
            f"组合卡是明细关联（pre_aggregate=false，关联键含 "
            f"{'、'.join(card.join.extra_keys) or '无 extra_keys'}），"
            f"产品分组会丢掉关联键、把两侧各自聚合，同一用户会被重复计数；"
            f"当前只支持预聚合组合卡按产品查询"
        )

    for component in card.components:
        if not component.metric_ref:
            problems.append(f"分量 {component.key} 缺少 metric_ref，无法确认口径来源")
            continue
        try:
            source = kb.match_metric(component.metric_ref)
        except Exception:  # noqa: BLE001 — 未知引用就是卡片问题，统一报差异
            problems.append(
                f"分量 {component.key} 引用的指标 `{component.metric_ref}` 不在当前模式"
            )
            continue
        if source.metric != component.metric_ref:
            problems.append(
                f"分量 {component.key} 的引用 `{component.metric_ref}` 未精确命中指标"
            )
            continue
        if source.is_multi_table:
            problems.append(f"分量 {component.key} 引用了复合指标 `{source.metric}`，不允许链式引用")
            continue
        if source.rolling_window:
            problems.append(f"分量 {component.key} 引用的 `{source.metric}` 是滚动窗口口径")
        if source.source_table.replace("`", "").lower() != component.table.replace("`", "").lower():
            problems.append(
                f"分量 {component.key} 的来源表 {component.table} 与引用指标 "
                f"`{source.metric}` 的 {source.source_table} 不一致"
            )
        if not equivalent_sql(source.compute.expression, component.value):
            problems.append(
                f"分量 {component.key} 的聚合式 `{component.value}` 与引用指标 "
                f"`{source.metric}` 的 `{bare_measure(source.compute.expression)}` 不一致"
            )
        if not _equivalent_filters(source.required_filters, component.filters):
            problems.append(
                f"分量 {component.key} 的固定过滤与引用指标 `{source.metric}` 的 "
                f"required_filters 不一致"
            )
        if (
            source.partition.key != card.partition.key
            or source.partition.format != card.partition.format
            or source.partition.timezone != card.partition.timezone
        ):
            problems.append(
                f"分量 {component.key} 引用的指标 `{source.metric}` 分区声明与组合卡不一致"
            )
        if not any(
            column.name == PRODUCT_DIMENSION and not column.expression
            for column in source.entity_columns
        ):
            problems.append(
                f"分量 {component.key} 引用的指标 `{source.metric}` 没有声明 {PRODUCT_DIMENSION}"
            )
        try:
            schema = kb.table(component.table)
        except Exception:  # noqa: BLE001 — 表不在知识库由 validate_card 报
            continue
        if not _string_column(schema, PRODUCT_DIMENSION):
            problems.append(
                f"分量 {component.key} 的来源表 {schema.bare_name} 没有可用的字符串列 {PRODUCT_DIMENSION}"
            )

    return ProductSupport(
        declared=True,
        problems=tuple(dict.fromkeys(problems)),
        group_problems=tuple(dict.fromkeys(group_problems)),
    )


# ---------------------------------------------------------------------------
# 校验：写卡片时就该发现的问题，不要留到查数时才炸
# ---------------------------------------------------------------------------


#: check_saved_queries 里按时间粒度词跳过的维度词：它们走时间解析，不算业务维度。
_SAVED_TIME_GRAIN_WORDS = frozenset(
    {"天", "日", "每天", "按天", "周", "周粒度", "月", "季", "年", "月度", "日度"}
)


def _local_dimension_column(card: MetricCard, word: str) -> str | None:
    """把已保存条件里的维度词对到候选卡片的声明字段（与编译期同一份声明口径）。

    只按候选卡片 entity_columns 的声明匹配：列名全等、描述全等、词在描述里或
    描述在词里（唯一命中才算）。匹配不上返回 None——候选卡片没有声明这个维度。
    """
    needle = (word or "").strip().lower()
    if not needle:
        return None
    for column in card.entity_columns:
        if column.name.lower() == needle:
            return column.name
    for column in card.entity_columns:
        if column.desc and column.desc.strip().lower() == needle:
            return column.name
    hits = [
        column.name for column in card.entity_columns
        if column.desc and (needle in column.desc.lower() or column.desc.lower() in needle)
    ]
    return hits[0] if len(hits) == 1 else None


def check_saved_queries(
    candidate: MetricCard,
    saved: list[tuple[str, QueryConditions]],
    kb: MetricCatalog,
) -> list[str]:
    """候选卡片变更后，重编译代表性已保存条件，返回受影响问题清单（PRD 设计约束 3）。

    发布前用候选卡片核对少量代表性的已保存条件：卡片自身校验、指标 ID、
    条件引用的筛选字段（可筛选维度）与分组维度（可分组维度）。移除仍被使用的
    维度时，这里报出受影响的查询样例，而不是等用户复跑才发现「条件丢了」。
    返回空清单表示这批已保存条件都能按候选卡片原样复跑。
    """
    problems: list[str] = []
    if candidate.is_multi_table:
        for problem in validate_card(candidate, kb):
            problems.append(f"候选卡片「{candidate.qualified}」校验未通过：{problem}")
        support = product_capability(candidate, kb)
        filterable = {PRODUCT_DIMENSION} if support.enabled else set()
        groupable = {PRODUCT_DIMENSION} if support.group_enabled else set()
    else:
        try:
            schema = kb.table(candidate.source_table)
        except Exception:  # noqa: BLE001 — 表不在知识库时只按声明字段判
            schema = None
        table_columns = {column.name.lower() for column in schema.columns} if schema else set()
        declared = {column.name for column in candidate.entity_columns}
        blocked = {candidate.partition.key.lower(), *(
            name.lower() for name in candidate.blocked_filters
        )}
        filterable = (table_columns | {name.lower() for name in declared}) - blocked
        groupable = declared

    for question, conditions in saved:
        sample = f"样例「{question}」"
        if conditions.metric != candidate.metric:
            problems.append(
                f"{sample}：条件引用的指标 ID「{conditions.metric}」与候选卡片"
                f"「{candidate.metric}」不一致"
            )
            continue
        if conditions.plan is not None:
            # HAVING 只筛选本轮指标的聚合值（AggregateFilter 只有 op/value，
            # 没有 column），不是可筛选字段——字段核对只看行级 filters，
            # 指标聚合阈值只要指标 ID 一致就一直可用（上面已对过 ID）。
            for item in conditions.plan.filters:
                if item.column.lower() not in {name.lower() for name in filterable}:
                    problems.append(
                        f"{sample}：字段「{item.column}」不再可筛选"
                        f"（当前可筛选：{'、'.join(sorted(filterable)) or '无'}）"
                    )
        for word in conditions.dimensions:
            if word.strip() in _SAVED_TIME_GRAIN_WORDS:
                continue
            column = _local_dimension_column(candidate, word)
            if column is None or column not in groupable:
                problems.append(
                    f"{sample}：维度「{word}」不再可分组"
                    f"（当前可分组：{'、'.join(sorted(groupable)) or '无'}）"
                )
    return problems


def _unwrap_parens(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _zero_when_missing_guarded(expression: str, key: str) -> bool:
    """`missing: zero` 的分量在公式里每一次出现是否都被 `coalesce(key, 0)` 兜底。

    缺分区时子查询不产出行，FULL JOIN 后该分量是 NULL。没有直接兜底的话，
    行值会是 NULL（或把 NULL 扩散出去），而不是卡片承诺的 0。表达式里常见的
    `coalesce((refund), 0)` 括号包装也要认。
    """
    try:
        tree = parse_expression(bare_measure(expression).strip())
    except ValueError:
        return False
    protected = {
        id(_unwrap_parens(node.this))
        for node in tree.find_all(exp.Coalesce)
        if isinstance(_unwrap_parens(node.this), exp.Column)
        and _unwrap_parens(node.this).name.lower() == key
        and len(node.expressions) == 1
        and _is_zero_literal(node.expressions[0])
    }
    return all(
        id(node) in protected
        for node in tree.find_all(exp.Column)
        if node.name.lower() == key
    )


def validate_card(
    card: MetricCard, kb: MetricCatalog, *, include_references: bool = True
) -> list[str]:
    """检查一张多表卡片写对没有。返回问题清单，空列表表示没问题。

    这些都是**写卡片时就能发现**的错误，但如果不检查，它们不会让程序崩，
    只会让某张卡片查不出数、或者更糟——查出来了但口径是错的。
    """
    if not card.is_multi_table:
        return []

    problems: list[str] = []
    join = card.join
    aliases = kb.allowed_table_names()
    known_keys = {component.key for component in card.components}

    for component in card.components:
        if component.missing != "zero":
            continue
        if join.type != "full":
            problems.append(
                f"分量 {component.key} 声明了 missing: zero，但 join.type 是 {join.type}——"
                f"只有 full join 能保住另一边的行，缺的那一边才能按 0 计"
            )
        if not _zero_when_missing_guarded(card.compute.expression, component.key):
            problems.append(
                f"分量 {component.key} 声明了 missing: zero，但 compute.expression 里"
                f"没有把它的每次出现都写成 coalesce({component.key}, 0)——"
                f"缺分区时会得到 NULL，而不是 0"
            )

    # 同一张物理表出多个分量时，missing 的口径必须一致：一个按 0 计、一个要求
    # 必须产出，执行层只能二选一，而这个选择会改变结果。
    missing_by_table: dict[str, set[str]] = {}
    for component in card.components:
        key = component.table.replace("`", "").strip().lower()
        missing_by_table.setdefault(key, set()).add(component.missing)
    for table, modes in missing_by_table.items():
        if len(modes) > 1:
            problems.append(
                f"同一张表 {table} 的分量对 missing 的声明不一致（{'、'.join(sorted(modes))}）——"
                f"同一张表只能有一种缺分区策略"
            )

    if len(card.components) < 2:
        problems.append("多表指标至少要两个分量——只有一个分量的应该写成单表卡片")

    if len(known_keys) != len(card.components):
        problems.append("分量 key 有重复，compute 里引用哪个就说不清了")

    # compute.expression 里只该出现分量 key 和运算符。后面跟着 `(` 的标识符当函数
    # 放行（nullif(refund, 0) 这种写法是合理的），其余不认识的按写错算——
    # 拼不出这个 key 就会被原样留在 SQL 里，最后是一句语法错。
    #
    # SQL 关键字和类型名也要放行：`cast(refund as double)` 里的 `as` / `double`
    # 不是分量，以前会被判成"引用了不存在的分量"，维护者只好把 cast 删掉——
    # 那是把对的写法改成错的。
    identifiers = {
        match.group(1)
        for match in re.finditer(r"\b([A-Za-z_]\w*)\b(?!\s*\()", card.compute.expression)
        if match.group(1).lower() not in _EXPRESSION_KEYWORDS
    }
    unknown = identifiers - known_keys
    unused = known_keys - identifiers
    if unknown:
        problems.append(f"compute.expression 引用了不存在的分量：{'、'.join(sorted(unknown))}")
    if unused:
        problems.append(
            f"分量 {'、'.join(sorted(unused))} 定义了却没在 compute.expression 里用到——"
            f"要么是漏了，要么是多余的"
        )

    dimensions = output_dimensions(card)
    if not dimensions:
        problems.append("join.keys 去掉 extra_keys 之后没有产出维度了，至少要留一个")

    # extra_keys 只在**明细关联**（pre_aggregate=False）下有意义：预聚合时两个子查询
    # 只 SELECT 产出维度，ON 里再带上 extra_keys 就是引用不存在的列，
    # 线上直接 Invalid column——而这条在 SQL 里看得很正常，整条链路只会在执行时报错。
    if join.pre_aggregate and join.extra_keys:
        problems.append(
            "join.extra_keys 只在 pre_aggregate=false（明细关联）时能用："
            "预聚合的子查询只产出 join.keys 里的维度，ON 里带 extra_keys 会引用不存在的列。"
            "要么去掉 extra_keys，要么显式写 pre_aggregate: false"
        )

    if join.type == "full" and len(card.components) > 2 and not join.pre_aggregate:
        problems.append(
            "full join 三个及以上分量只在 pre_aggregate: true 时支持——"
            "明细关联下第 3 个及以后的全外连接会把只在后两表出现的键拆成多行"
        )

    by_table: dict[str, list[MetricComponent]] = {}
    for component in card.components:
        bare = component.table.split(".")[-1]
        if bare.lower() not in aliases:
            problems.append(
                f"分量 {component.key} 的表 {component.table} 不在知识库里，先跑 sync_schema 同步"
            )
            continue
        by_table.setdefault(bare.lower(), []).append(component)
        table = kb.table(component.table)
        columns = {column.name.lower() for column in table.columns}
        for key in join.keys + join.extra_keys:
            if key.lower() not in columns:
                problems.append(f"关联键 {key} 在 {table.bare_name} 里不存在")

    # 同一张表出两个分量时，必须靠 filters 区分口径——角色CTR 就是这张表取两个事件。
    # 两个分量的过滤条件一样（或都没写），算出来就是同一个值，比率恒等于 1，
    # 而且它会安静地返回 1，不报错、不告警。
    for bare, components in by_table.items():
        if len(components) < 2:
            continue
        seen: dict[tuple[str, ...], str] = {}
        for component in components:
            fingerprint = tuple(sorted(item.strip() for item in component.filters))
            if fingerprint in seen:
                problems.append(
                    f"分量 {seen[fingerprint]} 和 {component.key} 都取自 {bare} 且过滤条件相同——"
                    f"它们算的是同一个值，比值恒等于 1。要区分口径必须写不同的 filters"
                )
            seen[fingerprint] = component.key

    # 引用了单表卡的分量必须双侧核得上（来源表 / 聚合式 / 固定过滤 / 分区 /
    # app_name 维度）。核对不过时把**具体哪个分量、哪一处**说出来，不静默
    # 退回到一个别的产品口径。
    #
    # `include_references=False` 只用于模型加载阶段：结构错误（表/键）仍然
    # 拦加载，而跨卡引用漂移属于“这张组合卡暂不能执行”，其它单表仍要能加载、
    # 热更新和执行；真正查询这张组合卡时再用默认参数核一次。
    if include_references:
        problems.extend(product_capability(card, kb).problems)

    return problems


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------


def _qualify(expression: str, columns: set[str], alias: str) -> str:
    """把表达式里的裸列名加上表别名前缀。

    JOIN 之后两张表常常有同名列（pt、user_id、amount），不限定就是 ambiguous column。
    只替换该表真实存在的列名——函数名（count、sum、if）和字面量原样保留。
    """
    def replace(match: re.Match[str]) -> str:
        if match.group(0).startswith("'"):
            return match.group(0)  # 字符串字面量整段跳过
        word = match.group(1)
        return f"{alias}.{word}" if word.lower() in columns else word

    return _TOKEN.sub(replace, expression)


def _render_metric_expression(card: MetricCard, aliases: dict[str, str]) -> str:
    """把 compute.expression 里的分量 key 换成 SQL 里的引用（聚合后的列）。"""
    expression = card.compute.expression
    for key, alias in aliases.items():
        expression = re.sub(rf"\b{re.escape(key)}\b", f"{alias}.{key}", expression)
    return expression


def _render_inline_expression(
    card: MetricCard, aliases: dict[str, str], columns_by_key: dict[str, set[str]]
) -> str:
    """明细关联时的度量表达式：分量 key 直接内联成聚合式子。

    明细关联下分量没有独立别名可引用（它的值是在 JOIN 之后的行上现算的），
    所以只能把聚合式子原地展开：`chat_entry / exposure`
    → `count(distinct t2.uid) / count(distinct t1.uid)`。
    """
    expression = card.compute.expression
    for component in card.components:
        alias = aliases[component.key]
        inlined = _qualify(component.value, columns_by_key[component.key], alias)
        expression = re.sub(
            rf"\b{re.escape(component.key)}\b", f"({inlined})", expression
        )
    return expression


def _key_ref(card: MetricCard, aliases: dict[str, str], key: str) -> str:
    """产出维度列在 SQL 里怎么写。

    `full` 关联时**两边都可能缺**：某天只有一边有数据，另一边的关联键就是 NULL。
    直接写 `t1.pt` 会让那天的度量掉进 NULL 分组——按天看是多一行怪数据，
    按时间粒度汇总时那一行**直接消失**，比率静默算错（实测：某天只有支付、
    没有退款时，月度退款率从 0.033 变成 0.1，界面上看不出任何异常）。
    所以全外连接取第一个非空的。

    left / inner 不需要：左表恒定有值（左表是第一个分量，见 `_join_clause` 的说明）。
    """
    refs = [f"{aliases[component.key]}.{key}" for component in card.components]
    if len(refs) == 1 or card.join.type != "full":
        return refs[0]
    return f"coalesce({', '.join(refs)})"


def _join_on(
    join_type: str, keys: list[str], left_aliases: list[str], right_alias: str
) -> str:
    """一个 JOIN 的 ON 条件：每个关联键逐一相等。

    `full` 且这是第 3 个及以后的分量时，左侧键要取**前面所有分量已对齐的键**：
    只写 `t1.key = t3.key` 时，只在 t2、t3 出现的键在 t1 侧是 NULL，ON 匹配不上，
    同一天会被拆成两行（一行只有 t2 的值、一行只有 t3 的值）——按天看是多行怪数据，
    汇总时两部分各算一次，而 SQL 完全合法、护栏也拦不住。
    `left` / `inner` 与第 2 个分量保持原形状：左表恒定有值，加 coalesce 只是改 SQL。
    """
    chain = join_type == "full" and len(left_aliases) > 1
    parts: list[str] = []
    for key in keys:
        if chain:
            left = f"coalesce({', '.join(f'{alias}.{key}' for alias in left_aliases)})"
        else:
            left = f"{left_aliases[0]}.{key}"
        parts.append(f"{left} = {right_alias}.{key}")
    return " AND ".join(parts)


def _join_clause(card: MetricCard, aliases: dict[str, str], subqueries: list[str]) -> str:
    """拼 FROM + JOIN 链。

    左表恒定取第一个分量——**左右表顺序是口径的一部分**：
    角色CTR 以曝光为左表才能保住没点击的曝光用户，换成进入页面为左表，
    分母就只剩下点过的人，CTR 直接变成 100%。
    """
    join = card.join
    keyword = {"left": "LEFT JOIN", "inner": "JOIN", "full": "FULL OUTER JOIN"}[join.type]
    on_keys = join.keys + join.extra_keys
    first = aliases[card.components[0].key]
    parts = [f"FROM {subqueries[0]} {first}"]
    for i in range(1, len(card.components)):
        right = aliases[card.components[i].key]
        left_aliases = [aliases[card.components[j].key] for j in range(i)]
        on = _join_on(join.type, on_keys, left_aliases, right)
        parts.append(f"{keyword} {subqueries[i]} {right} ON {on}")
    return "\n".join(parts)


def build_sql(
    card: MetricCard, partition_clause: str, kb: MetricCatalog, time_grain: str | None = None
) -> str:
    """拼出多表指标的完整 SQL。

    partition_clause 会原样出现在**每一个**分量的子查询里——关联的两边必须落在
    同一个分区区间上，否则算出来的比率是「今天的分子比昨天的分母」，数字毫无意义。
    """
    return build_multi(
        card, partition_clause, kb, time_grain=time_grain
    ).sql


def _side_where(
    component: MetricComponent,
    partition_clause: str,
    side_filters: list[str] | None,
) -> str:
    """一个分量子查询的 WHERE：日期占位符与护栏共用同一份渲染结果。"""
    filters = render_card_filters(component.filters, partition_clause)
    return " AND ".join([partition_clause, *filters, *(side_filters or [])])


def _build_core(
    card: MetricCard,
    partition_clause: str,
    kb: MetricCatalog,
    side_filters: list[str] | None = None,
) -> str:
    """按关联键（通常是 pt）逐一对齐的那层 SQL——即"每天一行"的那份结果。"""
    join = card.join
    aliases = component_aliases(card)
    dimensions = output_dimensions(card)
    columns_by_key = {
        component.key: {column.name.lower() for column in kb.table(component.table).columns}
        for component in card.components
    }

    if join.pre_aggregate:
        # 先各自聚合，再按产出维度关联。求和类走这条路。
        # 空键口径：卡片声明 `null_key: unattributed` 时，两侧同时为 NULL 的
        # 分组键按同一种哨兵编码、等号对齐合并成一行，外侧再 NULLIF 还原——
        # 默认路径与产品路径的「未归属」组用同一种键编码（B3）。只作用于
        # 产出维度键：extra_keys 这类匹配订单的空业务键保持未匹配状态。
        null_key_merge = join.type == "full" and join.null_key == "unattributed"
        subqueries = []
        for component in card.components:
            # **和护栏共用同一份渲染结果**：`{date}` / `{date_compact}` 在这里
            # 没换掉的话，SQL 里会留一个 `{date}` 字面量，而护栏拿渲染后的片段
            # 去核对必然对不上——一次本来正确的卡片配置会被判成"缺口径过滤"。
            where = _side_where(component, partition_clause, side_filters)
            group = ", ".join(dimensions)
            key_selects = ", ".join(
                f"coalesce({key}, '{_NULL_JOIN_KEY}') AS {key}"
                if null_key_merge else key
                for key in dimensions
            )
            subqueries.append(
                f"(SELECT {key_selects}, {component.value} AS {component.key}\n"
                f"   FROM {component.table} WHERE {where}\n"
                f"   GROUP BY {group})"
            )
        if null_key_merge:
            selects = [
                f"NULLIF({_key_ref(card, aliases, key)}, '{_NULL_JOIN_KEY}') AS {key}"
                for key in dimensions
            ]
        else:
            selects = [f"{_key_ref(card, aliases, key)} AS {key}" for key in dimensions]
        selects += [
            (
                f"coalesce({aliases[c.key]}.{c.key}, 0) AS {c.key}"
                if c.missing == "zero"
                else f"{aliases[c.key]}.{c.key}"
            )
            for c in card.components
        ]
        selects.append(f"{_render_metric_expression(card, aliases)} AS {card.metric}")
        return f"SELECT {', '.join(selects)}\n{_join_clause(card, aliases, subqueries)}"

    # 明细关联：分量出明细，对齐后再聚合。去重计数类走这条路。
    select_columns = dimensions + join.extra_keys
    columns_sql = ", ".join(select_columns)
    subqueries = []
    for component in card.components:
        where = _side_where(component, partition_clause, side_filters)
        subqueries.append(
            f"(SELECT {columns_sql}\n   FROM {component.table} WHERE {where})"
        )

    selects = [f"{_key_ref(card, aliases, key)} AS {key}" for key in dimensions]
    for component in card.components:
        alias = aliases[component.key]
        value = _qualify(component.value, columns_by_key[component.key], alias)
        selects.append(f"{value} AS {component.key}")
    selects.append(f"{_render_inline_expression(card, aliases, columns_by_key)} AS {card.metric}")

    group_by = ", ".join(_key_ref(card, aliases, dimension) for dimension in dimensions)
    return (
        f"SELECT {', '.join(selects)}\n"
        f"{_join_clause(card, aliases, subqueries)}\n"
        f"GROUP BY {group_by}"
    )


def _build_product_core(
    card: MetricCard,
    partition_clause: str,
    kb: MetricCatalog,
    *,
    time_grain: str | None,
    group_dimension: str,
    side_filters: list[str] | None,
) -> AssembledSql:
    """产品路径：两侧先按**本次目标键**聚合，再按完整共享键全外连接。

    目标键 = [时间粒度别名] + [app_name]（没有时间粒度时只有 app_name）。
    每一侧都带同一段裸 pt 闭区间、该侧卡片的固定过滤和产品限定；外侧公式
    仍用卡片声明的 compute.expression，分摊到两侧分量列上。
    """
    aliases = component_aliases(card)
    keys: list[tuple[str, str]] = []
    if time_grain:
        expression, alias = time_grain_sql(time_grain, card.partition.key)
        keys.append((expression, alias))
    keys.append((group_dimension, group_dimension))
    key_aliases = [alias for _, alias in keys]
    key_expressions = [expression for expression, _ in keys]

    subqueries: list[str] = []
    layers: list[ComponentLayer] = []
    for component in card.components:
        filters = render_card_filters(component.filters, partition_clause)
        where = " AND ".join([partition_clause, *filters, *(side_filters or [])])
        group = ", ".join(key_expressions)
        selects = [
            alias if expression == alias else f"{expression} AS {alias}"
            for expression, alias in keys
        ]
        if card.join.type == "full":
            # 全外关联的等号比较不会匹配 NULL 键：两侧产品键同时为空时产出
            # 两个空产品组（Q5）。「双侧同时为空」的 OR 分支在 MaxCompute 的
            # JOIN 里被禁止（ODPS-0130252 Cartesian product），所以两侧各自
            # 把空键映射到同一哨兵、按等号对齐；外侧再 NULLIF 还原成 NULL——
            # 合并后的未归属组仍以 NULL 键产出，支付 100/退款 30 是一行、
            # 退款率 0.30，不是两行各算各的。GROUP BY 仍用原始键表达式，
            # 护栏的分组键义务不受影响。
            selects = [
                (
                    f"coalesce({alias}, '{_NULL_JOIN_KEY}') AS {alias}"
                    if expression == alias
                    else f"coalesce({expression}, '{_NULL_JOIN_KEY}') AS {alias}"
                )
                for expression, alias in keys
            ]
        selects.append(f"{component.value} AS {component.key}")
        layer_sql = (
            f"SELECT {', '.join(selects)}\n"
            f"FROM {component.table} WHERE {where}\n"
            f"GROUP BY {group}"
        )
        subqueries.append(f"({layer_sql})")
        layers.append(
            ComponentLayer(
                key=component.key,
                sql=layer_sql,
                filters=tuple(filters),
                time_expressions=(keys[0][0],) if time_grain else (),
                group_by=tuple(key_expressions),
            )
        )

    selects = []
    for alias in key_aliases:
        reference = _key_ref(card, aliases, alias)
        if card.join.type == "full":
            # 分量层把空键映射成了哨兵，这里还原成 NULL：未归属组对外
            # 仍是 NULL 键（上游契约要求给键，保留 NULL 便于标出异常）。
            reference = f"NULLIF({reference}, '{_NULL_JOIN_KEY}')"
        selects.append(f"{reference} AS {alias}")
    # 分量列各自保留原聚合值（没有这一侧为 NULL），补零只用于相应公式。
    selects += [f"{aliases[c.key]}.{c.key}" for c in card.components]
    selects.append(f"{_render_metric_expression(card, aliases)} AS {card.metric}")
    keyword = {"left": "LEFT JOIN", "inner": "JOIN", "full": "FULL OUTER JOIN"}[card.join.type]
    first = aliases[card.components[0].key]
    parts = [f"FROM {subqueries[0]} {first}"]
    for index in range(1, len(card.components)):
        right = aliases[card.components[index].key]
        left_aliases = [aliases[card.components[j].key] for j in range(index)]
        on_clause = _join_on(card.join.type, key_aliases, left_aliases, right)
        parts.append(f"{keyword} {subqueries[index]} {right} ON {on_clause}")
    body = "\n".join(parts)
    sql = (
        f"SELECT {', '.join(selects)}\n"
        f"{body}\n"
        f"ORDER BY {', '.join(key_aliases)}"
    )
    return AssembledSql(
        sql=sql,
        layers=tuple(layers),
        join_on=tuple(key_aliases),
        join_type=card.join.type,
    )


def build_multi(
    card: MetricCard,
    partition_clause: str,
    kb: MetricCatalog,
    *,
    time_grain: str | None = None,
    group_dimension: str = "",
    side_filters: list[str] | None = None,
) -> AssembledSql:
    """组合卡拼装的唯一入口：返回完整 SQL 与逐分量层。

    `group_dimension` 只能为空或 PRODUCT_DIMENSION，且必须通过双侧核对；
    没请求产品分组时走原有路径（保持旧 SQL 形状、旧粒度限制和护栏义务）。
    """
    if group_dimension:
        if group_dimension != PRODUCT_DIMENSION:
            raise ValueError(
                f"多表指标只支持按 {PRODUCT_DIMENSION} 分组，收到 `{group_dimension}`"
            )
        support = product_capability(card, kb)
        if not support.group_enabled:
            raise ValueError(
                f"「{card.qualified}」不能按 {PRODUCT_DIMENSION} 查询："
                f"{support.group_reason or '未声明产品能力'}"
            )
        if time_grain and time_grain not in PRODUCT_TIME_GRAINS:
            raise ValueError(
                f"「{card.qualified}」按产品拆分时只支持日 / 周 / 月粒度，收到 `{time_grain}`"
            )
        return _build_product_core(
            card, partition_clause, kb,
            time_grain=time_grain,
            group_dimension=group_dimension,
            side_filters=side_filters,
        )

    reason = unsupported_grain_reason(card, time_grain)
    if reason:
        raise ValueError(reason)
    core = _build_core(card, partition_clause, kb, side_filters)
    on_keys = tuple(card.join.keys + card.join.extra_keys)
    if not time_grain:
        return AssembledSql(sql=core, join_on=on_keys, join_type=card.join.type)
    if time_grain == "day":
        return AssembledSql(
            sql=_project_day_grain(card, core),
            projected_day=True,
            join_on=on_keys,
            join_type=card.join.type,
        )
    return AssembledSql(
        sql=_wrap_by_time_grain(card, core, time_grain),
        join_on=on_keys,
        join_type=card.join.type,
    )


def _project_day_grain(card: MetricCard, core_sql: str) -> str:
    """显式按天 = 给原日键换别名，**保留原分组的其余维度与分量列**，不跨行求和。

    去重计数类卡片的产出维度可能是 pt + app_name：旧路径把「每天」也走
    `_wrap_by_time_grain` 的 sum 汇总——同一天不同产品的同一用户被重复计数，
    app_name 也从结果里消失（执行后被判缺分组列）。投影的行数和逐键值与默认
    查询完全一致，仅日期列名变成 stat_date。
    """
    key = card.partition.key
    expression, alias = time_grain_sql("day", key)
    dimensions = output_dimensions(card)
    selects = [
        f"{expression} AS {alias}" if dimension.lower() == key.lower() else dimension
        for dimension in dimensions
    ]
    selects += [component.key for component in card.components]
    selects.append(card.metric)
    order = [alias] + [
        dimension for dimension in dimensions if dimension.lower() != key.lower()
    ]
    return (
        f"SELECT {', '.join(selects)}\n"
        f"FROM (\n{core_sql}\n) per_day\n"
        f"ORDER BY {', '.join(order)}"
    )


def _outer_metric_expression(card: MetricCard) -> str:
    """外层聚合时的度量表达式：把每个分量 key 包成 `sum(...)`。

    「每月的退款率」的正确算法是 `sum(退款)/sum(支付)`——把每天的比率加起来是没有含义的
    （小额行的极端比率会把它带偏）。所以外层必须从**分量的合计**重算，
    而不是对内层的比率再取一次平均。
    """
    expression = card.compute.expression
    for component in card.components:
        expression = re.sub(
            rf"\b{re.escape(component.key)}\b", f"sum({component.key})", expression
        )
    return expression


def _outer_component_expression(component: MetricComponent) -> str:
    """粗粒度外层对单个分量的聚合式。

    必需分量（`missing != "zero"`）某天 0 行时，内层全外连接会产出 NULL；
    直接 `sum()` 会把缺数当 0 吞掉，周/月比率于是静默失真（按天却会拒绝）。
    用 `count(key) < count(*)` 识别"这个周期里有一天缺该分量"，整组给 NULL，
    交给交付前检查按分量缺数拒绝；可选分量（退款）保持 `sum()` 按 0 计。
    """
    if component.missing == "zero":
        return f"sum({component.key})"
    return f"case when count({component.key}) < count(*) then null else sum({component.key}) end"


def _wrap_by_time_grain(card: MetricCard, core_sql: str, time_grain: str) -> str:
    """把"每天一行"的结果再按时间粒度汇总一层。

    只在**求和类**卡片（`join.pre_aggregate=True`）上成立：那种情况下
    内层每个分量已经是当日聚合值，外层 `sum()` 得到的正是月度分子/分母。
    去重计数类（`pre_aggregate=False`）**不能这么干**——把"每天的去重人数"加总
    毫无意义，所以调用方要提前拦掉（见 `supports_time_grain`）。
    """
    key = card.partition.key
    expression, alias = time_grain_sql(time_grain, key)
    columns = [f"{expression} AS {alias}"]
    columns += [
        f"{_outer_component_expression(component)} AS {component.key}"
        for component in card.components
    ]
    columns.append(f"{_outer_metric_expression(card)} AS {card.metric}")
    return (
        f"SELECT {', '.join(columns)}\n"
        f"FROM (\n{core_sql}\n) per_day\n"
        f"GROUP BY {expression}\n"
        f"ORDER BY {alias}"
    )


def _component_is_distinct_count(component: MetricComponent) -> bool:
    """分量的聚合式是不是 `count(distinct …)`。

    这类分量的跨天不可加是**业务事实**（每天去重人数相加会重复计数），
    解释要落到「按周期在原始明细上重新去重」；其它不可加形状（行级 CASE 后
    求和、条件求和、cast 包裹）只是系统**还没证明**可加，不能混成同一句话。
    """
    try:
        tree = parse_expression(bare_measure(component.value).strip(), allow_agg=True)
    except ValueError:
        return False
    return isinstance(tree, exp.Count) and tree.find(exp.Distinct) is not None


def unsupported_grain_reason(card: MetricCard, grain: str | None = None) -> str:
    """这张卡片能不能换时间粒度；不能就返回一句给人看的原因，能就返回空串。

    `grain="day"` 永远放行：显式「每天」只是给原日值换个列别名，不跨组求和。
    `grain=None` 表示“本次没要求换粒度”，只按原粒度查，不触发粗粒度限制。
    """
    if not card.is_multi_table:
        return ""
    if grain is None or grain == "day":
        return ""
    if not card.join.pre_aggregate:
        return (
            f"「{card.qualified}」是**去重计数类**指标（分子分母靠明细关联后去重计数），"
            f"把每天的去重人数加总成一个月是错的，所以不支持换时间粒度。"
            f"要支持得改卡片的关联规则（改成明细关联 + 月度去重）"
        )
    if card.partition.key.lower() not in {k.lower() for k in card.join.keys}:
        return (
            f"「{card.qualified}」的关联键里没有分区列 {card.partition.key}，"
            f"没法按时间粒度汇总"
        )
    # 显式按天 = 保留原日值，不跨组求和，可加性不适用。
    problems = non_additive_components(card)
    if problems:
        detail = "；".join(reason for _, reason in problems)
        non_additive = {key for key, _ in problems}
        all_distinct = all(
            _component_is_distinct_count(component)
            for component in card.components
            if component.key in non_additive
        )
        if not all_distinct:
            # 金额类分量也可能是条件求和 / 行级 CASE 后求和：行值按天相加与
            # 整段在原始明细上重算不一定相等，系统只是**还没证明**可加。
            # 用「未证明」而不是「不能」——后者是业务事实，这里不是。
            return (
                f"「{card.qualified}」只能逐日查询：{detail}。"
                f"系统暂未证明该表达式可跨天相加，周、月、季、年和「整段/整体」汇总都未开放；"
                f"需要时先扩展可加性证明并加测试"
            )
        return (
            f"「{card.qualified}」只能逐日查询：{detail}。"
            f"跨天去重人数不能按天加总，周期值需要在原始明细上按周期重新去重。"
            f"周、月、季、年和「整段/整体」汇总都不支持"
        )
    return ""


def _date_anchored_card(card: MetricCard) -> bool:
    """卡片的固定过滤里有 `{date}`：口径按**某一天**锚定，跨天没有意义。

    与 `query_metric._date_anchored_card` 同一判据（多表卡片的过滤写在分量上）。
    """
    filters = list(card.required_filters)
    filters.extend(item for component in card.components for item in component.filters)
    return any("{date" in str(item) for item in filters)


def catalog_time_grains(card: MetricCard, kb: MetricCatalog) -> list[str] | None:
    """目录/编辑器展示的时间粒度，按卡片真实支持能力收窄。

    **只影响展示层**，服务端执行前的拒绝逻辑不变（`unsupported_grain_reason` /
    `build_multi` 仍按原判据拦截）。返回 `None` 表示能力完整，前端沿用
    天/周/月/季/年五项；返回列表则只展示这些项。
    """
    if card.is_multi_table:
        support = product_capability(card, kb)
        if support.declared:
            # 已声明产品能力的组合卡：只有分组路径通过核对时才开放周/月。
            # 明细关联卡的 `group_enabled=False`，分组与粗粒度都不可用。
            if support.enabled and support.group_enabled:
                if unsupported_grain_reason(card, "week"):
                    return ["天"]
                return ["天", "周", "月"]
            return ["天"]
        # 旧的无引用组合卡不反向猜测产品能力，只按原粒度限制展示。
        if _date_anchored_card(card) or card.rolling_window or unsupported_grain_reason(card, "week"):
            return ["天"]
        return None
    # 日活/月活的口径与时间粒度绑定：dau 只能逐日（区间默认展开成日序列），
    # mau 是区间去重值，只能按月/整段看；在目录层就收窄，别让编辑器给出
    # 服务端一定会拒绝的选项。
    if card.metric in ("dau", "dau_global"):
        return ["天"]
    if card.metric in ("mau", "mau_global"):
        return ["月"]
    # 单表卡的粒度由模型/编译器作用在分区列上；滚动窗口和日期锚定卡只能逐日。
    if _date_anchored_card(card) or card.rolling_window:
        return ["天"]
    return None


def declared_filters(card: MetricCard, partition_clause: str = "") -> list[str]:
    """卡片声明的全部口径过滤，交给护栏核对。

    单表卡片把过滤写在 required_filters 里；多表卡片写在每个分量上。
    护栏只认前者，所以这里做一次搬运——不能因为「SQL 是代码生成的」
    就省掉这道核对，那是把保险丝拆了因为「反正不会短路」。

    顺手渲染 `{date}` 占位符：护栏要核对的是**最终进 SQL 的那个字符串**，
    拿带占位符的原文去核对，条件真实存在却永远匹配不上。
    """
    if card.is_multi_table:
        raw = [item for component in card.components for item in component.filters]
    else:
        raw = list(card.required_filters)
    return render_card_filters(raw, partition_clause)
