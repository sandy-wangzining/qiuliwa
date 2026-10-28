-- dwd_trade_pwa_message_revenue_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_pwa_message_revenue_di(
    record_id BIGINT COMMENT '源记录 ID，溯源 ai_persona_message_revenue.id，全表唯一',
    female_user_id BIGINT COMMENT '收益方用户 ID（女方，PWA 端）',
    male_user_id BIGINT COMMENT '对话男方用户 ID',
    session_key STRING COMMENT '会话键，女方与男方用户 ID 小号在前、下划线拼接',
    msg_index BIGINT COMMENT '会话内消息循环序号 1..20（仅 tim 来源）；其他来源恒 0',
    `source` STRING COMMENT '消息来源：tim dating app、ce IG CE、ig IG 托管、pwa4 Sitin4.0',
    msg STRING COMMENT '消息内容（男方侧）；ce、pwa4 来源为空',
    ai_msg STRING COMMENT 'AI 消息内容；ce、pwa4 来源为空',
    amount DECIMAL(19,4) COMMENT '消息收益金额，美元；源单位为 1/10000 美元；负数表示冲正/扣回',
    ce_request_id BIGINT COMMENT 'CE 请求发起方用户 ID，等于 male_user_id 或 female_user_id（仅 ce 来源）',
    created_at STRING COMMENT '记录创建时间，yyyy-MM-dd HH:mi:ss，不做时区转换',
    updated_at STRING COMMENT '记录更新时间，yyyy-MM-dd HH:mi:ss，不做时区转换'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='DWD 交易域女端（PWA）AI Persona 消息收益明细表，一条消息收益记录一行') LIFECYCLE 36500;
