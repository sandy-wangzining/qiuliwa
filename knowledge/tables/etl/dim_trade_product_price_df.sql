-- dim_trade_product_price_df
-- 由 DataWorks GetNodeCode 拉取（项目 sitindw）

-- 口径说明：
-- 1. 商品价格维表：product_id / price_usd / product_type（subscription 订阅，coin 金币）；
-- 2. 数据来源为 matrix 配置表（经 ODS 实时同步），三张表 union all，均取 deleted = false：
--    ods_prod_pg_dora_archat_matrix_subscription_product_config_rt（订阅商品，含会员/访客订阅）
--    ods_prod_pg_dora_archat_matrix_app_coin_config_rt（会员金币档位）
--    ods_prod_pg_dora_archat_matrix_app_dtc_coin_config_rt（访客金币档位）
-- 3. 去重优先级：特例修正（0） > matrix 配置表（1） > 存量补录（2），按 product_id 只保留优先级最高的一行；
--    配置补录同名 SKU 后自动覆盖写死值，不会产生重复；
-- 4. coins_tier7 / coins_tier8 跨 app 配置冲突，按后端 PRODUCT_PRICES（sitin-next）写死为 59.99 / 3.99（优先级 0）；
-- 5. 存量补录（优先级 2）：配置表未覆盖的 SKU（luma_coin_7/8、tier 订阅、jovia_coins、doni_coins_f、
--    dora_week_subscription、haven、gcv2/gracechat 访客订阅、coin_1/2 等），待 matrix 配置表补录后删除；
-- 6. 老的手工价目清单已停用，保留在文件末尾注释中备查。

create table if not exists dim_trade_product_price_df (
    product_id   string         comment '商品 ID',
    price_usd    decimal(10,2)  comment '配置价格，美元',
    product_type string         comment 'subscription 订阅，coin 金币'
) comment '商品价格全量快照'
partitioned by (pt string comment '快照日期，yyyyMMdd')
stored as aliorc lifecycle 36500;

insert overwrite table dim_trade_product_price_df partition (pt = '${bizdate}')
select
    product_id,
    cast(price_usd as decimal(10,2)) as price_usd,
    product_type
from (
    select
        product_id,
        price_usd,
        product_type,
        row_number() over (partition by product_id order by src_priority, price_usd desc) as rn
    from (
        -- 特例修正（优先级 0）
        select 'coins_tier7' as product_id, cast(59.99 as decimal(10,2)) as price_usd, 'coin' as product_type, 0 as src_priority
        union all select 'coins_tier8', 3.99, 'coin', 0

        union all

        -- 一、matrix 配置表（优先级 1）
        select
            product_id,
            cast(coalesce(price, 0) as decimal(10,2)) as price_usd,
            'subscription' as product_type,
            1 as src_priority
        from sitindw.ods_prod_pg_dora_archat_matrix_subscription_product_config_rt
        where deleted = false
            and product_id is not null

        union all

        select
            coin_bundle_id as product_id,
            cast(coalesce(price, 0) as decimal(10,2)) as price_usd,
            'coin' as product_type,
            1 as src_priority
        from sitindw.ods_prod_pg_dora_archat_matrix_app_coin_config_rt
        where deleted = false
            and coin_bundle_id is not null

        union all

        select
            coin_bundle_id as product_id,
            cast(coalesce(price, 0) as decimal(10,2)) as price_usd,
            'coin' as product_type,
            1 as src_priority
        from sitindw.ods_prod_pg_dora_archat_matrix_app_dtc_coin_config_rt
        where deleted = false
            and coin_bundle_id is not null

        union all

        -- 二、配置表未覆盖的存量 SKU（优先级 2，待 matrix 配置补录后自动失效）
        select 'coin_1' as product_id, 0 as price_usd, 'coin' as product_type, 2 as src_priority
        union all select 'coin_2', 0, 'coin', 2
        union all select 'doni_coins_f', 99.99, 'coin', 2
        union all select 'jovia_coins_a', 3.99, 'coin', 2
        union all select 'jovia_coins_b', 9.99, 'coin', 2
        union all select 'jovia_coins_c', 19.99, 'coin', 2
        union all select 'jovia_coins_d', 39.99, 'coin', 2
        union all select 'jovia_coins_e', 59.99, 'coin', 2
        union all select 'jovia_coins_f', 99.99, 'coin', 2
        union all select 'luma_coin_7', 189.99, 'coin', 2
        union all select 'luma_coin_8', 6.99, 'coin', 2
        union all select 'dora_week_subscription', 14.99, 'subscription', 2
        union all select 'gcv2_visit_subscription_month', 0, 'subscription', 2
        union all select 'gcv2_visit_subscription_week', 0, 'subscription', 2
        union all select 'gcv2_visit_subscription_year', 0, 'subscription', 2
        union all select 'gracechat_visit_subscription_month', 0, 'subscription', 2
        union all select 'gracechat_visit_subscription_week', 0, 'subscription', 2
        union all select 'gracechat_visit_subscription_year', 0, 'subscription', 2
        union all select 'haven_monthly', 0, 'subscription', 2
        union all select 'haven_monthly_subscription_tier_2', 0, 'subscription', 2
        union all select 'haven_monthly_subscription_tier_3', 0, 'subscription', 2
        union all select 'haven_yearly', 0, 'subscription', 2
        union all select 'haven_yearly_subscription', 0, 'subscription', 2
        union all select 'haven_yearly_subscription_tier_2', 0, 'subscription', 2
        union all select 'haven_yearly_subscription_tier_3', 0, 'subscription', 2
        union all select 'monthly_subscription_tier_2', 24.99, 'subscription', 2
        union all select 'monthly_subscription_tier_3', 19.99, 'subscription', 2
        union all select 'yearly_subscription_tier_2', 59.99, 'subscription', 2
        union all select 'yearly_subscription_tier_3', 44.99, 'subscription', 2
    ) t
) t1
where t1.rn = 1
;

-- 以下为老的手工价目清单（已由上方配置表逻辑替代，保留备查）
-- insert overwrite table dim_trade_product_price_df partition (pt = '${bizdate}')
--     select 'coins_tier_1' as product_id, 0.99 as price_usd, 'coin' as product_type
--     union all select 'coins_tier_2', 2.99, 'coin'
--     union all select 'coins_tier_3', 7.99, 'coin'
--     union all select 'coins_tier_4', 9.99, 'coin'
--     union all select 'coins_tier_5', 19.99, 'coin'
--     union all select 'coins_tier6', 99.99, 'coin'
--     union all select 'coins_tier7', 59.99, 'coin'
--     union all select 'coins_tier8', 3.99, 'coin'
--     union all select 'coins_tier9', 9.99, 'coin'
--     union all select 'coins_tier10', 19.99, 'coin'
--     union all select 'coins_tier11', 39.99, 'coin'
--     union all select 'coins_tier12', 99.99, 'coin'
--     union all select 'monthly_subscription_tier_3', 19.99, 'subscription'
--     union all select 'yearly_subscription_tier_3', 44.99, 'subscription'
--     union all select 'monthly_subscription_tier_2', 24.99, 'subscription'
--     union all select 'yearly_subscription_tier_2', 59.99, 'subscription'
--     union all select 'yearly_subscription', 69.99, 'subscription'
--     union all select 'monthly_subscription', 29.99, 'subscription'
--     union all select 'weekly_subscription', 14.99, 'subscription'
--     union all select 'lovia_v_weekly_subscription', 4.99, 'subscription'
--     union all select 'lovia_v_monthly_subscription', 9.99, 'subscription'
--     union all select 'lovia_v_yearly_subscription', 39.99, 'subscription'
--     union all select 'dora_gold_1', 59.99, 'coin'
--     union all select 'dora_gold_2', 3.99, 'coin'
--     union all select 'dora_gold_3', 9.99, 'coin'
--     union all select 'dora_gold_4', 19.99, 'coin'
--     union all select 'dora_gold_5', 39.99, 'coin'
--     union all select 'dora_gold_6', 99.99, 'coin'
--     union all select 'dora_week_subscription', 14.99, 'subscription'
--     union all select 'dora_week_subscription_new', 14.99, 'subscription'
--     union all select 'dora_month_subscription', 29.99, 'subscription'
--     union all select 'dora_year_subscription', 69.99, 'subscription'
--     union all select 'visit_dora_week_subscription', 4.99, 'subscription'
--     union all select 'visit_dora_month_subscription', 9.99, 'subscription'
--     union all select 'visit_dora_year_subscription', 39.99, 'subscription'
--     union all select 'luma_coin_1', 59.99, 'coin'
--     union all select 'luma_coin_2', 3.99, 'coin'
--     union all select 'luma_coin_3', 9.99, 'coin'
--     union all select 'luma_coin_4', 19.99, 'coin'
--     union all select 'luma_coin_5', 39.99, 'coin'
--     union all select 'luma_coin_6', 99.99, 'coin'
--     union all select 'luma_coin_7', 189.99, 'coin'
--     union all select 'luma_coin_8', 6.99, 'coin'
--     union all select 'ruby_coins_a', 3.99, 'coin'
--     union all select 'ruby_coins_b', 9.99, 'coin'
--     union all select 'ruby_coins_c', 19.99, 'coin'
--     union all select 'ruby_coins_d', 39.99, 'coin'
--     union all select 'ruby_coins_e', 59.99, 'coin'
--     union all select 'ruby_coins_f', 99.99, 'coin'
--     union all select 'luma_subscription_week', 14.99, 'subscription'
--     union all select 'luma_subscription_month', 29.99, 'subscription'
--     union all select 'luma_subscription_year', 69.99, 'subscription'
--     union all select 'luma_visit_subscription_week', 4.99, 'subscription'
--     union all select 'luma_visit_subscription_month', 9.99, 'subscription'
--     union all select 'luma_visit_subscription_year', 39.99, 'subscription'
--     union all select 'dora_coins_a', 3.99, 'coin'
--     union all select 'dora_coins_b', 9.99, 'coin'
--     union all select 'dora_coins_c', 19.99, 'coin'
--     union all select 'dora_coins_d', 39.99, 'coin'
--     union all select 'dora_coins_e', 59.99, 'coin'
--     union all select 'dora_coins_f', 99.99, 'coin'
--     union all select 'premium_monthly', 29.99, 'subscription'
--     union all select 'premium_weekly', 14.99, 'subscription'
--     union all select 'premium_yearly', 69.99, 'subscription'
--     union all select 'visitor_monthly', 9.99, 'subscription'
--     union all select 'visitor_weekly', 4.99, 'subscription'
--     union all select 'visitor_yearly', 39.99, 'subscription'
--     union all select 'doni_coins_a', 3.99, 'coin'
--     union all select 'doni_coins_b', 9.99, 'coin'
--     union all select 'doni_coins_c', 19.99, 'coin'
--     union all select 'doni_coins_d', 39.99, 'coin'
--     union all select 'doni_coins_e', 59.99, 'coin'
--     union all select 'doni_coins_f', 99.99, 'coin'
--     union all select 'doni_coins_g', 99.99, 'coin'
--     union all select 'romi_bronze_1', 59.99, 'coin'
--     union all select 'romi_bronze_2', 3.99, 'coin'
--     union all select 'romi_bronze_3', 9.99, 'coin'
--     union all select 'romi_bronze_4', 19.99, 'coin'
--     union all select 'romi_bronze_5', 39.99, 'coin'
--     union all select 'romi_bronze_6', 99.99, 'coin'
--     union all select 'romi_vip_weekly', 14.99, 'subscription'
--     union all select 'romi_vip_monthly', 29.99, 'subscription'
--     union all select 'romi_vip_yearly', 69.99, 'subscription'
--     union all select 'romi_guest_weekly', 4.99, 'subscription'
--     union all select 'romi_guest_monthly', 9.99, 'subscription'
--     union all select 'romi_guest_yearly', 39.99, 'subscription'
--     union all select 'elara_coin_3000', 59.99, 'coin'
--     union all select 'elara_coin_200', 3.99, 'coin'
--     union all select 'elara_coin_500', 9.99, 'coin'
--     union all select 'elara_coin_1000', 19.99, 'coin'
--     union all select 'elara_coin_2000', 39.99, 'coin'
--     union all select 'elara_coin_5000', 99.99, 'coin'
--     union all select 'sub_elara_week', 14.99, 'coin'
--     union all select 'sub_elara_month', 29.99, 'coin'
--     union all select 'sub_elara_year', 69.99, 'coin'
--     union all select 'visit_elara_week', 4.99, 'coin'
--     union all select 'visit_elara_month', 9.99, 'coin'
--     union all select 'visit_elara_year', 39.99, 'coin'
--     union all select 'jovia_coins_a', 3.99, 'coin'
--     union all select 'jovia_coins_b', 9.99, 'coin'
--     union all select 'jovia_coins_c', 19.99, 'coin'
--     union all select 'jovia_coins_d', 39.99, 'coin'
--     union all select 'jovia_coins_e', 59.99, 'coin'
--     union all select 'jovia_coins_f', 99.99, 'coin'
--     union all select 'kira_credits_1', 59.99, 'coin'
--     union all select 'kira_credits_2', 3.99, 'coin'
--     union all select 'kira_credits_3', 9.99, 'coin'
--     union all select 'kira_credits_4', 19.99, 'coin'
--     union all select 'kira_credits_5', 39.99, 'coin'
--     union all select 'kira_credits_6', 99.99, 'coin'
--     union all select 'kira_premium_weekly', 14.99, 'subscription'
--     union all select 'kira_premium_monthly', 29.99, 'subscription'
--     union all select 'kira_premium_yearly', 69.99, 'subscription'
--     union all select 'kira_coins_a', 3.99, 'coin'
--     union all select 'kira_coins_b', 9.99, 'coin'
--     union all select 'kira_coins_c', 19.99, 'coin'
--     union all select 'kira_coins_d', 39.99, 'coin'
--     union all select 'kira_coins_e', 59.99, 'coin'
--     union all select 'kira_coins_f', 99.99, 'coin'
--     union all select 'vika_gold1', 59.99, 'coin'
--     union all select 'vika_gold2', 3.99, 'coin'
--     union all select 'vika_gold3', 9.99, 'coin'
--     union all select 'vika_gold4', 19.99, 'coin'
--     union all select 'vika_gold5', 39.99, 'coin'
--     union all select 'vika_gold6', 99.99, 'coin'
--     union all select 'premium_vika_weekly', 14.99, 'subscription'
--     union all select 'premium_vika_monthly', 29.99, 'subscription'
--     union all select 'premium_vika_yearly', 69.99, 'subscription'
--     union all select 'coin_nalo_3000', 59.99, 'coin'
--     union all select 'coin_nalo_200', 3.99, 'coin'
--     union all select 'coin_nalo_500', 9.99, 'coin'
--     union all select 'coin_nalo_1000', 19.99, 'coin'
--     union all select 'coin_nalo_2000', 39.99, 'coin'
--     union all select 'coin_nalo_5000', 99.99, 'coin'
--     union all select 'nalo_coins_a', 3.99, 'coin'
--     union all select 'nalo_coins_b', 9.99, 'coin'
--     union all select 'nalo_coins_c', 19.99, 'coin'
--     union all select 'nalo_coins_d', 39.99, 'coin'
--     union all select 'nalo_coins_e', 59.99, 'coin'
--     union all select 'nalo_coins_f', 99.99, 'coin'
--     union all select 'vip_nalo_weekly', 14.99, 'subscription'
--     union all select 'vip_nalo_monthly', 29.99, 'subscription'
--     union all select 'vip_nalo_yearly', 69.99, 'subscription'
--     union all select 'yula_silver_200', 3.99, 'coin'
--     union all select 'yula_silver_500', 9.99, 'coin'
--     union all select 'yula_silver_1000', 19.99, 'coin'
--     union all select 'yula_silver_2000', 39.99, 'coin'
--     union all select 'yula_silver_3000', 59.99, 'coin'
--     union all select 'yula_silver_5000', 99.99, 'coin'
--     union all select 'yula_member_week', 14.99, 'subscription'
--     union all select 'yula_member_month', 29.99, 'subscription'
--     union all select 'yula_member_year', 69.99, 'subscription'
--     union all select 'romi_coins_a', 3.99, 'coin'
--     union all select 'romi_coins_b', 9.99, 'coin'
--     union all select 'romi_coins_c', 19.99, 'coin'
--     union all select 'romi_coins_d', 39.99, 'coin'
--     union all select 'romi_coins_e', 59.99, 'coin'
--     union all select 'romi_coins_f', 99.99, 'coin'
--     union all select 'lovia_coins_a', 3.99, 'coin'
--     union all select 'lovia_coins_b', 9.99, 'coin'
--     union all select 'lovia_coins_c', 19.99, 'coin'
--     union all select 'lovia_coins_d', 39.99, 'coin'
--     union all select 'lovia_coins_e', 59.99, 'coin'
--     union all select 'lovia_coins_f', 99.99, 'coin'
--     union all select 'mora_sub_coin1', 59.99, 'coin'
--     union all select 'mora_sub_coin2', 3.99, 'coin'
--     union all select 'mora_sub_coin3', 9.99, 'coin'
--     union all select 'mora_sub_coin4', 19.99, 'coin'
--     union all select 'mora_sub_coin5', 39.99, 'coin'
--     union all select 'mora_sub_coin6', 99.99, 'coin'
--     union all select 'mora_sub_coin7', 189.99, 'coin'
--     union all select 'vip_mora_weekly', 14.99, 'subscription'
--     union all select 'vip_mora_monthly', 29.99, 'subscription'
--     union all select 'vip_mora_yearly', 69.99, 'subscription'
--     union all select 'vip_visitor_mora_weekly', 4.99, 'subscription'
--     union all select 'vip_visitor_mora_monthly', 9.99, 'subscription'
--     union all select 'vip_visitor_mora_yearly', 39.99, 'subscription'
--     union all select 'haven_monthly', 0, 'subscription'
--     union all select 'haven_yearly_subscription', 0, 'subscription'
--     union all select 'haven_monthly_subscription_tier_3', 0, 'subscription'
--     union all select 'haven_yearly_subscription_tier_3', 0, 'subscription'
--     union all select 'haven_monthly_subscription_tier_2', 0, 'subscription'
--     union all select 'haven_yearly_subscription_tier_2', 0, 'subscription'
--     union all select 'haven_yearly', 0, 'subscription'
--     union all select 'gcv2_visit_subscription_week', 0, 'subscription'
--     union all select 'gcv2_visit_subscription_month', 0, 'subscription'
--     union all select 'gcv2_visit_subscription_year', 0, 'subscription'
--     union all select 'gracechat_visit_subscription_week', 0, 'subscription'
--     union all select 'gracechat_visit_subscription_month', 0, 'subscription'
--     union all select 'gracechat_visit_subscription_year', 0, 'subscription'
--     union all select 'kira_visit_weekly', 0, 'subscription'
--     union all select 'kira_visit_monthly', 0, 'subscription'
--     union all select 'kira_visit_yearly', 0, 'subscription'
--     union all select 'doni_dtc_coins_a', 0, 'coin'
--     union all select 'doni_dtc_coins_b', 0, 'coin'
--     union all select 'doni_dtc_coins_c', 0, 'coin'
--     union all select 'doni_dtc_coins_d', 0, 'coin'
--     union all select 'doni_dtc_coins_e', 0, 'coin'
--     union all select 'doni_dtc_coins_f', 0, 'coin'
--     union all select 'romi_bronze_7', 0, 'coin'
--     union all select 'ko_sparks_2', 0, 'coin'
--     union all select 'ko_sparks_3', 0, 'coin'
--     union all select 'ko_sparks_4', 0, 'coin'
--     union all select 'ko_plus_week', 0, 'coin'
--     union all select 'ko_plus_year', 0, 'coin'
--     union all select 'ko_vt_plus_week', 0, 'coin'
--     union all select 'r_credits_2', 0, 'coin'
--     union all select 'r_credits_3', 0, 'coin'
--     union all select 'r_into_m', 0, 'coin'
--     union all select 'coin_1', 0, 'coin'
--     union all select 'coin_2', 0, 'coin'
-- -- 20260914 补充buzzme
--     union all select 'buzzme_coins_pack1', 3.99, 'coin'
--     union all select 'buzzme_coins_pack2', 9.99, 'coin'
--     union all select 'buzzme_coins_pack3', 19.99, 'coin'
--     union all select 'buzzme_coins_pack4', 39.99, 'coin'
--     union all select 'buzzme_coins_pack5', 59.99, 'coin'
--     union all select 'buzzme_coins_pack6', 99.99, 'coin'
--     union all select 'buzzme_premium_week', 14.99, 'subscription'
--     union all select 'buzzme_premium_month', 29.99, 'subscription'
--     union all select 'buzzme_premium_year', 69.99, 'subscription'
--     union all select 'buzzme_visitor_premium_week', 4.99, 'subscription'
--     union all select 'buzzme_visitor_premium_month', 9.99, 'subscription'
--     union all select 'buzzme_visitor_premium_year', 39.99, 'subscription'
-- ;
