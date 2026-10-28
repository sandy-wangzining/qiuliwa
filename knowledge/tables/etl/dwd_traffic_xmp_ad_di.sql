-- dwd_traffic_xmp_ad_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：sitindw.ods_traffic_xmp_facebook_ad_json_di、sitindw.ods_traffic_xmp_google_ad_json_di、sitindw.ods_traffic_xmp_tiktok_ad_json_di，
--    读 pt = '${bizdate}'（api2ods 每次写入最近 15 天窗口，窗口内按广告日期动态分区覆盖）。
-- 2. 粒度：广告日期 × 账户 × 广告系列 × 广告组 × 广告 × App（app_name / platform / store_package_id）× 产品；同一维度组合可能有多行，聚合时按维度汇总。
-- 3. spend 取 XMP cost 原值；impressions、clicks、installs 取 XMP 原值；conversions、purchase_cnt、purchase_value 按渠道映射（见字段注释）；af_* 取 AppsFlyer 归因值。
-- 4. ctr、cpc、cpm、af_total_roas、af_margin 为 XMP 行级比率原值，不可累加，汇总必须用基础指标重算。
-- 5. 去重：接口分页可能出现完全重复行，读源表时按整行 JSON 去重（group by json），不按业务键去重。
-- 6. 不含 geo 维度：Google 广告报表接口带 geo 时广告层数据会退化为系列级，故统一不取 geo。
-- 7. 保留零消耗行（广告结构、素材分析需要）。
-- 8. get_json_object 无法区分 JSON 键缺失与显式 null；本表依赖字段已校验存在，取不到时按 null 落库。
-- 9. app_name 由 dim_pub_app_df 最新分区按 store_package_id + platform 映射，未命中为 unknown；同一 app_package 对应多个 appid 时取 app_name 字典序最大者。
-- 10. 历史全量回刷：三张 ODS 表的全量历史在 pt = 'backfill_20250729_20261021'（Facebook/TikTok 为 2025-07-29 起，Google 为 2026-03-28 起）；日常调度仍读 pt = '${bizdate}'，全量重跑 DWD 时把三处源分区改为该特殊分区。

create table if not exists dwd_traffic_xmp_ad_di (
    channel           string         comment '渠道：facebook / google / tiktok（XMP module 原值）',
    account_id        string         comment '广告账户 ID',
    account_name      string         comment '广告账户名称',
    campaign_id       string         comment '广告系列 ID',
    campaign_name     string         comment '广告系列名称',
    adset_id          string         comment '广告组 ID（Google 为 ad group）',
    adset_name        string         comment '广告组名称',
    ad_id             string         comment '广告 ID',
    ad_name           string         comment '广告名称',
    app_name          string         comment '产品名称，由 dim_pub_app_df 按 store_package_id + platform 映射；无匹配为 unknown',
    platform          string         comment '应用平台：ios / android（XMP os 原值）',
    store_package_id  string         comment '商店包名',
    product_id        string         comment 'XMP 产品 ID',
    product_name      string         comment 'XMP 产品名称',
    currency          string         comment '消耗币种（当前均为 USD，未做汇率换算）',
    spend             decimal(19,6)  comment '买量消耗，XMP cost 原值；对账、ROI 用这个',
    impressions       bigint         comment '展示次数',
    clicks            bigint         comment '点击次数',
    installs          bigint         comment '安装数，XMP mobile_app_install 原值',
    conversions       decimal(19,6)  comment '平台主转化次数：Google 取 conversion，TikTok 取 conversion，Facebook 无统一口径为空；不要和 installs 相加',
    conversions_value decimal(19,6)  comment '转化价值：Facebook 取 purchase_value，Google 取 conversions_value，TikTok 取 total_purchase_value',
    purchase_cnt      bigint         comment '付费次数：Facebook 取 purchase，TikTok 取 total_purchase，Google 为空',
    purchase_value    decimal(19,6)  comment '付费金额：Facebook 取 purchase_value，TikTok 取 total_purchase_value，Google 为空',
    af_revenue        decimal(19,6)  comment 'AppsFlyer 归因收入',
    af_profit         decimal(19,6)  comment 'AppsFlyer 利润',
    ctr               decimal(19,6)  comment '点击率原值；不可累加，汇总用 sum(clicks) / sum(impressions) 重算',
    cpc               decimal(19,6)  comment '单次点击成本原值；不可累加，汇总用 sum(spend) / sum(clicks) 重算',
    cpm               decimal(19,6)  comment '千次展示成本原值；不可累加，汇总用 sum(spend) / sum(impressions) * 1000 重算',
    af_total_roas     decimal(19,6)  comment 'AppsFlyer 累计 ROAS 原值；不可累加，汇总用 sum(af_revenue) / sum(spend) 重算',
    af_margin         decimal(19,6)  comment 'AppsFlyer 利润率原值；不可累加'
) comment 'XMP 三渠道广告粒度投放明细（天×账户×系列×广告组×广告×产品×平台×包名；不含 geo）'
partitioned by (pt string comment '广告日期 yyyyMMdd，账户时区（UTC+8）')
stored as aliorc
lifecycle 36500;

insert overwrite table dwd_traffic_xmp_ad_di partition (pt)
select
    t1.channel,
    t1.account_id,
    t1.account_name,
    t1.campaign_id,
    t1.campaign_name,
    t1.adset_id,
    t1.adset_name,
    t1.ad_id,
    t1.ad_name,
    coalesce(t2.app_name, 'unknown') as app_name,
    t1.platform,
    t1.store_package_id,
    t1.product_id,
    t1.product_name,
    t1.currency,
    t1.spend,
    t1.impressions,
    t1.clicks,
    t1.installs,
    t1.conversions,
    t1.conversions_value,
    t1.purchase_cnt,
    t1.purchase_value,
    t1.af_revenue,
    t1.af_profit,
    t1.ctr,
    t1.cpc,
    t1.cpm,
    t1.af_total_roas,
    t1.af_margin,
    t1.pt
from (
    select
        'facebook' as channel,
        get_json_object(json, '$.account_id') as account_id,
        get_json_object(json, '$.account_name') as account_name,
        get_json_object(json, '$.campaign_id') as campaign_id,
        get_json_object(json, '$.campaign_name') as campaign_name,
        get_json_object(json, '$.adset_id') as adset_id,
        get_json_object(json, '$.adset_name') as adset_name,
        get_json_object(json, '$.ad_id') as ad_id,
        get_json_object(json, '$.ad_name') as ad_name,
        get_json_object(json, '$.product_id') as product_id,
        get_json_object(json, '$.product_name') as product_name,
        get_json_object(json, '$.os') as platform,
        get_json_object(json, '$.store_package_id') as store_package_id,
        get_json_object(json, '$.currency') as currency,
        cast(get_json_object(json, '$.cost') as decimal(19,6)) as spend,
        cast(get_json_object(json, '$.impression') as bigint) as impressions,
        cast(get_json_object(json, '$.click') as bigint) as clicks,
        cast(get_json_object(json, '$.mobile_app_install') as bigint) as installs,
        cast(null as decimal(19,6)) as conversions,
        cast(get_json_object(json, '$.purchase_value') as decimal(19,6)) as conversions_value,
        cast(get_json_object(json, '$.purchase') as bigint) as purchase_cnt,
        cast(get_json_object(json, '$.purchase_value') as decimal(19,6)) as purchase_value,
        cast(get_json_object(json, '$.af_revenue') as decimal(19,6)) as af_revenue,
        cast(get_json_object(json, '$.af_profit') as decimal(19,6)) as af_profit,
        cast(get_json_object(json, '$.ctr') as decimal(19,6)) as ctr,
        cast(get_json_object(json, '$.cpc') as decimal(19,6)) as cpc,
        cast(get_json_object(json, '$.cpm') as decimal(19,6)) as cpm,
        cast(get_json_object(json, '$.af_total_roas') as decimal(19,6)) as af_total_roas,
        cast(get_json_object(json, '$.af_margin') as decimal(19,6)) as af_margin,
        to_char(to_date(get_json_object(json, '$.date'), 'yyyy-MM-dd'), 'yyyymmdd') as pt
    from (
        select json
        from sitindw.ods_traffic_xmp_facebook_ad_json_di
        where pt = '${bizdate}' and get_json_object(json, '$.date') is not null
        group by json
    ) t

    union all

    select
        'google' as channel,
        get_json_object(json, '$.account_id') as account_id,
        get_json_object(json, '$.account_name') as account_name,
        get_json_object(json, '$.campaign_id') as campaign_id,
        get_json_object(json, '$.campaign_name') as campaign_name,
        get_json_object(json, '$.adset_id') as adset_id,
        get_json_object(json, '$.adset_name') as adset_name,
        get_json_object(json, '$.ad_id') as ad_id,
        get_json_object(json, '$.ad_name') as ad_name,
        get_json_object(json, '$.product_id') as product_id,
        get_json_object(json, '$.product_name') as product_name,
        get_json_object(json, '$.os') as platform,
        get_json_object(json, '$.store_package_id') as store_package_id,
        get_json_object(json, '$.currency') as currency,
        cast(get_json_object(json, '$.cost') as decimal(19,6)) as spend,
        cast(get_json_object(json, '$.impression') as bigint) as impressions,
        cast(get_json_object(json, '$.click') as bigint) as clicks,
        cast(get_json_object(json, '$.mobile_app_install') as bigint) as installs,
        cast(get_json_object(json, '$.conversion') as decimal(19,6)) as conversions,
        cast(get_json_object(json, '$.conversions_value') as decimal(19,6)) as conversions_value,
        cast(null as bigint) as purchase_cnt,
        cast(null as decimal(19,6)) as purchase_value,
        cast(get_json_object(json, '$.af_revenue') as decimal(19,6)) as af_revenue,
        cast(get_json_object(json, '$.af_profit') as decimal(19,6)) as af_profit,
        cast(get_json_object(json, '$.ctr') as decimal(19,6)) as ctr,
        cast(get_json_object(json, '$.cpc') as decimal(19,6)) as cpc,
        cast(get_json_object(json, '$.cpm') as decimal(19,6)) as cpm,
        cast(get_json_object(json, '$.af_total_roas') as decimal(19,6)) as af_total_roas,
        cast(get_json_object(json, '$.af_margin') as decimal(19,6)) as af_margin,
        to_char(to_date(get_json_object(json, '$.date'), 'yyyy-MM-dd'), 'yyyymmdd') as pt
    from (
        select json
        from sitindw.ods_traffic_xmp_google_ad_json_di
        where pt = '${bizdate}' and get_json_object(json, '$.date') is not null
        group by json
    ) t

    union all

    select
        'tiktok' as channel,
        get_json_object(json, '$.account_id') as account_id,
        get_json_object(json, '$.account_name') as account_name,
        get_json_object(json, '$.campaign_id') as campaign_id,
        get_json_object(json, '$.campaign_name') as campaign_name,
        get_json_object(json, '$.adset_id') as adset_id,
        get_json_object(json, '$.adset_name') as adset_name,
        get_json_object(json, '$.ad_id') as ad_id,
        get_json_object(json, '$.ad_name') as ad_name,
        get_json_object(json, '$.product_id') as product_id,
        get_json_object(json, '$.product_name') as product_name,
        get_json_object(json, '$.os') as platform,
        get_json_object(json, '$.store_package_id') as store_package_id,
        get_json_object(json, '$.currency') as currency,
        cast(get_json_object(json, '$.cost') as decimal(19,6)) as spend,
        cast(get_json_object(json, '$.impression') as bigint) as impressions,
        cast(get_json_object(json, '$.click') as bigint) as clicks,
        cast(get_json_object(json, '$.mobile_app_install') as bigint) as installs,
        cast(get_json_object(json, '$.conversion') as decimal(19,6)) as conversions,
        cast(get_json_object(json, '$.total_purchase_value') as decimal(19,6)) as conversions_value,
        cast(get_json_object(json, '$.total_purchase') as bigint) as purchase_cnt,
        cast(get_json_object(json, '$.total_purchase_value') as decimal(19,6)) as purchase_value,
        cast(get_json_object(json, '$.af_revenue') as decimal(19,6)) as af_revenue,
        cast(get_json_object(json, '$.af_profit') as decimal(19,6)) as af_profit,
        cast(get_json_object(json, '$.ctr') as decimal(19,6)) as ctr,
        cast(get_json_object(json, '$.cpc') as decimal(19,6)) as cpc,
        cast(get_json_object(json, '$.cpm') as decimal(19,6)) as cpm,
        cast(get_json_object(json, '$.af_total_roas') as decimal(19,6)) as af_total_roas,
        cast(get_json_object(json, '$.af_margin') as decimal(19,6)) as af_margin,
        to_char(to_date(get_json_object(json, '$.date'), 'yyyy-MM-dd'), 'yyyymmdd') as pt
    from (
        select json
        from sitindw.ods_traffic_xmp_tiktok_ad_json_di
        where pt = '${bizdate}' and get_json_object(json, '$.date') is not null
        group by json
    ) t
) t1
left join
(
    select
        app_package,
        platform,
        max(app_name) as app_name
    from sitindw.dim_pub_app_df
    where pt = max_pt('sitindw.dim_pub_app_df')
      and app_package is not null
    group by app_package, platform
) t2 on t1.store_package_id = t2.app_package and lower(t1.platform) = t2.platform;
