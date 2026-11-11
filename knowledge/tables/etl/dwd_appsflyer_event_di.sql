-- dwd_appsflyer_event_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-08-26 20:39:38
--********************************************************************--

with event_detail as (
    SELECT
        id,
        source,
        app_id,
        event_name,
        FROM_UTC_TIMESTAMP(event_time, 'America/New_York') event_time, -- 事件时间（美东时区）
        -- created_at push_time, -- 事件推送时间(北京时间)
        FROM_UTC_TIMESTAMP(
            TO_UTC_TIMESTAMP(created_at, 'Asia/Shanghai'),
            'America/New_York'
        ) push_time, -- 事件推送时间(美东时间)
        revenue,
        currency,
        campaign,
        media_source,
        ad_id,
        adset,
        country,
        device_id,
        FROM_UTC_TIMESTAMP(install_time, 'America/New_York') install_time, -- 安装时间（美东时区）
        is_retargeting,
        payload,
        GET_JSON_OBJECT(payload, '$.af_adset_id') adset_id, -- 广告组ID
        case
            WHEN GET_JSON_OBJECT(GET_JSON_OBJECT(payload, '$.event_value'), '$.user_id') RLIKE '^[1-9]\\d*$'
                then bigint(GET_JSON_OBJECT(GET_JSON_OBJECT(payload, '$.event_value'), '$.user_id'))
            WHEN GET_JSON_OBJECT(GET_JSON_OBJECT(payload, '$.event_value'), '$.af_customer_user_id') RLIKE '^[1-9]\\d*$'
                then bigint(GET_JSON_OBJECT(GET_JSON_OBJECT(payload, '$.event_value'), '$.af_customer_user_id'))
            WHEN GET_JSON_OBJECT(payload, '$.user_id') RLIKE '^[1-9]\\d*$'
                then bigint(GET_JSON_OBJECT(payload, '$.user_id'))
            WHEN GET_JSON_OBJECT(payload, '$.customer_user_id') RLIKE '^[1-9]\\d*$'
                then bigint(GET_JSON_OBJECT(payload, '$.customer_user_id'))
            else null
        end user_id,
        TO_CHAR(
            FROM_UTC_TIMESTAMP(
                TO_UTC_TIMESTAMP(created_at, 'Asia/Shanghai'),
                'America/New_York'
            )
            ,'%Y%m%d'
        ) pt -- 事件推送日期(美东时间)
    FROM sitindw.ods_appsflyer_event_di
    WHERE event_month >= TO_CHAR(DATEADD(TO_DATE('${bizdate}', 'yyyymmdd'), -1, 'mm'), 'yyyymm')
)

insert OVERWRITE TABLE dwd_appsflyer_event_di partition (pt)
SELECT 
    id,
    source, -- 广告渠道
    app_id,
    event_name, -- 事件名
    push_time, -- 事件推送时间(美东时间)
    revenue,
    currency,
    campaign, -- 投放计划名称
    media_source,
    ad_id, -- 广告ID
    adset, -- 广告组名称
    country,
    device_id,
    install_time, -- 安装时间（美东时区）
    is_retargeting,
    payload, -- 事件自定义参数
    user_id, -- 用户ID
    adset_id, -- 广告组ID
    event_time, -- 事件时间（美东时区）
    pt -- 事件推送日期(美东时间)
FROM event_detail
where pt >= TO_CHAR(DATEADD(TO_DATE('${bizdate}', 'yyyymmdd'), -1, 'mm'), 'yyyymm20')
;
