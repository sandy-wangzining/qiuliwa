-- dwd_appsflyer_event_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_appsflyer_event_di(
    id BIGINT COMMENT '源表主键透传（= ODS id = PG records_YYYYMM.id）；单分区内唯一，不等于 AppsFlyer 事件 ID',
    `source` STRING COMMENT '广告渠道',
    app_id STRING COMMENT '应用 ID（iOS 数字 id 与 Android 包名混存）',
    event_name STRING COMMENT '事件名称',
    push_time STRING COMMENT '事件推送时间(美东时间)',
    revenue DECIMAL(38,18) COMMENT '付费金额',
    currency STRING COMMENT '货币',
    campaign STRING COMMENT '投放计划名称',
    media_source STRING COMMENT '媒体渠道',
    ad_id STRING COMMENT '广告ID',
    adset STRING COMMENT '广告组名称',
    country STRING COMMENT '国家',
    device_id STRING COMMENT '设备ID',
    install_time STRING COMMENT '安装时间（美东时间）',
    is_retargeting BIGINT COMMENT '是否重定向',
    payload STRING COMMENT '自定义参数(json格式)',
    user_id BIGINT COMMENT '用户ID',
    adset_id STRING COMMENT '广告组ID',
    event_time STRING COMMENT '事件时间（美东时间）'
)
PARTITIONED BY (
    pt STRING COMMENT '事件推送日期(美东时间)'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='AffsFlyer回传埋点明细数据') LIFECYCLE 36500;
