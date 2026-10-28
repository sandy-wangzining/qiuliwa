-- dwd_trade_payment_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_payment_di(
    record_id STRING COMMENT '源记录 ID，用于溯源：iOS/Android 为源表 id，Unified 为交易流水表 id',
    order_id STRING COMMENT '支付订单号：iOS 为 ios_transaction_id，Android 为源表 order_id，Unified 为 provider_tx_id',
    user_id BIGINT COMMENT '支付用户 ID',
    app_name STRING COMMENT '产品名称，由 dim_pub_app_df 按 userinfo.app_name 映射；无匹配为 unknown',
    platform STRING COMMENT '用户所属平台：ios、android，由 dim_pub_app_df 映射；无匹配为 unknown',
    product_id STRING COMMENT '商品 ID',
    product_type STRING COMMENT '商品类型：subscription 订阅，coin 金币；无匹配为 unknown',
    pay_source STRING COMMENT '支付来源：ios、android 为应用内购，unified 为三方网关/信用卡支付',
    channel STRING COMMENT '支付渠道：内购为 apple pay/google pay，unified 为网关名：waffo、onerway、payer_max、clink',
    pay_method STRING COMMENT '支付方式，仅 Unified 有值：APPLE_PAY、GOOGLE_PAY、CREDIT_CARD 等',
    currency STRING COMMENT '交易币种，仅 Unified 有值，如 USD',
    amount DECIMAL(19,4) COMMENT '支付金额，美元；Unified 为真实金额，IAP 取自商品价目表最新分区（2026-09-29 起），未命中为 0',
    is_new_user INT COMMENT '是否新用户：1 是，0 否（支付日与 userinfo.created_at 同天）',
    pay_time STRING COMMENT '支付时间，yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '支付日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='商业化营收的支付明细事实表：把三条互不相干的支付链路（iOS 内购、Android 内购、 unified 三方网关/信用卡）union all 成一张同构明细，统一 pay_source / channel / amount / app_name 口径，供 ads_core_index_di（按 App）与 ads_commercialization_di（分渠道含抽成）汇总。') LIFECYCLE 36500;
