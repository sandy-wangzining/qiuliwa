-- dim_pub_app_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dim_pub_app_df(
    app_id BIGINT COMMENT 'app_id',
    app_name STRING COMMENT 'app_name',
    platform STRING COMMENT 'ios/android'
)
PARTITIONED BY (
    pt STRING COMMENT '快照日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='appid映射维表全量快照') LIFECYCLE 36500;
