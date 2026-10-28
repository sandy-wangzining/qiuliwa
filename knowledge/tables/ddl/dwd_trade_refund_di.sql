-- dwd_trade_refund_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_refund_di(
    record_id STRING COMMENT '源记录 ID，用于溯源：iOS/Android 为源表 id，Unified 为退款流水表 id',
    order_id STRING COMMENT '退款订单号：iOS 为 ios_transaction_id，Android 为通知 orderId，Unified 为 provider_tx_id',
    user_id BIGINT COMMENT '退款用户 ID，Android 通知源无用户时为空',
    app_name STRING COMMENT '产品名称，由 dim_pub_app_df 映射；无匹配为 unknown',
    platform STRING COMMENT '用户所属平台：ios、android，由 dim_pub_app_df 映射；无匹配为 unknown',
    product_id STRING COMMENT '商品 ID',
    product_type STRING COMMENT '商品类型：subscription 订阅，coin 金币；无匹配为 unknown',
    pay_source STRING COMMENT '支付来源：ios、android 为应用内购，unified 为三方网关/信用卡支付',
    channel STRING COMMENT '退款渠道：内购为 apple pay/google pay，unified 为网关名：waffo、onerway、payer_max、clink',
    pay_method STRING COMMENT '支付方式，仅 Unified 有值：APPLE_PAY、GOOGLE_PAY、CREDIT_CARD 等',
    currency STRING COMMENT '交易币种，仅 Unified 有值，如 USD',
    amount DECIMAL(19,4) COMMENT '退款金额，美元，正数；Unified 为真实金额，IAP 取自商品价格维表最新分区（2026-09-29 起），未命中为 0',
    is_new_user INT COMMENT '是否新用户：1 是，0 否（退款日与 userinfo.created_at 同天）',
    refund_time STRING COMMENT '退款时间，yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '退款日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='商业化营收的退款明细事实表：把三条链路的退款（iOS 内购退款、Android 内购退款、 unified 网关退款）union all 成同构明细，供 ads_core_index_di / ads_commercialization_di 计算 refund_amount / refund_count / refund_rate / 净营收。') LIFECYCLE 36500;
