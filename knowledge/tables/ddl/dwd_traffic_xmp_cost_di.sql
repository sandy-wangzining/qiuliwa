-- dwd_traffic_xmp_cost_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_traffic_xmp_cost_di(
    channel STRING COMMENT '渠道，facebook / google / tiktok（XMP 原值，三张渠道 ODS 合并后靠它区分）',
    account_id STRING COMMENT '广告账户 ID，XMP account_id 原值',
    campaign_name STRING COMMENT '广告系列名称，XMP campaign_name 原值；同账户重名系列以同键多行原样保留',
    product_name STRING COMMENT '产品名称，XMP product_name 原值；未挂产品的行是空串',
    currency STRING COMMENT '消耗币种，XMP currency 原值（当前均为 USD）；cost 是这个币种，未做汇率换算',
    cost DECIMAL(19,4) COMMENT '消耗金额，XMP cost 原值；对账、ROI 用这个',
    click BIGINT COMMENT '点击次数，XMP click 原值',
    impression BIGINT COMMENT '展示次数，XMP impression 原值',
    mobile_app_install BIGINT COMMENT 'App 安装数，XMP mobile_app_install 原值；Google 渠道该指标为 0'
)
PARTITIONED BY (
    pt STRING COMMENT '广告日期 yyyyMMdd，XMP date 原值（账号时区 UTC+8）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='XMP 三渠道广告系列粒度成本明细（一行 = 一天 × 账户 × 广告系列 × 产品；facebook / google / tiktok 合表，channel 区分；字段为 XMP 原字段名）') LIFECYCLE 36500;
