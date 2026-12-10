"""解读：数字必须由代码给，不能经模型的手。

背景是一个真实事故：SQL 查出来 96819.16，模型在解读里复述成了「11 万多」——
SQL 是对的、数据是对的，只有那句人话是错的，而用户是照那句话做决策的。

所以这里钉住两件事：
  1. 回答里的数字来自结果集本身，格式由代码决定
  2. 模型那部分（解读）就算胡说八道，也改不了数字
"""

from __future__ import annotations

from decimal import Decimal

from src import interpret
from src.interpret import build_headline, format_number
from src.models import QueryResult


def _result(columns: list[str], rows: list[list]) -> QueryResult:
    return QueryResult(
        sql="select ...", table="t", partition="pt='20260925'",
        columns=columns, rows=rows, row_count=len(rows),
    )


def test_single_value_is_formatted_by_code():
    headline = build_headline(_result(["payment_amount"], [[96819.16]]), "支付金额")
    assert "96,819.16" in headline
    assert "11" not in headline.replace("96,819.16", "")


def test_比率的分子分母混着_Decimal_和_float_也算得出来():
    """pyodps 在 `CASE WHEN … THEN amount ELSE 0 END` 下会产出 Decimal/float 混列。

    `_sum_values` 的 docstring 写的就是这件事，合计分支早就用它了——**只有比率分支
    漏了**，两处都用裸 `sum()`。抛在这里的后果比"少一句摘要"重：`build_headline`
    整条降级链会走到最后一层，用户看到「查询成功（N 行），但本次没能生成可读的摘要」
    ——**数已经查到，一个都没交付**。

    求和与除法两处都要挡：分子列全 Decimal、分母列混着时，`Decimal / float`
    **同样**抛 TypeError（只修 sum 不修除法，照样炸——所以四种组合都钉住）。
    """
    for numerator, denominator in [
        (Decimal("1.5"), Decimal("100")),
        (Decimal("1.5"), 100.0),
        (1.5, 100.0),
        (1.5, Decimal("100")),
    ]:
        value = interpret._overall_ratio(
            _result(["refund", "payment", "refund_rate"], [[numerator, denominator, None]]),
            ["refund", "payment"],
        )
        assert value is not None, (numerator, denominator)
        assert float(value) == 0.015, (numerator, denominator, value)

    # 同一列**内部**就混着 Decimal 和 float（两行类型不同）：这时候裸 `sum()`
    # 自己就会炸，只把除法改成 float 是挡不住的——求和那步必须走 `_sum_values`
    value = interpret._overall_ratio(
        _result(
            ["refund", "payment", "refund_rate"],
            [[Decimal("1.5"), 100.0, None], [2.5, 200.0, None]],
        ),
        ["refund", "payment"],
    )
    assert float(value) == 0.013333333333333334

    # None 跳过、分母为 0 不给比率——这两条是原有契约，别被改动碰掉
    value = interpret._overall_ratio(
        _result(
            ["refund", "payment", "refund_rate"],
            [[Decimal("3"), 0.0, None], [None, 300.0, None]],
        ),
        ["refund", "payment"],
    )
    assert float(value) == 0.01
    assert (
        interpret._overall_ratio(
            _result(["refund", "payment", "refund_rate"], [[Decimal("3"), 0.0, None]]),
            ["refund", "payment"],
        )
        is None
    )


def test_single_value_keeps_decimals():
    """不能把 0.99 这种小数抹成整数——金额场景抹掉就是错的。"""
    headline = build_headline(_result(["amt"], [[0.99]]), "金额")
    assert "0.99" in headline


def test_multi_row_gives_total_and_extremes():
    headline = build_headline(
        _result(["app_name", "amt"], [["a", 100.0], ["b", 300.5], ["c", 50.0]]), "支付金额"
    )
    assert "共 3 行" in headline
    assert "450.50" in headline, "合计要代码算出来"
    extremes = headline.split("最高")[1].split("）")[0]
    assert "300.50" in extremes, "最高值要是 b 那一行的 300.50"
    assert "b" in extremes, "最高的那行标签是 b（不是 a）"
    assert "最高" in headline and "最低" in headline


def test_multi_row_extremes_carry_the_dimension_value():
    """指出最高的同时要说是谁——只说「最高 300」用户还得自己找。"""
    headline = build_headline(
        _result(["app_name", "amt"], [["buzzme", 39563.63], ["kairo", 21.96]]), "支付金额"
    )
    assert "buzzme" in headline
    assert "kairo" in headline


def test_labels_only_use_dimensions_not_other_numbers():
    """标签只取维度列。

    把另一个数字列（笔数）也拼进标签会写出「最高 4,337（buzzme · 39563.63）」——
    读起来像是 4,337 又像是 39,563.63，分不清哪个是数。
    """
    headline = build_headline(
        _result(
            ["app_name", "amt", "cnt"],
            [["buzzme", 39563.63, 4337], ["kairo", 21.96, 4]],
        ),
        "支付金额",
        measure_name="amt",
    )
    assert "buzzme" in headline
    assert "4337" not in headline, "笔数不该出现在极值标签里"


def test_decimal_is_treated_as_a_number():
    """真实事故：MaxCompute 的 DECIMAL 列经 pandas 过来是 Decimal 对象。

    不把它当数值，识别度量列时会跳过金额列、抓到别的数字列上，
    算出来的"合计"其实是笔数之和。
    """
    from decimal import Decimal

    headline = build_headline(
        _result(
            ["app_name", "amt"],
            [["buzzme", Decimal("39563.63")], ["kairo", Decimal("21.96")]],
        ),
        "支付金额",
        measure_name="amt",
    )
    assert "39,585.59" in headline, f"Decimal 求和算错了：{headline}"
    assert "39,563.63" in headline


def test_decimal_actually_flows_through_first():
    """先确认 Decimal 真的被判成数值——这是上面那条能成立的前提。"""
    from src.interpret import is_number

    assert is_number(Decimal("1.5"))
    assert not is_number("1.5")
    assert not is_number(None)
    assert not is_number(True), "布尔不是数值"


def test_decimal_keeps_its_precision():
    """金额是 DECIMAL(19,4)，不能自作主张缩成两位。"""
    assert format_number(Decimal("0.0001")) == "0.0001"
    assert format_number(Decimal("39563.6300")) == "39,563.63"
    assert format_number(Decimal("1234567.8900")) == "1,234,567.89"


def test_measure_column_matched_by_metric_name():
    """按卡片声明的指标名认列——这是最强的信号。

    真实列形如 `[app_name, payment_amount, payment_count]`，取"最后一个数值列"
    会拿到笔数，算出来的数看着正常但完全不是金额。
    """
    headline = build_headline(
        _result(
            ["app_name", "payment_amount", "payment_count"],
            [["a", 100.0, 10], ["b", 300.0, 20]],
        ),
        "支付金额",
        measure_name="payment_amount",
    )
    assert "合计 400" in headline, "求和的应该是金额不是笔数"
    assert "合计 30" not in headline


def test_measure_column_falls_back_to_first_numeric():
    """别名没按规范写时，退回第一个数值列——维度在前、度量紧随其后是普遍习惯。"""
    headline = build_headline(
        _result(["app_name", "amt", "cnt"], [["a", 100.0, 10], ["b", 300.0, 20]]),
        "支付金额",
        measure_name="payment_amount",
    )
    assert "合计 400" in headline
    assert "合计 30" not in headline


def test_empty_result_says_so():
    headline = build_headline(_result(["amt"], []), "支付金额")
    assert "查不到数据" in headline


def test_format_number_handles_types():
    assert format_number(96819.16) == "96,819.16"
    assert format_number(1000.0) == "1,000", "整数浮点不要留 .00"
    assert format_number(Decimal("100.50")) == "100.5"
    assert format_number(1234567) == "1,234,567"
    assert format_number(None) == "（空）"
    assert format_number("haven") == "haven"


def test_model_cannot_change_the_numbers(monkeypatch):
    """模型就算把数字说错，回答里的数字部分也不受影响。"""
    from src import interpret as mod

    class BadLLM:
        def complete(self, system, user, *, model, max_tokens=2000):
            return "总金额约为 11 万多美元。"  # 故意胡说

    result = _result(["payment_amount"], [[96819.16]])
    answer = mod.interpret("昨天的支付金额", result, "支付金额", BadLLM(), "stub")
    assert "96,819.16" in answer, "代码给的数字必须在"
    assert answer.startswith("支付金额：96,819.16"), "数字部分由代码写，在最前面"
    assert "11 万多" in answer, "模型的解读原样保留——它只是解读，不承载数字"


def test_比率不会被压成零():
    """比率类指标天生小于 1，定点两位小数会把 0.0025 显示成 0.00。

    而它其实是 0.25%——用户会以为没有退款，这是本系统最危险的失败方式
    （静默地给一个错得离谱但看着正常的数）。
    """
    assert format_number(0.002528012017456049) == "0.002528"
    assert format_number(Decimal("0.002528012017456049")) == "0.002528"
    assert format_number(0.25) == "0.25"
    assert format_number(Decimal("0.25")) == "0.25"
    assert format_number(0.0) == "0"


def test_比率不会拖一串精度尾巴():
    """也不能反过来把全精度打出来——0.002528012017456049 没人读得下去。"""
    text = format_number(Decimal("0.002528012017456049"))
    assert len(text) <= 8
    assert text != "0.00"


def test_极小值退回科学计数():
    assert "e-07" in format_number(Decimal("0.00000025")) or "2.5" in format_number(
        Decimal("0.00000025")
    )


def _ratio_rows():
    """7 天的退款与支付，最后一列是比率。"""
    return _result(
        ["pt", "refund", "payment", "refund_rate"],
        [
            ["20260919", 10.0, 1000.0, 0.01],
            ["20260920", 5.0, 1000.0, 0.005],
            ["20260921", 30.0, 3000.0, 0.01],
        ],
    )


def test_比率不做跨行求和():
    """「近7天退款率」把 7 天的比率加起来是个没有任何含义的数，而它看着很正常。

    正确算法是 sum(退款)/sum(支付)——按分母加权，不是各行比率的算术平均。
    """
    text = build_headline(_ratio_rows(), "退款率", "refund_rate", is_ratio=True,
                   ratio_columns=("refund", "payment"))

    assert "合计" not in text, "比率不能求和"
    assert "0.009" in text, "整体比率 = 45/5000 = 0.009"


def test_整体比率按分母加权而不是算术平均():
    """算术平均会被小额行的极端比率带偏。"""
    text = build_headline(_ratio_rows(), "退款率", "refund_rate", is_ratio=True,
                   ratio_columns=("refund", "payment"))

    arithmetic_mean = (0.01 + 0.005 + 0.01) / 3  # 0.008333
    assert format_number(arithmetic_mean) not in text, "不能是算术平均"
    assert "0.009" in text


def test_没有分子分母列时不给聚合数():
    """认得出是比率但拿不到分子分母，就不能编一个聚合值出来。"""
    result = _result(["pt", "refund_rate"], [["d1", 0.01], ["d2", 0.02]])
    text = build_headline(result, "退款率", "refund_rate", is_ratio=True,
                   ratio_columns=("refund", "payment"))
    assert "合计" not in text and "整体" not in text


def test_非比率指标仍然给合计():
    result = _result(["pt", "amt"], [["d1", 10.0], ["d2", 20.5]])
    text = build_headline(result, "金额", "amt")
    assert "合计 30.5" in text


def test_不可加度量多行_不给合计只给逐行与极值():
    """Q4：平均支付金额减平均退款金额的日值为 180、80——合计 260 是错数
    （整段独立复算不是 260）。can_sum=False 时只给各行、极值与范围说明。"""
    result = _result(["pt", "avg_net"], [["d1", 180.0], ["d2", 80.0]])
    text = build_headline(result, "平均净营收", "avg_net", can_sum=False)
    assert "合计" not in text
    assert "不能跨行相加" in text and "逐行如下" in text
    assert "最高 180" in text and "最低 80" in text, "极值（范围说明）仍然要给出"


def test_不可加度量_单行照常给实际值():
    result = _result(["pt", "avg_net"], [["d1", 180.0]])
    text = build_headline(result, "平均净营收", "avg_net", can_sum=False)
    assert "180" in text and "不能跨行相加" not in text


def test_分母为零不给比率():
    """0 是个看着合理的值，但这里根本算不出比率。"""
    result = _result(
        ["pt", "refund", "payment", "refund_rate"],
        [["d1", 0.0, 0.0, None], ["d2", 1.0, 0.0, None]],
    )
    text = build_headline(result, "退款率", "refund_rate", is_ratio=True,
                   ratio_columns=("refund", "payment"))
    assert "整体" not in text
    assert "全是空值" in text, "整列都是 null 要说出来，不能顺手回一个 0"


# ---------------------------------------------------------------------------
# Q5 · 单行比率的空值说明：区分分母缺失、分母为 0、分子缺失与真实 0
# ---------------------------------------------------------------------------


def test_单行比率_分母缺失保留分量并说明未定义():
    """haven 只有退款 30、没有支付：指标列是 NULL，但数据行存在。

    摘要要保留「refund = 30」并说明分母缺失，不能笼统说「该条件下没有数据」。
    """
    result = _result(
        ["app_name", "refund", "payment", "refund_rate"],
        [["haven", 30.0, None, None]],
    )
    text = build_headline(result, "退款率", "refund_rate", is_ratio=True,
                          ratio_columns=("refund", "payment"))
    assert "30" in text, text
    assert "分母" in text and "缺失" in text, text
    assert "该条件下没有数据" not in text, text


def test_单行比率_分母为0说明未定义():
    result = _result(
        ["app_name", "refund", "payment", "refund_rate"],
        [["z", 2.0, 0.0, None]],
    )
    text = build_headline(result, "退款率", "refund_rate", is_ratio=True,
                          ratio_columns=("refund", "payment"))
    assert "2" in text
    assert "为 0" in text and "未定义" in text, text
    assert "该条件下没有数据" not in text, text


def test_单行比率_分子缺失说明未定义():
    result = _result(
        ["app_name", "refund", "payment", "refund_rate"],
        [["b", None, 60.0, None]],
    )
    text = build_headline(result, "退款率", "refund_rate", is_ratio=True,
                          ratio_columns=("refund", "payment"))
    assert "60" in text
    assert "分子" in text and "缺失" in text, text


def test_单行比率_有支付无退款是真实0不是未定义():
    """分母在、分子兜底为 0（coalesce 后的 SQL 值）：真实 0，正常给数。"""
    result = _result(
        ["app_name", "refund", "payment", "refund_rate"],
        [["b", 0.0, 60.0, 0.0]],
    )
    text = build_headline(result, "退款率", "refund_rate", is_ratio=True,
                          ratio_columns=("refund", "payment"))
    assert "0" in text and "未定义" not in text, text


def test_单行比率_两侧分量都在但公式结果为NULL():
    """`nullif(refund - payment, 0)` 在单行 refund = payment 时是 NULL：
    分量都在场、公式把它们置成了 NULL——说「按公式为 NULL」，
    不能把在场的分量说成「缺失」。"""
    from src.multitable import ratio_formula_nodes

    nodes = ratio_formula_nodes("nullif(refund - payment, 0) / nullif(payment, 0)")
    spec = interpret.FormulaOverall(
        numerator=(("refund", 1.0), ("payment", -1.0)),
        denominator=(("payment", 1.0),),
        numerator_node=nodes[0],
        denominator_node=nodes[1],
    )
    result = _result(
        ["app_name", "refund", "payment", "custom_combo"],
        [["a", 100.0, 100.0, None]],
    )
    text = build_headline(result, "自定义组合", "custom_combo", is_ratio=True,
                          ratio_columns=spec)
    assert "未定义" in text, text
    assert "按公式为 NULL" in text, text
    assert "缺失" not in text, text
    assert "该条件下没有数据" not in text, text


# ---------------------------------------------------------------------------
# Q4 · 整体比率按原样公式的空值规则重算（NULLIF 相抵是 NULL，不是 0）
# ---------------------------------------------------------------------------


def test_整体比率_NULLIF相抵为NULL不给0():
    """两组支付各 100、退款 90/110：逐组 -0.1/0.1。整段 refund = payment = 200，
    独立 SQL 的 `nullif(refund - payment, 0)` 是 NULL——整体未定义、只给逐组，
    不能线性重算出「整体 0」。"""
    from src.multitable import ratio_formula_nodes

    nodes = ratio_formula_nodes("nullif(refund - payment, 0) / nullif(payment, 0)")
    spec = interpret.FormulaOverall(
        numerator=(("refund", 1.0), ("payment", -1.0)),
        denominator=(("payment", 1.0),),
        numerator_node=nodes[0],
        denominator_node=nodes[1],
    )
    result = _result(
        ["app_name", "payment", "refund", "custom_combo"],
        [["a", 100.0, 90.0, -0.1], ["b", 100.0, 110.0, 0.1]],
    )
    text = build_headline(result, "自定义组合", "custom_combo", is_ratio=True,
                          ratio_columns=spec)
    assert "整体未定义" in text, text
    assert "整体 0" not in text, text
    assert "0.1" in text and "-0.1" in text, text


def test_整体比率_系数与NULLIF分母按原公式重算():
    """支付 300、退款 90：`2 * coalesce(refund, 0) / nullif(payment, 0)` 整体是
    2×90/300 = 0.6——NULLIF(300, 0) = 300 照常通过，系数也不能丢。"""
    from src.multitable import ratio_formula_nodes

    nodes = ratio_formula_nodes("2 * coalesce(refund, 0) / nullif(payment, 0)")
    spec = interpret.FormulaOverall(
        numerator=(("refund", 2.0),),
        denominator=(("payment", 1.0),),
        numerator_node=nodes[0],
        denominator_node=nodes[1],
    )
    result = _result(
        ["app_name", "payment", "refund", "custom_combo"],
        [["a", 100.0, 10.0, 0.2], ["b", 100.0, 20.0, 0.4], ["c", 100.0, 60.0, 1.2]],
    )
    text = build_headline(result, "自定义组合", "custom_combo", is_ratio=True,
                          ratio_columns=spec)
    assert "整体 0.6" in text, text


def test_整体比率_十进制精度_NULLIF相抵不为天文数字():
    """B2：`refund / NULLIF(3 * payment - refund, 0)`，两组支付 0.06、0.04，
    退款 0.12、0.18。整段分母 3×0.10 − 0.30 = 0，整体应为未定义。

    修复前 float 求和把 0.06 + 0.04 算成 0.09999999999999999，NULLIF 不再
    置空，整体变成 5,404,319,552,844,595——逐组其实是 2 和 −3。"""
    from src.multitable import ratio_formula_nodes

    nodes = ratio_formula_nodes("refund / NULLIF(3 * payment - refund, 0)")
    spec = interpret.FormulaOverall(
        numerator=(("refund", 1.0),),
        denominator=(("payment", 3.0), ("refund", -1.0)),
        numerator_node=nodes[0],
        denominator_node=nodes[1],
    )
    result = _result(
        ["app_name", "payment", "refund", "custom_combo"],
        [["haven", 0.06, 0.12, 2.0], ["sitin", 0.04, 0.18, -3.0]],
    )
    text = build_headline(result, "自定义组合", "custom_combo", is_ratio=True,
                          ratio_columns=spec)
    assert "整体未定义" in text, text
    assert "最高 2" in text and "最低 -3" in text, text
    for bad in ("5,404,319", "1e15", "×10"):
        assert bad not in text, text


def test_整体比率_Decimal输入不抛类型错误():
    """B2：MaxCompute 的 DECIMAL 列经 pyodps 过来就是 Decimal。修复前
    `3.0 * Decimal(...)` 直接抛 TypeError，整条摘要降级成「没能生成可读的
    摘要」——数查到了，一个都没交付。Decimal 输入与 float 输入同判。"""
    from src.multitable import ratio_formula_nodes

    nodes = ratio_formula_nodes("refund / NULLIF(3 * payment - refund, 0)")
    spec = interpret.FormulaOverall(
        numerator=(("refund", 1.0),),
        denominator=(("payment", 3.0), ("refund", -1.0)),
        numerator_node=nodes[0],
        denominator_node=nodes[1],
    )
    result = _result(
        ["app_name", "payment", "refund", "custom_combo"],
        [
            ["haven", Decimal("0.06"), Decimal("0.12"), Decimal("2")],
            ["sitin", Decimal("0.04"), Decimal("0.18"), Decimal("-3")],
        ],
    )
    text = build_headline(result, "自定义组合", "custom_combo", is_ratio=True,
                          ratio_columns=spec)
    assert "整体未定义" in text, text
    assert "最高 2" in text and "最低 -3" in text, text


def test_认不出分子分母的比率也不许求和():
    """单表比率就是这种形态：表达式是 `sum(revenue) / nullif(sum(spend), 0)`，
    结果里只有一列 roas，拿不到分子分母。

    它照样不能跨行相加——只是算不出整体值，那就退成"逐行如下"。
    返回"不是比率"会让它掉进合计分支，把比率加起来。
    """
    result = _result(
        ["channel", "ug_roas"],
        [["Facebook", 1.2], ["Google", 0.8], ["TikTok", 2.0]],
    )
    text = build_headline(result, "投放回报率", "ug_roas", is_ratio=True)

    assert "合计" not in text, "比率不能求和"
    assert "比率不跨行相加" in text


def test_NaN_和_无穷大不会把格式化炸掉():
    """`Decimal('NaN') != 0` 这步自己就会抛 InvalidOperation——以前会炸在那儿。

    数据源里出现 NaN 的概率不低（除零、聚合空集），而格式化是给人看数字的最后一步，
    它炸掉的话整条链路会以"取数过程中出错"结束——数已经查到了，却因为写不出来而丢掉。
    """
    from decimal import Decimal

    assert format_number(Decimal("NaN")) == "NaN"
    assert format_number(Decimal("Infinity")) == "Infinity"
    assert format_number(Decimal("-Infinity")) == "-Infinity"


def test_同一列里_decimal_和_float_混着也能求和():
    """pyodps 在 `CASE WHEN … THEN amount ELSE 0 END` 这类写法下会产出 object 列，
    里面 Decimal 和 float 混着——而 `Decimal + float` 在 Python 里直接抛 TypeError。

    它会被降级链吞成"只给数字"，用户看到的是摘要少了一句，没人知道为什么。
    """
    from decimal import Decimal

    assert interpret._sum_values([Decimal("1.5"), 2.5, Decimal("3")]) == 7.0
    # 全是 Decimal 时保持精度（金额是 DECIMAL(19,4)，不能自作主张变成 float）
    assert interpret._sum_values([Decimal("1.5"), Decimal("2.5")]) == Decimal("4.0")
    assert interpret._sum_values([]) == 0
    assert interpret._sum_values([None, Decimal("2")]) == Decimal("2")


# ---------------------------------------------------------------------------
# QW-11 解读事实校验 + 原始浮点格式化
# ---------------------------------------------------------------------------


class _CommentaryStub:
    def __init__(self, text: str):
        self.text = text

    def complete(self, system, user, *, model, max_tokens=800):
        return self.text


def _trend_result() -> QueryResult:
    return _result(
        ["pt", "payment_amount"],
        [["20260919", 5299.32], ["20260920", 5100.0], ["20260922", 4398.72],
         ["20260923", 5214.27]],
    )


def test_矛盾的趋势解读被丢弃():
    """数据 4398→5214 是回升，解读却写「未出现回升，逐日走低」——只留 headline。"""
    text = interpret.interpret(
        "近7天支付金额", _trend_result(), "支付金额", _CommentaryStub("期内未出现回升，逐日走低。"),
        "stub", measure_name="payment_amount",
    )
    assert "未出现回升" not in text
    assert "逐日走低" not in text
    assert "最高" in text


def test_矛盾的极值日期解读被丢弃():
    """headline 最高是 20260919，解读写「20260922 达到最高」——矛盾，丢弃。"""
    text = interpret.interpret(
        "近7天支付金额", _trend_result(), "支付金额", _CommentaryStub("20260922 达到最高。"),
        "stub", measure_name="payment_amount",
    )
    assert "20260922 达到最高" not in text
    assert "最高" in text


def test_正确的解读保留():
    commentary = "20260919 是最高值，20260922 之后出现回升。"
    text = interpret.interpret(
        "近7天支付金额", _trend_result(), "支付金额", _CommentaryStub(commentary),
        "stub", measure_name="payment_amount",
    )
    assert commentary in text


def test_解读里的原始浮点压成两位小数():
    text = interpret.interpret(
        "近7天支付金额", _trend_result(), "支付金额",
        _CommentaryStub("退款率为 0.9514849806574911，最高 5299.3199999999997。"),
        "stub", measure_name="payment_amount",
    )
    assert "0.9514849806574911" not in text
    assert "5299.3199999999997" not in text
    assert "0.95" in text
    assert "5299.32" in text


def test_数值维度也能给极值行做标签():
    """「各新老用户的支付金额」结果只有 is_new_user + 度量，标签不能丢。"""
    result = _result(
        ["is_new_user", "payment_amount"],
        [[0, 2200.09], [1, 417.77]],
    )
    text = interpret.build_headline(result, "当日支付金额", "payment_amount")
    assert "2,200.09" in text
    assert "0" in text or "老用户" in text
    assert "417.77" in text
