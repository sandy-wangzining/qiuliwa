-- ads_pwa_income_withdraw_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PWA 女端收入与提现日报，单日覆盖 ${bizdate} 分区。
--    用户信息取 dim_user_info_df 快照（pt = ${bizdate}）；活跃来自 dws_user_pwa_behavior_di（源 db_monitor.pwa_daily_data）；
--    收入来自 dwd_trade_pwa_balance_change_di（源 dora.pwa_user_balance_change_history）；
--    提现来自 dwd_trade_withdraw_di（源 dora.user_withdraw_task）；该 DWD 按创建日近 15 天滚动重写，
--    提现通过用户数按 update_time（最后状态变化时间，DB 触发器刷新）归日、遍历全部历史分区（pt <= bizdate，
--    含当天创建当天通过的单）；创建超 15 天才流转的尾单依赖 DWD 全量刷新后补齐（分区冻结边界）。
--    时间均为美东业务日（MC 会话时区 America/New_York 渲染，夏令时自适应）。
-- 2. 用户范围（与 ads_pwa_overview_di 一致）：app_name in ('haven_pwa', 'savvy', 'savvy_android', 'earningai_android')、
--    gender = 'female'、deleted_at is null；app_name 由 dim_pub_app_df 映射。
-- 3. 维度（与 ads_pwa_overview_di 一致）：face_score_type 小美（face_score >= 70）/ 非小美（含 unknown、0）；
--    register_type 按注册日期与业务日差值：<= 0 当日新增、1 至 7 新增1-7天、大于 7 新增7天以上；
--    group by ... with cube 生成两个维度各自及共同的 ALL 汇总行。
-- 4. 收入口径：按（女用户、change_type）先把正向流水（balance_change > 0）汇总到美分（round 2），再按用户汇总
--    total / message / video；noise 类型整体剔除：ONBOARDING_TASK、DAILY_TASK、WAITING_REWARD、MOCK_VIDEO、
--    BFF_REWARD、SPIN_COST、SPIN_WIN、SPIN_NOT_ENOUGH_REWARD、SEND_GIFT、USER_VIDEO_TEST_LOSS；
--    video = VIDEO_CALL，message = MESSAGE_TEXT + PWA4 + INS_MESSAGE_TEXT，其余创收收入归 other；
--    收入金额与有收入人数只统计用户级 total > 0，消息、视频收入只统计各自 > 0 的用户。
-- 5. 分位数：组内（同日）样本为用户级 total / message / video 大于 0 的值，连续线性插值（percentile_cont）、
--    round 2；无样本输出 NULL，分位数不能相加或求平均；
--    percentile_cont 第三个参数 true 表示忽略 NULL 样本（样本全空时输出 NULL）。
-- 6. 提现口径：申请类（申请用户数、单数、金额、单均金额、金额分布）按创建日（pt）归集、全部状态、含 0 金额，
--    其中单均金额与金额分布只统计正金额提现单；通过用户数按 update_time（最后状态变化时间）归日、
--    status in ('FINISHED', 'APPROVED')、去重用户数（APPROVED 不等同实际到账，随取数时状态变化）；
--    中间态按取数时 status 分布（APPROVED / SENDING / PENDING，UNKNOWN 不单列、仍计入提现金额）。
-- 7. 比率均按同日同组分子、分母计算，分母为 0 时输出 NULL；金额统一 decimal(19,4)。

create table if not exists ads_pwa_income_withdraw_di
(
    face_score_type                      string         comment '颜值类型：小美、非小美、ALL 全部',
    register_type                        string         comment '注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部',
    real_income                          decimal(19,4)  comment '收入金额，美元：女用户按 change_type 先把正向流水汇总到美分，再对组内用户级 total 收入（大于 0）求和',
    income_users                         bigint         comment '有收入人数：当日同组 total 收入大于 0 的女用户数',
    income_rate                          decimal(19,6)  comment '有收入率：有收入人数除以活跃人数，分母为 0 时为 NULL',
    income_per_active_user               decimal(19,4)  comment '人均收入-活跃，美元：收入金额除以活跃人数，分母为 0 时为 NULL',
    income_per_income_user               decimal(19,4)  comment '人均收入-有收入，美元：收入金额除以有收入人数，分母为 0 时为 NULL',
    message_income_per_active_user       decimal(19,4)  comment '人均消息收入，美元：消息收入除以活跃人数，分母为 0 时为 NULL',
    video_income_per_active_user         decimal(19,4)  comment '人均视频收入，美元：视频收入除以活跃人数，分母为 0 时为 NULL',
    withdraw_apply_users                 bigint         comment '提现申请用户数：当日创建提现任务的去重用户数（全部状态，含 0 金额）',
    withdraw_apply_count                 bigint         comment '提现单数：按 create_at 归日的提现任务单数（全部状态，含 0 金额）',
    withdraw_passed_users                bigint         comment '提现通过用户数：status 为 FINISHED 或 APPROVED、按 update_time（最后状态变化时间）归日的去重用户数（APPROVED 不等同实际到账）',
    withdraw_apply_amount                decimal(19,4)  comment '提现金额，美元：当日创建提现任务的 amount 合计（全部状态，含 UNKNOWN）',
    withdraw_apply_amount_per_apply_user decimal(19,4)  comment '人均提现金额，美元：提现金额除以提现申请用户数，分母为 0 时为 NULL',
    withdraw_order_amount_avg            decimal(19,4)  comment '提现单单均金额，美元：仅正金额提现单的金额平均值，按单而非用户',
    income_p10_usd                       decimal(19,4)  comment '总收入分位数·P10，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p20_usd                       decimal(19,4)  comment '总收入分位数·P20，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p30_usd                       decimal(19,4)  comment '总收入分位数·P30，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p40_usd                       decimal(19,4)  comment '总收入分位数·P40，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p50_usd                       decimal(19,4)  comment '总收入分位数·P50，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p60_usd                       decimal(19,4)  comment '总收入分位数·P60，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p70_usd                       decimal(19,4)  comment '总收入分位数·P70，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p80_usd                       decimal(19,4)  comment '总收入分位数·P80，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p90_usd                       decimal(19,4)  comment '总收入分位数·P90，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p95_usd                       decimal(19,4)  comment '总收入分位数·P95，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    income_p100_usd                      decimal(19,4)  comment '总收入分位数·P100，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p10_usd               decimal(19,4)  comment '消息收入分位数·P10，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p20_usd               decimal(19,4)  comment '消息收入分位数·P20，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p30_usd               decimal(19,4)  comment '消息收入分位数·P30，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p40_usd               decimal(19,4)  comment '消息收入分位数·P40，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p50_usd               decimal(19,4)  comment '消息收入分位数·P50，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p60_usd               decimal(19,4)  comment '消息收入分位数·P60，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p70_usd               decimal(19,4)  comment '消息收入分位数·P70，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p80_usd               decimal(19,4)  comment '消息收入分位数·P80，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p90_usd               decimal(19,4)  comment '消息收入分位数·P90，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p95_usd               decimal(19,4)  comment '消息收入分位数·P95，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    message_income_p100_usd              decimal(19,4)  comment '消息收入分位数·P100，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p10_usd                 decimal(19,4)  comment '视频收入分位数·P10，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p20_usd                 decimal(19,4)  comment '视频收入分位数·P20，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p30_usd                 decimal(19,4)  comment '视频收入分位数·P30，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p40_usd                 decimal(19,4)  comment '视频收入分位数·P40，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p50_usd                 decimal(19,4)  comment '视频收入分位数·P50，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p60_usd                 decimal(19,4)  comment '视频收入分位数·P60，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p70_usd                 decimal(19,4)  comment '视频收入分位数·P70，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p80_usd                 decimal(19,4)  comment '视频收入分位数·P80，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p90_usd                 decimal(19,4)  comment '视频收入分位数·P90，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p95_usd                 decimal(19,4)  comment '视频收入分位数·P95，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    video_income_p100_usd                decimal(19,4)  comment '视频收入分位数·P100，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均',
    withdraw_orders_0_5                  bigint         comment '提现单金额分布（单）·0.5：全部状态、正金额单中单笔金额精确等于 0.5 美元的单数',
    withdraw_orders_2_6                  bigint         comment '提现单金额分布（单）·2.6：全部状态、正金额单中单笔金额精确等于 2.6 美元的单数',
    withdraw_orders_4_1                  bigint         comment '提现单金额分布（单）·4.1：全部状态、正金额单中单笔金额精确等于 4.1 美元的单数',
    withdraw_orders_5                    bigint         comment '提现单金额分布（单）·5：全部状态、正金额单中单笔金额精确等于 5 美元的单数',
    withdraw_orders_10                   bigint         comment '提现单金额分布（单）·10：全部状态、正金额单中单笔金额精确等于 10 美元的单数',
    withdraw_orders_12                   bigint         comment '提现单金额分布（单）·12：全部状态、正金额单中单笔金额精确等于 12 美元的单数',
    withdraw_orders_15                   bigint         comment '提现单金额分布（单）·15：全部状态、正金额单中单笔金额精确等于 15 美元的单数',
    withdraw_orders_20                   bigint         comment '提现单金额分布（单）·20：全部状态、正金额单中单笔金额精确等于 20 美元的单数',
    withdraw_orders_25                   bigint         comment '提现单金额分布（单）·25：全部状态、正金额单中单笔金额精确等于 25 美元的单数',
    withdraw_orders_50                   bigint         comment '提现单金额分布（单）·50：全部状态、正金额单中单笔金额精确等于 50 美元的单数',
    withdraw_orders_100                  bigint         comment '提现单金额分布（单）·100：全部状态、正金额单中单笔金额精确等于 100 美元的单数',
    withdraw_orders_other                bigint         comment '提现单金额分布（单）·其他非标：正金额单中不等于 11 个标准金额的其他非标单数',
    withdraw_orders_le_0_5               bigint         comment '提现单金额区间分布（单）·≤0.5：单笔金额落入 (0, 0.5] 美元的正金额提现单数',
    withdraw_orders_0_5_2_6              bigint         comment '提现单金额区间分布（单）·(0.5,2.6]：单笔金额落入 (0.5, 2.6] 美元的正金额提现单数',
    withdraw_orders_2_6_5                bigint         comment '提现单金额区间分布（单）·(2.6,5]：单笔金额落入 (2.6, 5] 美元的正金额提现单数',
    withdraw_orders_5_15                 bigint         comment '提现单金额区间分布（单）·(5,15]：单笔金额落入 (5, 15] 美元的正金额提现单数',
    withdraw_orders_15_25                bigint         comment '提现单金额区间分布（单）·(15,25]：单笔金额落入 (15, 25] 美元的正金额提现单数',
    withdraw_orders_25_50                bigint         comment '提现单金额区间分布（单）·(25,50]：单笔金额落入 (25, 50] 美元的正金额提现单数',
    withdraw_orders_gt_50                bigint         comment '提现单金额区间分布（单）·(50+]：单笔金额落入 (50, +∞) 美元的正金额提现单数',
    withdraw_amount_le_0_5_usd           decimal(19,4)  comment '提现单金额区间分布（USD）·≤0.5：单笔金额落入 (0, 0.5] 美元的提现单金额合计',
    withdraw_amount_0_5_2_6_usd          decimal(19,4)  comment '提现单金额区间分布（USD）·(0.5,2.6]：单笔金额落入 (0.5, 2.6] 美元的提现单金额合计',
    withdraw_amount_2_6_5_usd            decimal(19,4)  comment '提现单金额区间分布（USD）·(2.6,5]：单笔金额落入 (2.6, 5] 美元的提现单金额合计',
    withdraw_amount_5_15_usd             decimal(19,4)  comment '提现单金额区间分布（USD）·(5,15]：单笔金额落入 (5, 15] 美元的提现单金额合计',
    withdraw_amount_15_25_usd            decimal(19,4)  comment '提现单金额区间分布（USD）·(15,25]：单笔金额落入 (15, 25] 美元的提现单金额合计',
    withdraw_amount_25_50_usd            decimal(19,4)  comment '提现单金额区间分布（USD）·(25,50]：单笔金额落入 (25, 50] 美元的提现单金额合计',
    withdraw_amount_gt_50_usd            decimal(19,4)  comment '提现单金额区间分布（USD）·(50+]：单笔金额落入 (50, +∞) 美元的提现单金额合计',
    withdraw_mid_orders_approved         bigint         comment '提现单中间态分布（单）·APPROVED：按 create_at 归日、取数时状态为 APPROVED 的单数（非历史当天末状态）',
    withdraw_mid_orders_sending          bigint         comment '提现单中间态分布（单）·SENDING：按 create_at 归日、取数时状态为 SENDING 的单数（非历史当天末状态）',
    withdraw_mid_orders_pending          bigint         comment '提现单中间态分布（单）·PENDING：按 create_at 归日、取数时状态为 PENDING 的单数（非历史当天末状态）',
    withdraw_mid_amount_approved_usd     decimal(19,4)  comment '提现单中间态分布（USD）·APPROVED：状态为 APPROVED 的提现任务金额合计，UNKNOWN 不单列但仍计入提现金额（withdraw_apply_amount）',
    withdraw_mid_amount_sending_usd      decimal(19,4)  comment '提现单中间态分布（USD）·SENDING：状态为 SENDING 的提现任务金额合计，UNKNOWN 不单列但仍计入提现金额（withdraw_apply_amount）',
    withdraw_mid_amount_pending_usd      decimal(19,4)  comment '提现单中间态分布（USD）·PENDING：状态为 PENDING 的提现任务金额合计，UNKNOWN 不单列但仍计入提现金额（withdraw_apply_amount）'
)
comment 'PWA 女端收入与提现日报'
partitioned by (pt string comment '业务日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 单分区；以 dim_user_info_df 为左表，关联活跃、收入、提现用户级明细，
-- group by ... with cube 生成两个维度的交叉及 ALL 汇总行。

insert overwrite table ads_pwa_income_withdraw_di partition (pt = '${bizdate}')
select
    coalesce(face_score_type, 'ALL') as face_score_type,
    coalesce(register_type, 'ALL') as register_type,
    cast(coalesce(sum(case when income_total > 0 then income_total end), 0) as decimal(19, 4)) as real_income,
    count(case when income_total > 0 then 1 end) as income_users,
    cast(round(cast(count(case when income_total > 0 then 1 end) as double) / nullif(sum(active_flag), 0), 6) as decimal(19, 6)) as income_rate,
    cast(round(coalesce(sum(case when income_total > 0 then income_total end), 0) / nullif(sum(active_flag), 0), 2) as decimal(19, 4)) as income_per_active_user,
    cast(round(coalesce(sum(case when income_total > 0 then income_total end), 0) / nullif(count(case when income_total > 0 then 1 end), 0), 2) as decimal(19, 4)) as income_per_income_user,
    cast(round(coalesce(sum(case when message_amount > 0 then message_amount end), 0) / nullif(sum(active_flag), 0), 2) as decimal(19, 4)) as message_income_per_active_user,
    cast(round(coalesce(sum(case when video_amount > 0 then video_amount end), 0) / nullif(sum(active_flag), 0), 2) as decimal(19, 4)) as video_income_per_active_user,
    count(case when withdraw_apply_count > 0 then 1 end) as withdraw_apply_users,
    coalesce(sum(withdraw_apply_count), 0) as withdraw_apply_count,
    sum(withdraw_passed_flag) as withdraw_passed_users,
    cast(coalesce(sum(withdraw_apply_amount), 0) as decimal(19, 4)) as withdraw_apply_amount,
    cast(round(coalesce(sum(withdraw_apply_amount), 0) / nullif(count(case when withdraw_apply_count > 0 then 1 end), 0), 2) as decimal(19, 4)) as withdraw_apply_amount_per_apply_user,
    cast(round(coalesce(sum(withdraw_order_positive_amount), 0) / nullif(sum(withdraw_order_positive_count), 0), 2) as decimal(19, 4)) as withdraw_order_amount_avg,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.1, true), 2) as decimal(19, 4)) as income_p10_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.2, true), 2) as decimal(19, 4)) as income_p20_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.3, true), 2) as decimal(19, 4)) as income_p30_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.4, true), 2) as decimal(19, 4)) as income_p40_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.5, true), 2) as decimal(19, 4)) as income_p50_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.6, true), 2) as decimal(19, 4)) as income_p60_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.7, true), 2) as decimal(19, 4)) as income_p70_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.8, true), 2) as decimal(19, 4)) as income_p80_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.9, true), 2) as decimal(19, 4)) as income_p90_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 0.95, true), 2) as decimal(19, 4)) as income_p95_usd,
    cast(round(percentile_cont(cast(case when income_total > 0 then income_total end as double), 1.0, true), 2) as decimal(19, 4)) as income_p100_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.1, true), 2) as decimal(19, 4)) as message_income_p10_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.2, true), 2) as decimal(19, 4)) as message_income_p20_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.3, true), 2) as decimal(19, 4)) as message_income_p30_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.4, true), 2) as decimal(19, 4)) as message_income_p40_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.5, true), 2) as decimal(19, 4)) as message_income_p50_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.6, true), 2) as decimal(19, 4)) as message_income_p60_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.7, true), 2) as decimal(19, 4)) as message_income_p70_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.8, true), 2) as decimal(19, 4)) as message_income_p80_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.9, true), 2) as decimal(19, 4)) as message_income_p90_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 0.95, true), 2) as decimal(19, 4)) as message_income_p95_usd,
    cast(round(percentile_cont(cast(case when message_amount > 0 then message_amount end as double), 1.0, true), 2) as decimal(19, 4)) as message_income_p100_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.1, true), 2) as decimal(19, 4)) as video_income_p10_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.2, true), 2) as decimal(19, 4)) as video_income_p20_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.3, true), 2) as decimal(19, 4)) as video_income_p30_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.4, true), 2) as decimal(19, 4)) as video_income_p40_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.5, true), 2) as decimal(19, 4)) as video_income_p50_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.6, true), 2) as decimal(19, 4)) as video_income_p60_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.7, true), 2) as decimal(19, 4)) as video_income_p70_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.8, true), 2) as decimal(19, 4)) as video_income_p80_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.9, true), 2) as decimal(19, 4)) as video_income_p90_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 0.95, true), 2) as decimal(19, 4)) as video_income_p95_usd,
    cast(round(percentile_cont(cast(case when video_amount > 0 then video_amount end as double), 1.0, true), 2) as decimal(19, 4)) as video_income_p100_usd,
    coalesce(sum(withdraw_orders_0_5), 0) as withdraw_orders_0_5,
    coalesce(sum(withdraw_orders_2_6), 0) as withdraw_orders_2_6,
    coalesce(sum(withdraw_orders_4_1), 0) as withdraw_orders_4_1,
    coalesce(sum(withdraw_orders_5), 0) as withdraw_orders_5,
    coalesce(sum(withdraw_orders_10), 0) as withdraw_orders_10,
    coalesce(sum(withdraw_orders_12), 0) as withdraw_orders_12,
    coalesce(sum(withdraw_orders_15), 0) as withdraw_orders_15,
    coalesce(sum(withdraw_orders_20), 0) as withdraw_orders_20,
    coalesce(sum(withdraw_orders_25), 0) as withdraw_orders_25,
    coalesce(sum(withdraw_orders_50), 0) as withdraw_orders_50,
    coalesce(sum(withdraw_orders_100), 0) as withdraw_orders_100,
    coalesce(sum(withdraw_orders_other), 0) as withdraw_orders_other,
    coalesce(sum(withdraw_orders_le_0_5), 0) as withdraw_orders_le_0_5,
    coalesce(sum(withdraw_orders_0_5_2_6), 0) as withdraw_orders_0_5_2_6,
    coalesce(sum(withdraw_orders_2_6_5), 0) as withdraw_orders_2_6_5,
    coalesce(sum(withdraw_orders_5_15), 0) as withdraw_orders_5_15,
    coalesce(sum(withdraw_orders_15_25), 0) as withdraw_orders_15_25,
    coalesce(sum(withdraw_orders_25_50), 0) as withdraw_orders_25_50,
    coalesce(sum(withdraw_orders_gt_50), 0) as withdraw_orders_gt_50,
    cast(coalesce(sum(withdraw_amount_le_0_5_usd), 0) as decimal(19, 4)) as withdraw_amount_le_0_5_usd,
    cast(coalesce(sum(withdraw_amount_0_5_2_6_usd), 0) as decimal(19, 4)) as withdraw_amount_0_5_2_6_usd,
    cast(coalesce(sum(withdraw_amount_2_6_5_usd), 0) as decimal(19, 4)) as withdraw_amount_2_6_5_usd,
    cast(coalesce(sum(withdraw_amount_5_15_usd), 0) as decimal(19, 4)) as withdraw_amount_5_15_usd,
    cast(coalesce(sum(withdraw_amount_15_25_usd), 0) as decimal(19, 4)) as withdraw_amount_15_25_usd,
    cast(coalesce(sum(withdraw_amount_25_50_usd), 0) as decimal(19, 4)) as withdraw_amount_25_50_usd,
    cast(coalesce(sum(withdraw_amount_gt_50_usd), 0) as decimal(19, 4)) as withdraw_amount_gt_50_usd,
    coalesce(sum(withdraw_mid_orders_approved), 0) as withdraw_mid_orders_approved,
    coalesce(sum(withdraw_mid_orders_sending), 0) as withdraw_mid_orders_sending,
    coalesce(sum(withdraw_mid_orders_pending), 0) as withdraw_mid_orders_pending,
    cast(coalesce(sum(withdraw_mid_amount_approved_usd), 0) as decimal(19, 4)) as withdraw_mid_amount_approved_usd,
    cast(coalesce(sum(withdraw_mid_amount_sending_usd), 0) as decimal(19, 4)) as withdraw_mid_amount_sending_usd,
    cast(coalesce(sum(withdraw_mid_amount_pending_usd), 0) as decimal(19, 4)) as withdraw_mid_amount_pending_usd
from (
    select
        case when t1.face_score rlike '^[0-9]+$' and cast(t1.face_score as bigint) >= 70 then '小美' else '非小美' end as face_score_type,
        -- to_date 返回 DATETIME，须 cast 成 DATE 才能与 t1.register_day 做 datediff，勿省略。
        case
            when t1.register_day is null then null
            when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), t1.register_day, 'dd') <= 0 then '当日新增'
            when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), t1.register_day, 'dd') between 1 and 7 then '新增1-7天'
            else '新增7天以上'
        end as register_type,
        t1.user_id,
        coalesce(t2.active_flag, 0) as active_flag,
        t3.income_total,
        t3.message_amount,
        t3.video_amount,
        t4.withdraw_apply_count,
        t4.withdraw_apply_amount,
        t4.withdraw_order_positive_amount,
        t4.withdraw_order_positive_count,
        t4.withdraw_orders_0_5,
        t4.withdraw_orders_2_6,
        t4.withdraw_orders_4_1,
        t4.withdraw_orders_5,
        t4.withdraw_orders_10,
        t4.withdraw_orders_12,
        t4.withdraw_orders_15,
        t4.withdraw_orders_20,
        t4.withdraw_orders_25,
        t4.withdraw_orders_50,
        t4.withdraw_orders_100,
        t4.withdraw_orders_other,
        t4.withdraw_orders_le_0_5,
        t4.withdraw_orders_0_5_2_6,
        t4.withdraw_orders_2_6_5,
        t4.withdraw_orders_5_15,
        t4.withdraw_orders_15_25,
        t4.withdraw_orders_25_50,
        t4.withdraw_orders_gt_50,
        t4.withdraw_amount_le_0_5_usd,
        t4.withdraw_amount_0_5_2_6_usd,
        t4.withdraw_amount_2_6_5_usd,
        t4.withdraw_amount_5_15_usd,
        t4.withdraw_amount_15_25_usd,
        t4.withdraw_amount_25_50_usd,
        t4.withdraw_amount_gt_50_usd,
        t4.withdraw_mid_orders_approved,
        t4.withdraw_mid_amount_approved_usd,
        t4.withdraw_mid_orders_sending,
        t4.withdraw_mid_amount_sending_usd,
        t4.withdraw_mid_orders_pending,
        t4.withdraw_mid_amount_pending_usd,
        case when t5.user_id is not null then 1 else 0 end as withdraw_passed_flag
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
        -- 活跃：用户行为日表按 user_id 去重，含在线时长为 0 的行。
        select
            user_id,
            1 as active_flag
        from sitindw.dws_user_pwa_behavior_di
        where pt = '${bizdate}'
        group by user_id
    ) t2 on t1.user_id = t2.user_id
    left join (
        -- 收入：正向流水先按（用户、change_type）汇总到美分，noise 类型剔除后细分 video / message / other 汇总到用户级。
        select
            user_id,
            sum(case when income_type <> 'noise' then amount end) as income_total,
            sum(case when income_type = 'message' then amount end) as message_amount,
            sum(case when income_type = 'video' then amount end) as video_amount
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
    ) t3 on t1.user_id = t3.user_id
    left join (
        -- 提现申请：按创建日（pt）归集、全部状态、含 0 金额；单均金额与金额分布只统计正金额提现单。
        select
            user_id,
            count(*) as withdraw_apply_count,
            sum(amount) as withdraw_apply_amount,
            sum(case when amount > 0 then amount end) as withdraw_order_positive_amount,
            count(case when amount > 0 then 1 end) as withdraw_order_positive_count,
            count(case when amount = 0.5 then 1 end) as withdraw_orders_0_5,
            count(case when amount = 2.6 then 1 end) as withdraw_orders_2_6,
            count(case when amount = 4.1 then 1 end) as withdraw_orders_4_1,
            count(case when amount = 5 then 1 end) as withdraw_orders_5,
            count(case when amount = 10 then 1 end) as withdraw_orders_10,
            count(case when amount = 12 then 1 end) as withdraw_orders_12,
            count(case when amount = 15 then 1 end) as withdraw_orders_15,
            count(case when amount = 20 then 1 end) as withdraw_orders_20,
            count(case when amount = 25 then 1 end) as withdraw_orders_25,
            count(case when amount = 50 then 1 end) as withdraw_orders_50,
            count(case when amount = 100 then 1 end) as withdraw_orders_100,
            count(case when amount > 0 and amount not in (0.5, 2.6, 4.1, 5, 10, 12, 15, 20, 25, 50, 100) then 1 end) as withdraw_orders_other,
            count(case when amount > 0 and amount <= 0.5 then 1 end) as withdraw_orders_le_0_5,
            count(case when amount > 0.5 and amount <= 2.6 then 1 end) as withdraw_orders_0_5_2_6,
            count(case when amount > 2.6 and amount <= 5 then 1 end) as withdraw_orders_2_6_5,
            count(case when amount > 5 and amount <= 15 then 1 end) as withdraw_orders_5_15,
            count(case when amount > 15 and amount <= 25 then 1 end) as withdraw_orders_15_25,
            count(case when amount > 25 and amount <= 50 then 1 end) as withdraw_orders_25_50,
            count(case when amount > 50 then 1 end) as withdraw_orders_gt_50,
            sum(case when amount > 0 and amount <= 0.5 then amount end) as withdraw_amount_le_0_5_usd,
            sum(case when amount > 0.5 and amount <= 2.6 then amount end) as withdraw_amount_0_5_2_6_usd,
            sum(case when amount > 2.6 and amount <= 5 then amount end) as withdraw_amount_2_6_5_usd,
            sum(case when amount > 5 and amount <= 15 then amount end) as withdraw_amount_5_15_usd,
            sum(case when amount > 15 and amount <= 25 then amount end) as withdraw_amount_15_25_usd,
            sum(case when amount > 25 and amount <= 50 then amount end) as withdraw_amount_25_50_usd,
            sum(case when amount > 50 then amount end) as withdraw_amount_gt_50_usd,
            count(case when `status` = 'APPROVED' then 1 end) as withdraw_mid_orders_approved,
            sum(case when `status` = 'APPROVED' then amount end) as withdraw_mid_amount_approved_usd,
            count(case when `status` = 'SENDING' then 1 end) as withdraw_mid_orders_sending,
            sum(case when `status` = 'SENDING' then amount end) as withdraw_mid_amount_sending_usd,
            count(case when `status` = 'PENDING' then 1 end) as withdraw_mid_orders_pending,
            sum(case when `status` = 'PENDING' then amount end) as withdraw_mid_amount_pending_usd
        from sitindw.dwd_trade_withdraw_di
        where pt = '${bizdate}'
        group by user_id
    ) t4 on t1.user_id = t4.user_id
    left join (
        -- 提现通过：status 为 FINISHED 或 APPROVED，按 update_time（最后状态变化时间）归日去重用户
        -- （APPROVED 不等同实际到账，随取数时状态变化）；遍历全部历史分区，含当天创建当天通过的单。
        select
            user_id
        from sitindw.dwd_trade_withdraw_di
        where pt <= '${bizdate}'
          and `status` in ('FINISHED', 'APPROVED')
          and date_format(cast(update_time as timestamp), 'yyyyMMdd') = '${bizdate}'
        group by user_id
    ) t5 on t1.user_id = t5.user_id
) t
group by face_score_type, register_type with cube
;
