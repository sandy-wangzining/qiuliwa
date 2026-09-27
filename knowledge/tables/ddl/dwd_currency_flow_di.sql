-- dwd_currency_flow_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_currency_flow_di(
    id BIGINT COMMENT '流水 ID',
    from_user_id BIGINT COMMENT '支出用户 ID',
    to_user_id BIGINT COMMENT '收入用户 ID',
    `type` STRING COMMENT '货币变更类型',
    op_type TINYINT COMMENT '操作类型：1=增加，2=减少',
    coin_value BIGINT COMMENT '金币变动数量',
    left_coin BIGINT COMMENT '金币余额',
    ext STRING COMMENT '扩展信息',
    created_at STRING COMMENT '创建时间（源值），格式 yyyy-MM-dd HH:mm:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '源日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='货币流水表') LIFECYCLE 36500;
