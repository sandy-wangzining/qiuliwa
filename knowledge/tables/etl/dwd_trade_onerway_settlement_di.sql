-- dwd_trade_onerway_settlement_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- ============================================================================
-- Onerway 结算明细（DWD 层）
-- 上游：ods_onerway_settlement_details_json_di（json + pt，先删再填）
-- 口径：
-- 1. 主键 settlement_batch_id + transaction_id + transaction_type；同一笔会随 ODS 的滚动窗口
--    重复出现在多个分区，按 ODS 分区降序取最新一条。
--    注意 transaction_type 必须进主键：一笔拒付会同时产生 CB（拒付，带金额）与
--    CB_APPEAL（申诉，金额为 0）两条记录，只用 batch + txn 会把其中一条丢掉。
-- 2. pt 分区取交易时间的**美东日期**（America/New_York），由东八区的交易时间换算而来，
--    与业务日口径一致；东八原值同时保留在 transaction_time_gmt8。
-- 3. 源里金额是字符串且带 **6 位小数**（"16.935872"、"-0.319840"），统一转 decimal(19,6)；
--    用 (19,4) 会把结算金额/交换费等四舍五入（实测 5.2 万行对不上），与结算文件、老表都校验不过。
--    费率（fee_percentage / markup_percentage）源里是带 % 的百分数（"1.000000%"），保持 string 原值不转换。退款为负。
-- 4. 源字段名带空格/括号，取数写 '$.Settlement Date'，**不能加引号**
--    （写成 '$."Settlement Date"' 会静默取到 null）。
-- ============================================================================

create table if not exists dwd_trade_onerway_settlement_di (
    settlement_date                 string         comment '结算日期（源 Settlement Date），yyyy-MM-dd',
    settlement_batch_id             string         comment '结算批次号（源 Settlement Batch ID）',
    transaction_id                  string         comment '交易流水号（源 Transaction ID）',
    merchant_order_id               string         comment '商户订单号（源 Merchant Order ID）',
    product_type                    string         comment '产品类型（源 Production Type），如 CARD',
    card_type                       string         comment '卡组织：VISA、MASTERCARD 等',
    app_id                          string         comment '应用 ID（源 APP ID）',
    transaction_url                 string         comment '交易来源站点/应用地址',
    order_currency                  string         comment '订单币种',
    order_amount                    decimal(19,10) comment '订单金额，订单币种',
    transaction_type                string         comment '交易类型：SALE 支付、REFUND 退款、CB 拒付、CB_APPEAL 拒付申诉、APP_FEE、MONTHLY_FEE',
    transaction_status              string         comment '交易状态：S 成功、F 失败等，渠道原值',
    settlement_currency             string         comment '结算币种',
    transaction_amount              decimal(19,10) comment '交易金额，结算币种；退款为负',
    processing_fee_amount           decimal(19,10) comment '处理费，负数为向商户收取',
    fee_amount                      decimal(19,10) comment '手续费',
    interchange_fee_amount          decimal(19,10) comment '交换费（IC++ 模式）',
    scheme_fee_amount               decimal(19,10) comment '卡组织费（IC++ 模式）',
    markup_amount                   decimal(19,10) comment '加价（IC++ 模式）',
    deposit_amount                  decimal(19,10) comment '保证金',
    settlement_amount               decimal(19,10) comment '单笔结算金额 = 交易金额 + 各项费用',
    settlement_status               string         comment '结算状态：SETTLE/OPS/OP 等',
    wallet_type_code                string         comment '钱包类型码',
    merchant_order_time             string         comment '商户下单时间，yyyy-MM-dd HH:mm:ss',
    platform_type                   string         comment '平台类型，源里整列为空',
    platform_fee_amount             decimal(19,10) comment '平台费',
    fraud_administration_fee_amount decimal(19,10) comment '欺诈管理费',
    card_product                    string         comment '卡产品，渠道原值',
    card_category                   string         comment '卡类别，渠道原值：D/C/P 等',
    decision_management_fee_amount  decimal(19,10) comment '风控决策费',
    fee_percentage                  string         comment '手续费率（源原值，带 % 的百分数如 1.000000%；空串转 null）',
    markup_fixed_amount             decimal(19,10) comment '固定加价金额，源多为空串',
    markup_fixed_currency           string         comment '固定加价币种',
    markup_percentage               string         comment '加价率（源原值，带 % 的百分数如 1.000000%；空串转 null）',
    transaction_complete_time       string         comment '交易完成时间，yyyy-MM-ddTHH:mm:ss',
    original_transaction_id         string         comment '原交易流水号，退款/拒付关联',
    original_merchant_order_id      string         comment '原商户订单号（源 Original transaction merchant order ID）',
    remark                          string         comment '备注',
    other_charges_amount            decimal(19,10) comment '其他费用',
    transaction_time_gmt8           string         comment '交易时间（东八区），源值原样保留；格式 yyyy-MM-ddTHH:mm:ss，少量为 yyyy-MM-ddTHH:mm',
    transaction_time_et             string         comment '交易时间（美东），由东八区换算，yyyy-MM-dd HH:mm:ss'
)
comment 'Onerway 结算明细：按结算批次展开的逐笔交易，含各项费用与结算净额'
partitioned by (pt string comment '交易日期（美东），yyyyMMdd')
stored as aliorc
lifecycle 36500;

insert overwrite table dwd_trade_onerway_settlement_di partition (pt)
select
    nullif(get_json_object(json, '$.Settlement Date'), '') as settlement_date,
    nullif(get_json_object(json, '$.Settlement Batch ID'), '') as settlement_batch_id,
    nullif(get_json_object(json, '$.Transaction ID'), '') as transaction_id,
    nullif(get_json_object(json, '$.Merchant Order ID'), '') as merchant_order_id,
    nullif(get_json_object(json, '$.Production Type'), '') as product_type,
    nullif(get_json_object(json, '$.Card Type'), '') as card_type,
    nullif(get_json_object(json, '$.APP ID'), '') as app_id,
    nullif(get_json_object(json, '$.Transaction URL'), '') as transaction_url,
    nullif(get_json_object(json, '$.Order_Currency'), '') as order_currency,
    cast(get_json_object(json, '$.Order Amount') as decimal(19,10)) as order_amount,
    nullif(get_json_object(json, '$.Transaction Type'), '') as transaction_type,
    nullif(get_json_object(json, '$.Transaction Status'), '') as transaction_status,
    nullif(get_json_object(json, '$.Settlement Currency'), '') as settlement_currency,
    cast(get_json_object(json, '$.Transaction Amount') as decimal(19,10)) as transaction_amount,
    cast(get_json_object(json, '$.Processing Fee') as decimal(19,10)) as processing_fee_amount,
    cast(get_json_object(json, '$.Fee') as decimal(19,10)) as fee_amount,
    cast(get_json_object(json, '$.Interchange Fee') as decimal(19,10)) as interchange_fee_amount,
    cast(get_json_object(json, '$.Scheme Fee') as decimal(19,10)) as scheme_fee_amount,
    cast(get_json_object(json, '$.Markup') as decimal(19,10)) as markup_amount,
    cast(get_json_object(json, '$.Deposit') as decimal(19,10)) as deposit_amount,
    cast(get_json_object(json, '$.Settlement Amount') as decimal(19,10)) as settlement_amount,
    nullif(get_json_object(json, '$.Settlement Status'), '') as settlement_status,
    nullif(get_json_object(json, '$.Wallet Type Code'), '') as wallet_type_code,
    nullif(get_json_object(json, '$.Merchant Order Time'), '') as merchant_order_time,
    nullif(get_json_object(json, '$.Platform type'), '') as platform_type,
    cast(get_json_object(json, '$.Platform fee') as decimal(19,10)) as platform_fee_amount,
    cast(get_json_object(json, '$.Fraud Administration Fee') as decimal(19,10)) as fraud_administration_fee_amount,
    nullif(get_json_object(json, '$.card product'), '') as card_product,
    nullif(get_json_object(json, '$.card category'), '') as card_category,
    cast(get_json_object(json, '$.Decision management Fee') as decimal(19,10)) as decision_management_fee_amount,
    nullif(get_json_object(json, '$.Fee Percentage'), '') as fee_percentage,
    cast(get_json_object(json, '$.Markup Fixed amount') as decimal(19,10)) as markup_fixed_amount,
    nullif(get_json_object(json, '$.Markup Fixed currency'), '') as markup_fixed_currency,
    nullif(get_json_object(json, '$.Markup Percentage'), '') as markup_percentage,
    nullif(get_json_object(json, '$.Transaction complete time'), '') as transaction_complete_time,
    nullif(get_json_object(json, '$.Original transaction ID'), '') as original_transaction_id,
    nullif(get_json_object(json, '$.Original transaction merchant order ID'), '') as original_merchant_order_id,
    nullif(get_json_object(json, '$.Remark'), '') as remark,
    cast(get_json_object(json, '$.Other charges') as decimal(19,10)) as other_charges_amount,
    nullif(get_json_object(json, '$.Transaction Time (GMT+8)'), '') as transaction_time_gmt8,
    -- 东八 → UTC → 美东：to_utc_timestamp 按 Asia/Shanghai 解释原值转 UTC，再转美东，夏令时自动处理；源里 19 位带秒、16 位无秒，rpad 到 19 位补 ':00'。
    to_char(from_utc_timestamp(to_utc_timestamp(cast(rpad(translate(get_json_object(json, '$.Transaction Time (GMT+8)'), 'T', ' '), 19, ':00') as datetime), 'Asia/Shanghai'), 'America/New_York'), 'yyyy-mm-dd hh:mi:ss') as transaction_time_et,
    to_char(from_utc_timestamp(to_utc_timestamp(cast(rpad(translate(get_json_object(json, '$.Transaction Time (GMT+8)'), 'T', ' '), 19, ':00') as datetime), 'Asia/Shanghai'), 'America/New_York'), 'yyyymmdd') as pt
from sitindw.ods_onerway_settlement_details_json_di
where pt = '${bizdate}'
;
