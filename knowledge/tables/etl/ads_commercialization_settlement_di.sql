-- ads_commercialization_settlement_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：sitindw.dwd_trade_clink_settlement_di、sitindw.dwd_trade_waffo_settlement_di、
--    sitindw.dwd_trade_onerway_settlement_di。
-- 2. 时间口径：交易日（美东时间），pt=yyyyMMdd；本节点按日生成，每个渠道一行 + 一行 ALL。
--    每天回刷最近 90 天（bizdate-89 ~ bizdate），承接结算、退款、拒付的滞后修正。
--    历史回溯：将三个渠道子查询的 pt 窗口统一改为 '20200101' 至 '20991231' 后执行本 SQL，
--    一次覆盖全部历史分区；日常调度仍保持 90 天窗口不变。
-- 3. 收费额=用户实付，退款不扣减；退款额=财务退款合计（含拒付）；净收入=收费额-退款额；
--    结算额=净收入-渠道费。
-- 4. 指标与笔数口径：
--    pay_amount/pay_count：成功支付，使用同一过滤条件。
--      Clink：20260929 起 order_status='Success'，之前 settlement_amount > 0；
--      Waffo：排除 AUTHENTICATION_FAILURE / AUTHORIZATION_FAILURE；
--      Onerway：SALE 且 transaction_status='S'。
--    refund_amount：财务退款额（Clink refund+dispute；Waffo REFUND+CHARGEBACK，*_CB_AMOUNT_REFUND 按负退款冲回；Onerway REFUND+CB，CB_APPEAL_SUCCESS 按负退款冲回）。
--    refund_count：纯退款笔数（Clink refund；Waffo REFUND；Onerway REFUND），不含拒付；
--      拒付笔数看 chargeback_count。
--    chargeback_count：拒付笔数（Clink dispute；Waffo CHARGEBACK_ALERT；Onerway CB）。
--    fee_amount/net_amount_source：全类型金额，不对应笔数。
--    说明：退款金额是财务合计口径（含拒付），退款笔数按事件拆分，两者不是同一事件集；
--    若需要退款/拒付金额也一一对应，需新增 chargeback_amount 字段。
-- 5. Clink 源文件自 20260929 起提供 order_status：pay_amount/pay_count 使用同一条件；
--    实测 20260929-20261018 两种口径完全一致（均为 49,971 单）。
--    8 月与 Excel 30 列明细核对：Excel 成功 32,586 单全部命中，DWD 多出的 944 单不在 Excel 明细中。
-- 6. Onerway 退款额=REFUND+CB（S 状态），CB_APPEAL_SUCCESS 按负退款冲回；退款笔数仅统计 REFUND，拒付笔数取 CB；
--    CB_APPEAL 金额为 0，不计退款。2026-08 没有 REFUND，退款额 2,732.63、退款笔数 0。
-- 7. 汇总行 channel='ALL'，由 group by pt, channel with cube 生成；比率按汇总后的金额/笔数重算。
-- 8. net_amount_diff=表内结算额-net_amount。当前全历史为 0；非 0 时先检查税：
--    Clink 的 Net settlement 含 tax_settlement_amount，Waffo 的 Settlement 已扣税；
--    ALL 行可能正负抵消，核对以渠道行为准。
-- 9. 首次上线前确认目标表不存在；若已有旧结构，先 drop 再建（create table if not exists 不会调整列顺序）。
-- 10. 精度统一：金额、比率/占比均为 decimal(19,6)，笔数为 bigint。

create table if not exists ads_commercialization_settlement_di (
    channel             string          comment '渠道：clink / onerway / waffo，汇总值为ALL',
    pay_amount          decimal(19,6)   comment '指标名：收费额；成功支付金额合计，退款不扣减',
    pay_amount_share    decimal(19,6)   comment '指标名：占比；渠道收费额/当日总收费额',
    pay_count           bigint          comment '指标名：支付成功笔数；订单/交易去重数',
    refund_amount       decimal(19,6)   comment '指标名：退款额；财务退款合计，含拒付/退单',
    refund_count        bigint          comment '指标名：退款笔数；纯退款事件去重数',
    refund_rate         decimal(19,6)   comment '指标名：退费率（按金额）；退款额/收费额',
    refund_count_rate   decimal(19,6)   comment '指标名：退费率（按笔数）；退款笔数/支付成功笔数',
    chargeback_count    bigint          comment '指标名：拒付笔数；Waffo 取 CHARGEBACK_ALERT 预警量',
    chargeback_rate     decimal(19,6)   comment '指标名：拒付率（按笔数）；拒付笔数/支付成功笔数',
    income_amount       decimal(19,6)   comment '指标名：净收入；收费额-退款额',
    fee_amount          decimal(19,6)   comment '指标名：渠道费；渠道费合计，正数展示',
    fee_rate            decimal(19,6)   comment '指标名：渠道费率；渠道费/收费额',
    actual_fee_rate     decimal(19,6)   comment '指标名：实际费率；渠道费/净收入',
    net_amount          decimal(19,6)   comment '指标名：结算额；收费额-退款额-渠道费',
    net_amount_source   decimal(19,6)   comment '表内结算额；Clink=Net settlement amount-Deposit amount；Waffo=Settlement Amount；Onerway=Settlement amount-Risk deposit',
    net_amount_diff     decimal(19,6)   comment '结算额核对；表内结算额-net_amount',
    settlement_rate     decimal(19,6)   comment '指标名：结算率；结算额/收费额'
)
comment '三方支付平台净收入日报（渠道维度，含ALL汇总行；交易日美东，币种USD）'
partitioned by (pt string comment '日期；交易日美东，yyyyMMdd')
stored as aliorc
lifecycle 36500
;

insert overwrite table ads_commercialization_settlement_di partition (pt)
select
    coalesce(channel, 'ALL') as channel,
    cast(pay_amount as decimal(19,6)) as pay_amount,
    case
        when sum(case when channel is not null then pay_amount else 0 end) over (partition by pt) = 0 then 0
        else cast(pay_amount / sum(case when channel is not null then pay_amount else 0 end) over (partition by pt) as decimal(19,6))
    end as pay_amount_share,
    pay_count,
    cast(refund_amount as decimal(19,6)) as refund_amount,
    refund_count,
    case when pay_amount = 0 then 0 else cast(refund_amount / pay_amount as decimal(19,6)) end as refund_rate,
    case when pay_count = 0 then 0 else cast(refund_count / pay_count as decimal(19,6)) end as refund_count_rate,
    chargeback_count,
    case when pay_count = 0 then 0 else cast(chargeback_count / pay_count as decimal(19,6)) end as chargeback_rate,
    cast(pay_amount - refund_amount as decimal(19,6)) as income_amount,
    cast(fee_amount as decimal(19,6)) as fee_amount,
    case when pay_amount = 0 then 0 else cast(fee_amount / pay_amount as decimal(19,6)) end as fee_rate,
    case when pay_amount - refund_amount = 0 then 0 else cast(fee_amount / (pay_amount - refund_amount) as decimal(19,6)) end as actual_fee_rate,
    cast(pay_amount - refund_amount - fee_amount as decimal(19,6)) as net_amount,
    cast(net_amount_source as decimal(19,6)) as net_amount_source,
    cast(net_amount_source - (pay_amount - refund_amount - fee_amount) as decimal(19,6)) as net_amount_diff,
    case when pay_amount = 0 then 0 else cast((pay_amount - refund_amount - fee_amount) / pay_amount as decimal(19,6)) end as settlement_rate,
    pt
from (
    select
        pt,
        channel,
        sum(pay_amount) as pay_amount,
        sum(pay_count) as pay_count,
        sum(refund_amount) as refund_amount,
        sum(refund_count) as refund_count,
        sum(chargeback_count) as chargeback_count,
        sum(fee_amount) as fee_amount,
        sum(net_amount_source) as net_amount_source
    from (
        -- Clink：payment 收费；refund/dispute 退款额；fee_amount 全类型取负为渠道费
        select
            pt,
            'clink' as channel,
            cast(coalesce(sum(case when transaction_type = 'payment' and ((pt >= '20260929' and order_status = 'Success') or (pt < '20260929' and settlement_amount > 0)) then settlement_amount else 0 end), 0) as decimal(19,6)) as pay_amount,
            count(distinct case when transaction_type = 'payment' and ((pt >= '20260929' and order_status = 'Success') or (pt < '20260929' and settlement_amount > 0)) then order_id end) as pay_count,
            cast(coalesce(sum(case when transaction_type in ('refund', 'dispute') then -settlement_amount else 0 end), 0) as decimal(19,6)) as refund_amount,
            count(distinct case when transaction_type = 'refund' then order_id end) as refund_count,
            count(distinct case when transaction_type = 'dispute' then order_id end) as chargeback_count,
            cast(coalesce(sum(-fee_amount), 0) as decimal(19,6)) as fee_amount,
            cast(coalesce(sum(net_settlement_amount), 0) - coalesce(sum(deposit_amount), 0) as decimal(19,6)) as net_amount_source
        from sitindw.dwd_trade_clink_settlement_di
        where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -89, 'dd'), 'yyyyMMdd')
          and pt <= '${bizdate}'
          and settlement_currency = 'USD'
        group by pt

        union all

        -- Waffo：PAYMENT 收费；REFUND/CHARGEBACK 退款额（FIRST/SECOND_CB_AMOUNT_REFUND 按负退款冲回）；CHARGEBACK_ALERT 拒付笔数
        select
            pt,
            'waffo' as channel,
            cast(coalesce(sum(case when transaction_type = 'PAYMENT' and coalesce(event_type, '') not in ('AUTHENTICATION_FAILURE', 'AUTHORIZATION_FAILURE') then order_amount_settle else 0 end), 0) as decimal(19,6)) as pay_amount,
            count(distinct case when transaction_type = 'PAYMENT' and coalesce(event_type, '') not in ('AUTHENTICATION_FAILURE', 'AUTHORIZATION_FAILURE') then order_id end) as pay_count,
            cast(coalesce(sum(case
                when transaction_type = 'REFUND' then order_amount_settle
                when transaction_type = 'CHARGEBACK' and event_type in ('FIRST_CB_AMOUNT_REFUND', 'SECOND_CB_AMOUNT_REFUND') then -order_amount_settle
                when transaction_type = 'CHARGEBACK' then order_amount_settle
                else 0 end), 0) as decimal(19,6)) as refund_amount,
            count(distinct case when transaction_type = 'REFUND' then order_id end) as refund_count,
            count(distinct case when transaction_type = 'CHARGEBACK_ALERT' then order_id end) as chargeback_count,
            cast(coalesce(sum(fee_amount_settle), 0) as decimal(19,6)) as fee_amount,
            cast(coalesce(sum(settlement_amount), 0) as decimal(19,6)) as net_amount_source
        from sitindw.dwd_trade_waffo_settlement_di
        where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -89, 'dd'), 'yyyyMMdd')
          and pt <= '${bizdate}'
          and settlement_currency = 'USD'
        group by pt

        union all

        -- Onerway：Sale/Succeeded 收费；REFUND+CB/Succeeded 退款额（CB_APPEAL_SUCCESS 按负退款冲回）；退款笔数仅统计 REFUND，拒付笔数取 CB
        -- 渠道费=除 Risk deposit（deposit_amount）外的各项费用之和
        select
            pt,
            'onerway' as channel,
            cast(coalesce(sum(case when transaction_type = 'SALE' and transaction_status = 'S' then transaction_amount else 0 end), 0) as decimal(19,6)) as pay_amount,
            count(distinct case when transaction_type = 'SALE' and transaction_status = 'S' then transaction_id end) as pay_count,
            cast(coalesce(sum(case
                when transaction_type in ('REFUND', 'CB') and transaction_status = 'S' then -transaction_amount
                when transaction_type = 'CB_APPEAL_SUCCESS' and transaction_status = 'S' then -transaction_amount
                else 0 end), 0) as decimal(19,6)) as refund_amount,
            count(distinct case when transaction_type = 'REFUND' and transaction_status = 'S' then transaction_id end) as refund_count,
            count(distinct case when transaction_type = 'CB' and transaction_status = 'S' then transaction_id end) as chargeback_count,
            cast(coalesce(sum(-(coalesce(processing_fee_amount, 0) + coalesce(fee_amount, 0) + coalesce(interchange_fee_amount, 0) + coalesce(scheme_fee_amount, 0) + coalesce(markup_amount, 0) + coalesce(platform_fee_amount, 0) + coalesce(fraud_administration_fee_amount, 0) + coalesce(decision_management_fee_amount, 0) + coalesce(other_charges_amount, 0))), 0) as decimal(19,6)) as fee_amount,
            cast(coalesce(sum(settlement_amount), 0) - coalesce(sum(deposit_amount), 0) as decimal(19,6)) as net_amount_source
        from sitindw.dwd_trade_onerway_settlement_di
        where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -89, 'dd'), 'yyyyMMdd')
          and pt <= '${bizdate}'
          and settlement_currency = 'USD'
        group by pt
    ) t
    group by pt, channel with cube
    having pt is not null
) t
;
