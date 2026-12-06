-- dwd_traffic_af_event_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_traffic_af_event_di(
    `source` STRING COMMENT 'AF media_source / Adjust network；与 media_source 同值',
    app_id STRING COMMENT '应用 ID：AF 为 bundle_id/app_id，Adjust 为数字 app_id',
    event_name STRING COMMENT '事件名，如 af_purchase、ad_purchase、af_complete_registration',
    event_time STRING COMMENT '事件时间原值：AF 为 UTC 字符串，Adjust 为 unix 秒；pt 分区另按美东事件日',
    revenue DECIMAL(19,4) COMMENT 'USD 收入',
    currency STRING COMMENT '金额币种，当前基本为 USD',
    campaign STRING COMMENT '投放计划名称',
    media_source STRING COMMENT '媒体源，与 source 同值',
    ad_id STRING COMMENT '广告 ID：AF af_ad_id；Adjust 为空，ID 在 payload.adgroup',
    adset STRING COMMENT '广告组名称：AF af_adset；Adjust 为空，广告组在 payload.adgroup',
    country STRING COMMENT '国家/地区代码：AF 通常为空，Adjust 有 country',
    device_id STRING COMMENT '广告标识：AF advertising_id/idfa；Adjust advertising_id',
    install_time STRING COMMENT '安装时间原值：AF UTC 字符串，Adjust unix 秒',
    is_retargeting BIGINT COMMENT '是否再营销：1 是，0 否',
    payload STRING COMMENT '原始参数 JSON；click 等未展开字段从这里取',
    created_at STRING COMMENT '回传入队时间，北京时间 yyyy-MM-dd HH:mm:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '事件日期（America/New_York）yyyyMMdd；只由 event_time 转换，event_time 为空的行不进入'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='AF/Adjust 回传事件；与 PG records_YYYYMM 的 16 个业务字段一致；pt=事件时间美东日；event_time 为空的行不进入') LIFECYCLE 36500;
