-- ads_pwa_overview_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PWA 女端经营大盘日报，单日覆盖 ${bizdate} 分区。
--    活动、在线时长与 Live 来自 dws_user_pwa_behavior_di（源 db_monitor.pwa_daily_data）；
--    通话来自 dwd_social_call_di（源 dora.user_call_order）；
--    收入来自 dwd_trade_pwa_balance_change_di（源 dora.pwa_user_balance_change_history）；
--    用户信息取 dim_user_info_df 快照（pt = ${bizdate}）。
-- 2. 用户范围：app_name IN (3, 32, 33, 113)（源 userinfo.app_name，经 dim_pub_app_df 映射后为
--    haven_pwa / savvy / savvy_android / earningai_android）、gender = 2（female）、deleted_at is null。
-- 3. face_score_type（颜值类型）：face_score >= 70 为小美；dim_user_info_df.face_score 为空或 0
--    时已输出 unknown，按 0 处理归非小美；值为 小美 / 非小美 / ALL。
-- 4. register_type（注册时长类型）：业务日期减 userinfo.created_at 的注册日期
--    （created_at 由同步链路按美东时间落地，直接取日期，不再转时区），<= 0 为当日新增、
--    1 至 7 为新增1-7天、大于 7 为新增7天以上；保留 <= 0 这一既有边界。
-- 5. 收入口径（对齐报表）：先按（用户、change_type）对正向流水（balance_change > 0）汇总到美分，
--    再按用户汇总；noise 类型整体剔除：ONBOARDING_TASK、DAILY_TASK、WAITING_REWARD、MOCK_VIDEO、
--    BFF_REWARD、SPIN_COST、SPIN_WIN、SPIN_NOT_ENOUGH_REWARD、SEND_GIFT、USER_VIDEO_TEST_LOSS；
--    video = VIDEO_CALL，message = MESSAGE_TEXT + PWA4 + INS_MESSAGE_TEXT，其余归 other；
--    总收入为 video + message + other，含其他创收收入，故总收入不必等于视频收入 + 消息收入；
--    金额与人数均只统计用户级金额 > 0。
-- 6. 通话口径：总通话数 = status = PAID、order_type = VIDEO_CALL、call_duration > 0 的订单；
--    有效通话 = call_duration >= 5 且 < 10000 的订单；通话总时长 = call_duration < 10000 的秒数合计；
--    付费通话 = amount > 0 的订单。
-- 7. 输出粒度：业务日 × face_score_type × register_type，两维各自含 ALL 汇总（group by ... with cube）。
-- 8. 比率均为同日同组分子分母计算，分母为 0 时输出 NULL。
-- 9. 在线时长≥15min DAU：当日在线秒数合计 ≥ 900 秒的活跃用户数（含 900 秒边界）；在线秒数取
--    dws_user_pwa_behavior_di.online_duration 按用户合计，无行为记录的用户不计入。
--
-- 变更记录：
-- 1030 新增 active_users_ge15min（在线时长≥15min DAU）：当日在线秒数合计 ≥ 900 秒的活跃用户数。

create table if not exists ads_pwa_overview_di
(
    face_score_type           string        comment '颜值类型：小美、非小美、ALL 全部',
    register_type             string        comment '注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部',
    active_users              bigint        comment '活跃人数：用户行为日表当日按 user_id 去重的用户数，含在线时长为 0 的用户',
    golive_users              bigint        comment 'Live 总人数：Live 秒数大于 0 的用户数',
    message_income_users      bigint        comment '有消息收入人数：消息收入大于 0 的用户数',
    video_income_users        bigint        comment '有视频收入人数：视频收入大于 0 的用户数',
    real_income               decimal(19,4) comment '总收入，美元：视频收入、消息收入与其他创收收入之和',
    video_income              decimal(19,4) comment '视频收入，美元',
    message_income            decimal(19,4) comment '消息收入，美元',
    valid_call_hours          decimal(19,4) comment '通话总时长，小时：有效通话秒数合计除以 3600',
    live_hours                decimal(19,4) comment 'Live 总时长，小时：Live 秒数合计除以 3600',
    live_call_hours_ratio     decimal(19,4) comment 'Live 时长占用率：通话总时长除以 Live 总时长，分母为 0 时为 NULL',
    video_order_count         bigint        comment '总通话数：PAID、视频通话、时长大于 0 的订单数',
    call_valid_rate           decimal(19,4) comment '有效通话占比：有效通话数除以总通话数，分母为 0 时为 NULL',
    paid_call_share_of_orders decimal(19,4) comment '付费通话数占比：付费通话数除以总通话数，分母为 0 时为 NULL',
    active_users_ge15min      bigint        comment '在线时长≥15min活跃人数（DAU）：当日在线秒数合计 ≥ 900 秒的活跃用户数（含边界 15 分钟）'
)
comment 'PWA 女端经营大盘日报'
partitioned by (pt string comment '业务日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 单分区；以 dim_user_info_df 为左表关联活动、通话、收入用户级明细，
-- group by ... with cube 生成两个维度的交叉及 ALL 汇总行。

insert overwrite table ads_pwa_overview_di partition (pt = '${bizdate}')
select
    coalesce(face_score_type, 'ALL') as face_score_type,
    coalesce(register_type, 'ALL') as register_type,
    sum(active_flag) as active_users,
    sum(golive_flag) as golive_users,
    count(case when message_amount > 0 then 1 end) as message_income_users,
    count(case when video_amount > 0 then 1 end) as video_income_users,
    cast(sum(total_amount) as decimal(19, 4)) as real_income,
    cast(sum(video_amount) as decimal(19, 4)) as video_income,
    cast(sum(message_amount) as decimal(19, 4)) as message_income,
    cast(sum(valid_call_seconds) / 3600.0 as decimal(19, 4)) as valid_call_hours,
    cast(sum(live_seconds) / 3600.0 as decimal(19, 4)) as live_hours,
    cast(sum(valid_call_seconds) / nullif(sum(live_seconds), 0) as decimal(19, 4)) as live_call_hours_ratio,
    sum(order_count) as video_order_count,
    cast(sum(valid_call_count) / nullif(sum(order_count), 0) as decimal(19, 4)) as call_valid_rate,
    cast(sum(paid_call_count) / nullif(sum(order_count), 0) as decimal(19, 4)) as paid_call_share_of_orders,
    count(case when online_seconds >= 900 then 1 end) as active_users_ge15min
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
        coalesce(t3.order_count, 0) as order_count,
        coalesce(t3.valid_call_count, 0) as valid_call_count,
        coalesce(t3.paid_call_count, 0) as paid_call_count,
        coalesce(t3.valid_call_seconds, 0) as valid_call_seconds,
        coalesce(t4.total_amount, 0) as total_amount,
        coalesce(t4.video_amount, 0) as video_amount,
        coalesce(t4.message_amount, 0) as message_amount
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
        -- 活动、在线与 Live：用户级，一行一个用户日，包含在线时长为 0 的记录；多行按用户合计。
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
        -- 通话：PAID 视频通话订单聚合到用户级；有效通话为时长 ≥5 且 <10000 秒，付费通话为女方实际收入大于 0。
        select
            female_user_id as user_id,
            count(*) as order_count,
            count(case when call_duration >= 5 and call_duration < 10000 then 1 end) as valid_call_count,
            count(case when amount > 0 then 1 end) as paid_call_count,
            sum(case when call_duration < 10000 then call_duration end) as valid_call_seconds
        from sitindw.dwd_social_call_di
        where pt = '${bizdate}'
          and `status` = 'PAID'
          and order_type = 'VIDEO_CALL'
          and call_duration > 0
        group by female_user_id
    ) t3 on t1.user_id = t3.user_id
    left join (
        -- 收入：正向流水先按（用户、change_type）汇总到美分，noise 类型剔除后细分 video / message / other 汇总到用户级。
        select
            user_id,
            sum(case when income_type <> 'noise' then amount end) as total_amount,
            sum(case when income_type = 'video' then amount end) as video_amount,
            sum(case when income_type = 'message' then amount end) as message_amount
        from (
            select
                to_user_id as user_id,
                case
                    when change_type in (
                        'PWA_USER_BALANCE_CHANGE_TYPE_ONBOARDING_TASK',
                        'PWA_USER_BALANCE_CHANGE_TYPE_DAILY_TASK',
                        'PWA_USER_BALANCE_CHANGE_TYPE_WAITING_REWARD',
                        'PWA_USER_BALANCE_CHANGE_TYPE_MOCK_VIDEO',
                        'PWA_USER_BALANCE_CHANGE_TYPE_BFF_REWARD',
                        'PWA_USER_BALANCE_CHANGE_TYPE_SPIN_COST',
                        'PWA_USER_BALANCE_CHANGE_TYPE_SPIN_WIN',
                        'PWA_USER_BALANCE_CHANGE_TYPE_SPIN_NOT_ENOUGH_REWARD',
                        'PWA_USER_BALANCE_CHANGE_TYPE_SEND_GIFT',
                        'PWA_USER_BALANCE_CHANGE_TYPE_USER_VIDEO_TEST_LOSS'
                    ) then 'noise'
                    when change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_VIDEO_CALL' then 'video'
                    when change_type in (
                        'PWA_USER_BALANCE_CHANGE_TYPE_MESSAGE_TEXT',
                        'PWA_USER_BALANCE_CHANGE_TYPE_PWA4',
                        'PWA_USER_BALANCE_CHANGE_TYPE_INS_MESSAGE_TEXT'
                    ) then 'message'
                    else 'other'
                end as income_type,
                round(sum(balance_change), 2) as amount
            from sitindw.dwd_trade_pwa_balance_change_di
            where pt = '${bizdate}' and balance_change > 0
            group by to_user_id, change_type
        ) t
        group by user_id
    ) t4 on t1.user_id = t4.user_id
) t
group by face_score_type, register_type with cube
;
