-- dim_trade_product_price_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dim_trade_product_price_df(
    app_id BIGINT COMMENT 'App ID，关联 matrix appid / dim_pub_app_df.app_id',
    product_id STRING COMMENT '商品 ID',
    price DECIMAL(10,2) COMMENT '配置价格，美元',
    product_type STRING COMMENT 'subscription 订阅，coin 金币'
)
PARTITIONED BY (
    pt STRING COMMENT '快照日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='商品价格全量快照') LIFECYCLE 36500;
