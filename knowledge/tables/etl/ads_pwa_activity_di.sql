-- ads_pwa_activity_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PWA 女端活跃与规模日报，单日覆盖 ${bizdate} 分区。
--    活跃、在线时长与 Live 来自 dws_user_pwa_behavior_di（源 db_monitor.pwa_daily_data）；
--    通话人数与有效通话时长来自 dwd_social_call_di（源 dora.user_call_order）；
--    已成材人数来自 dwd_trade_withdraw_di 全历史累计（源 dora.user_withdraw_task，按创建日分区，
--    遍历 pt <= ${bizdate} 全部历史分区，含当天创建当天达标的单）；
--    IG 活跃人数来自 dwd_social_online_session_di（社交代理设备在线会话，pt = connect_time 的美东日期，
--    源 dora.sp_v3_online_session；平台 IG/INSTAGRAM 已归一为 IG，仅含已闭合会话）；
--    用户信息取 dim_user_info_df 快照（pt = ${bizdate}）。
-- 2. 用户范围（与 ads_pwa_overview_di、ads_pwa_call_order_di、ads_pwa_income_withdraw_di 一致）：
--    app_name in ('haven_pwa', 'savvy', 'savvy_android', 'earningai_android')（源 userinfo.app_name 经 dim_pub_app_df 映射）、
--    gender = 'female'、deleted_at is null。
-- 3. 维度（与三张 PWA ADS 一致）：face_score_type（颜值类型）小美（face_score >= 70）/ 非小美（含 unknown、0）；
--    register_type（注册时长类型）按注册日期与业务日差值：<= 0 当日新增（保留 <= 0 这一既有边界）、1 至 7 新增1-7天、大于 7 新增7天以上；
--    group by ... with cube 生成两个维度各自及共同的 ALL 汇总行。
-- 4. 指标口径：
--    活跃人数 = 用户行为日表的用户日行数，含在线时长为 0；Live 人数 = Live 秒数大于 0 的用户数；
--    通话人数 = PAID 视频通话、时长大于 0 且小于 10000 秒的去重女端人数；
--    已成材人数 = 日末累计提现 amount >= 50 美元且日初累计未达标（< 50）的用户数，全部提现状态，非成材存量；
--    IG 活跃人数 = 当日有 IG 平台在线会话（pt = ${bizdate}，即 connect_time 当天）且当日活跃（用户行为日表有记录）的女端用户数；
--    不要求当日新建绑定，统计全部已绑定且当天活跃的用户；
--    在线/Live 时长 = 秒数合计除以 3600；人均在线/Live 时长 = 秒数合计除以 60 除以活跃人数；
--    Live 率 = Live 人数除以活跃人数；Live 时长占用率 = 有效通话秒数合计除以 Live 秒数合计。
-- 5. Live 时长分位数：组内用户级样本（Live 秒数合计除以 60.0，过滤 Live 秒数 > 0），连续线性插值（percentile_cont）、
--    round 4；无样本输出 NULL，分位数不能相加或平均；第三个参数 true 表示忽略 NULL 样本（样本全空时输出 NULL）。
-- 6. 比率均按同日同组分子、分母计算（分母为 0 时输出 NULL），不做比率的跨组相加。
-- 7. IG 活跃人数按在线会话平台口径：会话仅含已闭合会话，当日仍在线未断开的会话不在 dwd_social_online_session_di 内，
--    会低估当日正在托管中的 IG 活跃人数；平台名称由 DWD 层归一（IG 与 INSTAGRAM 合并）。
--
-- 变更记录：
-- 1030 修改 ig_auth_users 口径：由“当日新增有效 IG 卡片且注册日为当日（新增 IG 绑定）”改为
--    “当日有 IG 平台在线会话且当日活跃（IG 活跃人数）”，来源改为 dwd_social_online_session_di。

create table if not exists ads_pwa_activity_di
(
    face_score_type                string         comment '颜值类型：小美、非小美、ALL 全部',
    register_type                  string         comment '注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部',
    active_users                   bigint         comment '活跃人数（在线用户数）：用户行为日表当日按 user_id 去重的用户数，含在线时长为 0 的用户',
    ig_auth_users                  bigint         comment 'IG 活跃人数：当日有 IG 平台在线会话（connect_time 当天）且当日活跃的女端用户数，不限绑定日期；仅含已闭合会话',
    golive_users                   bigint         comment 'Live 人数：Live 秒数大于 0 的用户数',
    call_users_any                 bigint         comment '通话人数：通话时长大于 0 且小于 10000 秒的去重女端人数',
    chengcai_new_users             bigint         comment '已成材人数：日末累计提现 amount >= 50 美元且日初累计未达标的用户数（全部提现状态），不等于成材存量',
    online_hours                   decimal(19,4)  comment '在线时长，小时：在线秒数合计除以 3600',
    live_hours                     decimal(19,4)  comment 'Live 时长，小时：Live 秒数合计除以 3600',
    live_rate                      decimal(19,6)  comment 'Live 率：Live 人数除以活跃人数，分母为 0 时为 NULL',
    online_minutes_per_active_user decimal(19,4)  comment '人均在线时长，分钟：在线秒数合计除以 60 除以活跃人数，分母为 0 时为 NULL',
    live_minutes_per_active_user   decimal(19,4)  comment '人均 live 时长，分钟：Live 秒数合计除以 60 除以活跃人数，分母为 0 时为 NULL',
    live_call_hours_ratio          decimal(19,6)  comment 'Live 时长占用率（通话时长/live 时长，比例）：有效通话秒数合计除以 Live 秒数合计，分母为 0 时为 NULL',
    live_duration_p10_minutes      decimal(19,4)  comment 'live 时长分位数·P10，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p20_minutes      decimal(19,4)  comment 'live 时长分位数·P20，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p30_minutes      decimal(19,4)  comment 'live 时长分位数·P30，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p40_minutes      decimal(19,4)  comment 'live 时长分位数·P40，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p50_minutes      decimal(19,4)  comment 'live 时长分位数·P50，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p60_minutes      decimal(19,4)  comment 'live 时长分位数·P60，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p70_minutes      decimal(19,4)  comment 'live 时长分位数·P70，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p80_minutes      decimal(19,4)  comment 'live 时长分位数·P80，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p90_minutes      decimal(19,4)  comment 'live 时长分位数·P90，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p95_minutes      decimal(19,4)  comment 'live 时长分位数·P95，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_duration_p100_minutes     decimal(19,4)  comment 'live 时长分位数·P100，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    live_users_b0                  bigint         comment 'live时长分布·0：当日用户日 Live 分钟数等于 0 的活跃人数，含未开播 0 档',
    live_users_b0_5                bigint         comment 'live时长分布·(0-5]：当日用户日 Live 分钟数落入 (0, 5] 的活跃人数',
    live_users_b5_10               bigint         comment 'live时长分布·(5,10]：当日用户日 Live 分钟数落入 (5, 10] 的活跃人数',
    live_users_b10_30              bigint         comment 'live时长分布·(10,30]：当日用户日 Live 分钟数落入 (10, 30] 的活跃人数',
    live_users_b30_60              bigint         comment 'live时长分布·(30,60]：当日用户日 Live 分钟数落入 (30, 60] 的活跃人数',
    live_users_b60_120             bigint         comment 'live时长分布·(60,120]：当日用户日 Live 分钟数落入 (60, 120] 的活跃人数',
    live_users_b120p               bigint         comment 'live时长分布·(120+]：当日用户日 Live 分钟数落入 (120, +∞) 的活跃人数'
)
comment 'PWA 女端活跃与规模日报'
partitioned by (pt string comment '业务日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 单分区；以 dim_user_info_df 为左表，左关联活跃/Live、通话、提现累计、
-- IG 在线会话用户级明细，group by ... with cube 生成两个维度的交叉及 ALL 汇总行。

insert overwrite table ads_pwa_activity_di partition (pt = '${bizdate}')
select
    coalesce(face_score_type, 'ALL') as face_score_type,
    coalesce(register_type, 'ALL') as register_type,
    sum(active_flag) as active_users,
    sum(ig_auth_flag) as ig_auth_users,
    sum(golive_flag) as golive_users,
    sum(call_user_flag) as call_users_any,
    sum(chengcai_flag) as chengcai_new_users,
    cast(sum(online_seconds) / 3600.0 as decimal(19, 4)) as online_hours,
    cast(sum(live_seconds) / 3600.0 as decimal(19, 4)) as live_hours,
    cast(round(cast(sum(golive_flag) as double) / nullif(sum(active_flag), 0), 6) as decimal(19, 6)) as live_rate,
    cast(round(sum(online_seconds) / 60.0 / nullif(sum(active_flag), 0), 2) as decimal(19, 4)) as online_minutes_per_active_user,
    cast(round(sum(live_seconds) / 60.0 / nullif(sum(active_flag), 0), 2) as decimal(19, 4)) as live_minutes_per_active_user,
    cast(round(sum(valid_call_seconds) / nullif(sum(live_seconds), 0), 6) as decimal(19, 6)) as live_call_hours_ratio,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.1, true), 4) as decimal(19, 4)) as live_duration_p10_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.2, true), 4) as decimal(19, 4)) as live_duration_p20_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.3, true), 4) as decimal(19, 4)) as live_duration_p30_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.4, true), 4) as decimal(19, 4)) as live_duration_p40_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.5, true), 4) as decimal(19, 4)) as live_duration_p50_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.6, true), 4) as decimal(19, 4)) as live_duration_p60_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.7, true), 4) as decimal(19, 4)) as live_duration_p70_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.8, true), 4) as decimal(19, 4)) as live_duration_p80_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.9, true), 4) as decimal(19, 4)) as live_duration_p90_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 0.95, true), 4) as decimal(19, 4)) as live_duration_p95_minutes,
    cast(round(percentile_cont(cast(case when live_seconds > 0 then live_seconds / 60.0 end as double), 1.0, true), 4) as decimal(19, 4)) as live_duration_p100_minutes,
    count(case when active_flag = 1 and live_seconds = 0 then 1 end) as live_users_b0,
    count(case when live_seconds > 0 and live_seconds <= 300 then 1 end) as live_users_b0_5,
    count(case when live_seconds > 300 and live_seconds <= 600 then 1 end) as live_users_b5_10,
    count(case when live_seconds > 600 and live_seconds <= 1800 then 1 end) as live_users_b10_30,
    count(case when live_seconds > 1800 and live_seconds <= 3600 then 1 end) as live_users_b30_60,
    count(case when live_seconds > 3600 and live_seconds <= 7200 then 1 end) as live_users_b60_120,
    count(case when live_seconds > 7200 then 1 end) as live_users_b120p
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
        coalesce(t2.online_seconds, 0) as online_seconds,
        coalesce(t2.live_seconds, 0) as live_seconds,
        coalesce(t3.call_user_flag, 0) as call_user_flag,
        coalesce(t3.valid_call_seconds, 0) as valid_call_seconds,
        coalesce(t4.chengcai_flag, 0) as chengcai_flag,
        case when t5.user_id is not null and coalesce(t2.active_flag, 0) = 1 then 1 else 0 end as ig_auth_flag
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
        -- 活跃、在线与 Live：用户级，一行一个用户日，包含在线时长为 0 的记录；多行按用户合计。
        select
            user_id,
            1 as active_flag,
            max(case when live_online_duration > 0 then 1 else 0 end) as golive_flag,
            sum(online_duration) as online_seconds,
            sum(live_online_duration) as live_seconds
        from sitindw.dws_user_pwa_behavior_di
        where pt = '${bizdate}'
        group by user_id
    ) t2 on t1.user_id = t2.user_id
    left join (
        -- 通话：PAID 视频通话、时长大于 0 的订单聚合到女端用户级；通话人数与有效通话时长均按 10000 秒上界过滤。
        select
            female_user_id as user_id,
            max(case when call_duration < 10000 then 1 else 0 end) as call_user_flag,
            sum(case when call_duration < 10000 then call_duration end) as valid_call_seconds
        from sitindw.dwd_social_call_di
        where pt = '${bizdate}'
          and `status` = 'PAID'
          and order_type = 'VIDEO_CALL'
          and call_duration > 0
        group by female_user_id
    ) t3 on t1.user_id = t3.user_id
    left join (
        -- 已成材：遍历提现全部历史分区（pt <= ${bizdate}），按用户汇总全部状态提现金额；
        -- 日末累计 >= 50 美元且日初累计 < 50（当日跨过达标线）标记为 1，日初已达标用户不重复计入。
        select
            user_id,
            case when sum(amount) >= 50 and sum(case when pt < '${bizdate}' then amount else 0 end) < 50 then 1 else 0 end as chengcai_flag
        from sitindw.dwd_trade_withdraw_di
        where pt <= '${bizdate}'
        group by user_id
    ) t4 on t1.user_id = t4.user_id
    left join (
        -- IG 活跃：当日有 IG 平台在线会话的用户（pt = connect_time 的美东日期，即 connect_time 当天）；
        -- 会话表平台已由 DWD 层归一（IG 与 INSTAGRAM 合并），仅含已闭合会话。
        select
            user_id
        from sitindw.dwd_social_online_session_di
        where pt = '${bizdate}'
          and platform = 'IG'
        group by user_id
    ) t5 on t1.user_id = t5.user_id
) t
group by face_score_type, register_type with cube
;
