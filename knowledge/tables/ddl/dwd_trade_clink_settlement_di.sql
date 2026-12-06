-- dwd_trade_clink_settlement_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_clink_settlement_di(
    tenant_name STRING COMMENT '租户名（源 Tenant name）',
    merchant_name STRING COMMENT '商户名（源 Merchant name）',
    merchant_id STRING COMMENT '商户 ID（源 Merchant ID）',
    transaction_type STRING COMMENT '交易类型：payment 支付、refund 退款、dispute 拒付（渠道原值）',
    order_id STRING COMMENT 'Clink 订单号（源 Order ID）',
    txn_id STRING COMMENT '渠道交易号（源 Txn ID，可能为空）',
    merchant_reference STRING COMMENT '商户侧参考号（源 Merchant reference）',
    pay_method STRING COMMENT '支付方式：APPLEPAY、CARD、CASHAPP 等（源 Payment method）',
    created_time STRING COMMENT '交易创建时间（UTC，源 Created time），原样保留',
    created_time_et STRING COMMENT '交易创建时间（美东），由 UTC 换算，yyyy-MM-dd HH:mm:ss',
    settlement_time STRING COMMENT '结算时间（源 Settlement time，可能为空）',
    transaction_amount DECIMAL(19,10) COMMENT '交易金额（交易币种）',
    transaction_currency STRING COMMENT '交易币种（源 Transaction currency）',
    payment_amount DECIMAL(19,10) COMMENT '支付金额（支付币种）',
    payment_currency STRING COMMENT '支付币种（源 Payment currency）',
    settlement_currency STRING COMMENT '结算币种（源 Settlement currency）',
    exchange_rate STRING COMMENT '汇率（源 Exchange rate，原样保留，可能为空）',
    settlement_amount DECIMAL(19,10) COMMENT '结算金额（结算币种）',
    fee_amount DECIMAL(19,10) COMMENT '渠道费（负数=向商户收取）',
    deposit_amount DECIMAL(19,10) COMMENT '保证金/预扣款（负数=扣）',
    tax_settlement_amount DECIMAL(19,10) COMMENT '税费结算额（结算币种）',
    net_settlement_amount DECIMAL(19,10) COMMENT '净结算额',
    tax_amount DECIMAL(19,10) COMMENT '税额',
    tax_currency STRING COMMENT '税币种（源 Tax currency）',
    tax_exchange_rate STRING COMMENT '税汇率（源 Tax exchange rate，原样保留）',
    payout_batch_number STRING COMMENT '打款批次号（源 Payout batch number）',
    description STRING COMMENT '备注（源 Description）',
    order_status STRING COMMENT '订单状态：Success 等（源 Order status，20260929 起有值）',
    customer_id STRING COMMENT 'Clink 客户号（源 Customer ID，可能为空，20260929 起有值）',
    ip_country STRING COMMENT 'IP 国家（源 IP country，可能为空，20260929 起有值）',
    created_time_utc STRING COMMENT '交易创建时间（UTC 原文，源 Created time (UTC)，20261109 起新增）',
    settlement_time_utc STRING COMMENT '结算时间（UTC 原文，源 Settlement time (UTC)，20261109 起新增，可能为空）',
    charge_created_time STRING COMMENT '扣款/charge 创建时间（源 Charge created time，20261120 起有值，可能为空）',
    charge_created_time_utc STRING COMMENT '扣款/charge 创建时间（UTC 原文，源 Charge created time (UTC)，20261120 起有值，可能为空）'
)
PARTITIONED BY (
    pt STRING COMMENT '交易日期（美东），yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='Clink 结算明细：逐笔交易（含渠道费、净结算额），按交易日期（美东）分区') LIFECYCLE 36500;
