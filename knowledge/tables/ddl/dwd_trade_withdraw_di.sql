-- dwd_trade_withdraw_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_trade_withdraw_di(
    withdraw_id BIGINT COMMENT '提现单 ID，源自 user_withdraw_task.id，业务主键',
    user_id BIGINT COMMENT '提现用户 ID（女方）',
    app_name STRING COMMENT '用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；未命中为 unknown',
    channel STRING COMMENT '打款渠道：paypal、haipay；空值输出 unknown',
    provider_withdraw_id STRING COMMENT '渠道方打款单号',
    `status` STRING COMMENT '任务状态：PENDING 待审核、APPROVED 待出金、SENDING 出金中、FINISHED 完成、FAILED 失败、REJECTED 拒绝、UNKNOWN 待人工处理',
    earning_type STRING COMMENT '收益来源类型：video 视频、ai_persona AI 人设、referral_bonus 推荐奖励',
    cashout_source STRING COMMENT '提现来源场景：NORMAL 常规、SIGN_UP 注册、ONBOARDING 新手引导；决定 HaiPay 打款路由',
    amount DECIMAL(19,4) COMMENT '提现金额，美元',
    ai_persona_amount DECIMAL(19,4) COMMENT '合并提现时从 ai_persona 池冻结的金额（video 部分 = amount 减此值）；单池提现为空',
    is_allow_payment INT COMMENT '是否允许打款：1 是，0 否；0 为可提现不打款（命中 shadow-ban 或风控 deny），即便批了也不会打钱',
    reason STRING COMMENT '失败或说明原因，自由文本（如 PayPal batch status: DENIED、No PayPal account bound）；无为空',
    ext STRING COMMENT '扩展信息 JSON：raw_resp 渠道原始响应或 payout_item 打款详情',
    create_time STRING COMMENT '任务创建时间，yyyy-MM-dd HH:mi:ss',
    update_time STRING COMMENT '任务更新时间，yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '创建日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='DWD 交易域用户提现/打款任务明细表，一笔提现申请一行') LIFECYCLE 36500;
