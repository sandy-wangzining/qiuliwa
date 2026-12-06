-- ads_commercialization_settlement_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_commercialization_settlement_di(
    channel STRING COMMENT '渠道；clink / onerway / waffo，汇总值为ALL',
    pay_amount DECIMAL(19,6) COMMENT '指标名：收费额；成功支付金额合计，退款不扣减',
    pay_amount_share DECIMAL(19,6) COMMENT '指标名：占比；渠道收费额/当日总收费额',
    pay_count BIGINT COMMENT '指标名：支付成功笔数；订单/交易去重数',
    refund_amount DECIMAL(19,6) COMMENT '指标名：退款额；财务退款合计，含拒付/退单',
    refund_count BIGINT COMMENT '指标名：退款笔数；纯退款事件去重数',
    refund_rate DECIMAL(19,6) COMMENT '指标名：退费率（按金额）；退款额/收费额',
    refund_count_rate DECIMAL(19,6) COMMENT '指标名：退费率（按笔数）；退款笔数/支付成功笔数',
    chargeback_count BIGINT COMMENT '指标名：拒付笔数；Waffo 取 CHARGEBACK_ALERT 预警量',
    chargeback_rate DECIMAL(19,6) COMMENT '指标名：拒付率（按笔数）；拒付笔数/支付成功笔数',
    income_amount DECIMAL(19,6) COMMENT '指标名：净收入；收费额-退款额',
    fee_amount DECIMAL(19,6) COMMENT '指标名：渠道费；渠道费合计，正数展示',
    fee_rate DECIMAL(19,6) COMMENT '指标名：渠道费率；渠道费/收费额',
    actual_fee_rate DECIMAL(19,6) COMMENT '指标名：实际费率；渠道费/净收入',
    net_amount DECIMAL(19,6) COMMENT '指标名：结算额；收费额-退款额-渠道费',
    net_amount_source DECIMAL(19,6) COMMENT '表内结算额；Clink=Net settlement amount-Deposit amount；Waffo=Settlement Amount；Onerway=Settlement amount-Risk deposit',
    net_amount_diff DECIMAL(19,6) COMMENT '结算额核对；表内结算额-net_amount',
    settlement_rate DECIMAL(19,6) COMMENT '指标名：结算率；结算额/收费额'
)
PARTITIONED BY (
    pt STRING COMMENT '日期；交易日美东，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='三方支付平台净收入日报（渠道维度，含ALL汇总行；交易日美东，币种USD）') LIFECYCLE 36500;
