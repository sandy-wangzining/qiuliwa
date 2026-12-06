-- ads_male_distribution_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
-- 男端内容分发效率日报  ads_male_distribution_di
-- 版本：v5  编制 2026-11-26
-- 粒度：一行一个 pt × app_id；App 维度列为 app_id、app_name、platform、byteplus_id
-- 调度：随基础数仓工作流日调度；调度参数 bizdate = $[yyyymmdd-1]
-- 目标分区：pt = '${bizdate}'（静态分区，单日覆盖）
-- 上游依赖：dws_male_profile_wide_df、dws_pair_chat_feature_df、dwd_sitin_message_hi、
--           dwd_byteplus_event_hi、dim_byteplus_user_profile_df、dim_pub_app_df、
--           dim_user_info_df、dwd_trade_payment_di、dwd_social_call_di
--********************************************************************--
-- 口径说明：
-- 1. 粒度：一行一个 pt × app_id；App 维度列为 app_id、app_name、platform、byteplus_id；
--    最后 group by app_id with cube 生成 app_id = 'ALL' 的全盘汇总行。
-- 2. 时间与分区：业务日按美东自然日；消息表 sent_at 显式转 America/New_York 后取业务日，
--    dwd_sitin_message_hi 的 pt 上界放宽至 bizdate+4 天以吸收晚入库；埋点表按美东事件小时 pt
--    取 bizdate 当天 00~23 时。
-- 3. App 归属：app_id / app_name / platform / byteplus_id 以 dim_pub_app_df 的 max_pt 分区为准；
--    同一 byteplus_id 映射多个 app_id 时取数值最大的 app_id（字符串 max 会误选）。
--    排除女端 PWA app_id 3、32、33、113 和 unknown。埋点事实（DAU、曝光）在埋点侧按 app_id
--    聚合后关联；业务库事实（消息 / pair、支付、视频挂断）统一按 user_id 关联 wide_base。
-- 4. 男用户主表：以 dws_male_profile_wide_df 的 pt = '${bizdate}' 快照为主表（该表一行一个
--    dim_user_info_df 男用户，已按 gender = 'male'、注销、注册日、女端 PWA 过滤）；消息 / pair
--    用户指标按 user_id 左关联到主表；宽表未覆盖的男用户不计入，宽表 app_id 为 unknown 或
--    女端 PWA 的也不计入。
-- 5. DAU：在埋点侧按 app_id 聚合，统计当日 app_launch 去重 ssid 数（剔 debug_flag /
--    staging_flag，含非美流量）；dau_us 用同一批 ssid 关联 dim_byteplus_user_profile_df，is_us
--    为真或画像缺失兜底为真。
-- 6. 消息：msg_male_uv_wide / male_msg_count_wide 取宽表 msg_count_1d，含 content_type = 99；
--    msg_male_uv / male_msg_count 取消息表 sender_role = real_male 且 content_type <> 99 的净口径；
--    content_type_99_count 为男方 content_type = 99 的条数。
-- 7. pair：chat_key 按 chat_id 中的两个用户 ID 取 LEAST:GREATEST 规范化，兼容 chat_id 方向
--    反转；女方或 DH 回复 = sender_role IN ('female_host', 'dh') 且 content_type <> 99。
-- 8. 累计 pair 特征：round10 / 新达成 36+ / 存量 36+ / DH 归属取 dws_pair_chat_feature_df 的
--    pt = '${bizdate}' 快照；msg_cnt_male 为自 20260722 起累计男方净发条数，chat_round_cnt 为
--    累计对话轮数。快照缺失的 pair 按累计值 0 处理，不参与 round10 / 36+ 判定。
-- 9. 新达成 36+：pair 累计男净发 >= 36 且累计男净发减当日净发 < 36，且累计对方回复 >= 1；
--    当日净发必须 >= 1，保证跨越第 36 条确实落在当日。
-- 10. 分桶：按单 App 当日男方净发总条数严格互斥分桶（1-5、6-15、16-29、30-35、36+），
--     五桶之和等于 msg_male_uv。
-- 11. 视频：video_init_count 取宽表 video_call_init_count_1d（发起口径，排除 MOCK_VIDEO）；
--     paid_video_* 取宽表真实付费接通口径（PAID、VIDEO_CALL、amount > 0、时长 > 0）；
--     video_le1s_hangup_count 取 dwd_social_call_di 中 PAID、VIDEO_CALL、时长 0~1 秒的全部订单数；
--     video_le1s_hangup_male_init_count 在同一批订单中只取 create_user_id = male_user_id 的男方发起订单，
--     除以 video_init_count 可得男方发起口径秒挂率。
-- 12. 金币与支付：consume_coin_total 取宽表 consume_coin_1d；pay_amount / pay_uv 取
--     dwd_trade_payment_di 中 amount > 0 的支付，按 user_id 关联 wide_base，归属到用户主 App。
-- 13. DH 护栏：dh_male_msg_count / pwa_male_msg_count 以 pair 累计是否存在 DH 消息（msg_cnt_dh > 0）
--     划分，保证两者之和等于 male_msg_count。
-- 14. 击穿护栏：breakthrough_pair_count 统计 pair 内存在 strategy IN ('pity_random', 'pity_random_v2')
--     消息的 pair；breakthrough_replied_pair_count 再要求男方当日净发 >= 1。
-- 15. 自然主动深聊：organic_pwa_new_deep_pair_count 在 pwa_new_deep_pair_count 基础上，要求该 pair
--     自 20260722 起首条非 99 消息的 sender_role = real_male；首条消息通过全历史消息表回溯。
-- 16. 不可加指标：human_reply_sec_p50、male_msg_p50、exposed_real_female_uv 只在 App 级输出，
--     不能跨 App 相加；app_id = 'ALL' 行这三个指标输出 NULL，平台 / 全盘如需这三个指标，
--     必须回明细重新计算。human_reply_sec_p50 取男方当日首条净发之后（sent_at >= first_m_ts）
--     的女方首条 report-reply；早于男方首条的回复不计入，但之后仍有回复时取之后首条，不整条丢弃。
-- 17. 比率列：在最终 select 用原子列计算后落表，同时保留原子列可复算：
--     msg_penetration_rate = msg_male_uv / dau_all；avg_male_msg_per_sender =
--     male_msg_count / msg_male_uv；two_way_conversion_rate = two_way_chat_male_uv / msg_male_uv；
--     daily_pair_reply_rate = two_way_chat_pair_count / active_chat_pair_count；daily_20msg_deep_rate =
--     daily_20msg_twoway_male_uv / dau_all；chat_round_10_active_rate = chat_round_10_active_male_uv / dau_all；
--     new_deep_36msg_rate = new_deep_chat_male_uv / dau_all；paywall_break_rate =
--     msg_ge36_male_uv / msg_ge30_male_uv；arpu_all = pay_amount / dau_all；dh_msg_rate =
--     dh_male_msg_count / male_msg_count；breakthrough_pair_rate = breakthrough_pair_count / active_chat_pair_count；
--     organic_pwa_deep_rate = organic_pwa_new_deep_pair_count / pwa_new_deep_pair_count；
--     human_report_reply_rate = human_replied_pair_count / active_chat_pair_count；video_le1s_hangup_rate =
--     video_le1s_hangup_count / video_init_count。比率在最终 select 按组内 SUM 分子除以 SUM 分母计算，
--     分母为 0 时输出 NULL。
-- 18. 守恒：在可归属男用户范围内，male_msg_count_wide - male_msg_count 与 content_type_99_count
--     近似相等（宽表与消息表的未覆盖用户、异常 chat_id 会造成小幅差异）；
--     male_msg_count = dh_male_msg_count + pwa_male_msg_count 严格成立；
--     五个 msg_bucket 之和 = msg_male_uv；msg_ge36_male_uv = msg_bucket_36_plus_uv。
-- 19. 空值：计数与金额无数据输出 0；P50、缺失画像、比率分母为 0 时输出 NULL。
-- 20. 边界：pair 快照按 T 日结束生成，晚于快照入库的 pair 累计特征按 0 处理；埋点中未映射到
--     dim_pub_app_df 的 BytePlus App ID 不进入 DAU；首条消息回溯从 20260722 起，早于该日的历史
--     不在数仓消息表内。宽表是 T+1 快照，净消息按 bizdate+4 天回看补晚入库，重跑时净消息
--     计数可能略高于宽表快照，宽表与净口径的差值为近似守恒。
-- 21. 已知数据边界：af、theo、hazel、nina 等 App 的 BytePlus 埋点 app_id 未在
--     dim_pub_app_df 中映射，或没有 app_launch 事件，dau_all 可能为 0 而消息、支付原子列
--     非 0；此时 DAU 分母类比率不可用，应作为 DQC 告警处理，不要用 0 做分母。
-- 22. App 归属以 wide_base 的 app_id 为准；wide_base 未覆盖的用户不进入报表。
-- 23. 护栏口径提示：breakthrough_pair_rate 的分子包含仅有女方击穿消息、男方当日未发言的 pair，
--     分母只含男方活跃 pair，因此可能大于 1；严格击穿男回率请用
--     breakthrough_replied_pair_count / breakthrough_pair_count。paid_video_count 按男方付费归集，可能包含
--     女方发起、男方接通的订单，因此不保证小于 video_init_count（后者按男方发起归集）。
-- 24. 报表结构：app_dim / byteplus_app / wide_base / pair_base 四个 CTE 分别承载多次引用的
--     App 维表、BytePlus App 映射、男用户宽表和消息 / pair 口径；其余单次使用的聚合全部内联。
--     埋点事实（DAU、曝光）在埋点侧按 app_id 聚合，业务库事实（消息 / pair、支付、视频挂断）
--     按 user_id 关联 wide_base；主查询按 app_id 汇总后 with cube 生成 ALL 行，不生成平台汇总行。
--     多表查询别名统一 tN（t1、t2、t3 起步，按序到 t9），单表派生表统一 t。
-- 25. 边界提示：video_le1s_hangup_count 为全部 PAID 视频挂断订单，含女方发起，video_le1s_hangup_rate
--     可能大于 1；男方发起口径看 video_le1s_hangup_male_init_count 除以 video_init_count。支付、视频挂断
--     只统计能关联 wide_base 的男性用户，与全量订单的差异见检查说明。
-- 26. DQC：有埋点 DAU 但未进本表的 App 合计 DAU 超过 100 时告警，避免新主包首发首日因画像延迟整包漏掉；
--     dau_us 画像覆盖率（covered_ssids / dau_all）低于 80% 或日变动超过 5 个百分点时告警，
--     避免画像回填导致 US DAU 大幅漂移。
--********************************************************************--

create table if not exists ads_male_distribution_di (
    app_id                            string         comment 'App 码值：dim_pub_app_df 的真实 app_id，汇总行为 ALL',
    app_name                          string         comment 'App 名称：dim_pub_app_df 规范名，汇总行为 ALL',
    platform                          string         comment '客户端平台：ios、android，汇总行为 ALL',
    byteplus_id                       string         comment 'BytePlus App ID：取 dim_pub_app_df，汇总行为 ALL',
    dau_all                           bigint         comment '全量男端 DAU：单 App 当日 app_launch 去重 ssid 数，含非美流量',
    dau_us                            bigint         comment '美国男端 DAU：app_launch 去重 ssid 关联 dim_byteplus_user_profile_df，is_us 为真或画像缺失兜底为真',
    new_male_uv                       bigint         comment '当日新注册男 UV：dws_male_profile_wide_df 中 is_new_user = 1 的用户数',
    behavior_active_male_uv           bigint         comment '当日有核心行为男 UV：划卡、发消息、发起视频、消费金币任一大于 0',
    msg_male_uv_wide                  bigint         comment '当日发消息男 UV（宽表口径）：msg_count_1d 大于 0，含 content_type = 99',
    msg_male_uv                       bigint         comment '当日有效发消息男 UV（净口径）：sender_role = real_male 且 content_type 不等于 99 的去重用户数',
    male_msg_count_wide               bigint         comment '男方发消息总条数（宽表口径）：msg_count_1d 合计，含 content_type = 99',
    male_msg_count                    bigint         comment '男方有效发消息总条数（净口径）：sender_role = real_male 且 content_type 不等于 99 的条数',
    content_type_99_count             bigint         comment '被剔除的系统控制信令条数：sender_role = real_male 且 content_type = 99 的条数',
    two_way_chat_male_uv              bigint         comment '当日双向对话男 UV：至少一个 pair 男方净发大于等于 1 且女方或 DH 同日回复大于等于 1',
    active_chat_pair_count            bigint         comment '当日活跃对话 pair 数：至少一条男方有效消息的规范化 pair 数',
    two_way_chat_pair_count           bigint         comment '当日双向对话 pair 数：男方净发大于等于 1 且女方或 DH 回复大于等于 1 的 pair 数',
    daily_20msg_twoway_male_uv        bigint         comment '单日 20+ 双向深聊男 UV：至少一个 pair 男方净发大于等于 20 且对方回复大于等于 1',
    chat_round_10_active_male_uv      bigint         comment '历史累计 10+ 轮回流活跃男 UV：当日净发大于等于 1 且 pair 累计对话轮数大于等于 10',
    new_deep_chat_male_uv             bigint         comment '当日新达成累计 36+ 深聊男 UV：pair 累计男净发当日跨过 36 且累计对方回复大于等于 1',
    active_deep_chat_male_uv          bigint         comment '当日活跃累计 36+ 深聊男 UV：pair 累计男净发大于等于 36、累计对方回复大于等于 1 且当日仍有净发',
    msg_ge30_male_uv                  bigint         comment '当日净发消息大于等于 30 条男 UV（33 条免费墙分母）',
    msg_ge36_male_uv                  bigint         comment '当日净发消息大于等于 36 条男 UV（破墙分子，等于 36+ 分桶）',
    msg_bucket_1_5_uv                 bigint         comment '单日净发消息 1-5 条男 UV',
    msg_bucket_6_15_uv                bigint         comment '单日净发消息 6-15 条男 UV',
    msg_bucket_16_29_uv               bigint         comment '单日净发消息 16-29 条男 UV',
    msg_bucket_30_35_uv               bigint         comment '单日净发消息 30-35 条男 UV（免费墙专属档）',
    msg_bucket_36_plus_uv             bigint         comment '单日净发消息 36+ 条男 UV（已破墙档）',
    video_init_count                  bigint         comment '发起视频通话总次数：宽表 video_call_init_count_1d 合计，排除 MOCK_VIDEO',
    paid_video_count                  bigint         comment '真实付费接通视频次数：PAID、VIDEO_CALL、amount 大于 0、时长大于 0',
    paid_video_duration_sec           bigint         comment '真实付费接通视频总时长，秒',
    paid_video_duration_min           double         comment '真实付费接通视频总时长，分钟：秒数除以 60（单位换算，非比率）',
    paid_video_amount                 decimal(19,4)  comment '真实付费接通视频金额，美元；排除 MOCK_VIDEO 与 0 元单',
    video_le1s_hangup_count           bigint         comment '0-1 秒无效视频挂断订单数：PAID、VIDEO_CALL、时长 0~1 秒',
    video_le1s_hangup_male_init_count bigint         comment '男方发起的 0-1 秒无效视频挂断订单数：PAID、VIDEO_CALL、时长 0~1 秒、create_user_id = male_user_id',
    consume_coin_total                bigint         comment '男端消耗总金币：六类消费场景金币合计',
    pay_amount                        decimal(19,4)  comment '数仓真实现金支付总额，美元：dwd_trade_payment_di 中 amount 大于 0',
    pay_uv                            bigint         comment '数仓真实现金付费男 UV：按 App 去重 user_id',
    dh_male_msg_count                 bigint         comment '男方发给数字人 DH 的有效消息数：pair 累计存在 DH 消息的 pair 内男方当日净发条数',
    pwa_male_msg_count                bigint         comment '男方发给真人女 PWA 的有效消息数：pair 累计不含 DH 的男方当日净发条数',
    breakthrough_pair_count           bigint         comment '当日收到击穿触达的 pair 数：pair 内存在 strategy 为 pity_random 或 pity_random_v2 的消息',
    breakthrough_replied_pair_count   bigint         comment '击穿后男方有效回复 pair 数：击穿 pair 中男方当日净发大于等于 1',
    pwa_new_deep_pair_count           bigint         comment '当日新达成真人 PWA 深聊 pair 数：新达成累计 36+ 且 pair 累计不含 DH',
    organic_pwa_new_deep_pair_count   bigint         comment '自然主动建联真人 PWA 新深聊 pair 数：首条历史消息由 real_male 发起',
    human_replied_pair_count          bigint         comment '真人 report-reply 回复 pair 数：男方当日净发大于等于 1 且女方存在 source_tag = report-reply 的真人回复',
    msg_penetration_rate              decimal(19,4)  comment '净发消息渗透率：msg_male_uv 除以 dau_all，分母为 0 时为 NULL',
    avg_male_msg_per_sender           decimal(19,4)  comment '人均净发消息条数：male_msg_count 除以 msg_male_uv，分母为 0 时为 NULL',
    two_way_conversion_rate           decimal(19,4)  comment '双向对话转化率：two_way_chat_male_uv 除以 msg_male_uv，分母为 0 时为 NULL',
    daily_pair_reply_rate             decimal(19,4)  comment '单日 Pair 有效回复率：two_way_chat_pair_count 除以 active_chat_pair_count，分母为 0 时为 NULL',
    daily_20msg_deep_rate             decimal(19,4)  comment '单日 20+ 双向深聊渗透率：daily_20msg_twoway_male_uv 除以 dau_all，分母为 0 时为 NULL',
    chat_round_10_active_rate         decimal(19,4)  comment '历史累计 10+ 轮活跃渗透率：chat_round_10_active_male_uv 除以 dau_all，分母为 0 时为 NULL',
    new_deep_36msg_rate               decimal(19,4)  comment '今日新达成累计 36+ 渗透率：new_deep_chat_male_uv 除以 dau_all，分母为 0 时为 NULL',
    paywall_break_rate                decimal(19,4)  comment '33 条免费墙破墙率：msg_ge36_male_uv 除以 msg_ge30_male_uv，分母为 0 时为 NULL',
    arpu_all                          decimal(19,4)  comment '男端全盘 ARPU，美元：pay_amount 除以 dau_all，分母为 0 时为 NULL',
    dh_msg_rate                       decimal(19,4)  comment 'DH 对话消息占比：dh_male_msg_count 除以 male_msg_count，分母为 0 时为 NULL',
    breakthrough_pair_rate            decimal(19,4)  comment '击穿驱动 Pair 占比：breakthrough_pair_count 除以 active_chat_pair_count，分母为 0 时为 NULL',
    organic_pwa_deep_rate             decimal(19,4)  comment '真人 PWA 自然主动深聊占比：organic_pwa_new_deep_pair_count 除以 pwa_new_deep_pair_count，分母为 0 时为 NULL',
    human_report_reply_rate           decimal(19,4)  comment '真人人工有效回复率：human_replied_pair_count 除以 active_chat_pair_count，分母为 0 时为 NULL',
    video_le1s_hangup_rate            decimal(19,4)  comment '0-1 秒无效视频挂断率：video_le1s_hangup_count 除以 video_init_count，分母为 0 时为 NULL',
    human_reply_sec_p50               double         comment '真人 report-reply 首响延迟 P50，秒：男方当日首条净发之后的女方首条 report-reply 减男方首条净发',
    male_msg_p50                      double         comment '男方单日净发消息数 P50，条：仅统计当日净发大于 0 的男用户',
    exposed_real_female_uv            bigint         comment '被划卡曝光到的真人女 UV：matchpage_card_show 或 matchtab_target_show_card 的目标用户中 cai_user_type = user 的去重数'
)
comment '男端内容分发效率日报：pt × app_id 原子指标与比率指标'
partitioned by (pt string comment '统计日期，yyyyMMdd（美东）')
stored as aliorc
lifecycle 36500;

with app_dim as (
    select
        cast(app_id as string) as app_id,
        app_name,
        platform,
        byteplus_id
    from sitindw.dim_pub_app_df
    where pt = max_pt('sitindw.dim_pub_app_df')
      and app_name is not null
      and app_name <> ''
      and cast(app_id as string) not in ('3', '32', '33', '113')
      and cast(app_id as string) <> 'unknown'
      and platform in ('ios', 'android')
),

byteplus_app as (
    select
        cast(byteplus_id as bigint) as byteplus_id,
        cast(max(cast(app_id as bigint)) as string) as app_id
    from app_dim
    where byteplus_id is not null
      and byteplus_id <> ''
      and byteplus_id rlike '^[0-9]+$'
    group by byteplus_id
),

wide_base as (
    select
        user_id,
        app_id,
        is_new_user,
        swipe_count_1d,
        msg_count_1d,
        video_call_init_count_1d,
        consume_coin_1d,
        paid_video_call_count_1d,
        paid_video_call_duration_1d,
        paid_video_call_amount_1d
    from sitindw.dws_male_profile_wide_df
    where pt = '${bizdate}'
      and app_id not in ('3', '32', '33', '113', 'unknown')
),

pair_base as (
    select
        coalesce(t2.male_id, t1.male_id_msg) as male_id,
        t3.app_id,
        t1.chat_key,
        t1.m_cnt,
        t1.o_cnt,
        t1.ct99_cnt,
        t1.human_rep_cnt,
        t1.is_break,
        case when coalesce(t2.msg_cnt_dh, 0) > 0 then 1 else 0 end as has_dh,
        case when t1.m_cnt >= 1 and coalesce(t2.chat_round_cnt, 0) >= 10 then 1 else 0 end as is_round10,
        case when t1.m_cnt >= 20 and t1.o_cnt >= 1 then 1 else 0 end as is_daily20,
        case when t1.m_cnt >= 1 and t1.o_cnt >= 1 then 1 else 0 end as is_twoway,
        case when t1.m_cnt >= 1 and coalesce(t2.msg_cnt_male, 0) >= 36 and coalesce(t2.msg_cnt_male, 0) >= t1.m_cnt and coalesce(t2.msg_cnt_male, 0) - t1.m_cnt < 36 and coalesce(t2.msg_cnt_female, 0) + coalesce(t2.msg_cnt_dh, 0) >= 1 then 1 else 0 end as is_new_deep,
        case when t1.m_cnt >= 1 and coalesce(t2.msg_cnt_male, 0) >= 36 and coalesce(t2.msg_cnt_female, 0) + coalesce(t2.msg_cnt_dh, 0) >= 1 then 1 else 0 end as is_active_deep,
        case when t1.first_m_ts is not null and t1.first_human_after_m_ts is not null then datediff(t1.first_human_after_m_ts, t1.first_m_ts, 'ss') else cast(null as bigint) end as human_reply_sec
    from (
        -- 先按 chat_key 求男方当日首条净发时间，再汇总该时间之后的女方首条 report-reply。
        select
            chat_key,
            max(case when sender_role = 'real_male' then from_user_id end) as male_id_msg,
            sum(case when sender_role = 'real_male' and content_type <> 99 then 1 else 0 end) as m_cnt,
            sum(case when sender_role in ('female_host', 'dh') and content_type <> 99 then 1 else 0 end) as o_cnt,
            sum(case when sender_role = 'real_male' and content_type = 99 then 1 else 0 end) as ct99_cnt,
            sum(case when sender_role = 'female_host' and source_tag = 'report-reply' and content_type <> 99 then 1 else 0 end) as human_rep_cnt,
            max(first_m_ts) as first_m_ts,
            min(case when sender_role = 'female_host' and source_tag = 'report-reply' and content_type <> 99 and sent_at >= first_m_ts then sent_at end) as first_human_after_m_ts,
            max(case when strategy = 'pity_random' or strategy = 'pity_random_v2' then 1 else 0 end) as is_break
        from (
            select
                t.chat_key,
                t.from_user_id,
                t.sender_role,
                t.content_type,
                t.source_tag,
                t.strategy,
                t.sent_at,
                min(case when t.sender_role = 'real_male' and t.content_type <> 99 then t.sent_at end) over (partition by t.chat_key) as first_m_ts
            from (
                select
                    concat('chat:', cast(least(cast(split(chat_id, ':')[1] as bigint), cast(split(chat_id, ':')[2] as bigint)) as string), ':', cast(greatest(cast(split(chat_id, ':')[1] as bigint), cast(split(chat_id, ':')[2] as bigint)) as string)) as chat_key,
                    from_user_id,
                    sender_role,
                    content_type,
                    source_tag,
                    strategy,
                    sent_at
                from sitindw.dwd_sitin_message_hi t
                where pt between concat('${bizdate}', '00') and concat(to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), 4, 'dd'), 'yyyyMMdd'), '23')
                  and to_char(sent_at, 'yyyyMMdd', 'America/New_York') = '${bizdate}'
                  and sent_at is not null
                  and chat_id rlike '^chat:[0-9]+:[0-9]+$'
                  and sender_role in ('real_male', 'female_host', 'dh')
            ) t
        ) t
        group by chat_key
    ) t1
    left join (
        select
            chat_id,
            male_id,
            msg_cnt_male,
            msg_cnt_female,
            msg_cnt_dh,
            chat_round_cnt
        from sitindw.dws_pair_chat_feature_df
        where pt = '${bizdate}'
    ) t2 on t1.chat_key = t2.chat_id
    left join (
        select
            user_id,
            app_id
        from wide_base
    ) t3 on cast(coalesce(t2.male_id, t1.male_id_msg) as string) = t3.user_id
)

insert overwrite table ads_male_distribution_di partition (pt = '${bizdate}')
select
    coalesce(t1.app_id, 'ALL') as app_id,
    case when t1.app_id is null then 'ALL' else max(t1.app_name) end as app_name,
    case when t1.app_id is null then 'ALL' else max(t1.platform) end as platform,
    case when t1.app_id is null then 'ALL' else max(t1.byteplus_id) end as byteplus_id,
    coalesce(sum(t1.dau_all), 0) as dau_all,
    coalesce(sum(t1.dau_us), 0) as dau_us,
    coalesce(sum(t1.new_male_uv), 0) as new_male_uv,
    coalesce(sum(t1.behavior_active_male_uv), 0) as behavior_active_male_uv,
    coalesce(sum(t1.msg_male_uv_wide), 0) as msg_male_uv_wide,
    coalesce(sum(t1.msg_male_uv), 0) as msg_male_uv,
    coalesce(sum(t1.male_msg_count_wide), 0) as male_msg_count_wide,
    coalesce(sum(t1.male_msg_count), 0) as male_msg_count,
    coalesce(sum(t1.content_type_99_count), 0) as content_type_99_count,
    coalesce(sum(t1.two_way_chat_male_uv), 0) as two_way_chat_male_uv,
    coalesce(sum(t1.active_chat_pair_count), 0) as active_chat_pair_count,
    coalesce(sum(t1.two_way_chat_pair_count), 0) as two_way_chat_pair_count,
    coalesce(sum(t1.daily_20msg_twoway_male_uv), 0) as daily_20msg_twoway_male_uv,
    coalesce(sum(t1.chat_round_10_active_male_uv), 0) as chat_round_10_active_male_uv,
    coalesce(sum(t1.new_deep_chat_male_uv), 0) as new_deep_chat_male_uv,
    coalesce(sum(t1.active_deep_chat_male_uv), 0) as active_deep_chat_male_uv,
    coalesce(sum(t1.msg_ge30_male_uv), 0) as msg_ge30_male_uv,
    coalesce(sum(t1.msg_ge36_male_uv), 0) as msg_ge36_male_uv,
    coalesce(sum(t1.msg_bucket_1_5_uv), 0) as msg_bucket_1_5_uv,
    coalesce(sum(t1.msg_bucket_6_15_uv), 0) as msg_bucket_6_15_uv,
    coalesce(sum(t1.msg_bucket_16_29_uv), 0) as msg_bucket_16_29_uv,
    coalesce(sum(t1.msg_bucket_30_35_uv), 0) as msg_bucket_30_35_uv,
    coalesce(sum(t1.msg_bucket_36_plus_uv), 0) as msg_bucket_36_plus_uv,
    coalesce(sum(t1.video_init_count), 0) as video_init_count,
    coalesce(sum(t1.paid_video_count), 0) as paid_video_count,
    coalesce(sum(t1.paid_video_duration_sec), 0) as paid_video_duration_sec,
    round(cast(coalesce(sum(t1.paid_video_duration_sec), 0) as double) / 60, 4) as paid_video_duration_min,
    cast(coalesce(sum(t1.paid_video_amount), cast(0 as decimal(19, 4))) as decimal(19, 4)) as paid_video_amount,
    coalesce(sum(t1.video_le1s_hangup_count), 0) as video_le1s_hangup_count,
    coalesce(sum(t1.video_le1s_hangup_male_init_count), 0) as video_le1s_hangup_male_init_count,
    coalesce(sum(t1.consume_coin_total), 0) as consume_coin_total,
    cast(coalesce(sum(t1.pay_amount), cast(0 as decimal(19, 4))) as decimal(19, 4)) as pay_amount,
    coalesce(sum(t1.pay_uv), 0) as pay_uv,
    coalesce(sum(t1.dh_male_msg_count), 0) as dh_male_msg_count,
    coalesce(sum(t1.pwa_male_msg_count), 0) as pwa_male_msg_count,
    coalesce(sum(t1.breakthrough_pair_count), 0) as breakthrough_pair_count,
    coalesce(sum(t1.breakthrough_replied_pair_count), 0) as breakthrough_replied_pair_count,
    coalesce(sum(t1.pwa_new_deep_pair_count), 0) as pwa_new_deep_pair_count,
    coalesce(sum(t1.organic_pwa_new_deep_pair_count), 0) as organic_pwa_new_deep_pair_count,
    coalesce(sum(t1.human_replied_pair_count), 0) as human_replied_pair_count,
    cast(round(cast(coalesce(sum(t1.msg_male_uv), 0) as double) / nullif(coalesce(sum(t1.dau_all), 0), 0), 4) as decimal(19, 4)) as msg_penetration_rate,
    cast(round(cast(coalesce(sum(t1.male_msg_count), 0) as double) / nullif(coalesce(sum(t1.msg_male_uv), 0), 0), 4) as decimal(19, 4)) as avg_male_msg_per_sender,
    cast(round(cast(coalesce(sum(t1.two_way_chat_male_uv), 0) as double) / nullif(coalesce(sum(t1.msg_male_uv), 0), 0), 4) as decimal(19, 4)) as two_way_conversion_rate,
    cast(round(cast(coalesce(sum(t1.two_way_chat_pair_count), 0) as double) / nullif(coalesce(sum(t1.active_chat_pair_count), 0), 0), 4) as decimal(19, 4)) as daily_pair_reply_rate,
    cast(round(cast(coalesce(sum(t1.daily_20msg_twoway_male_uv), 0) as double) / nullif(coalesce(sum(t1.dau_all), 0), 0), 4) as decimal(19, 4)) as daily_20msg_deep_rate,
    cast(round(cast(coalesce(sum(t1.chat_round_10_active_male_uv), 0) as double) / nullif(coalesce(sum(t1.dau_all), 0), 0), 4) as decimal(19, 4)) as chat_round_10_active_rate,
    cast(round(cast(coalesce(sum(t1.new_deep_chat_male_uv), 0) as double) / nullif(coalesce(sum(t1.dau_all), 0), 0), 4) as decimal(19, 4)) as new_deep_36msg_rate,
    cast(round(cast(coalesce(sum(t1.msg_ge36_male_uv), 0) as double) / nullif(coalesce(sum(t1.msg_ge30_male_uv), 0), 0), 4) as decimal(19, 4)) as paywall_break_rate,
    cast(round(cast(coalesce(sum(t1.pay_amount), cast(0 as decimal(19, 4))) as double) / nullif(coalesce(sum(t1.dau_all), 0), 0), 4) as decimal(19, 4)) as arpu_all,
    cast(round(cast(coalesce(sum(t1.dh_male_msg_count), 0) as double) / nullif(coalesce(sum(t1.male_msg_count), 0), 0), 4) as decimal(19, 4)) as dh_msg_rate,
    cast(round(cast(coalesce(sum(t1.breakthrough_pair_count), 0) as double) / nullif(coalesce(sum(t1.active_chat_pair_count), 0), 0), 4) as decimal(19, 4)) as breakthrough_pair_rate,
    cast(round(cast(coalesce(sum(t1.organic_pwa_new_deep_pair_count), 0) as double) / nullif(coalesce(sum(t1.pwa_new_deep_pair_count), 0), 0), 4) as decimal(19, 4)) as organic_pwa_deep_rate,
    cast(round(cast(coalesce(sum(t1.human_replied_pair_count), 0) as double) / nullif(coalesce(sum(t1.active_chat_pair_count), 0), 0), 4) as decimal(19, 4)) as human_report_reply_rate,
    cast(round(cast(coalesce(sum(t1.video_le1s_hangup_count), 0) as double) / nullif(coalesce(sum(t1.video_init_count), 0), 0), 4) as decimal(19, 4)) as video_le1s_hangup_rate,
    case when t1.app_id is null then cast(null as double) else max(t1.human_reply_sec_p50) end as human_reply_sec_p50,
    case when t1.app_id is null then cast(null as double) else max(t1.male_msg_p50) end as male_msg_p50,
    case when t1.app_id is null then cast(null as bigint) else coalesce(max(t1.exposed_real_female_uv), 0) end as exposed_real_female_uv
from (
    select
        t2.app_id,
        t3.app_name,
        t3.platform,
        t3.byteplus_id,
        t2.new_male_uv,
        t2.behavior_active_male_uv,
        t2.msg_male_uv_wide,
        t2.male_msg_count_wide,
        t2.video_init_count,
        t2.paid_video_count,
        t2.paid_video_duration_sec,
        t2.paid_video_amount,
        t2.consume_coin_total,
        t4.msg_male_uv,
        t4.male_msg_count,
        t4.content_type_99_count,
        t4.two_way_chat_male_uv,
        t4.active_chat_pair_count,
        t4.two_way_chat_pair_count,
        t4.daily_20msg_twoway_male_uv,
        t4.chat_round_10_active_male_uv,
        t4.new_deep_chat_male_uv,
        t4.active_deep_chat_male_uv,
        t4.msg_ge30_male_uv,
        t4.msg_ge36_male_uv,
        t4.msg_bucket_1_5_uv,
        t4.msg_bucket_6_15_uv,
        t4.msg_bucket_16_29_uv,
        t4.msg_bucket_30_35_uv,
        t4.msg_bucket_36_plus_uv,
        t4.dh_male_msg_count,
        t4.pwa_male_msg_count,
        t4.breakthrough_pair_count,
        t4.breakthrough_replied_pair_count,
        t4.pwa_new_deep_pair_count,
        t4.organic_pwa_new_deep_pair_count,
        t4.human_replied_pair_count,
        t4.male_msg_p50,
        t5.dau_all,
        t5.dau_us,
        t6.pay_amount,
        t6.pay_uv,
        t7.video_le1s_hangup_count,
        t7.video_le1s_hangup_male_init_count,
        t8.human_reply_sec_p50,
        t9.exposed_real_female_uv
    from (
        select
            app_id,
            sum(case when is_new_user = 1 then 1 else 0 end) as new_male_uv,
            sum(case when swipe_count_1d > 0 or msg_count_1d > 0 or video_call_init_count_1d > 0 or consume_coin_1d > 0 then 1 else 0 end) as behavior_active_male_uv,
            sum(case when msg_count_1d > 0 then 1 else 0 end) as msg_male_uv_wide,
            sum(msg_count_1d) as male_msg_count_wide,
            sum(video_call_init_count_1d) as video_init_count,
            sum(paid_video_call_count_1d) as paid_video_count,
            sum(paid_video_call_duration_1d) as paid_video_duration_sec,
            cast(sum(paid_video_call_amount_1d) as decimal(19, 4)) as paid_video_amount,
            sum(consume_coin_1d) as consume_coin_total
        from wide_base
        group by app_id
    ) t2
    inner join app_dim t3 on t2.app_id = t3.app_id
    left join (
        select
            t1.app_id,
            sum(case when t1.u_msg_cnt >= 1 then 1 else 0 end) as msg_male_uv,
            sum(t1.u_msg_cnt) as male_msg_count,
            sum(t1.u_ct99_cnt) as content_type_99_count,
            sum(t1.has_twoway) as two_way_chat_male_uv,
            sum(t1.active_pair_cnt) as active_chat_pair_count,
            sum(t1.twoway_pair_cnt) as two_way_chat_pair_count,
            sum(t1.has_daily20) as daily_20msg_twoway_male_uv,
            sum(t1.has_round10) as chat_round_10_active_male_uv,
            sum(t1.has_new_deep) as new_deep_chat_male_uv,
            sum(t1.has_active_deep) as active_deep_chat_male_uv,
            sum(case when t1.u_msg_cnt >= 30 then 1 else 0 end) as msg_ge30_male_uv,
            sum(case when t1.u_msg_cnt >= 36 then 1 else 0 end) as msg_ge36_male_uv,
            sum(case when t1.u_msg_cnt between 1 and 5 then 1 else 0 end) as msg_bucket_1_5_uv,
            sum(case when t1.u_msg_cnt between 6 and 15 then 1 else 0 end) as msg_bucket_6_15_uv,
            sum(case when t1.u_msg_cnt between 16 and 29 then 1 else 0 end) as msg_bucket_16_29_uv,
            sum(case when t1.u_msg_cnt between 30 and 35 then 1 else 0 end) as msg_bucket_30_35_uv,
            sum(case when t1.u_msg_cnt >= 36 then 1 else 0 end) as msg_bucket_36_plus_uv,
            sum(t1.dh_msg_cnt) as dh_male_msg_count,
            sum(t1.pwa_msg_cnt) as pwa_male_msg_count,
            sum(t1.breakthrough_pair_count) as breakthrough_pair_count,
            sum(t1.breakthrough_replied_pair_count) as breakthrough_replied_pair_count,
            sum(t1.pwa_new_deep_pair_count) as pwa_new_deep_pair_count,
            sum(t1.organic_pwa_new_deep_pair_count) as organic_pwa_new_deep_pair_count,
            sum(t1.human_replied_pair_count) as human_replied_pair_count,
            cast(percentile_approx(case when t1.u_msg_cnt >= 1 then t1.u_msg_cnt end, 0.5) as double) as male_msg_p50
        from (
            select
                t1.app_id,
                t1.male_id,
                sum(t1.m_cnt) as u_msg_cnt,
                sum(t1.ct99_cnt) as u_ct99_cnt,
                max(t1.is_twoway) as has_twoway,
                max(t1.is_daily20) as has_daily20,
                max(t1.is_round10) as has_round10,
                max(t1.is_new_deep) as has_new_deep,
                max(t1.is_active_deep) as has_active_deep,
                sum(case when t1.has_dh = 1 then t1.m_cnt else 0 end) as dh_msg_cnt,
                sum(case when t1.has_dh = 0 then t1.m_cnt else 0 end) as pwa_msg_cnt,
                sum(case when t1.m_cnt >= 1 then 1 else 0 end) as active_pair_cnt,
                sum(case when t1.is_twoway = 1 then 1 else 0 end) as twoway_pair_cnt,
                sum(case when t1.is_break = 1 then 1 else 0 end) as breakthrough_pair_count,
                sum(case when t1.is_break = 1 and t1.m_cnt >= 1 then 1 else 0 end) as breakthrough_replied_pair_count,
                sum(case when t1.is_new_deep = 1 and t1.has_dh = 0 then 1 else 0 end) as pwa_new_deep_pair_count,
                sum(case when t1.is_new_deep = 1 and t1.has_dh = 0 and t2.first_sender_role = 'real_male' then 1 else 0 end) as organic_pwa_new_deep_pair_count,
                sum(case when t1.m_cnt >= 1 and t1.human_rep_cnt >= 1 then 1 else 0 end) as human_replied_pair_count
            from pair_base t1
            left join (
                select
                    t1.chat_key,
                    t1.sender_role as first_sender_role
                from (
                    select
                        t.chat_key,
                        t.sender_role,
                        row_number() over(partition by t.chat_key order by t.sent_at asc, t.message_id asc) as rn
                    from (
                        select
                            concat('chat:', cast(least(cast(split(chat_id, ':')[1] as bigint), cast(split(chat_id, ':')[2] as bigint)) as string), ':', cast(greatest(cast(split(chat_id, ':')[1] as bigint), cast(split(chat_id, ':')[2] as bigint)) as string)) as chat_key,
                            sender_role,
                            sent_at,
                            message_id
                        from sitindw.dwd_sitin_message_hi t
                        where pt between '2026072200' and concat(to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), 4, 'dd'), 'yyyyMMdd'), '23')
                          and sent_at >= cast('2026-07-22 00:00:00' as timestamp)
                          and sent_at < cast(dateadd(to_date('${bizdate}', 'yyyyMMdd'), 1, 'dd') as timestamp)
                          and chat_id rlike '^chat:[0-9]+:[0-9]+$'
                          and content_type <> 99
                          and sender_role in ('real_male', 'female_host', 'dh')
                    ) t
                    inner join (
                        select chat_key
                        from pair_base
                        where is_new_deep = 1
                          and has_dh = 0
                    ) t2 on t.chat_key = t2.chat_key
                ) t1
                where rn = 1
            ) t2 on t1.chat_key = t2.chat_key
            where t1.male_id is not null
              and t1.app_id is not null
            group by t1.app_id, t1.male_id
        ) t1
        group by t1.app_id
    ) t4 on t2.app_id = t4.app_id
    left join (
        select
            t2.app_id,
            count(distinct t1.ssid) as dau_all,
            count(distinct case when coalesce(t3.is_us_flag, 1) = 1 then t1.ssid end) as dau_us
        from sitindw.dwd_byteplus_event_hi t1
        inner join byteplus_app t2 on t1.app_id = t2.byteplus_id
        left join (
            select
                app_id,
                ssid,
                max(case when is_us = true then 1 when is_us = false then 0 else null end) as is_us_flag
            from sitindw.dim_byteplus_user_profile_df
            where pt = max_pt('sitindw.dim_byteplus_user_profile_df')
            group by app_id, ssid
        ) t3 on t1.app_id = t3.app_id and t1.ssid = t3.ssid
        where t1.pt between concat('${bizdate}', '00') and concat('${bizdate}', '23')
          and t1.event = 'app_launch'
          and coalesce(t1.debug_flag, false) = false
          and coalesce(t1.staging_flag, false) = false
          and t1.ssid is not null
          and t1.ssid <> ''
        group by t2.app_id
    ) t5 on t2.app_id = t5.app_id
    left join (
        select
            t2.app_id,
            cast(sum(t1.amount) as decimal(19, 4)) as pay_amount,
            count(distinct t1.user_id) as pay_uv
        from sitindw.dwd_trade_payment_di t1
        inner join wide_base t2 on t1.user_id = cast(t2.user_id as bigint)
        where t1.pt = '${bizdate}'
          and t1.amount > 0
        group by t2.app_id
    ) t6 on t2.app_id = t6.app_id
    left join (
        select
            t2.app_id,
            sum(case when t1.call_duration between 0 and 1 then 1 else 0 end) as video_le1s_hangup_count,
            sum(case when t1.call_duration between 0 and 1 and t1.create_user_id = t1.male_user_id then 1 else 0 end) as video_le1s_hangup_male_init_count
        from sitindw.dwd_social_call_di t1
        inner join wide_base t2 on t1.male_user_id = cast(t2.user_id as bigint)
        where t1.pt = '${bizdate}'
          and t1.`status` = 'PAID'
          and t1.order_type = 'VIDEO_CALL'
          and t1.male_user_id is not null
        group by t2.app_id
    ) t7 on t2.app_id = t7.app_id
    left join (
        select
            app_id,
            cast(percentile_approx(human_reply_sec, 0.5) as double) as human_reply_sec_p50
        from pair_base
        where human_reply_sec is not null
          and app_id is not null
        group by app_id
    ) t8 on t2.app_id = t8.app_id
    left join (
        select
            t2.app_id,
            count(distinct cast(get_json_object(t1.params, '$.target_id') as bigint)) as exposed_real_female_uv
        from sitindw.dwd_byteplus_event_hi t1
        inner join byteplus_app t2 on t1.app_id = t2.byteplus_id
        inner join (
            select user_id
            from sitindw.dim_user_info_df
            where pt = max_pt('sitindw.dim_user_info_df')
              and cai_user_type = 'user'
        ) t3 on cast(get_json_object(t1.params, '$.target_id') as bigint) = t3.user_id
        where t1.pt between concat('${bizdate}', '00') and concat('${bizdate}', '23')
          and (t1.event rlike 'matchpage_card_show$' or t1.event rlike 'matchtab_target_show_card$')
          and coalesce(t1.debug_flag, false) = false
          and coalesce(t1.staging_flag, false) = false
          and t1.ssid is not null
          and t1.ssid <> ''
          and get_json_object(t1.params, '$.target_id') rlike '^[0-9]+$'
        group by t2.app_id
    ) t9 on t2.app_id = t9.app_id
) t1
group by t1.app_id with cube
;
