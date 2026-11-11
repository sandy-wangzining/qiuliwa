-- ads_pwa_call_order_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PWA 女端通话与接单日报，单日覆盖 ${bizdate} 分区。
--    用户信息取 dim_user_info_df 快照（pt = ${bizdate}）；活跃与 Live 来自 dws_user_pwa_behavior_di
--    （源 db_monitor.pwa_daily_data）；通话来自 dwd_social_call_di（源 dora.user_call_order）。
-- 2. 用户范围（与 ads_pwa_overview_di、ads_pwa_income_withdraw_di 一致）：app_name in
--    ('haven_pwa', 'savvy', 'savvy_android', 'earningai_android')、gender = 'female'、deleted_at is null。
-- 3. 维度（与 ads_pwa_overview_di、ads_pwa_income_withdraw_di 一致）：face_score_type（颜值类型）小美（face_score >= 70）/ 非小美（含空与 0）；
--    register_type（注册时长类型）按注册日期与业务日差值：<= 0 当日新增、1 至 7 新增1-7天、大于 7 新增7天以上；
--    group by ... with cube 生成两个维度各自及共同的 ALL 汇总行。
-- 4. 通话口径：通话订单数 = status = PAID、order_type = VIDEO_CALL、call_duration > 0 的订单数（不排除 ≥10000 秒）；
--    paid_call_count = amount > 0；有效（5s+）/60s+/120s+ 单数与用户数均要求时长达到阈值且 < 10000 秒，用户按女端去重；
--    有效通话时长 = call_duration < 10000 的秒数合计（含 < 5 秒的订单）。
-- 5. 比率均按同日同组分子、分母计算（分母为 0 时输出 NULL），不做比率的跨组相加。
-- 6. 分位数：通话时长为组内订单级 duration / 60.0 样本（过滤 duration < 10000，单位分钟）；
--    通话订单数为组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0，单位单/女用户）；
--    均为连续线性插值（percentile_cont）、round 4；无样本输出 NULL，分位数不能相加或求平均；
--    percentile_cont 第三个参数 true 表示忽略 NULL 样本（样本全空时输出 NULL）。

create table if not exists ads_pwa_call_order_di
(
    face_score_type              string         comment '颜值类型：小美、非小美、ALL 全部',
    register_type                string         comment '注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部',
    video_order_count            bigint         comment '通话订单数：PAID、VIDEO_CALL、call_duration > 0 的订单数，不排除 ≥10000 秒的订单',
    paid_call_count              bigint         comment '付费通话订单数：通话订单中 amount > 0 的单数',
    valid_call_users             bigint         comment '5s+有效通话用户数：时长 ≥5 且 <10000 秒的去重女端人数（含边界 5）',
    call_users_ge60s             bigint         comment '60s+视频通话用户数：时长 ≥60 且 <10000 秒的去重女端人数（含边界 60）',
    long_call_users              bigint         comment '120s+长视频通话用户：时长 ≥120 且 <10000 秒的去重女端人数（含边界 120）',
    valid_call_count             bigint         comment '通话超 5s 订单数量：时长 ≥5 且 <10000 秒的订单数（含边界 5）',
    call_count_ge60s             bigint         comment '通话超 60s 订单数量：时长 ≥60 且 <10000 秒的订单数（含边界 60）',
    long_call_count              bigint         comment '通话超 120s 订单数量：时长 ≥120 且 <10000 秒的订单数（含边界 120）',
    call_rate                    decimal(19,6)  comment '通话率（分母=Live开播人数）：valid_call_users 除以 golive_users，分母为 0 时为 NULL',
    call_rate_of_active          decimal(19,6)  comment '通话率（分母=活跃人数）：valid_call_users 除以 active_users，分母为 0 时为 NULL',
    call_minutes_per_active_user decimal(19,4)  comment '人均通话时长-活跃（分钟）：有效通话时长（duration < 10000 秒合计除以 60）除以活跃人数，分母为 0 时为 NULL',
    call_minutes_per_call_user   decimal(19,4)  comment '人均通话时长-通话用户（分钟）：有效通话时长除以 valid_call_users，分母为 0 时为 NULL',
    orders_per_active_user       decimal(19,6)  comment '人均通话订单数（单）：video_order_count 除以活跃人数，分母为 0 时为 NULL',
    valid_orders_per_active_user decimal(19,6)  comment '人均5s+有效通话订单数（单）：valid_call_count 除以活跃人数，分母为 0 时为 NULL',
    ge60s_orders_per_active_user decimal(19,6)  comment '人均60s+通话订单数（单）：call_count_ge60s 除以活跃人数，分母为 0 时为 NULL',
    long_orders_per_active_user  decimal(19,6)  comment '人均120s+长通话订单数（单）：long_call_count 除以活跃人数，分母为 0 时为 NULL',
    call_duration_p10_minutes    decimal(19,4)  comment '通话时长分位数·P10，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p20_minutes    decimal(19,4)  comment '通话时长分位数·P20，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p30_minutes    decimal(19,4)  comment '通话时长分位数·P30，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p40_minutes    decimal(19,4)  comment '通话时长分位数·P40，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p50_minutes    decimal(19,4)  comment '通话时长分位数·P50，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p60_minutes    decimal(19,4)  comment '通话时长分位数·P60，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p70_minutes    decimal(19,4)  comment '通话时长分位数·P70，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p80_minutes    decimal(19,4)  comment '通话时长分位数·P80，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p90_minutes    decimal(19,4)  comment '通话时长分位数·P90，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p95_minutes    decimal(19,4)  comment '通话时长分位数·P95，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p100_minutes   decimal(19,4)  comment '通话时长分位数·P100，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p10              decimal(19,4)  comment '通话订单数分位数·P10，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p20              decimal(19,4)  comment '通话订单数分位数·P20，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p30              decimal(19,4)  comment '通话订单数分位数·P30，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p40              decimal(19,4)  comment '通话订单数分位数·P40，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p50              decimal(19,4)  comment '通话订单数分位数·P50，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p60              decimal(19,4)  comment '通话订单数分位数·P60，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p70              decimal(19,4)  comment '通话订单数分位数·P70，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p80              decimal(19,4)  comment '通话订单数分位数·P80，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p90              decimal(19,4)  comment '通话订单数分位数·P90，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p95              decimal(19,4)  comment '通话订单数分位数·P95，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p100             decimal(19,4)  comment '通话订单数分位数·P100，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均'
)
comment 'PWA 女端通话与接单日报'
partitioned by (pt string comment '业务日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 单分区；用户级汇总以 dim_user_info_df 为左表，左关联活跃与通话用户级明细，
-- 承载计数、比率与订单数分位数（用户级样本）；时长分位数为订单级样本，以 dim_user_info_df 为左表
-- 左关联通话订单后单独聚合；两段均以 group by ... with cube 生成两个维度的交叉及 ALL 汇总行，最后按同组关联。

insert overwrite table ads_pwa_call_order_di partition (pt = '${bizdate}')
select
    t1.face_score_type,
    t1.register_type,
    t1.video_order_count,
    t1.paid_call_count,
    t1.valid_call_users,
    t1.call_users_ge60s,
    t1.long_call_users,
    t1.valid_call_count,
    t1.call_count_ge60s,
    t1.long_call_count,
    t1.call_rate,
    t1.call_rate_of_active,
    t1.call_minutes_per_active_user,
    t1.call_minutes_per_call_user,
    t1.orders_per_active_user,
    t1.valid_orders_per_active_user,
    t1.ge60s_orders_per_active_user,
    t1.long_orders_per_active_user,
    t2.call_duration_p10_minutes,
    t2.call_duration_p20_minutes,
    t2.call_duration_p30_minutes,
    t2.call_duration_p40_minutes,
    t2.call_duration_p50_minutes,
    t2.call_duration_p60_minutes,
    t2.call_duration_p70_minutes,
    t2.call_duration_p80_minutes,
    t2.call_duration_p90_minutes,
    t2.call_duration_p95_minutes,
    t2.call_duration_p100_minutes,
    t1.call_orders_p10,
    t1.call_orders_p20,
    t1.call_orders_p30,
    t1.call_orders_p40,
    t1.call_orders_p50,
    t1.call_orders_p60,
    t1.call_orders_p70,
    t1.call_orders_p80,
    t1.call_orders_p90,
    t1.call_orders_p95,
    t1.call_orders_p100
from (
    -- 用户级汇总：用户维表为左表，关联活跃、通话用户级明细后按两个维度 cube。
    select
        coalesce(face_score_type, 'ALL') as face_score_type,
        coalesce(register_type, 'ALL') as register_type,
        sum(order_count) as video_order_count,
        sum(paid_call_count) as paid_call_count,
        count(case when valid_user_flag = 1 then 1 end) as valid_call_users,
        count(case when ge60s_user_flag = 1 then 1 end) as call_users_ge60s,
        count(case when long_user_flag = 1 then 1 end) as long_call_users,
        sum(valid_call_count) as valid_call_count,
        sum(call_count_ge60s) as call_count_ge60s,
        sum(long_call_count) as long_call_count,
        cast(round(cast(count(case when valid_user_flag = 1 then 1 end) as double) / nullif(sum(golive_flag), 0), 6) as decimal(19, 6)) as call_rate,
        cast(round(cast(count(case when valid_user_flag = 1 then 1 end) as double) / nullif(sum(active_flag), 0), 6) as decimal(19, 6)) as call_rate_of_active,
        cast(round(sum(valid_call_seconds) / 60.0 / nullif(sum(active_flag), 0), 2) as decimal(19, 4)) as call_minutes_per_active_user,
        cast(round(sum(valid_call_seconds) / 60.0 / nullif(count(case when valid_user_flag = 1 then 1 end), 0), 2) as decimal(19, 4)) as call_minutes_per_call_user,
        cast(round(cast(sum(order_count) as double) / nullif(sum(active_flag), 0), 6) as decimal(19, 6)) as orders_per_active_user,
        cast(round(cast(sum(valid_call_count) as double) / nullif(sum(active_flag), 0), 6) as decimal(19, 6)) as valid_orders_per_active_user,
        cast(round(cast(sum(call_count_ge60s) as double) / nullif(sum(active_flag), 0), 6) as decimal(19, 6)) as ge60s_orders_per_active_user,
        cast(round(cast(sum(long_call_count) as double) / nullif(sum(active_flag), 0), 6) as decimal(19, 6)) as long_orders_per_active_user,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.1, true), 4) as decimal(19, 4)) as call_orders_p10,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.2, true), 4) as decimal(19, 4)) as call_orders_p20,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.3, true), 4) as decimal(19, 4)) as call_orders_p30,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.4, true), 4) as decimal(19, 4)) as call_orders_p40,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.5, true), 4) as decimal(19, 4)) as call_orders_p50,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.6, true), 4) as decimal(19, 4)) as call_orders_p60,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.7, true), 4) as decimal(19, 4)) as call_orders_p70,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.8, true), 4) as decimal(19, 4)) as call_orders_p80,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.9, true), 4) as decimal(19, 4)) as call_orders_p90,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 0.95, true), 4) as decimal(19, 4)) as call_orders_p95,
        cast(round(percentile_cont(cast(case when orders_lt_10000 > 0 then orders_lt_10000 end as double), 1.0, true), 4) as decimal(19, 4)) as call_orders_p100
    from (
        select
            t1.user_id,
            case when t1.face_score rlike '^[0-9]+$' and cast(t1.face_score as bigint) >= 70 then '小美' else '非小美' end as face_score_type,
            -- to_date 返回 DATETIME，须 cast 成 DATE 才能与 t1.register_day 做 datediff，勿省略。
            case
                when t1.register_day is null then null
                when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), t1.register_day, 'dd') <= 0 then '当日新增'
                when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), t1.register_day, 'dd') between 1 and 7 then '新增1-7天'
                else '新增7天以上'
            end as register_type,
            coalesce(t2.active_flag, 0) as active_flag,
            coalesce(t2.golive_flag, 0) as golive_flag,
            coalesce(t3.order_count, 0) as order_count,
            coalesce(t3.paid_call_count, 0) as paid_call_count,
            coalesce(t3.valid_call_count, 0) as valid_call_count,
            coalesce(t3.call_count_ge60s, 0) as call_count_ge60s,
            coalesce(t3.long_call_count, 0) as long_call_count,
            coalesce(t3.valid_call_seconds, 0) as valid_call_seconds,
            coalesce(t3.orders_lt_10000, 0) as orders_lt_10000,
            coalesce(t3.valid_user_flag, 0) as valid_user_flag,
            coalesce(t3.ge60s_user_flag, 0) as ge60s_user_flag,
            coalesce(t3.long_user_flag, 0) as long_user_flag
        from (
            -- 用户维表：源 userinfo.app_name IN (3, 32, 33, 113) 经 dim_pub_app_df 映射为 haven_pwa / savvy / savvy_android / earningai_android；
            -- created_at 由同步链路按美东时间落地，直接取日期。
            select
                user_id,
                face_score,
                to_date(created_at) as register_day
            from sitindw.dim_user_info_df
            where pt = '${bizdate}'
              and app_name in ('haven_pwa', 'savvy', 'savvy_android', 'earningai_android')
              and gender = 'female'
              and deleted_at is null
        ) t1
        left join (
            -- 活跃与 Live：用户级，一行一个用户日，包含在线时长为 0 的记录。
            select
                user_id,
                1 as active_flag,
                max(case when live_online_duration > 0 then 1 else 0 end) as golive_flag
            from sitindw.dws_user_pwa_behavior_di
            where pt = '${bizdate}'
            group by user_id
        ) t2 on t1.user_id = t2.user_id
        left join (
            -- 通话：以女端用户聚合；有效/60s/120s 标记与订单数均按 10000 秒上界过滤。
            select
                female_user_id as user_id,
                count(*) as order_count,
                count(case when amount > 0 then 1 end) as paid_call_count,
                count(case when call_duration >= 5 and call_duration < 10000 then 1 end) as valid_call_count,
                count(case when call_duration >= 60 and call_duration < 10000 then 1 end) as call_count_ge60s,
                count(case when call_duration >= 120 and call_duration < 10000 then 1 end) as long_call_count,
                sum(case when call_duration < 10000 then call_duration end) as valid_call_seconds,
                count(case when call_duration < 10000 then 1 end) as orders_lt_10000,
                max(case when call_duration >= 5 and call_duration < 10000 then 1 else 0 end) as valid_user_flag,
                max(case when call_duration >= 60 and call_duration < 10000 then 1 else 0 end) as ge60s_user_flag,
                max(case when call_duration >= 120 and call_duration < 10000 then 1 else 0 end) as long_user_flag
            from sitindw.dwd_social_call_di
            where pt = '${bizdate}'
              and `status` = 'PAID'
              and order_type = 'VIDEO_CALL'
              and call_duration > 0
            group by female_user_id
        ) t3 on t1.user_id = t3.user_id
    ) t
    group by face_score_type, register_type with cube
) t1
left join (
    -- 时长分位数：用户维表为左表左关联通话订单，组内订单级样本，过滤 duration < 10000，单位分钟。
    select
        coalesce(face_score_type, 'ALL') as face_score_type,
        coalesce(register_type, 'ALL') as register_type,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.1, true), 4) as decimal(19, 4)) as call_duration_p10_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.2, true), 4) as decimal(19, 4)) as call_duration_p20_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.3, true), 4) as decimal(19, 4)) as call_duration_p30_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.4, true), 4) as decimal(19, 4)) as call_duration_p40_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.5, true), 4) as decimal(19, 4)) as call_duration_p50_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.6, true), 4) as decimal(19, 4)) as call_duration_p60_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.7, true), 4) as decimal(19, 4)) as call_duration_p70_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.8, true), 4) as decimal(19, 4)) as call_duration_p80_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.9, true), 4) as decimal(19, 4)) as call_duration_p90_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 0.95, true), 4) as decimal(19, 4)) as call_duration_p95_minutes,
        cast(round(percentile_cont(cast(case when call_duration < 10000 then call_duration / 60.0 end as double), 1.0, true), 4) as decimal(19, 4)) as call_duration_p100_minutes
    from (
        select
            t1.face_score_type,
            t1.register_type,
            t2.call_duration
        from (
            select
                user_id,
                case when face_score rlike '^[0-9]+$' and cast(face_score as bigint) >= 70 then '小美' else '非小美' end as face_score_type,
                case
                    when register_day is null then null
                    when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), register_day, 'dd') <= 0 then '当日新增'
                    when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), register_day, 'dd') between 1 and 7 then '新增1-7天'
                    else '新增7天以上'
                end as register_type
            from (
                select
                    user_id,
                    face_score,
                    to_date(created_at) as register_day
                from sitindw.dim_user_info_df
                where pt = '${bizdate}'
                  and app_name in ('haven_pwa', 'savvy', 'savvy_android', 'earningai_android')
                  and gender = 'female'
                  and deleted_at is null
            ) t
        ) t1
        left join (
            select
                female_user_id,
                call_duration
            from sitindw.dwd_social_call_di
            where pt = '${bizdate}'
              and `status` = 'PAID'
              and order_type = 'VIDEO_CALL'
              and call_duration > 0
        ) t2 on t1.user_id = t2.female_user_id
    ) t
    group by face_score_type, register_type with cube
) t2 on t1.face_score_type = t2.face_score_type and t1.register_type = t2.register_type
;
