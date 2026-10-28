-- dwd_sitin_event_hi
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--********************************************************************--
-- dwd_sitin_event_hi 小时增量（DataWorks ODPS_SQL 节点正文）
-- 上游：sitindw.ods_sitin_event_rt（pt = 北京时间入库小时 yyyyMMddHH）
-- 输出：dwd_sitin_event_hi（pt = 美东事件小时 yyyyMMddHH）
--
-- 🔴 写入目标必须写**裸表名**，不许带项目前缀（2026-10-22 用户指正）：
--     `INSERT OVERWRITE TABLE dwd_sitin_event_hi`
--   · Data Studio **开发环境试运行** → 自动解析到 `sitindw_dev.dwd_sitin_event_hi`
--   · **发布后生产调度** → 解析到 `sitindw.dwd_sitin_event_hi`
--   写成 `sitindw.dwd_sitin_event_hi` 会让**开发环境直接覆盖生产数据**，
--   开发调试验证就失去了隔离。（参照表 dwd_byteplus_event_hi 线上同样是裸表名）
--   ⚠️ 因此**两张表都要建**：sitindw 与 sitindw_dev 各一份，否则试运行报
--      ODPS-0130131: Table not found。DDL 见 dwd_sitin_event_hi_建表DDL.sql
--   ⚠️ 上游 `sitindw.ods_sitin_event_rt` **保留全限定**：那是跨项目只读拷数，
--      与写目标不同；dev 里同样没有这张 ODS 表，裸写会找不到。
--
-- 🔴 本文件只含 DML 文本。按 AGENTS.md「数仓 DDL/DML 一律禁止」，
--    agent 不得执行，必须由有权限的人人工在 Data Studio 跑 / 发布后由调度执行。
--
-- ------------------------------------------------------------------
-- 调度参数（与参照表 dwd_byteplus_event_hi 同款，只有这一个）
--   start_pt = $[yyyymmddhh24-6/24]
--   含义：扫描「北京入库小时」往前 6 小时的窗口
-- ------------------------------------------------------------------
--
-- 🔴 窗口与安全性（这是本 SQL 最要紧的部分，别改着玩）
--
--   实测（2026102206~09 四个入库分区，198,685 行）：
--     入库延迟 = _timestamp_ - $.time，min 13ms / avg 2.5s / max 5.2s
--     → 事件几乎与入库同时发生，跨小时边界的只有「整点前几秒」的少数行
--     → 北京入库小时 ≈ 美东事件小时 + 12（夏令时 EDT）/ +13（冬令时 EST）
--   实测各入库小时的主流美东小时：2026102206→2026102118（49,444 行），
--     另有 9 行落到 2026102117（整点边界）—— **边界确实会跨前一档**。
--
--   ⭐ 完备性判据（决定能不能用 INSERT OVERWRITE 反复覆盖）：
--      「事件时间 ≤ 入库时间」恒成立 ⇒ 只要扫描起点 start_pt 不晚于某个
--      事件小时，该事件小时的所有行**必然都在扫描窗口内**（因为它们的入库小时 ≥ 事件小时）。
--      所以末尾那句 `event_hour_bj >= '${start_pt}'` 是**保险**，必须留：
--      去掉它，本轮只捞到的少量迟到行会去覆盖历史分区 → 静默大面积丢数。
--
--   ⚠️ 同一美东小时内，北京小时偏移是**常量**（EDT 期间恒为 +12），
--      所以该保险对分区是「整进整出」的，不会写出半个分区。
--      唯一例外是**冬夏令时切换那一小时**（2026-11-01 01:00 出现两次，
--      两次分别对应 +12 / +13）：若 start_pt 恰好卡在 +13 那档，
--      该小时可能只写入其中一部分。切换日前后请人工核对行数。
--
--   ⚠️ 窗口不能缩小：每轮都是「扫描范围 ⊇ 上一轮」才能保证不会抹掉已写好的明细。
--      要加大覆盖就调大 -6/24（例如 -12/24），不要调小。
-- ------------------------------------------------------------------
--
-- 其他三条（与参照表一致，缺一条就出错）
--   1. 布尔字段必须 `= 'true'`，不能 CAST(... AS BOOLEAN)（'false' 会变 true）
--   2. TO_CHAR 用 Oracle 语义：`mi` = 分钟、`mm` = 月份
--      （参照表 2026-10-21 21:50 已把 mm→mi 修好，本文件从一开始就写 mi）
--   3. 动态分区列 `pt` 必须放在 SELECT 的最后
--
-- ⚠️ 与参照表**刻意保持一致**的两点（别自己加戏）：
--   · **不做 ROW_NUMBER 去重**。参照表线上没有（实测 272 行、ROW_NUMBER 计数 0）。
--     理由：实测窗口内 `(_partition_, _offset_)` 去重值 = 行数（198,685 行零重复）；
--     而真正会重放的场景是**跨扫描窗口**（任务重置位点 / Failover），
--     窗口内的 ROW_NUMBER 拦不住，只会白搭一次按 _partition_ 的 shuffle + 排序。
--   · **NULL 守卫放在最外层**（event_hour_ny / event_time_ms 非空），与参照表同款。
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
    WHERE pt >= '${start_pt}'          -- 扫描窗口：北京入库小时
) t
-- NULL 守卫（与参照表一致）：取不到事件时间的行会让动态分区写出 NULL，
-- 导致**整小时任务报错**；这里显式剔除，比靠 `>=` 的隐式 NULL 过滤更清楚
WHERE event_hour_ny IS NOT NULL
  AND event_time_ms IS NOT NULL
  AND event_hour_bj >= '${start_pt}'   -- 🔴 完备性保险：只覆盖「数据已齐」的事件小时
;
