-- dwd_sitin_event_hi天级回溯
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--********************************************************************--
-- dwd_sitin_event_hi 天级回溯（DataWorks ODPS_SQL 节点正文）
--
-- 参照：dwd_byteplus_event_hi天级回溯（2026-10-23 当轮从线上取，273 行 / 17,783 字符）
-- 上游：sitindw.ods_sitin_event_rt（pt = 北京时间入库小时 yyyyMMddHH）
-- 输出：dwd_sitin_event_hi（pt = 美东事件小时 yyyyMMddHH）
--
-- 与「小时增量」节点 dwd_sitin_event_hi 的关系：
--   两者**同一份列映射**、同一个 `INSERT OVERWRITE` 目标，只是扫描窗口不同：
--     小时增量：start_pt = $[yyyymmddhh24-6/24]      （每轮 6 个入库小时）
--     本节点  ：start_pt = $[yyyymmddhh24-216/24]    （每天一轮 216 个入库小时 ≈ 9 天）
--   ⚠️ 本节点窗口必须是小时增量窗口的**超集** —— 否则会用一个更小的窗口
--      去覆盖同一批历史分区，**静默抹掉明细**（不报错）。9 天 ≫ 6 小时，满足。
--
-- 🔴 写入目标必须写**裸表名**（2026-10-22 用户指正）：
--     `INSERT OVERWRITE TABLE dwd_sitin_event_hi`
--   · 开发环境试运行 → 解析到 `sitindw_dev.dwd_sitin_event_hi`
--   · 生产调度       → 解析到 `sitindw.dwd_sitin_event_hi`
--   写成 `sitindw.dwd_sitin_event_hi` 会让**开发环境直接覆盖生产**。
--   而上游 `sitindw.ods_sitin_event_rt` **保留全限定**（dev 里没有这张表）。
--
-- 🔴 本文件只含 DML 文本。按 AGENTS.md「数仓 DDL/DML 一律禁止」，
--    agent 不执行，必须由调度或有权人执行。
--
-- ------------------------------------------------------------------
-- 调度参数（与参照节点同款，只有一个）
--   start_pt = $[yyyymmddhh24-216/24]
--   含义：扫描「北京入库小时」往前 216 小时（9 天）的窗口
--   调度：日 / 00:25 / 时区 America/Los_Angeles
--   ⚠️ 由于调度时区是美西，`$[...]` 得到的是**美西墙上时间**的字符串，
--      与「北京入库小时」的字符串相比会**再早约 15 小时** —— 方向是「多扫」，
--      是安全的那一侧（超集），不需要修正。别为了"对齐"把它调小。
-- ------------------------------------------------------------------
--
-- 🔴 分区安全规则（决定这个任务能不能反复跑）
--
--   事件时间 ≤ 入库时间恒成立（SITIN 侧实测：min 13ms / avg 2.5s / max 5.2s，
--   2026-10-22 对 4 个入库分区 198,685 行实测）⇒ 只要扫描起点 start_pt 不晚于
--   某个事件小时，该事件小时的所有行**必然**都在扫描窗口内（因为它们的入库小时 ≥ 事件小时）。
--   所以末尾 `event_hour_bj >= '${start_pt}'` 这句是**完备性保险，必须留**：
--   去掉它，本轮只捞到的少量迟到行会去覆盖历史分区 → 静默大面积丢数。
--
--   ⚠️ 同一美东小时内，北京小时偏移是**常量**（EDT 恒 +12 / EST 恒 +13），
--      所以这句保险对分区是「整进整出」，不会写出半个分区。
--      唯一例外是**冬夏令时切换那一小时**（2026-11-01 01:00 出现两次，
--      分别对应 +12 / +13）：切换日前后人工核对行数。
--
--   🔴 本节点**必须单作业**，不能按源分区切段跑（2026-10-22 实测）：
--      源按北京入库小时切、目标按美东事件小时切，差 12~13 小时，
--      同一个美东小时横跨两个北京小时 → 任何段边界都落在某个目标分区中间，
--      后一段的 INSERT OVERWRITE 会把该分区覆盖成残片（34,220 → 41 行，不报错）。
--      216 个美东小时分区远低于动态分区硬限（单进程 ≤512），本来就无需切段。
--
-- 其他三条（与小时增量节点一致，缺一条就出错）
--   1. 布尔字段必须 `= 'true'`，不能 CAST(... AS BOOLEAN)（'false' 会变 true）
--   2. TO_CHAR 用 Oracle 语义：`mi` = 分钟、`mm` = 月份
--   3. 动态分区列 `pt` 必须放在 SELECT 的最后
--
-- ⚠️ 与参照/小时增量**刻意保持一致**的一点：**不做 ROW_NUMBER 去重**。
--    实测窗口内 `(_partition_, _offset_)` 去重值 = 行数（198,685 行零重复），
--    会重放的场景是跨扫描窗口（任务重置位点 / Failover），窗口内去重拦不住，
--    加它只多一次 shuffle + 排序。
--********************************************************************--

INSERT OVERWRITE TABLE dwd_sitin_event_hi PARTITION (pt)
SELECT
     kafka_partition
    ,kafka_offset
    ,ingest_ms
    ,trace_id

    ,track_id
    ,event
    ,event_type
    ,distinct_id

    ,event_time
    ,event_time_ms
    ,ingest_lag_ms
    ,event_hour_bj

    ,lib_name
    ,lib_method
    ,lib_version
    ,lib_detail
    ,is_login_id

    ,properties
    ,headers
    ,raw_value

    ,event_hour_ny AS pt      -- 动态分区列必须放最后
FROM (
    SELECT
         _partition_                                                            AS kafka_partition
        ,_offset_                                                               AS kafka_offset
        ,_timestamp_                                                            AS ingest_ms
        ,GET_JSON_OBJECT(_headers_, '$[0].traceparent')                         AS trace_id

        ,CAST(GET_JSON_OBJECT(_value_, '$._track_id') AS BIGINT)                 AS track_id
        ,GET_JSON_OBJECT(_value_, '$.event')                                    AS event
        ,GET_JSON_OBJECT(_value_, '$.type')                                     AS event_type
        ,GET_JSON_OBJECT(_value_, '$.distinct_id')                              AS distinct_id

        ,CAST(TO_CHAR(FROM_UTC_TIMESTAMP(
              CAST(GET_JSON_OBJECT(_value_, '$.time') AS BIGINT), 'UTC'
          ), 'yyyy-MM-dd HH:mi:ss', 'America/New_York') AS TIMESTAMP)          AS event_time
        ,CAST(GET_JSON_OBJECT(_value_, '$.time') AS BIGINT)                     AS event_time_ms
        ,_timestamp_ - CAST(GET_JSON_OBJECT(_value_, '$.time') AS BIGINT)       AS ingest_lag_ms
        ,TO_CHAR(FROM_UTC_TIMESTAMP(
              CAST(GET_JSON_OBJECT(_value_, '$.time') AS BIGINT), 'UTC'
          ), 'yyyyMMddHH', 'Asia/Shanghai')                                     AS event_hour_bj

        ,GET_JSON_OBJECT(_value_, '$.lib.$lib')                                 AS lib_name
        ,GET_JSON_OBJECT(_value_, '$.lib.$lib_method')                          AS lib_method
        ,GET_JSON_OBJECT(_value_, '$.lib.$lib_version')                         AS lib_version
        ,GET_JSON_OBJECT(_value_, '$.lib.$lib_detail')                          AS lib_detail
        ,GET_JSON_OBJECT(_value_, '$.properties.$is_login_id') = 'true'         AS is_login_id

        ,GET_JSON_OBJECT(_value_, '$.properties')                               AS properties
        ,_headers_                                                              AS headers
        ,_value_                                                                AS raw_value

        ,TO_CHAR(FROM_UTC_TIMESTAMP(
              CAST(GET_JSON_OBJECT(_value_, '$.time') AS BIGINT), 'UTC'
          ), 'yyyyMMddHH', 'America/New_York')                                  AS event_hour_ny
    FROM sitindw.ods_sitin_event_rt
    WHERE pt >= '${start_pt}'          -- 扫描窗口：北京入库小时（天级回溯 = 216 小时）
) t
-- NULL 守卫：取不到事件时间的行会让动态分区写出 NULL，导致整轮报错
WHERE event_hour_ny IS NOT NULL
  AND event_time_ms IS NOT NULL
  AND event_hour_bj >= '${start_pt}'   -- 🔴 完备性保险：只覆盖「数据已齐」的事件小时
;
