-- dwd_trade_payment_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源为 archat PG 交易表（经 ODS 实时同步）：user_transaction（iOS 内购）、user_transaction_android（Android 内购）、
--    unified_payment_transactions 关联 unified_payment_orders（网关/信用卡）；
-- 2. iOS / Android 支付不去重，符合条件的源表记录逐行保留；iOS environment 允许 NULL。
-- 3. Unified（信用卡）支付按 provider_tx_id 去重，created_at 降序取最新一条；
--    交易类型含 PAY 与网关续费 SUBSCRIPTION_RENEWAL（与后端营收口径一致）。
-- 4. App 白名单过滤已停用：曾对 iOS / Android 源表 app_name 与 userinfo.app_name 做 22 个 App 的白名单过滤（保留注释备查）。
-- 5. 三个来源 union all 后 inner join userinfo（用户必须存在，关联不上则整条丢弃）；
--    最终 App ID 归属以 userinfo.app_name 为准，源表 app_name 不再参与过滤。
-- 6. 输出 app_name、platform 由 dim_pub_app_df 映射；维表未命中时输出 unknown。
-- 7. 最近 15 天数据按动态分区写入，价格维表按 app_id + product_id + pt 逐日关联（app 取 userinfo.app_name）。

-- 22 个允许进入营收明细的 App ID。
-- 该列表曾与 sitin-next 的 APP_LIST / KNOWN_APP_IDS 保持一致（白名单过滤已停用，保留备查）。
-- 当前值：2,3,4,5,7,8,9,11,12,13,14,15,18,21,23,25,27,28,30,31,32,34

create table if not exists dwd_trade_payment_di (
    record_id    string         comment '源记录 ID，用于溯源：iOS/Android 为源表 id，Unified 为交易流水表 id',
    order_id     string         comment '支付订单号：iOS 为 ios_transaction_id，Android 为源表 order_id，Unified 为 provider_tx_id',
    user_id      bigint         comment '支付用户 ID',
    app_name     string         comment '产品名称，由 dim_pub_app_df 按 userinfo.app_name 映射；无匹配为 unknown',
    platform     string         comment '用户所属平台：ios、android，由 dim_pub_app_df 映射；无匹配为 unknown',
    product_id   string         comment '商品 ID',
    product_type string         comment '商品类型：subscription 订阅，coin 金币；无匹配为 unknown',
    pay_source   string         comment '支付来源：ios、android 为应用内购，unified 为三方网关/信用卡支付',
    channel      string         comment '支付渠道：内购为 apple pay/google pay，unified 为网关名：waffo、onerway、payer_max、clink',
    pay_method   string         comment '支付方式，仅 Unified 有值：APPLE_PAY、GOOGLE_PAY、CREDIT_CARD 等',
    currency     string         comment '交易币种，仅 Unified 有值，如 USD',
    amount       decimal(19,4)  comment '支付金额，美元；Unified 为真实金额，IAP 取自当天商品价目表，未命中为 0',
    is_new_user  int            comment '是否新用户：1 是，0 否（支付日与 userinfo.created_at 同天）',
    pay_time     string         comment '支付时间，yyyy-MM-dd HH:mi:ss'
) comment '营收支付交易明细'
partitioned by (pt string comment '支付日期，yyyyMMdd')
stored as aliorc
lifecycle 36500;

-- 动态分区写入最近 15 天（含 bizdate）。
-- insert overwrite 只覆盖本次 select 实际产出的 pt 分区。
insert overwrite table dwd_trade_payment_di partition (pt)
select
    t1.record_id,
    t1.order_id,
    t1.user_id,
    -- 最终输出名称来自用户 App ID 关联的公共 App 维表，而不是源交易表名称。
    coalesce(t4.app_name, 'unknown') as app_name,
    -- 平台同样来自公共 App 维表；Unified 无源表平台，仅依赖此映射。
    coalesce(t4.platform, 'unknown') as platform,
    t1.product_id,
    coalesce(t3.product_type, 'unknown') as product_type,
    t1.pay_source,
    t1.channel,
    t1.pay_method,
    t1.currency,
    -- Unified 有真实金额；IAP 没有金额，使用当天商品价目表，未命中为 0。
    cast(case when t1.pay_source = 'unified' and t1.source_amount > 0 then t1.source_amount else coalesce(t3.price, 0) end as decimal(19,4)) as amount,
    -- t1.pt 与 userinfo.created_at 使用同一 yyyyMMdd 字符串口径比较。
    case when date_format(t2.created_at, 'yyyyMMdd') = t1.pt then 1 else 0 end as is_new_user,
    t1.pay_time,
    t1.pt
from (
    -- ================================================================
    -- 一、iOS 支付：不去重
    --
    -- 去重键：无
    -- 处理方式：普通 select，满足条件的每一条源记录均保留。
    -- App 白名单过滤已停用（保留历史注释）：曾先按源表 app_name 过滤，外层再按 t2.app_name 过滤。
    -- ================================================================
    select
        'ios' as pay_source,
        cast(id as string) as record_id,
        cast(ios_transaction_id as string) as order_id,
        cast(user_id as bigint) as user_id,
        date_format(purchase_date, 'yyyy-MM-dd HH:mi:ss') as pay_time,
        cast(ios_product_id as string) as product_id,
        'apple pay' as channel,
        cast(null as string) as pay_method,
        cast(null as string) as currency,
        cast(null as decimal(19,4)) as source_amount,
        date_format(purchase_date, 'yyyyMMdd') as pt
    from sitindw.ods_prod_pg_dora_archat_user_transaction_rt
    where cast(ops_type as int) = 0
      and deleted_at is null
      -- environment 允许 NULL，与后端营收口径一致。
      and (environment is null or environment = 'Production')
    --   and cast(app_name as bigint) in (2, 3, 4, 5, 7, 8, 9, 11, 12, 13, 14, 15, 18, 21, 23, 25, 27, 28, 30, 31, 32, 34)
      and date_format(purchase_date, 'yyyyMMdd') between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'

    union all

    -- ================================================================
    -- 二、Android 支付：不去重
    --
    -- 去重键：无
    -- 处理方式：普通 select，满足条件的每一条源记录均保留。
    -- App 白名单过滤已停用（保留历史注释）：曾按源表 app_name 前置过滤。
    -- 注意：order_id、purchase_token 和源表 id 都不参与本营收去重。
    -- ================================================================
    select
        'android' as pay_source,
        cast(id as string) as record_id,
        cast(order_id as string) as order_id,
        cast(user_id as bigint) as user_id,
        date_format(purchase_date, 'yyyy-MM-dd HH:mi:ss') as pay_time,
        cast(product_id as string) as product_id,
        'google pay' as channel,
        cast(null as string) as pay_method,
        cast(null as string) as currency,
        cast(null as decimal(19,4)) as source_amount,
        date_format(purchase_date, 'yyyyMMdd') as pt
    from sitindw.ods_prod_pg_dora_archat_user_transaction_android_rt
    where cast(ops_type as int) = 0
      and deleted_at is null
    --   and cast(app_name as bigint) in (2, 3, 4, 5, 7, 8, 9, 11, 12, 13, 14, 15, 18, 21, 23, 25, 27, 28, 30, 31, 32, 34)
      and date_format(purchase_date, 'yyyyMMdd') between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'

    union all

    -- ================================================================
    -- 三、Unified / 信用卡支付：按 provider_tx_id 去重
    --
    -- 去重键：t1.provider_tx_id
    -- 排序规则：同一 provider_tx_id 按 created_at desc，rn=1 保留最新记录。
    -- 不按 payment_order_id 去重；不把 provider 加入分区键。
    -- 本子查询先完成时间、状态、交易类型（PAY + SUBSCRIPTION_RENEWAL）和网关过滤，再做去重。
    -- Unified 没有源表 App ID，后续只能依赖关联用户的 userinfo.app_name。
    -- ================================================================
    select
        pay_source,
        record_id,
        order_id,
        user_id,
        pay_time,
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
            date_format(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as pay_time,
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
          -- 含网关续费流水，与后端营收口径一致。
          and t1.transaction_type in ('PAY', 'SUBSCRIPTION_RENEWAL')
          and lower(t1.provider) in ('waffo', 'onerway', 'payer_max', 'clink')
          and date_format(t1.created_at, 'yyyyMMdd') between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
    ) t
    where rn = 1
) t1

-- ================================================================
-- 四、最终 App 归属与白名单过滤
--
-- t2 是 userinfo（inner join）：用户必须存在，关联不上则整条记录丢弃。
-- 最终 App 归属取 t2.app_name；App 白名单过滤已停用（保留历史注释）：
-- iOS / Android 曾有源表 app_name 前置过滤 + t2.app_name 最终过滤，Unified 只按 t2.app_name；
-- 上述白名单代码不再执行。
-- ================================================================
inner join sitindw.ods_prod_pg_dora_archat_userinfo_rt t2 on t1.user_id = t2.user_id

-- 商品价格和商品类型按 app_id + product_id + pt 逐日关联；app 取用户归属 userinfo.app_name。
left join (
    select
        app_id,
        product_id,
        price,
        product_type
    from sitindw.dim_trade_product_price_df
    where pt = max_pt('sitindw.dim_trade_product_price_df')
) t3 on t1.product_id = t3.product_id and cast(t2.app_name as bigint) = t3.app_id

-- 将用户 App ID 映射为产品名称和平台；维表按 bizdate 当天分区取值。
left join (
    select
        app_id,
        app_name,
        platform
    from sitindw.dim_pub_app_df
    where pt = max_pt('sitindw.dim_pub_app_df')
) t4 on t4.app_id = cast(t2.app_name as bigint)

-- 最终 App 白名单过滤（已停用，保留注释备查）：过滤对象为 userinfo.app_name。
-- where cast(t2.app_name as bigint) in (2, 3, 4, 5, 7, 8, 9, 11, 12, 13, 14, 15, 18, 21, 23, 25, 27, 28, 30, 31, 32, 34)
;
