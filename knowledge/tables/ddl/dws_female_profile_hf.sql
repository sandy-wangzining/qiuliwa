-- dws_female_profile_hf
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dws_female_profile_hf(
    user_id BIGINT COMMENT '用户ID',
    longitude DOUBLE COMMENT '经度',
    latitude DOUBLE COMMENT '纬度',
    video_ring_exposure_count BIGINT COMMENT '近7日恋爱铃被曝光次数（女端）',
    video_ring_click_count BIGINT COMMENT '近7日恋爱铃被点击次数（女端）',
    video_ring_ctr DOUBLE COMMENT '近7日恋爱铃CTR（女端）',
    video_connect_recieve_cnt BIGINT COMMENT '近7日收到视频来电次数（女端）',
    video_connect_succ_cnt BIGINT COMMENT '近7日视频通话（接通）次数（女端）',
    video_connect_call_duration BIGINT COMMENT '近7日视频通话总时长（秒）（女端）',
    avg_video_connect_call_duration DOUBLE COMMENT '近7日平均视频通话时长（秒）（女端）',
    last_visit_time STRING COMMENT '最近访问时间，美东',
    last_visit_date STRING COMMENT '末次活跃日期，美东',
    chat_round_cnt BIGINT COMMENT '窗口内总对话轮数',
    chat_uv BIGINT COMMENT '窗口内对话人数',
    reply_uv BIGINT COMMENT '窗口内有回复人数',
    reply_rate DOUBLE COMMENT '被回复率',
    reply_10_rounds_uv BIGINT COMMENT '回复轮数≥10的会话数',
    reply_50_rounds_uv BIGINT COMMENT '回复轮数≥50的会话数',
    reply_rate_percentile DOUBLE COMMENT '被回复率分位值',
    recieve_msg_cnt BIGINT COMMENT '近7日收到消息数',
    replied_msg_cnt BIGINT COMMENT '近7日已回复条数',
    avg_reply_interval_sec DOUBLE COMMENT '近7日平均回复间隔（秒）',
    card_show_pd BIGINT COMMENT '划卡曝光人·天',
    card_click_pd BIGINT COMMENT '划卡点击人·天',
    list_show_pd BIGINT COMMENT '列表曝光人·天',
    list_click_pd BIGINT COMMENT '列表点击人·天',
    card_prior DOUBLE COMMENT '右滑率先验',
    list_prior DOUBLE COMMENT '招呼率先验',
    swipe_index DOUBLE COMMENT '右滑指数',
    greet_index DOUBLE COMMENT '招呼指数',
    profile_welcome DOUBLE COMMENT '0.5*右滑指数+0.5*招呼指数',
    reply_interval_valid_cnt BIGINT COMMENT '近7日有效回复数，用于平均回复间隔的分母'
)
PARTITIONED BY (
    pt STRING COMMENT '美东小时 yyyyMMddHH'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='女端用户画像小时快照。在天级最新分区上合入其后新到的小时埋点与消息，一行一个女用户') LIFECYCLE 30;
