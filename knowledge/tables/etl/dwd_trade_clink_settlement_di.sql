-- dwd_trade_clink_settlement_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

create table if not exists dwd_trade_clink_settlement_di (
    tenant_name           string         comment '租户名（源 Tenant name）',
    merchant_name         string         comment '商户名（源 Merchant name）',
    merchant_id           string         comment '商户 ID（源 Merchant ID）',
    transaction_type      string         comment '交易类型：payment 支付、refund 退款、dispute 拒付（渠道原值）',
    order_id              string         comment 'Clink 订单号（源 Order ID）',
    txn_id                string         comment '渠道交易号（源 Txn ID，可能为空）',
    merchant_reference    string         comment '商户侧参考号（源 Merchant reference）',
    pay_method            string         comment '支付方式：APPLEPAY、CARD、CASHAPP 等（源 Payment method）',
    created_time          string         comment '交易创建时间（UTC，源 Created time），原样保留',
    created_time_et       string         comment '交易创建时间（美东），由 UTC 换算，yyyy-MM-dd HH:mm:ss',
    settlement_time       string         comment '结算时间（源 Settlement time，可能为空）',
    transaction_amount    decimal(19,10)  comment '交易金额（交易币种）',
    transaction_currency  string         comment '交易币种（源 Transaction currency）',
    payment_amount        decimal(19,10)  comment '支付金额（支付币种）',
    payment_currency      string         comment '支付币种（源 Payment currency）',
    settlement_currency   string         comment '结算币种（源 Settlement currency）',
    exchange_rate         string         comment '汇率（源 Exchange rate，原样保留，可能为空）',
    settlement_amount     decimal(19,10)  comment '结算金额（结算币种）',
    fee_amount            decimal(19,10)  comment '渠道费（负数=向商户收取）',
    deposit_amount        decimal(19,10)  comment '保证金/预扣款（负数=扣）',
    tax_settlement_amount decimal(19,10)  comment '税费结算额（结算币种）',
    net_settlement_amount decimal(19,10)  comment '净结算额',
    tax_amount            decimal(19,10)  comment '税额',
    tax_currency          string         comment '税币种（源 Tax currency）',
    tax_exchange_rate     string         comment '税汇率（源 Tax exchange rate，原样保留）',
    payout_batch_number   string         comment '打款批次号（源 Payout batch number）',
    description           string         comment '备注（源 Description）',
    order_status          string         comment '订单状态：Success 等（源 Order status，20260929 起有值）',
    customer_id           string         comment 'Clink 客户号（源 Customer ID，可能为空，20260929 起有值）',
    ip_country            string         comment 'IP 国家（源 IP country，可能为空，20260929 起有值）',
    created_time_utc      string         comment '交易创建时间（UTC 原文，源 Created time (UTC)，20261109 起新增）',
    settlement_time_utc   string         comment '结算时间（UTC 原文，源 Settlement time (UTC)，20261109 起新增，可能为空）',
    charge_created_time   string         comment '扣款/charge 创建时间（源 Charge created time，20261120 起有值，可能为空）',
    charge_created_time_utc  string         comment '扣款/charge 创建时间（UTC 原文，源 Charge created time (UTC)，20261120 起有值，可能为空）'
)
comment 'Clink 结算明细：逐笔交易（含渠道费、净结算额），按交易日期（美东）分区'
partitioned by (pt string comment '交易日期（美东），yyyyMMdd')
stored as aliorc
lifecycle 36500
;

insert overwrite table dwd_trade_clink_settlement_di partition (pt)
select
    tenant_name,
    merchant_name,
    merchant_id,
    transaction_type,
    order_id,
    txn_id,
    merchant_reference,
    payment_method as pay_method,
    created_time,
    to_char(from_utc_timestamp(cast(created_time as datetime), 'America/New_York'), 'yyyy-mm-dd hh:mi:ss') as created_time_et,
    settlement_time,
    transaction_amount,
    transaction_currency,
    payment_amount,
    payment_currency,
    settlement_currency,
    exchange_rate,
    settlement_amount,
    fee_amount,
    deposit_amount,
    tax_settlement_amount,
    net_settlement_amount,
    tax_amount,
    tax_currency,
    tax_exchange_rate,
    payout_batch_number,
    description,
    order_status,
    customer_id,
    ip_country,
    created_time_utc,
    settlement_time_utc,
    charge_created_time,
    charge_created_time_utc,
    to_char(from_utc_timestamp(cast(created_time as datetime), 'America/New_York'), 'yyyymmdd') as pt
from sitindw.ods_clink_settlement_details_di
-- ① 源读 bizdate-1 与 bizdate 两个文件分区（where 里的 pt 是源分区）
where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -1, 'dd'), 'yyyymmdd') and '${bizdate}'
-- ② 只写美东日 = bizdate-1 的行：这一天才等齐两份文件（bizdate-1 的 04:00 后 + bizdate 的凌晨）
  and to_char(from_utc_timestamp(cast(created_time as datetime), 'America/New_York'), 'yyyymmdd') = to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -1, 'dd'), 'yyyymmdd')
;