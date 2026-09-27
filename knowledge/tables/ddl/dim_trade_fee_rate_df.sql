-- dim_trade_fee_rate_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dim_trade_fee_rate_df(
    channel STRING COMMENT '支付渠道：apple pay、google pay、waffo、onerway、payer_max、clink 等',
    rate DECIMAL(10,4) COMMENT '抽成费率，如 0.30 = 30%；填 0 表示不抽成；null 表示费率待定'
)
PARTITIONED BY (
    pt STRING COMMENT '快照日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='商业化抽成费率全量快照') LIFECYCLE 36500;
