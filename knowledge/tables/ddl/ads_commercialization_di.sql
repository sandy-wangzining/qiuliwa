-- ads_commercialization_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_commercialization_di(
    app_name STRING COMMENT '产品维度，汇总值为ALL',
    platform STRING COMMENT '平台：ios、android，汇总值为ALL',
    pay_source STRING COMMENT '支付来源：ios、android、unified（线上信用卡；项目内部名称为card），汇总值为ALL',
    channel STRING COMMENT '支付渠道：apple pay、google pay、waffo、onerway、payer_max、clink，汇总值为ALL',
    user_type STRING COMMENT '用户类型：new新用户、old老用户，汇总值为ALL',
    product_type STRING COMMENT '商品类型：subscription订阅、coin金币，汇总值为ALL',
    pay_amount DECIMAL(19,4) COMMENT '营收，美元，不扣退款',
    pay_count BIGINT COMMENT '支付笔数',
    pay_uv BIGINT COMMENT '付费用户数，仅统计支付事件中的user_id',
    refund_amount DECIMAL(19,4) COMMENT '退款金额，美元，按app、来源、渠道、用户类型和商品类型汇总',
    refund_count BIGINT COMMENT '退款笔数，按app、来源、渠道、用户类型和商品类型汇总',
    refund_rate DECIMAL(19,4) COMMENT '退款金额除以营收；营收为0时为0',
    fee_amount DECIMAL(19,4) COMMENT '渠道抽成；ios按营收减退款的30%，android按28%，unified按网关计费：waffo 13%、onerway 8%、payer_max 6%、clink 7% 注意： 注释已过期',
    net_amount DECIMAL(19,4) COMMENT '预计到账：营收减渠道抽成减退款'
)
PARTITIONED BY (
    pt STRING COMMENT '分区日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='含渠道抽成的收入报表：在 ads_core_index_di 那套营收/退款指标上，再按 平台 / 支付来源 / 渠道 / 用户类型 / 商品类型拆开，并算出渠道抽成 fee_amount 与预计到账 net_amount。') LIFECYCLE 36500;
