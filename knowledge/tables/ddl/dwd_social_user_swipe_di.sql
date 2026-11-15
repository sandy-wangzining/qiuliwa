-- dwd_social_user_swipe_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_social_user_swipe_di(
    record_id BIGINT COMMENT '源记录 ID（user_swipe_history.id）',
    source_event_id STRING COMMENT '源划卡事件幂等键',
    swipe_user_id BIGINT COMMENT '划卡男用户 ID',
    target_user_id BIGINT COMMENT '被划目标用户 ID',
    target_type STRING COMMENT '目标类型：pwa（真人女）/ dh（数字人）',
    card_type STRING COMMENT '卡片类型：online_real / offline_real / dh',
    swipe_action BIGINT COMMENT '划卡动作：1 右滑，2 左滑',
    view_duration_ms BIGINT COMMENT '卡片浏览时长，毫秒',
    swipe_time STRING COMMENT '划卡时间，yyyy-MM-dd HH:mi:ss，美东',
    target_username STRING COMMENT '划卡当刻目标用户名快照',
    create_time STRING COMMENT '记录落库时间，yyyy-MM-dd HH:mi:ss，美东',
    match_status BIGINT COMMENT '匹配状态：0=NONE，1=INSTANT，2=DELAYED',
    matched_time STRING COMMENT '匹配完成时间，yyyy-MM-dd HH:mi:ss，美东；未匹配为 NULL',
    update_time STRING COMMENT '记录更新时间，yyyy-MM-dd HH:mi:ss，美东'
)
PARTITIONED BY (
    pt STRING COMMENT '划卡日期 yyyyMMdd（美东）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='Dora 用户划卡历史明细表，一条划卡记录一行') LIFECYCLE 36500;
