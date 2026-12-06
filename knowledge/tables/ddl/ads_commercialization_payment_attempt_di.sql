-- ads_commercialization_payment_attempt_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_commercialization_payment_attempt_di(
    channel STRING COMMENT '支付渠道：clink / onerway / waffo；汇总行为 ALL',
    order_result STRING COMMENT '订单终态：success / fail；汇总行为 ALL',
    attempt_no STRING COMMENT '累计支付尝试次数：字符串 1、2、3…，不设上限；汇总行为 ALL',
    order_count BIGINT COMMENT '订单数：该渠道在该日达到该终态且累计尝试 N 次的订单数'
)
PARTITIONED BY (
    pt STRING COMMENT '统计日期：订单最后一次支付尝试的美东日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='三方支付平台支付尝试次数日报：渠道 × 订单终态 × 尝试次数；美东交易日，币种 USD') LIFECYCLE 36500;
