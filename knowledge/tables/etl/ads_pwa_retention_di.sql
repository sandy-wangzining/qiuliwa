-- ads_pwa_retention_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PWA 女端新增用户留存日报（分应用首提 Cohort）。以 dim_user_info_df 各回滚 cohort 日当天快照为左表
--    （按当天 app 取对应首提档位，与其他 PWA ADS 的用户范围一致），关联用户窗口内最早一笔提现（dwd_trade_withdraw_di，
--    源 dora.user_withdraw_task，按创建日分区，扫描创建日 bizdate-14 至 bizdate）与留存命中（dws_user_pwa_behavior_di，
--    源 db_monitor.pwa_daily_data_et，pt = 业务日，一行一个用户日）。
--    时间字段为美东墙上时间（MC 会话时区 America/New_York 渲染，夏令时自适应），直接取日期。
-- 2. 分区与刷新：分区 pt = cohort 日（D0）。每日只回滚需要回滚的分区：bizdate（cohort 新建）、bizdate-1（D1 观察日）、
--    bizdate-3（D3）、bizdate-4（D4）、bizdate-5（D5）、bizdate-6（D6）、bizdate-7（D7）、bizdate-14（D14，写入后冻结），
--    仅输出回滚日的行，其余分区不再变化；未观察到的 Dk 人数与比率输出 NULL、不填 0；D30 当前未实现，恒为 NULL
--    （实现时回滚日增加 bizdate-30、首提扫描起点改为 bizdate-30、观察窗口起点改为 bizdate-29）。
-- 3. 用户范围（与其他 PWA ADS 一致）：app_name 为 haven_pwa、savvy、savvy_android、earningai_android
--    （源 userinfo.app_name IN (3, 32, 33, 113) 经 dim_pub_app_df 映射）、gender = 'female'、deleted_at is null。
-- 4. 维度：face_score_type 小美（face_score >= 70）/ 非小美（含 unknown、0），另出 ALL 汇总行；不含注册时长子维度；
--    留存类型当前固定「新增留存」。
-- 5. Cohort 口径：当日注册且当日最早一笔提现申请金额严格等于对应首提档位的用户：app 3/32/33（haven_pwa、savvy、savvy_android）
--    为 0.5 美元、app 113（earningai_android）为 1.4 美元；首笔取用户窗口内最早一笔提现（按 create_time 排序，
--    不限金额），注册日与首提日均按美东自然日且必须严格相等；不筛提现状态；用户属性、app 档位与颜值均按 cohort 日当天快照；
--    Dk 分层固定 D0 快照，命中不再重新分层；cohort 为空的日子不输出行。
-- 6. 留存口径：Dk 人数 = 同一 D0 cohort 用户在 D0+k 当日在线时长大于 0 的去重人数（k = 1、3、4、5、6、7、14）；
--    比率 = 分子 / 分母，分母为 0 或未观察时为 NULL，按同日同组分子分母计算，不相加比率。
-- 7. 边界：用户属性按 cohort 日当天快照（历史分区分层固定、不随快照更新漂移），与分析师取 userinfo 当前态存在时点差；
--    dwd_trade_withdraw_di 按创建日近 15 天滚动重写、更早分区冻结，本表只扫描创建日 bizdate-14 至 bizdate，
--    创建时间与金额不可变，不影响历史首笔定位（首提必须发生在 cohort 日当天，窗口已覆盖）；
--    dws_user_pwa_behavior_di 分区必须为最终态（源表晚到数据需先回刷对应 DWS 分区再跑本表），
--    否则留存人数会与源表当前态存在差异；分区在观察日回滚后冻结，行为数据晚到需在对应观察日重跑或事后回刷该分区补齐。
--
-- 变更记录：
-- 20261112 修正首提判定与用户快照时点：首提改为用户窗口内最早一笔提现（不限金额，按 create_time 排序）后匹配档位；
--      用户属性、app 档位与颜值改用 cohort 日当天快照（原为 bizdate 快照），避免换 app、删号或颜值变化导致 cohort 漂移。

create table if not exists ads_pwa_retention_di
(
    face_score_type             string         comment '颜值类型：小美、非小美、ALL 全部',
    retention_type              string         comment '留存类型：新增留存（当前固定）',
    onboarding_cohort_users     bigint         comment '新增人数（分应用首提 Cohort）：当日注册且当日最早一笔提现申请金额严格等于对应首提档位的 PWA 女用户数，注册日与首提日均按美东自然日，用户属性与档位按 cohort 日当天快照，不筛提现状态',
    onboarding_cohort_d1_users  bigint         comment 'D1 留存人数：同一 D0 cohort 在 D0+1 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d1_rate   decimal(19,6)  comment 'D1 留存率：D1 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d3_users  bigint         comment 'D3 留存人数：同一 D0 cohort 在 D0+3 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d3_rate   decimal(19,6)  comment 'D3 留存率：D3 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d4_users  bigint         comment 'D4 留存人数：同一 D0 cohort 在 D0+4 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d4_rate   decimal(19,6)  comment 'D4 留存率：D4 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d5_users  bigint         comment 'D5 留存人数：同一 D0 cohort 在 D0+5 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d5_rate   decimal(19,6)  comment 'D5 留存率：D5 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d6_users  bigint         comment 'D6 留存人数：同一 D0 cohort 在 D0+6 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d6_rate   decimal(19,6)  comment 'D6 留存率：D6 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d7_users  bigint         comment 'D7 留存人数：同一 D0 cohort 在 D0+7 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d7_rate   decimal(19,6)  comment 'D7 留存率：D7 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d14_users bigint         comment 'D14 留存人数：同一 D0 cohort 在 D0+14 当日在线时长大于 0 的用户数，未观察为 NULL',
    onboarding_cohort_d14_rate  decimal(19,6)  comment 'D14 留存率：D14 留存人数除以新增人数，分母为 0 或未观察时为 NULL',
    onboarding_cohort_d30_users bigint         comment 'D30 留存人数：当前 D30 未实现，恒为 NULL',
    onboarding_cohort_d30_rate  decimal(19,6)  comment 'D30 留存率：当前 D30 未实现，恒为 NULL'
)
comment 'PWA 女端新增用户留存日报（分应用首提 Cohort）'
partitioned by (pt string comment 'cohort 业务日期（D0），yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，只回滚需要回滚的分区（bizdate、bizdate-1、-3、-4、-5、-6、-7、-14）：
-- 以 dim_user_info_df 各回滚 cohort 日当天快照为左表（按当天 app 取首提档位），关联用户窗口内最早一笔提现
-- （金额须等于档位、日期等于 cohort 日）与观察窗口内在线用户日，按颜值类型及其 ALL 汇总输出（未观察的 Dk 输出 NULL）。

insert overwrite table ads_pwa_retention_di partition (pt)
select
    coalesce(face_score_type, 'ALL') as face_score_type,
    '新增留存' as retention_type,
    onboarding_cohort_users,
    onboarding_cohort_d1_users,
    cast(round(cast(onboarding_cohort_d1_users as double) / nullif(onboarding_cohort_users, 0), 6) as decimal(19, 6)) as onboarding_cohort_d1_rate,
    onboarding_cohort_d3_users,
    cast(round(cast(onboarding_cohort_d3_users as double) / nullif(onboarding_cohort_users, 0), 6) as decimal(19, 6)) as onboarding_cohort_d3_rate,
    onboarding_cohort_d4_users,
    cast(round(cast(onboarding_cohort_d4_users as double) / nullif(onboarding_cohort_users, 0), 6) as decimal(19, 6)) as onboarding_cohort_d4_rate,
    onboarding_cohort_d5_users,
    cast(round(cast(onboarding_cohort_d5_users as double) / nullif(onboarding_cohort_users, 0), 6) as decimal(19, 6)) as onboarding_cohort_d5_rate,
    onboarding_cohort_d6_users,
    cast(round(cast(onboarding_cohort_d6_users as double) / nullif(onboarding_cohort_users, 0), 6) as decimal(19, 6)) as onboarding_cohort_d6_rate,
    onboarding_cohort_d7_users,
    cast(round(cast(onboarding_cohort_d7_users as double) / nullif(onboarding_cohort_users, 0), 6) as decimal(19, 6)) as onboarding_cohort_d7_rate,
    onboarding_cohort_d14_users,
    cast(round(cast(onboarding_cohort_d14_users as double) / nullif(onboarding_cohort_users, 0), 6) as decimal(19, 6)) as onboarding_cohort_d14_rate,
    cast(null as bigint) as onboarding_cohort_d30_users,
    cast(null as decimal(19, 6)) as onboarding_cohort_d30_rate,
    cohort_day as pt
from (
    -- 按 cohort 日 × 颜值类型汇总，grouping sets 出颜值层的 ALL 汇总行；Dk 未观察（cohort 日 + k > bizdate）时输出 NULL
    select
        t1.cohort_day,
        t1.obs_days,
        t1.face_score_type,
        count(distinct t1.user_id) as onboarding_cohort_users,
        case when t1.obs_days >= 1 then count(distinct case when t2.day = t1.d1_day then t2.user_id end) end as onboarding_cohort_d1_users,
        case when t1.obs_days >= 3 then count(distinct case when t2.day = t1.d3_day then t2.user_id end) end as onboarding_cohort_d3_users,
        case when t1.obs_days >= 4 then count(distinct case when t2.day = t1.d4_day then t2.user_id end) end as onboarding_cohort_d4_users,
        case when t1.obs_days >= 5 then count(distinct case when t2.day = t1.d5_day then t2.user_id end) end as onboarding_cohort_d5_users,
        case when t1.obs_days >= 6 then count(distinct case when t2.day = t1.d6_day then t2.user_id end) end as onboarding_cohort_d6_users,
        case when t1.obs_days >= 7 then count(distinct case when t2.day = t1.d7_day then t2.user_id end) end as onboarding_cohort_d7_users,
        case when t1.obs_days >= 14 then count(distinct case when t2.day = t1.d14_day then t2.user_id end) end as onboarding_cohort_d14_users
    from (
        select
            t1.user_id,
            t1.cohort_day,
            to_char(dateadd(to_date(t1.cohort_day, 'yyyyMMdd'), 1, 'dd'), 'yyyyMMdd') as d1_day,
            to_char(dateadd(to_date(t1.cohort_day, 'yyyyMMdd'), 3, 'dd'), 'yyyyMMdd') as d3_day,
            to_char(dateadd(to_date(t1.cohort_day, 'yyyyMMdd'), 4, 'dd'), 'yyyyMMdd') as d4_day,
            to_char(dateadd(to_date(t1.cohort_day, 'yyyyMMdd'), 5, 'dd'), 'yyyyMMdd') as d5_day,
            to_char(dateadd(to_date(t1.cohort_day, 'yyyyMMdd'), 6, 'dd'), 'yyyyMMdd') as d6_day,
            to_char(dateadd(to_date(t1.cohort_day, 'yyyyMMdd'), 7, 'dd'), 'yyyyMMdd') as d7_day,
            to_char(dateadd(to_date(t1.cohort_day, 'yyyyMMdd'), 14, 'dd'), 'yyyyMMdd') as d14_day,
            case when t1.face_score rlike '^[0-9]+$' and cast(t1.face_score as bigint) >= 70 then '小美' else '非小美' end as face_score_type,
            datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), cast(to_date(t1.cohort_day, 'yyyyMMdd') as date), 'dd') as obs_days
        from (
            -- 用户维表：按各回滚 cohort 日当天快照（历史分层固定、不随快照更新漂移）；源 userinfo.app_name IN (3, 32, 33, 113)
            -- 经 dim_pub_app_df 映射为 haven_pwa / savvy / savvy_android / earningai_android；created_at 为美东墙上时间，直接取日期。
            select
                pt as cohort_day,
                user_id,
                face_score,
                to_char(to_date(created_at), 'yyyyMMdd') as register_day,
                cast(case when app_name = 'earningai_android' then 1.4 else 0.5 end as decimal(19, 4)) as first_withdraw_amount
            from sitindw.dim_user_info_df
            where pt in (
                '${bizdate}',
                to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -1, 'dd'), 'yyyyMMdd'),
                to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -3, 'dd'), 'yyyyMMdd'),
                to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -4, 'dd'), 'yyyyMMdd'),
                to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -5, 'dd'), 'yyyyMMdd'),
                to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'),
                to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -7, 'dd'), 'yyyyMMdd'),
                to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -14, 'dd'), 'yyyyMMdd')
            )
              and (app_name = 'haven_pwa' or app_name = 'savvy' or app_name = 'savvy_android' or app_name = 'earningai_android')
              and gender = 'female'
              and deleted_at is null
        ) t1
        -- 用户窗口内最早一笔提现（不限金额，按 create_time 排序；不筛提现状态），金额须等于 cohort 日当天 app 档位：
        -- haven_pwa / savvy / savvy_android 取 0.5 美元，earningai_android 取 1.4 美元。
        inner join (
            select user_id, amount, first_day
            from (
                select
                    user_id,
                    cast(amount as decimal(19, 4)) as amount,
                    to_char(to_date(create_time), 'yyyyMMdd') as first_day,
                    -- create_time 为 yyyy-MM-dd HH:mi:ss，按字符串排序即时间顺序；to_date 会丢时分秒，不能用于取首笔
                    row_number() over (partition by user_id order by create_time) as rn
                from sitindw.dwd_trade_withdraw_di
                where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -14, 'dd'), 'yyyyMMdd')
                  and pt <= '${bizdate}'
            ) t
            where rn = 1
        ) t2 on t1.user_id = t2.user_id and t2.amount = t1.first_withdraw_amount
        -- 仅当日注册且当日首笔金额严格等于对应档位的用户（注册日 = 首提日 = cohort 日，均按美东自然日）进本表；
        -- 回滚日清单（bizdate、bizdate-1/-3/-4/-5/-6/-7/-14）已在用户维表 pt 过滤中限定。
        where t2.first_day = t1.cohort_day and t1.cohort_day = t1.register_day
    ) t1
    left join (
        -- 回滚日的 D1、D3~D7、D14 目标日（bizdate-13 至 bizdate）的在线用户日，一行一个（用户、日）
        select
            user_id,
            pt as day
        from sitindw.dws_user_pwa_behavior_di
        where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -13, 'dd'), 'yyyyMMdd')
          and pt <= '${bizdate}'
          and online_duration > 0
        group by user_id, pt
    ) t2 on t1.user_id = t2.user_id
    group by grouping sets ((t1.cohort_day, t1.obs_days, t1.face_score_type), (t1.cohort_day, t1.obs_days))
) t
;
