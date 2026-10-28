-- dwd_llm_raw_hi
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_llm_raw_hi(
    call_ts TIMESTAMP COMMENT 'LLM 调用时间（源主键 1/3，不可变）——★ pt 的取值来源',
    trace_id STRING COMMENT '链路 ID（源主键 2/3）——下游按它关联',
    span_id STRING COMMENT 'span ID（源主键 3/3）',
    request STRING COMMENT 'LLM 请求体（大文本，体积主要来源；实测 ~9.3 KB/行、max 1.6 MB）',
    response STRING COMMENT 'LLM 响应体（大文本；实测 ~0.9 KB/行）'
)
PARTITIONED BY (
    pt STRING COMMENT '美东小时 yyyyMMddHH（America/New_York，DST 自适应）= TO_CHAR(call_ts,...,America/New_York)'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='llm_raw 按美东小时分区副本；pt = call_ts 的 America/New_York 小时(yyyyMMddHH)。由 ods_obs_observability_llm_raw_changelog_rt 整小时重建，供按小时裁剪读取') LIFECYCLE 36500;
