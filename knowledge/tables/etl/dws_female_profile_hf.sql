-- dws_female_profile_hf
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
-- author: 王钊
-- create time: 2026-11-04 20:07:21
-- modified: 2026-11-06 v2
--   人·天口径（已确认）：
--     一个女用户 × 一个男方 ssid × 一天 × 一个 app 最多计 1；
--     先对 ssid × day × female × app 打 0/1 标记，跨 app 取 MAX，
--     再按 female 跨 ssid 求和。
--   同时保留 prior_base 全局标量与 MAPJOIN 修复。
--
-- 节点：dws_female_profile_hf（女端画像小时快照，一行 = 一个女端用户 × 一个美东小时）
--
-- 口径：每个小时分区都按「当前美东业务日 D」把窗口**整体重算**一遍，
--       不读任何天级基线、不做加减。
--   消息 / 社交：美东 7 日窗口 [D-6, D]（按 pt 圈，与 df 一致）
--   聊天类      ：美东 4 日窗口 [D-3, D]（按 sent_at 精确卡，pt 放宽兜晚入库）
--   人天 / 指数 ：美东 7 日窗口 [D-6, D]（逐日算 app 门限，再累加人·天）
--   静态属性    ：与窗口无关，取 dwell 用户池最新分区
--
-- D 的定义（全篇唯一基准日）：
--   D = 当前美东日
--   分区键 pt = 当前美东小时 yyyyMMddHH
--
-- ⚠️ 分区谓词必须写成**常量表达式**（只含 MAX_PT() 与 ${event_hour_us_west}）：
--   一旦引用 clock 的列，优化器做不了分区裁剪，会报
--   「Table is xxx is full scan with all partitions」。
--********************************************************************--

WITH clock AS (
    SELECT
        t.et_hour
        ,SUBSTR(t.et_hour, 1, 8) AS et_date
        ,CAST(DATEADD(TO_DATE(SUBSTR(t.et_hour, 1, 8), 'yyyyMMdd'), -9, 'dd') AS TIMESTAMP) AS task_lo
        ,CAST(DATEADD(TO_DATE(t.et_hour, 'yyyyMMddHH'), 1, 'hh') AS TIMESTAMP) AS task_hi
        ,CAST(DATEADD(TO_DATE(SUBSTR(t.et_hour, 1, 8), 'yyyyMMdd'), -6, 'dd') AS TIMESTAMP) AS social_lo
    FROM (
        SELECT
            TO_CHAR(
                FROM_UTC_TIMESTAMP(
                    TO_UTC_TIMESTAMP(
                        TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'
                    ),
                    'America/New_York'
                ),
                'yyyyMMddHH'
            ) AS et_hour
    ) t
)

-- ① 女端用户池 + 静态画像字段（与 df 完全同一张表、同一套过滤）
,female_profile AS (
    SELECT
        user_id
        ,longitude
        ,latitude
        ,video_ring_exposure_count
        ,video_ring_click_count
        ,video_ring_ctr
        ,video_connect_recieve_cnt
        ,video_connect_succ_cnt
        ,video_connect_call_duration
        ,avg_video_connect_call_duration
        ,last_visit_time
        ,last_visit_date
    FROM sitindw.dws_user_profile_df
    WHERE pt = MAX_PT('sitindw.dws_user_profile_df')
      AND gender = 'female'
      AND cai_user_type = 'user'
      AND deleted_at IS NULL
)

-- ①-b 先验值（card_prior / list_prior）
--   ★ 改动：原版按 user_id 关联 df（LEFT JOIN prior_base ON fp.user_id = pb.user_id）。
--     实测 df 侧这两个值**全局唯一**（COUNT(DISTINCT card_prior) = 1，值 0.3006601…），
--     所以按用户关联是多余的；而且一旦 df 缺分区 / 用户不在 df 里，关联不上 →
--     card_prior 为 NULL → swipe_index/greet_index/profile_welcome 整列 NULL。
--     改成单行标量子查询：0 行时仍得到 NULL（与原来语义一致），但不再依赖 user_id 命中。
--     用标量子查询而不是聚合，是为了保证「df 无分区 / 0 行」时仍返回 1 行
--     （`SELECT (子查询) AS x` 无 FROM 恒返回 1 行，此时值为 NULL —— 与原 LEFT JOIN 的
--      NULL 语义一致）。已实测：上游空表时返回 `rows_n=1, val=NULL`。
--     ⚠️ 下游必须用 `JOIN prior_base pb ON 1 = 1` 且把 `pb` 写进 MAPJOIN hint，
--        **不能写 CROSS JOIN**（ODPS-0130252 Cartesian product is not allowed）。
,prior_base AS (
    SELECT
        (SELECT MAX(d.card_prior) FROM sitindw.dws_female_feature_df d
          WHERE d.pt = MAX_PT('sitindw.dws_female_feature_df')) AS card_prior
        ,(SELECT MAX(d.list_prior) FROM sitindw.dws_female_feature_df d
          WHERE d.pt = MAX_PT('sitindw.dws_female_feature_df')) AS list_prior
)

-- ② 聊天序列底表：只取真人女 + 男真人，打 side 标记
,msg_base AS (
    SELECT
        chat_id
        ,from_user_id
        ,to_user_id
        ,message_id
        ,sent_at
        ,CASE
            WHEN sender_role = 'female_host' THEN 'F'
            WHEN sender_role = 'real_male'   THEN 'M'
            ELSE NULL
        END AS side
    FROM sitindw.dwd_sitin_message_hi
    WHERE pt >= TO_CHAR(DATEADD(TO_DATE(TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMdd'), 'yyyyMMdd'), -3, 'dd'), 'yyyyMMdd00')
      AND pt <= TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMddHH')
      AND TO_CHAR(sent_at, 'yyyyMMddHH', 'America/New_York') <= TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMddHH')
      AND TO_CHAR(sent_at, 'yyyyMMdd', 'America/New_York')
          >= TO_CHAR(DATEADD(TO_DATE(TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMdd'), 'yyyyMMdd'), -3, 'dd'), 'yyyyMMdd')
)

-- ③ 会话内切「发言段」
,numbered AS (
    SELECT
        chat_id
        ,from_user_id
        ,to_user_id
        ,MAX(run_seq) AS run_seq
    FROM (
        SELECT
            chat_id
            ,from_user_id
            ,to_user_id
            ,side
            ,SUM(CASE WHEN next_side IS NULL OR next_side = side THEN 0 ELSE 1 END)
                OVER (
                    PARTITION BY chat_id
                    ORDER BY sent_at, message_id
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                ) AS run_seq
        FROM (
            SELECT
                chat_id
                ,from_user_id
                ,to_user_id
                ,side
                ,message_id
                ,sent_at
                ,LEAD(side) OVER (PARTITION BY chat_id ORDER BY sent_at, message_id) AS next_side
            FROM msg_base
        ) t
        JOIN female_profile f
          ON t.from_user_id = f.user_id
    ) u
    GROUP BY chat_id, from_user_id, to_user_id
)

-- ④ 女端活跃特征 + 分位值
,female_active_feature AS (
    SELECT
        female_user_id
        ,chat_round_cnt
        ,chat_uv
        ,reply_uv
        ,reply_rate
        ,reply_10_rounds_uv
        ,reply_50_rounds_uv
        ,PERCENT_RANK() OVER (ORDER BY reply_rate DESC) AS reply_rate_percentile
    FROM (
        SELECT
            from_user_id AS female_user_id
            ,SUM(run_seq) AS chat_round_cnt
            ,COUNT(DISTINCT chat_id) AS chat_uv
            ,COUNT(DISTINCT IF(run_seq > 0, chat_id, NULL)) AS reply_uv
            ,COUNT(DISTINCT IF(run_seq > 0, chat_id, NULL)) / COUNT(DISTINCT chat_id) AS reply_rate
            ,COUNT(DISTINCT IF(run_seq >= 10, chat_id, NULL)) AS reply_10_rounds_uv
            ,COUNT(DISTINCT IF(run_seq >= 50, chat_id, NULL)) AS reply_50_rounds_uv
        FROM numbered
        GROUP BY from_user_id
    ) detail
)

-- ⑤ 任务集合：黄/红 pending + probe；活动表与归档表互斥，只能 UNION ALL
--    task_hi 已在 clock 中改为“目标小时结束后一小时”，避免吃入下一小时任务
,task_scope AS (
    SELECT /*+ MAPJOIN(c) */
        BIGINT(msgcenter_message_id) AS male_msg_id
        ,task_type
        ,status
        ,CAST(NULL AS STRING) AS completion_reason
    FROM sitindw.ods_prod_pg_dora_archat_anomaly_task_rt
    JOIN clock c
      ON 1 = 1
    WHERE msgcenter_message_id IS NOT NULL
      AND created_at >= c.task_lo
      AND created_at <  c.task_hi
      AND (
            (task_type = 'pending' AND status IN ('YELLOW', 'RED'))
         OR task_type = 'probe'
      )

    UNION ALL

    SELECT /*+ MAPJOIN(c) */
        BIGINT(msgcenter_message_id)
        ,task_type
        ,status
        ,completion_reason
    FROM sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt
    JOIN clock c
      ON 1 = 1
    WHERE msgcenter_message_id IS NOT NULL
      AND task_created_at >= c.task_lo
      AND task_created_at <  c.task_hi
      AND (
            (task_type = 'pending' AND status IN ('YELLOW', 'RED'))
         OR task_type = 'probe'
      )
)

-- ⑤-b 任务标记聚合到消息级
,task_flag AS (
    SELECT
        male_msg_id
        ,MAX(CASE WHEN task_type = 'probe' THEN 1 ELSE 0 END) AS probe_task
        ,MAX(CASE WHEN task_type = 'probe' AND completion_reason = 'TIMEOUT'
                  THEN 1 ELSE 0 END) AS probe_timeout
    FROM task_scope
    GROUP BY male_msg_id
)

-- ⑥ 消息：一次扫描同时取「男方入站消息」和「她的任务回复」
,msg_scan AS (
    SELECT
        message_id
        ,chat_id
        ,from_user_id
        ,to_user_id
        ,sender_role
        ,sent_at
        ,source_tag
        ,GET_JSON_OBJECT(biz_ext, '$.fromMessageId') AS reply_to_msg_id
    FROM sitindw.dwd_sitin_message_hi
    WHERE pt >= TO_CHAR(DATEADD(TO_DATE(TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMdd'), 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd00')
      AND pt <= TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMddHH')
      AND TO_CHAR(sent_at, 'yyyyMMddHH', 'America/New_York') <= TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMddHH')
      AND recalled = FALSE
      AND (
            (
                sender_role = 'real_male'
                AND COALESCE(sub_type, '') NOT IN ('Status', 'av_call', 'IncreaseChatRound')
            )
         OR (
                sender_role IN ('female_host', 'dh')
                AND source_tag = 'report-reply'
                AND GET_JSON_OBJECT(biz_ext, '$.fromMessageId') IS NOT NULL
            )
        )
)

-- ⑦ 口径内男方消息：按 message_id 去重
,male_recv AS (
    SELECT
        m.message_id  AS male_msg_id
        ,m.to_user_id AS female_uid
        ,MAX(m.sent_at) AS sent_at
        ,MAX(f.probe_task)    AS probe_task
        ,MAX(f.probe_timeout) AS probe_timeout
    FROM msg_scan m
    JOIN task_flag f
      ON f.male_msg_id = m.message_id
    WHERE m.sender_role = 'real_male'
    GROUP BY m.message_id, m.to_user_id
)

-- ⑧ 她的回复：按 biz_ext.fromMessageId 反查触发消息
,reply AS (
    SELECT
        reply_to_msg_id AS male_msg_id
        ,MIN(sent_at) AS first_reply_at
    FROM msg_scan
    WHERE sender_role IN ('female_host', 'dh')
      AND source_tag = 'report-reply'
      AND reply_to_msg_id IS NOT NULL
    GROUP BY reply_to_msg_id
)

-- ⑨ 社交授权任务
,social_task AS (
    SELECT
        user_id AS female_uid
        ,COUNT(DISTINCT task_id) AS social_msg_cnt
    FROM (
        SELECT /*+ MAPJOIN(c) */
            id AS task_id
            ,user_id
        FROM sitindw.ods_prod_pg_dora_archat_anomaly_task_rt
        JOIN clock c
          ON 1 = 1
        WHERE task_type = 'social_auth'
          AND user_id IS NOT NULL
          AND created_at >= c.social_lo
          AND created_at <  c.task_hi

        UNION ALL

        SELECT /*+ MAPJOIN(c) */
            task_id
            ,user_id
        FROM sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt
        JOIN clock c
          ON 1 = 1
        WHERE task_type = 'social_auth'
          AND user_id IS NOT NULL
          AND task_created_at >= c.social_lo
          AND task_created_at <  c.task_hi
    ) u
    GROUP BY user_id
)

-- ⑩ 收发统计
,msg_stat AS (
    SELECT
        r.female_uid
        ,COUNT(DISTINCT r.male_msg_id) AS msg_recv_cnt
        ,COUNT(DISTINCT IF(
            p.first_reply_at IS NOT NULL AND r.probe_timeout = 0, r.male_msg_id, NULL
        )) AS msg_replied_cnt
        ,COUNT(DISTINCT IF(
            p.first_reply_at >= r.sent_at AND r.probe_timeout = 0, r.male_msg_id, NULL
        )) AS msg_replied_valid_cnt
        ,SUM(IF(
            p.first_reply_at >= r.sent_at AND r.probe_timeout = 0
            ,DATEDIFF(p.first_reply_at, r.sent_at, 'ss'), 0
        )) AS reply_interval_sum
    FROM male_recv r
    LEFT JOIN reply p
      ON p.male_msg_id = CAST(r.male_msg_id AS STRING)
    GROUP BY r.female_uid
)

-- ⑪ 用户键
,feature_key AS (
    SELECT female_uid FROM msg_stat
    UNION
    SELECT female_uid FROM social_task
)

-- ⑫ 收到 / 已回复 / 平均间隔
,female_reply_msg_feature AS (
    SELECT
        k.female_uid
        ,COALESCE(ms.msg_recv_cnt, 0) + COALESCE(st.social_msg_cnt, 0) AS recieve_msg_cnt
        ,COALESCE(ms.msg_replied_cnt, 0) AS replied_msg_cnt
        ,COALESCE(ms.msg_replied_valid_cnt, 0) AS reply_interval_valid_cnt
        ,IF(COALESCE(ms.msg_replied_valid_cnt, 0) > 0
            ,CAST(ms.reply_interval_sum AS DOUBLE) / ms.msg_replied_valid_cnt
            ,NULL) AS avg_reply_interval_sec
    FROM feature_key k
    LEFT JOIN msg_stat    ms ON ms.female_uid = k.female_uid
    LEFT JOIN social_task st ON st.female_uid = k.female_uid
)

-- ⑬ 人·天底表：7 日窗口内的曝光/点击事件
--   ⚠️ day 取自 e.pt 前 8 位：已核对 dwd_byteplus_event_hi 的分区定义
--      =「美东事件小时 yyyyMMddHH（DST 自适应）」，所以这里**不需要**再做时区转换。
,pw_evt AS (
    SELECT
        e.ssid
        ,SUBSTR(e.pt, 1, 8) AS day
        ,GET_JSON_OBJECT(e.params, '$.target_id') AS female_id
        ,GET_JSON_OBJECT(e.params, '$.source') AS source
        ,e.app_name
        ,e.event
    FROM sitindw.dwd_byteplus_event_hi e
    WHERE e.pt >= TO_CHAR(DATEADD(TO_DATE(TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMdd'), 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd00')
      AND e.pt <= TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMddHH')
      AND e.ssid IS NOT NULL
      AND e.ssid <> ''
      AND e.event NOT RLIKE 'edit_profile_show$|guide_profile_show$'
      AND (
            e.event RLIKE 'matchpage_card_show$'
         OR e.event RLIKE 'matchtab_target_show_card$'
         OR e.event RLIKE 'matchtab_target_show_list$'
         OR e.event RLIKE 'matchpage_like_card$'
         OR e.event RLIKE 'matchpage_like_clicked$'
         OR e.event RLIKE 'matchpage_like_list$'
         OR e.event RLIKE 'like_clicked_list$'
         OR e.event RLIKE 'send_wave_to_user$'
         OR e.event RLIKE 'profile_show$'
         OR e.event RLIKE 'matchpage_click_profile$'
      )
)

-- ⑬-b 一个 (ssid × 天 × 女用户 × app) 折叠成 4 个标记位
,pw_flag AS (
    SELECT
        ssid
        ,day
        ,female_id
        ,app_name
        ,MAX(CASE
            WHEN event RLIKE 'matchpage_card_show$'
              OR event RLIKE 'matchtab_target_show_card$'
            THEN 1 ELSE 0 END) AS card_show
        ,MAX(CASE
            WHEN event RLIKE 'matchpage_like_clicked$'
              OR (event RLIKE 'matchpage_like_card$' AND app_name <> 'rangers_1952_waffle_android')
              OR (event RLIKE 'profile_show$' AND source = 'match_card')
              OR event RLIKE 'matchpage_click_profile$'
            THEN 1 ELSE 0 END) AS card_click
        ,MAX(CASE
            WHEN event RLIKE 'matchtab_target_show_list$'
            THEN 1 ELSE 0 END) AS list_show
        ,MAX(CASE
            WHEN event RLIKE 'matchpage_like_list$'
              OR event RLIKE 'like_clicked_list$'
              OR event RLIKE 'send_wave_to_user$'
              OR (event RLIKE 'profile_show$' AND source = 'match_list')
              OR (app_name = 'rangers_1952_blok' AND event RLIKE 'profile_show$')
              OR (app_name = 'rangers_1952_waffle_android' AND event RLIKE 'matchpage_like_card$')
            THEN 1 ELSE 0 END) AS list_click
    FROM pw_evt
    WHERE female_id IS NOT NULL
      AND female_id <> ''
    GROUP BY ssid, day, female_id, app_name
)

-- ⑬-c app 侧门限的分母：**按天**算（与 pd_hf 的逐日语义一致）
,pw_app_side AS (
    SELECT
        day
        ,app_name
        ,SUM(card_show)  AS card_show_n
        ,SUM(card_click) AS card_click_n
        ,SUM(list_show)  AS list_show_n
        ,SUM(list_click) AS list_click_n
    FROM pw_flag
    GROUP BY day, app_name
)

-- ⑬-d 门限：曝光 >= 1、点击 >= 1、且 曝光 >= 点击/5（防刷量）
,pw_used AS (
    SELECT /*+ MAPJOIN(s) */
        f.ssid
        ,f.day
        ,f.female_id
        ,CASE
            WHEN s.card_show_n >= 1 AND s.card_click_n >= 1 AND s.card_show_n * 5 >= s.card_click_n
            THEN f.card_show ELSE 0
        END AS card_show
        ,CASE
            WHEN s.card_show_n >= 1 AND s.card_click_n >= 1 AND s.card_show_n * 5 >= s.card_click_n
            THEN f.card_click ELSE 0
        END AS card_click
        ,CASE
            WHEN s.list_show_n >= 1 AND s.list_click_n >= 1 AND s.list_show_n * 5 >= s.list_click_n
            THEN f.list_show ELSE 0
        END AS list_show
        ,CASE
            WHEN s.list_show_n >= 1 AND s.list_click_n >= 1 AND s.list_show_n * 5 >= s.list_click_n
            THEN f.list_click ELSE 0
        END AS list_click
    FROM pw_flag f
    JOIN pw_app_side s
      ON f.day = s.day
     AND f.app_name = s.app_name
)

-- ⑬-e 按已确认的“人·天”粒度汇总：
--   一个女用户 × 一个男方 ssid × 一天 × 一个 app 最多 1；
--   先跨 app 取 MAX，再按 female 跨 ssid 求和。
,pw_person AS (
    SELECT
        female_id
        ,SUM(card_show)  AS card_show_pd
        ,SUM(card_click) AS card_click_pd
        ,SUM(list_show)  AS list_show_pd
        ,SUM(list_click) AS list_click_pd
    FROM (
        SELECT
            ssid
            ,female_id
            ,day
            ,MAX(card_show)  AS card_show
            ,MAX(card_click) AS card_click
            ,MAX(list_show)  AS list_show
            ,MAX(list_click) AS list_click
        FROM pw_used
        GROUP BY ssid, female_id, day
    ) person_ssid_day
    GROUP BY female_id
)

-- ═══════════════════════════ 输出 ═══════════════════════════
INSERT OVERWRITE TABLE dws_female_profile_hf PARTITION (pt)
SELECT /*+ MAPJOIN(c, pb) */
    fp.user_id
    ,fp.longitude
    ,fp.latitude
    ,fp.video_ring_exposure_count
    ,fp.video_ring_click_count
    ,fp.video_ring_ctr
    ,fp.video_connect_recieve_cnt
    ,fp.video_connect_succ_cnt
    ,fp.video_connect_call_duration
    ,fp.avg_video_connect_call_duration
    ,fp.last_visit_time
    ,fp.last_visit_date
    ,af.chat_round_cnt
    ,af.chat_uv
    ,af.reply_uv
    ,af.reply_rate
    ,af.reply_10_rounds_uv
    ,af.reply_50_rounds_uv
    ,af.reply_rate_percentile
    ,rf.recieve_msg_cnt
    ,rf.replied_msg_cnt
    ,rf.avg_reply_interval_sec
    ,COALESCE(pw.card_show_pd, 0)  AS card_show_pd
    ,COALESCE(pw.card_click_pd, 0) AS card_click_pd
    ,COALESCE(pw.list_show_pd, 0)  AS list_show_pd
    ,COALESCE(pw.list_click_pd, 0) AS list_click_pd
    ,pb.card_prior
    ,pb.list_prior
    ,(COALESCE(pw.card_click_pd, 0) + 50 * pb.card_prior)
        / (COALESCE(pw.card_show_pd, 0) + 50) AS swipe_index
    ,(COALESCE(pw.list_click_pd, 0) + 50 * pb.list_prior)
        / (COALESCE(pw.list_show_pd, 0) + 50) AS greet_index
    ,0.5 * (COALESCE(pw.card_click_pd, 0) + 50 * pb.card_prior)
        / (COALESCE(pw.card_show_pd, 0) + 50)
     + 0.5 * (COALESCE(pw.list_click_pd, 0) + 50 * pb.list_prior)
        / (COALESCE(pw.list_show_pd, 0) + 50) AS profile_welcome
    ,rf.reply_interval_valid_cnt
    ,c.et_hour AS pt
FROM female_profile fp
JOIN clock c
  ON 1 = 1
LEFT JOIN female_active_feature    af ON fp.user_id = af.female_user_id
LEFT JOIN female_reply_msg_feature rf ON fp.user_id = rf.female_uid
LEFT JOIN pw_person                pw ON CAST(fp.user_id AS STRING) = pw.female_id
JOIN prior_base pb ON 1 = 1                 -- ★ 改全局标量（单行，0 行也有 1 行）
-- ⚠️ 必须写成 `JOIN ... ON 1 = 1` + 上面 hint 里的 `pb`，
--    不能写 `CROSS JOIN`：MaxCompute 报
--    ODPS-0130252:[503,1] Cartesian product is not allowed without mapjoin（2026-11-06 实测）。
;
