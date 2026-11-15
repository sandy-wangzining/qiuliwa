-- dws_female_profile_pd_hf
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-11-04 20:18:48
--********************************************************************--

-- 人天键。子查询扫一遍埋点，画像那段不再碰埋点表。
WITH pw_evt AS (
    SELECT
        e.ssid
        ,SUBSTR(e.pt, 1, 8) AS day
        ,GET_JSON_OBJECT(e.params, '$.target_id') AS female_id
        ,GET_JSON_OBJECT(e.params, '$.source') AS source
        ,e.app_name
        ,e.event
    FROM sitindw.dwd_byteplus_event_hi e
    WHERE e.pt > CONCAT(MAX_PT('sitindw.dws_female_feature_df'), '23')
      AND e.pt <= TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMddHH', 'America/New_York')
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

,pw_app_side AS (
    SELECT
        day
        ,app_name
        ,SUM(card_show) AS card_show_n
        ,SUM(card_click) AS card_click_n
        ,SUM(list_show) AS list_show_n
        ,SUM(list_click) AS list_click_n
    FROM pw_flag
    GROUP BY day, app_name
)

,pw_used AS (
    SELECT /*+ MAPJOIN(a) */
        f.ssid
        ,f.day
        ,f.female_id
        ,f.app_name
        ,CASE
            WHEN a.card_show_n >= 1 AND a.card_click_n >= 1 AND a.card_show_n * 5 >= a.card_click_n
            THEN f.card_show ELSE 0
        END AS card_show
        ,CASE
            WHEN a.card_show_n >= 1 AND a.card_click_n >= 1 AND a.card_show_n * 5 >= a.card_click_n
            THEN f.card_click ELSE 0
        END AS card_click
        ,CASE
            WHEN a.list_show_n >= 1 AND a.list_click_n >= 1 AND a.list_show_n * 5 >= a.list_click_n
            THEN f.list_show ELSE 0
        END AS list_show
        ,CASE
            WHEN a.list_show_n >= 1 AND a.list_click_n >= 1 AND a.list_show_n * 5 >= a.list_click_n
            THEN f.list_click ELSE 0
        END AS list_click
        ,f.card_show   AS card_show_raw
        ,f.card_click  AS card_click_raw
        ,f.list_show   AS list_show_raw
        ,f.list_click  AS list_click_raw
        ,a.card_show_n  AS app_card_show_n
        ,a.card_click_n AS app_card_click_n
        ,a.list_show_n  AS app_list_show_n
        ,a.list_click_n AS app_list_click_n
    FROM pw_flag f
    JOIN pw_app_side a
      ON f.app_name = a.app_name
     AND f.day = a.day
)

,pw_person AS (
    SELECT
        ssid
        ,day
        ,female_id
        ,app_name
        ,card_show
        ,card_click
        ,list_show
        ,list_click
        ,card_show_raw
        ,card_click_raw
        ,list_show_raw
        ,list_click_raw
        ,app_card_show_n
        ,app_card_click_n
        ,app_list_show_n
        ,app_list_click_n
    FROM pw_used
)

INSERT OVERWRITE TABLE dws_female_profile_pd_hf PARTITION (pt)
SELECT
    ssid
    ,day
    ,female_id
    ,card_show
    ,card_click
    ,list_show
    ,list_click
    ,card_show_raw
    ,card_click_raw
    ,list_show_raw
    ,list_click_raw
    ,app_card_show_n
    ,app_card_click_n
    ,app_list_show_n
    ,app_list_click_n
    ,app_name
    ,TO_CHAR(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(TO_DATE('${event_hour_us_west}', 'yyyyMMddHH'), 'America/Los_Angeles'), 'America/New_York'), 'yyyyMMddHH', 'America/New_York') AS pt
FROM pw_person
WHERE card_show_raw + card_click_raw + list_show_raw + list_click_raw > 0
;
