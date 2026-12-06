-- ads_pwa_overview_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_pwa_overview_di(
    face_score_type STRING COMMENT '颜值类型：小美、非小美、ALL 全部',
    register_type STRING COMMENT '注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部',
    active_users BIGINT COMMENT '活跃人数：用户行为日表当日按 user_id 去重的用户数，含在线时长为 0 的用户',
    golive_users BIGINT COMMENT 'Live 总人数：Live 秒数大于 0 的用户数',
    message_income_users BIGINT COMMENT '有消息收入人数：消息收入大于 0 的用户数',
    video_income_users BIGINT COMMENT '有视频收入人数：视频收入大于 0 的用户数',
    real_income DECIMAL(19,4) COMMENT '总收入，美元：视频收入、消息收入与其他创收收入之和',
    video_income DECIMAL(19,4) COMMENT '视频收入，美元',
    message_income DECIMAL(19,4) COMMENT '消息收入，美元',
    valid_call_hours DECIMAL(19,4) COMMENT '通话总时长，小时：有效通话秒数合计除以 3600',
    live_hours DECIMAL(19,4) COMMENT 'Live 总时长，小时：Live 秒数合计除以 3600',
    live_call_hours_ratio DECIMAL(19,4) COMMENT 'Live 时长占用率：通话总时长除以 Live 总时长，分母为 0 时为 NULL',
    video_order_count BIGINT COMMENT '总通话数：PAID、视频通话、时长大于 0 的订单数',
    call_valid_rate DECIMAL(19,4) COMMENT '有效通话占比：有效通话数除以总通话数，分母为 0 时为 NULL',
    paid_call_share_of_orders DECIMAL(19,4) COMMENT '付费通话数占比：付费通话数除以总通话数，分母为 0 时为 NULL',
    active_users_ge15min BIGINT COMMENT '在线时长≥15min活跃人数（DAU）：当日在线秒数合计 ≥ 900 秒的活跃用户数（含边界 15 分钟）'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='PWA 女端经营大盘日报') LIFECYCLE 36500;
