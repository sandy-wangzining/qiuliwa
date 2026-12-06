-- dws_male_profile_wide_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
-- 男端用户画像宽表  dws_male_profile_wide_df
-- 版本：v1  编制 2026-11-23，2026-11-24 增补付费视频指标、consume_coin_1d、msg_count_1d
-- 粒度：一行一个男用户（user_id），日更快照
-- 调度：随基础数仓工作流日调度（00:00 美西）
-- 调度参数：bizdate = $[yyyymmdd-1]
-- 目标分区：pt = '${bizdate}'（静态分区，单日覆盖）
-- 上游依赖：dim_user_info_df、dim_pub_app_df、dws_male_profile_df、
--           dwd_currency_flow_di、dwd_social_call_di、dwd_social_swipe_di、
--           dwd_social_user_swipe_di、dwd_sitin_message_hi
--********************************************************************--
-- 口径说明：
-- 1. 粒度与用户池：一行一个男用户；用户池取 sitindw.dim_user_info_df 的 pt='${bizdate}' 分区中
--    gender = 'male'、deleted_at 为空或注销日期晚于 ${bizdate}、user_id <> 0、
--    created_at 为 NULL 或注册日期不晚于 ${bizdate} 的用户；
--    并用 not in 排除女端 PWA 的 app_id 3、32、33、113（haven_pwa、savvy、savvy_android、
--    earningai_android），以后新增男端 App 不需要改 SQL。
-- 2. 基础画像：age、race、zip_code、longitude、latitude、profession、education、platform、
--    created_at、last_visit_time 取 dim_user_info_df；app_id 按 app_name 关联
--    sitindw.dim_pub_app_df 的 max_pt 分区反查（同 app_name 取最大 app_id），
--    未命中为 unknown；app_name 取 dim_user_info_df.app_name，未命中为 unknown。
-- 3. 关联小号与本人划卡曝光：relate_user_id_list、swipe_match_info 直接继承
--    sitindw.dws_male_profile_df 的 pt='${bizdate}' 分区，避免日更重复扫描近一年划卡明细
--    和设备自关联；swipe_match_info 只保留本人划卡曝光，不展开关联账号曝光；两列无记录时为 []。
-- 4. is_paid：继承 dws_male_profile_df 的 pt='${bizdate}' 分区终身标记；
--    该标记为 iOS 或 Android 内购任一为 1，否则为 0；本表不重算全历史支付。
-- 5. 窗口：当日 = ${bizdate}；近 7 日 = ${bizdate}-6 至 ${bizdate}；
--    近 30 日 = ${bizdate}-29 至 ${bizdate}；均含当天，按美东业务日。
-- 6. 消费：sitindw.dwd_currency_flow_di，只统计六类消费流水（文本、语音、视频消息、
--    礼物、超级喜欢、IG 交换），不含购买金币、签到、新用户奖励、退款等非消费类型；
--    金币数为 coin_value 原值，不换算美元。
-- 7. 消费结构占比：分子为对应类型 coin_value 合计，分母为六类消费 coin_value 合计；
--    分母为 0 时为 NULL。
-- 8. 通话：sitindw.dwd_social_call_di；call_amount 为 status = 'PAID' 的 amount 合计
--    （男方支付金额，不限定 order_type，含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单；
--    与历史 dws_male_profile_df 一致）；
--    video_call_init_count 为 order_type = 'VIDEO_CALL' 的订单数，
--    按 create_user_id（发起方）归集，不限制 status，统计发起行为；含 INIT/PAID/MISS_CALL，
--    排除 MOCK_VIDEO。该口径与历史 dws_male_profile_df、血缘备忘、视频侧指标体系一致（2026-11-24 确认）。
--    paid_video_call_count/amount/duration 为 status='PAID' 且 order_type='VIDEO_CALL' 且 amount > 0
--    且 call_duration > 0 的数/金额/时长，按 male_user_id 归集；即真实付费且真正接通的视频通话，
--    不含 0 秒空单和免费额度内 0 金额订单。
-- 9. 划卡与匹配：sitindw.dwd_social_swipe_di 按 male_user_id 统计划卡数与右滑率；
--    sitindw.dwd_social_user_swipe_di 按 swipe_user_id 统计 match_status = 1 或 2 的
--    target_user_id 去重数。
-- 10. 消息：sitindw.dwd_sitin_message_hi 按 from_user_id 统计 sender_role = 'real_male'
--     的消息数，含 content_type = 99 的控制信令（与 dws_male_profile_df 一致）；
--     pt 为 created_at 美东小时，业务窗口按 sent_at 美东日，pt 上界放宽 4 天兜晚入库。
-- 11. 空值：用户无对应窗口行为时，计数与金额输出 0，均值、标准差、比率、
--     最近消费时间与距今天数输出 NULL；last_consume_time 只在近 30 日内取最大值。
--     offline_days、consume_recency_days 以 bizdate 为基准（to_date('${bizdate}', 'yyyyMMdd')），
--     按天取整，最小 0。
--     last_consume_at 已被 created_at <= bizdate 限制，不会超过 bizdate；last_visit_time 来自快照，可能晚于 bizdate，
--     offline_days 差值小于 0 时取 0。
-- 12. 复购：1 日按当日消费笔数大于等于 2；7 日、30 日按窗口内有消费天数大于等于 2
--     （与 dws_male_profile_df 一致）。飞书页签备注的“DISTINCT 消费日期 >= 2”对 1 日窗口不适用，
--     1 日只能按当日笔数判断。
-- 13. 比率分母为 0 时输出 NULL；金额 decimal(19,4)，比率 double。
-- 14. T+1 快照：dim_user_info_df、dws_male_profile_df 取 pt='${bizdate}'，保证用户池和画像继承与统计日一致；
--     dim_pub_app_df 取 max_pt，App 映射用最新可用维表，避免 bizdate 分区未就绪导致 app_id 全 unknown。
--     节点依赖必须保证前两张表的 T-1 分区已就绪；分区缺失时任务应告警而不是回退到 T 日数据。
--     deleted_at 用注销日期 > ${bizdate} 判断，保留 bizdate 之后注销的用户。
-- 15. 时区：created_at、deleted_at、last_visit_time 是美东墙钟字符串，cast 成 DATETIME 后 to_char 保持墙钟；
--     DATETIME 不支持三参数 to_char，不需要也不能再加 America/New_York；sent_at 是 TIMESTAMP，
--     to_char 显式带 America/New_York。last_visit_time 在 dim_user_info_df 是 STRING，
--     格式 yyyy-MM-dd HH:mi:ss，可直接 to_date 解析；dws_user_profile_df.sql 注释里的“源字段为 timestamp”指上游源字段。
--********************************************************************--

create table if not exists dws_male_profile_wide_df
(
    user_id                      string         comment '男端用户 ID（dim_user_info_df.user_id，字符串）',
    app_id                       string         comment 'App 码值（dim_pub_app_df 按 app_name 反查，未命中为 unknown）',
    app_name                     string         comment 'App 名称（dim_user_info_df.app_name，未命中为 unknown）',
    platform                     string         comment '客户端平台：ios、android、pc、unknown（dim_user_info_df.platform）',
    register_date                string         comment '注册日期，美东 yyyyMMdd（dim_user_info_df.created_at）',
    is_new_user                  int            comment '是否新用户：注册日期等于统计日期为 1，否则为 0',
    age                          bigint         comment '年龄',
    race                         string         comment '种族名称：white、black、hispanic、asian、non_black、brown、unknown',
    zip_code                     string         comment '邮政编码',
    longitude                    string         comment '经度；unknown 表示缺失',
    latitude                     string         comment '纬度；unknown 表示缺失',
    profession                   string         comment '职业',
    education                    string         comment '教育信息',
    offline_days                 bigint         comment '离线天数：bizdate 减 last_visit_time，按天取整，最小 0',
    is_paid                      int            comment '是否付费：iOS 或 Android 内购任一为 1，否则为 0；继承 dws_male_profile_df 终身标记',
    relate_user_id_list          string         comment '同 device_id 或 bd_did 的其他 user_id 数组：方括号包裹、英文逗号分隔、字符串升序、不含自己；无关联为 []',
    swipe_match_info             string         comment '近一年本人划卡曝光 JSON 数组：[{target_user_id,target_type,show_at}]；继承 dws_male_profile_df',
    consume_coin_1d              bigint         comment '当日消费金币',
    consume_coin_7d              bigint         comment '近 7 日消费金币',
    consume_coin_30d             bigint         comment '近 30 日消费金币',
    consume_count_1d             bigint         comment '当日消费笔数',
    consume_count_7d             bigint         comment '近 7 日消费笔数',
    consume_count_30d            bigint         comment '近 30 日消费笔数',
    consume_avg_coin_1d          decimal(19,4)  comment '当日单笔消费均值，金币',
    consume_avg_coin_7d          decimal(19,4)  comment '近 7 日单笔消费均值，金币',
    consume_avg_coin_30d         decimal(19,4)  comment '近 30 日单笔消费均值，金币',
    consume_std_coin_1d          decimal(19,4)  comment '当日消费金额标准差，金币',
    consume_std_coin_7d          decimal(19,4)  comment '近 7 日消费金额标准差，金币',
    consume_std_coin_30d         decimal(19,4)  comment '近 30 日消费金额标准差，金币',
    consume_coin_cv_1d           double         comment '当日消费金额变异系数：标准差除以均值',
    consume_coin_cv_7d           double         comment '近 7 日消费金额变异系数：标准差除以均值',
    consume_coin_cv_30d          double         comment '近 30 日消费金额变异系数：标准差除以均值',
    consume_day_count_1d         bigint         comment '当日有消费的天数（0 或 1）',
    consume_day_count_7d         bigint         comment '近 7 日有消费的天数',
    consume_day_count_30d        bigint         comment '近 30 日有消费的天数',
    last_consume_time            string         comment '最近一次消费时间，美东 yyyy-MM-dd HH:mi:ss；近 30 日无消费为空',
    consume_recency_days         bigint         comment '距最近一次消费的天数：bizdate 减 last_consume_time，按天取整，最小 0；近 30 日无消费为空',
    is_repurchase_1d             int            comment '当日是否复购：当日消费笔数大于等于 2 为 1（不是有消费天数）',
    is_repurchase_7d             int            comment '近 7 日是否复购：近 7 日有消费天数大于等于 2 为 1',
    is_repurchase_30d            int            comment '近 30 日是否复购：近 30 日有消费天数大于等于 2 为 1',
    msg_text_coin_rate_1d        double         comment '当日文本消息金币占比',
    msg_text_coin_rate_7d        double         comment '近 7 日文本消息金币占比',
    msg_text_coin_rate_30d       double         comment '近 30 日文本消息金币占比',
    msg_audio_coin_rate_1d       double         comment '当日语音消息金币占比',
    msg_audio_coin_rate_7d       double         comment '近 7 日语音消息金币占比',
    msg_audio_coin_rate_30d      double         comment '近 30 日语音消息金币占比',
    msg_video_coin_rate_1d       double         comment '当日视频消息金币占比',
    msg_video_coin_rate_7d       double         comment '近 7 日视频消息金币占比',
    msg_video_coin_rate_30d      double         comment '近 30 日视频消息金币占比',
    gift_coin_rate_1d            double         comment '当日礼物金币占比',
    gift_coin_rate_7d            double         comment '近 7 日礼物金币占比',
    gift_coin_rate_30d           double         comment '近 30 日礼物金币占比',
    super_like_coin_rate_1d      double         comment '当日超级喜欢金币占比',
    super_like_coin_rate_7d      double         comment '近 7 日超级喜欢金币占比',
    super_like_coin_rate_30d     double         comment '近 30 日超级喜欢金币占比',
    ins_exchange_coin_rate_1d    double         comment '当日 IG 交换金币占比',
    ins_exchange_coin_rate_7d    double         comment '近 7 日 IG 交换金币占比',
    ins_exchange_coin_rate_30d   double         comment '近 30 日 IG 交换金币占比',
    call_amount_1d               decimal(19,4)  comment '当日付费通话金额，美元；amount 为男方支付金额；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_1d',
    call_amount_7d               decimal(19,4)  comment '近 7 日付费通话金额，美元；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_7d',
    call_amount_30d              decimal(19,4)  comment '近 30 日付费通话金额，美元；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_30d',
    video_call_init_count_1d     bigint         comment '当日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id）',
    video_call_init_count_7d     bigint         comment '近 7 日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id）',
    video_call_init_count_30d    bigint         comment '近 30 日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id）',
    paid_video_call_count_1d     bigint         comment '当日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单',
    paid_video_call_count_7d     bigint         comment '近 7 日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单',
    paid_video_call_count_30d    bigint         comment '近 30 日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单',
    paid_video_call_amount_1d    decimal(19,4)  comment '当日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 amount 合计',
    paid_video_call_amount_7d    decimal(19,4)  comment '近 7 日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 amount 合计',
    paid_video_call_amount_30d   decimal(19,4)  comment '近 30 日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 amount 合计',
    paid_video_call_duration_1d  bigint         comment '当日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 call_duration 合计',
    paid_video_call_duration_7d  bigint         comment '近 7 日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 call_duration 合计',
    paid_video_call_duration_30d bigint         comment '近 30 日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 call_duration 合计',
    swipe_count_1d               bigint         comment '当日划卡数（右滑加左滑）',
    swipe_count_7d               bigint         comment '近 7 日划卡数（右滑加左滑）',
    swipe_count_30d              bigint         comment '近 30 日划卡数（右滑加左滑）',
    right_swipe_rate_1d          double         comment '当日右滑率：右滑次数除以划卡数，分母为 0 时为 NULL',
    right_swipe_rate_7d          double         comment '近 7 日右滑率：右滑次数除以划卡数，分母为 0 时为 NULL',
    right_swipe_rate_30d         double         comment '近 30 日右滑率：右滑次数除以划卡数，分母为 0 时为 NULL',
    match_count_1d               bigint         comment '当日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数',
    match_count_7d               bigint         comment '近 7 日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数',
    match_count_30d              bigint         comment '近 30 日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数',
    msg_count_1d                 bigint         comment '当日发消息数（sender_role = real_male，含控制信令）',
    msg_count_7d                 bigint         comment '近 7 日发消息数（sender_role = real_male，含控制信令）',
    msg_count_30d                bigint         comment '近 30 日发消息数（sender_role = real_male，含控制信令）'
)
comment '男端用户画像宽表：一行一个男用户，覆盖基础画像与近 1/7/30 日消费、通话、划卡、匹配、消息指标'
partitioned by (pt string comment '快照日期 yyyyMMdd（美东）')
stored as aliorc
lifecycle 36500;

with call_base as (
    select
        male_user_id,
        create_user_id,
        order_type,
        `status`,
        amount,
        call_duration,
        pt
    from sitindw.dwd_social_call_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
)

insert overwrite table dws_male_profile_wide_df partition (pt = '${bizdate}')
select
    t1.user_id,
    coalesce(t2.app_id, 'unknown') as app_id,
    t1.app_name,
    t1.platform,
    t1.register_date,
    t1.is_new_user,
    t1.age,
    t1.race,
    t1.zip_code,
    t1.longitude,
    t1.latitude,
    t1.profession,
    t1.education,
    t1.offline_days,
    coalesce(t3.is_paid, 0) as is_paid,
    coalesce(t3.relate_user_id_list, '[]') as relate_user_id_list,
    coalesce(t3.swipe_match_info, '[]') as swipe_match_info,
    coalesce(t4.consume_coin_1d, 0) as consume_coin_1d,
    coalesce(t4.consume_coin_7d, 0) as consume_coin_7d,
    coalesce(t4.consume_coin_30d, 0) as consume_coin_30d,
    coalesce(t4.consume_count_1d, 0) as consume_count_1d,
    coalesce(t4.consume_count_7d, 0) as consume_count_7d,
    coalesce(t4.consume_count_30d, 0) as consume_count_30d,
    t4.consume_avg_coin_1d,
    t4.consume_avg_coin_7d,
    t4.consume_avg_coin_30d,
    t4.consume_std_coin_1d,
    t4.consume_std_coin_7d,
    t4.consume_std_coin_30d,
    case when t4.consume_avg_coin_1d > 0 then cast(t4.consume_std_coin_1d as double) / cast(t4.consume_avg_coin_1d as double) else cast(null as double) end as consume_coin_cv_1d,
    case when t4.consume_avg_coin_7d > 0 then cast(t4.consume_std_coin_7d as double) / cast(t4.consume_avg_coin_7d as double) else cast(null as double) end as consume_coin_cv_7d,
    case when t4.consume_avg_coin_30d > 0 then cast(t4.consume_std_coin_30d as double) / cast(t4.consume_avg_coin_30d as double) else cast(null as double) end as consume_coin_cv_30d,
    coalesce(t4.consume_day_count_1d, 0) as consume_day_count_1d,
    coalesce(t4.consume_day_count_7d, 0) as consume_day_count_7d,
    coalesce(t4.consume_day_count_30d, 0) as consume_day_count_30d,
    to_char(t4.last_consume_at, 'yyyy-MM-dd HH:mi:ss') as last_consume_time,
    case when t4.last_consume_at is null then cast(null as bigint)
         else case when datediff(to_date('${bizdate}', 'yyyyMMdd'), t4.last_consume_at, 'dd') < 0 then 0
                   else datediff(to_date('${bizdate}', 'yyyyMMdd'), t4.last_consume_at, 'dd')
              end
    end as consume_recency_days,
    case when coalesce(t4.consume_count_1d, 0) >= 2 then 1 else 0 end as is_repurchase_1d,
    case when coalesce(t4.consume_day_count_7d, 0) >= 2 then 1 else 0 end as is_repurchase_7d,
    case when coalesce(t4.consume_day_count_30d, 0) >= 2 then 1 else 0 end as is_repurchase_30d,
    case when t4.consume_coin_1d > 0 then cast(t4.text_1d as double) / t4.consume_coin_1d else cast(null as double) end as msg_text_coin_rate_1d,
    case when t4.consume_coin_7d > 0 then cast(t4.text_7d as double) / t4.consume_coin_7d else cast(null as double) end as msg_text_coin_rate_7d,
    case when t4.consume_coin_30d > 0 then cast(t4.text_30d as double) / t4.consume_coin_30d else cast(null as double) end as msg_text_coin_rate_30d,
    case when t4.consume_coin_1d > 0 then cast(t4.audio_1d as double) / t4.consume_coin_1d else cast(null as double) end as msg_audio_coin_rate_1d,
    case when t4.consume_coin_7d > 0 then cast(t4.audio_7d as double) / t4.consume_coin_7d else cast(null as double) end as msg_audio_coin_rate_7d,
    case when t4.consume_coin_30d > 0 then cast(t4.audio_30d as double) / t4.consume_coin_30d else cast(null as double) end as msg_audio_coin_rate_30d,
    case when t4.consume_coin_1d > 0 then cast(t4.video_1d as double) / t4.consume_coin_1d else cast(null as double) end as msg_video_coin_rate_1d,
    case when t4.consume_coin_7d > 0 then cast(t4.video_7d as double) / t4.consume_coin_7d else cast(null as double) end as msg_video_coin_rate_7d,
    case when t4.consume_coin_30d > 0 then cast(t4.video_30d as double) / t4.consume_coin_30d else cast(null as double) end as msg_video_coin_rate_30d,
    case when t4.consume_coin_1d > 0 then cast(t4.gift_1d as double) / t4.consume_coin_1d else cast(null as double) end as gift_coin_rate_1d,
    case when t4.consume_coin_7d > 0 then cast(t4.gift_7d as double) / t4.consume_coin_7d else cast(null as double) end as gift_coin_rate_7d,
    case when t4.consume_coin_30d > 0 then cast(t4.gift_30d as double) / t4.consume_coin_30d else cast(null as double) end as gift_coin_rate_30d,
    case when t4.consume_coin_1d > 0 then cast(t4.super_like_1d as double) / t4.consume_coin_1d else cast(null as double) end as super_like_coin_rate_1d,
    case when t4.consume_coin_7d > 0 then cast(t4.super_like_7d as double) / t4.consume_coin_7d else cast(null as double) end as super_like_coin_rate_7d,
    case when t4.consume_coin_30d > 0 then cast(t4.super_like_30d as double) / t4.consume_coin_30d else cast(null as double) end as super_like_coin_rate_30d,
    case when t4.consume_coin_1d > 0 then cast(t4.ins_exchange_1d as double) / t4.consume_coin_1d else cast(null as double) end as ins_exchange_coin_rate_1d,
    case when t4.consume_coin_7d > 0 then cast(t4.ins_exchange_7d as double) / t4.consume_coin_7d else cast(null as double) end as ins_exchange_coin_rate_7d,
    case when t4.consume_coin_30d > 0 then cast(t4.ins_exchange_30d as double) / t4.consume_coin_30d else cast(null as double) end as ins_exchange_coin_rate_30d,
    coalesce(t5.call_amount_1d, cast(0 as decimal(19,4))) as call_amount_1d,
    coalesce(t5.call_amount_7d, cast(0 as decimal(19,4))) as call_amount_7d,
    coalesce(t5.call_amount_30d, cast(0 as decimal(19,4))) as call_amount_30d,
    coalesce(t6.video_call_init_count_1d, 0) as video_call_init_count_1d,
    coalesce(t6.video_call_init_count_7d, 0) as video_call_init_count_7d,
    coalesce(t6.video_call_init_count_30d, 0) as video_call_init_count_30d,
    coalesce(t5.paid_video_call_count_1d, 0) as paid_video_call_count_1d,
    coalesce(t5.paid_video_call_count_7d, 0) as paid_video_call_count_7d,
    coalesce(t5.paid_video_call_count_30d, 0) as paid_video_call_count_30d,
    coalesce(t5.paid_video_call_amount_1d, cast(0 as decimal(19,4))) as paid_video_call_amount_1d,
    coalesce(t5.paid_video_call_amount_7d, cast(0 as decimal(19,4))) as paid_video_call_amount_7d,
    coalesce(t5.paid_video_call_amount_30d, cast(0 as decimal(19,4))) as paid_video_call_amount_30d,
    coalesce(t5.paid_video_call_duration_1d, 0) as paid_video_call_duration_1d,
    coalesce(t5.paid_video_call_duration_7d, 0) as paid_video_call_duration_7d,
    coalesce(t5.paid_video_call_duration_30d, 0) as paid_video_call_duration_30d,
    coalesce(t7.swipe_count_1d, 0) as swipe_count_1d,
    coalesce(t7.swipe_count_7d, 0) as swipe_count_7d,
    coalesce(t7.swipe_count_30d, 0) as swipe_count_30d,
    t7.right_swipe_rate_1d,
    t7.right_swipe_rate_7d,
    t7.right_swipe_rate_30d,
    coalesce(t8.match_count_1d, 0) as match_count_1d,
    coalesce(t8.match_count_7d, 0) as match_count_7d,
    coalesce(t8.match_count_30d, 0) as match_count_30d,
    coalesce(t9.msg_count_1d, 0) as msg_count_1d,
    coalesce(t9.msg_count_7d, 0) as msg_count_7d,
    coalesce(t9.msg_count_30d, 0) as msg_count_30d
from
    (
        select
            cast(user_id as string) as user_id,
            coalesce(app_name, 'unknown') as app_name,
            coalesce(platform, 'unknown') as platform,
            case when created_at is null or trim(created_at) = '' then cast(null as string) else to_char(cast(created_at as datetime), 'yyyyMMdd') end as register_date,
            case when created_at is null or trim(created_at) = '' then 0 when to_char(cast(created_at as datetime), 'yyyyMMdd') = '${bizdate}' then 1 else 0 end as is_new_user,
            age,
            race,
            zip_code,
            longitude,
            latitude,
            profession,
            education,
            case when last_visit_time is null or trim(last_visit_time) = '' then cast(null as bigint)
                 else case when datediff(to_date('${bizdate}', 'yyyyMMdd'), to_date(last_visit_time, 'yyyy-MM-dd HH:mi:ss'), 'dd') < 0 then 0
                           else datediff(to_date('${bizdate}', 'yyyyMMdd'), to_date(last_visit_time, 'yyyy-MM-dd HH:mi:ss'), 'dd')
                      end
            end as offline_days
        from sitindw.dim_user_info_df
        where pt = '${bizdate}'
          and gender = 'male'
          and (deleted_at is null or trim(deleted_at) = '' or to_char(cast(deleted_at as datetime), 'yyyyMMdd') > '${bizdate}')
          and user_id <> 0
          and (created_at is null or to_char(cast(created_at as datetime), 'yyyyMMdd') <= '${bizdate}')
    ) t1
    left join
    (
        select
            app_name,
            cast(max(app_id) as string) as app_id
        from sitindw.dim_pub_app_df
        where pt = max_pt('sitindw.dim_pub_app_df')
          and app_name is not null
          and app_name <> ''
        group by app_name
    ) t2 on t1.app_name = t2.app_name
    left join
    (
        select
            user_id,
            relate_user_id_list,
            swipe_match_info,
            is_paid
        from sitindw.dws_male_profile_df
        where pt = '${bizdate}'
    ) t3 on t1.user_id = t3.user_id
    left join
    (
        select
            cast(from_user_id as string) as user_id,
            sum(case when pt = '${bizdate}' then coin_value else 0 end) as consume_coin_1d,
            sum(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then coin_value else 0 end) as consume_coin_7d,
            sum(coin_value) as consume_coin_30d,
            sum(case when pt = '${bizdate}' then 1 else 0 end) as consume_count_1d,
            sum(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then 1 else 0 end) as consume_count_7d,
            count(1) as consume_count_30d,
            cast(avg(case when pt = '${bizdate}' then cast(coin_value as double) end) as decimal(19,4)) as consume_avg_coin_1d,
            cast(avg(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then cast(coin_value as double) end) as decimal(19,4)) as consume_avg_coin_7d,
            cast(avg(cast(coin_value as double)) as decimal(19,4)) as consume_avg_coin_30d,
            cast(stddev(case when pt = '${bizdate}' then cast(coin_value as double) end) as decimal(19,4)) as consume_std_coin_1d,
            cast(stddev(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then cast(coin_value as double) end) as decimal(19,4)) as consume_std_coin_7d,
            cast(stddev(cast(coin_value as double)) as decimal(19,4)) as consume_std_coin_30d,
            count(distinct case when pt = '${bizdate}' then to_char(cast(created_at as datetime), 'yyyyMMdd') end) as consume_day_count_1d,
            count(distinct case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then to_char(cast(created_at as datetime), 'yyyyMMdd') end) as consume_day_count_7d,
            count(distinct to_char(cast(created_at as datetime), 'yyyyMMdd')) as consume_day_count_30d,
            max(cast(created_at as datetime)) as last_consume_at,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_TEXT' and pt = '${bizdate}' then coin_value else 0 end) as text_1d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_TEXT' and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then coin_value else 0 end) as text_7d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_TEXT' then coin_value else 0 end) as text_30d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_AUDIO' and pt = '${bizdate}' then coin_value else 0 end) as audio_1d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_AUDIO' and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then coin_value else 0 end) as audio_7d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_AUDIO' then coin_value else 0 end) as audio_30d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_VIDEO' and pt = '${bizdate}' then coin_value else 0 end) as video_1d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_VIDEO' and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then coin_value else 0 end) as video_7d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_VIDEO' then coin_value else 0 end) as video_30d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_SEND_GIFT' and pt = '${bizdate}' then coin_value else 0 end) as gift_1d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_SEND_GIFT' and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then coin_value else 0 end) as gift_7d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_SEND_GIFT' then coin_value else 0 end) as gift_30d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_SUPER_LIKE' and pt = '${bizdate}' then coin_value else 0 end) as super_like_1d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_SUPER_LIKE' and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then coin_value else 0 end) as super_like_7d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_SUPER_LIKE' then coin_value else 0 end) as super_like_30d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_INS_EXCHANGE_COST' and pt = '${bizdate}' then coin_value else 0 end) as ins_exchange_1d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_INS_EXCHANGE_COST' and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then coin_value else 0 end) as ins_exchange_7d,
            sum(case when `type` = 'USER_COIN_CHANGE_TYPE_USER_INS_EXCHANGE_COST' then coin_value else 0 end) as ins_exchange_30d
        from sitindw.dwd_currency_flow_di
        where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
          and from_user_id is not null
          and (`type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_TEXT'
            or `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_AUDIO'
            or `type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_VIDEO'
            or `type` = 'USER_COIN_CHANGE_TYPE_SEND_GIFT'
            or `type` = 'USER_COIN_CHANGE_TYPE_USER_SUPER_LIKE'
            or `type` = 'USER_COIN_CHANGE_TYPE_USER_INS_EXCHANGE_COST')
          and to_char(cast(created_at as datetime), 'yyyyMMdd') >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd')
          and to_char(cast(created_at as datetime), 'yyyyMMdd') <= '${bizdate}'
        group by from_user_id
    ) t4 on t1.user_id = t4.user_id
    left join
    (
        select
            cast(male_user_id as string) as user_id,
            cast(sum(case when pt = '${bizdate}' and `status` = 'PAID' then amount else 0 end) as decimal(19,4)) as call_amount_1d,
            cast(sum(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') and `status` = 'PAID' then amount else 0 end) as decimal(19,4)) as call_amount_7d,
            cast(sum(case when `status` = 'PAID' then amount else 0 end) as decimal(19,4)) as call_amount_30d,
            sum(case when pt = '${bizdate}' and order_type = 'VIDEO_CALL' and `status` = 'PAID' and amount > 0 and call_duration > 0 then 1 else 0 end) as paid_video_call_count_1d,
            sum(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') and order_type = 'VIDEO_CALL' and `status` = 'PAID' and amount > 0 and call_duration > 0 then 1 else 0 end) as paid_video_call_count_7d,
            sum(case when order_type = 'VIDEO_CALL' and `status` = 'PAID' and amount > 0 and call_duration > 0 then 1 else 0 end) as paid_video_call_count_30d,
            cast(sum(case when pt = '${bizdate}' and order_type = 'VIDEO_CALL' and `status` = 'PAID' and amount > 0 and call_duration > 0 then amount else 0 end) as decimal(19,4)) as paid_video_call_amount_1d,
            cast(sum(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') and order_type = 'VIDEO_CALL' and `status` = 'PAID' and amount > 0 and call_duration > 0 then amount else 0 end) as decimal(19,4)) as paid_video_call_amount_7d,
            cast(sum(case when order_type = 'VIDEO_CALL' and `status` = 'PAID' and amount > 0 and call_duration > 0 then amount else 0 end) as decimal(19,4)) as paid_video_call_amount_30d,
            sum(case when pt = '${bizdate}' and order_type = 'VIDEO_CALL' and `status` = 'PAID' and amount > 0 and call_duration > 0 then call_duration else 0 end) as paid_video_call_duration_1d,
            sum(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') and order_type = 'VIDEO_CALL' and `status` = 'PAID' and amount > 0 and call_duration > 0 then call_duration else 0 end) as paid_video_call_duration_7d,
            sum(case when order_type = 'VIDEO_CALL' and `status` = 'PAID' and amount > 0 and call_duration > 0 then call_duration else 0 end) as paid_video_call_duration_30d
        from call_base
        where male_user_id is not null
        group by male_user_id
    ) t5 on t1.user_id = t5.user_id
    left join
    (
        select
            cast(create_user_id as string) as user_id,
            count(case when pt = '${bizdate}' then 1 end) as video_call_init_count_1d,
            count(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then 1 end) as video_call_init_count_7d,
            count(1) as video_call_init_count_30d
        from call_base
        where order_type = 'VIDEO_CALL'
          and create_user_id is not null
        group by create_user_id
    ) t6 on t1.user_id = t6.user_id
    left join
    (
        select
            cast(male_user_id as string) as user_id,
            count(case when pt = '${bizdate}' then 1 end) as swipe_count_1d,
            count(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then 1 end) as swipe_count_7d,
            count(1) as swipe_count_30d,
            cast(sum(case when pt = '${bizdate}' and is_like = true then 1 else 0 end) as double) / nullif(count(case when pt = '${bizdate}' then 1 end), 0) as right_swipe_rate_1d,
            cast(sum(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') and is_like = true then 1 else 0 end) as double) / nullif(count(case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then 1 end), 0) as right_swipe_rate_7d,
            cast(sum(case when is_like = true then 1 else 0 end) as double) / nullif(count(1), 0) as right_swipe_rate_30d
        from sitindw.dwd_social_swipe_di
        where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
          and male_user_id is not null
        group by male_user_id
    ) t7 on t1.user_id = t7.user_id
    left join
    (
        select
            cast(swipe_user_id as string) as user_id,
            count(distinct case when pt = '${bizdate}' then target_user_id end) as match_count_1d,
            count(distinct case when pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then target_user_id end) as match_count_7d,
            count(distinct target_user_id) as match_count_30d
        from sitindw.dwd_social_user_swipe_di
        where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
          and (match_status = 1 or match_status = 2)
          and swipe_user_id is not null
          and target_user_id is not null
        group by swipe_user_id
    ) t8 on t1.user_id = t8.user_id
    left join
    (
        select
            cast(from_user_id as string) as user_id,
            count(case when to_char(sent_at, 'yyyyMMdd', 'America/New_York') = '${bizdate}' then 1 end) as msg_count_1d,
            count(case when to_char(sent_at, 'yyyyMMdd', 'America/New_York') >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then 1 end) as msg_count_7d,
            count(1) as msg_count_30d
        from sitindw.dwd_sitin_message_hi
        where pt between concat(to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd'), '00') and concat(to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), 4, 'dd'), 'yyyyMMdd'), '23')
          and sender_role = 'real_male'
          and sent_at is not null
          and to_char(sent_at, 'yyyyMMdd', 'America/New_York') >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd')
          and to_char(sent_at, 'yyyyMMdd', 'America/New_York') <= '${bizdate}'
          and from_user_id is not null
        group by from_user_id
    ) t9 on t1.user_id = t9.user_id
-- 反向排除女端 PWA：app_id 3、32、33、113 对应 haven_pwa、savvy、savvy_android、earningai_android；
-- 用 not in 而不是白名单，以后新增男端 App 不需要改 SQL
where coalesce(t2.app_id, 'unknown') not in ('3', '32', '33', '113');
