-- dim_pub_app_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dim_pub_app_df(
    app_id BIGINT COMMENT 'app_id；1~68 整数',
    app_name STRING COMMENT 'app_name；（全小写）',
    platform STRING COMMENT 'ios / android；实测只有 ios（46 行）/ android（22 行）',
    byteplus_id STRING COMMENT 'BytePlus AppId，无配置为 null；实测 41/68 个 App 有值（38 个去重 AppId，3 对 iOS/Android 共用同一个）；映射节',
    app_package STRING COMMENT '应用商店标识：Android 为包名，iOS 为 id + Apple 数字 ID；无配置为 null'
)
PARTITIONED BY (
    pt STRING COMMENT '快照日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='全集团 App 维表：把各业务表里的 app_id（数字编码）翻译成 app_name 和 platform。 凡是要「按 App 看」的分析，基本都要 join 这张表。') LIFECYCLE 36500;
