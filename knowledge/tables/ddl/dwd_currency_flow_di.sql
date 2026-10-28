-- dwd_currency_flow_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_currency_flow_di(
    id BIGINT COMMENT '流水 ID；主键',
    from_user_id BIGINT COMMENT '支出用户 ID；增加类流水可能为空',
    to_user_id BIGINT COMMENT '收入用户 ID；消耗类流水可能为空',
    `type` STRING COMMENT '货币变更类型；8 个实测取值',
    op_type TINYINT COMMENT '操作类型；1=增加 / 2=减少',
    coin_value BIGINT COMMENT '金币变动数量；正数，方向看 op_type',
    left_coin BIGINT COMMENT '金币余额（变动后）；—',
    ext STRING COMMENT '扩展信息',
    created_at STRING COMMENT '创建时间（源值）；yyyy-MM-dd HH:mi:ss，未做时区转换'
)
PARTITIONED BY (
    pt STRING COMMENT '源日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='货币（金币）流水表 —— 记录金币的每一次增加与减少，含买卖、赠送、签到、消息消耗等。 是分析金币消耗结构 / 经济系统健康度的表。') LIFECYCLE 36500;
