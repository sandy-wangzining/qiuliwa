-- dwd_social_user_block_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_social_user_block_di(
    block_id BIGINT COMMENT '拉黑记录 ID（源 user_block.id），业务主键，唯一',
    blocker_user_id BIGINT COMMENT '拉黑方用户 ID（源 user_id，男方）',
    blocked_user_id BIGINT COMMENT '被拉黑方用户 ID（源 target_id，女方）',
    is_active INT COMMENT '当前是否仍拉黑：1 未解除、0 已解除',
    created_at STRING COMMENT '拉黑时间，美东 yyyy-MM-dd HH:mi:ss',
    deleted_at STRING COMMENT '解除拉黑时间，美东 yyyy-MM-dd HH:mi:ss；未解除为空'
)
PARTITIONED BY (
    pt STRING COMMENT '拉黑日 yyyyMMdd（美东）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='用户拉黑关系表：一行一次拉黑（blocker 拉黑 blocked），按拉黑日分区，近 120 天滚动重写以同步解除状态') LIFECYCLE 36500;
