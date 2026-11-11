-- ads_pwa_user_index_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-21 10:17:20
--********************************************************************--

INSERT OVERWRITE TABLE ads_pwa_user_index_di PARTITION(pt = '${bizdate}')
SELECT 
    video_ring_click_count -- 近7日恋爱铃被点击次数（女端）
    ,video_ring_exposure_count -- 近7日恋爱铃被曝光次数（女端）
    ,if(video_ring_exposure_count>0,video_ring_click_count/video_ring_exposure_count,null) video_ring_ctr -- 近7日恋爱铃CTR( = 被点击次数 / 被曝光次数)

    ,video_connect_recieve_cnt -- 近7日收到视频来电次数（女端）
    ,video_connect_succ_cnt -- 近7日视频通话（接通）次数（女端）
    ,IF(video_connect_recieve_cnt>0,video_connect_succ_cnt/video_connect_recieve_cnt,null) video_connect_succ_rate -- 近7日视频通话（接通）率（女端） = （接通）次数 / 收到视频来电次数

    ,video_connect_call_duration -- 近7日视频通话总时长（秒）（女端）
    ,if(video_connect_succ_cnt>0,video_connect_call_duration/video_connect_succ_cnt,null) video_connect_call_avg_duration -- 近7日视频通话平均时长（秒）（女端）= 总通话时长 / 总接通次数
FROM 
    (
        select
            SUM(video_ring_click_count) video_ring_click_count -- 近7日恋爱铃被点击次数（女端）
            ,SUM(video_ring_exposure_count) video_ring_exposure_count -- 近7日恋爱铃被曝光次数（女端）
            ,SUM(video_connect_recieve_cnt) video_connect_recieve_cnt -- 近7日收到视频来电次数（女端）
            ,SUM(video_connect_succ_cnt) video_connect_succ_cnt -- 近7日视频通话（接通）次数（女端）
            ,SUM(video_connect_call_duration) video_connect_call_duration -- 近7日视频通话总时长（秒）（女端）
        from sitindw.dws_user_profile_df
        WHERE pt = '${bizdate}'
    ) sum_query
