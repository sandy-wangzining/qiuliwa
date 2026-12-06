-- dim_ab_group_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dim_ab_group_df(
    experiment_id BIGINT COMMENT '实验 ID',
    experiment_name STRING COMMENT '实验名称，可能改',
    group_id BIGINT COMMENT '分组 ID',
    group_name STRING COMMENT '分组名称',
    is_control INT COMMENT '是否对照组，1 是 0 否',
    ratio BIGINT COMMENT '分组比例里的份数',
    started_time STRING COMMENT '实验开始时间，yyyy-MM-dd HH:mi:ss，美东',
    ended_time STRING COMMENT '结束时间，yyyy-MM-dd HH:mi:ss，美东；运行中为空串',
    updated_time STRING COMMENT '本行最后改动时间，yyyy-MM-dd HH:mi:ss，美东'
)
PARTITIONED BY (
    pt STRING COMMENT '快照日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='实验分组维表，experiment × group 一行') LIFECYCLE 36500;
