-- dim_trade_product_price_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 商品价格维表：app_id / product_id / price / product_type（subscription 订阅，coin 金币）；
-- 2. 数据来源为 matrix 配置表（经 ODS 实时同步），三张表 union all，均取 deleted = false：
--    ods_prod_pg_dora_archat_matrix_subscription_product_config_rt（订阅商品，含会员/访客订阅）
--    ods_prod_pg_dora_archat_matrix_app_coin_config_rt（会员金币档位）
--    ods_prod_pg_dora_archat_matrix_app_dtc_coin_config_rt（访客金币档位）
-- 3. 唯一键为 (app_id, product_id)，与后端 data-analysis 营收 price_map 口径一致
--    （DISTINCT ON (appid, pid) ORDER BY appid, pid, is_sub DESC）：订阅（is_sub = true）优先于金币；
--    金币（会员/访客两表）后端未定义顺序，此处按 update_time 最新兜底，保证结果确定；
--    当前唯一重复为 lira_coins_*（appid=48 同时配在两张金币表、价格一致），不影响结果；
-- 4. 价格一律以 matrix 配置为准（与后端一致，不对商品 ID 做非空过滤）；
--    matrix 未覆盖的 SKU 不输出；
-- 5. app_id 与 dim_pub_app_df.app_id 同口径（matrix appid），下游按 app_id + product_id 关联。

create table if not exists dim_trade_product_price_df (
    app_id       bigint         comment 'App ID，关联 matrix appid / dim_pub_app_df.app_id',
    product_id   string         comment '商品 ID',
    price        decimal(10,2)  comment '配置价格，美元',
    product_type string         comment 'subscription 订阅，coin 金币'
) comment '商品价格全量快照'
partitioned by (pt string comment '快照日期，yyyyMMdd')
stored as aliorc lifecycle 36500;

insert overwrite table dim_trade_product_price_df partition (pt = '${bizdate}')
select
    app_id,
    product_id,
    price,
    product_type
from (
    select
        app_id,
        product_id,
        price,
        product_type,
        row_number() over(partition by app_id, product_id order by is_sub desc, update_time desc) as rn
    from (
        -- 一、订阅商品（含会员/访客订阅，is_sub = true）
        select
            appid as app_id,
            product_id,
            cast(coalesce(price, 0) as decimal(10,2)) as price,
            'subscription' as product_type,
            true as is_sub,
            update_time
        from sitindw.ods_prod_pg_dora_archat_matrix_subscription_product_config_rt
        where deleted = false

        union all

        -- 二、会员金币档位（is_sub = false）
        select
            appid as app_id,
            coin_bundle_id as product_id,
            cast(coalesce(price, 0) as decimal(10,2)) as price,
            'coin' as product_type,
            false as is_sub,
            update_time
        from sitindw.ods_prod_pg_dora_archat_matrix_app_coin_config_rt
        where deleted = false

        union all

        -- 三、访客金币档位（is_sub = false）
        select
            appid as app_id,
            coin_bundle_id as product_id,
            cast(coalesce(price, 0) as decimal(10,2)) as price,
            'coin' as product_type,
            false as is_sub,
            update_time
        from sitindw.ods_prod_pg_dora_archat_matrix_app_dtc_coin_config_rt
        where deleted = false
    ) t
) t
where t.rn = 1
;
