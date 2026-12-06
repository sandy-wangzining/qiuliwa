-- ads_core_index_total_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_core_index_total_di(
    male_uv BIGINT COMMENT '男 DAU，非 653834 App 的 app_launch 用户数，按 user_id 去重',
    female_uv BIGINT COMMENT '女 DAU，app_id = 653834 的 app_launch 用户数，按 user_id 去重',
    pay_amount DECIMAL(19,4) COMMENT '总收入，美元，不扣退款',
    fee_amount DECIMAL(19,4) COMMENT '渠道成本（抽成），美元，ios、android 退款冲减',
    refund_amount DECIMAL(19,4) COMMENT '退费金额，美元，正数',
    withdraw_amount DECIMAL(19,4) COMMENT '提现审批通过金额，美元，按创建日归集曾被批准的单（状态非 PENDING/REJECTED），含 FAILED/UNKNOWN',
    ad_spend_amount DECIMAL(19,4) COMMENT '投放成本，美元，account 层 spend 扣渠道返点（Facebook 3%、TikTok 4%）',
    female_ad_spend_amount DECIMAL(19,4) COMMENT '投放成本（女端 PWA），美元，product = savvy 的 spend，扣返点',
    male_ad_spend_amount DECIMAL(19,4) COMMENT '投放成本（男端消费端），美元，product != savvy 的 spend，扣返点',
    aliyun_bill_amount DECIMAL(19,4) COMMENT '阿里云账单应付金额，美元，仅我司花费',
    ai_amount DECIMAL(19,4) COMMENT '推理成本，美元，每日 LLM 推理成本折后（飞书表）',
    net_amount DECIMAL(19,4) COMMENT '净收入，美元，总收入减渠道成本减退费',
    gross_profit DECIMAL(19,4) COMMENT '业务毛利，美元，净收入减推理成本、PWA提现、阿里云账单',
    business_profit DECIMAL(19,4) COMMENT '业务利润，美元，业务毛利减投放成本总额'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='每日商业化核心指标汇总表（不区分 App）') LIFECYCLE 36500;
