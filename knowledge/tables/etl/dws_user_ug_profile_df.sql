-- dws_user_ug_profile_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-15 16:10:51
--********************************************************************--

with dim_ad_detail as (
    SELECT  
        channel -- 投放渠道：Facebook / Google / TikTok
        ,ad_id -- 广告ID
        ,ad_name-- 广告名称
        ,account_id -- 账号ID
        ,account_name -- 账号名称
        ,campaign_id -- 投放计划ID
        ,campaign_name -- 投放计划名称
        ,adset_id -- 广告组ID
        ,adset_name -- 广告组名称
        ,promoted_app_id
        ,app_package -- 应用包名
        ,app_store -- 应用市场
        ,app_store_url -- 应用市场链接
    FROM sitindw.dim_ug_promotion_detail_df 
    WHERE pt = MAX_PT('sitindw.dim_ug_promotion_detail_df')
)

,dim_ad_set_detail as (
    select
        channel -- 投放渠道：Facebook / Google / TikTok
        ,account_id -- 账号ID
        ,account_name -- 账号名称
        ,campaign_id -- 投放计划ID
        ,campaign_name -- 投放计划名称
        ,adset_id -- 广告组ID
        ,adset_name -- 广告组名称
        ,max(promoted_app_id) promoted_app_id
        ,max(app_package) app_package -- 应用包名
        ,max(app_store) app_store -- 应用市场
        ,max(app_store_url) app_store_url -- 应用市场链接
    from dim_ad_detail
    GROUP BY
        channel -- 投放渠道：Facebook / Google / TikTok
        ,account_id -- 账号ID
        ,account_name -- 账号名称
        ,campaign_id -- 投放计划ID
        ,campaign_name -- 投放计划名称
        ,adset_id -- 广告组ID
        ,adset_name -- 广告组名称
)

,af_attr_detail as (
    SELECT 
        user_id, -- 用户ID
        channel, -- 广告渠道
        app_id,
        push_time, -- 事件推送时间(美东时间)
        campaign, -- 投放计划名称
        ad_id, -- 广告ID
        ad_name, -- 广告名称
        adset, -- 广告组名称
        install_time, -- 安装时间（美东时区）
        af_payload, -- appflyer事件自定义参数
        adset_id, -- 广告组ID
        event_time -- 事件时间（美东时区）
    FROM 
        (
            select
                source, -- 广告渠道
                CASE 
                    WHEN TOLOWER(source) rlike 'facebook' THEN 'Facebook'
                    WHEN TOLOWER(source) rlike 'google' THEN 'Google'
                    WHEN TOLOWER(source) rlike 'tiktok' THEN 'TikTok'
                    ELSE NULL
                end channel,
                app_id,
                push_time, -- 事件推送时间(美东时间)
                if(LENGTH(trim(nvl(campaign, ''))) > 1,campaign,null) campaign, -- 投放计划名称
                if(LENGTH(trim(nvl(ad_id, ''))) > 1,ad_id,null) ad_id, -- 广告ID
                if(LENGTH(trim(nvl(GET_JSON_OBJECT(payload, '$.af_ad'), ''))) > 1,GET_JSON_OBJECT(payload, '$.af_ad'),null) ad_name, -- 广告名称
                install_time, -- 安装时间（美东时区）
                payload af_payload, -- 事件自定义参数
                user_id, -- 用户ID
                if(LENGTH(trim(nvl(adset_id, ''))) > 1,adset_id,null) adset_id, -- 广告组ID
                if(LENGTH(trim(nvl(adset, ''))) > 1,adset,null) adset, -- 广告组名称
                event_time, -- 事件时间（美东时区）
                ROW_NUMBER() OVER(
                    PARTITION BY user_id 
                    ORDER BY push_time desc
                ) attr_rk
            from sitindw.dwd_appsflyer_event_di 
            where pt >= '${bizdate}'
            and user_id is not null
            and TOLOWER(event_name) = 'af_complete_registration' -- 完成注册
            and TOLOWER(nvl(media_source, '')) <> 'organic' -- 剔除自然渠道
        ) attr_detail
    WHERE attr_rk = 1
    and not (ad_id is null and adset_id is null)
)

,user_ug_attr_detail as (
    select
        af_attr_detail.user_id user_id, -- 用户ID
        af_attr_detail.channel channel, -- 广告渠道
        COALESCE(
            dim_ad_detail.account_id,
            dim_ad_set_detail.account_id
        ) account_id, -- 账号ID
        COALESCE(
            dim_ad_detail.account_name,
            dim_ad_set_detail.account_name
        ) account_name, -- 账号名称
        COALESCE(
            dim_ad_detail.campaign_id,
            dim_ad_set_detail.campaign_id
        ) campaign_id, -- 投放计划ID
        COALESCE(
            dim_ad_detail.campaign_name,
            dim_ad_set_detail.campaign_name,
            af_attr_detail.campaign
        ) campaign_name, -- 投放计划名称
        COALESCE(
            af_attr_detail.adset_id,
            dim_ad_detail.adset_id,
            dim_ad_set_detail.adset_id
        ) adset_id, -- 广告组ID
        COALESCE(
            dim_ad_detail.adset_name,
            dim_ad_set_detail.adset_name,
            af_attr_detail.adset
        ) adset_name, -- 广告组名称
        af_attr_detail.ad_id ad_id, -- 广告ID
        COALESCE(
            dim_ad_detail.ad_name
            ,af_attr_detail.ad_name
        ) ad_name, -- 广告名称
        COALESCE(
            dim_ad_detail.promoted_app_id,
            dim_ad_set_detail.promoted_app_id
        ) promoted_app_id,
        COALESCE(
            dim_ad_detail.app_package,
            dim_ad_set_detail.app_package
        ) app_package, -- 应用包名
        COALESCE(
            dim_ad_detail.app_store,
            dim_ad_set_detail.app_store
        ) app_store, -- 应用市场
        COALESCE(
            dim_ad_detail.app_store_url,
            dim_ad_set_detail.app_store_url
        ) app_store_url, -- 应用市场链接
        af_payload, -- appflyer事件自定义参数
        af_attr_detail.event_time attr_time, -- 注册归因事件时间（美东时区）
        af_attr_detail.push_time push_time -- 注册事件推送时间（美东时区）
    from 
        af_attr_detail

        left join

        dim_ad_detail
        on af_attr_detail.channel = dim_ad_detail.channel
        and af_attr_detail.ad_id = dim_ad_detail.ad_id

        left join

        dim_ad_set_detail
        on af_attr_detail.channel = dim_ad_set_detail.channel
        and af_attr_detail.adset_id = dim_ad_set_detail.adset_id
)

,merge_profile as (
    select
        user_id, -- 用户ID
        channel, -- 广告渠道
        account_id, -- 账号ID
        account_name, -- 账号名称
        campaign_id, -- 投放计划ID
        campaign_name, -- 投放计划名称
        adset_id, -- 广告组ID
        adset_name, -- 广告组名称
        ad_id, -- 广告ID
        ad_name, -- 广告名称
        promoted_app_id,
        app_package, -- 应用包名
        app_store, -- 应用市场
        app_store_url, -- 应用市场链接
        af_payload, -- appflyer事件自定义参数
        attr_time, -- 归因事件时间（美东时区）
        push_time, -- 注册事件推送时间（美东时区）
        ROW_NUMBER() OVER(
            PARTITION BY user_id 
            ORDER BY push_time desc
        ) rk
    FROM 
        (
            SELECT
                user_id, -- 用户ID
                channel, -- 广告渠道
                account_id, -- 账号ID
                account_name, -- 账号名称
                campaign_id, -- 投放计划ID
                campaign_name, -- 投放计划名称
                adset_id, -- 广告组ID
                adset_name, -- 广告组名称
                ad_id, -- 广告ID
                ad_name, -- 广告名称
                promoted_app_id,
                app_package, -- 应用包名
                app_store, -- 应用市场
                app_store_url, -- 应用市场链接
                af_payload, -- appflyer事件自定义参数
                attr_time, -- 归因事件时间（美东时区）
                push_time -- 注册事件推送时间（美东时区）
            FROM sitindw.dws_user_ug_profile_df
            WHERE pt = MAX_PT('sitindw.dws_user_ug_profile_df')

            union all

            SELECT
                user_id, -- 用户ID
                channel, -- 广告渠道
                account_id, -- 账号ID
                account_name, -- 账号名称
                campaign_id, -- 投放计划ID
                campaign_name, -- 投放计划名称
                adset_id, -- 广告组ID
                adset_name, -- 广告组名称
                ad_id, -- 广告ID
                ad_name, -- 广告名称
                promoted_app_id,
                app_package, -- 应用包名
                app_store, -- 应用市场
                app_store_url, -- 应用市场链接
                af_payload, -- appflyer事件自定义参数
                attr_time, -- 归因事件时间（美东时区）
                push_time -- 注册事件推送时间（美东时区）
            FROM user_ug_attr_detail
        ) union_detail
)

INSERT OVERWRITE TABLE dws_user_ug_profile_df partition (pt = '${bizdate}')
SELECT
    user_id, -- 用户ID
    channel, -- 广告渠道
    account_id, -- 账号ID
    account_name, -- 账号名称
    campaign_id, -- 投放计划ID
    campaign_name, -- 投放计划名称
    adset_id, -- 广告组ID
    adset_name, -- 广告组名称
    ad_id, -- 广告ID
    ad_name, -- 广告名称
    promoted_app_id,
    app_package, -- 应用包名
    app_store, -- 应用市场
    app_store_url, -- 应用市场链接
    af_payload, -- appflyer事件自定义参数
    attr_time, -- 归因事件时间（美东时区）
    push_time -- 注册事件推送时间（美东时区）
FROM merge_profile
WHERE rk = 1 -- 末次归因
;
