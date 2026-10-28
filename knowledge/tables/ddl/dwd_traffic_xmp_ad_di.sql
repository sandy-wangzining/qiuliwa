-- dwd_traffic_xmp_ad_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_traffic_xmp_ad_di(
    channel STRING COMMENT '渠道：facebook / google / tiktok（XMP module 原值）',
    account_id STRING COMMENT '广告账户 ID',
    account_name STRING COMMENT '广告账户名称',
    campaign_id STRING COMMENT '广告系列 ID',
    campaign_name STRING COMMENT '广告系列名称',
    adset_id STRING COMMENT '广告组 ID（Google 为 ad group）',
    adset_name STRING COMMENT '广告组名称',
    ad_id STRING COMMENT '广告 ID',
    ad_name STRING COMMENT '广告名称',
    app_name STRING COMMENT '产品名称，由 dim_pub_app_df 按 store_package_id + platform 映射；无匹配为 unknown',
    platform STRING COMMENT '应用平台：ios / android（XMP os 原值）',
    store_package_id STRING COMMENT '商店包名',
    product_id STRING COMMENT 'XMP 产品 ID',
    product_name STRING COMMENT 'XMP 产品名称',
    currency STRING COMMENT '消耗币种（当前均为 USD，未做汇率换算）',
    spend DECIMAL(19,6) COMMENT '买量消耗，XMP cost 原值；对账、ROI 用这个',
    impressions BIGINT COMMENT '展示次数',
    clicks BIGINT COMMENT '点击次数',
    installs BIGINT COMMENT '安装数，XMP mobile_app_install 原值',
    conversions DECIMAL(19,6) COMMENT '平台主转化次数：Google 取 conversion，TikTok 取 conversion，Facebook 无统一口径为空；不要和 installs 相加',
    conversions_value DECIMAL(19,6) COMMENT '转化价值：Facebook 取 purchase_value，Google 取 conversions_value，TikTok 取 total_purchase_value',
    purchase_cnt BIGINT COMMENT '付费次数：Facebook 取 purchase，TikTok 取 total_purchase，Google 为空',
    purchase_value DECIMAL(19,6) COMMENT '付费金额：Facebook 取 purchase_value，TikTok 取 total_purchase_value，Google 为空',
    af_revenue DECIMAL(19,6) COMMENT 'AppsFlyer 归因收入',
    af_profit DECIMAL(19,6) COMMENT 'AppsFlyer 利润',
    ctr DECIMAL(19,6) COMMENT '点击率原值；不可累加，汇总用 sum(clicks) / sum(impressions) 重算',
    cpc DECIMAL(19,6) COMMENT '单次点击成本原值；不可累加，汇总用 sum(spend) / sum(clicks) 重算',
    cpm DECIMAL(19,6) COMMENT '千次展示成本原值；不可累加，汇总用 sum(spend) / sum(impressions) * 1000 重算',
    af_total_roas DECIMAL(19,6) COMMENT 'AppsFlyer 累计 ROAS 原值；不可累加，汇总用 sum(af_revenue) / sum(spend) 重算',
    af_margin DECIMAL(19,6) COMMENT 'AppsFlyer 利润率原值；不可累加'
)
PARTITIONED BY (
    pt STRING COMMENT '广告日期 yyyyMMdd，账户时区（UTC+8）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='XMP 三渠道广告粒度投放明细（天×账户×系列×广告组×广告×产品×平台×包名；不含 geo）') LIFECYCLE 36500;
