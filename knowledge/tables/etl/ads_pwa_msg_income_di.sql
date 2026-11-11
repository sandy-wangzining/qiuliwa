-- ads_pwa_msg_income_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- ============================================================================
-- PWA 女端「消息金日粒度数据」—— DataWorks 日调度节点（纯 ODPS SQL）
--
-- 口径来源：飞书表「PWA女端 消息金日粒度数据（每日更新）」的『口径说明』子表
-- 入参：    ${bizdate}   —— DataWorks 内置调度参数，格式 yyyyMMdd（无横线）
-- 出表：    ads_pwa_msg_income_di  分区 pt = ${bizdate}（= 美东自然日）
--
-- ============================================================================
-- 🔴 第零条必须看：源表必须带 `sitindw.` 项目前缀（否则报 Table not found）
-- ============================================================================
-- 现象（2026-10-30 用户实测）：
--   FAILED: ODPS-0130131:[87,10] Table not found - table
--   sitindw_dev.ods_prod_pg_dora_archat_pwa_balance_msg_flow_rt cannot be resolved
--
-- 原因：DataWorks 的**开发环境默认项目是 `sitindw_dev`**，而 ODS 源表在
--       **`sitindw`** 生产项目里。不带前缀时解析成 `sitindw_dev.<表>` → 找不到。
--
-- 约定（从 132 个生产节点快照里核对出来的写法，别自创）：
--   • **源表**（读）：一律带 `sitindw.` 前缀 —— 见 jx / pr / v 三处
--   • **目标表**（写）：**不带**前缀 —— 这样 dev 跑写 dev、生产跑写生产，
--     同一份代码两边都能跑。给目标表硬写 `sitindw.` 会让开发环境直接把数据
--     写进生产表（这是事故，不是方便）。
--
-- ⚠️ 跨项目读 `sitindw.` 需要该项目已作为数据源挂到当前工作空间、且账号有读权限。
--    若加了前缀仍报错，先确认这两条，别去改表名。
-- ============================================================================
-- 🔴 第一条必须看：节点定时时间必须 >= 北京时间 14:00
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
-- ⚠️ **这条错了不会报错，只会每天静默少 10~12 小时的数据。**
--    与现表 update_msgpay_sheet.mjs 的节奏一致（那边 MIN_HOUR = 14，同样是这个原因）。
--    ⇒ 本节点**不要**用 DataWorks 默认的凌晨定时。
--
-- ============================================================================
-- 🔴 第二条必须看：${bizdate} 未被替换时不会报错，会静默产出空分区
-- ============================================================================
-- p0 里有一道长度+格式校验（`LENGTH=8 AND RLIKE '^[0-9]{8}$'`）：参数没替换时
-- 字面量 '${bizdate}' 长度是 11 → 被过滤 → 整条链路 0 行 → **INSERT 成功、分区为空、零报错**。
--
-- ⚠️ 为什么用长度校验而不是 CAST：实测 `CAST('${bizdate}' AS BIGINT)` 在 ODPS 里
--    **不报错、静默返回 0**（宽松转换）。若用它做校验，会写进「1 行、14 个指标全 0」
--    的假数据 —— 那比空分区危险得多，因为「有行」看起来像跑成功了。
-- ⇒ 排查方式：跑完 `SELECT COUNT(*) ... WHERE pt='...'`，**0 行 = 参数没替换上**，
--    不是「那天真的没收入」。
-- ============================================================================
-- ============================================================================
-- 已验证（2026-10-30，对齐飞书表 08-28~10-29 共 63 天 × 14 金额/条数列 = 882 格）：
--   逐位一致 851 格（96.49%）；**视频 B 列、探针 F/G/M/N 列 100% 逐位一致**
--   其余 31 格全落在 9 月的 6 天，灯色条数差 1~6 条 / 金额差 <=0.24 USD
--   ⇒ 那 31 格是「历史快照不可复现」，不是口径问题：飞书表是**当天写入时的快照**，
--     ODPS 是**现在的全量**，之后源库补录的少量记录会让 ODPS 多算。
--     实证：09-14 差 6 条、H 差 0.24 USD，而 6 x $0.04 = $0.24 精确吻合；
--     且 10 月各天全部逐位一致（补录随时间衰减，越久越多）。
--
-- ============================================================================
-- 🔴 第三条必须看：三个数据源的日界**不一致**（实测反推，不是设计）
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
--    要改成符合口径说明（三源统一美东日）：把 p 的 utc_lo_ts/utc_hi_ts 换成
--    b 里的 et_lo_ts/et_hi_ts、v 同理即可 —— 但历史行会对不上。
--
-- ============================================================================
-- 其他三个「不知道就会算错」的坑（都踩过，别改回去）
-- ============================================================================
-- 1. 【禁止用 FROM_UNIXTIME / UNIX_TIMESTAMP / DATEDIFF(...,'ss') 做时区换算】
--    本项目的会话时区在两次查询之间变过（一次 America/New_York、一次 +8），
--    同一时间戳能差 12 小时；DATEDIFF 对 TIMESTAMP 还会因 DST 差 1 小时
--    （1970-01-01 是 EST、2026-10-28 是 EDT）。
--    只有 DATEDIFF(DATE, DATE, 'dd') 是可靠的纯算术（实测 20755 天），
--    所以日界一律由它推。改之前先跑 `SELECT DATEDIFF(...)` 对一遍。
-- 2. 【2026-09-28 之前的流水 payload 是双层编码】外面裹了一层引号，
--    GET_JSON_OBJECT(payload,'$.msg_type') 返回 NULL（08-28 有 83,764 条全落 NULL）。
--    必须套两层，见下面的 jx.mt / jx.cents。
-- 3. 【DST 切换日不是 24 小时】11-01 是 25 小时、3-14 是 23 小时。起止边界必须
--    各用「当天 00:00」和「次日 00:00」那一刻的偏移（off_h / off_h_next 分开算），
--    写成 lo + 86400000 会在切换日静默误算一小时（不报错）。
-- ============================================================================


WITH
-- ── 参数：全部由 ${bizdate} 推出来，不要再手工传 day ──────────────────────
-- ⚠️ ${bizdate} 在全文件**只出现两处**（这里 + 最后 INSERT 的 PARTITION），
--    其余一律引用 pt_val。分散写多份是「漏改一处 → 静默算错」的典型来源。
p0 AS (
    SELECT '${bizdate}' AS pt_val
),
params AS (
    SELECT pt_val,
           -- TO_DATE 只算一次：纯日历转换，不受会话时区影响
           CAST(TO_DATE(pt_val, 'yyyymmdd') AS DATE) AS d0
    FROM p0
    -- 🔒 入参校验：长度必须 8 且全数字。
    --    DataWorks 正常替换后是 '20261029' ✅ 过
    --    未被替换（手工跑忘了传参）时是 '${bizdate}'，长度 11 ❌ 被过滤掉
    --    → 后续全部 CTE 无行 → **产出 0 行（空分区）**，不会伪造出一行全 0 的假数据。
    --    ⚠️ 别改成 CAST(pt_val AS BIGINT)：ODPS 对非法字符串**不报错、静默返回 0**，
    --    那样会写出「看起来成功、指标全 0」的一行，比空分区更难发现（已实测）。
    WHERE LENGTH(pt_val) = 8
      AND pt_val RLIKE '^[0-9]{8}$'
),
p AS (
    SELECT
        pt_val,
        -- 美东自然日，'yyyy-mm-dd'：只用于 DST 判断与拼时间戳
        TO_CHAR(d0, 'yyyy-mm-dd')                   AS day,
        -- 次日：DST 与 UTC 边界都要用到，必须**单独算**，不能用 day+24h
        TO_CHAR(DATEADD(d0, 1, 'dd'), 'yyyy-mm-dd') AS next_day,
        -- 距 1970-01-01 的天数：DATEDIFF 对 DATE 是纯日历算术，不受会话时区影响
        DATEDIFF(d0, DATE '1970-01-01', 'dd')       AS epoch_day
    FROM params
),
pd AS (
    SELECT
        pt_val, day, next_day, epoch_day,
        -- 该美东日 00:00 这一刻是 EDT(4) 还是 EST(5)。
        -- ⚠️ 区间用 (开始日, 结束日]：开始日当天 00:00 还是 EST（02:00 才切），
        --    结束日当天 00:00 还是 EDT。写成 [开始日, 结束日) 会让 11-01 少 1 小时。
        CASE
            WHEN day > '2024-03-10' AND day <= '2024-11-03' THEN 4
            WHEN day > '2025-03-09' AND day <= '2025-11-02' THEN 4
            WHEN day > '2026-03-08' AND day <= '2026-11-01' THEN 4
            WHEN day > '2027-03-14' AND day <= '2027-11-07' THEN 4
            WHEN day > '2028-03-12' AND day <= '2028-11-05' THEN 4
            WHEN day > '2029-03-11' AND day <= '2029-11-04' THEN 4
            WHEN day > '2030-03-10' AND day <= '2030-11-03' THEN 4
            ELSE 5                          -- ⚠️ 2031 年起需补边界，否则一律按 EST 算
        END AS off_h,
        -- 次日 00:00 的偏移，**必须单独判断**（DST 切换日两侧不同）
        CASE
            WHEN next_day > '2024-03-10' AND next_day <= '2024-11-03' THEN 4
            WHEN next_day > '2025-03-09' AND next_day <= '2025-11-02' THEN 4
            WHEN next_day > '2026-03-08' AND next_day <= '2026-11-01' THEN 4
            WHEN next_day > '2027-03-14' AND next_day <= '2027-11-07' THEN 4
            WHEN next_day > '2028-03-12' AND next_day <= '2028-11-05' THEN 4
            WHEN next_day > '2029-03-11' AND next_day <= '2029-11-04' THEN 4
            WHEN next_day > '2030-03-10' AND next_day <= '2030-11-03' THEN 4
            ELSE 5
        END AS off_h_next
    FROM p
),
b AS (
    -- 派生边界：flow 用 epoch 毫秒，probe/video 用 naive-UTC 字符串
    SELECT
        pt_val, day,
        -- 美东日 [00:00, 次日 00:00)，单位毫秒
        (epoch_day * 86400 + off_h * 3600) * 1000                        AS lo_ms,
        ((epoch_day + 1) * 86400 + off_h_next * 3600) * 1000             AS hi_ms,
        -- 美东日边界，naive UTC 时间戳（备用，见头部说明）
        CAST(CONCAT(day, ' ',
             CASE off_h WHEN 4 THEN '04' ELSE '05' END, ':00:00') AS TIMESTAMP)       AS et_lo_ts,
        CAST(CONCAT(next_day, ' ',
             CASE off_h_next WHEN 4 THEN '04' ELSE '05' END, ':00:00') AS TIMESTAMP)  AS et_hi_ts,
        -- UTC 日边界：探针与视频实际用的就是这个
        CAST(CONCAT(day, ' 00:00:00')      AS TIMESTAMP)                 AS utc_lo_ts,
        CAST(CONCAT(next_day, ' 00:00:00') AS TIMESTAMP)                 AS utc_hi_ts
    FROM pd
),

-- ── ① 灯色流水（⚠️ 美东日）────────────────────────────────────────────────
jx AS (
    SELECT /*+ mapjoin(b) */
        LOWER(COALESCE(
            GET_JSON_OBJECT(f.payload, '$.msg_type'),
            GET_JSON_OBJECT(GET_JSON_OBJECT(f.payload, '$'), '$.msg_type')
        )) AS mt,
        CAST(COALESCE(
            GET_JSON_OBJECT(f.payload, '$.amount_cents'),
            GET_JSON_OBJECT(GET_JSON_OBJECT(f.payload, '$'), '$.amount_cents')
        ) AS BIGINT) AS cents
    FROM sitindw.ods_prod_pg_dora_archat_pwa_balance_msg_flow_rt f
    CROSS JOIN b
    WHERE f.source = 'pwa4'
      AND f.status = 'FINISH'
      AND f.timestamp >= b.lo_ms
      AND f.timestamp <  b.hi_ms
),
f AS (
    SELECT mt, COUNT(*) AS n, COALESCE(SUM(cents), 0) AS cents
    FROM jx
    WHERE mt IN ('green', 'yellow', 'red')
    GROUP BY mt
),

-- ── ② 探针任务（⚠️ UTC 日，复刻原脚本行为）────────────────────────────────
pr AS (
    SELECT /*+ mapjoin(b) */
        LOWER(COALESCE(a.status, 'null')) AS light,
        a.probe_type                      AS pt,
        COUNT(*)                          AS n,
        COALESCE(SUM(CAST(GET_JSON_OBJECT(a.rewards, '$[0].cents') AS BIGINT)), 0) AS cents
    FROM sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt a
    CROSS JOIN b
    WHERE a.task_type = 'probe'
      AND a.probe_type IN ('voice', 'selfie')
      AND a.completion_reason = 'COMPLETED'
      AND a.completed_at >= b.utc_lo_ts
      AND a.completed_at <  b.utc_hi_ts
    GROUP BY LOWER(COALESCE(a.status, 'null')), a.probe_type
),

-- ── ③ 视频收入（⚠️ UTC 日，不是美东日！见头部说明）──────────────────────
v AS (
    SELECT /*+ mapjoin(b) */ COALESCE(SUM(CAST(h.balance_change AS DOUBLE)), 0) AS usd
    FROM sitindw.ods_prod_pg_dora_archat_pwa_user_balance_change_history_rt h
    CROSS JOIN b
    WHERE h.change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_VIDEO_CALL'
      AND CAST(h.balance_change AS DOUBLE) > 0
      AND h.created_at >= b.utc_lo_ts
      AND h.created_at <  b.utc_hi_ts
),

-- ── ④ 压成一行 ────────────────────────────────────────────────────────────
s AS (
    SELECT
        COALESCE(MAX(CASE WHEN mt = 'green'  THEN n     END), 0) AS gn,
        COALESCE(MAX(CASE WHEN mt = 'green'  THEN cents END), 0) AS gc,
        COALESCE(MAX(CASE WHEN mt = 'yellow' THEN n     END), 0) AS yn,
        COALESCE(MAX(CASE WHEN mt = 'yellow' THEN cents END), 0) AS yc,
        COALESCE(MAX(CASE WHEN mt = 'red'    THEN n     END), 0) AS rn,
        COALESCE(MAX(CASE WHEN mt = 'red'    THEN cents END), 0) AS rc
    FROM f
),
sp AS (
    SELECT
        COALESCE(SUM(CASE WHEN light = 'green'  THEN n     ELSE 0 END), 0) AS gn,
        COALESCE(SUM(CASE WHEN light = 'green'  THEN cents ELSE 0 END), 0) AS gc,
        COALESCE(SUM(CASE WHEN light = 'yellow' THEN n     ELSE 0 END), 0) AS yn,
        COALESCE(SUM(CASE WHEN light = 'yellow' THEN cents ELSE 0 END), 0) AS yc,
        COALESCE(SUM(CASE WHEN light = 'red'    THEN n     ELSE 0 END), 0) AS rn,
        COALESCE(SUM(CASE WHEN light = 'red'    THEN cents ELSE 0 END), 0) AS rc,
        COALESCE(SUM(CASE WHEN pt = 'voice'  THEN n     ELSE 0 END), 0) AS vn,
        COALESCE(SUM(CASE WHEN pt = 'voice'  THEN cents ELSE 0 END), 0) AS vc,
        COALESCE(SUM(CASE WHEN pt = 'selfie' THEN n     ELSE 0 END), 0) AS sn,
        COALESCE(SUM(CASE WHEN pt = 'selfie' THEN cents ELSE 0 END), 0) AS sc
    FROM pr
),
-- 五类金额（流水单位 1e-4 USD，÷10000 得美元）
x AS (
    SELECT /*+ mapjoin(sp) */
        ROUND((s.gc   - sp.gc)   / 10000.0, 4) AS green_usd,
        ROUND((s.yc   - sp.yc)   / 10000.0, 4) AS yellow_usd,
        ROUND((s.rc   - sp.rc)   / 10000.0, 4) AS red_usd,
        ROUND( sp.vc             / 10000.0, 4) AS voice_usd,
        ROUND( sp.sc             / 10000.0, 4) AS selfie_usd,
        s.gn - sp.gn AS green_n,
        s.yn - sp.yn AS yellow_n,
        s.rn - sp.rn AS red_n,
        sp.vn        AS voice_n,
        sp.sn        AS selfie_n
    FROM s CROSS JOIN sp
)

INSERT OVERWRITE TABLE ads_pwa_msg_income_di PARTITION (pt = '${bizdate}')
SELECT /*+ mapjoin(v, s, x) */
    ROUND(v.usd, 2)                                                          AS video_usd,
    x.green_usd                                                              AS green_usd,
    x.yellow_usd                                                             AS yellow_usd,
    x.red_usd                                                                AS red_usd,
    x.voice_usd                                                              AS voice_usd,
    x.selfie_usd                                                             AS selfie_usd,
    -- text_usd = C+D+E+F+G。**必须五项相加，不能简化成「三色流水总额」** ——
    -- 两者只在「探针 reward 恰好等于流水里打包的金额」时相等；
    -- 实测 2026-09-14 差 0.24 USD（探针 reward 与流水打包金额有出入）。
    ROUND(x.green_usd + x.yellow_usd + x.red_usd
          + x.voice_usd + x.selfie_usd, 2)                                   AS text_usd,
    ROUND(ROUND(v.usd, 2)
          + ROUND(x.green_usd + x.yellow_usd + x.red_usd
                  + x.voice_usd + x.selfie_usd, 2), 2)                       AS total_usd,
    x.green_n                                                                AS green_n,
    x.yellow_n                                                               AS yellow_n,
    x.red_n                                                                  AS red_n,
    x.voice_n                                                                AS voice_n,
    x.selfie_n                                                               AS selfie_n,
    x.green_n + x.yellow_n + x.red_n + x.voice_n + x.selfie_n                AS text_n
FROM b CROSS JOIN v CROSS JOIN s CROSS JOIN x;


-- ============================================================================
-- 建表 DDL（只需执行一次；agent 不代为执行 DDL/DML）
-- ============================================================================
-- CREATE TABLE IF NOT EXISTS ads_pwa_msg_income_di (
--     video_usd   DECIMAL(20,2)  COMMENT '视频收入（USD）',
--     green_usd   DECIMAL(20,4)  COMMENT '绿灯收入（USD，已扣探针）',
--     yellow_usd  DECIMAL(20,4)  COMMENT '黄灯收入（USD，已扣探针）',
--     red_usd     DECIMAL(20,4)  COMMENT '红灯收入（USD，已扣探针）',
--     voice_usd   DECIMAL(20,4)  COMMENT '语音探针收入（USD）',
--     selfie_usd  DECIMAL(20,4)  COMMENT '图片探针收入（USD）',
--     text_usd    DECIMAL(20,2)  COMMENT '文字收入合计 = 三色(扣探针) + 两类探针',
--     total_usd   DECIMAL(20,2)  COMMENT '总收入 = 视频 + 文字合计',
--     green_n     BIGINT         COMMENT '绿灯条数（已扣探针）',
--     yellow_n    BIGINT         COMMENT '黄灯条数（已扣探针）',
--     red_n       BIGINT         COMMENT '红灯条数（已扣探针）',
--     voice_n     BIGINT         COMMENT '语音探针条数',
--     selfie_n    BIGINT         COMMENT '图片探针条数',
--     text_n      BIGINT         COMMENT '文字条数合计'
-- )
-- COMMENT 'PWA女端消息金日粒度数据（口径与飞书表「PWA女端 消息金粒度数据」逐位对齐）'
-- PARTITIONED BY (pt STRING COMMENT '美东自然日 yyyyMMdd')
-- LIFECYCLE 365;
--
-- ⚠️ 若换表名/列名，必须同步改上面的 INSERT 与 SELECT 别名，两边逐列一一对应。


-- ============================================================================
-- 验证方法（**不落表**，只在本地核对某一天）
-- ============================================================================
-- 1) 删掉这一行：  INSERT OVERWRITE TABLE ads_pwa_msg_income_di PARTITION (pt = '${bizdate}')
-- 2) 把 **p0 里那一处** ${bizdate} 换成真实日期，如 '20261029'（只有这一处，改一个就够）
-- 3) 跑，应返回 1 行。核对基准（${bizdate} = '20261029'，即美东 2026-10-29，
--    与飞书表当天行逐位一致）：
--
--    video_usd   3349.3000 | green_usd   590.5630 | yellow_usd  178.3660
--    red_usd       56.4500 | voice_usd   168.5000 | selfie_usd   16.8000
--    text_usd      1010.68 | total_usd    4359.98
--    green_n 45133 | yellow_n 4663 | red_n 704 | voice_n 1685 | selfie_n 168 | text_n 52353
--
--    另一组基准（'20261028'，同样已逐位验证过）：total 4505.85 / text 1074.55 /
--    video 3431.30 / green_n 46531 / text_n 53949
--
-- 4) 回补历史：直接用 DataWorks「补数据」按天循环，${bizdate} 会逐个替换；
--    本 SQL 一次只算一天，且 INSERT OVERWRITE 幂等（重跑覆盖同一天，不产生重复行）。
-- ============================================================================
