-- dim_user_device_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dim_user_device_df(
    user_id STRING COMMENT 'BytePlus 应用账号（user_unique_id；数字 ID、UUID 或应用账号）',
    device_id STRING COMMENT '设备 ID（user.device_id；可为空，但 device_id 和 bd_did 至少一个非空）',
    bd_did STRING COMMENT 'BytePlus 设备 ID（header.custom.bd_did；可为空）',
    create_time STRING COMMENT '用户-设备首次出现时间（最早 server_time，美东时间 yyyy-MM-dd HH:mi:ss）'
)
PARTITIONED BY (
    pt STRING COMMENT '快照日期 yyyyMMdd（美东）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='BytePlus 用户-设备维表：一行一个 user_id + device_id + bd_did 组合，用于同设备用户关联') LIFECYCLE 36500;
