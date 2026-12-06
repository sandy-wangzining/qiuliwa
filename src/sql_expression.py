"""共用的受限 SQL 表达式解析。"""

import re
from functools import lru_cache

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

_IDENTIFIER = re.compile(r"^[a-zA-Z_]\w*$")


def bare_measure(expression: str) -> str:
    return re.sub(r"\s+AS\s+[a-zA-Z_]\w*\s*$", "", expression, flags=re.IGNORECASE)


@lru_cache(maxsize=2048)
def is_count_expression(expression: str) -> bool:
    """聚合式是不是 `count(...)` 形状（`count(1)` / `count(*)` / `count(distinct …)`
    都算**笔数**口径）。

    别名契约纠正（`退款记录` → 笔数）在纠正前要拿它核对目标卡片：
    用户明确问「退了多少钱」时，纠正目标是一张 count 卡就该让位，
    名词出现在来源/上下文位置不能覆盖明确的金额诉求。
    """
    try:
        tree = parse_expression(bare_measure(expression).strip(), allow_agg=True)
    except ValueError:
        return False
    return isinstance(tree, exp.Count)


def parse_expression(
    text: str,
    *,
    field: bool = False,
    dialect: str = "hive",
    allow_agg: bool = False,
) -> exp.Expression:
    """解析受限标量表达式。

    `allow_agg=True` 只用于**表达式之间的等价比较**（如组合卡分量与引用单表的
    聚合式核对）：那里 `sum(amount) AS pay` 是合法输入；执行器本身仍不接受
    聚合与别名，默认参数保持原语义。
    """
    try:
        statements = sqlglot.parse(text, read=dialect)
    except (ParseError, TokenError) as error:
        raise ValueError("语义表达式不是有效的受限 SQL 表达式") from error
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("语义表达式只能有一个标量表达式")
    tree = statements[0]
    if tree.find(exp.Query, exp.DDL, exp.DML, exp.Command, exp.Window, exp.Placeholder, exp.Parameter):
        raise ValueError("当前语义表达式不支持子查询、语句、窗口函数或参数占位符")
    if not allow_agg and (isinstance(tree, exp.Alias) or tree.find(exp.Agg)):
        raise ValueError("当前执行器不支持表达式别名或 AGG")
    if field and tree.find(exp.AggFunc):
        raise ValueError("维度必须是行级表达式，不能包含聚合")
    for column in tree.find_all(exp.Column):
        if not all(
            isinstance(part, exp.Identifier) and _IDENTIFIER.fullmatch(part.name) for part in column.parts
        ):
            raise ValueError("当前执行器只支持普通字段标识符")
    return tree
