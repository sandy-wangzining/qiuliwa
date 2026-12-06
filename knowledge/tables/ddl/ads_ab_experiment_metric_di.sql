-- ads_ab_experiment_metric_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_ab_experiment_metric_di(
    experiment_id BIGINT COMMENT '实验 ID',
    group_id BIGINT COMMENT '分组 ID',
    app_id STRING COMMENT 'App 编号（dwd_ab_enrollment_di.app_id），ALL=不拆，0=未知',
    user_type STRING COMMENT '新老用户 new/old，ALL=不拆',
    metric_name STRING COMMENT '指标名',
    stat_time STRING COMMENT '统计截止时间 yyyy-MM-dd HH:mi:ss（美东）',
    user_uv BIGINT COMMENT '人数（分母），user_id 去重',
    value_sum DECIMAL(38,4) COMMENT '合计：所有人每用户值之和',
    value_sq_sum DECIMAL(38,4) COMMENT '平方和：每人值平方后求和',
    hit_user_uv BIGINT COMMENT '发生人数：是/否类满足条件的人数'
)
PARTITIONED BY (
    pt STRING COMMENT '美东日期 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='AB实验指标最新快照（每次5分钟覆盖）') LIFECYCLE 36500;
