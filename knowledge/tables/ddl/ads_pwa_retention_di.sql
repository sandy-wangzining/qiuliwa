-- ads_pwa_retention_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_pwa_retention_di(
    face_score_type STRING COMMENT '颜值类型：小美、非小美、ALL 全部',
    retention_type STRING COMMENT '留存类型：新增留存（当前固定）',
    onboarding_cohort_users BIGINT COMMENT '新增人数（分应用首提 Cohort）：当日注册且当日历史首次申请金额严格等于对应首提档位的 PWA 女用户数，注册日与首次申请日均按美东自然日，不筛提现状态',
    onboarding_cohort_d1_users BIGINT COMMENT 'D1 留存人数：同一 D0 cohort 在 D0+1 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d1_rate DECIMAL(19,6) COMMENT 'D1 留存率：D1 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d3_users BIGINT COMMENT 'D3 留存人数：同一 D0 cohort 在 D0+3 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d3_rate DECIMAL(19,6) COMMENT 'D3 留存率：D3 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d4_users BIGINT COMMENT 'D4 留存人数：同一 D0 cohort 在 D0+4 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d4_rate DECIMAL(19,6) COMMENT 'D4 留存率：D4 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d5_users BIGINT COMMENT 'D5 留存人数：同一 D0 cohort 在 D0+5 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d5_rate DECIMAL(19,6) COMMENT 'D5 留存率：D5 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d6_users BIGINT COMMENT 'D6 留存人数：同一 D0 cohort 在 D0+6 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d6_rate DECIMAL(19,6) COMMENT 'D6 留存率：D6 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d7_users BIGINT COMMENT 'D7 留存人数：同一 D0 cohort 在 D0+7 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d7_rate DECIMAL(19,6) COMMENT 'D7 留存率：D7 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d14_users BIGINT COMMENT 'D14 留存人数：同一 D0 cohort 在 D0+14 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d14_rate DECIMAL(19,6) COMMENT 'D14 留存率：D14 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d30_users BIGINT COMMENT 'D30 留存人数：当前 D30 未实现，恒为 NULL',
    onboarding_cohort_d30_rate DECIMAL(19,6) COMMENT 'D30 留存率：当前 D30 未实现，恒为 NULL'
)
PARTITIONED BY (
    pt STRING COMMENT 'cohort 业务日期（D0），yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='PWA 女端新增用户留存日报（分应用首提 Cohort）') LIFECYCLE 36500;
