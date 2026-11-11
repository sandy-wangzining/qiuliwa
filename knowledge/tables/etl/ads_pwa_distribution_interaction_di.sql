-- ads_pwa_distribution_interaction_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PWA 女端分发与互动日报，单日覆盖 ${bizdate} 分区。
--    用户信息取 dim_user_info_df 快照（pt = ${bizdate}），筛选后作为左表统一用户范围；
--    划卡来自 dwd_social_swipe_di（源 PG strategy_feature.male_swipe_record）；
--    消息分发来自 dwd_trade_pwa_balance_change_di（源 dora.pwa_user_balance_change_history，PWA4
--    正向流水按条记女方消息收益，与消息分发流水 pwa_balance_msg_flow 的 FINISH 消息逐条对应）；
--    收消息人数来自 dwd_trade_pwa_message_revenue_di（源 dora.ai_persona_message_revenue，msg 为男方侧消息原文）；
--    通话来自 dwd_social_call_di（源 dora.user_call_order）；
--    在线上线用户来自 dws_user_pwa_behavior_di（源 db_monitor.pwa_daily_data，receive_video_count > 0）。
-- 2. 用户范围（与 ads_pwa_overview_di 等其他 PWA ADS 一致）：app_name in ('haven_pwa', 'savvy', 'savvy_android', 'earningai_android')、
--    gender = 'female'、deleted_at is null；划卡与消息分发原稿未加 PWA 筛选，本表按统一用户范围口径处理。
-- 3. 维度（与其他 PWA ADS 一致）：face_score_type 小美（face_score >= 70）/ 非小美（含空、0）；
--    register_type 按注册日期与业务日差值：<= 0 当日新增、1 至 7 新增1-7天、大于 7 新增7天以上；
--    group by ... with cube 生成两个维度各自及共同的 ALL 汇总行。
-- 4. 指标口径：被分发人数 = 划卡目标 ∪ 消息分发女端 ∪ 在线上线用户按 user_id 去重，不能把三个渠道人数相加；
--    其中「视频」渠道即在线日表接单用户（receive_video_count > 0），与下方视频分发人数（PAID 视频通话）口径不同；
--    划卡分发人数 = 当日有划卡记录的去重 target 人数；划卡曝光次数 = 划卡记录条数；
--    右滑次数 = is_like = true 的记录条数；人均被划卡男用户数 = 先按 target 去重男用户再求组内均值；
--    视频分发人数 = PAID 视频通话（时长大于 0，含 ≥10000 秒的订单）去重女端，与在线日表接单标记口径不同；
--    收消息人数 = 当日收到 ≥1 条男方消息（msg 非空且 trim 后非空）的女端去重人数。
-- 5. 分位数样本：被划卡男用户数 = target 级去重男用户数；通话男用户数 = 女端级时长 < 10000 秒订单去重男用户数；
--    右滑率 = target 级 likes / exposures；消息男用户数 = 女端级去重 PWA4 付款男用户数；
--    连续线性插值（percentile_cont）、男用户数（含人均）round 4、比例 round 6；无样本输出 NULL，分位数不能相加或平均；
--    percentile_cont 第三个参数 true 表示忽略 NULL 样本（样本全空时输出 NULL）。
-- 6. dwd_social_call_di 按男方 userinfo 内连接落表，极少数无法关联男方档案的订单不参与通话人数与分位数计算。

create table if not exists ads_pwa_distribution_interaction_di
(
    face_score_type           string         comment '颜值类型：小美、非小美、ALL 全部',
    register_type             string         comment '注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部',
    distributed_users         bigint         comment '被分发人数（划卡/视频/消息）：划卡目标、发消息女端、在线上线用户三集合并集按 user_id 去重，三个渠道人数不能相加；「视频」渠道为在线日表接单用户（receive_video_count > 0），与视频分发人数（PAID 视频通话）口径不同',
    swipe_distributed_users   bigint         comment '划卡分发人数：当日有划卡记录（target_type = female_user）的去重目标用户数',
    message_distributed_users bigint         comment '消息分发人数：当日 PWA4 正向流水去重收款女端数（与消息分发流水 FINISH 消息逐条对应）',
    video_distributed_users   bigint         comment '视频分发人数（有接单人数）：PAID 视频通话（时长大于 0）去重女端数，与在线日表接单标记口径不同',
    message_received_users    bigint         comment '收消息人数（女用户）：当日收到 ≥1 条男方消息的 PWA 女端去重人数，判定为 msg 非空且 trim 后非空（源侧 msg_index ≥ 1 的 msg 即男端原文，两条件实测人数一致），不限定 source',
    swipe_male_users_per_user decimal(19,4)  comment '人均被划卡男用户数（人）：目标用户级去重男用户数的组内均值',
    swipe_exposure_count      bigint         comment '划卡曝光次数（PV）：划卡记录条数',
    swipe_right_swipe_count   bigint         comment '右滑次数（PV）：is_like = true 的记录条数',
    swipe_male_users_p10      decimal(19,4)  comment '被划卡分发男用户分位数·P10，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p20      decimal(19,4)  comment '被划卡分发男用户分位数·P20，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p30      decimal(19,4)  comment '被划卡分发男用户分位数·P30，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p40      decimal(19,4)  comment '被划卡分发男用户分位数·P40，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p50      decimal(19,4)  comment '被划卡分发男用户分位数·P50，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p60      decimal(19,4)  comment '被划卡分发男用户分位数·P60，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p70      decimal(19,4)  comment '被划卡分发男用户分位数·P70，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p80      decimal(19,4)  comment '被划卡分发男用户分位数·P80，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p90      decimal(19,4)  comment '被划卡分发男用户分位数·P90，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p95      decimal(19,4)  comment '被划卡分发男用户分位数·P95，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    swipe_male_users_p100     decimal(19,4)  comment '被划卡分发男用户分位数·P100，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p10       decimal(19,4)  comment '通话男用户分位数·P10，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p20       decimal(19,4)  comment '通话男用户分位数·P20，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p30       decimal(19,4)  comment '通话男用户分位数·P30，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p40       decimal(19,4)  comment '通话男用户分位数·P40，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p50       decimal(19,4)  comment '通话男用户分位数·P50，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p60       decimal(19,4)  comment '通话男用户分位数·P60，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p70       decimal(19,4)  comment '通话男用户分位数·P70，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p80       decimal(19,4)  comment '通话男用户分位数·P80，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p90       decimal(19,4)  comment '通话男用户分位数·P90，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p95       decimal(19,4)  comment '通话男用户分位数·P95，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_male_users_p100      decimal(19,4)  comment '通话男用户分位数·P100，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p10      decimal(19,6)  comment '右滑率分位数·P10，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p20      decimal(19,6)  comment '右滑率分位数·P20，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p30      decimal(19,6)  comment '右滑率分位数·P30，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p40      decimal(19,6)  comment '右滑率分位数·P40，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p50      decimal(19,6)  comment '右滑率分位数·P50，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p60      decimal(19,6)  comment '右滑率分位数·P60，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p70      decimal(19,6)  comment '右滑率分位数·P70，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p80      decimal(19,6)  comment '右滑率分位数·P80，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p90      decimal(19,6)  comment '右滑率分位数·P90，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p95      decimal(19,6)  comment '右滑率分位数·P95，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    right_swipe_rate_p100     decimal(19,6)  comment '右滑率分位数·P100，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均',
    message_male_users_p10    decimal(19,4)  comment '消息分发男用户分位数·P10，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p20    decimal(19,4)  comment '消息分发男用户分位数·P20，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p30    decimal(19,4)  comment '消息分发男用户分位数·P30，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p40    decimal(19,4)  comment '消息分发男用户分位数·P40，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p50    decimal(19,4)  comment '消息分发男用户分位数·P50，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p60    decimal(19,4)  comment '消息分发男用户分位数·P60，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p70    decimal(19,4)  comment '消息分发男用户分位数·P70，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p80    decimal(19,4)  comment '消息分发男用户分位数·P80，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p90    decimal(19,4)  comment '消息分发男用户分位数·P90，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p95    decimal(19,4)  comment '消息分发男用户分位数·P95，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    message_male_users_p100   decimal(19,4)  comment '消息分发男用户分位数·P100，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均'
)
comment 'PWA 女端分发与互动日报'
partitioned by (pt string comment '业务日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 单分区；以 dim_user_info_df 筛选后的用户为左表，左关联划卡、消息、
-- 通话、收消息、在线上线用户级明细，group by ... with cube 生成两个维度的交叉及 ALL 汇总行。

insert overwrite table ads_pwa_distribution_interaction_di partition (pt = '${bizdate}')
select
    coalesce(face_score_type, 'ALL') as face_score_type,
    coalesce(register_type, 'ALL') as register_type,
    count(case when distributed_flag = 1 then 1 end) as distributed_users,
    count(case when swipe_flag = 1 then 1 end) as swipe_distributed_users,
    count(case when message_flag = 1 then 1 end) as message_distributed_users,
    count(case when video_flag = 1 then 1 end) as video_distributed_users,
    count(case when message_received_flag = 1 then 1 end) as message_received_users,
    cast(round(avg(swipe_males), 4) as decimal(19, 4)) as swipe_male_users_per_user,
    coalesce(sum(swipe_exposures), 0) as swipe_exposure_count,
    coalesce(sum(swipe_likes), 0) as swipe_right_swipe_count,
    cast(round(percentile_cont(cast(swipe_males as double), 0.1, true), 4) as decimal(19, 4)) as swipe_male_users_p10,
    cast(round(percentile_cont(cast(swipe_males as double), 0.2, true), 4) as decimal(19, 4)) as swipe_male_users_p20,
    cast(round(percentile_cont(cast(swipe_males as double), 0.3, true), 4) as decimal(19, 4)) as swipe_male_users_p30,
    cast(round(percentile_cont(cast(swipe_males as double), 0.4, true), 4) as decimal(19, 4)) as swipe_male_users_p40,
    cast(round(percentile_cont(cast(swipe_males as double), 0.5, true), 4) as decimal(19, 4)) as swipe_male_users_p50,
    cast(round(percentile_cont(cast(swipe_males as double), 0.6, true), 4) as decimal(19, 4)) as swipe_male_users_p60,
    cast(round(percentile_cont(cast(swipe_males as double), 0.7, true), 4) as decimal(19, 4)) as swipe_male_users_p70,
    cast(round(percentile_cont(cast(swipe_males as double), 0.8, true), 4) as decimal(19, 4)) as swipe_male_users_p80,
    cast(round(percentile_cont(cast(swipe_males as double), 0.9, true), 4) as decimal(19, 4)) as swipe_male_users_p90,
    cast(round(percentile_cont(cast(swipe_males as double), 0.95, true), 4) as decimal(19, 4)) as swipe_male_users_p95,
    cast(round(percentile_cont(cast(swipe_males as double), 1.0, true), 4) as decimal(19, 4)) as swipe_male_users_p100,
    cast(round(percentile_cont(cast(call_males as double), 0.1, true), 4) as decimal(19, 4)) as call_male_users_p10,
    cast(round(percentile_cont(cast(call_males as double), 0.2, true), 4) as decimal(19, 4)) as call_male_users_p20,
    cast(round(percentile_cont(cast(call_males as double), 0.3, true), 4) as decimal(19, 4)) as call_male_users_p30,
    cast(round(percentile_cont(cast(call_males as double), 0.4, true), 4) as decimal(19, 4)) as call_male_users_p40,
    cast(round(percentile_cont(cast(call_males as double), 0.5, true), 4) as decimal(19, 4)) as call_male_users_p50,
    cast(round(percentile_cont(cast(call_males as double), 0.6, true), 4) as decimal(19, 4)) as call_male_users_p60,
    cast(round(percentile_cont(cast(call_males as double), 0.7, true), 4) as decimal(19, 4)) as call_male_users_p70,
    cast(round(percentile_cont(cast(call_males as double), 0.8, true), 4) as decimal(19, 4)) as call_male_users_p80,
    cast(round(percentile_cont(cast(call_males as double), 0.9, true), 4) as decimal(19, 4)) as call_male_users_p90,
    cast(round(percentile_cont(cast(call_males as double), 0.95, true), 4) as decimal(19, 4)) as call_male_users_p95,
    cast(round(percentile_cont(cast(call_males as double), 1.0, true), 4) as decimal(19, 4)) as call_male_users_p100,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.1, true), 6) as decimal(19, 6)) as right_swipe_rate_p10,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.2, true), 6) as decimal(19, 6)) as right_swipe_rate_p20,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.3, true), 6) as decimal(19, 6)) as right_swipe_rate_p30,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.4, true), 6) as decimal(19, 6)) as right_swipe_rate_p40,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.5, true), 6) as decimal(19, 6)) as right_swipe_rate_p50,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.6, true), 6) as decimal(19, 6)) as right_swipe_rate_p60,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.7, true), 6) as decimal(19, 6)) as right_swipe_rate_p70,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.8, true), 6) as decimal(19, 6)) as right_swipe_rate_p80,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.9, true), 6) as decimal(19, 6)) as right_swipe_rate_p90,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 0.95, true), 6) as decimal(19, 6)) as right_swipe_rate_p95,
    cast(round(percentile_cont(cast(cast(swipe_likes as double) / swipe_exposures as double), 1.0, true), 6) as decimal(19, 6)) as right_swipe_rate_p100,
    cast(round(percentile_cont(cast(message_males as double), 0.1, true), 4) as decimal(19, 4)) as message_male_users_p10,
    cast(round(percentile_cont(cast(message_males as double), 0.2, true), 4) as decimal(19, 4)) as message_male_users_p20,
    cast(round(percentile_cont(cast(message_males as double), 0.3, true), 4) as decimal(19, 4)) as message_male_users_p30,
    cast(round(percentile_cont(cast(message_males as double), 0.4, true), 4) as decimal(19, 4)) as message_male_users_p40,
    cast(round(percentile_cont(cast(message_males as double), 0.5, true), 4) as decimal(19, 4)) as message_male_users_p50,
    cast(round(percentile_cont(cast(message_males as double), 0.6, true), 4) as decimal(19, 4)) as message_male_users_p60,
    cast(round(percentile_cont(cast(message_males as double), 0.7, true), 4) as decimal(19, 4)) as message_male_users_p70,
    cast(round(percentile_cont(cast(message_males as double), 0.8, true), 4) as decimal(19, 4)) as message_male_users_p80,
    cast(round(percentile_cont(cast(message_males as double), 0.9, true), 4) as decimal(19, 4)) as message_male_users_p90,
    cast(round(percentile_cont(cast(message_males as double), 0.95, true), 4) as decimal(19, 4)) as message_male_users_p95,
    cast(round(percentile_cont(cast(message_males as double), 1.0, true), 4) as decimal(19, 4)) as message_male_users_p100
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
        case when t2.target_id is not null or t3.to_user_id is not null or t6.user_id is not null then 1 else 0 end as distributed_flag,
        case when t2.target_id is not null then 1 else 0 end as swipe_flag,
        t2.swipe_exposures,
        t2.swipe_likes,
        t2.swipe_males,
        case when t3.to_user_id is not null then 1 else 0 end as message_flag,
        t3.message_males,
        case when t4.female_user_id is not null then 1 else 0 end as video_flag,
        t4.call_males,
        case when t5.female_user_id is not null then 1 else 0 end as message_received_flag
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
        -- 划卡：target 级曝光、右滑与去重男用户数
        select
            target_id,
            count(*) as swipe_exposures,
            sum(case when is_like = true then 1 else 0 end) as swipe_likes,
            count(distinct male_user_id) as swipe_males
        from sitindw.dwd_social_swipe_di
        where pt = '${bizdate}'
          and target_type = 'female_user'
        group by target_id
    ) t2 on t1.user_id = t2.target_id
    left join (
        -- 消息分发：女端级去重 PWA4 付款男用户数
        select
            to_user_id,
            count(distinct from_user_id) as message_males
        from sitindw.dwd_trade_pwa_balance_change_di
        where pt = '${bizdate}'
          and change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_PWA4'
          and balance_change > 0
        group by to_user_id
    ) t3 on t1.user_id = t3.to_user_id
    left join (
        -- 通话：女端级时长 < 10000 秒订单的去重男用户数
        select
            female_user_id,
            count(distinct case when call_duration < 10000 then male_user_id end) as call_males
        from sitindw.dwd_social_call_di
        where pt = '${bizdate}'
          and `status` = 'PAID'
          and order_type = 'VIDEO_CALL'
          and call_duration > 0
        group by female_user_id
    ) t4 on t1.user_id = t4.female_user_id
    left join (
        -- 收消息：msg 非空且 trim 后非空（男方侧消息）女端去重
        select
            female_user_id
        from sitindw.dwd_trade_pwa_message_revenue_di
        where pt = '${bizdate}'
          and msg is not null
          and length(trim(msg)) > 0
        group by female_user_id
    ) t5 on t1.user_id = t5.female_user_id
    left join (
        -- 被分发并集的在线上线集合：receive_video_count > 0 用户
        select
            user_id
        from sitindw.dws_user_pwa_behavior_di
        where pt = '${bizdate}'
          and receive_video_count > 0
        group by user_id
    ) t6 on t1.user_id = t6.user_id
) t
group by face_score_type, register_type with cube
;
