-- ads_pwa_user_index_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_pwa_user_index_di(
    video_ring_click_count BIGINT COMMENT '近7日恋爱铃被点击次数（女端）',
    video_ring_exposure_count BIGINT COMMENT '近7日恋爱铃被曝光次数（女端）',
    video_ring_ctr DOUBLE COMMENT '近7日恋爱铃CTR( = 被点击次数 / 被曝光次数)',
    video_connect_recieve_cnt BIGINT COMMENT '近7日收到视频来电次数（女端）',
    video_connect_succ_cnt BIGINT COMMENT '近7日视频通话（接通）次数（女端）',
    video_connect_succ_rate DOUBLE COMMENT '近7日视频通话（接通）率（女端） = （接通）次数 / 收到视频来电次数',
    video_connect_call_duration BIGINT COMMENT '近7日视频通话总时长（秒）（女端）',
    video_connect_call_avg_duration DOUBLE COMMENT '近7日视频通话平均时长（秒）（女端）= 总通话时长 / 总接通次数'
)
PARTITIONED BY (
    pt STRING
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='女端用户 群体级特征') LIFECYCLE 36500;
