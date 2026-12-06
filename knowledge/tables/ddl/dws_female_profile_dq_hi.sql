-- dws_female_profile_dq_hi
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dws_female_profile_dq_hi(
    check_name STRING COMMENT '断言名',
    actual DOUBLE COMMENT '实测值',
    expect DOUBLE COMMENT '期望值/阈值',
    passed BOOLEAN COMMENT '是否通过',
    detail STRING COMMENT '失败时的上下文'
)
PARTITIONED BY (
    pt STRING COMMENT '美东小时 yyyyMMddHH = MAX_PT(hf)'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='女端画像链路·数据质量断言（feature_df -> pd_hf -> hf -> hf_5min）') LIFECYCLE 36500;
