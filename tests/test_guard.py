"""护栏测试：九类坏 SQL 必须全拦，写对的也不许误拦。

验收标准（README「验收记录」表）：坏 SQL 全部拦截，而且**写对的不许误拦**。
这些断言是这套系统敢接生产数据的前提，不是凑覆盖率。

sitindw 的分区字段是 pt（不是 dt），格式 yyyyMMdd。
"""

from __future__ import annotations

import pytest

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
