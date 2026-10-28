-- dwd_trade_withdraw_audit_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_withdraw_audit_di(
    record_id BIGINT COMMENT '审计记录 ID，源自 withdraw_auto_approve_audit.id，主键',
    withdraw_id BIGINT COMMENT '提现单 ID，关联 dwd_trade_withdraw_di.withdraw_id；每单至多一行',
    user_id BIGINT COMMENT '提现用户 ID（女方）',
    app_name STRING COMMENT '用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；未命中为 unknown',
    amount DECIMAL(19,4) COMMENT '提现金额，美元',
    ab_group BIGINT COMMENT 'AB 实验分组：userId 个位数（0-9），仅实验组（auto_approve_digits）才会被自动处理',
    decision STRING COMMENT '决策结果：APPROVE 自动批、REJECT 自动拒、HUMAN 转人工',
    reason STRING COMMENT '决策原因：whitelist_hit 白名单命中、shadow_ban 影子封禁自动拒、ab_control_group 对照组、allow_payment_false、regulation、face_low、age_high、first_order、user_amount_limit_24h 用户 24h 额度熔断、haipay_balance_low、haipay_balance_unknown、concurrent_decision 并发锁冲突等；另有 *_query_failed、*_noop_or_failed 兜底原因',
    dry_run BOOLEAN COMMENT '是否模拟：true=只记录本会怎么判、未真正翻状态；false=真实执行',
    `snapshot` STRING COMMENT '决策时上下文快照 JSON，含 amount_limit_24h 当时生效的用户 24h 自动批上限',
    audit_time STRING COMMENT '审计时间，yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '审计日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='DWD 交易域提现自动审批审计明细表，一条审计记录一行') LIFECYCLE 36500;
