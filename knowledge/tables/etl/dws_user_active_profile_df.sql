-- dws_user_active_profile_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--@exclude_input=sitindw.ods_prod_pg_dora_archat_user_call_order_rt
--@exclude_input=sitindw.ods_prod_pg_alert_db_monitor_pwa_daily_data_rt
--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-11 16:45:31
--********************************************************************--


-- 基本用户信息
with base_user_info as (
    SELECT 
        user_id
        ,last_visit_time -- 末次活跃时间，美东时间 yyyy-MM-dd HH:mi:SS格式
        ,SPLIT(last_visit_time, ' ')[0] last_visit_date -- 末次活跃日期，美东时间 yyyy-MM-dd格式
    FROM sitindw.dim_user_info_df
    WHERE pt = '${bizdate}'
)

-- 近7日恋爱铃数据（女端）
,video_ring_info as (
    select
        user_id
        ,sum(video_ring_exposure_count) video_ring_exposure_count -- 近7日恋爱铃被曝光次数
        ,sum(video_ring_click_count) video_ring_click_count -- 近7日恋爱铃被点击次数
    from sitindw.ods_prod_pg_alert_db_monitor_pwa_daily_data_rt
    WHERE TO_CHAR(CAST(vesting_date AS TIMESTAMP), 'yyyyMMdd', 'America/New_York') <= '${bizdate}'
    and TO_CHAR(CAST(vesting_date AS TIMESTAMP), 'yyyyMMdd', 'America/New_York') > '${bizdate_6d}'
    GROUP BY
        user_id
)

-- 视频通话接通情况（女端）
,video_connect_info as (
    SELECT  
        female_user_id user_id
        ,sum(if(nvl(reason_type, '') not in ('FEMALE_BUSY')
            and nvl(status, '') not in ('CALL_BACK') -- 非回拨
            ,1,0)
        ) video_connect_recieve_cnt -- 近7日收到视频来电次数
        ,sum(if(nvl(reason_type, '') not in ('FEMALE_BUSY') 
            and nvl(status, '') not in ('CALL_BACK') -- 非回拨
            and call_duration > 0 -- 有通话时长
            ,1,0)
        ) video_connect_succ_cnt -- 近7日视频通话（接通）次数
        ,sum(if(call_duration>0 and call_duration<10000,call_duration,0)) video_connect_call_duration -- 近7日视频通话总时长（秒）
    FROM sitindw.ods_prod_pg_dora_archat_user_call_order_rt
    WHERE TO_CHAR(create_at, 'yyyyMMdd', 'America/New_York') <= '${bizdate}'
    and TO_CHAR(create_at, 'yyyyMMdd', 'America/New_York') > '${bizdate_6d}'
    GROUP BY
        female_user_id
)

INSERT OVERWRITE TABLE dws_user_active_profile_df partition (pt = '${bizdate}')
SELECT 
    base_user_info.user_id user_id
    ,last_visit_time -- 末次活跃时间，美东时间 yyyy-MM-dd HH:mi:SS格式
    ,last_visit_date -- 末次活跃日期，美东时间 yyyy-MM-dd格式
    ,nvl(video_ring_exposure_count, 0) video_ring_exposure_count -- 近7日恋爱铃被曝光次数（女端）
    ,nvl(video_ring_click_count, 0) video_ring_click_count -- 近7日恋爱铃被点击次数（女端）
    ,if(nvl(video_ring_exposure_count, 0)>0,nvl(video_ring_click_count, 0) / nvl(video_ring_exposure_count, 0), null) video_ring_ctr -- 近7日恋爱铃CTR（女端）（点击次数 / 曝光次数）
    
    ,nvl(video_connect_recieve_cnt, 0) video_connect_recieve_cnt -- 近7日收到视频来电次数（女端）
    ,nvl(video_connect_succ_cnt, 0) video_connect_succ_cnt -- 近7日视频通话（接通）次数（女端）
    ,nvl(video_connect_call_duration, 0) video_connect_call_duration -- 近7日视频通话总时长（秒）（女端）
    ,if(nvl(video_connect_succ_cnt, 0) > 0,nvl(video_connect_call_duration, 0) / nvl(video_connect_succ_cnt, 0), null) avg_video_connect_call_duration -- 近7日平均视频通话总时长（秒）（女端）
FROM 
    base_user_info

    LEFT JOIN 

    video_ring_info
    ON base_user_info.user_id = video_ring_info.user_id

    LEFT JOIN 

    video_connect_info
    ON base_user_info.user_id = video_connect_info.user_id
;
