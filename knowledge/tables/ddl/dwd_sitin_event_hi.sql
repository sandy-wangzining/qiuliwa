-- dwd_sitin_event_hi
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_sitin_event_hi(
    kafka_partition BIGINT COMMENT 'Kafka 分区号',
    kafka_offset BIGINT COMMENT '分区内偏移量',
    ingest_ms BIGINT COMMENT '入库时间戳毫秒',
    trace_id STRING COMMENT '链路追踪 ID',
    track_id BIGINT COMMENT '埋点 SDK track_id，含负值不可当唯一键',
    event STRING COMMENT '事件名',
    event_type STRING COMMENT '埋点类型',
    distinct_id STRING COMMENT '埋点用户标识',
    event_time TIMESTAMP COMMENT '事件发生时间，美东墙上时间',
    event_time_ms BIGINT COMMENT '事件发生时间毫秒戳',
    ingest_lag_ms BIGINT COMMENT '入库延迟毫秒',
    event_hour_bj STRING COMMENT '事件发生时刻的北京小时 yyyyMMddHH',
    lib_name STRING COMMENT 'SDK 类型',
    lib_method STRING COMMENT '埋点方式',
    lib_version STRING COMMENT 'SDK 版本',
    lib_detail STRING COMMENT 'SDK 埋点位置',
    is_login_id BOOLEAN COMMENT '是否登录态上报',
    `properties` STRING COMMENT '事件属性 JSON 原文',
    headers STRING COMMENT 'Kafka 消息头原文',
    raw_value STRING COMMENT '整条消息体原文'
)
PARTITIONED BY (
    pt STRING COMMENT '分区字段，美东事件小时 yyyyMMddHH'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='SITIN 埋点实时明细（公共字段解析）：一条 Kafka 消息 = 一行，分区为美东事件小时 yyyyMMddHH') LIFECYCLE 36500;
