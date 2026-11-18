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
def parse_expression(text: str, *, field: bool = False, dialect: str = "hive") -> exp.Expression:
    try:
        statements = sqlglot.parse(text, read=dialect)
    except (ParseError, TokenError) as error:
        raise ValueError("语义表达式不是有效的受限 SQL 表达式") from error
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("语义表达式只能有一个标量表达式")
    tree = statements[0]
    if tree.find(exp.Query, exp.DDL, exp.DML, exp.Command, exp.Window, exp.Placeholder, exp.Parameter):
        raise ValueError("当前语义表达式不支持子查询、语句、窗口函数或参数占位符")
    if isinstance(tree, exp.Alias) or tree.find(exp.Agg):
        raise ValueError("当前执行器不支持表达式别名或 AGG")
    if field and tree.find(exp.AggFunc):
        raise ValueError("维度必须是行级表达式，不能包含聚合")
    for column in tree.find_all(exp.Column):
        if not all(
            isinstance(part, exp.Identifier) and _IDENTIFIER.fullmatch(part.name) for part in column.parts
        ):
            raise ValueError("当前执行器只支持普通字段标识符")
    return tree
