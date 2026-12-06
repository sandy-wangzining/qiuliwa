-- dwd_ab_enrollment_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_ab_enrollment_di(
    experiment_id BIGINT COMMENT '实验 ID',
    user_id BIGINT COMMENT '用户 ID，PG user_id 转 bigint',
    app_id BIGINT COMMENT 'App 编号，同 matrix_app_info.appid',
    group_id BIGINT COMMENT '分组 ID',
    service STRING COMMENT '接入方',
    first_exposed_time STRING COMMENT '首次曝光时间，yyyy-MM-dd HH:mi:ss，美东',
    created_time STRING COMMENT 'PG 写库时间，yyyy-MM-dd HH:mi:ss，美东；仅追溯/增量'
)
PARTITIONED BY (
    pt STRING COMMENT '首次曝光美东日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='实验进组明细，experiment × user 一行') LIFECYCLE 36500;
