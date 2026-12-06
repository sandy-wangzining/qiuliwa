-- dws_ab_user_behavior_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dws_ab_user_behavior_di(
    experiment_id BIGINT COMMENT '实验 ID',
    user_id BIGINT COMMENT '用户 ID（PG user_id / 事件 user_unique_id 转 bigint）',
    app_id BIGINT COMMENT 'App 编号，同 dwd_ab_enrollment_di.app_id',
    group_id BIGINT COMMENT '分组 ID',
    launch_count BIGINT COMMENT 'app_launch 次数',
    msg_send_count BIGINT COMMENT '发消息条数',
    msg_receive_count BIGINT COMMENT '收消息条数',
    chat_round_count BIGINT COMMENT '对话轮数',
    new_chat_target_count BIGINT COMMENT '当天首次出现的聊天对象数',
    session_duration_sec DECIMAL(19,4) COMMENT '使用时长，秒，单次上限 10800',
    pay_count BIGINT COMMENT '支付成功笔数',
    pay_amount DECIMAL(19,4) COMMENT '付费金额，美元',
    dtc_pay_amount DECIMAL(19,4) COMMENT '三方支付金额，美元',
    like_count BIGINT COMMENT '右滑次数',
    pwa_like_count BIGINT COMMENT 'pwa 卡片右滑次数',
    dh_like_count BIGINT COMMENT 'dh 卡片右滑次数',
    pwa_swipe_count BIGINT COMMENT 'pwa 卡片划卡次数',
    dh_swipe_count BIGINT COMMENT 'dh 卡片划卡次数',
    swipe_count BIGINT COMMENT '划卡次数',
    call_duration_sec DECIMAL(19,4) COMMENT '视频通话时长，秒，单次上限 3600',
    block_flag TINYINT COMMENT '当天是否拉黑过',
    report_flag TINYINT COMMENT '当天是否举报过',
    d1_retain_flag TINYINT COMMENT '24-48h 内是否 app_launch',
    d3_retain_flag TINYINT COMMENT '72-96h 内是否 app_launch',
    d7_retain_flag TINYINT COMMENT '168-192h 内是否 app_launch',
    d1_chat_flag TINYINT COMMENT '24-48h 内是否发过消息',
    updated_time STRING COMMENT '本行最后更新时间，美东 yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '美东日期 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='AB实验用户日行为宽表（稀疏，只存当天有行为的用户）') LIFECYCLE 36500;
