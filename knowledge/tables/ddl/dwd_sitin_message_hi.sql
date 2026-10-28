-- dwd_sitin_message_hi
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_sitin_message_hi(
    message_id BIGINT COMMENT '消息唯一 id（Snowflake：41ms 时间戳 + 16 worker + 6 seq，时间有序≈append；全局唯一）',
    chat_id STRING COMMENT '会话 id：chat:{pairKey}；pairKey = 两用户 id 升序拼接（minId:maxId）；渠道无关',
    channel STRING COMMENT '渠道：tim（后续扩展 ig / snap）',
    dedup_key STRING COMMENT '入站去重键（TIM=MsgKey，IG=mid）',
    out_idem_key STRING COMMENT '出站幂等键（回声落库时从 CloudCustomData._mc 回填）',
    from_user_id BIGINT COMMENT '发送方用户 id',
    to_user_id BIGINT COMMENT '接收方用户 id',
    dh_user_id BIGINT COMMENT 'DH/女方人格账号（出站及女方相关时有值）',
    sender_role STRING COMMENT '发件人身份（落库时物化，下游免查 user:info）：real_male / female_host / dh / unknown',
    gender BIGINT COMMENT '发送方性别：1 男 / 2 女 / 3 非二元 / 0 未知',
    source_app BIGINT COMMENT '来源 App（user:info 的 appName 枚举；0 = unknown_app_name）',
    content_type BIGINT COMMENT '归一化语义类型（由 msg_type+sub_type 归一）：1 文本 / 2 图片 / 3 语音 / 4 视频 / 5 自定义 / 6 礼物 / 99 其它',
    msg_type STRING COMMENT 'TIM 原始元素类型（保真）',
    sub_type STRING COMMENT 'TIMCustomElem 的 Desc（保真）',
    content STRING COMMENT '消息文本内容',
    transcript STRING COMMENT '富媒体转写文本（视频通话由 user-service 异步回填）',
    transcript_status BIGINT COMMENT '转写状态：0 无需/未转 / 1 成功 / 2 失败放行 / 3 待回填 / 4 转写中',
    reply_to_message_id BIGINT COMMENT '引用（回复）的消息 id（无外键）',
    reason_type STRING COMMENT '端上呼叫原因（仅男端），原样落库',
    source_tag STRING COMMENT '出站业务标签（分析审计用）',
    biz_ext STRING COMMENT '消息级业务扩展（TIM CloudCustomData，JSON）',
    client_ip STRING COMMENT '发送方 IP（TIM ClientIP）',
    source_platform STRING COMMENT '来源平台（TIM OptPlatform）',
    recalled BOOLEAN COMMENT '是否已撤回',
    recalled_at TIMESTAMP COMMENT '撤回时间',
    delivery_status STRING COMMENT '出站投递状态（仅 out）：sent / delivered / failed',
    delivered_at TIMESTAMP COMMENT '投递成功时间',
    sent_at TIMESTAMP COMMENT '真实发送时刻（TIM MsgTime）—— 口径上「发送日」用它，不是 pt',
    created_at TIMESTAMP COMMENT '落库时刻 —— ★ pt 的取值来源（美东业务日就由它换算）',
    strategy STRING COMMENT '消息策略标签：normal_reply / male_dh_reply / timed_followup_minute / timed_followup_hour / timed_followup_day / chase_followup / pity_random_v2 / pity_random / greeting / manual_human / unknown；NULL = 系统/信令消息'
)
PARTITIONED BY (
    pt STRING COMMENT '美东时区 yyyyMMddHH'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='消息中心主表（PG message 实时镜像）按美东业务日分区副本；pt = TO_CHAR(created_at,"yyyyMMdd","America/New_York")') LIFECYCLE 36500;
