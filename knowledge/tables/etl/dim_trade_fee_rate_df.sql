-- dim_trade_fee_rate_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 商业化抽成费率维表：每天一个全量快照，行 = 支付渠道 × 费率
--    （标准渠道 apple pay、google pay、waffo、onerway、payer_max、clink 恒有，PG 配置表新增渠道自动纳入）；
-- 2. 数据来源：ods_prod_pg_dora_archat_minerva_fee_rate_config_rt（PG 表 minerva_fee_rate_config 的单行配置，id = 1）；
-- 3. 取值规则与 minerva 后端一致：PG 配置表的配置值优先（填 0 按 0 算；null 表示费率待定，原样保留）；
--    PG 配置表缺键时回落代码默认常量（ios 0.30、android 0.28、waffo 0.13、onerway 0.08、payermax 0.06、clink 0.07）；
-- 4. channel 落表值：PG 配置键 ios → apple pay、android → google pay、payermax → payer_max，其余原样。

create table if not exists dim_trade_fee_rate_df (
    channel string         comment '支付渠道：apple pay、google pay、waffo、onerway、payer_max、clink 等',
    rate    decimal(10,4)  comment '抽成费率，如 0.30 = 30%；填 0 表示不抽成；null 表示费率待定'
) comment '商业化抽成费率全量快照'
partitioned by (pt string comment '快照日期，yyyyMMdd')
stored as aliorc lifecycle 36500;

insert overwrite table dim_trade_fee_rate_df partition (pt = '${bizdate}')
select
    case
        when rate_key = 'ios' then 'apple pay'
        when rate_key = 'android' then 'google pay'
        when rate_key = 'payermax' then 'payer_max'
        else rate_key
    end as channel,
    cast(rate_value as decimal(10,4)) as rate
from (
    select
        -- map_concat 合并同名键时后面覆盖前面：默认常量垫底、PG 配置值在后，因此 PG 配置优先；
        -- PG 配置缺键回落默认、显式 null 保留待定，与后端逐键合并逻辑一致
        explode(map_concat(
            map('ios', 0.30, 'android', 0.28, 'waffo', 0.13, 'onerway', 0.08, 'payermax', 0.06, 'clink', 0.07),
            from_json(coalesce(rates, '{}'), 'map<string,double>')
        )) as (rate_key, rate_value)
    from sitindw.ods_prod_pg_dora_archat_minerva_fee_rate_config_rt
    where id = 1
) t
;
