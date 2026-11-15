-- dws_female_profile_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dws_female_profile_df(
    user_id BIGINT COMMENT '用户ID（= ES 文档 _id）',
    longitude DOUBLE COMMENT '经度；源表实测大面积 NULL（pt=20261011 女端非空仅 2.29%）',
    latitude DOUBLE COMMENT '纬度；源表实测大面积 NULL（同 longitude）',
    video_ring_exposure_count BIGINT COMMENT '近7日恋爱铃被曝光次数（女端）',
    video_ring_click_count BIGINT COMMENT '近7日恋爱铃被点击次数（女端）',
    video_ring_ctr DOUBLE COMMENT '近7日恋爱铃CTR（女端）（点击次数 / 曝光次数）',
    video_connect_recieve_cnt BIGINT COMMENT '近7日收到视频来电次数（女端）',
    video_connect_succ_cnt BIGINT COMMENT '近7日视频通话（接通）次数（女端）',
    video_connect_call_duration BIGINT COMMENT '近7日视频通话总时长（秒）（女端）',
    avg_video_connect_call_duration DOUBLE COMMENT '近7日平均视频通话总时长（秒）（女端）',
    last_visit_time STRING COMMENT '最近访问时间；yyyy-MM-dd HH:mm:ss，美东；无记录或源值 NULL 时保留 NULL（实测非空仅 13.98%）',
    last_visit_date STRING COMMENT '末次活跃日期；yyyy-MM-dd，美东（实测非空仅 13.98%）',
    chat_round_cnt BIGINT COMMENT '窗口内（当天+过去3天，美东业务日）总对话轮数：该用户所有 chat 的轮数之和；一轮 = 一个女方发言段后紧跟一个男方发言段（男方没回不算）',
    chat_uv BIGINT COMMENT '窗口内对话人数 = distinct chat_id（窗口内聊过天的会话数）',
    reply_uv BIGINT COMMENT '窗口内有回复人数 = 至少被回复过 1 轮的 distinct chat_id 数',
    reply_rate DOUBLE COMMENT '被回复率 = reply_uv / chat_uv，取值 [0,1]；窗口内一条消息都没发过的女号为 NULL',
    reply_10_rounds_uv BIGINT COMMENT '窗口内回复轮数 ≥10 的 distinct chat_id 数',
    reply_50_rounds_uv BIGINT COMMENT '窗口内回复轮数 ≥50 的 distinct chat_id 数',
    reply_rate_percentile DOUBLE COMMENT '被回复率的人群排名分位值 = percent_rank() over (order by reply_rate desc)：0 = 最顶、越大越靠后（并列同值），不是「第几名」，NULL = 窗口内没聊过天',
    recieve_msg_cnt BIGINT COMMENT '近7日收到消息数',
    replied_msg_cnt BIGINT COMMENT '近7日回复消息数',
    avg_reply_interval_sec DOUBLE COMMENT '近7日平均回复间隔（秒）',
    card_show_pd BIGINT COMMENT '近7个美东日划卡曝光人·天',
    card_click_pd BIGINT COMMENT '近7个美东日划卡点击人·天',
    list_show_pd BIGINT COMMENT '近7个美东日列表曝光人·天',
    list_click_pd BIGINT COMMENT '近7个美东日列表点击人·天',
    card_prior DOUBLE COMMENT '右滑率先验，全体女端共用',
    list_prior DOUBLE COMMENT '招呼率先验，全体女端共用',
    swipe_index DOUBLE COMMENT '右滑指数',
    greet_index DOUBLE COMMENT '招呼指数',
    profile_welcome DOUBLE COMMENT '0.5*右滑指数+0.5*招呼指数'
)
PARTITIONED BY (
    pt STRING COMMENT '日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='女端用户画像标签') LIFECYCLE 36500;
