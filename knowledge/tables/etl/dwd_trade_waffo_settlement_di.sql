-- dwd_trade_waffo_settlement_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- ============================================================================
-- Waffo 结算明细（DWD 层）
-- 上游：sitindw.ods_waffo_settlement_details_di（37 列平铺，pt=结算文件日期）
-- 口径：
-- 1. 粒度：一条结算事件（支付/退款/拒付/预警/失败授权尝试）；order_id 不能单独作主键：
--    同一订单的多次失败授权会重复出现（AUTHENTICATION_FAILURE / AUTHORIZATION_FAILURE），每次各计失败授权费。
--    当前保留所有事件行，不按 order_id 去重；若后续出现跨批次整行重发，再按 ODS 分区降序去重。
-- 2. pt = 支付日期（payment_date + payment_time，源为 UTC+8）换算美东日期；
--    美东时间同时保留在 payment_datetime_et（yyyy-MM-dd HH:mm:ss），支付请求时间原值仍保留在 payment_request_datetime。
-- 3. 读 ODS 全量批次（pt <= max_pt，到最新分区为止）：调整类行（拒付/预警）的事件时间可能远早
--    于其所属批次（实测 9/24 批次含 7 月的拒付），且渠道可能补推历史批次；若只读单批或最近几天
--    的窗口，动态分区重写会用「部分来源」覆盖该日期分区、造成丢数。数据量小（单批约 200 行），
--    每日全量重算最简单、幂等，渠道修正结算数据时也能自动收敛。
-- 4. 金额 decimal(19,10)（与 clink / onerway 结算表一致，防小数位截断）。
-- ============================================================================

create table if not exists dwd_trade_waffo_settlement_di (
    merchant_id                 string          comment '商户 ID（源 Merchant Id）',
    sub_merchant_id             string          comment '二级商户 ID（源 Sub Merchant Id）',
    settlement_batch_id         string          comment '结算批次号（源 Settlement Batch Id）',
    settlement_date             string          comment '结算日期（源 Settlement Date），文件生成日，yyyy-MM-dd',
    order_id                    string          comment 'Waffo 订单号（源 Order Id）：支付 A 开头、拒付 D 开头、拒付预警 CBA- 开头',
    merchant_order_id           string          comment '商户订单号（源 Merchant Order Id）',
    payment_request_id          string          comment '支付请求号（源 Payment Request Id）',
    original_order_id           string          comment '原交易订单号（源 Original Order Id），退款/拒付关联',
    order_amount                decimal(19,10)  comment '订单金额，订单币种',
    order_currency              string          comment '订单币种',
    order_amount_settle         decimal(19,10)  comment '订单金额，结算币种',
    transaction_type            string          comment '交易类型：PAYMENT 支付、REFUND 退款、CHARGEBACK 拒付、CHARGEBACK_ALERT 拒付预警',
    event_type                  string          comment '事件类型（源 Event Type）：正常支付为空，另有 AUTHORIZATION_FAILURE、FIRST_CB_PRE_DEDUCT 等',
    payment_method_type         string          comment '支付方式大类（源 Payment Method Type）',
    payment_method              string          comment '支付方式（源 Payment Method）：DC_VISA、CC_MASTERCARD 等',
    payment_option              string          comment '支付子方式（源 Payment Option），如 CROSSBORDER',
    payment_request_datetime    string          comment '支付请求时间（UTC+8，源值原样保留），yyyy-MM-dd HH:mm:ss',
    payment_date                string          comment '支付日期（UTC+8，源值原样保留），yyyy-MM-dd',
    payment_time                string          comment '支付时间（UTC+8，源值原样保留），HH:mm:ss',
    payment_datetime_et         string          comment '支付时间（美东），由 payment_date + payment_time 按 UTC+8 换算，yyyy-MM-dd HH:mm:ss',
    product_name                string          comment '产品名（源 Product Name）：SUBSCRIPTION / ONE_TIME_PAYMENT',
    forex_currency_pair         string          comment '结算汇兑币对（源 Forex Currency Pair），无换汇为空',
    forex_rate                  decimal(19,10)  comment '汇率（源 Forex Rate）',
    fee_amount                  decimal(19,10)  comment '通道费，原币（源 Fee Amount）',
    fee_amount_settle           decimal(19,10)  comment '通道费，结算币（源 Fee Amount (Settlement Currency)）',
    fee_currency                string          comment '通道费币种（源 Fee Currency）',
    tax_amount                  decimal(19,10)  comment '税费，原币（源 Tax Amount）',
    tax_amount_settle           decimal(19,10)  comment '税费，结算币（源 Tax Amount (Settlement Currency)）',
    tax_currency                string          comment '税费币种（源 Tax Currency）',
    settlement_amount           decimal(19,10)  comment '结算净额，结算币（源 Settlement Amount）',
    settlement_currency         string          comment '结算币种（源 Settlement Currency）',
    comments                    string          comment '备注（源 Comments）',
    tax_type                    string          comment '税类型（源 Tax type）',
    iof_amount                  decimal(19,10)  comment 'IOF 金额，原币（源 IOF Amount）',
    iof_amount_settle           decimal(19,10)  comment 'IOF 金额，结算币（源 IOF Amount (Settlement Currency)）',
    iof_currency                string          comment 'IOF 币种（源 IOF Currency）',
    payment_method_country      string          comment '支付方式国家（源 Payment Method Country）',
    order_description           string          comment '订单描述（源 Order Description，20261106 起新增，可能为空）'
)
comment 'Waffo 结算明细：按结算批次展开的逐笔交易，含手续费、税费与结算净额'
partitioned by (pt string comment '支付日期（美东），yyyyMMdd')
stored as aliorc
lifecycle 36500
;

insert overwrite table dwd_trade_waffo_settlement_di partition (pt)
select
    merchant_id,
    sub_merchant_id,
    settlement_batch_id,
    settlement_date,
    order_id,
    merchant_order_id,
    payment_request_id,
    original_order_id,
    order_amount,
    order_currency,
    order_amount_settle,
    transaction_type,
    event_type,
    payment_method_type,
    payment_method,
    payment_option,
    payment_request_datetime,
    payment_date,
    payment_time,
    -- 支付日期+时间按东八解释，转 UTC 再转美东；payment_datetime_et 保留美东时间，pt 取其 yyyyMMdd。
    to_char(from_utc_timestamp(to_utc_timestamp(cast(concat(payment_date, ' ', payment_time) as datetime), 'Asia/Shanghai'), 'America/New_York'), 'yyyy-MM-dd HH:mi:ss') as payment_datetime_et,
    product_name,
    forex_currency_pair,
    forex_rate,
    fee_amount,
    fee_amount_settle,
    fee_currency,
    tax_amount,
    tax_amount_settle,
    tax_currency,
    settlement_amount,
    settlement_currency,
    comments,
    tax_type,
    iof_amount,
    iof_amount_settle,
    iof_currency,
    payment_method_country,
    order_description,
    to_char(from_utc_timestamp(to_utc_timestamp(cast(concat(payment_date, ' ', payment_time) as datetime), 'Asia/Shanghai'), 'America/New_York'), 'yyyymmdd') as pt
from sitindw.ods_waffo_settlement_details_di
where pt <= max_pt('sitindw.ods_waffo_settlement_details_di')
;
