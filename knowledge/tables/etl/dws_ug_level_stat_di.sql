-- dws_ug_level_stat_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-16 20:32:53
--********************************************************************--

with level_detail as (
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
    FROM sitindw.dim_ug_promotion_detail_df
    WHERE pt = MAX_PT('sitindw.dim_ug_promotion_detail_df')
)

,raw_purchase_record as (
    select
        source -- 广告渠道
        ,CASE
            WHEN TOLOWER(source) rlike 'facebook' THEN 'Facebook'
            WHEN TOLOWER(source) rlike 'google' THEN 'Google'
            WHEN TOLOWER(source) rlike 'tiktok' THEN 'TikTok'
            ELSE NULL
        end as channel
        ,app_id
        ,push_time -- 事件推送时间(美东时间)
        ,nvl(revenue, 0) revenue
        ,currency
        ,event_time -- 事件时间（美东时区）
        ,install_time -- 安装时间（美东时区）
        ,TO_CHAR(
            FROM_UTC_TIMESTAMP(
                TO_UTC_TIMESTAMP(
                    TO_DATE(split(install_time, '\\.')[0], 'yyyy-MM-dd HH:mi:ss'),
                    'America/New_York'
                ),
                'Asia/Shanghai'
            ),
            'yyyyMMdd'
        ) install_pt
        ,if(DATEDIFF(
            to_date(split(push_time, '\\.')[0], 'yyyy-mm-dd hh:mi:ss'),
            to_date(split(install_time, '\\.')[0], 'yyyy-mm-dd hh:mi:ss'),
            'hour'
        ) < 24,'是','否') is_new -- 是否新用户付费（安装时间与付费时间间隔小于24小时）
        ,user_id -- 用户ID
        ,if(LENGTH(trim(nvl(campaign, ''))) > 1,campaign,null) campaign -- 投放计划名称
        ,if(LENGTH(trim(nvl(ad_id, ''))) > 1,ad_id,null) ad_id -- 广告ID
        ,if(LENGTH(trim(nvl(GET_JSON_OBJECT(payload, '$.af_ad'), ''))) > 1,GET_JSON_OBJECT(payload, '$.af_ad'),null) ad_name -- 广告名称
        ,if(LENGTH(trim(nvl(adset_id, ''))) > 1,adset_id,null) adset_id -- 广告组ID
        ,if(LENGTH(trim(nvl(adset, ''))) > 1,adset,null) adset_name -- 广告组名称
        ,payload af_payload -- 事件自定义参数
        ,TO_CHAR(
            FROM_UTC_TIMESTAMP(
                TO_UTC_TIMESTAMP(
                    TO_DATE(push_time, 'yyyy-MM-dd HH:mi:ss'),
                    'America/New_York'
                ),
                'Asia/Shanghai'
            ),
            'yyyyMMdd'
        ) pt
    from sitindw.dwd_appsflyer_event_di
    where pt >= TO_CHAR(DATE_SUB(TO_DATE('${bizdate}', 'yyyyMMdd'), 1), 'yyyyMMdd')
    and TOLOWER(event_name) like '%af_purchase'
    and TOLOWER(nvl(source, '')) <> 'organic' -- 剔除自然渠道
)

,purchase_detail as (
    select
        purchase_info.channel channel
        ,purchase_info.app_id app_id
        ,purchase_info.revenue revenue
        ,purchase_info.currency currency
        ,purchase_info.install_pt install_pt
        ,purchase_info.is_new is_new -- 是否新用户付费（安装时间与付费时间间隔小于24小时）
        ,purchase_info.user_id user_id -- 用户ID

        ,purchase_info.ad_id ad_id -- 广告ID
        ,coalesce(
            ad_level_detail.ad_name
            ,purchase_info.ad_name
        ) ad_name -- 广告名称

        ,coalesce(
            ad_level_detail.adset_id
            ,adset_level_detail.adset_id
            ,purchase_info.adset_id
        ) adset_id -- 广告组ID
        ,coalesce(
            ad_level_detail.adset_name
            ,adset_level_detail.adset_name
            ,purchase_info.adset_name
        ) adset_name -- 广告组名称

        ,coalesce(
            ad_level_detail.campaign_id
            ,adset_level_detail.campaign_id
        ) campaign_id -- 投放计划ID
        ,coalesce(
            ad_level_detail.campaign_name
            ,adset_level_detail.campaign_name
            ,purchase_info.campaign
        ) campaign_name -- 投放计划名称

        ,coalesce(
            ad_level_detail.account_id
            ,adset_level_detail.account_id
        ) account_id -- 账号ID
        ,coalesce(
            ad_level_detail.account_name
            ,adset_level_detail.account_name
        ) account_name -- 账号名称
        ,purchase_info.af_payload af_payload -- 事件自定义参数
        ,purchase_info.pt pt
    from
        (
            select
                source -- 广告渠道
                ,channel
                ,app_id
                ,revenue
                ,currency
                ,event_time -- 事件时间（美东时区）
                ,install_time -- 安装时间（美东时区）
                ,install_pt
                ,is_new -- 是否新用户付费（安装时间与付费时间间隔小于24小时）
                ,user_id -- 用户ID
                ,campaign -- 投放计划名称
                ,ad_id -- 广告ID
                ,ad_name -- 广告名称
                ,adset_id -- 广告组ID
                ,adset_name -- 广告组名称
                ,af_payload -- 事件自定义参数
                ,pt
            from raw_purchase_record
            where pt >= '${bizdate}'
        ) purchase_info

        left join

        level_detail ad_level_detail
        on purchase_info.channel = ad_level_detail.channel
        and purchase_info.ad_id = ad_level_detail.ad_id

        left join

        (
            select
                channel -- 投放渠道：Facebook / Google / TikTok
                ,account_id -- 账号ID
                ,account_name -- 账号名称
                ,campaign_id -- 投放计划ID
                ,campaign_name -- 投放计划名称
                ,adset_id -- 广告组ID
                ,adset_name -- 广告组名称
            from level_detail
            group by
                channel -- 投放渠道：Facebook / Google / TikTok
                ,account_id -- 账号ID
                ,account_name -- 账号名称
                ,campaign_id -- 投放计划ID
                ,campaign_name -- 投放计划名称
                ,adset_id -- 广告组ID
                ,adset_name -- 广告组名称
        ) adset_level_detail
        on purchase_info.channel = adset_level_detail.channel
        and purchase_info.adset_id = adset_level_detail.adset_id
)

,purchase_stat as (
    select
        pt
        ,channel
        ,'ad' level
        ,ad_id level_id
        ,sum(revenue) revenue
    from purchase_detail
    group by
        pt
        ,channel
        ,ad_id

    union all

    select
        pt
        ,channel
        ,'adset' level
        ,adset_id level_id
        ,sum(revenue) revenue
    from purchase_detail
    group by
        pt
        ,channel
        ,adset_id

    union all

    select
        pt
        ,channel
        ,'campaign' level
        ,campaign_id level_id
        ,sum(revenue) revenue
    from purchase_detail
    group by
        pt
        ,channel
        ,campaign_id

    union all

    select
        pt
        ,channel
        ,'account' level
        ,account_id level_id
        ,sum(revenue) revenue
    from purchase_detail
    group by
        pt
        ,channel
        ,account_id
)

,new_purchase_stat as (
    select
        install_pt pt
        ,channel
        ,'ad' level
        ,ad_id level_id
        ,sum(revenue) revenue
    from purchase_detail
    where is_new = '是'
    and install_pt >= '${bizdate}'
    group by
        install_pt
        ,channel
        ,ad_id

    union all

    select
        install_pt pt
        ,channel
        ,'adset' level
        ,adset_id level_id
        ,sum(revenue) revenue
    from purchase_detail
    where is_new = '是'
    and install_pt >= '${bizdate}'
    group by
        install_pt
        ,channel
        ,adset_id

    union all

    select
        install_pt pt
        ,channel
        ,'campaign' level
        ,campaign_id level_id
        ,sum(revenue) revenue
    from purchase_detail
    where is_new = '是'
    and install_pt >= '${bizdate}'
    group by
        install_pt
        ,channel
        ,campaign_id

    union all

    select
        install_pt pt
        ,channel
        ,'account' level
        ,account_id level_id
        ,sum(revenue) revenue
    from purchase_detail
    where is_new = '是'
    and install_pt >= '${bizdate}'
    group by
        install_pt
        ,channel
        ,account_id
)

,ug_level_detail as (
    SELECT
        CASE LOWER(channel)
            WHEN 'facebook' THEN 'Facebook'
            WHEN 'google'   THEN 'Google'
            WHEN 'tiktok'   THEN 'TikTok'
            ELSE channel
        END channel -- 投放渠道：Facebook / Google / TikTok（xmp 侧为小写，与 AF/dim 侧统一为首字母大写）
        ,'ad' level -- 层级。Facebook：account / campaign / adset / ad；TikTok、Google：account / campaign / adgroup / ad
        ,ad_id level_id -- 本层对象官方 ID，取 $.id
        ,ad_name level_name -- 本层对象官方名称，取 $.name
        ,currency -- 消耗币种，一般为 USD；仅账户层有值。spend 是这个币种，未做汇率换算
        ,spend -- 买量花费，账户币种（一般为 USD，未做汇率换算）；对账和 ROI 用这个。Google 已从 cost_micros/1e6 换算。不要用 budget 当花费
        ,impressions -- 展示次数（曝光）
        ,clicks -- 点击次数
        ,ctr -- 点击率（%）
        ,cpc -- 单次点击成本
        ,cpm -- 千次展示成本
        ,installs -- 安装数，脚本按渠道挑一个：Facebook 优先 mobile_app_install 否则 omni；TikTok 优先 app_install 否则 skan；Google 为 DOWNLOAD 类别转化。insights 为 null 时为 0。不要和 conversions 相加
        ,conversions -- 平台主转化次数，不一定是安装。TikTok：insights.conversion；Google：insights.conversions（可能带小数）；Facebook 无对应字段为空。不要和 installs 相加
        ,purchase_cnt -- 付费次数，不是金额。Facebook：App 付费 fb_mobile_purchase；TikTok：insights.purchase；Google 无单独付费次数为空
        ,purchase_value -- 付费金额，不是买量花费。Facebook：App 付费金额；TikTok：total_purchase_value；Google 无单独付费金额为空。ROAS 用付费金额/spend
        ,pt
    FROM    sitindw.dwd_traffic_xmp_ad_di
    WHERE   pt >= '${bizdate}'

    union all

    SELECT
        CASE LOWER(channel)
            WHEN 'facebook' THEN 'Facebook'
            WHEN 'google'   THEN 'Google'
            WHEN 'tiktok'   THEN 'TikTok'
            ELSE channel
        END channel -- 投放渠道：Facebook / Google / TikTok（xmp 侧为小写，与 AF/dim 侧统一为首字母大写）
        ,'adset' level -- 层级。Facebook：account / campaign / adset / ad；TikTok、Google：account / campaign / adgroup / ad
        ,adset_id level_id -- 本层对象官方 ID，取 $.id
        ,adset_name level_name -- 本层对象官方名称，取 $.name
        ,currency -- 消耗币种，一般为 USD；仅账户层有值。spend 是这个币种，未做汇率换算
        ,spend -- 买量花费，账户币种（一般为 USD，未做汇率换算）；对账和 ROI 用这个。Google 已从 cost_micros/1e6 换算。不要用 budget 当花费
        ,impressions -- 展示次数（曝光）
        ,clicks -- 点击次数
        ,ctr -- 点击率（%）
        ,cpc -- 单次点击成本
        ,cpm -- 千次展示成本
        ,installs -- 安装数，脚本按渠道挑一个：Facebook 优先 mobile_app_install 否则 omni；TikTok 优先 app_install 否则 skan；Google 为 DOWNLOAD 类别转化。insights 为 null 时为 0。不要和 conversions 相加
        ,conversions -- 平台主转化次数，不一定是安装。TikTok：insights.conversion；Google：insights.conversions（可能带小数）；Facebook 无对应字段为空。不要和 installs 相加
        ,purchase_cnt -- 付费次数，不是金额。Facebook：App 付费 fb_mobile_purchase；TikTok：insights.purchase；Google 无单独付费次数为空
        ,purchase_value -- 付费金额，不是买量花费。Facebook：App 付费金额；TikTok：total_purchase_value；Google 无单独付费金额为空。ROAS 用付费金额/spend
        ,pt
    FROM    sitindw.dwd_traffic_xmp_adset_di
    WHERE   pt >= '${bizdate}'

    union all

    SELECT
        CASE LOWER(channel)
            WHEN 'facebook' THEN 'Facebook'
            WHEN 'google'   THEN 'Google'
            WHEN 'tiktok'   THEN 'TikTok'
            ELSE channel
        END channel -- 投放渠道：Facebook / Google / TikTok（xmp 侧为小写，与 AF/dim 侧统一为首字母大写）
        ,'campaign' level -- 层级。Facebook：account / campaign / adset / ad；TikTok、Google：account / campaign / adgroup / ad
        ,campaign_id level_id -- 本层对象官方 ID，取 $.id
        ,campaign_name level_name -- 本层对象官方名称，取 $.name
        ,currency -- 消耗币种，一般为 USD；仅账户层有值。spend 是这个币种，未做汇率换算
        ,spend -- 买量花费，账户币种（一般为 USD，未做汇率换算）；对账和 ROI 用这个。Google 已从 cost_micros/1e6 换算。不要用 budget 当花费
        ,impressions -- 展示次数（曝光）
        ,clicks -- 点击次数
        ,ctr -- 点击率（%）
        ,cpc -- 单次点击成本
        ,cpm -- 千次展示成本
        ,installs -- 安装数，脚本按渠道挑一个：Facebook 优先 mobile_app_install 否则 omni；TikTok 优先 app_install 否则 skan；Google 为 DOWNLOAD 类别转化。insights 为 null 时为 0。不要和 conversions 相加
        ,conversions -- 平台主转化次数，不一定是安装。TikTok：insights.conversion；Google：insights.conversions（可能带小数）；Facebook 无对应字段为空。不要和 installs 相加
        ,purchase_cnt -- 付费次数，不是金额。Facebook：App 付费 fb_mobile_purchase；TikTok：insights.purchase；Google 无单独付费次数为空
        ,purchase_value -- 付费金额，不是买量花费。Facebook：App 付费金额；TikTok：total_purchase_value；Google 无单独付费金额为空。ROAS 用付费金额/spend
        ,pt
    FROM    sitindw.dwd_traffic_xmp_campaign_di
    WHERE   pt >= '${bizdate}'
)

INSERT OVERWRITE TABLE dws_ug_level_stat_di PARTITION (pt)
select
    ug_level_detail.channel channel
    ,ug_level_detail.level level
    ,ug_level_detail.level_id level_id
    ,ug_level_detail.level_name level_name
    ,ug_level_detail.currency currency
    ,null status
    ,null status_name
    ,double(ug_level_detail.spend) spend
    ,ug_level_detail.impressions impressions
    ,ug_level_detail.clicks clicks
    ,double(ug_level_detail.ctr) ctr
    ,double(ug_level_detail.cpc) cpc
    ,double(ug_level_detail.cpm) cpm
    ,ug_level_detail.installs installs
    ,double(nvl(ug_level_detail.conversions,0)) conversions
    ,nvl(ug_level_detail.purchase_cnt,0) purchase_cnt
    ,double(nvl(ug_level_detail.purchase_value,0)) purchase_value
    ,double(nvl(purchase_stat.revenue, 0)) revenue
    ,double(if(ug_level_detail.spend > 0,round(purchase_stat.revenue / ug_level_detail.spend, 4),null)) roas
    ,double(nvl(new_purchase_stat.revenue, 0)) new_revenue
    ,ug_level_detail.pt pt
from
    ug_level_detail

    left join

    purchase_stat
    on ug_level_detail.pt = purchase_stat.pt
    and ug_level_detail.channel = purchase_stat.channel
    and ug_level_detail.level = purchase_stat.level
    and ug_level_detail.level_id = purchase_stat.level_id

    left join

    new_purchase_stat
    on ug_level_detail.pt = new_purchase_stat.pt
    and ug_level_detail.channel = new_purchase_stat.channel
    and ug_level_detail.level = new_purchase_stat.level
    and ug_level_detail.level_id = new_purchase_stat.level_id
where nvl(ug_level_detail.spend, 0) > 0
or nvl(purchase_stat.revenue, 0) > 0
;