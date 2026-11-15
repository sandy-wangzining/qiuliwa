-- ads_core_index_total_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 报表粒度为 pt，不区分业务维度，每天一行。
-- 2. 支付明细来自 sitindw.dwd_trade_payment_di，退款明细来自 sitindw.dwd_trade_refund_di；
--    DWD 已完成来源内部去重，本层不再去重；支付、退款合并为事件流后按 channel
--    关联 sitindw.dim_trade_fee_rate_df 最新分区费率，维表只关联一次。
-- 3. 渠道成本：支付按费率计算；ios、android 退款冲减对应抽成（负值），unified 退款不冲减。
-- 4. 总收入为支付金额，不扣除退款；退费为退款明细 amount 之和（正数）；
--    净收入 = 总收入 - 退费。
-- 5. 男/女 DAU 来自 sitindw.dwd_byteplus_event_hi 的 app_launch 事件，按 user_id 去重：
--    app_id = 653834 记女，其余记男；男/女各自跨 App 去重，同一用户若活跃于男女两侧 App
--    会在两侧各计一次；该表 pt 为美东事件小时（yyyyMMddHH），取前 8 位汇总到天。
-- 6. 提现审批通过金额来自 sitindw.dwd_trade_withdraw_di，按 pt（创建日）归集状态非 PENDING/REJECTED 的单，
--    即"曾被批准"的金额；含 FAILED/UNKNOWN（批准后打款失败/未知）与 allow_payment=false 的单。
-- 7. 投放成本来自 sitindw.dwd_traffic_xmp_campaign_di（XMP 三渠道广告系列粒度，取 spend；该表不含 Google），并按渠道扣返点：
--    channel = 'facebook' 乘 0.97、channel = 'tiktok' 乘 0.96、其余渠道乘 1；
--    女端 PWA 为 coalesce(product_name, '') = ''（PWA 投放未挂产品）或 tolower(product_name) = 'smart reply'
--    或 tolower(product_name) like 'savvy%' 的 spend，男端消费端为不满足上述条件的其余 spend（女端 + 男端 = 投放总额）。
-- 8. 阿里云账单金额来自 sitindw.dwd_trade_aliyun_bill_di，按 pt（账单日）对 pretax_amount
--    （应付金额）求和；该 DWD 已过滤为我司花费（账号归属在 DWD 内完成）。
-- 9. 推理成本 ai_amount 来自 sitindw.dwd_trade_ai_cost_di，取 llm_after_discount_amount（每日 LLM
--    推理成本，折后）按 pt（成本日期）求和；业务毛利 = 净收入 - 渠道成本 - 推理成本 - PWA提现 - 阿里云账单，
--    业务利润 = 业务毛利 - 投放成本总额（= 女端投放 + 男端投放）。
-- 10. 所有金额、人数以 0 兜底；每天回刷 bizdate 及之前 14 天，共 15 个 pt 分区。

create table if not exists ads_core_index_total_di (
    male_uv                bigint        comment '男 DAU，非 653834 App 的 app_launch 用户数，按 user_id 去重',
    female_uv              bigint        comment '女 DAU，app_id = 653834 的 app_launch 用户数，按 user_id 去重',
    pay_amount             decimal(19,4) comment '总收入，美元，不扣退款',
    fee_amount             decimal(19,4) comment '渠道成本（抽成），美元，ios、android 退款冲减',
    refund_amount          decimal(19,4) comment '退费金额，美元，正数',
    withdraw_amount        decimal(19,4) comment '提现审批通过金额，美元，按创建日归集曾被批准的单（状态非 PENDING/REJECTED），含 FAILED/UNKNOWN',
    ad_spend_amount        decimal(19,4) comment '投放成本，美元，XMP 广告系列粒度 spend（不含 Google），按渠道扣返点（channel = \'facebook\' 乘 0.97、\'tiktok\' 乘 0.96、其余乘 1）',
    female_ad_spend_amount decimal(19,4) comment '投放成本（女端 PWA），美元，coalesce(product_name, \'\') = \'\'、tolower(product_name) = \'smart reply\' 或 tolower(product_name) like \'savvy%\' 的 spend，扣返点',
    male_ad_spend_amount   decimal(19,4) comment '投放成本（男端消费端），美元，不满足女端条件的其余 spend，扣返点',
    aliyun_bill_amount     decimal(19,4) comment '阿里云账单应付金额，美元，仅我司花费',
    ai_amount              decimal(19,4) comment '推理成本，美元，每日 LLM 推理成本折后（飞书表）',
    net_amount             decimal(19,4) comment '净收入，美元，总收入减退费',
    gross_profit           decimal(19,4) comment '业务毛利，美元，净收入减渠道成本、推理成本、PWA提现、阿里云账单',
    business_profit        decimal(19,4) comment '业务利润，美元，业务毛利减投放成本总额'
) comment '每日商业化核心指标汇总表（不区分 App）'
partitioned by (pt string comment '业务日期，yyyyMMdd')
stored as aliorc
lifecycle 36500;

-- 动态分区写入，每天回刷过去15天；六个来源（t1 交易 / t2 DAU / t3 提现 / t4 广告 / t5 阿里云账单 / t6 推理成本）按 pt 全外连接，缺失侧以 0 兜底。
insert overwrite table ads_core_index_total_di partition (pt)
select
    coalesce(t2.male_uv, 0) as male_uv,
    coalesce(t2.female_uv, 0) as female_uv,
    coalesce(t1.pay_amount, 0) as pay_amount,
    coalesce(t1.fee_amount, 0) as fee_amount,
    coalesce(t1.refund_amount, 0) as refund_amount,
    coalesce(t3.withdraw_amount, 0) as withdraw_amount,
    coalesce(t4.ad_spend_amount, 0) as ad_spend_amount,
    coalesce(t4.female_ad_spend_amount, 0) as female_ad_spend_amount,
    coalesce(t4.male_ad_spend_amount, 0) as male_ad_spend_amount,
    coalesce(t5.aliyun_bill_amount, 0) as aliyun_bill_amount,
    coalesce(t6.ai_amount, 0) as ai_amount,
    cast(coalesce(t1.pay_amount, 0) - coalesce(t1.refund_amount, 0) as decimal(19,4)) as net_amount,
    cast(coalesce(t1.pay_amount, 0) - coalesce(t1.fee_amount, 0) - coalesce(t1.refund_amount, 0) - coalesce(t6.ai_amount, 0) - coalesce(t3.withdraw_amount, 0) - coalesce(t5.aliyun_bill_amount, 0) as decimal(19,4)) as gross_profit,
    cast(coalesce(t1.pay_amount, 0) - coalesce(t1.fee_amount, 0) - coalesce(t1.refund_amount, 0) - coalesce(t6.ai_amount, 0) - coalesce(t3.withdraw_amount, 0) - coalesce(t5.aliyun_bill_amount, 0) - coalesce(t4.ad_spend_amount, 0) as decimal(19,4)) as business_profit,
    coalesce(t1.pt, t2.pt, t3.pt, t4.pt, t5.pt, t6.pt) as pt

-- t1 交易
from (
    select
        pt,
        cast(sum(case when event_type = 'PAYMENT' then amount else 0 end) as decimal(19,4)) as pay_amount,
        cast(
            sum(
                case
                    when event_type = 'PAYMENT' then amount * coalesce(rate, 0)
                    when event_type = 'REFUND' and pay_source in ('ios', 'android') then 0 - amount * coalesce(rate, 0)
                    else 0
                end
            ) as decimal(19,4)
        ) as fee_amount,
        cast(sum(case when event_type = 'REFUND' then amount else 0 end) as decimal(19,4)) as refund_amount
    from (
        -- 支付事件
        select
            'PAYMENT' as event_type,
            pt,
            channel,
            pay_source,
            coalesce(amount, 0) as amount
        from sitindw.dwd_trade_payment_di
        where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'

        union all

        -- 退款事件
        select
            'REFUND' as event_type,
            pt,
            channel,
            pay_source,
            coalesce(amount, 0) as amount
        from sitindw.dwd_trade_refund_di
        where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
    ) t1
    left join (
        select
            channel,
            rate
        from sitindw.dim_trade_fee_rate_df
        where pt = max_pt('sitindw.dim_trade_fee_rate_df')
    ) t2 on t1.channel = t2.channel
    group by pt
) t1

-- t2 DAU
full join (
    select
        substr(pt, 1, 8) as pt,
        count(distinct case when app_id <> 653834 then user_id end) as male_uv,
        count(distinct case when app_id = 653834 then user_id end) as female_uv
    from sitindw.dwd_byteplus_event_hi
    where pt between concat(to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd'), '00') and concat('${bizdate}', '23')
      and event = 'app_launch'
    group by substr(pt, 1, 8)
) t2 on t1.pt = t2.pt

-- t3 提现
full join (
    select
        pt,
        cast(sum(amount) as decimal(19,4)) as withdraw_amount
    from sitindw.dwd_trade_withdraw_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
      and `status` not in ('PENDING', 'REJECTED')
    group by pt
) t3 on coalesce(t1.pt, t2.pt) = t3.pt

-- t4 广告（XMP 三渠道，广告系列粒度）
full join (
    select
        pt,
        cast(sum(coalesce(spend, 0) * case channel when 'facebook' then 0.97 when 'tiktok' then 0.96 else 1 end) as decimal(19,4)) as ad_spend_amount,
        cast(sum(if(coalesce(product_name, '') = '' or tolower(product_name) = 'smart reply' or tolower(product_name) like 'savvy%', coalesce(spend, 0), 0) * case channel when 'facebook' then 0.97 when 'tiktok' then 0.96 else 1 end) as decimal(19,4)) as female_ad_spend_amount,
        cast(sum(if(coalesce(product_name, '') = '' or tolower(product_name) = 'smart reply' or tolower(product_name) like 'savvy%', 0, coalesce(spend, 0)) * case channel when 'facebook' then 0.97 when 'tiktok' then 0.96 else 1 end) as decimal(19,4)) as male_ad_spend_amount
    from sitindw.dwd_traffic_xmp_campaign_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
    group by pt
) t4 on coalesce(t1.pt, t2.pt, t3.pt) = t4.pt

-- 旧版投放口径（dwd_ug_ad_data_di account 层），已切换为 XMP 表（见上方 t4），注释保留备查：
-- t4 广告
-- full join (
--     select
--         pt,
--         cast(sum(coalesce(spend, 0) * case channel when 'Facebook' then 0.97 when 'TikTok' then 0.96 else 1 end) as decimal(19,4)) as ad_spend_amount,
--         cast(sum(if(tolower(get_json_object(payload, '$.product')) = 'savvy', coalesce(spend, 0), 0) * case channel when 'Facebook' then 0.97 when 'TikTok' then 0.96 else 1 end) as decimal(19,4)) as female_ad_spend_amount,
--         cast(sum(if(tolower(get_json_object(payload, '$.product')) != 'savvy', coalesce(spend, 0), 0) * case channel when 'Facebook' then 0.97 when 'TikTok' then 0.96 else 1 end) as decimal(19,4)) as male_ad_spend_amount
--     from sitindw.dwd_ug_ad_data_di
--     where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
--       and level = 'account'
--     group by pt
-- ) t4 on coalesce(t1.pt, t2.pt, t3.pt) = t4.pt

-- t5 阿里云账单
full join (
    select
        pt,
        cast(sum(pretax_amount) as decimal(19,4)) as aliyun_bill_amount
    from sitindw.dwd_trade_aliyun_bill_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
    group by pt
) t5 on coalesce(t1.pt, t2.pt, t3.pt, t4.pt) = t5.pt

-- t6 推理成本
full join (
    select
        pt,
        cast(sum(llm_after_discount_amount) as decimal(19,4)) as ai_amount
    from sitindw.dwd_trade_ai_cost_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
    group by pt
) t6 on coalesce(t1.pt, t2.pt, t3.pt, t4.pt, t5.pt) = t6.pt
;
