-- dwd_llm_calls_hi
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
-- dwd_llm_calls_hi 小时增量（DataWorks ODPS_SQL，每小时一次，调度 `00 01 00-23/1 * * ?`）
--
--   源  ：sitindw.ods_obs_observability_llm_calls_changelog_rt   分区 pt = 落库**美西**小时
--   目标：sitindw.dwd_llm_calls_hi                              分区 pt = call_ts 的**美东**小时
--   参数：${rebuild_hours} = 6（唯一参数）
--
--   做法：目标小时 H 的行 = 源 [H-4, H-1] 的当前态 ⇒ 整小时重算 + INSERT OVERWRITE，不读目标表。
--        偏移 4 = 最坏时差（常态美东比美西快 3h，3 月 DST 期 4h；整点跨界再 -1h）。
--        实测（pt='2026102020' 共 85,988 行）：tgt - src = +3 有 85,934 行、+2 有 54 行
--        —— 边界小时确实会“落到前一档”，所以窗口必须按 −1 放宽。
--   ⚠️ 窗口外（更晚到达）的历史更新修不到，需人工补数。窗口余量：目标小时 t 会被重算到
--      源推进到 A = t + rebuild_hours - 4 = t + 2 为止（正常时 A 先到 t-3，即还有 5 小时余量）。
--
--   与参考表 dwd_llm_raw_hi 的关系：同一套窗口数学、同一个 ${rebuild_hours}=6，
--   只把「去重键」从 (call_ts, trace_id, span_id) 换成 llm_calls 的主键
--   (call_ts, trace_id, attempt, phase)，业务列换成 llm_calls 的 31 列。
--   🔴 两张表逐小时行数应相等（同一次调用各一行）—— 对不齐就是有 bug。
--
--   🔴 本文件只含文本。DML 必须由有权限的人在 DataWorks / ODPS 侧人工执行。
--********************************************************************--

WITH win AS (
    SELECT
        call_ts
        ,trace_id
        ,attempt
        ,phase
        ,ingested_at
        ,event_version
        ,service
        ,env
        ,chat_id
        ,user_id
        ,persona
        ,provider
        ,model
        ,model_family
        ,is_retry
        ,retry_reason
        ,routing_reason
        ,latency_ms
        ,actual_latency_ms
        ,ok
        ,cancelled
        ,http_status
        ,error_class
        ,error_msg
        ,prompt_tokens
        ,output_tokens
        ,extra
        ,span_id
        ,parent_span_id
        ,intent
        ,cost_usd
        ,_operation_type_                   AS op
        ,ROW_NUMBER() OVER (
            PARTITION BY call_ts, trace_id, attempt, phase
            ORDER BY _sequence_id_ DESC, _execute_time_ DESC
        )                                   AS rn
        ,TO_CHAR(call_ts, 'yyyyMMddHH', 'America/New_York') AS tgt_pt
    FROM sitindw.ods_obs_observability_llm_calls_changelog_rt
    WHERE pt >= TO_CHAR(                    -- 扫描下沿 = A - R
                    DATEADD(
                        TO_DATE(MAX_PT('sitindw.ods_obs_observability_llm_calls_changelog_rt'), 'yyyyMMddHH'),
                        -(${rebuild_hours}),
                        'hh'
                    ),
                    'yyyyMMddHH'
                )
      AND _operation_type_ IN ('I', 'U', 'D')                 -- 排除 DDL
      AND (_operation_type_ = 'D' OR _after_image_ = 'Y')     -- 只取变更后镜像；D 行要留着剔键
      AND call_ts IS NOT NULL
)
INSERT OVERWRITE TABLE dwd_llm_calls_hi PARTITION (pt)
SELECT
     call_ts
    ,trace_id
    ,attempt
    ,phase
    ,ingested_at
    ,event_version
    ,service
    ,env
    ,chat_id
    ,user_id
    ,persona
    ,provider
    ,model
    ,model_family
    ,is_retry
    ,retry_reason
    ,routing_reason
    ,latency_ms
    ,actual_latency_ms
    ,ok
    ,cancelled
    ,http_status
    ,error_class
    ,error_msg
    ,prompt_tokens
    ,output_tokens
    ,extra
    ,span_id
    ,parent_span_id
    ,intent
    ,cost_usd
    ,tgt_pt AS pt                           -- 动态分区列必须放最后
FROM win
WHERE rn = 1                                -- 窗口内最后一次变更
  AND op IN ('I', 'U')                      -- D = 已删除，不写
  AND tgt_pt >= TO_CHAR(                    -- 写入下沿 = A - R + 4
                       DATEADD(
                           TO_DATE(MAX_PT('sitindw.ods_obs_observability_llm_calls_changelog_rt'), 'yyyyMMddHH'),
                           -(${rebuild_hours}) + 4,
                           'hh'
                       ),
                       'yyyyMMddHH'
                   )
  AND tgt_pt <= TO_CHAR(                    -- 写入上沿 = A + 4
                       DATEADD(
                           TO_DATE(MAX_PT('sitindw.ods_obs_observability_llm_calls_changelog_rt'), 'yyyyMMddHH'),
                           4,
                           'hh'
                       ),
                       'yyyyMMddHH'
                   )
;
