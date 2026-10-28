-- dwd_sitin_message_hi
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。


WITH
-- ① 源窗口：changelog 最新的 ${lookback} 个 pt 分区（美西小时）
--    谓词是「`pt >= 常量`」（常量 = MAX_PT 往前平移）⇒ 命中分区裁剪，
--    不会触发「full scan with all partitions」，也不会扫到更老的历史分区。
win AS (
    SELECT
        message_id
        ,chat_id
        ,channel
        ,dedup_key
        ,out_idem_key
        ,from_user_id
        ,to_user_id
        ,dh_user_id
        ,sender_role
        ,gender
        ,source_app
        ,content_type
        ,msg_type
        ,sub_type
        ,content
        ,transcript
        ,transcript_status
        ,reply_to_message_id
        ,reason_type
        ,source_tag
        ,biz_ext
        ,client_ip
        ,source_platform
        ,recalled
        ,recalled_at
        ,delivery_status
        ,delivered_at
        ,sent_at
        ,created_at
        ,_operation_type_                        AS op
        ,pt                                      AS src_pt
        ,TO_CHAR(created_at, 'yyyyMMddHH', 'America/New_York') AS tgt_pt
        ,ROW_NUMBER() OVER (
            PARTITION BY message_id, chat_id
            ORDER BY _sequence_id_ DESC, _execute_time_ DESC
        )                                        AS rn
    FROM sitindw.ods_aichat_message_center_message_changelog_rt
    -- 窗口下沿：MAX_PT 往前数 ${lookback} 个小时（含 MAX_PT 本身）。
    -- 窗口上沿**刻意不写** —— `pt <= MAX_PT(同表)` 对每一行恒真（表里不可能有比自己的
    -- 最大值还大的分区），实测 `COUNT(1) WHERE pt > MAX_PT(...)` = 0，是个空条件。
    -- 保留它只会让人以为"这里防了什么"。窗口的含义就是"最近 N 个分区"，下沿即完整定义。
    WHERE pt >= TO_CHAR(DATEADD(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'),-2,'hh'),'yyyyMMddHH')
      AND _operation_type_ IN ('I', 'U', 'D')     -- 🔴 显式排除 DDL 事件（ALTER/TRUNCATE/RENAME）
      -- 🔴 只取「变更后（after）」镜像行 —— 防上游某天开始落 before 行后，
      --    去重在「共用序列号」的两行之间随机选（见「零·⑤」）。
      --    ⚠️ 不能简写成 `_after_image_ = 'Y'`：D（删除）行**必须保留**（要用它剔除键），
      --       而 D 行可能不带 after 镜像（本部署全生命周期未见 D 行，其取值无法实测）⇒ 用 OR 放行。
      AND (_operation_type_ = 'D' OR _after_image_ = 'Y')
      AND created_at IS NOT NULL                  -- 分区列不能为 NULL；且目标 pt 由它换算
)
-- ② 每个 (message_id, chat_id) 的**当前态** = 窗口内最后一次变更
,delta AS (
    SELECT
        message_id
        ,chat_id
        ,channel
        ,dedup_key
        ,out_idem_key
        ,from_user_id
        ,to_user_id
        ,dh_user_id
        ,sender_role
        ,gender
        ,source_app
        ,content_type
        ,msg_type
        ,sub_type
        ,content
        ,transcript
        ,transcript_status
        ,reply_to_message_id
        ,reason_type
        ,source_tag
        ,biz_ext
        ,client_ip
        ,source_platform
        ,recalled
        ,recalled_at
        ,delivery_status
        ,delivered_at
        ,sent_at
        ,created_at
        ,op
        ,tgt_pt
    FROM win
    WHERE rn = 1
    AND tgt_pt >= TO_CHAR(DATEADD(TO_DATE('${event_hour_us_east}', 'yyyyMMddHH'),-7,'hh'),'yyyyMMddHH')
)

INSERT OVERWRITE TABLE dwd_sitin_message_hi PARTITION (pt)
--  ↓↓↓ SELECT 的列序 = 目标表列序，**逐列一致**（INSERT OVERWRITE 不带列清单）
SELECT
    message_id
    ,chat_id
    ,channel
    ,dedup_key
    ,out_idem_key
    ,from_user_id
    ,to_user_id
    ,dh_user_id
    ,sender_role
    ,gender
    ,source_app
    ,content_type
    ,msg_type
    ,sub_type
    ,content
    ,transcript
    ,transcript_status
    ,reply_to_message_id
    ,reason_type
    ,source_tag
    ,biz_ext
    ,client_ip
    ,source_platform
    ,recalled
    ,recalled_at
    ,delivery_status
    ,delivered_at
    ,sent_at
    ,created_at
    ,CASE
        WHEN content_type NOT IN (1, 2, 3) THEN NULL
        WHEN LOWER(COALESCE(source_tag, '')) IN ('green-auto-send', 'report-reply') THEN 'normal_reply'
        WHEN LOWER(COALESCE(source_tag, '')) = 'male-dh-reply' THEN 'male_dh_reply'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.from'), '')) = 'timed_followup_minute' THEN 'timed_followup_minute'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.from'), '')) = 'timed_followup_hour' THEN 'timed_followup_hour'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.from'), '')) = 'timed_followup_day' THEN 'timed_followup_day'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.from'), '')) IN ('chase_v1', 'chase_v2', 'chase_followup') THEN 'chase_followup'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.from'), '')) = 'normal_reply' THEN 'normal_reply'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.from'), '')) IN ('male_dh_reply', 'male_dh_recall') THEN 'male_dh_reply'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.source'), '')) = 'pity_random_v2' THEN 'pity_random_v2'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.source'), '')) = 'pity_random' THEN 'pity_random'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.from'), '')) = 'nearby_surround' THEN 'pity_random_v2'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.from'), '')) IN ('breakthrough', 'pity_random') THEN 'pity_random'
        WHEN LOWER(COALESCE(GET_JSON_OBJECT(biz_ext, '$.from'), '')) IN ('matchgreetingsrpc', 'nearbysayhi') THEN 'greeting'
        WHEN source_platform <> 'RESTAPI' OR source_platform IS NULL THEN 'manual_human'
        ELSE 'unknown'
    END AS strategy
    ,pt
FROM
(
    -- ②-a 受影响分区里、**本次窗口内没有变更**的行：原样保留（一行都不许少）
    SELECT
        t.message_id
        ,t.chat_id
        ,t.channel
        ,t.dedup_key
        ,t.out_idem_key
        ,t.from_user_id
        ,t.to_user_id
        ,t.dh_user_id
        ,t.sender_role
        ,t.gender
        ,t.source_app
        ,t.content_type
        ,t.msg_type
        ,t.sub_type
        ,t.content
        ,t.transcript
        ,t.transcript_status
        ,t.reply_to_message_id
        ,t.reason_type
        ,t.source_tag
        ,t.biz_ext
        ,t.client_ip
        ,t.source_platform
        ,t.recalled
        ,t.recalled_at
        ,t.delivery_status
        ,t.delivered_at
        ,t.sent_at
        ,t.created_at
        ,t.pt
    FROM sitindw.dwd_sitin_message_hi t
    -- 目标侧受影响分区范围（美东小时）= §二「目标侧窗口口径」：源末 - lookback - max_lag + 3。
    -- 用 MAX_PT（**元数据函数、计划期求值**）+ 常量平移 ⇒ 是「常量区间」谓词，可靠触发分区裁剪
    -- （不会全表扫 1970 个分区）。
    -- 🔴 下面两个边界与 ②-b 的护栏**逐字一致**，只许在这里定义一次：下沿若比读范围更松，
    --    ②-a 没读进来的旧分区会被 ②-b 的 delta 单独覆盖成「只剩一行」（静默毁数）。
    WHERE t.pt >= TO_CHAR(DATEADD(TO_DATE('${event_hour_us_east}', 'yyyyMMddHH'),-7,'hh'),'yyyyMMddHH')
      AND NOT EXISTS (
            SELECT 1
            FROM delta d
            WHERE d.message_id = t.message_id
              AND d.chat_id    = t.chat_id
      )

    UNION ALL

    -- ②-b 本次窗口内变更后的**当前态**（`D` = 已删除，不写）
    SELECT
        d.message_id
        ,d.chat_id
        ,d.channel
        ,d.dedup_key
        ,d.out_idem_key
        ,d.from_user_id
        ,d.to_user_id
        ,d.dh_user_id
        ,d.sender_role
        ,d.gender
        ,d.source_app
        ,d.content_type
        ,d.msg_type
        ,d.sub_type
        ,d.content
        ,d.transcript
        ,d.transcript_status
        ,d.reply_to_message_id
        ,d.reason_type
        ,d.source_tag
        ,d.biz_ext
        ,d.client_ip
        ,d.source_platform
        ,d.recalled
        ,d.recalled_at
        ,d.delivery_status
        ,d.delivered_at
        ,d.sent_at
        ,d.created_at
        ,d.tgt_pt AS pt
    FROM delta d
    WHERE d.op IN ('I', 'U')                    -- D（删除）不写；DDL 已在窗口内排除
) u
;
