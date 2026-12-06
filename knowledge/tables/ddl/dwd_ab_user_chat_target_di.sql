-- dwd_ab_user_chat_target_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_ab_user_chat_target_di(
    experiment_id BIGINT COMMENT '实验 ID',
    user_id BIGINT COMMENT '用户 ID',
    target_id STRING COMMENT '聊天对象 ID（事件 params.target_id）',
    first_seen_time STRING COMMENT '首次出现时间，美东 yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT 'first_seen 美东日期 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='AB实验用户-聊天对象台账（按 first_seen 去重）') LIFECYCLE 36500;
