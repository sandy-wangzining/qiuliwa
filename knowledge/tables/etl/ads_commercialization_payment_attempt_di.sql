-- ads_commercialization_payment_attempt_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：sitindw.dwd_trade_clink_settlement_di、sitindw.dwd_trade_waffo_settlement_di、
--    sitindw.dwd_trade_onerway_settlement_di；仅取支付交易（payment / PAYMENT / SALE），币种 USD。
-- 2. 订单尝试次数：同一订单的支付交易行数。订单键：Clink、Waffo 取 order_id；Onerway 取 merchant_order_id
--    （Onerway 每次重试更换 Transaction ID，Merchant Order ID 保持不变）。
-- 3. 订单终态：任一尝试成功即 success，全部失败为 fail。成功判定：
--    Clink：20260929 及以后 order_status = 'Success'，之前 settlement_amount > 0；
--    Waffo：event_type 不属于 AUTHENTICATION_FAILURE / AUTHORIZATION_FAILURE；
--    Onerway：transaction_status = 'S'。
-- 4. 统计日期：取订单最后一次支付尝试的美东日期（pt），即终态日期；每日回刷最近 90 天，
--    覆盖跨天重试与源数据修正。
--    注意：只统计 90 天窗口内的尝试；跨窗口订单的 attempt_no 可能与全历史回溯结果不同，
--    全历史真值需要用回溯 SQL（把窗口改为全历史）重算。
-- 5. attempt_no：订单完成终态时的尝试序号，等于累计尝试次数，取值为字符串 '1'、'2'、'3'…，不设上限。
-- 6. 汇总层级：channel、order_result、attempt_no 任一为 'ALL' 即为该维度的汇总行，由 group by ... with cube 生成；
--    汇总行与明细行不可相加，看板按需选择层级。
-- 7. 数据核对：order_result = 'success' 且 attempt_no = 'ALL' 的订单数，按 pt、channel 与
--    ads_commercialization_settlement_di.pay_count 一致；同一 pt、channel、order_result 下，
--    attempt_no 不为 'ALL' 的订单数之和等于 attempt_no = 'ALL' 的订单数。
-- 8. 源数据说明：Clink 20260901 起结算文件仅有成功支付行，失败数为 0；
--    Clink 历史同一 Order ID 的重复行按尝试行数计数，与业务 Excel 口径一致。
-- 9. 时区边界：源账单按 UTC（Clink）或 UTC+8（Onerway、Waffo）切日，本表按美东日切日；
--    与 Excel 月报对账时，月初和月末会因日界不同产生差异，需先统一时区再比较。

create table if not exists ads_commercialization_payment_attempt_di (
    channel       string  comment '支付渠道：clink / onerway / waffo；汇总行为 ALL',
    order_result  string  comment '订单终态：success / fail；汇总行为 ALL',
    attempt_no    string  comment '累计支付尝试次数：字符串 1、2、3…，不设上限；汇总行为 ALL',
    order_count   bigint  comment '订单数：该渠道在该日达到该终态且累计尝试 N 次的订单数'
)
comment '三方支付平台支付尝试次数日报：渠道 × 订单终态 × 尝试次数；美东交易日，币种 USD'
partitioned by (pt string comment '统计日期：订单最后一次支付尝试的美东日期，yyyyMMdd')
stored as aliorc
lifecycle 36500
;

insert overwrite table ads_commercialization_payment_attempt_di partition (pt)
select
    coalesce(channel, 'ALL') as channel,
    coalesce(order_result, 'ALL') as order_result,
    coalesce(attempt_no, 'ALL') as attempt_no,
    sum(order_count) as order_count,
    pt
from (
    select
        pt,
        channel,
        case when is_success = 1 then 'success' else 'fail' end as order_result,
        attempt_no,
        count(1) as order_count
    from (
        select
            max(pt) as pt,
            channel,
            cast(count(1) as string) as attempt_no,
            max(is_success) as is_success
        from (
            select
                pt,
                'clink' as channel,
                order_id as order_key,
                case when (pt >= '20260929' and order_status = 'Success') or (pt < '20260929' and settlement_amount > 0) then 1 else 0 end as is_success
            from sitindw.dwd_trade_clink_settlement_di
            where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -89, 'dd'), 'yyyyMMdd')
              and pt <= '${bizdate}'
              and transaction_type = 'payment'
              and settlement_currency = 'USD'
              and order_id is not null

            union all

            select
                pt,
                'waffo' as channel,
                order_id as order_key,
                case when coalesce(event_type, '') not in ('AUTHENTICATION_FAILURE', 'AUTHORIZATION_FAILURE') then 1 else 0 end as is_success
            from sitindw.dwd_trade_waffo_settlement_di
            where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -89, 'dd'), 'yyyyMMdd')
              and pt <= '${bizdate}'
              and transaction_type = 'PAYMENT'
              and settlement_currency = 'USD'
              and order_id is not null

            union all

            select
                pt,
                'onerway' as channel,
                merchant_order_id as order_key,
                case when transaction_status = 'S' then 1 else 0 end as is_success
            from sitindw.dwd_trade_onerway_settlement_di
            where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -89, 'dd'), 'yyyyMMdd')
              and pt <= '${bizdate}'
              and transaction_type = 'SALE'
              and settlement_currency = 'USD'
              and merchant_order_id is not null
        ) t
        group by channel, order_key
    ) t
    group by pt, channel, case when is_success = 1 then 'success' else 'fail' end, attempt_no
) t
group by pt, channel, order_result, attempt_no with cube
having pt is not null
;
