-- dwd_llm_raw_hi
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
-- dwd_llm_raw_hi 小时增量（DataWorks ODPS_SQL，每小时一次，调度 `00 15 00-23/1 * * ?`）
--
--   源  ：sitindw.ods_obs_observability_llm_raw_changelog_rt   分区 pt = 落库**美西**小时
--   目标：sitindw.dwd_llm_raw_hi                              分区 pt = call_ts 的**美东**小时
--   参数：${rebuild_hours} = 6（唯一参数）
--
--   做法：目标小时 H 的行 = 源 [H-4, H-1] 的当前态 ⇒ 整小时重算 + INSERT OVERWRITE，不读目标表。
--        偏移 4 = 最坏时差（常态美东比美西快 3h，3 月 DST 期 4h；整点跨界再 -1h）。
--   ⚠️ 窗口外（更晚到达）的历史更新修不到，需人工补数，见 `dwd_llm_raw_hi小时增量_详解.sql` §九。
--   🔴 本文件只含文本。DDL/DML 必须人工在 DataWorks/ODPS 执行。
--********************************************************************--

WITH win AS (
    SELECT
        call_ts
        ,trace_id
        ,span_id
        ,request
        ,response
        ,_operation_type_                   AS op
        ,ROW_NUMBER() OVER (
            PARTITION BY call_ts, trace_id, span_id
            ORDER BY _sequence_id_ DESC, _execute_time_ DESC
        )                                   AS rn
        ,TO_CHAR(call_ts, 'yyyyMMddHH', 'America/New_York') AS tgt_pt
    FROM sitindw.ods_obs_observability_llm_raw_changelog_rt
    WHERE pt >= TO_CHAR(                    -- 扫描下沿 = A - R
                    DATEADD(
                        TO_DATE(MAX_PT('sitindw.ods_obs_observability_llm_raw_changelog_rt'), 'yyyyMMddHH'),
                        -(${rebuild_hours}),
                        'hh'
                    ),
                    'yyyyMMddHH'
                )
      AND _operation_type_ IN ('I', 'U', 'D')                 -- 排除 DDL
      AND (_operation_type_ = 'D' OR _after_image_ = 'Y')     -- 只取变更后镜像；D 行要留着剔键
      AND call_ts IS NOT NULL
)
INSERT OVERWRITE TABLE dwd_llm_raw_hi PARTITION (pt)
SELECT
    call_ts
    ,trace_id
    ,span_id
    ,request
    ,response
    ,tgt_pt AS pt                           -- 动态分区列必须放最后
FROM win
WHERE rn = 1                                -- 窗口内最后一次变更
  AND op IN ('I', 'U')                      -- D = 已删除，不写
  AND tgt_pt >= TO_CHAR(                    -- 写入下沿 = A - R + 4
                       DATEADD(
                           TO_DATE(MAX_PT('sitindw.ods_obs_observability_llm_raw_changelog_rt'), 'yyyyMMddHH'),
                           -(${rebuild_hours}) + 4,
                           'hh'
                       ),
                       'yyyyMMddHH'
                   )
  AND tgt_pt <= TO_CHAR(                    -- 写入上沿 = A + 4
                       DATEADD(
                           TO_DATE(MAX_PT('sitindw.ods_obs_observability_llm_raw_changelog_rt'), 'yyyyMMddHH'),
                           4,
                           'hh'
                       ),
                       'yyyyMMddHH'
                   )
;
