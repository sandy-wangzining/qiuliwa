-- dwd_trade_ai_cost_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_ai_cost_di(
    cost_date STRING COMMENT '成本日期（美国时间），yyyy-MM-dd',
    llm_before_discount_amount DECIMAL(19,4) COMMENT '每日 LLM 推理成本，折前（美元）',
    llm_after_discount_amount DECIMAL(19,4) COMMENT '每日 LLM 推理成本，折后（美元）',
    ai_asset_before_discount_amount DECIMAL(19,4) COMMENT 'AI 素材推理成本，折前（美元）',
    ai_asset_after_discount_amount DECIMAL(19,4) COMMENT 'AI 素材推理成本，折后（美元）',
    coding_before_discount_amount DECIMAL(19,4) COMMENT '员工 coding 推理成本，折前（美元）',
    coding_after_discount_amount DECIMAL(19,4) COMMENT '员工 coding 推理成本，折后（美元）'
)
PARTITIONED BY (
    pt STRING COMMENT '成本日期（美国时间），yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='每日推理成本汇总（来源飞书多维表格；按成本日期分区，每次全量重刷）') LIFECYCLE 36500;
