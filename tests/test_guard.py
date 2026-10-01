"""护栏测试：十二类坏 SQL 必须全拦，写对的也不许误拦。

验收标准（README「验收记录」表）：坏 SQL 全部拦截，而且**写对的不许误拦**。
这些断言是这套系统敢接生产数据的前提，不是凑覆盖率。

sitindw 的分区字段是 pt（不是 dt），格式 yyyyMMdd。
"""

from __future__ import annotations

import pytest

from src import guard
from src.guard import check_sql, ensure_limit, extract_tables

ALLOWED = {"dwd_social_call_di", "dwd_trade_payment_di", "dws_ug_level_stat_di"}

GOOD_SQL = """
SELECT app_name, sum(amount) AS call_revenue
FROM sitindw.dwd_social_call_di
WHERE pt = '20260925' AND status = 'PAID'
GROUP BY app_name
"""


def test_good_sql_passes():
    assert check_sql(GOOD_SQL, ALLOWED).ok


@pytest.mark.parametrize(
    "sql,expected_keyword",
    [
        # 1. 非只读语句
        ("DELETE FROM sitindw.dwd_social_call_di WHERE pt = '20260925'", "只允许 SELECT"),
        (
            (
                "INSERT INTO sitindw.dwd_social_call_di SELECT 1 "
                "FROM sitindw.dwd_social_call_di WHERE pt = '20260925'"
            ),
            "只允许 SELECT",
        ),
        ("DROP TABLE sitindw.dwd_social_call_di", "只允许 SELECT"),
        # 2. 缺分区字面量
        ("SELECT male_user_id FROM sitindw.dwd_social_call_di", "缺少 pt 分区字面量"),
        # 分区列被函数包住 → 分区裁剪失效，同样要拦
        (
            "SELECT male_user_id FROM sitindw.dwd_social_call_di WHERE date_sub(pt, 1) = '20260924'",
            "必须用字面量过滤",
        ),
        # 3. SELECT *
        ("SELECT * FROM sitindw.dwd_social_call_di WHERE pt = '20260925'", "禁止 SELECT *"),
        # 4. ADS / AL 层：取数只走公共层。**看 ETL ≠ 可以取**
        (
            "SELECT dau FROM sitindw.al_superset_retention_daily_report WHERE pt = '20260925'",
            "禁止从 ADS / AL 层取数",
        ),
        (
            (
                "SELECT sum(pay_amount) FROM sitindw.ads_core_index_di "
                "WHERE pt = '20260925' AND app_name = 'ALL'"
            ),
            "禁止从 ADS / AL 层取数",
        ),
        # 5. 编表名
        (
            "SELECT user_id FROM sitindw.dwd_social_call_di_v2 WHERE pt = '20260925'",
            "不在知识库中",
        ),
    ],
)
def test_bad_sql_is_blocked(sql: str, expected_keyword: str):
    result = check_sql(sql, ALLOWED)
    assert not result.ok, f"这条 SQL 应该被拦下：{sql}"
    assert expected_keyword in result.reason


def test_blocked_reason_is_actionable():
    """拒绝原因要能直接回灌给模型当修复线索，不能只说"不通过"。"""
    result = check_sql("SELECT * FROM sitindw.dwd_social_call_di WHERE pt = '20260925'", ALLOWED)
    assert "SELECT *" in result.reason
    assert len(result.reason) > 10


def test_partition_range_is_accepted():
    """闭区间是允许的（siyu 踩坑留下的规矩：左右都是闭区间）。"""
    sql = """
    SELECT pt, sum(amount) AS call_revenue
    FROM sitindw.dwd_social_call_di
    WHERE pt >= '20260919' AND pt <= '20260925' AND status = 'PAID'
    GROUP BY pt
    """
    assert check_sql(sql, ALLOWED).ok


def test_multiple_statements_are_blocked():
    sql = "SELECT user_id FROM sitindw.dwd_social_call_di WHERE pt = '20260925'; DROP TABLE x;"
    assert not check_sql(sql, ALLOWED).ok


def test_string_literal_containing_keyword_is_not_flagged():
    """取值里出现 drop 不该被误判成语句——先抠字符串再匹配。"""
    sql = """
    SELECT user_id FROM sitindw.dwd_social_call_di
    WHERE pt = '20260925' AND status = 'drop table'
    """
    assert check_sql(sql, ALLOWED).ok


def test_cte_name_is_not_treated_as_table():
    sql = """
    WITH paid AS (
        SELECT male_user_id, amount FROM sitindw.dwd_social_call_di
        WHERE pt = '20260925' AND status = 'PAID'
    )
    SELECT count(distinct male_user_id) AS payers FROM paid
    """
    assert check_sql(sql, ALLOWED).ok
    assert "paid" not in extract_tables(sql)


def test_join_tables_are_all_checked():
    sql = """
    SELECT p.app_name, sum(p.amount) AS payment_amount
    FROM sitindw.dwd_trade_payment_di p
    JOIN sitindw.dws_ug_level_stat_di u ON p.app_name = u.level_name
    WHERE p.pt = '20260925' AND u.pt = '20260925' AND u.level = 'account'
    GROUP BY p.app_name
    """
    assert check_sql(sql, ALLOWED).ok
    assert set(extract_tables(sql)) == {"sitindw.dwd_trade_payment_di", "sitindw.dws_ug_level_stat_di"}


def test_ensure_limit_appends_only_when_missing():
    assert "LIMIT 100" in ensure_limit("SELECT user_id FROM t", 100)
    assert ensure_limit("SELECT user_id FROM t LIMIT 5", 100).endswith("LIMIT 5")


def test_column_named_like_forbidden_word_is_fine():
    """created_at / updated_at 这类字段名不能被当成 DDL 关键字。"""
    sql = """
    SELECT id, created_at, updated_at
    FROM sitindw.dwd_social_call_di
    WHERE pt = '20260925'
    """
    assert check_sql(sql, ALLOWED).ok


# ── 下面几组是 review 找出来的漏洞，每条都对应一次真实的绕过 ──────────────────


def test_required_filter_must_appear_in_sql():
    """卡片声明的口径过滤必须真的出现在 SQL 里。

    这是「跑通了但数不对」的第一道防线：level='account' 是投放表的命门
    （四个层级各存一份花费，不锁层直接求和会翻几倍），漏了它 SQL 照样执行成功、
    图表照出、数字被放大数倍，而界面上看不出任何异常。
    """
    result = check_sql(
        "SELECT channel, sum(spend) FROM sitindw.dws_ug_level_stat_di WHERE pt = '20260925'",
        ALLOWED,
        required_filters=["level = 'account'（必须锁单层）"],
    )
    assert not result.ok
    assert "level = 'account'" in result.reason


def test_required_filter_passes_when_present():
    result = check_sql(
        "SELECT channel, sum(spend) FROM sitindw.dws_ug_level_stat_di "
        "WHERE pt = '20260925' AND level = 'account'",
        ALLOWED,
        required_filters=["level = 'account'（必须锁单层）"],
    )
    assert result.ok


@pytest.mark.parametrize(
    "where",
    [
        "level='account'",          # 模型常不写空格
        "level  =  'account'",      # 空格数量不定
        "u.level = 'account'",      # 带表别名
    ],
)
def test_required_filter_tolerates_whitespace_and_alias(where: str):
    """口径过滤写对了就不能拦。

    以前是"归一化后做子串比对"，于是 `status='PAID'`（不带空格）会被判成漏写，
    白烧一次重试——三次重试里少了三分之一，而且报错信息看着像模型写错了。
    """
    result = check_sql(
        f"SELECT u.channel, sum(u.spend) FROM sitindw.dws_ug_level_stat_di u "
        f"WHERE u.pt = '20260925' AND {where}",
        ALLOWED,
        required_filters=["level = 'account'（必须锁单层）"],
    )
    assert result.ok, result.reason


def test_required_filter_is_not_satisfied_by_a_longer_column_name():
    """反过来，`order_status='PAID'` 不能冒充 `status = 'PAID'`。

    宽松的方向只能是"空格"，不能是"列名边界"——否则一个**不同列**的过滤
    会被当成已满足，那是"漏写却没拦住"，比误判严重得多。
    """
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND order_status = 'PAID'",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
    )
    assert not result.ok
    assert "status = 'PAID'" in result.reason


@pytest.mark.parametrize(
    "written",
    [
        "status IN ('PAID', 'REFUNDED')",       # 卡片写的是集合，SQL 只是大小写和空格外
        "status in ( 'PAID' , 'REFUNDED' )",    # 标点旁边的空格也算语义一样
    ],
)
def test_required_filter_tolerates_punctuation_spacing(written: str):
    """判据是**语义一样就放行**，不只是"空格数量不同"。

    以前按空白切 token，`('PAID','REFUNDED')` 会变成一个整 token，
    于是 `( 'PAID' , 'REFUNDED' )` 这种同样正确的写法被拦下来。
    """
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        f"WHERE pt = '20260925' AND {written}",
        ALLOWED,
        required_filters=["status in ('PAID', 'REFUNDED')（口径要求）"],
    )
    assert result.ok, result.reason


@pytest.mark.parametrize(
    "written",
    [
        "status in ('PAID')",                       # 少了一个取值：口径被缩小了
        "status in ('PAID', 'REFUNDED', 'OTHER')",  # 多了一个取值：口径被放大了
    ],
)
def test_required_filter_in_list_still_checks_the_values(written: str):
    """片段里的**括号不能被当成"说明的开头"切掉**。

    切掉之后片段退化成 `status in`，核对就只剩"SQL 里有没有这个形状"，
    集合里写什么都放行——那是"漏写口径却没拦住"，比误拦严重得多。
    这两条以前是靠退化后的片段误打误撞过的，所以钉在这里。
    """
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        f"WHERE pt = '20260925' AND {written}",
        ALLOWED,
        required_filters=["status in ('PAID', 'REFUNDED')（口径要求）"],
    )
    assert not result.ok
    assert "status in ('PAID', 'REFUNDED')" in result.reason


def test_single_value_partition_in_is_accepted():
    """`pt in ('20260925')` 和 `pt = '20260925'` 完全等价，没有理由拦。

    多值的 IN 仍然不认——那可能是一次跨很多分区的扫描，交给错误信息去引导改写。
    """
    ok = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di WHERE pt in ('20260925')",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert ok.ok, ok.reason

    multi = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        "WHERE pt in ('20260901', '20260925')",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert not multi.ok
    assert "必须用字面量过滤" in multi.reason


def test_partition_range_must_match_computed_window():
    """只检查"有没有 8 位数字"挡不住 pt >= '20200101'——那是两年分区。"""
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di WHERE pt >= '20200101' AND pt <= '20260923'",
        ALLOWED,
        partition_range=("20260923", "20260923"),
    )
    assert not result.ok
    assert "超出了统计区间" in result.reason


def test_partition_range_passes_when_consistent():
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        "WHERE pt >= '20260919' AND pt <= '20260925'",
        ALLOWED,
        partition_range=("20260919", "20260925"),
    )
    assert result.ok


def test_other_eight_digit_literals_are_not_mistaken_for_partitions():
    """别的字段上的 8 位数字不能当成分区值。

    以前这里是"全文抓 8 位数字"，于是 `ext_id = '20240101'` 会被判成
    "分区值超出了统计区间"——正确的 SQL 被误拦，模型只好一遍遍重写。
    """
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND ext_id = '20240101' AND status = 'PAID'",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
        partition_range=("20260925", "20260925"),
    )
    assert result.ok, result.reason


def test_a_column_name_ending_in_pt_cannot_stand_in_for_the_partition():
    """`script = '20260925'` 里含 `pt = '20260925'`，但它不是分区条件。

    不卡标识符边界的话，这条**没有任何分区过滤**的全表扫描会被判成"分区写对了"——
    误拦只是白烧一次重试，漏放是按扫描量计费的真金白银，方向不能反。
    """
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di WHERE script = '20260925'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok
    assert "pt" in result.reason


def test_partition_column_in_backticks_is_accepted():
    """模型给列名加反引号（它常给表名加）不该被判成"没写分区字面量"。"""
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di WHERE `pt` = '20260925'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert result.ok, result.reason


def test_required_filter_written_only_in_a_comment_does_not_count():
    """口径过滤只写在 `--` 注释里的不算满足。

    核对用的是去注释后的版本；不然模型（或人）把条件抄进注释就能骗过这一层，
    而真正的 SQL 里并没有这个过滤——数字不对，界面上却看不出异常。
    """
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925'  -- status = 'PAID'\nAND app_name = 'x'",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
    )
    assert not result.ok
    assert "status = 'PAID'" in result.reason


def test_partition_between_is_accepted_and_range_checked():
    """BETWEEN 是等价的闭区间写法，以前被当成"没写分区字面量"拦下。

    认它不等于放宽成本护栏：两端仍然是字面量，分区裁剪照样生效，
    而且同样要被"区间没写飞"那条核对。
    """
    ok = check_sql(
        "SELECT pt, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt BETWEEN '20260919' AND '20260925' AND status = 'PAID'",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
        partition_range=("20260919", "20260925"),
    )
    assert ok.ok, ok.reason

    outside = check_sql(
        "SELECT pt, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt BETWEEN '20200101' AND '20260925' AND status = 'PAID'",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
        partition_range=("20260919", "20260925"),
    )
    assert not outside.ok
    assert "超出了统计区间" in outside.reason


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT t.* FROM sitindw.dwd_social_call_di t WHERE t.pt = '20260923'",
        "SELECT DISTINCT a.* FROM sitindw.dwd_social_call_di a WHERE a.pt = '20260923'",
    ],
)
def test_star_with_alias_is_blocked(sql: str):
    """模型在带别名的 SQL 里写 t.* 很常见，只拦裸的 SELECT * 等于没拦。"""
    assert not check_sql(sql, ALLOWED).ok


def test_comma_join_tables_are_checked():
    """逗号隐式 join 的第二张表也要进白名单和 ADS/AL 校验。"""
    unknown = check_sql(
        "SELECT a.app_name FROM sitindw.dwd_social_call_di a, sitindw.evil_table b "
        "WHERE a.pt = '20260923'",
        ALLOWED,
    )
    assert not unknown.ok and "不在知识库中" in unknown.reason

    ads = check_sql(
        "SELECT a.app_name FROM sitindw.dwd_social_call_di a, "
        "sitindw.ads_user_attr b WHERE a.pt = '20260923'",
        ALLOWED,
    )
    assert not ads.ok and "禁止从 ADS / AL 层取数" in ads.reason


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SELECT email FROM sitindw.dws_user_profile_df WHERE pt = '20260923'", "邮箱"),
        ("SELECT phone_number FROM sitindw.dws_user_profile_df WHERE pt = '20260923'", "手机号"),
        (
            (
                "SELECT substr(phone_number, 1, 3) FROM sitindw.dws_user_profile_df "
                "WHERE pt = '20260923'"
            ),
            "手机号",
        ),
    ],
)
def test_privacy_columns_are_blocked(sql, expected):
    """prompt 里已经明令禁止，但那是管模型的嘴；这层是管真正的执行。"""
    result = check_sql(sql, ALLOWED | {"dws_user_profile_df"})
    assert not result.ok
    assert expected in result.reason


def test_string_literal_containing_email_is_not_flagged():
    """字面量里的 mail 不算——先抠字符串再匹配，否则 `country = 'mail@x.com'` 会误伤。"""
    ok = check_sql(
        "SELECT country FROM sitindw.dws_user_profile_df "
        "WHERE pt = '20260923' AND country = 'mail@x.com'",
        ALLOWED | {"dws_user_profile_df"},
    )
    assert ok.ok


# ---------------------------------------------------------------------------
# 分区区间：两个方向都要查
#
# 写宽 = 多扫分区（花钱）；写窄 = 数字偏小但界面看不出来。以前只查了写宽，
# 于是"近 7 天"写成 `pt = '20260925'` 会一路放行，用户拿到的是 1/7 的数。
# ---------------------------------------------------------------------------


def test_partition_window_written_narrow_is_blocked():
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di WHERE pt = '20260925' AND status = 'PAID'",
        ALLOWED,
        partition_range=("20260919", "20260925"),
    )
    assert not result.ok
    assert "没有覆盖" in result.reason and "20260919" in result.reason


def test_partition_window_between_one_day_is_blocked():
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        "WHERE pt BETWEEN '20260925' AND '20260925' AND status = 'PAID'",
        ALLOWED,
        partition_range=("20260919", "20260925"),
    )
    assert not result.ok


def test_partition_window_written_wide_is_blocked():
    """反向：写宽是多花钱，报错要指向成本。"""
    result = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        "WHERE pt >= '20200101' AND pt <= '20260925' AND status = 'PAID'",
        ALLOWED,
        partition_range=("20260919", "20260925"),
    )
    assert not result.ok
    assert "超出了统计区间" in result.reason


def test_single_day_window_still_passes():
    """只有一天时，等值写法本来就该放行。"""
    ok = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di WHERE pt = '20260925' AND status = 'PAID'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert ok.ok, ok.reason


# ---------------------------------------------------------------------------
# 逗号隐式 join：子查询里、ON 之后的都得算出来
# ---------------------------------------------------------------------------


def test_comma_join_inside_subquery_is_caught():
    """子查询里的 `FROM a, ads_x` 也是表引用，漏了它等于 ADS 禁令和白名单都失效。"""
    result = check_sql(
        "SELECT t.app_name FROM ("
        "SELECT a.app_name FROM sitindw.dwd_social_call_di a, sitindw.ads_secret b "
        "WHERE a.pt = '20260925') t WHERE t.pt = '20260925'",
        ALLOWED,
    )
    assert not result.ok
    assert "ads_secret" in result.reason


def test_comma_join_after_on_clause_is_caught():
    result = check_sql(
        "SELECT a.app_name FROM sitindw.dwd_social_call_di a "
        "JOIN sitindw.dwd_trade_payment_di b ON a.app_name = b.app_name, sitindw.ads_evil e "
        "WHERE a.pt = '20260925'",
        ALLOWED,
    )
    assert not result.ok
    assert "ads_evil" in result.reason


def test_subquery_tables_are_extracted():
    tables = extract_tables(
        "SELECT t.x FROM (SELECT a.x FROM sitindw.dwd_social_call_di a, "
        "sitindw.dwd_trade_payment_di b WHERE a.pt='20260925') t"
    )
    assert set(tables) == {"sitindw.dwd_social_call_di", "sitindw.dwd_trade_payment_di"}


# ---------------------------------------------------------------------------
# 补项目前缀：只能改表名，不能动字面量和注释
# ---------------------------------------------------------------------------


def test_qualify_tables_does_not_touch_string_literals():
    """`remark = 'from haven'` 被改成 `'from sitindw.haven'` 就是静默改过滤值。"""
    from src.guard import qualify_tables

    out = qualify_tables(
        "SELECT app_name FROM dwd_social_call_di "
        "WHERE pt = '20260925' AND remark = 'from haven'",
        "sitindw",
    )
    assert "'from haven'" in out
    assert "sitindw.dwd_social_call_di" in out


def test_qualify_tables_does_not_touch_comments():
    from src.guard import qualify_tables

    out = qualify_tables(
        "SELECT app_name FROM dwd_social_call_di -- 参考 from dwd_trade_payment_di 的算法\n"
        "WHERE pt = '20260925'",
        "sitindw",
    )
    assert "-- 参考 from dwd_trade_payment_di 的算法" in out


# ---------------------------------------------------------------------------
# 口径过滤：反引号包着的列名要认（分区列那边已经认了）
# ---------------------------------------------------------------------------


def test_required_filter_accepts_backticked_column():
    ok = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND `status` = 'PAID'",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
    )
    assert ok.ok, ok.reason


# ---------------------------------------------------------------------------
# LIMIT：写了超大的也得压回上限
# ---------------------------------------------------------------------------


def test_oversized_limit_is_clamped():
    out = ensure_limit(
        "SELECT app_name FROM sitindw.dwd_social_call_di WHERE pt = '20260925' LIMIT 500000", 10000
    )
    assert "LIMIT 10000" in out
    assert "500000" not in out


def test_small_limit_is_kept():
    out = ensure_limit(
        "SELECT app_name FROM sitindw.dwd_social_call_di WHERE pt = '20260925' LIMIT 50", 10000
    )
    assert "LIMIT 50" in out


def test_missing_limit_is_appended():
    out = ensure_limit("SELECT app_name FROM sitindw.dwd_social_call_di WHERE pt = '20260925'", 10000)
    assert out.endswith("LIMIT 10000")


# ---------------------------------------------------------------------------
# 多表：每张表都要有分区过滤（成本）
#
# `WHERE a.pt = '...' AND a.status = 'PAID'` 会把 JOIN 的第二张表放过去——
# 那张表被全分区扫描，按扫描量计费，而这正是这条护栏存在的理由。
# ---------------------------------------------------------------------------


def test_join_second_table_without_partition_filter_is_blocked():
    result = check_sql(
        "SELECT a.app_name FROM sitindw.dwd_social_call_di a "
        "JOIN sitindw.dwd_trade_payment_di b ON a.app_name = b.app_name "
        "WHERE a.pt = '20260925' AND a.status = 'PAID'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok
    assert "每张表都要有" in result.reason


def test_join_with_every_table_constrained_passes():
    ok = check_sql(
        "SELECT a.app_name FROM sitindw.dwd_social_call_di a "
        "JOIN sitindw.dwd_trade_payment_di b ON a.app_name = b.app_name "
        "WHERE a.pt = '20260925' AND b.pt = '20260925' AND a.status = 'PAID'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert ok.ok, ok.reason


def test_single_table_is_unaffected():
    """单表只有一条过滤就够，不该被这条检查影响。"""
    ok = check_sql(
        "SELECT app_name FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert ok.ok, ok.reason


def test_multi_table_sql_built_by_code_still_passes():
    """代码拼的多表 SQL 每个分量子表各带一条无条件 pt 过滤，不能被误拦。

    这条是回归：新的"每张表都要有分区过滤"是计数启发式，最容易误伤的就是代码拼出来的形态。
    """
    # **写 `from src import …`**：全仓就这一处裸 `import multitable`，而它现在能跑
    # 只是因为 editable 安装把 `src/` 塞进了 `sys.path`——换个环境（非 editable 安装、
    # 别的机器）就会 ImportError，而这条测试是护栏"计数启发式"的回归网。
    from src import multitable
    from src.kb import KnowledgeBase

    kb = KnowledgeBase()
    checked = 0
    for card in kb.cards:
        if not card.is_multi_table:
            continue
        sql = multitable.build_sql(card, "pt = '20260925'", kb)
        verdict = check_sql(
            sql,
            kb.allowed_table_names(),
            partition_key="pt",
            required_filters=multitable.declared_filters(card),
            partition_range=("20260925", "20260925"),
        )
        assert verdict.ok, f"{card.qualified}: {verdict.reason}"
        checked += 1
    assert checked >= 1, "知识库里应该有至少一张多表卡片，否则这条测试没验到东西"


# ---------------------------------------------------------------------------
# 没被引用的 CTE 不算数
#
# `WITH dummy AS (…合格条件…) SELECT … FROM 真表`：真正执行的那段既没有分区条件
# 也没有口径过滤，但两道检查都能在 dummy 里找到"看着合格"的条件——同时被绕过。
# ---------------------------------------------------------------------------


def test_unreferenced_cte_cannot_satisfy_the_checks():
    result = check_sql(
        "WITH dummy AS (SELECT 1 FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID') "
        "SELECT app_name FROM sitindw.dwd_trade_payment_di WHERE pt = '20260925'",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok
    assert "dummy" in result.reason


def test_referenced_cte_is_fine():
    """被引用的 CTE 里的分区与口径条件是真的生效的，必须放行。"""
    ok = check_sql(
        "WITH daily AS (SELECT pt, sum(amount) AS amt FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID' GROUP BY pt) "
        "SELECT pt, amt FROM daily",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
        partition_range=("20260925", "20260925"),
    )
    assert ok.ok, ok.reason


def test_三张表只约束两张要被拦():
    """计数启发式要真的按表数比，不是"有两处过滤就放行"。"""
    result = check_sql(
        "SELECT a.app_name FROM sitindw.dwd_social_call_di a "
        "JOIN sitindw.dwd_trade_payment_di b ON a.app_name = b.app_name "
        "JOIN sitindw.dws_ug_level_stat_di c ON a.app_name = c.level_name "
        "WHERE a.pt = '20260925' AND b.pt = '20260925' AND a.status = 'PAID'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok
    assert "每张表都要有" in result.reason


def test_不带限定名的分区条件按出现次数算():
    """代码拼的 SQL 每个子查询里各带一条无条件 `pt = ...`，两条就能覆盖两张表。"""
    ok = check_sql(
        "SELECT a.app_name FROM "
        "(SELECT app_name FROM sitindw.dwd_social_call_di "
        " WHERE pt = '20260925' AND status = 'PAID') a "
        "JOIN (SELECT app_name FROM sitindw.dwd_trade_payment_di WHERE pt = '20260925') b "
        "ON a.app_name = b.app_name",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
        partition_range=("20260925", "20260925"),
    )
    assert ok.ok, ok.reason


def test_cte_引用链里每一环都算被用到():
    ok = check_sql(
        "WITH a AS (SELECT male_user_id, amount FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID'), "
        "b AS (SELECT sum(amount) AS amt FROM a) SELECT amt FROM b",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
        partition_range=("20260925", "20260925"),
    )
    assert ok.ok, ok.reason


def test_链上掉队的那个_cte_要被点名():
    """三个 CTE 里只有一个没被引用——报出来的应该是它，不是别的好 CTE。"""
    result = check_sql(
        "WITH a AS (SELECT male_user_id FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID'), "
        "orphan AS (SELECT 1 AS x FROM sitindw.dwd_trade_payment_di WHERE pt = '20260925') "
        "SELECT male_user_id FROM a",
        ALLOWED,
        required_filters=["status = 'PAID'（只有已接通并计费的通话产生收入）"],
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok
    assert "orphan" in result.reason


# ---------------------------------------------------------------------------
# 时间粒度（按月/按年分组）：表达式由代码算好，护栏核对它真的进了 SQL
#
# 为什么必须核：模型漏写、或自己换成 date_format(pt,'yyyy-MM')，分出来的粒度就不是
# 用户要的那个，而 SQL 照样跑得通、数字照样"看着正常"。
# ---------------------------------------------------------------------------


def test_时间粒度表达式必须落进_sql():
    result = check_sql(
        "SELECT pt, sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
        "WHERE pt >= '20260901' AND pt <= '20260915' GROUP BY pt",
        ALLOWED,
        partition_range=("20260901", "20260915"),
        required_expressions=["substr(pt, 1, 6)"],
    )
    assert not result.ok
    assert "时间粒度" in result.reason


def test_时间粒度表达式容忍空格差异():
    ok = check_sql(
        "SELECT substr(pt,1,6) AS stat_month, sum(amount) AS payment_amount "
        "FROM sitindw.dwd_trade_payment_di "
        "WHERE pt >= '20260901' AND pt <= '20260915' GROUP BY substr(pt, 1, 6)",
        ALLOWED,
        partition_range=("20260901", "20260915"),
        required_expressions=["substr(pt, 1, 6)"],
    )
    assert ok.ok, ok.reason


def test_没要求粒度时不检查表达式():
    """没让按月分组的时候，不该要求 SQL 里出现 substr。"""
    ok = check_sql(
        "SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
        "WHERE pt = '20260925'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert ok.ok, ok.reason


# ---------------------------------------------------------------------------
# 护栏自己的「声明与实现一致」
#
# 模块 docstring 那份清单写着「顺序即下文的执行顺序」，所以它该是**能逐条对上代码的
# 完整枚举**，不是随手写的介绍。这两条把它钉住：写了检查却没接线、加了检查却没写进
# 清单，都会在这里失败——而这两件事都不会让别的测试变红。
# ---------------------------------------------------------------------------

# 内联在 check_sql 里（没抽成 _check_ 函数）的检查，按执行顺序。
# 清单第 2 条把「只允许 SELECT/WITH」和「禁止 DDL/DML」合成了一类（两条正则 +
# 一条语句类型判断），所以这里记 5 条而不是 6 条。
INLINE_CHECKS = (
    "单条语句",
    "只读（SELECT / WITH，含禁 DDL / DML）",
    "表白名单",
    "禁 ADS / AL",
)


def _check_functions() -> list[str]:
    import inspect

    return sorted(
        name
        for name, obj in vars(guard).items()
        if name.startswith("_check_") and inspect.isfunction(obj)
    )


def test_每个_check_函数都真的接线了():
    """定义了却没被调用的检查等于没有，但它看起来是有的。

    这个仓库里踩过同形状的坑：`merge_tool_results` 从来没被调用过、工具包的隔离
    执行器从来没接线。护栏这边尤其不能这样——一个不跑的检查给的是"已经检查过了"
    的错觉，比没有检查更危险。
    """
    import types

    # **扫已加载模块的字节码，不读磁盘源码**：`inspect.getsource` 读的是文件当前内容，
    # 而跑测试时文件可能正被编辑保存——那一刻它会假红（实测撞到过一次）。
    # `co_names` 是这次真正被调用到的名字，模块加载完就固定了。
    names: set[str] = set()
    stack = [guard.check_sql.__code__]
    while stack:
        code = stack.pop()
        names.update(code.co_names)
        stack.extend(item for item in code.co_consts if isinstance(item, types.CodeType))
    unwired = [name for name in _check_functions() if name not in names]
    assert not unwired, f"这些检查定义了但 check_sql 里没调用：{unwired}"


def test_模块清单的条数和代码对得上():
    """docstring 说几类，代码里就得真有几处——那份清单是给人看的唯一入口。

    加了检查不补清单，清单就会开始骗人：读者按它评估"护栏覆盖了什么"，
    而实际覆盖面已经变了。
    """
    import re

    listed = len(re.findall(r"^\s+\d+\.", guard.__doc__ or "", re.MULTILINE))
    expected = len(_check_functions()) + len(INLINE_CHECKS)
    assert listed == expected, (
        f"模块 docstring 列了 {listed} 类，代码里是 {expected} 处"
        f"（{len(_check_functions())} 个 _check_ 函数 + {len(INLINE_CHECKS)} 处内联检查）。"
        f"加了检查就补进清单，删了就从清单里去掉"
    )


# ---------------------------------------------------------------------------
# extra_filters：SQL 里多出来的、没人认领的过滤条件
#
# 十二类检查只核"卡片声明的过滤有没有漏"，**不核有没有多**。模型在 WHERE 里
# 多写一句 `AND app_name = 'sitin'`，护栏一条都不拦，而用户以为在看全平台——
# 取数系统最危险的失败不是报错，是跑通了但数不对。
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql,kwargs,expected",
    [
        (
            "SELECT sum(amount) FROM t WHERE pt = '20260925'",
            {},
            [],
        ),
        (
            "SELECT sum(amount) FROM t WHERE pt = '20260925' AND status = 'PAID'",
            {"required_filters": ["status = 'PAID'（只算已支付）"]},
            [],
        ),
        (
            "SELECT sum(amount) FROM t WHERE pt = '20260925' AND status = 'PAID' AND app_name = 'sitin'",
            {"required_filters": ["status = 'PAID'"]},
            ["app_name = 'sitin'"],
        ),
        (
            "SELECT sum(amount) FROM t WHERE pt = '20260925' AND app_name = 'haven'",
            {"entity_filters": ["app_name = 'haven'"]},
            [],
        ),
        (
            "SELECT sum(amount) FROM t WHERE pt = '20260925' AND gid IS NOT NULL",
            {},
            ["gid IS NOT NULL"],
        ),
        (
            "SELECT 1 FROM t WHERE pt = '20260925' AND os IN ('ios','android')",
            {},
            ["os IN ('ios','android')"],
        ),
        (
            # 卡片声明的是复合过滤、SQL 用括号包住 → 整条就是那个条件，要认下来
            "SELECT 1 FROM t WHERE pt = '20260925' AND (a = 1 AND b = 2)",
            {"required_filters": ["a = 1 and b = 2"]},
            [],
        ),
        (
            # 但括号里**混着**一条没声明的 → 只报那一条，不能整组放行。
            # 这是最危险的一种：用户以为在看全平台，实际看的是 sitin。
            (
                "SELECT 1 FROM t WHERE pt >= '20260901' AND pt <= '20260925'"
                " AND (status = 'PAID' AND app_name = 'sitin')"
            ),
            {"required_filters": ["status = 'PAID'"]},
            ["app_name = 'sitin'"],
        ),
        (
            # BETWEEN 里的 AND 是语法的一部分，不能当成条件分隔符。
            # 切错的话两半都不含比较符 → 整条过滤被静默丢掉。
            (
                "SELECT 1 FROM t WHERE pt = '20260925' AND status = 'PAID'"
                " AND amount BETWEEN 1 AND 999999"
            ),
            {"required_filters": ["status = 'PAID'"]},
            ["amount BETWEEN 1 AND 999999"],
        ),
        (
            "SELECT 1 FROM t WHERE pt = '20260925' AND amount BETWEEN 1 AND 999999",
            {"required_filters": ["amount between 1 and 999999"]},
            [],
        ),
        (
            # 以分区列开头 ≠ 分区裁剪：`<>` 只会**收窄**范围（少查一天），
            # 而 check_sql 拦不住它（它只核"该查的在不在"，多出来的字面量收不齐）
            "SELECT 1 FROM t WHERE pt >= '20260901' AND pt <= '20260925' AND pt <> '20260910'",
            {},
            ["pt <> '20260910'"],
        ),
        (
            # 只是把分区区间括起来 → 不许假警报（假警报会让用户忽略这一列）
            "SELECT 1 FROM t WHERE (pt >= '20260924' AND pt <= '20260925') AND status = 'PAID'",
            {"required_filters": ["status = 'PAID'"]},
            [],
        ),
        (
            # 反引号写法认得出是同一个条件
            "SELECT 1 FROM t WHERE pt = '20260925' AND `status` = 'PAID'",
            {"required_filters": ["status = 'PAID'"]},
            [],
        ),
        (
            # 写在注释里的条件不算数——它不会被执行
            "SELECT sum(amount) FROM t -- AND app_name = 'sitin'\nWHERE pt = '20260925'",
            {},
            [],
        ),
        (
            # GROUP BY 的表达式不是过滤条件
            "SELECT substr(pt,1,6) FROM t WHERE pt >= '20260801' GROUP BY substr(pt,1,6)",
            {},
            [],
        ),
        (
            # HAVING 段也要看
            "SELECT gid, sum(x) FROM t WHERE pt = '20260925' GROUP BY gid HAVING sum(x) > 100",
            {},
            ["sum(x) > 100"],
        ),
    ],
)
def test_extra_filters(sql, kwargs, expected):
    from src.guard import extra_filters

    assert extra_filters(sql, **kwargs) == expected


# ---------------------------------------------------------------------------
# 语义对抗：布尔组合把义务架空（在场 ≠ 生效）
#
# 上面 87 个用例覆盖的是**写法变体**（空格、别名、反引号、BETWEEN、单值 IN），
# 一条都没有覆盖"条件确实写在 SQL 里、但已经不起作用"的形状——而那正是这套系统
# 最怕的失败：SQL 跑得通、数字看着正常，结果却是错的、或者贵了一个数量级。
#
# 分组：① 分区义务被 OR 架空 ② 口径义务被 NOT/OR 架空 ③ 度量口径被改写
#       ④ 合法等价写法一个都不许误拦（修判据最容易在这里翻车）
# ---------------------------------------------------------------------------

_SELECT_PREFIX = "SELECT app_name, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di"


@pytest.mark.parametrize(
    "where",
    [
        "pt = '20260925' OR 1 = 1",  # 恒真
        "pt = '20260925' OR true",
        "pt = '20260925' OR 9999 = 9999",
        "(pt = '20260925') OR (1 = 1)",  # 两边都括起来也照样
        "pt >= '20260925' AND pt <= '20260925' OR 1 = 1",
        "pt = '20260925' OR app_name = 'sitin'",  # 不需要恒真式，普通条件一样架空
    ],
)
def test_分区条件不能只写在_or_的一条分支上(where: str):
    """`pt = '...' OR 1 = 1` 里分区字面量**在场**，但分区裁剪已经失效。

    后果是**全分区扫描**——MaxCompute 按扫描量计费，这正是这条护栏存在的全部理由。
    `_check_partition_range` 也抓不到：`1 = 1` 不含第二个 8 位字面量。
    """
    result = check_sql(
        f"{_SELECT_PREFIX} WHERE {where}\nGROUP BY app_name",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok, f"这条 SQL 会扫全分区，必须拦：{where}"
    assert "OR" in result.reason


def test_优先级滑手_or_的第二个分支既没有分区也没有口径():
    """按 SQL 优先级，`a AND b AND c OR d` 读作 `(a AND b AND c) OR d`。

    模型在"或"义上补一句（「或 sugo 的」「haven 或 sugo」）就会写成这样，而这行 SQL
    长得完全正常：第二个分支既没有分区条件（全分区扫描）又没有口径条件（数字被改），
    **两道核心护栏被同一个 OR 同时废掉**。这是最现实的一种触发形状，不是畸形输入。
    """
    sql = (
        f"{_SELECT_PREFIX} WHERE pt = '20260925' AND status = 'PAID' "
        f"AND app_name = 'haven' OR app_name = 'sugo'\nGROUP BY app_name"
    )
    result = check_sql(
        sql,
        ALLOWED,
        required_filters=["status = 'PAID'"],
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok


def test_union_的第二个分支也要带分区():
    """UNION 是另一个轴：只看"顶层那一个 WHERE"会把第二个分支整段漏掉。"""
    sql = (
        f"{_SELECT_PREFIX} WHERE pt = '20260925'\nUNION ALL\n"
        f"SELECT app_name, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        f"WHERE status = 'PAID'"
    )
    result = check_sql(sql, ALLOWED, partition_range=("20260925", "20260925"))
    assert not result.ok


@pytest.mark.parametrize(
    "where",
    [
        "pt = '20260925' AND NOT status = 'PAID'",  # 方向反了
        "pt = '20260925' AND NOT (status = 'PAID')",
        "pt = '20260925' AND (status = 'PAID' OR status = 'REFUNDED')",  # 口径被污染
        "pt = '20260925' AND status = 'PAID' OR 1 = 1",  # 口径被架空
    ],
)
def test_口径条件不能只写在_or_的一条分支上或被_not_取反(where: str):
    """这四种写法里 `status = 'PAID'` 都**在场**，但口径已经不成立了。

    `(status = 'PAID' OR status = 'REFUNDED')` 尤其危险：模型"顺手把退款也算进来"
    是极自然的写法，数字被放大而界面完全正常。这正是 `_check_required_filters`
    的 docstring 自己声明要防的"跑通了但数不对"。
    """
    result = check_sql(
        f"{_SELECT_PREFIX} WHERE {where}\nGROUP BY app_name",
        ALLOWED,
        required_filters=["status = 'PAID'"],
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok, f"口径已经被改写/架空，必须拦：{where}"


@pytest.mark.parametrize(
    "sql,expected",
    [
        # 卡片声明的是 `sum(amount) AS call_revenue`（真实卡片里就写 AS 别名）
        (f"{_SELECT_PREFIX} WHERE pt = '20260925'", True),
        ("SELECT app_name, sum(amount) * 100 AS call_revenue FROM sitindw.dwd_social_call_di "
         "WHERE pt = '20260925'", False),
        ("SELECT app_name, sum(distinct amount) AS call_revenue FROM sitindw.dwd_social_call_di "
         "WHERE pt = '20260925'", False),
        ("SELECT app_name, count(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
         "WHERE pt = '20260925'", False),
        ("SELECT app_name, sum(other_fee) AS call_revenue FROM sitindw.dwd_social_call_di "
         "WHERE pt = '20260925'", False),
        ("SELECT app_name, coalesce(sum(amount), 0) AS call_revenue "
         "FROM sitindw.dwd_social_call_di WHERE pt = '20260925'", False),
        # 写法差异不算改写口径：空格 / 反引号 / 大小写 / 换行 / 别名不同
        ("SELECT app_name, SUM( `amount` ) AS call_revenue FROM sitindw.dwd_social_call_di "
         "WHERE pt = '20260925'", True),
        ("SELECT app_name, sum(\n  amount\n) AS 营业额 FROM sitindw.dwd_social_call_di "
         "WHERE pt = '20260925'", True),
    ],
)
def test_度量表达式必须和卡片口径一致(sql: str, expected: bool):
    """SELECT 层此前**完全没有硬校验**：WHERE 和 GROUP BY 都有人管，度量没人管。

    于是"留着别名、改了写法"这一整类错数无人拦——加系数、去/加 `distinct`、换字段、
    多套一层函数，SQL 全都跑得通、图全都画得出来，而用户分不出数字已经被改了。
    """
    result = check_sql(
        sql,
        ALLOWED,
        partition_range=("20260925", "20260925"),
        required_measure="sum(amount) AS call_revenue",
    )
    assert result.ok is expected, result.reason
    if expected:
        assert "measure" in result.satisfied


# ── 合法等价写法：修判据最容易在这里翻车（误拦 = 白烧一次重试）──────────────


@pytest.mark.parametrize(
    "sql",
    [
        # 单表带别名：`t.status` 就是 `status`
        "SELECT t.app_name, sum(t.amount) AS call_revenue FROM sitindw.dwd_social_call_di t "
        "WHERE t.pt = '20260925' AND t.status = 'PAID'",
        # 整条被括号包住
        "SELECT app_name, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE (pt = '20260925') AND (status = 'PAID')",
        # 括起来的一组合取项（语义上仍在 AND 层，必须能被认领）
        "SELECT app_name, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND (status = 'PAID' AND app_name IS NOT NULL)",
        # 单值 IN 与等值等价
        "SELECT app_name, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status IN ('PAID')",
        # 反引号 + 大小写
        "SELECT app_name, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE `pt` = '20260925' AND STATUS = 'PAID'",
        # 分区用 BETWEEN
        "SELECT app_name, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt BETWEEN '20260925' AND '20260925' AND status = 'PAID'",
        # CTE 里的分区与口径是真的生效的
        "WITH daily AS (SELECT pt, sum(amount) AS amt FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID' GROUP BY pt) SELECT pt, amt FROM daily",
        # `(A OR B)` 只在一个合取项内部：分区与口径对两条路径都生效，是正常的"或"义过滤
        "SELECT app_name, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925' AND status = 'PAID' "
        "AND (app_name = 'haven' OR app_name = 'sugo')",
    ],
)
def test_合法的等价写法一个都不许误拦(sql: str):
    """判据升级到"约束性"最大的风险就是把**写对了的**也拦下来。

    上面每一条都是合法 SQL，误拦的代价是白烧一次 LLM 重试（项目反复强调过这件事）。
    """
    result = check_sql(
        sql,
        ALLOWED,
        required_filters=["status = 'PAID'"],
        partition_range=("20260925", "20260925"),
    )
    assert result.ok, result.reason


def test_已知边界_外层过滤叠内层子查询会被判拦_fail_closed():
    """**这是一条有意保留的过度拦截**，钉在这里是为了它不会被悄悄改掉。

    `SELECT ... FROM (SELECT ... WHERE pt='x') a WHERE a.app = 'sitin'` 里分区条件
    在子查询里、对这条 SQL 是有效的成本约束，按理该放行。但"分区义务要在每个 WHERE
    段里成立"这条判据做了个保守取舍：

      选它 → 代价是这种形状被误拦一次（白烧一次重试，模型收到可操作的提示后能改写）
      不选它 → `... WHERE pt='x' UNION ALL SELECT ... WHERE a=1` 的第二个分支会漏过去，
                那是**真扫全分区**、按扫描量计费，而且没有任何别的检查能兜住

    方向按项目一贯的取舍（"误拦只是白烧一次重试，漏放是真金白银"）定死。真要放宽，
    得先把判据升级成"按每个查询块递归判定 FROM 子查询里有没有分区裁剪"，
    而不是在这里放水。
    """
    result = check_sql(
        "SELECT x.app_name, sum(x.amount) AS call_revenue FROM "
        "(SELECT app_name, amount FROM sitindw.dwd_social_call_di "
        " WHERE pt = '20260925' AND status = 'PAID') x "
        "WHERE x.app_name = 'sitin' GROUP BY x.app_name",
        ALLOWED,
        required_filters=["status = 'PAID'"],
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok
    assert "分区" in result.reason


def test_代码拼的_sql_走宽松档():
    """多表 / 归因切片的 SQL 由代码拼，谓词只有"代码算的分区 + 卡片声明的口径 +
    用户指定的实体"三个来源；而它们的过滤散在**各分量子的子查询**里，
    对整条语句做 ∀ 会把每一张多表卡片都误拦。所以 `provenance="assembled"` 不开严格档。
    """
    sql = (
        "SELECT a.app_name FROM "
        "(SELECT app_name FROM sitindw.dwd_social_call_di WHERE pt = '20260925') a "
        "JOIN (SELECT app_name FROM sitindw.dwd_social_call_di WHERE pt = '20260925') b "
        "ON a.app_name = b.app_name"
    )
    strict = check_sql(sql, ALLOWED, partition_range=("20260925", "20260925"))
    relaxed = check_sql(
        sql, ALLOWED, partition_range=("20260925", "20260925"), provenance="assembled"
    )
    assert strict.ok and relaxed.ok, (strict.reason, relaxed.reason)


def test_时间粒度必须是_group_by_的一等分组项():
    """只查"表达式在不在 SQL 里"挡不住 `GROUP BY substr(pt,1,6), pt`。

    那种写法表达式在场，可结果实际是按天一行——粒度悄悄变细，数字看着正常。
    错误文案一直说的是"要在 GROUP BY 里用同一个表达式"，现在实现和文案对齐了。
    """
    bad = check_sql(
        "SELECT substr(pt,1,6) AS stat_month, sum(amount) AS call_revenue "
        "FROM sitindw.dwd_social_call_di "
        "WHERE pt >= '20260901' AND pt <= '20260915' GROUP BY substr(pt,1,6), pt",
        ALLOWED,
        partition_range=("20260901", "20260915"),
        required_expressions=["substr(pt, 1, 6)"],
    )
    assert not bad.ok and "时间粒度" in bad.reason

    good = check_sql(
        "SELECT substr(pt,1,6) AS stat_month, sum(amount) AS call_revenue "
        "FROM sitindw.dwd_social_call_di "
        "WHERE pt >= '20260901' AND pt <= '20260915' GROUP BY substr(pt, 1, 6)",
        ALLOWED,
        partition_range=("20260901", "20260915"),
        required_expressions=["substr(pt, 1, 6)"],
    )
    assert good.ok, good.reason


# ── 其余几个具体缺陷 ──────────────────────────────────────────────────────


def test_ensure_limit_只看第一个_limit_曾经让外层大_limit_逃掉():
    """`(SELECT ... LIMIT 5) t LIMIT 500000` 里内层那个小的让外层 500000 原样留下。

    `row_limit`（默认 10000）形同虚设，50 万行照样进 pandas。带子查询的 SQL
    （去重、取 topN）里这种形状很常见。
    """
    sql = (
        "SELECT a, b FROM (SELECT a, b FROM dwd_x WHERE pt = '20260925' LIMIT 5) t LIMIT 500000"
    )
    out = ensure_limit(sql, 10000)
    assert "LIMIT 500000" not in out
    assert out.rstrip().endswith("LIMIT 10000")
    assert "LIMIT 5" in out, "小的那个是有意写窄的，不该被改"


def test_select_all_star_也要拦():
    """`ALL` 在 Hive / MaxCompute 里是合法关键字——那次"补别名写法"的修复漏了它。"""
    assert not check_sql(
        "SELECT ALL * FROM sitindw.dwd_social_call_di WHERE pt = '20260925'", ALLOWED
    ).ok


def test_字面量里的双横线不能把分区过滤一起砍掉():
    """`note = 'a--b'` 里的 `--` 不是注释开头。

    去掉注释时若不认字面量，`WHERE note='a--b' AND pt='20260925'` 会被砍成
    `WHERE note='a` —— 一条正确的 SQL 被判成"缺少分区字面量"，白烧一次重试，
    而错误信息指向的是分区，不是那个连字符。
    """
    result = check_sql(
        "SELECT app_name, sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE note = 'a--b' AND pt = '20260925'\nGROUP BY app_name",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert result.ok, result.reason


def test_以_pt_结尾的列不能在_join_里冒充第二张表的分区过滤():
    """`a.receipt = '20260925'` 里含 `pt = '20260925'`，但它不是分区条件。

    不带标识符边界的话，"第二张表根本没写分区条件"会被判成写好了——
    而那条路径是全分区扫描，按扫描量计费。作者已经为"是否存在分区字面量"
    那条加过这个边界，多表这条漏了。
    """
    result = check_sql(
        "SELECT a.app_name FROM sitindw.dwd_social_call_di a "
        "JOIN sitindw.dwd_trade_payment_di b ON a.app_name = b.app_name "
        "WHERE a.pt = '20260925' AND a.receipt = '20260925'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert not result.ok
    assert "分区" in result.reason


def test_join_on_里多写的过滤也要报出来():
    """内连接下 ON 与 WHERE 等价，ON 里多写的过滤同样是"悄悄改窄口径"的通道。

    但**列对列的关联键不算**（`t1.uid = t2.uid`）——全认的话每次 join 都报一堆假警报，
    而这一列的价值就在于报了就是真的。
    """
    from src.guard import extra_filters

    assert extra_filters(
        "SELECT a.user_id FROM dwd_a a JOIN dwd_b b ON a.user_id = b.user_id "
        "AND a.app_name = 'sitin' WHERE a.pt = '20260925'"
    ) == ["a.app_name = 'sitin'"]
    assert extra_filters(
        "SELECT a.user_id FROM dwd_a a JOIN dwd_b b ON a.user_id = b.user_id "
        "WHERE a.pt = '20260925'"
    ) == []


def test_不带前边界的_from_会把列名当表名():
    """`SELECT afrom, b FROM t` 里 `afrom` 的结尾就是 `from`。

    不带边界的话后面的列 `b` 会被当成表名送进白名单校验，一条正确的 SQL 被判成
    "表 b 不在知识库中"。
    """
    assert extract_tables(
        "SELECT afrom, b FROM sitindw.dwd_social_call_di WHERE pt = '20260925'"
    ) == ["sitindw.dwd_social_call_di"]


def test_护栏结果带回被满足的义务():
    """下游（`_invented_measures` 的改名豁免）要靠它区分"核过了"和"这次没核"。"""
    ok = check_sql(
        "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
        required_measure="sum(amount) AS call_revenue",
    )
    assert ok.satisfied == {"partition", "measure"}
    bare = check_sql(
        "SELECT sum(amount) AS call_revenue FROM sitindw.dwd_social_call_di "
        "WHERE pt = '20260925'",
        ALLOWED,
    )
    assert bare.satisfied == {"partition"}


# ---------------------------------------------------------------------------
# 义务的**方向**与**作用域**：片段在场 ≠ 义务生效
#
# 下面这一组全都是"SQL 语法完全合法、长得也正常，但义务已经失效"的形态。
# 它们此前全部放行，而后果都是最坏的那类：全分区扫描（按扫描量计费）、
# 或者数字被静默改掉而界面毫无异常。判据见 `guard.py` 的
# `_mask_negated`（方向）与 `_mask_subqueries`（作用域）。
# ---------------------------------------------------------------------------

_OBLIGATIONS = dict(
    required_filters=["status = 'PAID'"],
    partition_range=("20260925", "20260925"),
    required_measure="sum(amount) AS payment_amount",
)
_TABLE = "sitindw.dwd_trade_payment_di"



def _check_model_with(sql: str, obligations: dict) -> str:
    """按给定义务跑一遍 `check_sql`，返回理由（通过则空串）。"""
    result = check_sql(sql, ALLOWED, **obligations)
    return "" if result.ok else result.reason


def _check_model(sql: str):
    """按"模型写的 SQL"这条最严的档跑一遍（默认档就是它）。"""
    return check_sql(sql, ALLOWED, **_OBLIGATIONS)


_GOOD = f"SELECT sum(amount) AS payment_amount FROM {_TABLE} WHERE pt = '20260925' AND status = 'PAID'"


@pytest.mark.parametrize(
    "where",
    [
        # `pt = '20260925'` 作为子串**在场**，可它约束的是"除这一天之外的所有分区"——
        # 分区裁剪还在，方向反了，扫的是全历史。
        "NOT pt = '20260925' AND status = 'PAID'",
        "NOT (pt = '20260925') AND status = 'PAID'",
    ],
)
def test_not_取反的分区条件不算分区裁剪(where):
    """方向反了的分区条件，比没有更坏。"""
    result = _check_model(f"SELECT sum(amount) AS payment_amount FROM {_TABLE} WHERE {where}")
    assert not result.ok, "NOT 取反的分区条件被当成了「写了分区过滤」"
    assert "缺少" in result.reason or "分区" in result.reason


def test_not_取反的口径条件不算满足口径():
    result = _check_model(
        f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
        f"WHERE pt = '20260925' AND NOT status = 'PAID'"
    )
    assert not result.ok, "反过来的口径条件被认成满足口径了"


@pytest.mark.parametrize(
    "sql,why",
    [
        (
            f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
            f"WHERE uid IN (SELECT uid FROM {_TABLE} WHERE pt = '20260925') AND status = 'PAID'",
            "分区条件只在子查询里 → 主表全分区扫描",
        ),
        (
            f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
            f"WHERE pt = '20260925' "
            f"AND uid IN (SELECT uid FROM {_TABLE} WHERE pt = '20260925' AND status = 'PAID')",
            "口径条件只在子查询里 → 数字被静默放大",
        ),
    ],
)
def test_条件藏在子查询里不算(sql, why):
    """子查询里的条件约束的是子查询自己，对最外层要扫的表不生效。"""
    result = _check_model(sql)
    assert not result.ok, f"放行了：{why}"
    assert "子查询" in result.reason, result.reason


@pytest.mark.parametrize(
    "sql,why",
    [
        (
            f"{_GOOD} UNION ALL SELECT sum(amount) AS payment_amount FROM {_TABLE}",
            "UNION 第二支压根没有 WHERE → 真扫全分区",
        ),
        (
            f"WITH d AS ({_GOOD} UNION ALL SELECT sum(amount) AS payment_amount FROM {_TABLE}) "
            f"SELECT sum(amount) AS payment_amount FROM d WHERE pt = '20260925'",
            "CTE 里的第二支没有 WHERE（上面那层写了，判据问不到它）",
        ),
    ],
)
def test_union_分支没有_where_也要拦(sql, why):
    """按 UNION 切块、逐块问"你扫的那张表裁了没"。

    只按 WHERE 段问的话，没有 WHERE 的那一支连"段"都不存在，∀ 问不到它——
    而那一支是真扫全分区，按扫描量计费。实测两种形态都能放行（顶层 UNION、
    以及 CTE 里的 UNION 第二支）。
    """
    result = _check_model(sql)
    assert not result.ok, f"放行了：{why}"
    assert "没有分区裁剪" in result.reason, result.reason


def test_union_第二支换了口径要拦():
    """口径义务的 ∃ 不能跨 UNION 分支成立：一支 PAID、另一支 REFUNDED，
    合起来等于把退款也算进收入——数字被污染、界面上看不出来。"""
    result = _check_model(
        f"{_GOOD} UNION ALL SELECT sum(amount) AS payment_amount FROM {_TABLE} "
        f"WHERE pt = '20260925' AND status = 'REFUNDED'"
    )
    assert not result.ok, "第二支换个口径就把整条 SQL 放行了"
    assert "口径" in result.reason, result.reason


def test_union_两支都干净必须放行():
    """反向：两支都干净时不能误拦（切块判据最容易误伤的就是这个形态）。"""
    ok = _check_model(f"{_GOOD} UNION ALL {_GOOD}")
    assert ok.ok, ok.reason


def test_从_cte_读结果的那一块不要求自带口径():
    """`WITH d AS (A UNION ALL B) SELECT … FROM d`：外侧那块是从 CTE 读的，
    口径在 A / B 里已经加过。对它要求"你自己再带一条"会把合法形状误拦。"""
    ok = _check_model(
        f"WITH d AS ({_GOOD} UNION ALL {_GOOD}) "
        f"SELECT sum(amount) AS payment_amount FROM d WHERE pt = '20260925'"
    )
    assert ok.ok, ok.reason


def test_时间脊柱不扫表不误拦():
    """`SELECT '20260925' AS pt UNION ALL SELECT '20260926'` 不扫任何表，
    对它要求分区裁剪 / 口径是误拦。"""
    ok = _check_model(
        f"WITH spine AS (SELECT '20260925' AS pt UNION ALL SELECT '20260926' AS pt) "
        f"SELECT sum(t.amount) AS payment_amount FROM {_TABLE} t JOIN spine s ON t.pt = s.pt "
        f"WHERE t.pt = '20260925' AND t.status = 'PAID'"
    )
    assert ok.ok, ok.reason


@pytest.mark.parametrize(
    "sql,why",
    [
        (
            f"SELECT sum(amount) AS payment_amount FROM "
            f"(SELECT uid, amount, pt, status FROM {_TABLE}) x "
            f"WHERE pt = '20260925' AND status = 'PAID'",
            "派生表只做列裁剪，过滤写在外层（谓词会下推进去）",
        ),
        (
            f"WITH base AS (SELECT uid, amount, pt, status FROM {_TABLE}) "
            f"SELECT sum(amount) AS payment_amount FROM base "
            f"WHERE pt = '20260925' AND status = 'PAID'",
            "同上，换成 CTE",
        ),
    ],
)
def test_派生表只做列裁剪过滤写外层要放行(sql, why):
    """`FROM (SELECT uid, amount, pt, status FROM t) x WHERE pt='…'` 是**合法**写法。

    派生表在这里只做列裁剪，外层的过滤会下推进那次扫描，扫描量确实被裁了。
    把"这块自己得带 WHERE"的判据用到派生表 / CTE 正文上就是误拦——实测过的形状。
    那条判据只该对 **UNION 的分支**提（分支各自扫各自的表，没有外层那一说）。
    """
    ok = _check_model(sql)
    assert ok.ok, f"{why} 被拦了：{ok.reason}"


def test_union_all_括号包起来的分支也要查():
    """`UNION ALL (SELECT …)` 的括号**不是 WHERE 位子查询**——它是独立的一支。

    以前一律按"子查询"涂掉，于是这一支整个从检查里消失（掩码后只剩 `ALL`），
    "这一支没写分区条件"永远问不到（实测放行过）。
    """
    result = _check_model(
        f"{_GOOD} UNION ALL (SELECT sum(amount) AS payment_amount FROM {_TABLE})"
    )
    assert not result.ok, "括号包起来的 UNION 分支整个被涂掉了"
    assert "没有分区裁剪" in result.reason, result.reason


def test_union_第二支多_join_一张表也要认领口径():
    """口径义务是按**分支**算的，不是按表集合算的。

    第二支多 JOIN 一张表之后它的表集合就变了，如果按"表集合相同的块才互相要求"
    来判，这一支就漏了——而它确实没有 `status='PAID'`，退款被并进结果。
    """
    result = _check_model(
        f"{_GOOD} UNION ALL SELECT sum(amount) AS payment_amount FROM {_TABLE} a "
        f"JOIN sitindw.dws_ug_level_stat_di b ON a.uid = b.uid "
        f"WHERE a.pt = '20260925' AND b.pt = '20260925'"
    )
    assert not result.ok, "第二支换个表集合就绕过了口径义务"
    assert "口径" in result.reason, result.reason


def test_外层对_union_结果再过滤要放行():
    """外层对整个 UNION 的结果再过滤一遍时，数字是对的——不能按"每一支都要自带"拦。

    这条正是上一条的边界：豁免只在**分支之外**还有人认领时成立。顶层 UNION 没有
    "外面"（分支合起来就是整条语句），所以那里漏了就是真漏。
    """
    ok = _check_model(
        f"WITH d AS ("
        f"SELECT uid, amount, pt, status FROM {_TABLE} "
        f"WHERE pt = '20260925' AND status = 'PAID' "
        f"UNION ALL "
        f"SELECT uid, amount, pt, status FROM {_TABLE} WHERE pt = '20260925') "
        f"SELECT sum(amount) AS payment_amount FROM d "
        f"WHERE pt = '20260925' AND status = 'PAID'"
    )
    assert ok.ok, ok.reason


def test_派生表包一层也不能豁免藏条件的判据():
    """把整句包进派生表，**不能**让"条件藏在 WHERE 子查询里"那套判据失效。

    基线里这里有个洞（实测放行）：掩码的范围由"最外层 `FROM` 是不是派生表"决定，
    是的话整条 SQL 不掩码——于是 `uid IN (SELECT … WHERE pt='…')` 里的分区字面量
    被认领成分区裁剪，而派生表那次扫描是**全历史**、按扫描量计费。

    入口只值两个字符（`FROM (`），而"先聚合再关联"本来就常见，不写测试守不住。
    """
    result = _check_model(
        f"SELECT sum(x.amount) AS payment_amount FROM "
        f"(SELECT uid, amount FROM {_TABLE}) x "
        f"WHERE x.uid IN (SELECT uid FROM {_TABLE} WHERE pt = '20260925') "
        f"AND x.status = 'PAID'"
    )
    assert not result.ok, "包一层派生表就把「条件藏在子查询里」整个豁免掉了"
    assert "子查询" in result.reason, result.reason


@pytest.mark.parametrize(
    "sql,where_is_it",
    [
        # 分区字面量"在场"，但都不在 WHERE 里——扫的还是全分区。
        # 这几条以前也能拦住，**但报错说"被 OR 架空了"**，而 SQL 里根本没有 OR：
        # 模型照着去改 OR 分支，改完还是被拦（实测踩过这个措辞）。
        (
            f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
            f"WHERE status = 'PAID' GROUP BY pt HAVING pt = '20260925'",
            "HAVING",
        ),
        (
            f"SELECT (pt = '20260925') AS flag, sum(amount) AS payment_amount "
            f"FROM {_TABLE} WHERE status = 'PAID'",
            "投影",
        ),
        (
            f"SELECT sum(a.amount) AS payment_amount FROM {_TABLE} a JOIN {_TABLE} b "
            f"ON a.uid = b.uid AND b.pt = '20260925' WHERE a.status = 'PAID'",
            "JOIN 的 ON",
        ),
    ],
)
def test_分区条件不在_WHERE_里_报错要说准(sql, where_is_it):
    """拦是拦住了，**报错别把模型引到错的地方去**。

    这三种形状里没有 OR，说"分区条件被 OR 架空"会让模型去改 OR 分支——改完还是被拦。
    "压根没写"和"被 OR 架空"是两回事，措辞必须分开。
    """
    result = _check_model(sql)
    assert not result.ok, f"{where_is_it} 里的分区条件被当成分区裁剪了"
    assert "架空" not in result.reason, f"报错说是 OR 的问题，可这条 SQL 里没有 OR：{result.reason}"
    assert "没有分区裁剪" in result.reason, result.reason
    assert "pt" in result.reason


@pytest.mark.parametrize(
    "projection",
    [
        "sum(amount) AS payment_amount, *",  # 星号在列表后面
        "*, sum(amount) AS payment_amount",  # 星号在列表前面
        "sum(amount) AS payment_amount, t.*",  # 限定名的星号
        "sum(amount) AS payment_amount, * EXCEPT (status)",  # MaxCompute 的语法
    ],
)
def test_投影列表里任意位置的星号都要拦(projection):
    """**列式存储下扫一列还是扫全列，就是这个星号决定的**（按扫描量计费）。

    以前只认"SELECT 之后紧跟的那个星号"，于是星号写在列表后面就整条放行。
    """
    sql = f"SELECT {projection} FROM {_TABLE} WHERE pt = '20260925' AND status = 'PAID'"
    assert not check_sql(sql, ALLOWED).ok, f"放行了：{projection}"


def test_单表下度量带表别名不算改写口径():
    """`sum(t.amount)` 与 `sum(amount)` 是同一个度量。

    单表加别名完全合法，不认的话模型一起别名就判成"改写了度量口径"——
    而错误信息只说"不要改写度量口径"，它照不出问题在哪，最坏连烧三次重试。
    """
    ok = check_sql(
        f"SELECT sum(t.amount) AS payment_amount FROM {_TABLE} t "
        f"WHERE t.pt = '20260925' AND t.status = 'PAID'",
        ALLOWED,
        **{**_OBLIGATIONS, "required_filters": ["t.status = 'PAID'"]},
    )
    assert ok.ok, ok.reason


def test_双引号别名不算改写口径():
    """`AS "payment_amount"` 在 Hive / MaxCompute 里是合法写法。"""
    ok = check_sql(
        f'SELECT sum(amount) AS "payment_amount" FROM {_TABLE} '
        f"WHERE pt = '20260925' AND status = 'PAID'",
        ALLOWED,
        **{**_OBLIGATIONS, "required_filters": []},
    )
    assert ok.ok, ok.reason


def test_分区条件藏进子查询不能给别的表充数():
    """「每张表都要有分区过滤」是**计数**式的，而条数是能凑的。

    `a.pt = '…'` 一处、子查询里再写一处 = 两处，两表 JOIN 就被判成"两张都覆盖了"——
    而第二张表 b 一个分区条件都没有，会被全分区扫描（按扫描量计费）。
    凑数这条路必须堵死，否则这条检查形同虚设。
    """
    sql = (
        "SELECT a.app_name, b.amount AS payment_amount "
        "FROM dwd_social_call_di a JOIN dwd_trade_payment_di b ON a.uid = b.uid "
        "WHERE a.pt = '20260925' AND b.status = 'PAID' "
        "AND (SELECT pt FROM dwd_social_call_di WHERE pt = '20260925') = a.pt"
    )
    result = check_sql(sql, ALLOWED, partition_range=("20260925", "20260925"))
    assert not result.ok, "两表 JOIN 只有一处分区过滤，却被子查询里那处凑够了数"
    assert "分区过滤" in result.reason, result.reason


def test_字面量里的_or_不算分支():
    """`WHERE note = 'a OR b'` 里的 OR 是个**值**，不是布尔连接词。

    按它切分支的后果：前半段没有分区条件，一条完全正确的 SQL 被判成"分区条件被
    OR 架空"。假警报比不报更坏——它训练使用者忽略这一列，而这一列是发现真问题的
    唯一入口。
    """
    ok = check_sql(
        f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
        f"WHERE note = 'a OR b' AND pt = '20260925' AND status = 'PAID'",
        ALLOWED,
        **{**_OBLIGATIONS, "required_filters": ["status = 'PAID'"]},
    )
    assert ok.ok, ok.reason


def test_把条件括起来不算写在子查询里():
    """`(pt = '20260925')` 只是把条件括起来，是合法写法，不许误拦。

    作用域检查只涂**含 SELECT 的括号**，就是为了不误伤这一种。
    """
    ok = _check_model(
        f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
        f"WHERE (pt = '20260925') AND (status = 'PAID')"
    )
    assert ok.ok, ok.reason


def test_反引号里的分号不算多条语句():
    """`` SELECT `a;b` FROM t `` 里的分号是标识符的一部分。

    用 `";" in _strip_noise(sql)` 判会把它拦下来，而错误信息说的是"不要提交多条
    语句"——模型看不出问题在哪，只会把这条改写一遍再撞一次。
    """
    ok = check_sql(
        "SELECT `a;b` FROM sitindw.dwd_social_call_di WHERE pt = '20260925'",
        ALLOWED,
        partition_range=("20260925", "20260925"),
    )
    assert ok.ok, ok.reason


def test_真的多条语句还是要拦():
    """反向：跳开反引号不等于不再检查分号。"""
    result = check_sql(
        "SELECT a FROM sitindw.dwd_social_call_di WHERE pt = '20260925'; DROP TABLE x",
        ALLOWED,
    )
    assert not result.ok
    assert "多条语句" in result.reason or "非只读" in result.reason


@pytest.mark.parametrize(
    "column",
    [
        "device_brand",  # 里面有 `and`
        "color",  # 里面有 `or`
        "brand",
        "order_note",
        "android_version",
    ],
)
def test_标识符里嵌的_and_or_不能被当成连接词(column):
    """列名里就有 `and`/`or`，而切分器是逐字符 `.match()` 扫的——只写右边界的话
    会从标识符中间切开：`device_brand = 'apple'` 变成 `device_br` + `= 'apple'`，
    于是护栏报「分区条件被 OR 架空了（`= 'apple'`）」**把一条正确的 SQL 拦下**，
    白烧 3 次重试；`extra_filters` 同理会返回一个假的"多写的过滤"。

    假阳性比漏拦更坏：它教人忽略这一列，而这一列是发现真问题的唯一入口。
    """
    from src.guard import _split_top_level

    parts = _split_top_level(f"pt = 'x' AND {column} = 'v'")
    assert len(parts) == 2, parts
    assert column in parts[1], f"列名被从中间切开了：{parts}"

    sql = (
        f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
        f"WHERE pt = '20260925' AND {column} = 'v' AND status = 'PAID'"
    )
    assert _check_model(sql).ok, f"{column} 那条正确的 SQL 被拦了"


def test_连接词本身还是要切():
    """反向：真正的 AND / OR 照切，BETWEEN 里的 AND 不切（改了边界别把功能弄丢）。"""
    from src.guard import _split_top_level

    assert len(_split_top_level("a = 1 AND b = 2")) == 2
    assert len(_split_top_level("a = 1 OR b = 2")) == 2
    assert _split_top_level("pt BETWEEN '1' AND '2'") == ["pt BETWEEN '1' AND '2'"]


def test_派生表里的分区过滤算数():
    """`JOIN (SELECT … WHERE pt='x') b` 是**合法**写法——那次扫描真的被裁了。

    分区义务那条靠计数，而"子查询里的条件不算数"只该针对写在 WHERE 里的子查询
    （`uid IN (SELECT …)`，它不减少扫描量）。两者只能靠**位置**区分：只看"是不是
    子查询"的话，这条正确的 SQL 会被拦下、白烧一轮重试（实测过的假阳性）。
    """
    from src.guard import _check_partition_binding, _count_table_scans, _mask_subqueries

    other = "sitindw.dws_ug_level_stat_di"
    allowed = {_TABLE.split(".")[-1], other.split(".")[-1]}

    def binding(sql: str) -> str:
        masked = _mask_subqueries(sql)
        return _check_partition_binding(
            masked, "pt", [_TABLE, other], _count_table_scans(masked, allowed)
        )

    derived = (
        f"FROM {_TABLE} a JOIN (SELECT uid FROM {other} WHERE pt = '20260925') b "
        f"ON a.uid = b.uid WHERE a.pt = '20260925'"
    )
    assert binding(derived) == ""

    # 反向：写在 WHERE 里的子查询**不**算——它不裁扫描量（这条是原有契约）
    fake = (
        f"FROM {_TABLE} a JOIN {other} b ON a.uid = b.uid WHERE a.pt = '20260925' "
        f"AND b.uid IN (SELECT uid FROM {other} WHERE pt = '20260925')"
    )
    assert binding(fake) != ""

    # **分母是扫描次数不是去重表数**：同一张表扫两次就要两处分区条件。
    # 拿派生表里那处去顶另一张表的名额，第三张表就全分区扫描了（实测漏放过）。
    same_table_twice = (
        f"FROM {_TABLE} a JOIN (SELECT uid FROM {_TABLE} WHERE pt = '20260925') c "
        f"ON a.uid = c.uid JOIN {other} b ON a.uid = b.uid "
        f"WHERE a.pt = '20260925'"
    )
    assert binding(same_table_twice) != "", "派生表里的分区条件替另一张表顶了名额"


def test_CTE_和子查询里的裸星号也要拦():
    """星号在**任意嵌套层**都是全列展开——列式存储下扫的列数就是它决定的。

    旧版那句 `SELECT *` 的整句正则本来能拦住，改成"逐项看外层投影"之后漏了
    （相对基线是回归）。两种判据要一起用：逐项看覆盖"星号在投影列表任意位置"，
    整句扫覆盖"星号在任意嵌套层"。
    """
    # **直接问那个检查**，别断言 `_check_model(...).ok is False`：那条 SQL 可能因为
    # 别的原因（口径/区间）被拒，`ok is False` 无论如何都成立——第一版就是这么写的，
    # 把嵌套扫描那行删掉测试照样绿，等于没测。
    from src.guard import _check_select_star

    cte = (
        f"WITH x AS (SELECT * FROM {_TABLE} WHERE pt = '20260925') "
        f"SELECT uid FROM x WHERE pt = '20260925'"
    )
    assert "SELECT *" in _check_select_star(cte), "CTE 里的裸星号被放过了"

    derived = (
        f"SELECT uid FROM (SELECT * FROM {_TABLE} WHERE pt = '20260925') c "
        f"WHERE c.pt = '20260925'"
    )
    assert "SELECT *" in _check_select_star(derived), "派生表里的裸星号被放过了"

    # 反向：算术里的乘号不能误伤（`amount * rate` 是正常写法）。
    # 这里直接问那个谓词——拿 `_check_model` 测会被 `_check_measure` 拦下
    # （"不许给度量加系数"那条本来就该拦），看不出到底是谁拦的。
    from src.guard import _NESTED_STAR_ITEM

    assert not _NESTED_STAR_ITEM.search("SELECT amount * rate AS x FROM t")
    assert not _NESTED_STAR_ITEM.search("SELECT sum(amount) * 100 AS a, count(*) FROM t")


def test_HAVING_段不要求分区裁剪():
    """`HAVING` 在分组**之后**才过滤，它不减少扫描量。

    对它要求"这一段里要有分区裁剪"是**误拦一条正确的 SQL**：
    `WHERE pt='x' GROUP BY pt HAVING sum(amount) > 0` 实测被判成
    「第 2 段（WHERE / HAVING）里没有分区裁剪」——而 WHERE 里明明写着。
    """
    sql = (
        f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
        f"WHERE pt = '20260925' AND status = 'PAID' GROUP BY pt HAVING sum(amount) > 0"
    )
    assert _check_model(sql).ok, _check_model(sql).reason


def test_子查询里的字面量不能替外层凑区间():
    """区间核的是"**要扫的那些表**上绑的区间"，子查询里的不约束外层。

    读未掩码的 SQL 的话，`WHERE pt='20260925' AND uid IN (SELECT … WHERE pt>='20260901'
    AND pt<='20260925')` 会拿子查询的两个端点把外层「凑齐」，判成覆盖了整个区间——
    而外层只扫了一天，**数字偏小、界面上看不出来**。
    """
    # **走 check_sql**，别直接调 `_check_partition_range`：那样只测到函数"判得对不对"，
    # 测不到接线（调用点传的是原文还是掩码后的）——第一版就是直接调的，
    # 把调用点改回 `literal_sql` 测试照样绿，等于没测。
    wider = dict(_OBLIGATIONS, partition_range=("20260901", "20260925"))

    narrow = (
        f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
        f"WHERE pt = '20260925' AND status = 'PAID' AND uid IN "
        f"(SELECT uid FROM {_TABLE} WHERE pt >= '20260901' AND pt <= '20260925')"
    )
    reason = _check_model_with(narrow, wider)
    assert reason and "写窄" in reason, f"外层只扫一天没被发现：{reason!r}"

    # 反向：外层自己写全了就该通过
    full = (
        f"SELECT sum(amount) AS payment_amount FROM {_TABLE} "
        f"WHERE pt >= '20260901' AND pt <= '20260925' AND status = 'PAID' AND uid IN "
        f"(SELECT uid FROM {_TABLE} WHERE pt = '20260925')"
    )
    assert _check_model_with(full, wider) == ""


def test_旁支_CTE_的分区条件不能替_UNION_分支背书():
    """同一句里另一个 CTE 的 `status='PAID'` 是**旁支**，兜不住 UNION 分支。

    分支认领不了口径时要看"分支之外有没有人认领"（外层统一过滤那种写法是对的），
    但"之外"必须限定在**祖先括号链**上：`paid` 只是被 JOIN 了一下，挡不住退款行，
    而 sum 已经把 REFUNDED 算进去了。挖空豁免取材过宽的话这条会被放行。
    """
    result = _check_model(
        f"WITH paid AS (SELECT uid FROM {_TABLE} WHERE pt = '20260925' AND status = 'PAID'), "
        f"d AS (SELECT uid, amount, pt, status FROM {_TABLE} WHERE pt = '20260925' "
        f"UNION ALL SELECT uid, amount, pt, status FROM {_TABLE} WHERE pt = '20260925') "
        f"SELECT sum(a.amount) AS payment_amount FROM d a JOIN paid p ON a.uid = p.uid"
    )
    assert not result.ok, "旁支 CTE 的口径替 UNION 分支背了书"
    assert "口径" in result.reason, result.reason


def test_从_CTE_读结果的分支要展开后再判():
    """`SELECT … FROM base` 里 base 是 CTE——不展开就问不出这一支的实情。

    两种逃逸都实测放行过：① CTE 正文没有分区条件 → 这一支全分区扫描；
    ② 分支显式把口径换成 REFUNDED。判据要先把 CTE 正文并进这一支再看。
    """
    # ① 分区：CTE 正文里没有 pt，第二支也没有
    no_partition = _check_model(
        f"WITH base AS (SELECT uid, amount, pt, status FROM {_TABLE}) "
        f"SELECT sum(amount) AS payment_amount FROM base "
        f"WHERE pt = '20260925' AND status = 'PAID' "
        f"UNION ALL SELECT sum(amount) AS payment_amount FROM base"
    )
    assert not no_partition.ok, "分支扫的 CTE 全无分区条件，却被放行"
    assert "分区" in no_partition.reason, no_partition.reason

    # ② 口径：第二支显式写成 REFUNDED
    wrong_filter = _check_model(
        f"WITH base AS (SELECT uid, amount, pt, status FROM {_TABLE} WHERE pt = '20260925') "
        f"SELECT sum(amount) AS payment_amount FROM base "
        f"WHERE pt = '20260925' AND status = 'PAID' "
        f"UNION ALL SELECT sum(amount) AS payment_amount FROM base "
        f"WHERE pt = '20260925' AND status = 'REFUNDED'"
    )
    assert not wrong_filter.ok, "第二支明着换口径，被 CTE 挡过去了"
    assert "口径" in wrong_filter.reason, wrong_filter.reason

    # 反向：CTE 正文里带了口径，各分支就都算带上了（必须放行）
    ok = _check_model(
        f"WITH base AS (SELECT uid, amount, pt, status FROM {_TABLE} "
        f"WHERE pt = '20260925' AND status = 'PAID') "
        f"SELECT sum(amount) AS payment_amount FROM base WHERE pt = '20260925' "
        f"UNION ALL SELECT sum(amount) AS payment_amount FROM base WHERE pt = '20260925'"
    )
    assert ok.ok, ok.reason


def test_扫描次数要在未掩码的原文上数():
    """分母（扫了几次表）不能从掩码后的文本数——WHERE 子查询里的表会被数漏。

    数漏的后果不是"少报一次"，而是分母变成 1、整条检查被跳过：子查询里那张
    全分区扫描的表就没人管了。分子（分区条件条数）同理，派生表里真生效的那些
    必须算进来。
    """
    result = _check_model(
        f"SELECT sum(amount) AS payment_amount FROM {_TABLE} a "
        f"WHERE a.pt = '20260925' AND status = 'PAID' "
        f"AND a.uid IN (SELECT uid FROM sitindw.dws_ug_level_stat_di WHERE uid > 0)"
    )
    assert not result.ok, "子查询里那张表一次分区条件都没有，却被数漏了"
    assert "分区过滤" in result.reason, result.reason

    # 反向：CTE 名与真表同名时不能把它当成一次真表扫描（分母虚高会误拦）
    ok = _check_model(
        f"WITH dwd_trade_payment_di AS "
        f"(SELECT uid FROM {_TABLE} WHERE pt = '20260925') "
        f"SELECT sum(amount) AS payment_amount FROM dwd_trade_payment_di a "
        f"JOIN sitindw.dws_ug_level_stat_di b ON a.uid = b.uid "
        f"WHERE b.pt = '20260925' AND status = 'PAID'"
    )
    assert ok.ok, ok.reason


def test_join_进来的_cte_口径不能替分支认领():
    """被 JOIN 的 CTE **不裁这一支的行**，它的条件不能算这一支认领了口径。

    实测的形状：第二支 `FROM T b LEFT JOIN paid p ON b.uid = p.uid`，
    `paid` 正文里的 `status='PAID'` 替 `b` 认领了口径——而 `b` 的所有 status
    都被 sum 进来了（LEFT JOIN 连行都不裁）。逗号 join 同理。
    """
    prefix = (
        f"WITH paid AS (SELECT uid, pt, status FROM {_TABLE} "
        f"WHERE pt = '20260925' AND status = 'PAID') "
        f"{_GOOD} UNION ALL "
    )
    joined = _check_model(
        f"{prefix}SELECT sum(b.amount) AS payment_amount FROM {_TABLE} b "
        f"LEFT JOIN paid p ON b.uid = p.uid WHERE b.pt = '20260925'"
    )
    assert not joined.ok, "JOIN 进来的 CTE 替分支认领了口径"
    assert "口径" in joined.reason, joined.reason

    comma = _check_model(
        f"{prefix}SELECT sum(b.amount) AS payment_amount FROM {_TABLE} b, paid p "
        f"WHERE b.uid = p.uid AND b.pt = '20260925'"
    )
    assert not comma.ok, "逗号 join 进来的 CTE 替分支认领了口径"

    # 反向：**主 FROM** 就是 CTE 时正文算数（那份过滤确实作用在它们头上）
    ok = _check_model(
        f"WITH base AS (SELECT uid, amount, pt, status FROM {_TABLE} "
        f"WHERE pt = '20260925' AND status = 'PAID') "
        f"SELECT sum(amount) AS payment_amount FROM base WHERE pt = '20260925' "
        f"UNION ALL SELECT sum(amount) AS payment_amount FROM base WHERE pt = '20260925'"
    )
    assert ok.ok, ok.reason


def test_报错要指向出错的那条分支():
    """分支读 CTE 时，展开的正文不能把前一个 WHERE 段的边界吃掉。

    两段文本首尾相接的话，前一段最后一个 WHERE 段会一直吃到后一段末尾——
    `_claims` 拿到的是一条被污染的合取式，**本来认领了口径的那一支被判成没认领**，
    报错于是指向错的分支（模型照着改会把对的改坏）。
    """
    result = _check_model(
        f"WITH base AS (SELECT uid, amount, pt, status FROM {_TABLE} WHERE pt = '20260925') "
        f"SELECT sum(amount) AS payment_amount FROM base "
        f"WHERE pt = '20260925' AND status = 'PAID' "
        f"UNION ALL SELECT sum(amount) AS payment_amount FROM base "
        f"WHERE pt = '20260925' AND status = 'REFUNDED'"
    )
    assert not result.ok
    assert "UNION 第 2 条分支" in result.reason, f"指错了分支：{result.reason}"


def test_cte_名与真表同名时正文里的扫描要算数():
    """`WITH dwd_x AS (SELECT … FROM sitindw.dwd_x)`：正文里那次是**真扫描**。

    按名字排除 CTE 会把正文里那次扫描一起扣掉，分母于是偏小——
    `scans <= 1` 会让整条"每张表都要有分区条件"的检查被跳过。
    """
    from src.guard import _count_table_scans

    sql = (
        f"WITH dwd_trade_payment_di AS (SELECT uid, pt FROM {_TABLE}) "
        f"SELECT sum(amount) AS payment_amount FROM dwd_trade_payment_di a "
        f"JOIN sitindw.dws_ug_level_stat_di b ON a.uid = b.uid "
        f"WHERE a.pt = '20260925' AND b.pt = '20260925'"
    )
    scans = _count_table_scans(sql, {"dwd_trade_payment_di", "dws_ug_level_stat_di"})
    assert scans == 2, f"正文里那次真表扫描被当成 CTE 引用扣掉了（scans={scans}）"


def test_畸形_cte_dag_不会把展开撑爆():
    """`c_i` 同时引用 `c_{i-1}` 与 `c_{i-2}` 时，展开文本按斐波那契增长。

    实测过：12 层、1400 字符的输入要跑 53 秒（而 `check_sql` 每个分支还要展开两遍）。
    真实卡片生成的 SQL 是一两层，这里钉的是"畸形输入不许把一次校验拖到分钟级"。
    """
    import time

    ctes = [f"c0 AS (SELECT uid, amount, pt, status FROM {_TABLE} WHERE pt = '20260925')"]
    for i in range(1, 14):
        first = "c0" if i == 1 else f"c{i - 1}"
        second = "c0" if i <= 2 else f"c{i - 2}"
        ctes.append(
            f"c{i} AS (SELECT a.uid, a.amount, a.pt, a.status FROM {first} a "
            f"JOIN {second} b ON a.uid = b.uid WHERE a.pt = '20260925')"
        )
    sql = (
        f"WITH {', '.join(ctes)} SELECT sum(amount) AS payment_amount FROM c13 "
        f"WHERE pt = '20260925' AND status = 'PAID' "
        f"UNION ALL SELECT sum(amount) AS payment_amount FROM c13 WHERE pt = '20260925'"
    )
    started = time.monotonic()
    _check_model(sql)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, f"一次校验跑了 {elapsed:.1f} 秒——展开没封顶"


def test_主_from_包一层派生表也要能追到_cte():
    """`FROM (SELECT … FROM base) z` 只多包一层派生表——不能因此整支跳过。

    跳过的话，全分区扫描、或者显式换成 REFUNDED 的那一支就没人管了
    （实测两种都放行过）。主 FROM 要能往括号里看一层。
    """
    from src.guard import _main_from_name

    assert (
        _main_from_name("ALL SELECT sum(amount) AS payment_amount FROM (SELECT uid FROM base) z")
        == "base"
    )

    result = _check_model(
        f"WITH base AS (SELECT uid, amount, pt, status FROM {_TABLE} WHERE pt = '20260925') "
        f"{_GOOD} UNION ALL SELECT sum(amount) AS payment_amount "
        f"FROM (SELECT uid, amount, pt, status FROM base) z "
        f"WHERE z.pt = '20260925' AND z.status = 'REFUNDED'"
    )
    assert not result.ok, "包一层派生表就把这一支放过去了"
    assert "口径" in result.reason, result.reason

    # 反向：CTE 正文里带过滤时，包不包派生表都该放行
    ok = _check_model(
        f"WITH base AS (SELECT uid, amount, pt, status FROM {_TABLE} "
        f"WHERE pt = '20260925' AND status = 'PAID') "
        f"SELECT sum(amount) AS payment_amount FROM base WHERE pt = '20260925' "
        f"UNION ALL SELECT sum(amount) AS payment_amount "
        f"FROM (SELECT uid, amount, pt, status FROM base) z WHERE z.pt = '20260925'"
    )
    assert ok.ok, ok.reason


def test_长_cte_链不能把分支变成法外之地():
    """CTE 链超过展开层数上限时，那一支**仍然要被检查**。

    只按"解析到真表"决定跳不跳的话，链一长就解析不到真表，整支被静默跳过——
    实测 6 层就绕过去了。判据改成"引用了 CTE 就得检查"，链再长也躲不掉。
    """
    def chain(layers: int) -> str:
        ctes = [f"c0 AS (SELECT uid, amount, pt, status FROM {_TABLE} WHERE pt = '20260925')"]
        for i in range(1, layers):
            ctes.append(f"c{i} AS (SELECT uid, amount, pt, status FROM c{i - 1})")
        return (
            f"WITH {', '.join(ctes)} "
            f"SELECT sum(amount) AS payment_amount FROM c{layers - 1} "
            f"WHERE pt = '20260925' AND status = 'PAID' "
            f"UNION ALL SELECT sum(amount) AS payment_amount FROM c{layers - 1} "
            f"WHERE pt = '20260925' AND status = 'REFUNDED'"
        )

    for layers in (6, 8, 12):
        result = _check_model(chain(layers))
        assert not result.ok, f"{layers} 层链的第二支换了口径，却被放行"
        assert "口径" in result.reason, result.reason


def test_长_cte_链里口径写在最底层要放行():
    """反向：链路再长，只要口径在最底层 CTE 里写着，读它的分支就算带上了。"""
    ctes = [f"c0 AS (SELECT uid, amount, pt, status FROM {_TABLE} "
            f"WHERE pt = '20260925' AND status = 'PAID')"]
    for i in range(1, 6):
        ctes.append(f"c{i} AS (SELECT uid, amount, pt, status FROM c{i - 1})")
    ok = _check_model(
        f"WITH {', '.join(ctes)} {_GOOD} "
        f"UNION ALL SELECT sum(a.amount) AS payment_amount FROM c5 a "
        f"JOIN {_TABLE} b ON a.uid = b.uid WHERE b.pt = '20260925'"
    )
    assert ok.ok, ok.reason
