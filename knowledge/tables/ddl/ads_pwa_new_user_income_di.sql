-- ads_pwa_new_user_income_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_pwa_new_user_income_di(
    face_score_type STRING COMMENT '颜值类型：小美、非小美、ALL 全部',
    register_type STRING COMMENT '注册时长类型：当日新增（即新增用户）、新增1-7天、新增7天以上、ALL 全部',
    income_users BIGINT COMMENT '有收入用户数：本单元 cohort 日有消息金或视频正向收入（并集去重）的用户数，留存比率的分母',
    message_income_users BIGINT COMMENT '消息金收入用户数：本单元 cohort 日有消息金正向流水的用户数，与视频人数可重叠',
    video_income_users BIGINT COMMENT '视频收入用户数：本单元 cohort 日有视频正向流水的用户数，与消息人数可重叠',
    new_income_users BIGINT COMMENT '新增且有收入：本单元新增用户中有消息金或视频正向收入的用户数（register_type = 当日新增 单元即文档口径）',
    new_users BIGINT COMMENT '新增用户数：cohort 日当天快照中注册日等于 cohort 日的 PWA 女端用户数（register_type = 当日新增 单元即文档口径）',
    new_income_rate DECIMAL(19,6) COMMENT '新增有收入渗透率：新增且有收入除以新增用户数，分母为 0 时为 NULL',
    only_message_users BIGINT COMMENT '仅消息金：本单元有收入用户中仅消息金有收入的人数（与仅视频互斥，两类都有的不计入）',
    only_video_users BIGINT COMMENT '仅视频：本单元有收入用户中仅视频有收入的人数（与仅消息金互斥，两类都有的不计入）',
    income_d1_users BIGINT COMMENT 'D1有收入人数：本单元有收入用户中 cohort 日 + 1 再次有收入的用户数，未观察为 NULL',
    income_d2_users BIGINT COMMENT 'D2有收入人数：本单元有收入用户中 cohort 日 + 2 再次有收入的用户数，未观察为 NULL',
    income_d3_users BIGINT COMMENT 'D3有收入人数：本单元有收入用户中 cohort 日 + 3 再次有收入的用户数，未观察为 NULL',
    income_d4_users BIGINT COMMENT 'D4有收入人数：本单元有收入用户中 cohort 日 + 4 再次有收入的用户数，未观察为 NULL',
    income_d5_users BIGINT COMMENT 'D5有收入人数：本单元有收入用户中 cohort 日 + 5 再次有收入的用户数，未观察为 NULL',
    income_d6_users BIGINT COMMENT 'D6有收入人数：本单元有收入用户中 cohort 日 + 6 再次有收入的用户数，未观察为 NULL',
    income_d7_users BIGINT COMMENT 'D7有收入人数：本单元有收入用户中 cohort 日 + 7 再次有收入的用户数，未观察为 NULL',
    income_d14_users BIGINT COMMENT 'D14有收入人数：本单元有收入用户中 cohort 日 + 14 再次有收入的用户数，未观察为 NULL',
    income_d1_rate DECIMAL(19,6) COMMENT 'D1 有收入率：D1有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL',
    income_d2_rate DECIMAL(19,6) COMMENT 'D2 有收入率：D2有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL',
    income_d3_rate DECIMAL(19,6) COMMENT 'D3 有收入率：D3有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL',
    income_d4_rate DECIMAL(19,6) COMMENT 'D4 有收入率：D4有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL',
    income_d5_rate DECIMAL(19,6) COMMENT 'D5 有收入率：D5有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL',
    income_d6_rate DECIMAL(19,6) COMMENT 'D6 有收入率：D6有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL',
    income_d7_rate DECIMAL(19,6) COMMENT 'D7 有收入率：D7有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL',
    income_d14_rate DECIMAL(19,6) COMMENT 'D14 有收入率：D14有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL',
    first_withdraw_users BIGINT COMMENT '新增注册人数（完成首次提现）：cohort 日当天注册且当天完成对应档位首次提现的用户数，首次提现金额 app 3/32/33 为 0.5 美元、app 113 为 1.4 美元，不筛提现状态'
)
PARTITIONED BY (
    pt STRING COMMENT 'cohort 业务日期（D0），yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='PWA 女端新增用户收入留存日报') LIFECYCLE 36500;
