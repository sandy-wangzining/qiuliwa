-- dwd_trade_pwa_balance_change_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_pwa_balance_change_di(
    record_id BIGINT COMMENT '源记录 ID，溯源 pwa_user_balance_change_history.id，全表唯一',
    from_user_id BIGINT COMMENT '资金来源方：入账为付款方（如男方），出账为本人；系统类 / 无来源为 -1、0 或本人',
    to_user_id BIGINT COMMENT '资金接收方：入账为余额归属人（女端收款），出账为对手方；无对手方为 -1、0 或本人',
    change_type STRING COMMENT '余额变动类型（PWA_USER_BALANCE_CHANGE_TYPE_*），含义见脚本头注释',
    balance_change DECIMAL(19,4) COMMENT '本次变动额，美元；正数入账、负数出账；最多 4 位小数',
    left_balance DECIMAL(19,4) COMMENT '变动后余额，美元；为 user_balance 按 balance_type 子账户（video/ai_persona/referral_bonus）快照，非账户总额',
    call_order_id BIGINT COMMENT '通话订单 ID（user_call_order.id），通话结算类流水写入',
    ins_exchange_order_id BIGINT COMMENT 'INS 兑换订单 ID（user_ins_exchange_order.id），INS 类流水写入',
    ext_id STRING COMMENT '外部/业务扩展 ID，回指来源单据；主要为 PWA4 流水携带',
    created_at STRING COMMENT '余额变动时间，yyyy-MM-dd HH:mi:ss，不做时区转换'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='DWD 交易域女端（PWA）用户美元余额变动流水明细表，一条余额变动流水一行') LIFECYCLE 36500;
