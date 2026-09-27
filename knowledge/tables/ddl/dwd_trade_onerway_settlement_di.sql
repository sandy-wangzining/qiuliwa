-- dwd_trade_onerway_settlement_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_onerway_settlement_di(
    settlement_date STRING COMMENT '结算日期（源 Settlement Date），yyyy-MM-dd',
    settlement_batch_id STRING COMMENT '结算批次号（源 Settlement Batch ID）',
    transaction_id STRING COMMENT '交易流水号（源 Transaction ID）',
    merchant_order_id STRING COMMENT '商户订单号（源 Merchant Order ID）',
    product_type STRING COMMENT '产品类型（源 Production Type），如 CARD',
    card_type STRING COMMENT '卡组织：VISA、MASTERCARD 等',
    app_id STRING COMMENT '应用 ID（源 APP ID）',
    transaction_url STRING COMMENT '交易来源站点/应用地址',
    order_currency STRING COMMENT '订单币种',
    order_amount DECIMAL(19,10) COMMENT '订单金额，订单币种',
    transaction_type STRING COMMENT '交易类型：SALE 支付、REFUND 退款、CB 拒付、CB_APPEAL 拒付申诉、APP_FEE、MONTHLY_FEE',
    transaction_status STRING COMMENT '交易状态：S 成功、F 失败等，渠道原值',
    settlement_currency STRING COMMENT '结算币种',
    transaction_amount DECIMAL(19,10) COMMENT '交易金额，结算币种；退款为负',
    processing_fee_amount DECIMAL(19,10) COMMENT '处理费，负数为向商户收取',
    fee_amount DECIMAL(19,10) COMMENT '手续费',
    interchange_fee_amount DECIMAL(19,10) COMMENT '交换费（IC++ 模式）',
    scheme_fee_amount DECIMAL(19,10) COMMENT '卡组织费（IC++ 模式）',
    markup_amount DECIMAL(19,10) COMMENT '加价（IC++ 模式）',
    deposit_amount DECIMAL(19,10) COMMENT '保证金',
    settlement_amount DECIMAL(19,10) COMMENT '单笔结算金额 = 交易金额 + 各项费用',
    settlement_status STRING COMMENT '结算状态：SETTLE/OPS/OP 等',
    wallet_type_code STRING COMMENT '钱包类型码',
    merchant_order_time STRING COMMENT '商户下单时间，yyyy-MM-dd HH:mm:ss',
    platform_type STRING COMMENT '平台类型，源里整列为空',
    platform_fee_amount DECIMAL(19,10) COMMENT '平台费',
    fraud_administration_fee_amount DECIMAL(19,10) COMMENT '欺诈管理费',
    card_product STRING COMMENT '卡产品，渠道原值',
    card_category STRING COMMENT '卡类别，渠道原值：D/C/P 等',
    decision_management_fee_amount DECIMAL(19,10) COMMENT '风控决策费',
    fee_percentage STRING COMMENT '手续费率（源原值，带 % 的百分数如 1.000000%；空串转 null）',
    markup_fixed_amount DECIMAL(19,10) COMMENT '固定加价金额，源多为空串',
    markup_fixed_currency STRING COMMENT '固定加价币种',
    markup_percentage STRING COMMENT '加价率（源原值，带 % 的百分数如 1.000000%；空串转 null）',
    transaction_complete_time STRING COMMENT '交易完成时间，yyyy-MM-ddTHH:mm:ss',
    original_transaction_id STRING COMMENT '原交易流水号，退款/拒付关联',
    original_merchant_order_id STRING COMMENT '原商户订单号（源 Original transaction merchant order ID）',
    remark STRING COMMENT '备注',
    other_charges_amount DECIMAL(19,10) COMMENT '其他费用',
    transaction_time_gmt8 STRING COMMENT '交易时间（东八区），源值原样保留；格式 yyyy-MM-ddTHH:mm:ss，少量为 yyyy-MM-ddTHH:mm',
    transaction_time_et STRING COMMENT '交易时间（美东），由东八区换算，yyyy-MM-dd HH:mm:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '交易日期（美东），yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='Onerway 结算明细：按结算批次展开的逐笔交易，含各项费用与结算净额') LIFECYCLE 36500;
