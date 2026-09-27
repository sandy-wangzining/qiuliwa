-- dws_user_active_profile_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dws_user_active_profile_df(
    user_id BIGINT COMMENT '用户ID',
    last_visit_time STRING COMMENT '末次活跃时间，美东时间 yyyy-MM-dd HH:mi:SS格式',
    last_visit_date STRING COMMENT '末次活跃日期，美东时间 yyyy-MM-dd格式',
    video_ring_exposure_count BIGINT COMMENT '近7日恋爱铃被曝光次数（女端）',
    video_ring_click_count BIGINT COMMENT '近7日恋爱铃被点击次数（女端）',
    video_ring_ctr DOUBLE COMMENT '近7日恋爱铃CTR（女端）（点击次数 / 曝光次数）',
    video_connect_recieve_cnt BIGINT COMMENT '近7日收到视频来电次数（女端）',
    video_connect_succ_cnt BIGINT COMMENT '近7日视频通话（接通）次数（女端）',
    video_connect_call_duration BIGINT COMMENT '近7日视频通话总时长（秒）（女端）',
    avg_video_connect_call_duration DOUBLE COMMENT '近7日平均视频通话总时长（秒）（女端）'
)
PARTITIONED BY (
    pt STRING COMMENT '日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='用户活跃标签', 'transactional'='true') LIFECYCLE 36500;
