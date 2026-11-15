-- ads_core_index_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 支付明细来自 sitindw.dwd_trade_payment_di，退款明细来自 sitindw.dwd_trade_refund_di。
-- 2. DWD 已完成各来源内部去重，ADS 层不再进行跨来源去重。
-- 3. 报表粒度为 pt + app_name，仅按 App 维度汇总。
-- 4. group by pt, app_name with cube 生成 app_name = 'ALL' 的汇总数据。
-- 5. 总营收为支付金额，不扣除退款；退款金额为退款明细 amount 之和。
-- 6. 净营收 = 总营收 - 退款金额。
-- 7. iOS、Android、信用卡营收仅统计支付；unified 来源归入信用卡营收。
-- 8. 付费笔数按支付 DWD 明细行计数；付费用户数按支付 user_id 去重。
-- 9. 订阅营收、金币营收沿用支付 DWD 的 product_type。
-- 10. 新用户营收统计支付 DWD 中 is_new_user = 1 的支付金额。
-- 11. 每天回刷 bizdate 及之前 14 天，共 15 个 pt 分区。

create table if not exists ads_core_index_di (
    app_name                string        comment '产品名称，全部 App 汇总值为 ALL',
    pay_amount              decimal(19,4) comment '总营收，美元，不扣除退款',
    net_amount              decimal(19,4) comment '净营收，美元，总营收减退款金额',
    refund_amount           decimal(19,4) comment '退款金额，美元，正数',
    ios_pay_amount          decimal(19,4) comment 'iOS 营收，美元',
    android_pay_amount      decimal(19,4) comment 'Android 营收，美元',
    card_pay_amount         decimal(19,4) comment '信用卡营收，美元，统计 unified 支付',
    pay_count               bigint        comment '付费笔数，按支付 DWD 明细行计数',
    pay_uv                  bigint        comment '付费用户数，按支付 user_id 去重',
    subscription_pay_amount decimal(19,4) comment '订阅营收，美元',
    coin_pay_amount         decimal(19,4) comment '金币营收，美元',
    new_user_pay_amount     decimal(19,4) comment '新用户营收，美元，is_new_user = 1',
    refund_count            bigint        comment '退款笔数，按退款 DWD 明细行计数'
) comment '每日核心商业化指标报表'
partitioned by (pt string comment '业务日期，yyyyMMdd')
stored as aliorc
lifecycle 36500;

-- 动态分区写入，每天回刷过去15天；cube 生成各维度组合及 all 汇总。
insert overwrite table ads_core_index_di partition (pt)
select
    coalesce(app_name, 'ALL') as app_name,
    cast(round(coalesce(sum(case when event_type = 'PAYMENT' then amount else 0 end), 0), 4) as decimal(19,4)) as pay_amount,
    cast(round(coalesce(sum(case when event_type = 'PAYMENT' then amount else 0 end), 0) - coalesce(sum(case when event_type = 'REFUND' then amount else 0 end), 0), 4) as decimal(19,4)) as net_amount,
    cast(round(coalesce(sum(case when event_type = 'REFUND' then amount else 0 end), 0), 4) as decimal(19,4)) as refund_amount,
    cast(round(coalesce(sum(case when event_type = 'PAYMENT' and pay_source = 'ios' then amount else 0 end), 0), 4) as decimal(19,4)) as ios_pay_amount,
    cast(round(coalesce(sum(case when event_type = 'PAYMENT' and pay_source = 'android' then amount else 0 end), 0), 4) as decimal(19,4)) as android_pay_amount,
    cast(round(coalesce(sum(case when event_type = 'PAYMENT' and pay_source = 'unified' then amount else 0 end), 0), 4) as decimal(19,4)) as card_pay_amount,
    coalesce(sum(case when event_type = 'PAYMENT' then 1 else 0 end), 0) as pay_count,
    coalesce(count(distinct case when event_type = 'PAYMENT' then user_id end), 0) as pay_uv,
    cast(round(coalesce(sum(case when event_type = 'PAYMENT' and product_type = 'subscription' then amount else 0 end), 0), 4) as decimal(19,4)) as subscription_pay_amount,
    cast(round(coalesce(sum(case when event_type = 'PAYMENT' and product_type = 'coin' then amount else 0 end), 0), 4) as decimal(19,4)) as coin_pay_amount,
    cast(round(coalesce(sum(case when event_type = 'PAYMENT' and is_new_user = 1 then amount else 0 end), 0), 4) as decimal(19,4)) as new_user_pay_amount,
    coalesce(sum(case when event_type = 'REFUND' then 1 else 0 end), 0) as refund_count,
    pt
from (
    -- ================================================================
    -- 一、支付事件：直接使用支付 DWD。
    --
    -- 支付 DWD 已完成来源级去重：
    -- ios、android 保留源表每条有效记录；
    -- unified 按 provider_tx_id 分组并按 created_at desc 取最新记录。
    -- ADS 层按支付明细行计数，按 user_id 计算付费用户数。
    -- ================================================================
    select
        'PAYMENT' as event_type,
        user_id,
        app_name,
        pay_source,
        amount,
        product_type,
        is_new_user,
        pt
    from sitindw.dwd_trade_payment_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'

    union all

    -- ================================================================
    -- 二、退款事件：直接使用退款 DWD。
    --
    -- 退款 DWD 已完成来源级去重：
    -- ios 按 ios_transaction_id 去重；
    -- android 按通知 JSON 中的 orderId 去重；
    -- unified 按 provider_tx_id 去重。
    -- 退款金额为正数，仅参与退款金额、净营收和退款笔数计算。
    -- ================================================================
    select
        'REFUND' as event_type,
        user_id,
        app_name,
        pay_source,
        amount,
        product_type,
        is_new_user,
        pt
    from sitindw.dwd_trade_refund_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
) t
group by pt, app_name with cube
having pt is not null
;
