-- dwd_sitin_obs_event_hi
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_sitin_obs_event_hi(
    ts TIMESTAMP,
    trace_id STRING,
    span_id STRING,
    parent_span_id STRING,
    ingested_at TIMESTAMP,
    event_version BIGINT,
    service STRING,
    env STRING,
    kind STRING,
    name STRING,
    phase STRING,
    outcome STRING,
    duration_ms BIGINT,
    error_class STRING,
    error_msg STRING,
    attributes STRING
)
PARTITIONED BY (
    pt STRING COMMENT '美东小时 yyyyMMddHH（由 ts 换算）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='observability events 当前态（一 span 一行），按事件时间 ts 的美东小时分区') LIFECYCLE 36500;
