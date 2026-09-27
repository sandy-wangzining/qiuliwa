-- dim_ug_promotion_detail_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dim_ug_promotion_detail_df(
    channel STRING COMMENT '投放渠道：Facebook / Google / TikTok',
    ad_id STRING COMMENT '广告ID',
    ad_name STRING COMMENT '广告名称',
    account_id STRING COMMENT '账号ID',
    account_name STRING COMMENT '账号名称',
    campaign_id STRING COMMENT '投放计划ID',
    campaign_name STRING COMMENT '投放计划名称',
    adset_id STRING COMMENT '广告组ID',
    adset_name STRING COMMENT '广告组名称',
    promoted_app_id STRING,
    app_package STRING COMMENT '应用包名',
    app_store STRING COMMENT '应用市场',
    app_store_url STRING COMMENT '应用市场链接'
)
PARTITIONED BY (
    pt STRING
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='增长投放账号维表', 'transactional'='true') LIFECYCLE 26500;
