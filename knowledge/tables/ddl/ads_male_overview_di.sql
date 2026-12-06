-- ads_male_overview_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_male_overview_di(
    app_name STRING COMMENT '应用名：dim_pub_app_df 的 app_name（按 byteplus_id 关联），ALL 全部（跨 App 求和、不去重）',
    user_type STRING COMMENT '用户类型：新用户、老用户、ALL 全部；留存列按用户类型分别计算',
    dau BIGINT COMMENT '活跃人数（DAU）：app_launch 当日去重 ssid 数，同一 App 内去重；新用户行即新用户 cohort 人数、老用户行即老用户 cohort 人数、ALL 行为全部活跃用户数（各自为留存率分母）',
    revenue_amount DECIMAL(19,4) COMMENT '收入，美元：server_payment_success（isTest 非 true）的 amount_usd 合计，只统计当日活跃用户',
    arpu DECIMAL(19,4) COMMENT 'ARPU，美元/人：收入除以 dau，分母为 0 时为 NULL',
    pay_uv BIGINT COMMENT '付费用户数：当日有 *_recharge_result 或 *_subscription_result（非 test）的去重 ssid 数',
    pay_rate DECIMAL(19,4) COMMENT '付费率：付费用户数除以 dau，分母为 0 时为 NULL',
    usage_seconds BIGINT COMMENT '使用时长，秒：app_terminate 的 session_duration 合计（不剔 3 小时以上记录）',
    usage_minutes_per_active_user DECIMAL(19,4) COMMENT '人均使用时长，分钟/人：使用时长除以 60 再除以 dau，分母为 0 时为 NULL',
    usage_ge10m_uv BIGINT COMMENT '10 分钟以上用户数：当日累计 session_duration ≥ 600 秒的去重 ssid 数',
    usage_ge10m_rate DECIMAL(19,4) COMMENT '10 分钟以上用户占比：10 分钟以上用户数除以 dau，分母为 0 时为 NULL',
    usage_ge30m_uv BIGINT COMMENT '30 分钟以上用户数：当日累计 session_duration ≥ 1800 秒的去重 ssid 数',
    usage_ge30m_rate DECIMAL(19,4) COMMENT '30 分钟以上用户占比：30 分钟以上用户数除以 dau，分母为 0 时为 NULL',
    receive_message_uv BIGINT COMMENT '收消息用户数：iOS *_receive_message_from_user_inchat、Android g_receive_message_from_user，无上述事件的 App 用通用 *_receive_message_from_user 的当日去重 ssid 数',
    receive_message_rate DECIMAL(19,4) COMMENT '收消息渗透率：收消息用户数除以 dau，分母为 0 时为 NULL',
    send_message_uv BIGINT COMMENT '发消息用户数：当日发送至少一条消息的去重 ssid 数，只统计客户端 *_send_message_to_user 事件',
    send_message_rate DECIMAL(19,4) COMMENT '发消息渗透率：发消息用户数除以 dau，分母为 0 时为 NULL',
    video_uv BIGINT COMMENT '视频用户数：当日 *_call_connected 的去重 ssid 数',
    video_rate DECIMAL(19,4) COMMENT '视频渗透率：视频用户数除以 dau，分母为 0 时为 NULL',
    receive_message_count BIGINT COMMENT '接收消息条数：iOS *_receive_message_from_user_inchat、Android g_receive_message_from_user，无上述事件的 App 用通用 *_receive_message_from_user 的事件条数',
    receive_message_per_active_user DECIMAL(19,4) COMMENT '人均收消息数，条/人：接收消息条数除以收消息用户数，分母为 0 时为 NULL',
    send_message_count BIGINT COMMENT '发送消息条数：当日客户端 *_send_message_to_user 事件条数',
    send_message_per_active_user DECIMAL(19,4) COMMENT '人均发消息数，条/人：发送消息条数除以发消息用户数，分母为 0 时为 NULL',
    video_seconds DECIMAL(19,4) COMMENT '视频时长，秒：*_call_end 的 call_duration 合计（不设 3600 上限）',
    video_minutes_per_active_user DECIMAL(19,4) COMMENT '人均视频时长，分钟/人：视频时长除以 60 再除以视频用户数，分母为 0 时为 NULL',
    break_uv BIGINT COMMENT '击穿用户数：当日 *_chat_list_new_added 且 source=pity_random_v2 的去重 ssid 数',
    break_rate DECIMAL(19,4) COMMENT '击穿渗透率：击穿用户数除以 dau，分母为 0 时为 NULL',
    break_count BIGINT COMMENT '击穿次数：当日 *_chat_list_new_added 且 source=pity_random_v2 的事件条数',
    break_per_active_user DECIMAL(19,4) COMMENT '人均击穿次数，次/人：击穿次数除以击穿用户数，分母为 0 时为 NULL',
    break_pair_count BIGINT COMMENT '击穿 pair 数：当日 (ssid, target_id) 去重数，target_id 取 target_id、other_user_id、receiver_user_id 中第一个非空值，三者为空的事件不计入 pair',
    break_replied_pair_count BIGINT COMMENT '击穿回复 pair 数：击穿 pair 中同一 (ssid, target_id) 当日存在客户端 *_send_message_to_user 的 pair 数',
    break_reply_rate DECIMAL(19,4) COMMENT '击穿回复率：击穿回复 pair 数除以击穿 pair 数，分母为 0 时为 NULL',
    send_message_ge10_uv BIGINT COMMENT '发消息 ≥10 条用户数：当日累计发送消息条数 ≥10 的去重 ssid 数',
    send_message_ge10_rate DECIMAL(19,4) COMMENT '发消息 ≥10 条用户占比：发消息 ≥10 条用户数除以 dau，分母为 0 时为 NULL',
    send_message_ge30_uv BIGINT COMMENT '发消息 ≥30 条用户数：当日累计发送消息条数 ≥30 的去重 ssid 数',
    send_message_ge30_rate DECIMAL(19,4) COMMENT '发消息 ≥30 条用户占比：发消息 ≥30 条用户数除以 dau，分母为 0 时为 NULL',
    voice_message_uv BIGINT COMMENT '语音消息用户数：当日收消息事件 message_type=voice 的去重 ssid 数',
    voice_message_rate DECIMAL(19,4) COMMENT '语音消息渗透率：语音消息用户数除以 dau，分母为 0 时为 NULL',
    follow_send_uv BIGINT COMMENT '追发用户数：业务口径待确认，暂不产出，输出 NULL',
    follow_send_rate DECIMAL(19,4) COMMENT '追发渗透率：业务口径待确认，暂不产出，输出 NULL',
    day_dog_uv BIGINT COMMENT '天级舔狗用户数：业务口径待确认，暂不产出，输出 NULL',
    day_dog_rate DECIMAL(19,4) COMMENT '天级舔狗渗透率：业务口径待确认，暂不产出，输出 NULL',
    hour_dog_uv BIGINT COMMENT '小时舔狗用户数：业务口径待确认，暂不产出，输出 NULL',
    hour_dog_rate DECIMAL(19,4) COMMENT '小时舔狗渗透率：业务口径待确认，暂不产出，输出 NULL',
    retention_d1_uv BIGINT COMMENT 'D1 留存人数：新用户行 = 新用户 cohort、老用户行 = 老用户 cohort、ALL 行 = 全部活跃 cohort 中 cohort 日 + 1 当天有 app_launch 的去重 ssid 数；未观察为 NULL',
    retention_d1_rate DECIMAL(19,4) COMMENT 'D1 留存率：D1 留存人数除以本行 dau（新用户/老用户/ALL 各自 cohort 人数），分母为 0 或未观察时为 NULL',
    retention_d3_uv BIGINT COMMENT 'D3 留存人数：新用户行 = 新用户 cohort、老用户行 = 老用户 cohort、ALL 行 = 全部活跃 cohort 中 cohort 日 + 3 当天有 app_launch 的去重 ssid 数；未观察为 NULL',
    retention_d3_rate DECIMAL(19,4) COMMENT 'D3 留存率：D3 留存人数除以本行 dau（新用户/老用户/ALL 各自 cohort 人数），分母为 0 或未观察时为 NULL',
    retention_d7_uv BIGINT COMMENT 'D7 留存人数：新用户行 = 新用户 cohort、老用户行 = 老用户 cohort、ALL 行 = 全部活跃 cohort 中 cohort 日 + 7 当天有 app_launch 的去重 ssid 数；未观察为 NULL',
    retention_d7_rate DECIMAL(19,4) COMMENT 'D7 留存率：D7 留存人数除以本行 dau（新用户/老用户/ALL 各自 cohort 人数），分母为 0 或未观察时为 NULL'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='男端业务指标与留存看板日报') LIFECYCLE 36500;
