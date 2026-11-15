-- dws_female_profile_hf_5min
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
-- 2026-11-06 final grain fix
--   已确认口径：一个女用户 × 一个男方 ssid × 一天 × 一个 app 最多计 1。
--   本节点先构造 ssid × day × female × app 的 0/1 标记，再做 app 门限；
--   p_old / p_new 都必须先跨 app 取 MAX，再按 female 跨 ssid 求和。
--   同时把 changelog 分区回溯从“美东小时直接减”改为“先转美西再留 6h 余量”。
--********************************************************************--
-- dws_female_profile_hf_5min —— 每 5 分钟更新的女端画像结果表
--
-- 底 = dws_female_profile_hf 最新小时分区
-- 增量 = 该分区之后新到的：消息 / 社交 / 埋点人·天
--
-- modified: 2026-11-06
--   ★A 修时区：day 的取值原先多转了一次（FROM_UNIXTIME → TO_UTC_TIMESTAMP → FROM_UTC_TIMESTAMP），
--      实测把美东时间又减 5 小时 → 纽约 00~04 点的事件被记到前一天、在按天去重时被吞掉。
--      实测证据：5min@2026110600 的 card_show_pd 合计与 hf@2026110523 完全相等（821,090），
--      即该分区增量恰好为 0，而 hf 同期已跨日重置到 704,399 → 该分区偏高 16.5%。
--   ★B 修 p_old 分区：原先 p_old 取 MAX_PT(hf) 对应的 pd_hf 分区，而 base 取水位对齐的 pd_pt，
--      两者可能不是同一个分区；且分区不存在时减法静默变 0（会从"少算"翻转成"放大"）。
--      现在 p_old 与 base 强制取同一个 pd_pt。
--   ★C 补事件分支：card_click / list_click 与 hf 的 pw_flag 完全对齐
--      （补 profile_show 按 source 分流、waffle_android / blok 的历史特例）。
--   ★D 删内联 DDL：原文注释写"本 SQL 不含 DDL"却带着 CREATE TABLE，且少了 src_hf_pt 一列。
--   ★E 删掉无效断言：原版有 `chk AS (SELECT IF(COUNT(*) = 0, 1 / 0, 1) AS ok)`，
--      但**实测 MaxCompute 里 1/0 返回 NULL、不报错**（`SELECT 1/0` → null），
--      而它被 `JOIN chk ON 1 = 1` 接上，NULL 拦不住任何一行 ⇒ 该断言从上线起就是空的。
--      同理 ASSERT_TRUE 不存在（ODPS-0130071: function or view 'assert_true' cannot be resolved）、
--      非法 CAST 返回 0 而非报错 ⇒ **纯 SQL 无法条件性失败**。
--      所以校验不放在 SQL 里，改为 out-of-band 验收：
--      `dw_work/dws_female_profile_5min_VERIFY.sql`（人工/巡检跑）。
--      ⚠️ 不要为了"有断言"改回 1/0 —— 那是恒真断言，比没有更糟。
--********************************************************************--

WITH clock AS (
    SELECT
        MAX_PT('sitindw.dws_female_profile_hf') AS base_pt
        ,TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH') AS et_hour
        ,TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMdd') AS today
)

,clock2 AS (
    SELECT et_hour, today, base_pt FROM clock
)

,hf_base AS (
    SELECT
        h.user_id ,h.longitude ,h.latitude
        ,h.video_ring_exposure_count ,h.video_ring_click_count ,h.video_ring_ctr
        ,h.video_connect_recieve_cnt ,h.video_connect_succ_cnt ,h.video_connect_call_duration
        ,h.avg_video_connect_call_duration ,h.last_visit_time ,h.last_visit_date
        ,h.chat_round_cnt ,h.chat_uv ,h.reply_uv ,h.reply_rate
        ,h.reply_10_rounds_uv ,h.reply_50_rounds_uv ,h.reply_rate_percentile
        ,h.recieve_msg_cnt ,h.replied_msg_cnt ,h.avg_reply_interval_sec ,h.reply_interval_valid_cnt
        ,h.card_show_pd ,h.card_click_pd ,h.list_show_pd ,h.list_click_pd
        ,h.card_prior ,h.list_prior ,h.swipe_index ,h.greet_index ,h.profile_welcome
    FROM sitindw.dws_female_profile_hf h
    WHERE h.pt = MAX_PT('sitindw.dws_female_profile_hf')
)

-- ═══════ 消息 / 社交增量（可加，5 分钟级）═══════
,incr_task_scope AS (
    SELECT BIGINT(msgcenter_message_id) AS male_msg_id, task_type
        ,CAST(NULL AS STRING) AS completion_reason
    FROM sitindw.ods_prod_pg_dora_archat_anomaly_task_rt
    WHERE msgcenter_message_id IS NOT NULL
      AND TO_CHAR(created_at, 'yyyyMMddHH', 'America/New_York')
          >= TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH')
      AND ((task_type = 'pending' AND status IN ('YELLOW', 'RED')) OR task_type = 'probe')
    UNION ALL
    SELECT BIGINT(msgcenter_message_id), task_type, completion_reason
    FROM sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt
    WHERE msgcenter_message_id IS NOT NULL
      AND TO_CHAR(task_created_at, 'yyyyMMddHH', 'America/New_York')
          >= TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH')
      AND ((task_type = 'pending' AND status IN ('YELLOW', 'RED')) OR task_type = 'probe')
)

,incr_task_flag AS (
    SELECT male_msg_id
        ,MAX(CASE WHEN task_type = 'probe' AND completion_reason = 'TIMEOUT' THEN 1 ELSE 0 END) AS probe_timeout
    FROM incr_task_scope GROUP BY male_msg_id
)

,incr_msg_raw AS (
    SELECT message_id ,chat_id ,to_user_id ,sender_role ,sent_at ,source_tag ,sub_type ,recalled
        ,COALESCE(reply_to_message_id, GET_JSON_OBJECT(biz_ext, '$.fromMessageId')) AS reply_to_message_id
        ,_operation_type_
        ,ROW_NUMBER() OVER (PARTITION BY message_id, chat_id
                            ORDER BY _sequence_id_ DESC, _execute_time_ DESC) AS rn
    FROM sitindw.ods_aichat_message_center_message_changelog_rt
    WHERE pt >= TO_CHAR(DATEADD(TO_DATE(TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 'America/New_York'), 'America/Los_Angeles'), 'yyyyMMddHH'), 'yyyyMMddHH'), -6, 'hh'), 'yyyyMMddHH')
      AND _operation_type_ IN ('I', 'U', 'D')
      AND (_operation_type_ = 'D' OR _after_image_ = 'Y')
      AND created_at IS NOT NULL
      AND TO_CHAR(created_at, 'yyyyMMddHHmi', 'America/New_York')
          > CONCAT(TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH'), '00')
)

,incr_msg_scan AS (
    SELECT r.message_id ,r.to_user_id ,r.sender_role ,r.sent_at ,r.source_tag
        ,r.reply_to_message_id AS reply_to_msg_id
    FROM incr_msg_raw r
    WHERE r.rn = 1
      AND r._operation_type_ <> 'D'
      AND COALESCE(r.recalled, FALSE) = FALSE
      AND (
            (r.sender_role = 'real_male'
             AND COALESCE(r.sub_type, '') NOT IN ('Status', 'av_call', 'IncreaseChatRound'))
         OR (r.sender_role IN ('female_host', 'dh') AND r.source_tag = 'report-reply'
             AND r.reply_to_message_id IS NOT NULL)
      )
)

,incr_reply AS (
    SELECT reply_to_msg_id AS male_msg_id, MIN(sent_at) AS first_reply_at
    FROM incr_msg_scan
    WHERE sender_role IN ('female_host', 'dh') AND source_tag = 'report-reply' AND reply_to_msg_id IS NOT NULL
    GROUP BY reply_to_msg_id
)

,incr_male_recv AS (
    SELECT m.message_id AS male_msg_id, m.to_user_id AS female_uid
        ,MAX(m.sent_at) AS sent_at, MAX(f.probe_timeout) AS probe_timeout
    FROM incr_msg_scan m
    JOIN incr_task_flag f ON f.male_msg_id = m.message_id
    WHERE m.sender_role = 'real_male'
    GROUP BY m.message_id, m.to_user_id
)

,incr_msg_stat AS (
    SELECT r.female_uid
        ,COUNT(DISTINCT r.male_msg_id) AS recv_add
        ,COUNT(DISTINCT IF(p.first_reply_at IS NOT NULL AND r.probe_timeout = 0, r.male_msg_id, NULL)) AS replied_add
        ,COUNT(DISTINCT IF(p.first_reply_at >= r.sent_at AND r.probe_timeout = 0, r.male_msg_id, NULL)) AS replied_valid_add
        ,SUM(IF(p.first_reply_at >= r.sent_at AND r.probe_timeout = 0
                ,DATEDIFF(p.first_reply_at, r.sent_at, 'ss'), 0)) AS interval_sum_add
    FROM incr_male_recv r
    LEFT JOIN incr_reply p ON p.male_msg_id = CAST(r.male_msg_id AS STRING)
    GROUP BY r.female_uid
)

,incr_social AS (
    SELECT user_id AS female_uid, COUNT(DISTINCT task_id) AS social_add
    FROM (
        SELECT id AS task_id, user_id
        FROM sitindw.ods_prod_pg_dora_archat_anomaly_task_rt
        WHERE task_type = 'social_auth' AND user_id IS NOT NULL
          AND TO_CHAR(created_at, 'yyyyMMddHH', 'America/New_York')
              >= TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH')
        UNION ALL
        SELECT task_id, user_id
        FROM sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt
        WHERE task_type = 'social_auth' AND user_id IS NOT NULL
          AND TO_CHAR(task_created_at, 'yyyyMMddHH', 'America/New_York')
              >= TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH')
    ) u GROUP BY user_id
)

-- ═══════ 埋点人·天增量（pd_hf 分区差分）═══════
--   底 + (pd_hf_new − pd_hf_old) = 基线 + pd_hf_new − 过期日
--   ★B：old 与 new 必须是**同一个** pd_hf 分区，否则两边的窗口不一致。
,wm AS (
    SELECT MAX(CAST(GET_JSON_OBJECT(_value_, '$.server_time') AS BIGINT)) AS ts
    FROM sitindw.ods_byteplus_event_rt
    WHERE pt >= TO_CHAR(DATEADD(TO_DATE(TO_CHAR(CURRENT_TIMESTAMP(), 'yyyyMMddHH', 'Asia/Shanghai'), 'yyyyMMddHH'), -3, 'hh'), 'yyyyMMddHH')
)

,clk AS (
    SELECT p.pd_pt
        ,UNIX_TIMESTAMP(DATEADD(TO_DATE(p.pd_pt, 'yyyyMMddHH'), 1, 'hh')) AS cut_ts
        ,TO_CHAR(DATEADD(TO_DATE(TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE(p.pd_pt, 'yyyyMMddHH'), 'America/New_York'), 'Asia/Shanghai'), 'yyyyMMddHH'), 'yyyyMMddHH'), -1, 'hh'), 'yyyyMMddHH') AS bj_from
    FROM (
        SELECT MAX(pt) AS pd_pt
        FROM sitindw.dws_female_profile_pd_hf
        WHERE pt <= TO_CHAR(DATEADD(TO_DATE(TO_CHAR(FROM_UNIXTIME((SELECT ts FROM wm)), 'yyyyMMddHH'), 'yyyyMMddHH'), -1, 'hh'), 'yyyyMMddHH')
          AND pt <= (SELECT base_pt FROM clock)
    ) p
)

,ev AS (
    SELECT GET_JSON_OBJECT(GET_JSON_OBJECT(_value_, '$.params'), '$.target_id') AS female_id
        ,GET_JSON_OBJECT(_value_, '$.user.ssid') AS ssid
        ,GET_JSON_OBJECT(_value_, '$.header.app_name') AS app_name
        ,GET_JSON_OBJECT(GET_JSON_OBJECT(_value_, '$.params'), '$.source') AS source
        ,TO_CHAR(FROM_UNIXTIME(CAST(GET_JSON_OBJECT(_value_, '$.server_time') AS BIGINT)), 'yyyyMMdd') AS day
        ,GET_JSON_OBJECT(_value_, '$.event_name') AS ev
    FROM sitindw.ods_byteplus_event_rt
    WHERE pt >= (SELECT bj_from FROM clk)
      AND CAST(GET_JSON_OBJECT(_value_, '$.server_time') AS BIGINT) >= (SELECT cut_ts FROM clk)
      AND GET_JSON_OBJECT(_value_, '$.event_name') NOT RLIKE 'edit_profile_show$|guide_profile_show$'
      AND (
            GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'matchpage_card_show$'
         OR GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'matchtab_target_show_card$'
         OR GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'matchtab_target_show_list$'
         OR GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'matchpage_like_card$'
         OR GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'matchpage_like_clicked$'
         OR GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'matchpage_like_list$'
         OR GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'like_clicked_list$'
         OR GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'send_wave_to_user$'
         OR GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'profile_show$'
         OR GET_JSON_OBJECT(_value_, '$.event_name') RLIKE 'matchpage_click_profile$'
      )
)

,days AS (SELECT DISTINCT day FROM ev WHERE day IS NOT NULL)

-- 事件先折叠为 ssid × day × female × app 的 0/1 标记。
-- 事件分支必须和 hf 的 pw_flag 逐条一致。
,inc AS (
    SELECT
        ssid
        ,female_id
        ,app_name
        ,day
        ,MAX(CASE
            WHEN ev RLIKE 'matchpage_card_show$'
              OR ev RLIKE 'matchtab_target_show_card$'
            THEN 1 ELSE 0 END) AS card_show
        ,MAX(CASE
            WHEN ev RLIKE 'matchpage_like_clicked$'
              OR (ev RLIKE 'matchpage_like_card$' AND app_name <> 'rangers_1952_waffle_android')
              OR (ev RLIKE 'profile_show$' AND source = 'match_card')
              OR ev RLIKE 'matchpage_click_profile$'
            THEN 1 ELSE 0 END) AS card_click
        ,MAX(CASE
            WHEN ev RLIKE 'matchtab_target_show_list$'
            THEN 1 ELSE 0 END) AS list_show
        ,MAX(CASE
            WHEN ev RLIKE 'matchpage_like_list$'
              OR ev RLIKE 'like_clicked_list$'
              OR ev RLIKE 'send_wave_to_user$'
              OR (ev RLIKE 'profile_show$' AND source = 'match_list')
              OR (app_name = 'rangers_1952_blok' AND ev RLIKE 'profile_show$')
              OR (app_name = 'rangers_1952_waffle_android' AND ev RLIKE 'matchpage_like_card$')
            THEN 1 ELSE 0 END) AS list_click
    FROM ev
    WHERE ssid IS NOT NULL AND ssid <> ''
      AND female_id IS NOT NULL AND female_id <> ''
      AND app_name IS NOT NULL
      AND day IS NOT NULL
      AND ev NOT RLIKE 'edit_profile_show$|guide_profile_show$'
    GROUP BY ssid, female_id, app_name, day
)

,app_inc AS (
    SELECT app_name, day
        ,SUM(card_show) AS s, SUM(card_click) AS c
        ,SUM(list_show) AS ls, SUM(list_click) AS lc
    FROM inc
    GROUP BY app_name, day
)

,base AS (
    SELECT
        ssid
        ,female_id
        ,app_name
        ,day
        ,card_show_raw ,card_click_raw ,list_show_raw ,list_click_raw
        ,app_card_show_n ,app_card_click_n ,app_list_show_n ,app_list_click_n
    FROM sitindw.dws_female_profile_pd_hf
    WHERE pt = (SELECT pd_pt FROM clk)
      AND day IN (SELECT day FROM days)
)

,keys AS (
    SELECT ssid, female_id, app_name, day FROM base
    UNION
    SELECT ssid, female_id, app_name, day FROM inc
)

,pw_m AS (
    SELECT
        k.ssid
        ,k.female_id
        ,k.app_name
        ,k.day
        ,COALESCE(b.card_show_raw, 0) + COALESCE(i.card_show, 0) AS cs
        ,COALESCE(b.card_click_raw, 0) + COALESCE(i.card_click, 0) AS cc
        ,COALESCE(b.list_show_raw, 0) + COALESCE(i.list_show, 0) AS ls
        ,COALESCE(b.list_click_raw, 0) + COALESCE(i.list_click, 0) AS lc
        ,COALESCE(b.app_card_show_n, 0) + COALESCE(a.s, 0) AS app_s
        ,COALESCE(b.app_card_click_n, 0) + COALESCE(a.c, 0) AS app_c
        ,COALESCE(b.app_list_show_n, 0) + COALESCE(a.ls, 0) AS app_ls
        ,COALESCE(b.app_list_click_n, 0) + COALESCE(a.lc, 0) AS app_lc
    FROM keys k
    LEFT JOIN base b
      ON k.ssid = b.ssid AND k.female_id = b.female_id
     AND k.app_name = b.app_name AND k.day = b.day
    LEFT JOIN inc i
      ON k.ssid = i.ssid AND k.female_id = i.female_id
     AND k.app_name = i.app_name AND k.day = i.day
    LEFT JOIN app_inc a
      ON k.app_name = a.app_name AND k.day = a.day
)

,gate_new AS (
    SELECT
        ssid
        ,female_id
        ,day
        ,IF(app_s >= 1 AND app_c >= 1 AND app_s * 5 >= app_c, 1, 0) AS card_show
        ,IF(app_s >= 1 AND app_c >= 1 AND app_s * 5 >= app_c, 1, 0) AS card_click
        ,IF(app_ls >= 1 AND app_lc >= 1 AND app_ls * 5 >= app_lc, 1, 0) AS list_show
        ,IF(app_ls >= 1 AND app_lc >= 1 AND app_ls * 5 >= app_lc, 1, 0) AS list_click
    FROM pw_m
)

-- 人·天：同一 female 的同一天，允许按不同男方 ssid 计多次；
-- 同一 ssid 下跨 app 只计一次。
,p_new AS (
    SELECT female_id
        ,SUM(cs) AS cs, SUM(cc) AS cc, SUM(ls) AS ls, SUM(lc) AS lc
    FROM (
        SELECT ssid, female_id, day
            ,MAX(card_show) AS cs, MAX(card_click) AS cc
            ,MAX(list_show) AS ls, MAX(list_click) AS lc
        FROM gate_new
        GROUP BY ssid, female_id, day
    ) person_ssid_day
    GROUP BY female_id
)

,p_old AS (
    SELECT female_id
        ,SUM(cs) AS cs, SUM(cc) AS cc, SUM(ls) AS ls, SUM(lc) AS lc
    FROM (
        SELECT ssid, female_id, day
            ,MAX(card_show) AS cs, MAX(card_click) AS cc
            ,MAX(list_show) AS ls, MAX(list_click) AS lc
        FROM sitindw.dws_female_profile_pd_hf
        WHERE pt = (SELECT pd_pt FROM clk)
          AND day IN (SELECT day FROM days)
        GROUP BY ssid, female_id, day
    ) person_ssid_day
    GROUP BY female_id
)

,pdnew AS (
    SELECT h.user_id
        ,h.card_show_pd - COALESCE(o.cs, 0) + COALESCE(n.cs, 0) AS card_show_pd
        ,h.card_click_pd - COALESCE(o.cc, 0) + COALESCE(n.cc, 0) AS card_click_pd
        ,h.list_show_pd - COALESCE(o.ls, 0) + COALESCE(n.ls, 0) AS list_show_pd
        ,h.list_click_pd - COALESCE(o.lc, 0) + COALESCE(n.lc, 0) AS list_click_pd
    FROM sitindw.dws_female_profile_hf h
    LEFT JOIN p_old o ON h.user_id = o.female_id
    LEFT JOIN p_new n ON h.user_id = n.female_id
    WHERE h.pt = MAX_PT('sitindw.dws_female_profile_hf')
)

INSERT OVERWRITE TABLE dws_female_profile_hf_5min PARTITION (pt)
SELECT /*+ MAPJOIN(c) */
    b.user_id ,b.longitude ,b.latitude
    ,b.video_ring_exposure_count ,b.video_ring_click_count ,b.video_ring_ctr
    ,b.video_connect_recieve_cnt ,b.video_connect_succ_cnt ,b.video_connect_call_duration
    ,b.avg_video_connect_call_duration ,b.last_visit_time ,b.last_visit_date
    ,b.chat_round_cnt ,b.chat_uv ,b.reply_uv ,b.reply_rate
    ,b.reply_10_rounds_uv ,b.reply_50_rounds_uv ,b.reply_rate_percentile
    ,IF(b.recieve_msg_cnt IS NULL AND COALESCE(m.recv_add, 0) + COALESCE(s.social_add, 0) = 0
        ,CAST(NULL AS BIGINT)
        ,COALESCE(b.recieve_msg_cnt, 0) + COALESCE(m.recv_add, 0) + COALESCE(s.social_add, 0)) AS recieve_msg_cnt
    ,IF(b.replied_msg_cnt IS NULL AND COALESCE(m.replied_add, 0) = 0
        ,CAST(NULL AS BIGINT)
        ,COALESCE(b.replied_msg_cnt, 0) + COALESCE(m.replied_add, 0)) AS replied_msg_cnt
    ,CASE WHEN COALESCE(b.reply_interval_valid_cnt, 0) + COALESCE(m.replied_valid_add, 0) <= 0
          THEN b.avg_reply_interval_sec
          ELSE (COALESCE(b.avg_reply_interval_sec, 0) * COALESCE(b.reply_interval_valid_cnt, 0) + COALESCE(m.interval_sum_add, 0))
               / (COALESCE(b.reply_interval_valid_cnt, 0) + COALESCE(m.replied_valid_add, 0))
     END AS avg_reply_interval_sec
    ,COALESCE(pd2.card_show_pd, b.card_show_pd)  AS card_show_pd
    ,COALESCE(pd2.card_click_pd, b.card_click_pd) AS card_click_pd
    ,COALESCE(pd2.list_show_pd, b.list_show_pd)  AS list_show_pd
    ,COALESCE(pd2.list_click_pd, b.list_click_pd) AS list_click_pd
    ,b.card_prior ,b.list_prior
    ,(COALESCE(pd2.card_click_pd, b.card_click_pd) + 50 * b.card_prior)
        / (COALESCE(pd2.card_show_pd, b.card_show_pd) + 50) AS swipe_index
    ,(COALESCE(pd2.list_click_pd, b.list_click_pd) + 50 * b.list_prior)
        / (COALESCE(pd2.list_show_pd, b.list_show_pd) + 50) AS greet_index
    ,0.5 * (COALESCE(pd2.card_click_pd, b.card_click_pd) + 50 * b.card_prior)
        / (COALESCE(pd2.card_show_pd, b.card_show_pd) + 50)
     + 0.5 * (COALESCE(pd2.list_click_pd, b.list_click_pd) + 50 * b.list_prior)
        / (COALESCE(pd2.list_show_pd, b.list_show_pd) + 50) AS profile_welcome
    ,c.base_pt AS src_hf_pt
    ,COALESCE(b.reply_interval_valid_cnt, 0) + COALESCE(m.replied_valid_add, 0) AS reply_interval_valid_cnt
    ,c.et_hour AS pt
FROM hf_base b
JOIN clock2 c ON 1 = 1
LEFT JOIN pdnew pd2 ON b.user_id = pd2.user_id
LEFT JOIN incr_msg_stat m ON b.user_id = m.female_uid
LEFT JOIN incr_social   s ON b.user_id = s.female_uid
;
