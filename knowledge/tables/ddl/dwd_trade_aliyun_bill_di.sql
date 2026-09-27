-- dwd_trade_aliyun_bill_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_aliyun_bill_di(
    billing_cycle STRING COMMENT '账期，yyyy-MM',
    billing_time STRING COMMENT '账单日期，yyyy-MM-dd',
    product_code STRING COMMENT '产品代码',
    product_name STRING COMMENT '产品名称（已清洗特殊空格）',
    product_detail STRING COMMENT '产品明细',
    product_type STRING COMMENT '产品类型',
    commodity_code STRING COMMENT '商品代码',
    pip_code STRING COMMENT '计费产品代码',
    subscription_type STRING COMMENT '订阅类型：Subscription/PayAsYouGo',
    item_type STRING COMMENT '账单类型：SubscriptionOrder/PayAsYouGoBill/Refund/Adjustment/WipeZero',
    billing_item STRING COMMENT '计费项',
    billing_type STRING COMMENT '计费类型',
    instance_id STRING COMMENT '实例ID',
    instance_spec STRING COMMENT '实例规格',
    instance_config STRING COMMENT '实例配置',
    instance_nick_name STRING COMMENT '实例昵称',
    region STRING COMMENT '地域',
    zone STRING COMMENT '可用区',
    internet_ip STRING COMMENT '公网IP',
    intranet_ip STRING COMMENT '私网IP',
    resource_group STRING COMMENT '资源组',
    cost_unit STRING COMMENT '财务单元（未分配时为 Not Allocated）',
    tag STRING COMMENT '标签',
    account_id STRING COMMENT '账号ID',
    currency STRING COMMENT '币种',
    list_price DECIMAL(19,4) COMMENT '单价',
    list_price_unit STRING COMMENT '单价单位',
    pretax_gross_amount DECIMAL(19,4) COMMENT '官网价',
    discount_amount DECIMAL(19,4) COMMENT '优惠金额',
    coupon_amount DECIMAL(19,4) COMMENT '优惠券抵扣金额',
    resource_package_amount DECIMAL(19,4) COMMENT '资源包抵扣金额',
    pretax_amount DECIMAL(19,4) COMMENT '应付金额',
    usage STRING COMMENT '用量',
    usage_unit STRING COMMENT '用量单位',
    service_period STRING COMMENT '服务周期',
    service_period_unit STRING COMMENT '服务周期单位',
    source_account STRING COMMENT '来源账号（配置里的 name，多账号时区分归属）'
)
PARTITIONED BY (
    pt STRING COMMENT '数据日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='阿里云实例账单明细') LIFECYCLE 36500;
