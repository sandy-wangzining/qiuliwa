-- dim_ug_promotion_detail_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-15 16:31:59
--********************************************************************--

with ad_detail as (
    SELECT 
        channel -- 投放渠道：Facebook / Google / TikTok
        ,ad_id -- 广告ID
        ,ad_name-- 广告名称
        ,account_id
        ,account_name
        ,campaign_id
        ,campaign_name
        ,adset_id
        ,adset_name
        ,promoted_app_id
        ,app_package
        ,app_store
        ,app_store_url
        ,payload
        ,pt
    FROM 
        (
            SELECT  
                channel -- 投放渠道：Facebook / Google / TikTok
                ,level_id ad_id -- 广告ID
                ,level_name ad_name-- 广告名称
                ,GET_JSON_OBJECT(payload, '$.account_id') account_id
                ,GET_JSON_OBJECT(payload, '$.account_name') account_name
                ,GET_JSON_OBJECT(payload, '$.campaign_id') campaign_id
                ,GET_JSON_OBJECT(payload, '$.campaign_name') campaign_name
                ,COALESCE(
                    GET_JSON_OBJECT(payload, '$.adset_id')
                    ,GET_JSON_OBJECT(payload, '$.adgroup_id')
                ) adset_id
                ,COALESCE(
                    GET_JSON_OBJECT(payload, '$.adset_name')
                    ,GET_JSON_OBJECT(payload, '$.adgroup_name')
                ) adset_name
                ,GET_JSON_OBJECT(payload, '$.promoted_app_id') promoted_app_id
                ,GET_JSON_OBJECT(payload, '$.app_package') app_package
                ,GET_JSON_OBJECT(payload, '$.app_store') app_store
                ,GET_JSON_OBJECT(payload, '$.app_store_url') app_store_url
                ,payload
                ,pt
                ,row_number() over(
                    partition by
                        channel -- 投放渠道：Facebook / Google / TikTok
                        ,GET_JSON_OBJECT(payload, '$.account_id')
                        ,GET_JSON_OBJECT(payload, '$.campaign_id')
                        ,COALESCE(
                            GET_JSON_OBJECT(payload, '$.adset_id')
                            ,GET_JSON_OBJECT(payload, '$.adgroup_id')
                        )
                        ,level -- 层级。Facebook：account / campaign / adset / ad；TikTok、Google：account / campaign / adgroup / ad
                        ,level_id -- 本层对象官方 ID，取 $.id
                    ORDER BY 
                        pt desc
                ) rk
            FROM    sitindw.dwd_ug_ad_data_di
            WHERE   pt <= MAX_PT('sitindw.dwd_ug_ad_data_di')
            and     level = 'ad'
        ) rk_detail
    WHERE rk = 1
)

,account_detail as (
    SELECT 
        channel -- 投放渠道：Facebook / Google / TikTok
        ,account_id
        ,account_name
    FROM 
        (
            SELECT  
                channel -- 投放渠道：Facebook / Google / TikTok
                ,account_id
                ,account_name
                ,ROW_NUMBER() OVER(
                    PARTITION BY 
                        channel -- 投放渠道：Facebook / Google / TikTok
                        ,account_id
                    ORDER BY 
                        pt desc
                        ,account_name
                ) rk
            FROM    ad_detail
        ) account_rk_detail
    WHERE rk = 1
)

,campaign_detail as (
    SELECT 
        channel -- 投放渠道：Facebook / Google / TikTok
        ,account_id
        ,campaign_id
        ,campaign_name
    FROM 
        (
            SELECT  
                channel -- 投放渠道：Facebook / Google / TikTok
                ,account_id
                ,campaign_id
                ,campaign_name
                ,ROW_NUMBER() OVER(
                    PARTITION BY 
                        channel -- 投放渠道：Facebook / Google / TikTok
                        ,account_id
                        ,campaign_id
                    ORDER BY 
                        pt desc
                        ,campaign_name
                ) rk
            FROM    ad_detail
        ) campaign_rk_detail
    WHERE rk = 1
)

,ad_set_detail as (
    SELECT 
        channel -- 投放渠道：Facebook / Google / TikTok
        ,account_id
        ,campaign_id
        ,campaign_name
        ,adset_id
        ,adset_name
    FROM 
        (
            SELECT  
                channel -- 投放渠道：Facebook / Google / TikTok
                ,account_id
                ,campaign_id
                ,campaign_name
                ,adset_id
                ,adset_name
                ,ROW_NUMBER() OVER(
                    PARTITION BY 
                        channel -- 投放渠道：Facebook / Google / TikTok
                        ,account_id
                        ,campaign_id
                        ,adset_id
                    ORDER BY 
                        pt desc
                        ,adset_name
                ) rk
            FROM    ad_detail
        ) campaign_rk_detail
    WHERE rk = 1
)

INSERT OVERWRITE TABLE dim_ug_promotion_detail_df partition (pt = '${bizdate}')
SELECT  
    ad_detail.channel channel -- 投放渠道：Facebook / Google / TikTok
    ,ad_id -- 广告ID
    ,ad_name-- 广告名称
    ,ad_detail.account_id account_id -- 账号ID
    ,account_detail.account_name account_name -- 账号名称
    ,ad_detail.campaign_id campaign_id -- 投放计划ID
    ,campaign_detail.campaign_name campaign_name -- 投放计划名称
    ,ad_detail.adset_id adset_id -- 广告组ID
    ,ad_set_detail.adset_name adset_name -- 广告组名称
    ,promoted_app_id
    ,app_package -- 应用包名
    ,app_store -- 应用市场
    ,app_store_url -- 应用市场链接
FROM    
    ad_detail

    left join

    account_detail
    ON ad_detail.channel = account_detail.channel
    AND ad_detail.account_id = account_detail.account_id

    left join

    campaign_detail
    ON ad_detail.channel = campaign_detail.channel
    AND ad_detail.account_id = campaign_detail.account_id
    AND ad_detail.campaign_id = campaign_detail.campaign_id

    left join

    ad_set_detail
    ON ad_detail.channel = ad_set_detail.channel
    AND ad_detail.account_id = ad_set_detail.account_id
    AND ad_detail.campaign_id = ad_set_detail.campaign_id
    AND ad_detail.adset_id = ad_set_detail.adset_id
;
