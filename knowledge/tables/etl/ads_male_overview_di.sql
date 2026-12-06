-- ads_male_overview_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：男端业务指标与留存看板日报，动态重写 bizdate-7 至 bizdate 共 8 个分区（含 bizdate，覆盖 D7 观察窗口）。
--    埋点事件取 sitindw.dwd_byteplus_event_hi（分区 pt 为美东事件小时 yyyyMMddHH，按前 8 位归日）；
--    用户画像取 sitindw.dim_byteplus_user_profile_df 最新分区（max_pt，当前值口径），按 is_us = true 筛美国用户，画像缺失的用户按新用户计入；
--    app_name 统一取 dim_pub_app_df 的 app_name（按 byteplus_id 关联）；事件 app_name 不再使用，dim 缺失的 app_id 不进入本表。
-- 2. App 范围：BytePlus 全部男端 App，不限制 app_id；排除 app_id = 653834（女端 PWA），
--    并排除 app_package 以 test. 开头的测试包（当前主要为 test.notification.app），避免测试数据抬高 DAU；
--    app_name 取 8 天窗口内 DWD 出现的全部男端 App；当天实际有数据的 App × user_type（新用户/老用户/ALL）维度输出，
--    无数据的组合不输出行。
-- 3. 用户范围：ssid（BytePlus DataFinder 用户 ID）作为用户键；画像存在时只保留 is_us = true 的美国用户，
--    is_us = false 或 is_us 为 NULL（画像缺国家）的用户不进入本表；
--    画像缺失（最新画像分区中查不到该 (app_id, ssid)）的用户按新用户计入，并默认视为美国用户；
--    画像取最新分区；画像缺失的兜底为临时口径，画像落地后由后续日跑重写窗口自动修正。
-- 4. 新老用户：按参考 SQL 的 is_new 口径——first_event_day 为空、first_event_day 大于等于业务日，均归「新用户」；
--    画像缺失的用户取不到 first_event_day（为空），按「新用户」计入并默认视为美国用户；
--    first_event_day 早于业务日归「老用户」。first_event_time 为首次事件日代理注册日（BytePlus 无统一注册事件，
--    Android 的 header_custom.register_time 不覆盖 iOS，故不采用）。
--    注意：事件的 user_id 是业务雪花 ID（服务端事件为空，且与 dim_user_info_df.user_id 不是同一 ID），
--    user_unique_id 是应用账号（= profile user_unique_id/uid = dim_user_info_df.user_id）；
--    参考 SQL 与 BytePlus DataFinder 的 event_users/DAU 均按 ssid 去重，本表用户键统一用 ssid。
-- 5. 业务指标：dau = app_launch 去重 ssid；ARPU = server_payment_success（isTest 非 true）的 amount_usd 合计 ÷ dau；
--    付费率 = 当日有 server_payment_success（isTest 非 true）的去重 ssid ÷ dau；
--    使用时长 = app_terminate 的 session_duration 合计，单次 session >10800 秒（3 小时）剔除；
--    10 分钟以上用户 = 剔除 >10800 秒单次 session 后，当日累计 session_duration ≥ 600 秒的去重 ssid，
--    30 分钟以上用户 = 剔除 >10800 秒单次 session 后，当日累计 session_duration ≥ 1800 秒的去重 ssid；
--    收消息 = iOS 的 *_receive_message_from_user_inchat、Android 的 g_receive_message_from_user；
--    无上述事件的 App 回退到通用 *_receive_message_from_user；发消息 = 客户端 *_send_message_to_user；
--    视频渗透用户 = *_call_end 且 0 < call_duration <= 3600 的去重 ssid；视频时长 = 同口径 call_duration 合计（单次上限 3600 秒）；
--    语音消息 = 收消息事件 message_type='voice'（按 PRD）；
--    击穿：老 App（24 个 app_id）沿用 *_chat_list_new_added 且 source='pity_random_v2'，事件名含 android、ios 的变体不参与；
--    其余 App 只认 g_chat_list_new_added 且 source='pity_random_v2'；
--    击穿 pair = 当日 (ssid, target_id) 去重，
--    target_id 取 params.target_id、params.other_user_id、params.receiver_user_id 中第一个非空值，
--    三者为空的事件仍计入击穿用户数与击穿次数、但不计入击穿 pair；
--    击穿回复 = 同一 (ssid, target_id) 当日存在客户端 *_send_message_to_user（receiver_user_id = target_id）；
--    发消息 ≥10/30 条用户 = 当日累计发送条数 ≥10/30 的去重 ssid；
--    人均使用时长分母为 dau；人均收消息数、人均发消息数、人均视频时长、人均击穿次数分母分别为收消息用户数、
--    发消息用户数、视频用户数、击穿用户数；击穿回复率分母为击穿 pair 数。
-- 6. 追发、小时舔狗：业务口径待确认，本表暂不产出，人数与比率输出 NULL；
--    天级舔狗 = 当日有 app_launch 且收到 ≥1 条击穿消息（老 App 按 *_chat_list_new_added 排除 android/ios，其他 App 按 g_chat_list_new_added）的去重 ssid 数，发送方不限；
--    day_dog_rate = day_dog_uv ÷ 本行 dau。
-- 7. 输出粒度：业务日 pt × app_name × user_type；app_name 含全部男端 App 和 ALL 全部（ALL 行为跨 App 求和、不去重，
--    同一用户活跃于多个 App 会在 ALL 行重复计数）；user_type 含 新用户、老用户、ALL 全部（group by ... with cube）；
--    当天实际有数据的 app_name × user_type 维度输出，无数据的组合不输出行；
--    新用户行的 dau 即新用户 cohort 人数，老用户行的 dau 即老用户 cohort 人数，ALL 行的 dau 为全部活跃用户数，
--    分别作为对应留存率的分母。
-- 8. 留存：新用户 cohort = 首次事件日为空（含画像缺失）或首次事件日不早于 pt（含等于）、且当日有 app_launch 的用户；
--    老用户 cohort = 首次事件日早于 pt、且当日有 app_launch 的用户；ALL cohort = 当日全部活跃用户；
--    Dk = cohort 用户中 pt+k 当天有 app_launch 的去重 ssid 数（k = 1、3、7）；留存率 = Dk 人数 ÷ 本行 dau；
--    cohort 日 + k 尚未到达（未观察）时人数与比率输出 NULL；
--    8 个分区中 bizdate-7 的 D7 可观察，最新一天（bizdate）的 D1/D3/D7 均输出 NULL；app_name = ALL 的留存行为跨 App 求和、不去重。
-- 9. 比率分母为 0 时输出 NULL；金额与时长 decimal(19,4)，比率 decimal(19,4)，人均 decimal(19,4)。
-- 10. 边界：事件按美东事件小时分区归日；画像为最新分区当前值，历史分区重跑反映重跑时画像；
--     画像缺失的用户按新用户计入、默认视为美国用户，属临时兜底口径：下一次日跑重写该分区后，会按落地画像重新判定；
--     server_payment_success 无 user_id，用户键使用 ssid；埋点存在少量重复上报，未做事件级去重；
--     事件排除 debug_flag、staging_flag 为 true 的记录。
-- 11. 与现有男端看板（acquisition-performance-pipelines）的差异：本表按参考 SQL 筛美国（is_us = true）；
--     现有看板的非 DAU 指标另筛 user_gender=male（Android 兼容 MALE）、language=en（Kira 仅国家=美国），
--     现有看板 DAU 不筛性别/语言等用户属性；本表所有指标均先按画像 is_us = true 筛美国（画像缺失用户按新用户计入）；
--     本表人均消息数、人均收消息数、人均视频时长、人均击穿次数使用对应行为用户数；
--     现有看板 10/30 分钟以上用单次 session ≥600/1800 秒，本表用日累计；
--     现有看板 iOS ARPU 分母为匹配页 UV、Android 为过滤后 DAU，本表按口径用 dau；
--     现有看板支付金额/ARPU 用 DataWorks 净支付，本表 ARPU 用 BytePlus server_payment_success。
--     如需与现有看板完全对齐，需调整上述过滤条件、分母与支付来源，表结构不变。
create table if not exists ads_male_overview_di
(
    app_name                        string         comment '应用名：dim_pub_app_df 的 app_name（按 byteplus_id 关联），ALL 全部（跨 App 求和、不去重）',
    user_type                       string         comment '用户类型：新用户、老用户、ALL 全部；留存列按用户类型分别计算',
    dau                             bigint         comment '活跃人数（DAU）：app_launch 当日去重 ssid 数，同一 App 内去重；新用户行即新用户 cohort 人数、老用户行即老用户 cohort 人数、ALL 行为全部活跃用户数（各自为留存率分母）',
    revenue_amount                  decimal(19,4)  comment '收入，美元：server_payment_success（isTest 非 true）的 amount_usd 合计，只统计当日活跃用户',
    arpu                            decimal(19,4)  comment 'ARPU，美元/人：收入除以 dau，分母为 0 时为 NULL',
    pay_uv                          bigint         comment '付费用户数：当日有 server_payment_success（isTest 非 true）的去重 ssid 数',
    pay_rate                        decimal(19,4)  comment '付费率：付费用户数除以 dau，分母为 0 时为 NULL',
    usage_seconds                   bigint         comment '使用时长，秒：app_terminate 的 session_duration 合计（单次 session >10800 秒剔除）',
    usage_minutes_per_active_user   decimal(19,4)  comment '人均使用时长，分钟/人：使用时长除以 60 再除以 dau，分母为 0 时为 NULL',
    usage_ge10m_uv                  bigint         comment '10 分钟以上用户数：剔除 >10800 秒单次 session 后，当日累计 session_duration ≥ 600 秒的去重 ssid 数',
    usage_ge10m_rate                decimal(19,4)  comment '10 分钟以上用户占比：10 分钟以上用户数除以 dau，分母为 0 时为 NULL',
    usage_ge30m_uv                  bigint         comment '30 分钟以上用户数：剔除 >10800 秒单次 session 后，当日累计 session_duration ≥ 1800 秒的去重 ssid 数',
    usage_ge30m_rate                decimal(19,4)  comment '30 分钟以上用户占比：30 分钟以上用户数除以 dau，分母为 0 时为 NULL',
    receive_message_uv              bigint         comment '收消息用户数：iOS *_receive_message_from_user_inchat、Android g_receive_message_from_user，无上述事件的 App 用通用 *_receive_message_from_user 的当日去重 ssid 数',
    receive_message_rate            decimal(19,4)  comment '收消息渗透率：收消息用户数除以 dau，分母为 0 时为 NULL',
    send_message_uv                 bigint         comment '发消息用户数：当日发送至少一条消息的去重 ssid 数，只统计客户端 *_send_message_to_user 事件',
    send_message_rate               decimal(19,4)  comment '发消息渗透率：发消息用户数除以 dau，分母为 0 时为 NULL',
    video_uv                        bigint         comment '视频用户数：当日 *_call_end 且 0 < call_duration <= 3600 的去重 ssid 数',
    video_rate                      decimal(19,4)  comment '视频渗透率：视频用户数除以 dau，分母为 0 时为 NULL',
    receive_message_count           bigint         comment '接收消息条数：iOS *_receive_message_from_user_inchat、Android g_receive_message_from_user，无上述事件的 App 用通用 *_receive_message_from_user 的事件条数',
    receive_message_per_active_user decimal(19,4)  comment '人均收消息数，条/人：接收消息条数除以收消息用户数，分母为 0 时为 NULL',
    send_message_count              bigint         comment '发送消息条数：当日客户端 *_send_message_to_user 事件条数',
    send_message_per_active_user    decimal(19,4)  comment '人均发消息数，条/人：发送消息条数除以发消息用户数，分母为 0 时为 NULL',
    video_seconds                   decimal(19,4)  comment '视频时长，秒：*_call_end 且 0 < call_duration <= 3600 的 call_duration 合计（单次上限 3600 秒）',
    video_minutes_per_active_user   decimal(19,4)  comment '人均视频时长，分钟/人：视频时长除以 60 再除以视频用户数，分母为 0 时为 NULL',
    break_uv                        bigint         comment '击穿用户数：老 App 按 *_chat_list_new_added 且 source=pity_random_v2（排除 android/ios 变体），其他 App 按 g_chat_list_new_added；去重 ssid 数',
    break_rate                      decimal(19,4)  comment '击穿渗透率：击穿用户数除以 dau，分母为 0 时为 NULL',
    break_count                     bigint         comment '击穿次数：老 App 按 *_chat_list_new_added（排除 android/ios 变体），其他 App 按 g_chat_list_new_added；source=pity_random_v2 的事件条数',
    break_per_active_user           decimal(19,4)  comment '人均击穿次数，次/人：击穿次数除以击穿用户数，分母为 0 时为 NULL',
    break_pair_count                bigint         comment '击穿 pair 数：当日 (ssid, target_id) 去重数，target_id 取 target_id、other_user_id、receiver_user_id 中第一个非空值，三者为空的事件不计入 pair',
    break_replied_pair_count        bigint         comment '击穿回复 pair 数：击穿 pair 中同一 (ssid, target_id) 当日存在客户端 *_send_message_to_user 的 pair 数',
    break_reply_rate                decimal(19,4)  comment '击穿回复率：击穿回复 pair 数除以击穿 pair 数，分母为 0 时为 NULL',
    send_message_ge10_uv            bigint         comment '发消息 ≥10 条用户数：当日累计发送消息条数 ≥10 的去重 ssid 数',
    send_message_ge10_rate          decimal(19,4)  comment '发消息 ≥10 条用户占比：发消息 ≥10 条用户数除以 dau，分母为 0 时为 NULL',
    send_message_ge30_uv            bigint         comment '发消息 ≥30 条用户数：当日累计发送消息条数 ≥30 的去重 ssid 数',
    send_message_ge30_rate          decimal(19,4)  comment '发消息 ≥30 条用户占比：发消息 ≥30 条用户数除以 dau，分母为 0 时为 NULL',
    voice_message_uv                bigint         comment '语音消息用户数：当日收消息事件 message_type=voice 的去重 ssid 数',
    voice_message_rate              decimal(19,4)  comment '语音消息渗透率：语音消息用户数除以 dau，分母为 0 时为 NULL',
    follow_send_uv                  bigint         comment '追发用户数：业务口径待确认，暂不产出，输出 NULL',
    follow_send_rate                decimal(19,4)  comment '追发渗透率：业务口径待确认，暂不产出，输出 NULL',
    day_dog_uv                      bigint         comment '天级舔狗用户数：当日有 app_launch 且收到 ≥1 条击穿消息（老 App 按 *_chat_list_new_added 排除 android/ios，其他 App 按 g_chat_list_new_added）的去重 ssid 数，发送方不限',
    day_dog_rate                    decimal(19,4)  comment '天级舔狗渗透率：day_dog_uv 除以本行 dau，分母为 0 时为 NULL',
    hour_dog_uv                     bigint         comment '小时舔狗用户数：业务口径待确认，暂不产出，输出 NULL',
    hour_dog_rate                   decimal(19,4)  comment '小时舔狗渗透率：业务口径待确认，暂不产出，输出 NULL',
    retention_d1_uv                 bigint         comment 'D1 留存人数：新用户行 = 新用户 cohort、老用户行 = 老用户 cohort、ALL 行 = 全部活跃 cohort 中 cohort 日 + 1 当天有 app_launch 的去重 ssid 数；未观察为 NULL',
    retention_d1_rate               decimal(19,4)  comment 'D1 留存率：D1 留存人数除以本行 dau（新用户/老用户/ALL 各自 cohort 人数），分母为 0 或未观察时为 NULL',
    retention_d3_uv                 bigint         comment 'D3 留存人数：新用户行 = 新用户 cohort、老用户行 = 老用户 cohort、ALL 行 = 全部活跃 cohort 中 cohort 日 + 3 当天有 app_launch 的去重 ssid 数；未观察为 NULL',
    retention_d3_rate               decimal(19,4)  comment 'D3 留存率：D3 留存人数除以本行 dau（新用户/老用户/ALL 各自 cohort 人数），分母为 0 或未观察时为 NULL',
    retention_d7_uv                 bigint         comment 'D7 留存人数：新用户行 = 新用户 cohort、老用户行 = 老用户 cohort、ALL 行 = 全部活跃 cohort 中 cohort 日 + 7 当天有 app_launch 的去重 ssid 数；未观察为 NULL',
    retention_d7_rate               decimal(19,4)  comment 'D7 留存率：D7 留存人数除以本行 dau（新用户/老用户/ALL 各自 cohort 人数），分母为 0 或未观察时为 NULL'
)
comment '男端业务指标与留存看板日报'
partitioned by (pt string comment '业务日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;


-- 每日执行，动态分区重写 bizdate-7 至 bizdate 共 8 天；事件名按后缀匹配，
-- 业务指标与留存 cohort 共用同一份事件口径，按 app_name、user_type 汇总后关联留存结果。

with user_profile as (
    select
        app_id,
        ssid,
        max(case when is_us = true then 1 else 0 end) as is_us_flag,  -- 1 = 美国（is_us = true）；0 = 非美国或画像缺国家（is_us = false 或 NULL）
        to_date(min(first_event_time)) as first_event_day
    from sitindw.dim_byteplus_user_profile_df
    where pt = max_pt('sitindw.dim_byteplus_user_profile_df')
    group by app_id, ssid
),

event_base as (
    select
        substr(t1.pt, 1, 8) as day,
        t1.app_id,
        t2.app_name,
        t1.ssid,
        t1.event,
        get_json_object(t1.params, '$.isTest') as is_test,
        cast(get_json_object(t1.params, '$.amount_usd') as decimal(19, 4)) as amount_usd,
        cast(get_json_object(t1.params, '$.session_duration') as bigint) as session_duration,
        cast(get_json_object(t1.params, '$.call_duration') as double) as call_duration,
        get_json_object(t1.params, '$.message_type') as message_type,
        get_json_object(t1.params, '$.source') as source,
        coalesce(get_json_object(t1.params, '$.target_id'), get_json_object(t1.params, '$.other_user_id'), get_json_object(t1.params, '$.receiver_user_id')) as target_id,
        case
            when t1.app_id in (623101, 789569, 799585, 812405, 817969, 844532, 906534, 923388, 925701, 941399, 957995, 1020408, 1031352, 1035336, 1056237, 1058529, 1058533, 1063642, 1071897, 1072620, 1075814, 1080359, 1082809, 1082833) and t1.event rlike 'chat_list_new_added$' and t1.event not rlike 'android' and t1.event not rlike 'ios' and get_json_object(t1.params, '$.source') = 'pity_random_v2' then 1
            when t1.event = 'g_chat_list_new_added' and get_json_object(t1.params, '$.source') = 'pity_random_v2' then 1
            else 0
        end as is_break_event
    from sitindw.dwd_byteplus_event_hi t1
    inner join (
        select
            cast(byteplus_id as bigint) as app_id,
            max(app_name) as app_name
        from sitindw.dim_pub_app_df
        where pt = max_pt('sitindw.dim_pub_app_df')
          and byteplus_id is not null
          and byteplus_id <> ''
          and byteplus_id rlike '^[0-9]+$'
          and app_name is not null
          and app_name <> ''
        group by byteplus_id
    ) t2 on t1.app_id = t2.app_id
    -- 画像缺失（t3.ssid 为空）默认视为美国新用户保留；画像存在时只保留 is_us = true 的用户
    left join user_profile t3 on t1.app_id = t3.app_id and t1.ssid = t3.ssid
    where t1.pt >= concat(to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -7, 'dd'), 'yyyyMMdd'), '00')
      and t1.pt <= concat('${bizdate}', '23')
      and t1.app_id <> 653834
      -- 测试包与正式包共用 app_id，只能按 app_package 排除 test.* 测试包（如 test.notification.app）
      and lower(coalesce(t1.app_package, '')) not like 'test.%'
      and t1.ssid is not null
      and t1.ssid <> ''
      and (t3.ssid is null or t3.is_us_flag = 1)
      and coalesce(t1.debug_flag, false) = false
      and coalesce(t1.staging_flag, false) = false
      and (
          t1.event in ('app_launch', 'app_terminate', 'server_payment_success')
          or t1.event rlike 'call_end$'
          or t1.event rlike 'chat_list_new_added$'
          or t1.event rlike 'receive_message_from_user_inchat$'
          or (t1.event rlike 'receive_message_from_user$' and t1.event not rlike 'server')
          or (t1.event rlike 'send_message_to_user$' and t1.event not rlike 'server')
      )
),

launch_day as (
    select
        day,
        app_id,
        max(app_name) as app_name,
        ssid
    from event_base
    where event = 'app_launch'
    group by day, app_id, ssid
)

insert overwrite table ads_male_overview_di partition (pt)
select
    coalesce(t1.app_name, 'ALL') as app_name,
    coalesce(t1.user_type, 'ALL') as user_type,
    t1.dau,
    t1.revenue_amount,
    t1.arpu,
    t1.pay_uv,
    t1.pay_rate,
    t1.usage_seconds,
    t1.usage_minutes_per_active_user,
    t1.usage_ge10m_uv,
    t1.usage_ge10m_rate,
    t1.usage_ge30m_uv,
    t1.usage_ge30m_rate,
    t1.receive_message_uv,
    t1.receive_message_rate,
    t1.send_message_uv,
    t1.send_message_rate,
    t1.video_uv,
    t1.video_rate,
    t1.receive_message_count,
    t1.receive_message_per_active_user,
    t1.send_message_count,
    t1.send_message_per_active_user,
    t1.video_seconds,
    t1.video_minutes_per_active_user,
    t1.break_uv,
    t1.break_rate,
    t1.break_count,
    t1.break_per_active_user,
    t1.break_pair_count,
    t1.break_replied_pair_count,
    t1.break_reply_rate,
    t1.send_message_ge10_uv,
    t1.send_message_ge10_rate,
    t1.send_message_ge30_uv,
    t1.send_message_ge30_rate,
    t1.voice_message_uv,
    t1.voice_message_rate,
    cast(null as bigint) as follow_send_uv,
    cast(null as decimal(19, 4)) as follow_send_rate,
    t1.day_dog_uv,
    t1.day_dog_rate,
    cast(null as bigint) as hour_dog_uv,
    cast(null as decimal(19, 4)) as hour_dog_rate,
    t2.retention_d1_uv,
    t2.retention_d1_rate,
    t2.retention_d3_uv,
    t2.retention_d3_rate,
    t2.retention_d7_uv,
    t2.retention_d7_rate,
    t1.pt
from (
    select
        pt,
        app_name,
        user_type,
        sum(is_launch) as dau,
        cast(sum(revenue_amount) as decimal(19, 4)) as revenue_amount,
        sum(is_pay) as pay_uv,
        sum(usage_seconds) as usage_seconds,
        sum(usage_ge10m_flag) as usage_ge10m_uv,
        sum(usage_ge30m_flag) as usage_ge30m_uv,
        sum(receive_message_flag) as receive_message_uv,
        sum(send_message_flag) as send_message_uv,
        sum(video_flag) as video_uv,
        sum(receive_message_count) as receive_message_count,
        sum(send_message_count) as send_message_count,
        cast(sum(video_seconds) as decimal(19, 4)) as video_seconds,
        sum(break_flag) as break_uv,
        sum(break_count) as break_count,
        sum(break_pair_count) as break_pair_count,
        sum(break_replied_pair_count) as break_replied_pair_count,
        sum(send_message_ge10_flag) as send_message_ge10_uv,
        sum(send_message_ge30_flag) as send_message_ge30_uv,
        sum(voice_message_flag) as voice_message_uv,
        cast(round(cast(sum(revenue_amount) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as arpu,
        cast(round(cast(sum(is_pay) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as pay_rate,
        cast(round(sum(usage_seconds) / 60.0 / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as usage_minutes_per_active_user,
        cast(round(cast(sum(usage_ge10m_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as usage_ge10m_rate,
        cast(round(cast(sum(usage_ge30m_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as usage_ge30m_rate,
        cast(round(cast(sum(receive_message_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as receive_message_rate,
        cast(round(cast(sum(send_message_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as send_message_rate,
        cast(round(cast(sum(video_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as video_rate,
        cast(round(cast(sum(receive_message_count) as double) / nullif(sum(receive_message_flag), 0), 4) as decimal(19, 4)) as receive_message_per_active_user,
        cast(round(cast(sum(send_message_count) as double) / nullif(sum(send_message_flag), 0), 4) as decimal(19, 4)) as send_message_per_active_user,
        cast(round(sum(video_seconds) / 60.0 / nullif(sum(video_flag), 0), 4) as decimal(19, 4)) as video_minutes_per_active_user,
        cast(round(cast(sum(break_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as break_rate,
        sum(break_flag) as day_dog_uv,
        cast(round(cast(sum(break_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as day_dog_rate,
        cast(round(cast(sum(break_count) as double) / nullif(sum(break_flag), 0), 4) as decimal(19, 4)) as break_per_active_user,
        cast(round(cast(sum(break_replied_pair_count) as double) / nullif(sum(break_pair_count), 0), 4) as decimal(19, 4)) as break_reply_rate,
        cast(round(cast(sum(send_message_ge10_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as send_message_ge10_rate,
        cast(round(cast(sum(send_message_ge30_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as send_message_ge30_rate,
        cast(round(cast(sum(voice_message_flag) as double) / nullif(sum(is_launch), 0), 4) as decimal(19, 4)) as voice_message_rate
    from (
        select
            t1.day as pt,
            t1.app_name,
            case when t3.first_event_day is not null and t3.first_event_day < cast(to_date(t1.day, 'yyyyMMdd') as date) then '老用户' else '新用户' end as user_type,
            t1.is_launch,
            t1.is_pay,
            t1.revenue_amount,
            t1.usage_seconds,
            case when t1.usage_seconds >= 600 then 1 else 0 end as usage_ge10m_flag,
            case when t1.usage_seconds >= 1800 then 1 else 0 end as usage_ge30m_flag,
            t1.receive_message_count,
            case when t1.receive_message_count > 0 then 1 else 0 end as receive_message_flag,
            t1.send_message_count,
            case when t1.send_message_count > 0 then 1 else 0 end as send_message_flag,
            case when t1.send_message_count >= 10 then 1 else 0 end as send_message_ge10_flag,
            case when t1.send_message_count >= 30 then 1 else 0 end as send_message_ge30_flag,
            t1.video_flag,
            t1.video_seconds,
            t1.break_count,
            case when t1.break_count > 0 then 1 else 0 end as break_flag,
            t1.voice_message_flag,
            coalesce(t2.break_pair_count, 0) as break_pair_count,
            coalesce(t2.break_replied_pair_count, 0) as break_replied_pair_count
        from (
            select
                day,
                app_id,
                app_name,
                ssid,
                is_launch,
                is_pay,
                revenue_amount,
                usage_seconds,
                case
                    when sum(receive_inchat_count) over (partition by day, app_id) > 0 then receive_inchat_count
                    when sum(receive_g_count) over (partition by day, app_id) > 0 then receive_g_count
                    else receive_generic_count
                end as receive_message_count,
                send_message_count,
                video_flag,
                video_seconds,
                break_count,
                voice_message_flag
            from (
                select
                    day,
                    app_id,
                    max(app_name) as app_name,
                    ssid,
                    max(case when event = 'app_launch' then 1 else 0 end) as is_launch,
                    max(case when event = 'server_payment_success' and coalesce(is_test, 'false') <> 'true' then 1 else 0 end) as is_pay,
                    cast(sum(case when event = 'server_payment_success' and coalesce(is_test, 'false') <> 'true' then coalesce(amount_usd, 0) else 0 end) as decimal(19, 4)) as revenue_amount,
                    sum(case when event = 'app_terminate' and session_duration >= 0 and session_duration <= 10800 then coalesce(session_duration, 0) else 0 end) as usage_seconds,
                    sum(case when event rlike 'receive_message_from_user_inchat$' then 1 else 0 end) as receive_inchat_count,
                    sum(case when event = 'g_receive_message_from_user' then 1 else 0 end) as receive_g_count,
                    sum(case when event rlike 'receive_message_from_user$' and event not rlike 'server' and event not rlike 'receive_message_from_user_inchat$' and event <> 'g_receive_message_from_user' then 1 else 0 end) as receive_generic_count,
                    sum(case when event rlike 'send_message_to_user$' and event not rlike 'server' then 1 else 0 end) as send_message_count,
                    max(case when event rlike 'call_end$' and call_duration > 0 and call_duration <= 3600 then 1 else 0 end) as video_flag,
                    cast(sum(case when event rlike 'call_end$' and call_duration > 0 and call_duration <= 3600 then call_duration else 0 end) as decimal(19, 4)) as video_seconds,
                    sum(is_break_event) as break_count,
                    max(case when (event rlike 'receive_message_from_user_inchat$' or (event rlike 'receive_message_from_user$' and event not rlike 'server')) and coalesce(message_type, '') = 'voice' then 1 else 0 end) as voice_message_flag
                from event_base
                group by day, app_id, ssid
            ) t1
        ) t1
        left join (
            -- 击穿 pair 与回复：同一 (day, app_id, ssid, target_id) 当日同时有击穿与发送事件即视为有回复
            select
                day,
                app_id,
                ssid,
                sum(is_break_pair) as break_pair_count,
                sum(case when is_break_pair = 1 and has_send = 1 then 1 else 0 end) as break_replied_pair_count
            from (
                select
                    day,
                    app_id,
                    ssid,
                    target_id,
                    max(is_break_event) as is_break_pair,
                    max(case when event rlike 'send_message_to_user$' and event not rlike 'server' then 1 else 0 end) as has_send
                from event_base
                where target_id is not null
                  and (is_break_event = 1 or (event rlike 'send_message_to_user$' and event not rlike 'server'))
                group by day, app_id, ssid, target_id
            ) t1
            group by day, app_id, ssid
        ) t2 on t1.day = t2.day and t1.app_id = t2.app_id and t1.ssid = t2.ssid
    left join user_profile t3 on t1.app_id = t3.app_id and t1.ssid = t3.ssid
        where t1.is_launch = 1
    ) t1
    group by pt, app_name, user_type with cube
    having pt is not null
) t1
left join (
    select
        pt,
        coalesce(app_name, 'ALL') as app_name,
        coalesce(user_type, 'ALL') as user_type,
        retention_d1_uv,
        retention_d1_rate,
        retention_d3_uv,
        retention_d3_rate,
        retention_d7_uv,
        retention_d7_rate
    from (
        select
            cohort_day as pt,
            app_name,
            user_type,
            count(*) as cohort_users,
            case when dateadd(to_date(cohort_day, 'yyyyMMdd'), 1, 'dd') <= to_date('${bizdate}', 'yyyyMMdd') then sum(d1_flag) end as retention_d1_uv,
            cast(round(cast(case when dateadd(to_date(cohort_day, 'yyyyMMdd'), 1, 'dd') <= to_date('${bizdate}', 'yyyyMMdd') then sum(d1_flag) end as double) / nullif(count(*), 0), 4) as decimal(19, 4)) as retention_d1_rate,
            case when dateadd(to_date(cohort_day, 'yyyyMMdd'), 3, 'dd') <= to_date('${bizdate}', 'yyyyMMdd') then sum(d3_flag) end as retention_d3_uv,
            cast(round(cast(case when dateadd(to_date(cohort_day, 'yyyyMMdd'), 3, 'dd') <= to_date('${bizdate}', 'yyyyMMdd') then sum(d3_flag) end as double) / nullif(count(*), 0), 4) as decimal(19, 4)) as retention_d3_rate,
            case when dateadd(to_date(cohort_day, 'yyyyMMdd'), 7, 'dd') <= to_date('${bizdate}', 'yyyyMMdd') then sum(d7_flag) end as retention_d7_uv,
            cast(round(cast(case when dateadd(to_date(cohort_day, 'yyyyMMdd'), 7, 'dd') <= to_date('${bizdate}', 'yyyyMMdd') then sum(d7_flag) end as double) / nullif(count(*), 0), 4) as decimal(19, 4)) as retention_d7_rate
        from (
            select
                max(t1.app_name) as app_name,
                t1.day as cohort_day,
                t1.user_type,
                t1.ssid,
                max(case when to_date(t2.day, 'yyyyMMdd') = dateadd(to_date(t1.day, 'yyyyMMdd'), 1, 'dd') then 1 else 0 end) as d1_flag,
                max(case when to_date(t2.day, 'yyyyMMdd') = dateadd(to_date(t1.day, 'yyyyMMdd'), 3, 'dd') then 1 else 0 end) as d3_flag,
                max(case when to_date(t2.day, 'yyyyMMdd') = dateadd(to_date(t1.day, 'yyyyMMdd'), 7, 'dd') then 1 else 0 end) as d7_flag
            from (
                -- cohort：首次事件日早于 cohort 日 = 老用户；首次事件日为空（含画像缺失）、首次事件日不早于 cohort 日 = 新用户
                select
                    t1.app_name,
                    t1.day,
                    t1.app_id,
                    t1.ssid,
                    case when t2.first_event_day is not null and t2.first_event_day < cast(to_date(t1.day, 'yyyyMMdd') as date) then '老用户' else '新用户' end as user_type
                from launch_day t1
                left join user_profile t2 on t1.app_id = t2.app_id and t1.ssid = t2.ssid
            ) t1
            left join launch_day t2 on t1.app_id = t2.app_id and t1.ssid = t2.ssid
            group by t1.app_id, t1.day, t1.user_type, t1.ssid
        ) t1
        group by cohort_day, app_name, user_type with cube
    ) t1
    where pt is not null
) t2 on t1.pt = t2.pt and coalesce(t1.app_name, 'ALL') = t2.app_name and coalesce(t1.user_type, 'ALL') = t2.user_type
;
