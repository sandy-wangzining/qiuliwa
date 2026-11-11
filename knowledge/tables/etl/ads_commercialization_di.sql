-- ads_commercialization_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 支付明细来自 dwd_trade_payment_di；ios、android 源表不去重，unified 按 provider_tx_id
--    分组并按 created_at desc 取最新记录。
-- 2. 退款明细来自 dwd_trade_refund_di；ios 按 ios_transaction_id 去重，android 按通知中的
--    orderId 去重，unified 按 provider_tx_id 去重，三类来源均按来源时间倒序取最新记录。
-- 3. 支付和退款均保留 user_id。支付和退款用户类型均使用各自 DWD 的 is_new_user 字段：
--    is_new_user = 1 为 new，否则为 old；不再关联 userinfo，也不使用 userinfo.user_type 字段。
-- 4. 日报按 dwd 的 app_name 汇总，不再次从 userinfo 取 App（App 白名单过滤已在 DWD 停用）。
-- 5. 抽成费率来自 dim_trade_fee_rate_df 最新分区（来源为 PG 表 minerva_fee_rate_config，配置优先、
--    缺键回落默认）；ios/android 退款对应冲减抽成，unified 退款不额外冲减网关抽成。
-- 6. 本任务每天回刷最近 15 个 pt 分区；退款 DWD 需确保对应历史分区已生成，否则日报无法补齐历史退款。
-- 7. 所有金额、笔数、人数、比率和抽成指标均以 0 兜底；没有支付或退款时不输出 null。

create table if not exists ads_commercialization_di (
    app_name      string        comment '产品维度，汇总值为ALL',
    platform      string        comment '平台：ios、android，汇总值为ALL',
    pay_source    string        comment '支付来源：ios、android（应用内购）、unified（三方网关/信用卡；项目内部名为 card），汇总值为ALL',
    channel       string        comment '支付渠道：apple pay、google pay、waffo、onerway、payer_max、clink，汇总值为ALL',
    user_type     string        comment '用户类型：new新用户、old老用户，汇总值为ALL',
    product_type  string        comment '商品类型：subscription订阅、coin金币，汇总值为ALL',
    pay_amount    decimal(19,4) comment '营收，美元，不扣退款',
    pay_count     bigint        comment '支付笔数',
    pay_uv        bigint        comment '付费用户数，仅统计支付事件中的user_id',
    refund_amount decimal(19,4) comment '退款金额，美元，按app、来源、渠道、用户类型和商品类型汇总',
    refund_count  bigint        comment '退款笔数，按app、来源、渠道、用户类型和商品类型汇总',
    refund_rate   decimal(19,4) comment '退款金额除以营收；营收为0时为0',
    fee_amount    decimal(19,4) comment '渠道抽成；按 channel 关联 dim_trade_fee_rate_df 最新分区的费率计算，ios/android 退款冲减对应抽成',
    net_amount    decimal(19,4) comment '预计到账：营收减渠道抽成减退款'
) comment '商业化每日收入退款报表'
partitioned by (pt string comment '分区日期，yyyyMMdd')
stored as aliorc
lifecycle 36500;

-- 动态分区写入，每天回刷过去15天；cube 生成各维度组合及 all 汇总。
insert overwrite table ads_commercialization_di partition (pt)
select
    app_name,
    platform,
    pay_source,
    channel,
    user_type,
    product_type,
    coalesce(pay_amount, 0) as pay_amount,
    coalesce(pay_count, 0) as pay_count,
    coalesce(pay_uv, 0) as pay_uv,
    coalesce(refund_amount, 0) as refund_amount,
    coalesce(refund_count, 0) as refund_count,
    cast(
        case
            when coalesce(pay_amount, 0) = 0 then 0
            else coalesce(refund_amount, 0) / coalesce(pay_amount, 0)
        end as decimal(19,4)
    ) as refund_rate,
    coalesce(fee_amount, 0) as fee_amount,
    cast(round(coalesce(pay_amount, 0) - coalesce(fee_amount, 0) - coalesce(refund_amount, 0), 4) as decimal(19,4)) as net_amount,
    pt
from (
    select
        pt,
        coalesce(app_name, 'ALL') as app_name,
        coalesce(platform, 'ALL') as platform,
        coalesce(pay_source, 'ALL') as pay_source,
        coalesce(channel, 'ALL') as channel,
        coalesce(user_type, 'ALL') as user_type,
        coalesce(product_type, 'ALL') as product_type,
        cast(round(coalesce(sum(case when event_type = 'PAYMENT' then amount else 0 end), 0), 4) as decimal(19,4)) as pay_amount,
        coalesce(sum(case when event_type = 'PAYMENT' then 1 else 0 end), 0) as pay_count,
        coalesce(count(distinct case when event_type = 'PAYMENT' then user_id end), 0) as pay_uv,
        cast(round(coalesce(sum(case when event_type = 'REFUND' then amount else 0 end), 0), 4) as decimal(19,4)) as refund_amount,
        coalesce(sum(case when event_type = 'REFUND' then 1 else 0 end), 0) as refund_count,
        cast(round(coalesce(sum(fee_amount), 0), 4) as decimal(19,4)) as fee_amount
    from (
        -- ================================================================
        -- 一、支付事件：直接使用 dwd_trade_payment_di，按 channel 关联费率维表。
        --
        -- 去重口径已在支付 DWD 完成：ios、android 保留源表每条有效记录；unified
        -- 按 provider_tx_id 分组并按 created_at desc 取 rn = 1。日报层不再跨来源或
        -- 跨订单去重，pay_count 按 DWD 明细行计数，pay_uv 按 user_id 去重。
        -- app_name、platform、amount、product_type 和 pt 均沿用支付 DWD；
        -- App 归属与白名单逻辑均已在支付 DWD 完成（白名单过滤已停用）。
        -- user_type 使用支付 DWD 的 is_new_user：1 为 new，否则为 old。
        -- 抽成：按 channel 关联 dim_trade_fee_rate_df 最新分区的费率计算；
        -- 费率待定或未关联时按 0 兜底。
        -- ================================================================
        select
            'PAYMENT' as event_type,
            t1.user_id,
            t1.app_name,
            t1.platform,
            t1.pay_source,
            t1.channel,
            case when t1.is_new_user = 1 then 'new' else 'old' end as user_type,
            t1.product_type,
            coalesce(t1.amount, 0) as amount,
            cast(coalesce(t1.amount, 0) * coalesce(t2.rate, 0) as decimal(19,4)) as fee_amount,
            t1.pt
        from sitindw.dwd_trade_payment_di t1
        left join (
            select
                channel,
                rate
            from sitindw.dim_trade_fee_rate_df
            where pt = max_pt('sitindw.dim_trade_fee_rate_df')
        ) t2
          on t1.channel = t2.channel
        where t1.pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'

        union all

        -- ================================================================
        -- 二、退款事件：直接使用 dwd_trade_refund_di，按 channel 关联费率维表。
        --
        -- 去重口径已在退款 DWD 完成：ios 按 ios_transaction_id、android 按通知 JSON
        -- 的 orderId、unified 按 provider_tx_id 分组，均按来源时间 desc 取最新记录。
        -- 日报层不再使用退款哨兵值，也不做全局去重；refund_count 按退款 DWD 行计数。
        -- user_id 是退款 DWD 保留的真实用户 ID，用户类型使用退款 DWD 的 is_new_user：
        -- is_new_user = 1 记为 new，否则记为 old，与支付 DWD 保持同一套判定规则。
        -- 退款 app_name、platform 直接沿用 DWD 最终 App 归属（用户表优先、源 App 兜底），
        -- 归属已在退款 DWD 完成，因此报表不会重复关联 userinfo。
        -- IAP 退款金额由 DWD 按商品价格维表估算，unified 退款使用网关真实 amount。
        -- ios/android 退款冲减对应抽成（负 fee_amount），unified 退款不额外冲减网关抽成。
        -- ================================================================
        select
            'REFUND' as event_type,
            t1.user_id,
            t1.app_name,
            t1.platform,
            t1.pay_source,
            t1.channel,
            case when t1.is_new_user = 1 then 'new' else 'old' end as user_type,
            t1.product_type,
            coalesce(t1.amount, 0) as amount,
            cast(
                case
                    when t1.pay_source in ('ios', 'android') then 0 - coalesce(t1.amount, 0) * coalesce(t2.rate, 0)
                    else 0
                end as decimal(19,4)
            ) as fee_amount,
            t1.pt
        from sitindw.dwd_trade_refund_di t1
        left join (
            select
                channel,
                rate
            from sitindw.dim_trade_fee_rate_df
            where pt = max_pt('sitindw.dim_trade_fee_rate_df')
        ) t2
          on t1.channel = t2.channel
        where t1.pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
    ) t
    group by pt, app_name, platform, pay_source, channel, user_type, product_type with cube
    having pt is not null
) t
;
