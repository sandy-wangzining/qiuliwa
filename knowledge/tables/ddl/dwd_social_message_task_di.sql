-- dwd_social_message_task_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_social_message_task_di(
    task_id BIGINT COMMENT '任务 ID（活动表 id、归档表 task_id），业务主键，唯一',
    conversation_id STRING COMMENT '所属会话 ID',
    user_id BIGINT COMMENT '任务所属女用户 ID',
    target_user_id BIGINT COMMENT '聊天对方（男）用户 ID',
    task_type STRING COMMENT '任务类型：pending、probe、video_tips、social_auth、rollback',
    `status` STRING COMMENT '风险等级快照（非任务状态）：GREEN、YELLOW、RED、GREEN_AUTO_SENDING',
    probe_type STRING COMMENT '探针类型（probe 专用）：voice、selfie；其它任务为空',
    message_id BIGINT COMMENT '消息中心消息 ID（msgcenter_message_id），用于关联 dwd_sitin_message_hi.message_id；非消息类任务为空',
    trigger_message_id STRING COMMENT '源表触发消息 ID（TIM 口径原值，与 message_id 不是一套 ID）',
    completion_reason STRING COMMENT '任务完成原因：TIMEOUT、AUTO_SENT、ESCALATED、COMPLETED 等；活动任务为空',
    is_archived INT COMMENT '是否已归档：1 已归档（来自 completed 表）、0 活动任务',
    task_created_at STRING COMMENT '任务创建时间，美东 yyyy-MM-dd HH:mi:ss',
    task_completed_at STRING COMMENT '任务完成时间，美东 yyyy-MM-dd HH:mi:ss；活动任务为空'
)
PARTITIONED BY (
    pt STRING COMMENT '任务创建日 yyyyMMdd（美东）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='消息风控任务表：一行一个任务（黄红判定 pending、探针 probe、社交卡授权 social_auth 等），活动与归档合并，按任务创建日分区') LIFECYCLE 36500;
