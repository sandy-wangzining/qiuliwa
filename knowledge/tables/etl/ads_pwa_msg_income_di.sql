-- ads_pwa_msg_income_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- ============================================================================
-- PWA 女端「消息金日粒度数据」—— DataWorks 日调度节点（纯 ODPS SQL）
--
-- 口径来源：飞书表「PWA女端 消息金日粒度数据（每日更新）」的『口径说明』子表
-- 入参：    ${bizdate}   —— DataWorks 内置调度参数，格式 yyyyMMdd（无横线）
-- 出表：    ads_pwa_msg_income_di  动态分区 pt = yyyyMMdd（= 美东自然日）
-- 回溯：    [bizdate - (BACK_DAYS - 1), bizdate]，共 BACK_DAYS 天
--
-- ============================================================================
-- 🔧 要改的两个旋钮（都在 `p0` 里，各一个数字）
-- ============================================================================
--   back_days = 14   →  改 30 就是回溯 30 天。**不用改任何别的地方**，
--                       日期序列由 SEQUENCE 按它生成，DST 边界按美东规则实时算。
--                       上限校验 366 天（超过一年就没意义了，且会把成本放大）。
--
--   若想把 `back_days` 也做成 DataWorks 调度参数（这样同一份代码能跑不同窗口）：
--     ① 调度配置里新增参数 back_days
--     ② 把 p0 那行改成   CAST('${back_days}' AS BIGINT) AS back_days
--        ⚠️ 必须 CAST：字符串与 BIGINT 混算在 ODPS 里会报错或静默走偏；
--           p0 的 WHERE 里有 1~366 的区间校验兜底，越界直接产 0 行（不写坏数据）。
--
-- 一条语句产出 BACK_DAYS 个分区（动态分区，见末尾 PARTITION (pt)）。
-- 幂等：重跑同一天不会产生重复行 —— 每个分区是 INSERT OVERWRITE 整分区替换。
--
-- ============================================================================
-- 🔴 第一件必须看：源表必须带 `sitindw.` 项目前缀（否则报 Table not found）
-- ============================================================================
-- 现象（2026-10-30 用户实测）：
--   FAILED: ODPS-0130131:[87,10] Table not found - table
--   sitindw_dev.ods_prod_pg_dora_archat_pwa_balance_msg_flow_rt cannot be resolved
--
-- 原因：DataWorks 的**开发环境默认项目是 `sitindw_dev`**，而 ODS 源表在
--       **`sitindw`** 生产项目里。不带前缀时解析成 `sitindw_dev.<表>` → 找不到。
--
-- 约定（从 132 个生产节点快照里核对出来的写法，别自创）：
--   • **源表**（读）：一律带 `sitindw.` 前缀 —— 见 jx / pr_raw / v_raw 三处
--   • **目标表**（写）：**不带**前缀 —— 这样 dev 跑写 dev、生产跑写生产。
--     给目标表硬写 `sitindw.` 会让开发环境直接把数据写进生产表（这是事故，不是方便）。
--
-- ⚠️ 跨项目读 `sitindw.` 需要该项目已作为数据源挂到当前工作空间、且账号有读权限。
--    若加了前缀仍报错，先确认这两条，别去改表名。
--
-- ============================================================================
-- 🔴 第二件必须看：节点定时时间必须 >= 北京时间 14:00
-- ============================================================================
-- ${bizdate} 是「运行日期 T 的前一天」= T-1，而美东日 T-1 要到北京时间 T 日
-- 12:00(夏令时) / 13:00(冬令时) 才收口。所以：
--
--   定时时间            跑的时刻(美东)        美东日 T-1 状态     结果
--   ------------------  --------------------  -----------------  ----------------
--   北京 00:00          T-1 日 12:00 / 11:00  还差 12 小时没收口   ❌ 少一半数据
--   北京 13:00          T 日 01:00 / 00:00    刚收口，卡边界      ❌ 冬令时缺 1 小时
--   北京 14:00          T 日 02:00 / 01:00    已收口              ✅ 安全线
--   北京 15:00 及以后   T 日 03:00 / 02:00    早已收口            ✅ 推荐
--
-- ⚠️ **这条错了不会报错，只会静默少 10~12 小时的数据。**
--    与现表 update_msgpay_sheet.mjs 的节奏一致（那边 MIN_HOUR = 14，同一个原因）。
-- ⚠️ 回溯窗口里只有最新那天（= bizdate）是"刚收口"的，往前各天早已定型；
--    所以定时时间的约束只由最新那天决定，**改 back_days 不改变这条约束**。
--
-- ============================================================================
-- 🔴 第三件必须看：${bizdate} 未被替换时不会报错，会静默产出空结果
-- ============================================================================
-- p0 有一道长度 + 格式校验（`LENGTH=8 AND RLIKE '^[0-9]{8}$'`）：参数没替换时
-- 字面量 '${bizdate}' 长度是 11 → 被过滤 → 整条链路 0 行
-- → **INSERT 成功、零分区、零报错**。
--
-- ⚠️ 为什么用长度校验而不是 CAST：实测 `CAST('${bizdate}' AS BIGINT)` 在 ODPS 里
--    **不报错、静默返回 0**（宽松转换）。若用它做校验，会写进"指标全 0"的假数据
--    —— 那比空分区危险得多，因为"有数据"看起来像跑成功了。
-- ⇒ 排查方式：跑完 `SELECT COUNT(*) FROM ads_pwa_msg_income_di WHERE pt='...'`，
--    **0 行 = 参数没替换上**，不是"那天真的没收入"。
--
-- ============================================================================
-- 🔴 第四件必须看：三个数据源的日界**不一致**（实测反推，不是设计）
-- ============================================================================
--   日志         列        实测日界   证据
--   -----------  --------  ---------  --------------------------------------------
--   灯色流水     C~H,J~O   美东日     UTC 日 0/63 天匹配，美东日 54/63
--   探针任务     C~G,M~N   UTC 日     08-28 语音 2,444 笔 / $488.80（UTC 日）
--                                     == 表内；美东日 2,994 笔 / $598.80
--   视频收入     B         UTC 日     63/63 天逐位等于 UTC 日；
--                                     美东日 63 天合计差 942.30
--
-- 原因：原脚本 fetchFlowLight 用 etMidnightUtcMs 的**毫秒数**去比 timestamp
-- （epoch 对 epoch，正确表达美东日）；而 fetchProbe / fetchVideo 用
-- etMidnightUtcSqlTs 的**naive 字符串**去比 completed_at / created_at，
-- 跨类型比较把偏移吃掉，退化成 UTC 自然日。同一个意图、两种实现、两种结果。
-- ⇒ 这不是「同步延迟」也不是「数据差异」，别再归因成数据问题。
--
-- ⚠️ 口径说明子表写的是「美东自然日」，与上表矛盾。本 SQL 按**与历史逐位对齐**
--    优先，复刻了实际行为（探针/视频走 UTC 日）。
--    要改成符合口径说明（三源统一美东日）：把 pr_raw / v_raw 的 utc_day 换成
--    美东日（同 jx 的算法，即用 days_c 的 lo_ms/hi_ms 分桶）即可 —— 但历史行会对不上。
--
-- ============================================================================
-- 实现要点（三条都是"不知道就会静默算错"的坑，别改回去）
-- ============================================================================
-- 【1】日界一律由 DATEDIFF + epoch 毫秒推，禁止用 FROM_UNIXTIME / UNIX_TIMESTAMP
--      本项目的会话时区在两次查询之间变过（一次 America/New_York、一次 +8），
--      同一时间戳能差 12 小时；DATEDIFF 对 TIMESTAMP 还会因 DST 差 1 小时
--      （1970-01-01 是 EST、2026-10-28 是 EDT）。
--      只有 DATEDIFF(DATE, DATE, 'dd') 是可靠的纯算术，所以日界一律由它推。
--
-- 【2】DST 边界**算法化**，不查表（2026-10-30 改）
--      美国规则：3 月**第二个周日** 02:00 开始，11 月**第一个周日** 02:00 结束。
--      用 DAYOFWEEK 算出该年的两个周日，对任意年份都成立 —— 老版本硬编码
--      2024~2030 的边界表，2031 年起会静默按 EST 算（每天错 1 小时）。
--      已对账：2024-01-01 ~ 2035-12-31 共 4383 天，与本机 zoneinfo
--      America/New_York 的 UTC 偏移**逐日一致**。
--      ⚠️ 区间是 (开始日, 结束日]：开始日当天 00:00 还是 EST（02:00 才切），
--         结束日当天 00:00 还是 EDT。写成 [开始日, 结束日) 会让秋季结束日少 1 小时。
--      ⚠️ 起止两个边界（当天 00:00 与次日 00:00）**必须分别算偏移**，
--         写成 lo + 86400000 会在切换日静默误算一小时（不报错）。
--
-- 【3】2026-09-28 之前的流水 payload 是**双层编码**
--      外面裹了一层引号，GET_JSON_OBJECT(payload,'$.msg_type') 返回 NULL
--      （08-28 有 83,764 条全落 NULL）。必须套两层，见 jx.mt / jx.cents。
--
-- 成本量级：jx 用 mapjoin 广播 N 行日期表做分桶，比较次数是 O(源行数 × N)。
--          N=14 实测约 30 秒；N=30 同量级（扫描量由 win 的连续区间界定，
--          不随 N 放大，只有逐行比较次数变多）。若要 N>90，先看执行计划再调。
-- ============================================================================


WITH
-- ── 参数：代码里只有这一处 ${bizdate} ────────────────────────────────────
p0 AS (
    SELECT
        '${bizdate}'   AS pt_val,
        14             AS back_days     -- 🔧 回溯天数：14 = 近两周，30 = 近一月
),
params AS (
    SELECT
        pt_val,
        back_days,
        -- TO_DATE 只算一次：纯日历转换，不受会话时区影响
        CAST(TO_DATE(pt_val, 'yyyymmdd') AS DATE) AS d0
    FROM p0
    -- 🔒 入参校验（两道，任一不过则全链路 0 行，不写任何分区）
    --    ① 长度 8 且全数字 —— 挡住"${bizdate} 未替换"
    --       ⚠️ 别改成 CAST(pt_val AS BIGINT)：ODPS 对非法字符串不报错、静默返回 0
    --    ② 回溯天数在 1~366 —— 挡住手改成 0 / 负数 / 离谱值
    WHERE LENGTH(pt_val) = 8
      AND pt_val RLIKE '^[0-9]{8}$'
      AND back_days >= 1
      AND back_days <= 366
),

-- ── 偏移序列 0 .. back_days-1（日期序列的唯一来源）────────────────────────
-- 改回溯天数只改 p0 的 back_days，这里**一个字都不用动**。
-- ⚠️ 别退回成 `SELECT 0 AS i UNION ALL SELECT 1 ...` 手写 N 行：那是天数硬编码，
--    改 30 天要手补 17 行，且容易与 back_days 不一致（不一致会静默少算几天）。
idx AS (
    SELECT p.d0, p.back_days, v.i AS off
    FROM params p
    LATERAL VIEW EXPLODE(SEQUENCE(0, p.back_days - 1)) v AS i
),
-- 每天一行：day / pt / next_day / 两个年份（跨年时 next_day 可能进下一年）
days AS (
    SELECT
        TO_CHAR(dd, 'yyyy-mm-dd')                AS day,
        TO_CHAR(dd, 'yyyymmdd')                  AS pt,
        TO_CHAR(nd, 'yyyy-mm-dd')                AS next_day,
        DATEDIFF(dd, DATE '1970-01-01', 'dd')    AS epoch_day,
        SUBSTR(TO_CHAR(dd, 'yyyy-mm-dd'), 1, 4)  AS y,
        SUBSTR(TO_CHAR(nd, 'yyyy-mm-dd'), 1, 4)  AS y_next
    FROM (
        SELECT DATEADD(d0, -off, 'dd')     AS dd,
               DATEADD(d0, -off + 1, 'dd') AS nd
        FROM idx
    ) t
),
-- 窗口涉及到的年份（通常 1 个，跨年 2 个）
yrs AS (
    SELECT y      AS y FROM days
    UNION
    SELECT y_next AS y FROM days
),
-- 该年的两个 DST 边界（美国规则，算法化，对任意年份成立）
-- DAYOFWEEK: 周日=1 … 周六=7（2026-03-01 实测 = 1，正是周日）
--   第一个周日的偏移 = (7 - (dow-1) % 7) % 7   ← 3/1 本身是周日时得 0
--   第二个周日       = 第一个 + 7
dst AS (
    SELECT /*+ mapjoin(t) */
        y,
        DATEADD(CAST(CONCAT(y, '-03-01') AS DATE),
                (7 - (DAYOFWEEK(CAST(CONCAT(y, '-03-01') AS DATE)) - 1) % 7) % 7 + 7,
                'dd')                                                   AS second_sun_mar,
        DATEADD(CAST(CONCAT(y, '-11-01') AS DATE),
                (7 - (DAYOFWEEK(CAST(CONCAT(y, '-11-01') AS DATE)) - 1) % 7) % 7,
                'dd')                                                   AS first_sun_nov
    FROM yrs
),
-- 每天的 UTC 偏移小时数（EDT=4 / EST=5），当天与次日分别算
days_b AS (
    SELECT
        d.day, d.pt, d.next_day, d.epoch_day,
        CASE WHEN d.day      > TO_CHAR(a.second_sun_mar, 'yyyy-mm-dd')
               AND d.day     <= TO_CHAR(a.first_sun_nov,  'yyyy-mm-dd') THEN 4 ELSE 5 END AS off_h,
        CASE WHEN d.next_day > TO_CHAR(b.second_sun_mar, 'yyyy-mm-dd')
               AND d.next_day <= TO_CHAR(b.first_sun_nov,  'yyyy-mm-dd') THEN 4 ELSE 5 END AS off_h_next
    FROM days d
    JOIN dst a ON a.y = d.y
    JOIN dst b ON b.y = d.y_next
),
-- 落成毫秒边界（美东日）与 UTC 时间戳边界（探针/视频用）
days_c AS (
    SELECT
        day, pt, next_day, epoch_day,
        -- 美东日 [00:00, 次日 00:00)，单位毫秒
        (epoch_day * 86400 + off_h * 3600) * 1000                         AS lo_ms,
        ((epoch_day + 1) * 86400 + off_h_next * 3600) * 1000              AS hi_ms,
        -- UTC 日边界
        CAST(CONCAT(day,      ' 00:00:00') AS TIMESTAMP)                  AS utc_lo_ts,
        CAST(CONCAT(next_day, ' 00:00:00') AS TIMESTAMP)                  AS utc_hi_ts
    FROM days_b
),
-- 整个窗口的扫描范围：**一次扫描覆盖整段窗口**，不要按天循环扫 N 遍
win AS (
    SELECT MIN(lo_ms)     AS glo_ms,
           MAX(hi_ms)     AS ghi_ms,
           MIN(utc_lo_ts) AS gutc_lo,
           MAX(utc_hi_ts) AS gutc_hi
    FROM days_c
),

-- ── ① 灯色流水（⚠️ 美东日）────────────────────────────────────────────────
-- 分桶方式：mapjoin 广播日期表，逐行判段并打上所属 day。
-- ⚠️ 不要改成"用固定 -4h 算日期"：那在 DST 切换日会错 1 小时，且不报错。
jx AS (
    SELECT /*+ mapjoin(d, w) */
        d.day AS biz_day,
        LOWER(COALESCE(
            GET_JSON_OBJECT(f.payload, '$.msg_type'),
            GET_JSON_OBJECT(GET_JSON_OBJECT(f.payload, '$'), '$.msg_type')
        )) AS mt,
        CAST(COALESCE(
            GET_JSON_OBJECT(f.payload, '$.amount_cents'),
            GET_JSON_OBJECT(GET_JSON_OBJECT(f.payload, '$'), '$.amount_cents')
        ) AS BIGINT) AS cents
    FROM sitindw.ods_prod_pg_dora_archat_pwa_balance_msg_flow_rt f
    CROSS JOIN win w
    CROSS JOIN days_c d
    WHERE f.source = 'pwa4'
      AND f.status = 'FINISH'
      AND f.timestamp >= w.glo_ms
      AND f.timestamp <  w.ghi_ms
      AND f.timestamp >= d.lo_ms
      AND f.timestamp <  d.hi_ms
),
f_agg AS (
    SELECT biz_day, mt, COUNT(*) AS n, COALESCE(SUM(cents), 0) AS cents
    FROM jx
    WHERE mt IN ('green', 'yellow', 'red')
    GROUP BY biz_day, mt
),
f AS (
    SELECT
        biz_day AS day,
        SUM(CASE WHEN mt = 'green'  THEN n     ELSE 0 END) AS gn,
        SUM(CASE WHEN mt = 'green'  THEN cents ELSE 0 END) AS gc,
        SUM(CASE WHEN mt = 'yellow' THEN n     ELSE 0 END) AS yn,
        SUM(CASE WHEN mt = 'yellow' THEN cents ELSE 0 END) AS yc,
        SUM(CASE WHEN mt = 'red'    THEN n     ELSE 0 END) AS rn,
        SUM(CASE WHEN mt = 'red'    THEN cents ELSE 0 END) AS rc
    FROM f_agg
    GROUP BY biz_day
),

-- ── ② 探针任务（⚠️ UTC 日，复刻原脚本行为）────────────────────────────────
-- completed_at 是 naive-UTC 时间戳 → 取前 10 位就是 UTC 自然日，
-- 与单日版 `>= utc_lo_ts AND < utc_hi_ts` 完全等价，且不用逐日循环。
pr_raw AS (
    SELECT /*+ mapjoin(w) */
        SUBSTR(CAST(a.completed_at AS STRING), 1, 10) AS utc_day,
        LOWER(COALESCE(a.status, 'null'))             AS light,
        a.probe_type                                  AS ptype,
        CAST(GET_JSON_OBJECT(a.rewards, '$[0].cents') AS BIGINT) AS cents
    FROM sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt a
    CROSS JOIN win w
    WHERE a.task_type = 'probe'
      AND a.probe_type IN ('voice', 'selfie')
      AND a.completion_reason = 'COMPLETED'
      AND a.completed_at >= w.gutc_lo
      AND a.completed_at <  w.gutc_hi
),
pr AS (
    SELECT
        d.day,
        SUM(CASE WHEN p.light = 'green'  THEN 1       ELSE 0 END) AS gn,
        SUM(CASE WHEN p.light = 'green'  THEN p.cents ELSE 0 END) AS gc,
        SUM(CASE WHEN p.light = 'yellow' THEN 1       ELSE 0 END) AS yn,
        SUM(CASE WHEN p.light = 'yellow' THEN p.cents ELSE 0 END) AS yc,
        SUM(CASE WHEN p.light = 'red'    THEN 1       ELSE 0 END) AS rn,
        SUM(CASE WHEN p.light = 'red'    THEN p.cents ELSE 0 END) AS rc,
        SUM(CASE WHEN p.ptype = 'voice'  THEN 1       ELSE 0 END) AS vn,
        SUM(CASE WHEN p.ptype = 'voice'  THEN p.cents ELSE 0 END) AS vc,
        SUM(CASE WHEN p.ptype = 'selfie' THEN 1       ELSE 0 END) AS sn,
        SUM(CASE WHEN p.ptype = 'selfie' THEN p.cents ELSE 0 END) AS sc
    FROM days_c d
    LEFT JOIN pr_raw p ON p.utc_day = d.day
    GROUP BY d.day
),

-- ── ③ 视频收入（⚠️ UTC 日，不是美东日！见头部说明）──────────────────────
v_raw AS (
    SELECT /*+ mapjoin(w) */
        SUBSTR(CAST(h.created_at AS STRING), 1, 10) AS utc_day,
        CAST(h.balance_change AS DOUBLE)            AS amt
    FROM sitindw.ods_prod_pg_dora_archat_pwa_user_balance_change_history_rt h
    CROSS JOIN win w
    WHERE h.change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_VIDEO_CALL'
      AND CAST(h.balance_change AS DOUBLE) > 0
      AND h.created_at >= w.gutc_lo
      AND h.created_at <  w.gutc_hi
),
v AS (
    SELECT
        d.day,
        COALESCE(SUM(p.amt), 0) AS usd
    FROM days_c d
    LEFT JOIN v_raw p ON p.utc_day = d.day
    GROUP BY d.day
)

INSERT OVERWRITE TABLE ads_pwa_msg_income_di PARTITION (pt)
SELECT
    ROUND(COALESCE(v.usd, 0), 2)                                            AS video_usd,
    ROUND((COALESCE(f.gc, 0) - COALESCE(pr.gc, 0)) / 10000.0, 4)            AS green_usd,
    ROUND((COALESCE(f.yc, 0) - COALESCE(pr.yc, 0)) / 10000.0, 4)            AS yellow_usd,
    ROUND((COALESCE(f.rc, 0) - COALESCE(pr.rc, 0)) / 10000.0, 4)            AS red_usd,
    ROUND( COALESCE(pr.vc, 0)              / 10000.0, 4)                    AS voice_usd,
    ROUND( COALESCE(pr.sc, 0)              / 10000.0, 4)                    AS selfie_usd,
    -- text_usd = C+D+E+F+G。**必须五项相加，不能简化成"三色流水总额"** ——
    -- 两者只在"探针 reward 恰好等于流水里打包的金额"时相等；
    -- 实测 2026-09-14 差 0.24 USD（探针 reward 与流水打包金额有出入）。
    ROUND(
        ROUND((COALESCE(f.gc, 0) - COALESCE(pr.gc, 0)) / 10000.0, 4)
      + ROUND((COALESCE(f.yc, 0) - COALESCE(pr.yc, 0)) / 10000.0, 4)
      + ROUND((COALESCE(f.rc, 0) - COALESCE(pr.rc, 0)) / 10000.0, 4)
      + ROUND( COALESCE(pr.vc, 0)              / 10000.0, 4)
      + ROUND( COALESCE(pr.sc, 0)              / 10000.0, 4)
    , 2)                                                                    AS text_usd,
    ROUND(
        ROUND(COALESCE(v.usd, 0), 2)
      + ROUND(
          ROUND((COALESCE(f.gc, 0) - COALESCE(pr.gc, 0)) / 10000.0, 4)
        + ROUND((COALESCE(f.yc, 0) - COALESCE(pr.yc, 0)) / 10000.0, 4)
        + ROUND((COALESCE(f.rc, 0) - COALESCE(pr.rc, 0)) / 10000.0, 4)
        + ROUND( COALESCE(pr.vc, 0)              / 10000.0, 4)
        + ROUND( COALESCE(pr.sc, 0)              / 10000.0, 4)
        , 2)
    , 2)                                                                    AS total_usd,
    COALESCE(f.gn, 0) - COALESCE(pr.gn, 0)                                  AS green_n,
    COALESCE(f.yn, 0) - COALESCE(pr.yn, 0)                                  AS yellow_n,
    COALESCE(f.rn, 0) - COALESCE(pr.rn, 0)                                  AS red_n,
    COALESCE(pr.vn, 0)                                                      AS voice_n,
    COALESCE(pr.sn, 0)                                                      AS selfie_n,
    COALESCE(f.gn, 0) - COALESCE(pr.gn, 0)
  + COALESCE(f.yn, 0) - COALESCE(pr.yn, 0)
  + COALESCE(f.rn, 0) - COALESCE(pr.rn, 0)
  + COALESCE(pr.vn, 0) + COALESCE(pr.sn, 0)                                 AS text_n,
    -- ⚠️ 动态分区列必须放在**最后一列**，与 PARTITION (pt) 一一对应
    d.pt                                                                    AS pt
FROM days_c d
LEFT JOIN f  ON f.day  = d.day
LEFT JOIN pr ON pr.day = d.day
LEFT JOIN v  ON v.day  = d.day;


-- ============================================================================
-- 建表 DDL（只需执行一次；agent 不代为执行 DDL/DML）
-- ============================================================================
-- CREATE TABLE IF NOT EXISTS ads_pwa_msg_income_di (
--     video_usd   DECIMAL(20,2)  COMMENT '视频收入（USD）',
--     green_usd   DECIMAL(20,4)  COMMENT '绿灯收入（USD，已扣探针）',
--     yellow_usd  DECIMAL(20,4)  COMMENT '黄灯收入（USD，已扣探针）',
--     red_usd     DECIMAL(20,4)  COMMENT '红灯收入（USD，已扣探针）',
--     voice_usd   DECIMAL(20,4)  COMMENT '语音探针收入（USD）',
--     selfie_usd  DECIMAL(20,4)  COMMENT '自拍探针收入（USD）',
--     text_usd    DECIMAL(20,2)  COMMENT '文字收入合计 = 三色(扣探针) + 两类探针',
--     total_usd   DECIMAL(20,2)  COMMENT '总收入 = 视频 + 文字合计',
--     green_n     BIGINT         COMMENT '绿灯条数（已扣探针）',
--     yellow_n    BIGINT         COMMENT '黄灯条数（已扣探针）',
--     red_n       BIGINT         COMMENT '红灯条数（已扣探针）',
--     voice_n     BIGINT         COMMENT '语音探针条数',
--     selfie_n    BIGINT         COMMENT '自拍探针条数',
--     text_n      BIGINT         COMMENT '文字条数合计'
-- )
-- COMMENT 'PWA女端消息金日粒度数据'
-- PARTITIONED BY (pt STRING COMMENT '美东自然日 yyyyMMdd')
-- LIFECYCLE 365;
--
-- ⚠️ 动态分区列必须是 SELECT 的**最后一列**，且与 PARTITION (pt) 一一对应。
--
-- ============================================================================
-- 上线前自检（**不落表**，只在本地核对；把 INSERT 行删掉即可当查询跑）
-- ============================================================================
-- 1) 行数必须等于 back_days（不是"至少"）：
--      N=14 → 14 行，N=30 → 30 行。少一行 = 序列生成坏了。
-- 2) 锚点核对（N=14、bizdate=20261029 时应逐位一致）：
--      pt=20261029  video 3349.3000  text 1010.68  total 4359.98  text_n 52353
--      pt=20261028  video 3431.3000  text 1074.55  total 4505.85  text_n 53949
-- 3) 改 DST 算法后必跑（已验证对账，改动后重跑）：
--      对 2024~2035 每天断言 off_h 与本机 zoneinfo America/New_York 一致；
--      关键日：2026-11-01 = 25 小时、2026-03-08 = 23 小时。
-- 4) 幂等：动态分区 INSERT OVERWRITE 只覆盖本次产出的 N 个分区，
--    更早的历史分区原样保留（不是整表覆盖）。重跑同一天不产生重复行。
-- ============================================================================
