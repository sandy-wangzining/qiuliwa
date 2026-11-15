-- dwd_trade_waffo_settlement_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_waffo_settlement_di(
    merchant_id STRING COMMENT '商户 ID（源 Merchant Id）',
    sub_merchant_id STRING COMMENT '二级商户 ID（源 Sub Merchant Id）',
    settlement_batch_id STRING COMMENT '结算批次号（源 Settlement Batch Id）',
    settlement_date STRING COMMENT '结算日期（源 Settlement Date），文件生成日，yyyy-MM-dd',
    order_id STRING COMMENT 'Waffo 订单号（源 Order Id）：支付 A 开头、拒付 D 开头、拒付预警 CBA- 开头',
    merchant_order_id STRING COMMENT '商户订单号（源 Merchant Order Id）',
    payment_request_id STRING COMMENT '支付请求号（源 Payment Request Id）',
    original_order_id STRING COMMENT '原交易订单号（源 Original Order Id），退款/拒付关联',
    order_amount DECIMAL(19,10) COMMENT '订单金额，订单币种',
    order_currency STRING COMMENT '订单币种',
    order_amount_settle DECIMAL(19,10) COMMENT '订单金额，结算币种',
    transaction_type STRING COMMENT '交易类型：PAYMENT 支付、REFUND 退款、CHARGEBACK 拒付、CHARGEBACK_ALERT 拒付预警',
    event_type STRING COMMENT '事件类型（源 Event Type）：正常支付为空，另有 AUTHORIZATION_FAILURE、FIRST_CB_PRE_DEDUCT 等',
    payment_method_type STRING COMMENT '支付方式大类（源 Payment Method Type）',
    payment_method STRING COMMENT '支付方式（源 Payment Method）：DC_VISA、CC_MASTERCARD 等',
    payment_option STRING COMMENT '支付子方式（源 Payment Option），如 CROSSBORDER',
    payment_request_datetime STRING COMMENT '支付请求时间（UTC+8，源值原样保留），yyyy-MM-dd HH:mm:ss',
    payment_date STRING COMMENT '支付日期（UTC+8，源值原样保留），yyyy-MM-dd',
    payment_time STRING COMMENT '支付时间（UTC+8，源值原样保留），HH:mm:ss',
    payment_datetime_et STRING COMMENT '支付时间（美东），由 payment_date + payment_time 按 UTC+8 换算，yyyy-MM-dd HH:mm:ss',
    product_name STRING COMMENT '产品名（源 Product Name）：SUBSCRIPTION / ONE_TIME_PAYMENT',
    forex_currency_pair STRING COMMENT '结算汇兑币对（源 Forex Currency Pair），无换汇为空',
    forex_rate DECIMAL(19,10) COMMENT '汇率（源 Forex Rate）',
    fee_amount DECIMAL(19,10) COMMENT '通道费，原币（源 Fee Amount）',
    fee_amount_settle DECIMAL(19,10) COMMENT '通道费，结算币（源 Fee Amount (Settlement Currency)）',
    fee_currency STRING COMMENT '通道费币种（源 Fee Currency）',
    tax_amount DECIMAL(19,10) COMMENT '税费，原币（源 Tax Amount）',
    tax_amount_settle DECIMAL(19,10) COMMENT '税费，结算币（源 Tax Amount (Settlement Currency)）',
    tax_currency STRING COMMENT '税费币种（源 Tax Currency）',
    settlement_amount DECIMAL(19,10) COMMENT '结算净额，结算币（源 Settlement Amount）',
    settlement_currency STRING COMMENT '结算币种（源 Settlement Currency）',
    comments STRING COMMENT '备注（源 Comments）',
    tax_type STRING COMMENT '税类型（源 Tax type）；实测 2026-11-02 pt 20260901~20261021 共 13,365 行全为 NULL，列已建但上游未给值，勿当有效数据用',
    iof_amount DECIMAL(19,10) COMMENT 'IOF 金额（源 IOF Amount）；实测 2026-11-02 pt 20260901~20261021 共 13,365 行全为 NULL，勿当有效数据用',
    iof_amount_settle DECIMAL(19,10) COMMENT 'IOF 金额（结算币种，源 IOF Amount (Settlement Currency)）；实测全为 NULL，勿当有效数据用',
    iof_currency STRING COMMENT 'IOF 币种（源 IOF Currency）；实测全为 NULL，勿当有效数据用',
    payment_method_country STRING COMMENT '支付方式国家（源 Payment Method Country）',
    order_description STRING COMMENT '订单描述（源 Order Description，20261106 起新增，可能为空）'
)
PARTITIONED BY (
    pt STRING COMMENT '支付日期（美东），yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='Waffo 结算明细：按结算批次展开的逐笔交易，含手续费、税费与结算净额') LIFECYCLE 36500;
