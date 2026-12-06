-- dwd_trade_refund_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源为 archat PG 退款表（经 ODS 实时同步）：user_ios_transaction_history（iOS 退款）、
--    user_android_transaction_history（Android 通知退款）、unified_payment_transactions 关联 unified_payment_orders（网关/信用卡退款）；
-- 2. ios 退款按 ios_transaction_id 去重，按 created_at desc 保留最新一条记录。
-- 3. android 退款按通知 JSON 中的 orderId 去重，按 received_at desc 保留最新一条通知。
-- 4. unified 退款按 provider_tx_id 去重，按 created_at desc 保留最新一条流水。
-- 5. 三个来源使用 union all 合并，不做跨来源的订单、用户、商品或金额去重。
-- 6. App 归属优先取用户表 userinfo.app_name（与支付、unified 口径一致，2026-09-15 调整）；
--    仅当用户表关联缺失时才回退到 ios / android 退款源记录中的 app id（unified 无源 app id）。
-- 7. android raw_notification 实测为外层 JSON 字符串包内层 JSON，必须先取 '$' 解包再读取业务字段。
-- 8. 时间窗口：每次回刷 bizdate-4 ~ bizdate 共 5 天（created_at / received_at 的 yyyyMMdd 落在窗口内）。
--    pt 由退款时间动态生成，按美东日期落分区；空结果不会清空任何历史分区。
-- 9. 退款金额为正数：unified 优先使用退款流水 amount；ios / android 按当天商品价格维表估算。
-- 10. 新老用户统一使用 is_new_user，与 dwd_trade_payment_di 保持一致；
--     userinfo.created_at 日期等于退款 pt 时为 1，否则为 0。

-- 22 个允许进入退款明细的 App ID。
-- 该列表曾与 sitin-next 的 APP_LIST / KNOWN_APP_IDS 保持一致（白名单过滤已停用，保留备查）。
-- 当前值：2,3,4,5,7,8,9,11,12,13,14,15,18,21,23,25,27,28,30,31,32,34

create table if not exists dwd_trade_refund_di (
    record_id    string         comment '源记录 ID，用于溯源：iOS/Android 为源表 id，Unified 为退款流水表 id',
    order_id     string         comment '退款订单号：iOS 为 ios_transaction_id，Android 为通知 orderId，Unified 为 provider_tx_id',
    user_id      bigint         comment '退款用户 ID，Android 通知源无用户时为空',
    app_name     string         comment '产品名称，由 dim_pub_app_df 映射；无匹配为 unknown',
    platform     string         comment '用户所属平台：ios、android，由 dim_pub_app_df 映射；无匹配为 unknown',
    product_id   string         comment '商品 ID',
    product_type string         comment '商品类型：subscription 订阅，coin 金币；无匹配为 unknown',
    pay_source   string         comment '支付来源：ios、android 为应用内购，unified 为三方网关/信用卡支付',
    channel      string         comment '退款渠道：内购为 apple pay/google pay，unified 为网关名：waffo、onerway、payer_max、clink',
    pay_method   string         comment '支付方式，仅 Unified 有值：APPLE_PAY、GOOGLE_PAY、CREDIT_CARD 等',
    currency     string         comment '交易币种，仅 Unified 有值，如 USD',
    amount       decimal(19,4)  comment '退款金额，美元，正数；Unified 为真实金额，IAP 取自商品价目表，未命中为 0',
    is_new_user  int            comment '是否新用户：1 是，0 否（退款日与 userinfo.created_at 同天）',
    refund_time  string         comment '退款时间，yyyy-MM-dd HH:mi:ss'
) comment '退款交易明细'
partitioned by (pt string comment '退款日期，yyyyMMdd')
stored as aliorc
lifecycle 36500;

-- 动态分区写入最近 5 天（bizdate-4 ~ bizdate）；pt 由退款时间生成，按美东日期落分区。
-- insert overwrite 只覆盖本次 select 实际产出的 pt 分区，空结果不会清空任何分区。
insert overwrite table dwd_trade_refund_di partition (pt)
select
    t1.record_id,
    t1.order_id,
    t1.user_id,
    coalesce(t4.app_name, 'unknown') as app_name,
    coalesce(t4.platform, 'unknown') as platform,
    t1.product_id,
    coalesce(t3.product_type, 'unknown') as product_type,
    t1.pay_source,
    t1.channel,
    t1.pay_method,
    t1.currency,
    cast(case when t1.pay_source = 'unified' and t1.source_amount > 0 then t1.source_amount else coalesce(t3.price, 0) end as decimal(19,4)) as amount,
    case when date_format(t2.created_at, 'yyyyMMdd') = t1.pt then 1 else 0 end as is_new_user,
    t1.refund_time,
    t1.pt
from (
    -- ================================================================
    -- 一、ios 退款：按 ios_transaction_id 去重
    --
    -- 去重键：t1.ios_transaction_id。
    -- 排序规则：同一 ios_transaction_id 按 t1.created_at desc，rn=1 保留最新记录。
    -- 过滤条件：ops_type = 'REFUND'、交易号非空、created_at 属于 bizdate。
    -- app id 来源：user_ios_transaction_history.app_name，写入 source_app_id。
    -- 最终归属：外层优先使用 userinfo.app_name；source_app_id 仅在用户表关联缺失时兜底。
    -- ================================================================
    select
        pay_source,
        record_id,
        order_id,
        user_id,
        source_app_id,
        refund_time,
        product_id,
        channel,
        pay_method,
        currency,
        source_amount,
        pt
    from (
        select
            'ios' as pay_source,
            cast(id as string) as record_id,
            cast(ios_transaction_id as string) as order_id,
            cast(user_id as bigint) as user_id,
            cast(app_name as bigint) as source_app_id,
            date_format(created_at, 'yyyy-MM-dd HH:mi:ss') as refund_time,
            cast(ios_product_id as string) as product_id,
            'apple pay' as channel,
            cast(null as string) as pay_method,
            cast(null as string) as currency,
            cast(null as decimal(19,4)) as source_amount,
            date_format(created_at, 'yyyyMMdd') as pt,
            row_number() over(partition by ios_transaction_id order by created_at desc) as rn
        from sitindw.ods_prod_pg_dora_archat_user_ios_transaction_history_rt
        where ops_type = 'REFUND'
          and ios_transaction_id is not null
          and date_format(created_at, 'yyyyMMdd') between to_char(dateadd(to_date('${bizdate}'), -4, 'dd'), 'yyyymmdd') and '${bizdate}'
    ) t
    where rn = 1

    union all

    -- ================================================================
    -- 二、android 退款：按通知 orderid 去重
    --
    -- 去重键：解包后 notification.orderId。
    -- 排序规则：同一 orderId 按 received_at desc，rn=1 保留最新通知。
    -- 过滤条件：解包后 recordType = 'VOIDED_PURCHASE'、orderId 非空、received_at 属于 bizdate。
    -- app id 来源：notification.transactionSnapshot.appName，写入 source_app_id（仅作兜底）。
    -- user id 来源：notification.transactionSnapshot.userId，转为 bigint；缺失时为空。
    -- 商品来源：notification.transactionSnapshot.productId，用于关联价格维表。
    -- JSON 注意：raw_notification 直接读取 $.recordType 为空时，get_json_object(raw_notification, '$')
    --            返回内层 JSON 字符串；如果源字段本身已是对象，则直接使用原字符串。
    -- ================================================================
    select
        pay_source,
        record_id,
        order_id,
        user_id,
        source_app_id,
        refund_time,
        product_id,
        channel,
        pay_method,
        currency,
        source_amount,
        pt
    from (
        select
            'android' as pay_source,
            cast(t.id as string) as record_id,
            get_json_object(t.notification, '$.orderId') as order_id,
            cast(get_json_object(t.notification, '$.transactionSnapshot.userId') as bigint) as user_id,
            cast(get_json_object(t.notification, '$.transactionSnapshot.appName') as bigint) as source_app_id,
            date_format(t.received_at, 'yyyy-MM-dd HH:mi:ss') as refund_time,
            get_json_object(t.notification, '$.transactionSnapshot.productId') as product_id,
            'google pay' as channel,
            cast(null as string) as pay_method,
            cast(null as string) as currency,
            cast(null as decimal(19,4)) as source_amount,
            date_format(t.received_at, 'yyyyMMdd') as pt,
            row_number() over(partition by get_json_object(t.notification, '$.orderId') order by t.received_at desc) as rn
        from (
            select
                id,
                received_at,
                case
                    when get_json_object(cast(raw_notification as string), '$.recordType') is not null then cast(raw_notification as string)
                    else get_json_object(cast(raw_notification as string), '$')
                end as notification
            from sitindw.ods_prod_pg_dora_archat_user_android_transaction_history_rt
            where date_format(received_at, 'yyyyMMdd') between to_char(dateadd(to_date('${bizdate}'), -4, 'dd'), 'yyyymmdd') and '${bizdate}'
        ) t
        where get_json_object(t.notification, '$.recordType') = 'VOIDED_PURCHASE'
          and get_json_object(t.notification, '$.orderId') is not null
    ) t
    where rn = 1

    union all

    -- ================================================================
    -- 三、unified / 信用卡退款：按 provider_tx_id 去重
    --
    -- 去重键：t1.provider_tx_id。
    -- 排序规则：同一 provider_tx_id 按 t1.created_at desc，rn=1 保留最新流水。
    -- 过滤条件：status = 'SUCCESS'、transaction_type = 'REFUND'、网关在四家白名单内、created_at 属于 bizdate。
    -- app id 来源：unified 订单和流水没有源 app id，source_app_id 固定为空。
    -- 用户和商品来源：通过 payment_order_id 关联订单表，取得 user_id 与 product_id。
    -- 最终归属：外层使用 userinfo.app_name（与支付、内购退款同一归属优先级）。
    -- ================================================================
    select
        pay_source,
        record_id,
        order_id,
        user_id,
        source_app_id,
        refund_time,
        product_id,
        channel,
        pay_method,
        currency,
        source_amount,
        pt
    from (
        select
            'unified' as pay_source,
            cast(t1.id as string) as record_id,
            cast(t1.provider_tx_id as string) as order_id,
            cast(t2.user_id as bigint) as user_id,
            cast(null as bigint) as source_app_id,
            date_format(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as refund_time,
            cast(t2.product_id as string) as product_id,
            lower(t1.provider) as channel,
            cast(t1.payment_method as string) as pay_method,
            cast(t1.currency as string) as currency,
            cast(t1.amount as decimal(19,4)) as source_amount,
            date_format(t1.created_at, 'yyyyMMdd') as pt,
            row_number() over(partition by t1.provider_tx_id order by t1.created_at desc) as rn
        from sitindw.ods_prod_pg_dora_archat_unified_payment_transactions_rt t1
        inner join sitindw.ods_prod_pg_dora_archat_unified_payment_orders_rt t2 on cast(t1.payment_order_id as string) = cast(t2.id as string)
        where t1.status = 'SUCCESS'
          and t1.transaction_type = 'REFUND'
          and lower(t1.provider) in ('waffo', 'onerway', 'payer_max', 'clink')
          and date_format(t1.created_at, 'yyyyMMdd') between to_char(dateadd(to_date('${bizdate}'), -4, 'dd'), 'yyyymmdd') and '${bizdate}'
    ) t
    where rn = 1
) t1

-- ================================================================
-- 四、合并后的用户关联、价格关联和 App 归属
--
-- t1 是三个退款来源按各自规则去重后的结果，union all 后不再做全局去重。
-- t2 是 userinfo：最终 app id 优先取 t2.app_name（与支付口径一致）。
-- ios / android 的 source_app_id 仅作兜底：用户表关联缺失（如通知源无 user_id 且查不到用户）时使用。
-- Android 通知源无 user_id 时也要保留退款记录，因此这里使用 left join。
-- ================================================================
left join sitindw.ods_prod_pg_dora_archat_userinfo_rt t2 on t1.user_id = t2.user_id

-- 退款金额和商品类型按 app_id + product_id 关联 bizdate 当天价格；
-- app 取最终归属（与下方 t4 一致）：优先 userinfo.app_name，缺失时回退源 app id。
-- unified source_amount > 0 时取真实退款流水金额；其它情况取 price，价格缺失时按 0 处理。
left join (
    select
        app_id,
        product_id,
        price,
        product_type
    from sitindw.dim_trade_product_price_df
    where pt = max_pt('sitindw.dim_trade_product_price_df')
) t3 on t1.product_id = t3.product_id and coalesce(cast(t2.app_name as bigint), t1.source_app_id) = t3.app_id

-- 将最终 app id 映射为产品名称和平台：优先 userinfo.app_name，缺失时回退源 app id；
-- 维表取 bizdate 分区，未命中时输出 unknown。
left join (
    select
        app_id,
        app_name,
        platform
    from sitindw.dim_pub_app_df
    where pt = max_pt('sitindw.dim_pub_app_df')
) t4 on t4.app_id = coalesce(cast(t2.app_name as bigint), t1.source_app_id)

-- 最终 app 白名单过滤（已停用，保留注释备查）：
-- 过滤对象为最终归属 app id：优先 userinfo.app_name，缺失时回退 source_app_id。
-- 该过滤发生在各来源去重和 union all 之后；不会改变各来源内部的去重排序。
-- where coalesce(cast(t2.app_name as bigint), t1.source_app_id) in (2, 3, 4, 5, 7, 8, 9, 11, 12, 13, 14, 15, 18, 21, 23, 25, 27, 28, 30, 31, 32, 34)
;
