"""query_knowledge：问结构，不查数。

最要紧的断言是最后那条——**这个工具绝不能碰数据源**。
它是纯本地查表（schema_cache.json + 指标卡片），零扫描量、零等待。
万一哪天有人图省事让它去查 information_schema，MaxCompute 就开始按扫描量收费了，
而且用户只是问"这张表有哪些字段"，不该产生任何查询开销。
"""

from __future__ import annotations

import pytest

from src.harness.base import ToolContext
from src.kb import KnowledgeBase
from src.tools.query_knowledge import (
    KIND_CATALOG,
    KIND_METRIC_DETAIL,
    KIND_METRIC_LIST,
    KIND_TABLE_FIELDS,
    KIND_TABLES,
    QueryKnowledgeTool,
)


class ExplodingDataSource:
    """一旦被调用就炸——用来证明工具没碰数据源。"""

    def execute(self, sql):
        raise AssertionError(f"查知识库不该执行 SQL：{sql}")

    def partition_exists(self, table, partition_key, value, *, is_cancelled=None):
        raise AssertionError("查知识库不该检查分区")


@pytest.fixture
def tool() -> QueryKnowledgeTool:
    return QueryKnowledgeTool()


@pytest.fixture
def ctx() -> ToolContext:
    return ToolContext(kb=KnowledgeBase(), datasource=ExplodingDataSource())


def test_spec_parameters_are_valid_json_schema(tool):
    spec = tool.spec()
    assert spec["name"] == "query_knowledge"
    params = spec["parameters"]
    assert params["type"] == "object"
    assert "kind" in params["properties"]
    assert params["required"] == ["kind"]


def test_list_metrics(tool, ctx):
    result = tool.run({"kind": KIND_METRIC_LIST}, ctx)
    assert result.ok and result.is_final
    assert "call_revenue" in result.message
    # 聊天窗口只列前 30 个，完整清单仍在 data 里给程序用。
    assert "其余" in result.message and "指标目录" in result.message
    assert "sitin.ug_spend" in result.data["metrics"]


def test_table_fields_returns_columns_with_comments(tool, ctx):
    result = tool.run({"kind": KIND_TABLE_FIELDS, "target": "dwd_social_call_di"}, ctx)
    assert result.ok
    assert "male_user_id" in result.message
    assert "男方用户 ID" in result.message, "字段注释要带上——这是模型写对 SQL 的依据"


def test_table_lookup_tolerates_qualified_and_partial_names(tool, ctx):
    for target in ("dwd_social_call_di", "sitindw.dwd_social_call_di", "social_call"):
        assert tool.run({"kind": KIND_TABLE_FIELDS, "target": target}, ctx).ok, target


def test_partial_table_name_is_accepted(tool, ctx):
    """模型可能只给表名的一段，"trade_payment" 应该能落到 dwd_trade_payment_di。"""
    result = tool.run({"kind": KIND_TABLE_FIELDS, "target": "trade_payment"}, ctx)
    assert result.ok
    assert result.data["table"] == "dwd_trade_payment_di"


@pytest.mark.parametrize(
    "target, table",
    [
        ("支付明细表", "dwd_trade_payment_di"),
        ("退款明细", "dwd_trade_refund_di"),
        ("通话订单明细表", "dwd_social_call_di"),
    ],
)
def test_table_lookup_accepts_unique_chinese_comments(tool, ctx, target, table):
    result = tool.run({"kind": KIND_TABLE_FIELDS, "target": target}, ctx)
    assert result.ok, result.message
    assert result.data["table"] == table


@pytest.mark.parametrize("target", ["_di", "交易", "表"])
def test_ambiguous_table_lookup_does_not_pick_the_first_table(tool, ctx, target):
    result = tool.run({"kind": KIND_TABLE_FIELDS, "target": target}, ctx)
    assert not result.ok, "多个候选不能随意选第一张表的字段交给用户"


def test_unknown_table_suggests_close_names(tool, ctx):
    result = tool.run({"kind": KIND_TABLE_FIELDS, "target": "user_login"}, ctx)
    assert not result.ok
    assert "相近的有" in result.message


def test_metric_detail_includes_caliber_and_caveats(tool, ctx):
    result = tool.run({"kind": KIND_METRIC_DETAIL, "target": "通话收入"}, ctx)
    assert result.ok
    for keyword in ("口径", "来源表", "计算方式", "可拆维度"):
        assert keyword in result.message


def test_list_tables(tool, ctx):
    result = tool.run({"kind": KIND_TABLES}, ctx)
    assert result.ok
    assert "dwd_social_call_di" in result.message
    assert "分区 pt" in result.message


def test_catalog_covers_both(tool, ctx):
    result = tool.run({"kind": KIND_CATALOG}, ctx)
    assert result.ok
    assert "指标" in result.message and "张表" in result.message


def test_invalid_kind_is_rejected_with_options(tool, ctx):
    result = tool.run({"kind": "随便编一个"}, ctx)
    assert not result.ok
    assert result.error_type == "invalid_call"
    assert "table_fields" in result.message


def test_missing_target_is_rejected(tool, ctx):
    result = tool.run({"kind": KIND_TABLE_FIELDS}, ctx)
    assert not result.ok
    assert "要查哪张表" in result.message


def test_never_touches_datasource(tool, ctx):
    """所有分支都跑一遍——任何一个碰了数据源都会让 ExplodingDataSource 抛异常。"""
    for args in (
        {"kind": KIND_CATALOG},
        {"kind": KIND_TABLES},
        {"kind": KIND_TABLE_FIELDS, "target": "dwd_social_call_di"},
        {"kind": KIND_METRIC_LIST},
        {"kind": KIND_METRIC_DETAIL, "target": "call_revenue"},
    ):
        assert tool.run(args, ctx).ok, args


def test_app_list(tool, ctx):
    result = tool.run({"kind": "app_list"}, ctx)
    assert result.ok and result.is_final
    assert "业务字典里有" in result.message and "haven" in result.message
    assert "haven" in result.data["apps"]


def test_app_list_指定目标只返回匹配项(tool, ctx):
    result = tool.run({"kind": "app_list", "target": "jovia_android"}, ctx)
    assert result.ok
    assert "jovia_android" in result.message
    # 主档名与历史命名都可能命中同一个 app，一并返回，不能倒全量目录。
    assert set(result.data["apps"]) == {"jovia_android", "KVIO"}


def test_app_list_未知目标不倾倒全量目录(tool, ctx):
    result = tool.run({"kind": "app_list", "target": "ZZZ_NOT_AN_APP"}, ctx)
    assert not result.ok
    assert "没有 app「ZZZ_NOT_AN_APP」" in result.message
    assert "已录入" not in result.message


def test_app_list_附带appid与包名(tool, ctx):
    result = tool.run({"kind": "app_list", "target": "KVIO"}, ctx)
    assert result.ok
    assert "app_id：12" in result.message
    assert "包名：com.qiga.vio" in result.message


def test_ossie_模式标签不是知识库():
    from src.harness.base import ToolContext
    from src.ossie import OssieKnowledgeBase

    result = QueryKnowledgeTool().run(
        {"kind": KIND_METRIC_DETAIL, "target": "复购率"},
        ToolContext(kb=OssieKnowledgeBase()),
    )
    assert not result.ok
    assert "Ossie" in result.message
    assert "知识库里没有" not in result.message
