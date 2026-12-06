-- dws_female_profile_wide_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
-- 女端用户画像宽表  dws_female_profile_wide_df
-- 粒度：一行一个 PWA 女用户（user_id），日更快照
-- 调度：随基础数仓工作流日调度；参数 bizdate = $[yyyymmdd-1]（美东业务日）
-- 目标分区：pt = '${bizdate}'（静态分区，单日覆盖）
-- 上游：dim_user_info_df、dws_user_ug_profile_df、dim_pub_app_df、dws_user_pwa_behavior_di、
--       dwd_social_call_di、dwd_social_online_session_di、dwd_trade_pwa_balance_change_di、
--       dwd_trade_withdraw_di、dwd_sitin_message_hi、dwd_social_swipe_di、dwd_byteplus_event_hi、
--       dws_pair_chat_feature_df、dwd_social_message_task_di、dwd_social_user_block_di
--********************************************************************--
-- 口径说明（字段级口径见同目录 dws_female_profile_wide_df口径说明.md）：
-- 结构：192 列 = 原 158 列（41 列改名）+ 12 个对话 1d/30d 扩展列 + 22 个窗口补齐列；表名不变。
-- 1. 用户池：dim_user_info_df 的 pt='${bizdate}' 分区，lower(trim(app_name)) 属于 haven_pwa、savvy、
--    savvy_android、earningai_android，gender='female'，cai_user_type='user'（剔除数字人与测试账号），
--    deleted_at 为空，user_id<>0，注册日期为空或不超过 ${bizdate}。
-- 2. 窗口：1 日 = ${bizdate}；7 日 = ${bizdate}-6 起；30 日 = ${bizdate}-29 起，均含当天、按美东日。
--    窗口指标按实际窗口带 _1d、_7d、_30d 后缀（部分指标只有其中一到两个窗口）；无后缀字段为累计值或当前态。
--    三个窗口全部从同一上游源表按窗口重算，
--    不取 dws_female_profile_df 的 7 日字段（那张表 chat_round_cnt 是历史 4 天窗、video_connect_recieve_cnt 是旧口径，
--    取了会让同名列三窗口不同源、不可加）。
-- 3. 画像：app_id、platform 取 dim_pub_app_df 的 max_pt 分区按 app_name 反查（女端四包各只有一行）；
--    platform 不取 dim_user_info_df（阶段一实测错标）。user_source 优先 dws_user_ug_profile_df 的
--    max_pt channel，缺失回退 dim_user_info_df.user_source。
--    face_score、sexual_score 与源表 condition、sus_bot 用整数正则兜底转 BIGINT
--    （落表 condition_code、suspect_bot_score）；longitude、latitude 用小数正则
--    并校验经纬度范围，非法值输出 NULL；源表 0 表示未上报，原样保留 0。
-- 4. register_type 按 datediff(bizdate, created_at 日期)：<=0 为 new_today、1~7 为 new_1_7d、>7 为 new_gt_7d；
--    face_score_type 按 face_score >= 70 落 pretty，否则 non_pretty；枚举统一英文小写，中文标签在 BI 层映射。
-- 5. 活跃与 Live：dws_user_pwa_behavior_di 按 user_id 先合计再取窗口；active_days、live_days 按 pt 去重。
-- 6. Live 时长占用率 = PAID 且 VIDEO_CALL 且 0 < call_duration < 10000 的秒数 ÷ live_online_duration，
--    分母为 0 时 NULL；没有开播却接到付费视频的用户该值可远大于 1。
-- 7. IG：dwd_social_online_session_di 中 platform='IG' 的已闭合会话。
-- 8. 创收：dwd_trade_pwa_balance_change_di 只取 balance_change>0，先按（用户、pt、change_type）汇总
--    到分再按窗口汇总（保证 30 日可按日相加）；按 PRD 剔除 10 类 noise（ONBOARDING_TASK、DAILY_TASK、
--    WAITING_REWARD、MOCK_VIDEO、BFF_REWARD、SPIN_COST、SPIN_WIN、SPIN_NOT_ENOUGH_REWARD、SEND_GIFT、
--    USER_VIDEO_TEST_LOSS）；video=VIDEO_CALL，message=MESSAGE_TEXT/PWA4/INS_MESSAGE_TEXT，其余归 other 并计入 total。
-- 9. 提现：dwd_trade_withdraw_di 按 pt（创建日）、全部状态、含 0 金额；申请金额与申请单数均取 1/7/30 日；
--    累计提现与首笔时间在同一次扫描里遍历 pt<=bizdate 全历史；cum_withdraw_amount_usd 与 is_chengcai 取全部状态
--    （与 ads_pwa_activity_di.chengcai_new_users 同口径，含被拒/失败/待审），first_withdraw_time 只取 FINISHED。
-- 10. 视频接单：被叫分发口径 = order_type='VIDEO_CALL' 且 create_user_id=male_user_id 且
--    status<>'CALL_BACK' 且 coalesce(reason_type,'') 不在 FEMALE_BUSY、MALE_CANCEL_WITHIN_5S、
--    INIT_MALE_CANCEL 内，按 female_user_id 归集。接受/接通 = 该口径且 call_duration>0；
--    有效接通 = 该口径且 PAID 且 5<=call_duration<10000；拒接 = 该口径内 reason_type 属于
--    FEMALE_CALL_REJECT、FEMALE_NO_RESPONSE、FEMALE_NO_RESPONSE_BACKEND（FEMALE_BUSY、MALE_CANCEL_WITHIN_5S、
--    INIT_MALE_CANCEL 是被叫分发的剔除原因，不算拒接、也不进分母）；
--    有效时长 = 0<call_duration<10000；秒挂 = 全部 PAID VIDEO_CALL 男发真人单（不再套被叫分发口径），
--    分子 0<=call_duration<=1、分母 call_duration>=0。
--    call_order_rank_7d 取近 7 日有效接通（PAID 且 0<call_duration<10000）的最近一单，max_by 按
--    concat(created_at, '|', call_order_rank) 取最大，created_at 相同时结果稳定。
-- 11. 对话轮次：msg_scan 按 chat_id 分区、sent_at 与 message_id 定序，女方发言段后紧接男方发言（F→M）记一轮，
--    轮次归属女方发言日；chat_round_cnt_1d/7d/30d 为窗口内各会话轮数之和，M→F 与末尾女方段不计。
--    chat_uv_* 只统计女方实际发言过的会话；reply_uv_* 为窗口内轮数>0 的会话；reply_rate_* = reply_uv_* / chat_uv_*。
--    chat_id 统一规范化为 chat:{小 id}:{大 id}，反序会话合并（与 dws_pair_chat_feature_df 一致）。
--    reply_rate_percentile_7d 只在 7 日窗口内有会话（chat_uv_7d>0）的女端用户内 percent_rank，按 reply_rate_7d 降序：
--    0 最靠前、1 最靠后，并列同值；无会话输出 NULL（percent_rank 用法与 dws_female_feature_df 一致，该表 chat 窗口为 4 天、本表为 7 天）。
-- 12. 消息履约：男方消息 = real_male 且 content_type<>99 且 sub_type 不在 Status、av_call、
--    IncreaseChatRound，且挂了黄红（pending+YELLOW/RED）或探针任务。已回复 = 存在
--    source_tag='report-reply' 且 biz_ext.fromMessageId 指回它的回复，且该消息最新一条 probe 任务
--    未以 TIMEOUT 归档（探针超时按未回复）。社交卡 social_auth 只计收到消息数。平均回复间隔剔除
--    探针超时与负间隔，分母用有效回复数（replied_valid_cnt，非全部 replied_msg_cnt_7d）。
--    探针超时率按 1/7/30 日分别计算，分母为对应窗口黄红探针消息数（pending+probe，pending_probe_msg_cnt_1d/7d/30d）。
-- 13. 首响延迟 P50：pair 级首条男方净消息到其后首条女方 report-reply 的秒差，按用户取 percentile_approx(0.5)。
-- 14. 并行会话/自动代回/击穿/追发：同一次消息扫描按（男方取 to_user_id、女端取 from_user_id）归一到
--    女用户；击穿 = strategy in (pity_random, pity_random_v2)，舔狗 = pity_random_v2，追发 = timed_followup_*。
--    数字人（dh）不是真人女端、其 from_user_id 也不在四包池内，消息扫描与所有女方分支整体剔除 dh。
-- 15. 会话灯态：取 dws_pair_chat_feature_df 的 pt='${bizdate}' 快照（pair 粒度当前态），
--    按 risk_status / earnings_paused / distribution_stopped 统计会话数。
-- 16. 消息任务与拉黑走 DWD：消息标记（黄红/探针/社交卡）取 dwd_social_message_task_di
--    （按任务创建日分区，活动+归档已合并），拉黑取 dwd_social_user_block_di（按拉黑日分区，
--    is_active 标记是否仍生效：1 未解除、0 已解除）；本脚本不再直读任何 ODS。
--    依赖这两张 DWD 的 T-1 分区就绪：消息任务回刷近 90 天、拉黑回刷近 120 天，
--    归档滞后超过 90 天、解除滞后超过 120 天的极端尾单需要全量重刷 DWD 后再重跑本表。
--    行为日表 dws_user_pwa_behavior_di 上游要求 T-2 稳定；本表与 ads_pwa_* 同调度、同样读
--    pt='${bizdate}'，T-1 产出为快报口径，T+2 重跑同一 bizdate 得最终口径。
-- 17. 划卡曝光（服务端）：dwd_social_swipe_di 的 target_type='female_user'，曝光=记录数、右滑=is_like=true。
-- 18. 划卡与列表人·天：dwd_byteplus_event_hi 近 30 日美东分区。目标用户取 params.target_id（实测就是
--    userinfo.user_id，命中 97.4%），缺失回退 params.target_user_id，再缺失回退 params.other_user_id（实测两级
--    都不缺时 other 与 target_user_id 完全重合、无增量）；params.user_id 与表里 user_id 是触发者
--    男方的雪花 ID。target_type='dh'（数字人卡片）整体剔除。按（ssid、业务日、目标用户）去重取人·天；
--    不做单 App 曝光/点击阈值过滤（PRD 无此过滤），事件归类与 dws_female_feature_df 一致。
--    先验是池内 1/7/30 日全局值（card_prior_1d/7d/30d 等），用窗口函数算，无曝光的用户指数退化为对应窗口先验。
-- 19. 空值：计数与金额无行为为 0；均值、比率、分位、指数、首笔提现时间为无样本 NULL。
-- 20. 时区：项目会话时区为 America/New_York；TIMESTAMP 列（sent_at）to_char 显式带 'America/New_York'，
--    避免会话时区变化导致日界漂移；created_at、last_visit_time 是美东墙钟字符串，cast 成 DATETIME 后
--    to_char 保持墙钟；dwd_byteplus_event_hi 的 pt 已是美东小时，取前 8 位即业务日。
-- 21. 幂等：上游按 ${bizdate} 或固定窗口过滤，静态分区覆盖；dim_pub_app_df、
--    dws_user_ug_profile_df 取 max_pt 当前值口径（与男端宽表、ADS 一致），重跑历史分区时
--    app_id、platform、user_source 三列取重跑时的最新维表值，其余列可复现。
--    消息扫描上界为 bizdate+7，承接晚入库消息（消息表 pt 按 created_at 美东小时，晚到记录仍按发送日归属）；
--    30/7/1 日结果均按消息发送日（sent_at 美东日）归属。
--    本表 14 个源表分区缺失时 insert overwrite 会把目标分区写成 0 行，调度侧需配分区存在性与
--    行数水位校验（DataWorks 质量规则），发布后按 T+2 重跑。
-- 22. 同层引用：dws_user_pwa_behavior_di（用户×日，与目标同粒度）、dws_pair_chat_feature_df（pair 粒度）、
--    dws_user_ug_profile_df（用户级）都是已产出的 DWS。取它们而不是 ODS/DWD 的原因：行为日表与
--    pair 特征的上游只有 ODS 实时表或小时级明细，没有对应 DWD；ug 渠道只有这张 DWS。
--    影响列：活跃/Live/恋爱铃/接单触达（dws_user_pwa_behavior_di）、会话灯态（dws_pair_chat_feature_df）、
--    user_source（dws_user_ug_profile_df）。收敛路径：行为日表与 pair 特征沉淀 DWD 后改读 DWD。
-- 23. 回刷：本表按静态分区覆盖，可重跑任意上游已就绪的 bizdate；生产从 20261112 起（会话灯态依赖的
--    dws_pair_chat_feature_df 最早分区为 20261112），更早日期不补；每个 bizdate 应产出与当日用户池
--    等量的行，产出 0 行视为异常，不要当作合法空分区。
--********************************************************************--
set odps.sql.metering.value.max=200;

create table if not exists dws_female_profile_wide_df
(
    user_id                             bigint         comment '女端用户 ID（dim_user_info_df.user_id），主键，一行一个女用户',
    app_id                              bigint         comment '女端 App 码值（dim_pub_app_df 按 app_name 反查；女端四包为 3、32、33、113；未命中为 NULL）',
    app_name                            string         comment 'App 名称（dim_user_info_df.app_name；为 NULL 或空串输出 unknown）',
    platform                            string         comment '客户端平台 ios、android（取 dim_pub_app_df.platform，不取 dim_user_info_df.platform）',
    created_at                          string         comment '注册时间，美东 yyyy-MM-dd HH:mi:ss（dim_user_info_df.created_at）',
    register_type                       string         comment '注册新老分层：new_today（差值 <= 0）、new_1_7d（1 至 7）、new_gt_7d（> 7）；无注册时间为 NULL',
    cai_user_type                       string         comment '账号类型（dim_user_info_df.cai_user_type）：user、cai_bot、digital_human、user_fake',
    country                             string         comment '国家代码（dim_user_info_df.country）',
    age                                 bigint         comment '年龄（dim_user_info_df.age；0 与 -1 为无效值，原样保留）',
    user_source                         string         comment '获客渠道或注册来源：优先 dws_user_ug_profile_df.channel，缺失时取 dim_user_info_df.user_source',
    face_score                          bigint         comment '颜值评分（dim_user_info_df.face_score 字符串转 BIGINT；非数值输出 NULL，源值 0 原样保留）',
    face_score_type                     string         comment '颜值分层：face_score >= 70 为 pretty，否则为非 pretty（含 NULL、0 与非数值兜底）',
    sexual_score                        bigint         comment '尺度或性感评分（dim_user_info_df.sexual_score）',
    condition_code                      bigint         comment '算法或运营供给分层状态码（dim_user_info_df.condition）',
    suspect_bot_score                   bigint         comment '疑似机器或作弊风险分（dim_user_info_df.sus_bot）',
    call_order_rank_7d                  bigint         comment '视频质量等级 0~5：近 7 日最近一单有效付费视频通话下单时的女方等级快照（dwd_social_call_di.call_order_rank）',
    is_face_verified                    boolean        comment '是否通过人脸验证（dim_user_info_df.is_face_verified）',
    is_pwa_video_verify                 boolean        comment '是否完成 PWA 视频认证（dim_user_info_df.is_pwa_video_verify）',
    regulation_status                   string         comment '风控监管状态：active、banned、suspended、reported 等（dim_user_info_df.regulation_status）',
    longitude                           double         comment '经度（dim_user_info_df.longitude 字符串按小数正则转 DOUBLE 并校验 -180~180；NULL 或 0 为未上报哨兵值；敏感：位置；S2）',
    latitude                            double         comment '纬度（dim_user_info_df.latitude 字符串按小数正则转 DOUBLE 并校验 -90~90；NULL 或 0 为未上报哨兵值，0 不是赤道；敏感：位置；S2）',
    last_visit_time                     string         comment '最近访问时间，美东 yyyy-MM-dd HH:mi:ss（dim_user_info_df.last_visit_time；实测非空率低）',
    last_visit_date                     string         comment '末次活跃日期，美东 yyyy-MM-dd（last_visit_time 取日期）',
    online_duration_1d                  bigint         comment '当日在线时长，秒（dws_user_pwa_behavior_di.online_duration 合计）',
    online_duration_7d                  bigint         comment '近 7 日在线时长，秒（online_duration 合计，含当天）',
    online_duration_30d                 bigint         comment '近 30 日在线时长，秒（online_duration 合计，含当天）',
    live_online_duration_1d             bigint         comment '当日 Live 开播在线时长，秒（live_online_duration 合计）',
    live_online_duration_7d             bigint         comment '近 7 日 Live 开播在线时长，秒（含当天）',
    live_online_duration_30d            bigint         comment '近 30 日 Live 开播在线时长，秒（含当天）',
    active_days_7d                      bigint         comment '近 7 日活跃天数：online_duration > 0 的去重业务日数（0~7）',
    active_days_30d                     bigint         comment '近 30 日活跃天数：online_duration > 0 的去重业务日数（0~30）',
    live_days_7d                        bigint         comment '近 7 日开播天数：live_online_duration > 0 的去重业务日数（0~7）',
    live_days_30d                       bigint         comment '近 30 日开播天数：live_online_duration > 0 的去重业务日数（0~30）',
    live_call_util_rate_1d              decimal(19,6)  comment '当日 Live 时长占用率：PAID 视频通话有效秒数（0 < 时长 < 10000）除以 Live 开播秒数，分母为 0 时为 NULL',
    live_call_util_rate_7d              decimal(19,6)  comment '近 7 日 Live 时长占用率：PAID 视频通话有效秒数除以 Live 开播秒数，分母为 0 时为 NULL',
    live_call_util_rate_30d             decimal(19,6)  comment '近 30 日 Live 时长占用率：PAID 视频通话有效秒数除以 Live 开播秒数，分母为 0 时为 NULL',
    is_ig_active_1d                     int            comment '当日是否 IG 活跃：当日存在已闭合 IG 平台在线会话为 1，否则为 0',
    ig_online_duration_7d               bigint         comment '近 7 日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG）',
    total_income_usd_1d                 decimal(19,6)  comment '当日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计',
    total_income_usd_7d                 decimal(19,6)  comment '近 7 日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计',
    total_income_usd_30d                decimal(19,6)  comment '近 30 日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计',
    video_income_usd_1d                 decimal(19,6)  comment '当日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计',
    video_income_usd_7d                 decimal(19,6)  comment '近 7 日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计',
    video_income_usd_30d                decimal(19,6)  comment '近 30 日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计',
    message_income_usd_1d               decimal(19,6)  comment '当日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计',
    message_income_usd_7d               decimal(19,6)  comment '近 7 日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计',
    message_income_usd_30d              decimal(19,6)  comment '近 30 日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计',
    withdraw_apply_amount_usd_1d        decimal(19,6)  comment '当日提现申请金额，美元：按创建日归集、全部状态、含 0 金额',
    withdraw_apply_amount_usd_7d        decimal(19,6)  comment '近 7 日提现申请金额，美元：全部状态、含 0 金额',
    withdraw_apply_amount_usd_30d       decimal(19,6)  comment '近 30 日提现申请金额，美元：全部状态、含 0 金额',
    withdraw_apply_cnt_7d               bigint         comment '近 7 日提现申请单数（全部状态，含 0 金额）',
    cum_withdraw_amount_usd             decimal(19,6)  comment '截至 bizdate 全历史累计提现金额，美元（遍历 pt <= bizdate 全部提现分区；全部状态，含被拒/失败/待审，与 ads_pwa_activity_di 成材口径一致）',
    is_chengcai                         int            comment '是否已成材：全部状态的累计提现金额 >= 50 美元为 1，否则为 0（与 ads_pwa_activity_di.chengcai_new_users 同口径）',
    first_withdraw_time                 string         comment '历史首笔有效提现（status=FINISHED）创建时间，美东 yyyy-MM-dd HH:mi:ss；无有效提现为 NULL',
    video_ring_exposure_count_1d        bigint         comment '当日恋爱铃被曝光次数（记在被展示女端行）',
    video_ring_exposure_count_7d        bigint         comment '近 7 日恋爱铃被曝光次数',
    video_ring_exposure_count_30d       bigint         comment '近 30 日恋爱铃被曝光次数',
    video_ring_click_count_1d           bigint         comment '当日恋爱铃被点击次数',
    video_ring_click_count_7d           bigint         comment '近 7 日恋爱铃被点击次数',
    video_ring_click_count_30d          bigint         comment '近 30 日恋爱铃被点击次数',
    video_ring_ctr_1d                   decimal(19,6)  comment '当日恋爱铃 CTR：点击次数除以曝光次数，曝光为 0 时为 NULL',
    video_ring_ctr_7d                   decimal(19,6)  comment '近 7 日恋爱铃 CTR：点击次数除以曝光次数，曝光为 0 时为 NULL',
    video_ring_ctr_30d                  decimal(19,6)  comment '近 30 日恋爱铃 CTR：点击次数除以曝光次数，曝光为 0 时为 NULL',
    video_connect_receive_cnt_1d        bigint         comment '当日收到视频来电次数（被叫主口径）：order_type = VIDEO_CALL、create_user_id = male_user_id、status <> CALL_BACK，且 reason_type 不在 FEMALE_BUSY、MALE_CANCEL_WITHIN_5S、INIT_MALE_CANCEL 内',
    video_connect_receive_cnt_7d        bigint         comment '近 7 日收到视频来电次数（被叫主口径）',
    video_connect_receive_cnt_30d       bigint         comment '近 30 日收到视频来电次数（被叫主口径）',
    receive_video_count_1d              bigint         comment '当日在线收到系统分发视频次数（行为日表触达口径，含 mock）',
    receive_video_count_7d              bigint         comment '近 7 日在线收到系统分发视频次数（含 mock）',
    receive_video_count_30d             bigint         comment '近 30 日在线收到系统分发视频次数（含 mock）',
    video_accept_cnt_1d                 bigint         comment '当日女用户接受视频次数：被叫分发口径且 call_duration > 0',
    video_accept_cnt_7d                 bigint         comment '近 7 日女用户接受视频次数：被叫分发口径且 call_duration > 0',
    video_accept_cnt_30d                bigint         comment '近 30 日女用户接受视频次数：被叫分发口径且 call_duration > 0',
    video_reject_cnt_1d                 bigint         comment '当日拒接或超时未接受次数：被叫分发口径且 reason_type 为 FEMALE_CALL_REJECT、FEMALE_NO_RESPONSE、FEMALE_NO_RESPONSE_BACKEND',
    video_reject_cnt_7d                 bigint         comment '近 7 日拒接或超时未接受次数',
    video_reject_cnt_30d                bigint         comment '近 30 日拒接或超时未接受次数',
    video_connect_succ_cnt_1d           bigint         comment '当日视频接通次数：被叫分发口径且 call_duration > 0（与 video_accept_cnt_1d 同口径）',
    video_connect_succ_cnt_7d           bigint         comment '近 7 日视频接通次数（与 video_accept_cnt 同口径）',
    video_connect_succ_cnt_30d          bigint         comment '近 30 日视频接通次数（与 video_accept_cnt_30d 同口径）',
    video_valid_connect_cnt_1d          bigint         comment '当日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000',
    video_valid_connect_cnt_7d          bigint         comment '近 7 日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000',
    video_valid_connect_cnt_30d         bigint         comment '近 30 日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000',
    video_accept_rate_1d                decimal(19,6)  comment '当日视频接受率或接通率：video_accept_cnt_1d 除以 video_connect_receive_cnt_1d，分母为 0 时为 NULL',
    video_accept_rate_7d                decimal(19,6)  comment '近 7 日视频接受率：video_accept_cnt_7d 除以 video_connect_receive_cnt_7d，分母为 0 时为 NULL',
    video_accept_rate_30d               decimal(19,6)  comment '近 30 日视频接受率：video_accept_cnt_30d 除以 video_connect_receive_cnt_30d，分母为 0 时为 NULL',
    video_connect_call_duration_1d      bigint         comment '当日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计',
    video_connect_call_duration_7d      bigint         comment '近 7 日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计',
    video_connect_call_duration_30d     bigint         comment '近 30 日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计',
    avg_video_connect_call_duration_1d  decimal(19,6)  comment '当日平均视频通话时长，秒：video_connect_call_duration_1d 除以同口径接通次数（0<call_duration<10000），分母为 0 时为 NULL',
    avg_video_connect_call_duration_7d  decimal(19,6)  comment '近 7 日平均视频通话时长，秒：video_connect_call_duration_7d 除以同口径接通次数（0<call_duration<10000），分母为 0 时为 NULL',
    avg_video_connect_call_duration_30d decimal(19,6)  comment '近 30 日平均视频通话时长，秒：video_connect_call_duration_30d 除以同口径接通次数（0<call_duration<10000），分母为 0 时为 NULL',
    chat_round_cnt_7d                   bigint         comment '近 7 日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计',
    chat_uv_7d                          bigint         comment '近 7 日对话会话数（distinct chat_id）',
    reply_uv_7d                         bigint         comment '近 7 日被回复过至少 1 轮的会话数',
    reply_rate_7d                       decimal(19,6)  comment '近 7 日被回复率：reply_uv_7d 除以 chat_uv_7d，NULL 表示窗口内没聊过天',
    reply_10_rounds_uv_7d               bigint         comment '近 7 日回复轮数 >= 10 的会话数',
    reply_50_rounds_uv_7d               bigint         comment '近 7 日回复轮数 >= 50 的会话数',
    reply_rate_percentile_7d            decimal(19,6)  comment '被回复率人群分位值 0~1（窗口内有会话的女端用户内 percent_rank，按 reply_rate_7d 降序：0 最靠前、1 最靠后，并列同值；无会话为 NULL）',
    receive_msg_cnt_1d                  bigint         comment '当日收到消息数（黄红探针加社交卡）：男方 real_male 消息挂黄红或探针任务，加 social_auth 任务数',
    receive_msg_cnt_7d                  bigint         comment '近 7 日收到消息数（黄红探针加社交卡）',
    receive_msg_cnt_30d                 bigint         comment '近 30 日收到消息数（黄红探针加社交卡）',
    replied_msg_cnt_1d                  bigint         comment '当日已回复条数：有 report-reply 且该消息探针未超时算已回复',
    replied_msg_cnt_7d                  bigint         comment '近 7 日已回复条数：有 report-reply 且该消息探针未超时算已回复',
    replied_msg_cnt_30d                 bigint         comment '近 30 日已回复条数：有 report-reply 且该消息探针未超时算已回复',
    avg_reply_interval_sec_1d           decimal(19,6)  comment '当日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_1d）；无样本为 NULL',
    avg_reply_interval_sec_7d           decimal(19,6)  comment '近 7 日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_7d）；无样本为 NULL',
    avg_reply_interval_sec_30d          decimal(19,6)  comment '近 30 日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_30d）；无样本为 NULL',
    msg_reply_rate_1d                   decimal(19,6)  comment '当日消息回复率：replied_msg_cnt_1d 除以 receive_msg_cnt_1d，分母为 0 时为 NULL',
    msg_reply_rate_7d                   decimal(19,6)  comment '近 7 日消息回复率：replied_msg_cnt_7d 除以 receive_msg_cnt_7d，分母为 0 时为 NULL',
    msg_reply_rate_30d                  decimal(19,6)  comment '近 30 日消息回复率：replied_msg_cnt_30d 除以 receive_msg_cnt_30d，分母为 0 时为 NULL',
    probe_timeout_cnt_7d                bigint         comment '近 7 日探针超时未回条数：探针任务以 TIMEOUT 归档的男方消息数',
    probe_timeout_rate_7d               decimal(19,6)  comment '近 7 日探针超时率：probe_timeout_cnt_7d 除以近 7 日黄红探针消息数（pending+probe，PRD 分母 pending_probe_msg_cnt_7d）；超时按该消息最新一条 probe 任务判定，分母为 0 时为 NULL',
    reply_interval_p50_sec_1d           decimal(19,6)  comment '当日真人回复延迟 P50，秒：pair 级首条 report-reply 相对首条净消息的延迟（sent_at >= 首条净消息时间）',
    reply_interval_p50_sec_7d           decimal(19,6)  comment '近 7 日真人回复延迟 P50，秒：口径同当日',
    reply_interval_p50_sec_30d          decimal(19,6)  comment '近 30 日真人回复延迟 P50，秒：口径同当日',
    concurrent_chat_male_uv_1d          bigint         comment '当日并行会话男用户数：给该女发送净消息（content_type <> 99）的去重男用户数',
    concurrent_chat_male_uv_7d          bigint         comment '近 7 日并行会话男用户数：发送净消息的去重男用户数',
    auto_reply_share_1d                 decimal(19,6)  comment '当日自动代回消息占比：source_tag = green-auto-send 条数除以 female_host 净消息条数，分母为 0 时为 NULL',
    auto_reply_share_7d                 decimal(19,6)  comment '近 7 日自动代回消息占比：口径同当日',
    red_conv_cnt                        bigint         comment '当前红灯会话数：会话状态为 RED 的去重会话数（截至取数时点）',
    yellow_conv_cnt                     bigint         comment '当前黄灯会话数：会话状态为 YELLOW 的去重会话数',
    dist_stopped_conv_cnt               bigint         comment '当前停分发会话数：distribution_stopped = true 的去重会话数',
    earnings_paused_conv_cnt            bigint         comment '当前暂停收益会话数：earnings_paused = true 的去重会话数',
    video_le_1s_hangup_rate_1d          decimal(19,6)  comment '当日视频 0-1 秒秒挂率：全部 PAID VIDEO_CALL 男发真人单中 call_duration<=1 的单数除以 PAID 单数，分母为 0 时为 NULL',
    video_le_1s_hangup_rate_7d          decimal(19,6)  comment '近 7 日视频 0-1 秒秒挂率：口径同当日',
    video_le_1s_hangup_rate_30d         decimal(19,6)  comment '近 30 日视频 0-1 秒秒挂率：口径同当日',
    blocked_by_male_uv_7d               bigint         comment '近 7 日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重',
    break_msg_cnt_1d                    bigint         comment '当日击穿次数（该女发起）：strategy 为 pity_random、pity_random_v2 的消息条数',
    break_male_uv_1d                    bigint         comment '当日击穿触达男用户数：被该女击穿的男用户去重数',
    break_reply_rate_1d                 decimal(19,6)  comment '当日击穿回复率（代理口径）：击穿后同会话出现任意男方消息的会话数除以当日击穿会话数，分母为 0 时为 NULL',
    day_dog_msg_cnt_1d                  bigint         comment '当日舔狗击穿消息数（该女发起，strategy = pity_random_v2）',
    hour_dog_burst_cnt_1d               bigint         comment '当日小时爆发舔狗次数：单小时内给同一男发 >= 2 条 pity_random_v2 消息的小时男用户组合数',
    followup_msg_cnt_1d                 bigint         comment '当日追发消息数（服务端定时追发，strategy 为 timed_followup_minute、timed_followup_hour、timed_followup_day）',
    card_show_pd_1d                     bigint         comment '当日划卡曝光人·天：matchpage_card_show 或 matchtab_target_show_card 的目标为该女、按 ssid 按天去重',
    card_show_pd_7d                     bigint         comment '近 7 日划卡曝光人·天',
    card_show_pd_30d                    bigint         comment '近 30 日划卡曝光人·天',
    card_click_pd_1d                    bigint         comment '当日划卡点击人·天：卡面点击或进入主页事件的目标为该女、按 ssid 按天去重',
    card_click_pd_7d                    bigint         comment '近 7 日划卡点击人·天',
    card_click_pd_30d                   bigint         comment '近 30 日划卡点击人·天',
    list_show_pd_1d                     bigint         comment '当日列表曝光人·天：matchtab_target_show_list 的目标为该女、按 ssid 按天去重',
    list_show_pd_7d                     bigint         comment '近 7 日列表曝光人·天',
    list_show_pd_30d                    bigint         comment '近 30 日列表曝光人·天',
    list_click_pd_1d                    bigint         comment '当日列表点击人·天：列表招呼、喜欢、进入主页等事件的目标为该女、按 ssid 按天去重',
    list_click_pd_7d                    bigint         comment '近 7 日列表点击人·天',
    list_click_pd_30d                   bigint         comment '近 30 日列表点击人·天',
    swipe_exposed_cnt_1d                bigint         comment '当日服务端被划卡曝光次数：作为 target_id 且 target_type = female_user 的划卡记录数',
    swipe_right_cnt_1d                  bigint         comment '当日服务端被右滑次数：is_like = true 的划卡记录数',
    swipe_right_rate_1d                 decimal(19,6)  comment '当日服务端被右滑率：swipe_right_cnt_1d 除以 swipe_exposed_cnt_1d，曝光为 0 时为 NULL',
    swipe_exposed_cnt_7d                bigint         comment '近 7 日服务端被划卡曝光次数',
    swipe_right_cnt_7d                  bigint         comment '近 7 日服务端被右滑次数',
    swipe_right_rate_7d                 decimal(19,6)  comment '近 7 日服务端被右滑率，曝光为 0 时为 NULL',
    swipe_exposed_cnt_30d               bigint         comment '近 30 日服务端被划卡曝光次数',
    swipe_right_cnt_30d                 bigint         comment '近 30 日服务端被右滑次数',
    swipe_right_rate_30d                decimal(19,6)  comment '近 30 日服务端被右滑率，曝光为 0 时为 NULL',
    card_prior_7d                       decimal(19,6)  comment '右滑率先验（全体女端共用，近 7 日）：划卡点击人·天合计除以划卡曝光人·天合计',
    list_prior_7d                       decimal(19,6)  comment '招呼率先验（全体女端共用，近 7 日）：列表点击人·天合计除以列表曝光人·天合计',
    swipe_index_7d                      decimal(19,6)  comment '右滑指数（贝叶斯平滑）：(card_click_pd_7d + 50 × card_prior_7d) / (card_show_pd_7d + 50)',
    greet_index_7d                      decimal(19,6)  comment '招呼指数（贝叶斯平滑）：(list_click_pd_7d + 50 × list_prior_7d) / (list_show_pd_7d + 50)',
    profile_welcome_7d                  decimal(19,6)  comment 'welcome 指数：0.5 × swipe_index_7d + 0.5 × greet_index_7d',
    chat_round_cnt_1d                   bigint         comment '当日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计',
    chat_round_cnt_30d                  bigint         comment '近 30 日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计',
    chat_uv_1d                          bigint         comment '当日对话会话数（distinct chat_id，仅女方实际发言过的会话）',
    chat_uv_30d                         bigint         comment '近 30 日对话会话数（distinct chat_id，仅女方实际发言过的会话）',
    reply_uv_1d                         bigint         comment '当日被回复过至少 1 轮的会话数',
    reply_uv_30d                        bigint         comment '近 30 日被回复过至少 1 轮的会话数',
    reply_rate_1d                       decimal(19,6)  comment '当日被回复率：reply_uv_1d 除以 chat_uv_1d，NULL 表示当日没聊过天',
    reply_rate_30d                      decimal(19,6)  comment '近 30 日被回复率：reply_uv_30d 除以 chat_uv_30d，NULL 表示窗口内没聊过天',
    reply_10_rounds_uv_1d               bigint         comment '当日回复轮数 >= 10 的会话数',
    reply_10_rounds_uv_30d              bigint         comment '近 30 日回复轮数 >= 10 的会话数',
    reply_50_rounds_uv_1d               bigint         comment '当日回复轮数 >= 50 的会话数',
    reply_50_rounds_uv_30d              bigint         comment '近 30 日回复轮数 >= 50 的会话数',
    ig_online_duration_1d               bigint         comment '当日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG）',
    ig_online_duration_30d              bigint         comment '近 30 日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG）',
    withdraw_apply_cnt_1d               bigint         comment '当日提现申请单数（全部状态，含 0 金额）',
    withdraw_apply_cnt_30d              bigint         comment '近 30 日提现申请单数（全部状态，含 0 金额）',
    probe_timeout_cnt_1d                bigint         comment '当日探针超时未回条数：探针任务以 TIMEOUT 归档的男方消息数',
    probe_timeout_cnt_30d               bigint         comment '近 30 日探针超时未回条数：探针任务以 TIMEOUT 归档的男方消息数',
    probe_timeout_rate_1d               decimal(19,6)  comment '当日探针超时率：probe_timeout_cnt_1d 除以当日黄红探针消息数（pending+probe），分母为 0 时为 NULL',
    probe_timeout_rate_30d              decimal(19,6)  comment '近 30 日探针超时率：probe_timeout_cnt_30d 除以近 30 日黄红探针消息数（pending+probe），分母为 0 时为 NULL',
    blocked_by_male_uv_1d               bigint         comment '当日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重',
    blocked_by_male_uv_30d              bigint         comment '近 30 日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重',
    concurrent_chat_male_uv_30d         bigint         comment '近 30 日并行会话男用户数：发送净消息的去重男用户数',
    auto_reply_share_30d                decimal(19,6)  comment '近 30 日自动代回消息占比：source_tag = green-auto-send 条数除以 female_host 净消息条数，分母为 0 时为 NULL',
    card_prior_1d                       decimal(19,6)  comment '右滑率先验（全体女端共用，当日）：划卡点击人·天合计除以划卡曝光人·天合计',
    card_prior_30d                      decimal(19,6)  comment '右滑率先验（全体女端共用，近 30 日）：划卡点击人·天合计除以划卡曝光人·天合计',
    list_prior_1d                       decimal(19,6)  comment '招呼率先验（全体女端共用，当日）：列表点击人·天合计除以列表曝光人·天合计',
    list_prior_30d                      decimal(19,6)  comment '招呼率先验（全体女端共用，近 30 日）：列表点击人·天合计除以列表曝光人·天合计',
    swipe_index_1d                      decimal(19,6)  comment '右滑指数（贝叶斯平滑，当日）：(card_click_pd_1d + 50 × card_prior_1d) / (card_show_pd_1d + 50)',
    swipe_index_30d                     decimal(19,6)  comment '右滑指数（贝叶斯平滑，近 30 日）：(card_click_pd_30d + 50 × card_prior_30d) / (card_show_pd_30d + 50)',
    greet_index_1d                      decimal(19,6)  comment '招呼指数（贝叶斯平滑，当日）：(list_click_pd_1d + 50 × list_prior_1d) / (list_show_pd_1d + 50)',
    greet_index_30d                     decimal(19,6)  comment '招呼指数（贝叶斯平滑，近 30 日）：(list_click_pd_30d + 50 × list_prior_30d) / (list_show_pd_30d + 50)',
    profile_welcome_1d                  decimal(19,6)  comment 'welcome 指数（当日）：0.5 × swipe_index_1d + 0.5 × greet_index_1d',
    profile_welcome_30d                 decimal(19,6)  comment 'welcome 指数（近 30 日）：0.5 × swipe_index_30d + 0.5 × greet_index_30d'
)
comment '女端用户画像宽表：一行一个 PWA 女用户（haven_pwa、savvy、savvy_android、earningai_android），覆盖基础画像、供给质量、活跃、收益提现、视频接单、消息履约、风控、击穿、曝光与先验指数'
partitioned by (pt string comment '快照日期 yyyyMMdd（美东）')
stored as aliorc
lifecycle 36500;

with msg_scan as (
    -- 统计范围内的消息：男方净消息（剔除信令与非内容消息）+ 女端全部消息
    select
        message_id,
        case
            when chat_id rlike '^chat:[0-9]+:[0-9]+$'
            then concat(
                'chat:',
                cast(least(cast(split(chat_id, ':')[1] as bigint), cast(split(chat_id, ':')[2] as bigint)) as string),
                ':',
                cast(greatest(cast(split(chat_id, ':')[1] as bigint), cast(split(chat_id, ':')[2] as bigint)) as string)
            )
            else chat_id
        end as chat_id,
        from_user_id,
        to_user_id,
        sender_role,
        content_type,
        sub_type,
        strategy,
        source_tag,
        sent_at,
        reply_to_message_id,
        biz_day,
        biz_hour
    from (
        select
            message_id,
            chat_id,
            from_user_id,
            to_user_id,
            sender_role,
            content_type,
            sub_type,
            strategy,
            source_tag,
            sent_at,
            get_json_object(biz_ext, '$.fromMessageId') as reply_to_message_id,
            to_char(sent_at, 'yyyyMMdd', 'America/New_York') as biz_day,
            to_char(sent_at, 'yyyyMMddHH', 'America/New_York') as biz_hour
        from sitindw.dwd_sitin_message_hi
        where pt between concat(to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd'), '00') and concat(to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), 7, 'dd'), 'yyyyMMdd'), '23')
          and sender_role in ('real_male', 'female_host')
          and sent_at is not null
          and to_char(sent_at, 'yyyyMMdd', 'America/New_York') >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd')
          and to_char(sent_at, 'yyyyMMdd', 'America/New_York') <= '${bizdate}'
    ) t
    where (sender_role = 'real_male' and coalesce(content_type, 0) <> 99 and coalesce(sub_type, '') not in ('Status', 'av_call', 'IncreaseChatRound'))
      or sender_role = 'female_host'
)

insert overwrite table dws_female_profile_wide_df partition (pt = '${bizdate}')
select
    t1.user_id,
    t2.app_id,
    t1.app_name,
    t2.platform,
    t1.created_at,
    t1.register_type,
    t1.cai_user_type,
    t1.country,
    t1.age,
    t1.user_source,
    t1.face_score,
    t1.face_score_type,
    t1.sexual_score,
    t1.`condition` as condition_code,
    t1.sus_bot as suspect_bot_score,
    t4.call_order_rank_7d,
    t1.is_face_verified,
    t1.is_pwa_video_verify,
    t1.regulation_status,
    t1.longitude,
    t1.latitude,
    t1.last_visit_time,
    t1.last_visit_date,
    coalesce(t3.online_duration_1d, 0) as online_duration_1d,
    coalesce(t3.online_duration_7d, 0) as online_duration_7d,
    coalesce(t3.online_duration_30d, 0) as online_duration_30d,
    coalesce(t3.live_online_duration_1d, 0) as live_online_duration_1d,
    coalesce(t3.live_online_duration_7d, 0) as live_online_duration_7d,
    coalesce(t3.live_online_duration_30d, 0) as live_online_duration_30d,
    coalesce(t3.active_days_7d, 0) as active_days_7d,
    coalesce(t3.active_days_30d, 0) as active_days_30d,
    coalesce(t3.live_days_7d, 0) as live_days_7d,
    coalesce(t3.live_days_30d, 0) as live_days_30d,
    cast(cast(coalesce(t4.paid_valid_duration_1d, 0) as double) / nullif(t3.live_online_duration_1d, 0) as decimal(19,6)) as live_call_util_rate_1d,
    cast(cast(coalesce(t4.paid_valid_duration_7d, 0) as double) / nullif(t3.live_online_duration_7d, 0) as decimal(19,6)) as live_call_util_rate_7d,
    cast(cast(coalesce(t4.paid_valid_duration_30d, 0) as double) / nullif(t3.live_online_duration_30d, 0) as decimal(19,6)) as live_call_util_rate_30d,
    coalesce(t5.is_ig_active_1d, 0) as is_ig_active_1d,
    coalesce(t5.ig_online_duration_7d, 0) as ig_online_duration_7d,
    coalesce(t6.total_income_usd_1d, cast(0 as decimal(19,6))) as total_income_usd_1d,
    coalesce(t6.total_income_usd_7d, cast(0 as decimal(19,6))) as total_income_usd_7d,
    coalesce(t6.total_income_usd_30d, cast(0 as decimal(19,6))) as total_income_usd_30d,
    coalesce(t6.video_income_usd_1d, cast(0 as decimal(19,6))) as video_income_usd_1d,
    coalesce(t6.video_income_usd_7d, cast(0 as decimal(19,6))) as video_income_usd_7d,
    coalesce(t6.video_income_usd_30d, cast(0 as decimal(19,6))) as video_income_usd_30d,
    coalesce(t6.message_income_usd_1d, cast(0 as decimal(19,6))) as message_income_usd_1d,
    coalesce(t6.message_income_usd_7d, cast(0 as decimal(19,6))) as message_income_usd_7d,
    coalesce(t6.message_income_usd_30d, cast(0 as decimal(19,6))) as message_income_usd_30d,
    coalesce(t7.withdraw_apply_amount_usd_1d, cast(0 as decimal(19,6))) as withdraw_apply_amount_usd_1d,
    coalesce(t7.withdraw_apply_amount_usd_7d, cast(0 as decimal(19,6))) as withdraw_apply_amount_usd_7d,
    coalesce(t7.withdraw_apply_amount_usd_30d, cast(0 as decimal(19,6))) as withdraw_apply_amount_usd_30d,
    coalesce(t7.withdraw_apply_cnt_7d, 0) as withdraw_apply_cnt_7d,
    coalesce(t7.cum_withdraw_amount_usd, cast(0 as decimal(19,6))) as cum_withdraw_amount_usd,
    if(coalesce(t7.cum_withdraw_amount_usd, 0) >= 50, 1, 0) as is_chengcai,
    t7.first_withdraw_time,
    coalesce(t3.video_ring_exposure_count_1d, 0) as video_ring_exposure_count_1d,
    coalesce(t3.video_ring_exposure_count_7d, 0) as video_ring_exposure_count_7d,
    coalesce(t3.video_ring_exposure_count_30d, 0) as video_ring_exposure_count_30d,
    coalesce(t3.video_ring_click_count_1d, 0) as video_ring_click_count_1d,
    coalesce(t3.video_ring_click_count_7d, 0) as video_ring_click_count_7d,
    coalesce(t3.video_ring_click_count_30d, 0) as video_ring_click_count_30d,
    cast(cast(t3.video_ring_click_count_1d as double) / nullif(t3.video_ring_exposure_count_1d, 0) as decimal(19,6)) as video_ring_ctr_1d,
    cast(cast(t3.video_ring_click_count_7d as double) / nullif(t3.video_ring_exposure_count_7d, 0) as decimal(19,6)) as video_ring_ctr_7d,
    cast(cast(t3.video_ring_click_count_30d as double) / nullif(t3.video_ring_exposure_count_30d, 0) as decimal(19,6)) as video_ring_ctr_30d,
    coalesce(t4.video_connect_receive_cnt_1d, 0) as video_connect_receive_cnt_1d,
    coalesce(t4.video_connect_receive_cnt_7d, 0) as video_connect_receive_cnt_7d,
    coalesce(t4.video_connect_receive_cnt_30d, 0) as video_connect_receive_cnt_30d,
    coalesce(t3.receive_video_count_1d, 0) as receive_video_count_1d,
    coalesce(t3.receive_video_count_7d, 0) as receive_video_count_7d,
    coalesce(t3.receive_video_count_30d, 0) as receive_video_count_30d,
    coalesce(t4.video_accept_cnt_1d, 0) as video_accept_cnt_1d,
    coalesce(t4.video_accept_cnt_7d, 0) as video_accept_cnt_7d,
    coalesce(t4.video_accept_cnt_30d, 0) as video_accept_cnt_30d,
    coalesce(t4.video_reject_cnt_1d, 0) as video_reject_cnt_1d,
    coalesce(t4.video_reject_cnt_7d, 0) as video_reject_cnt_7d,
    coalesce(t4.video_reject_cnt_30d, 0) as video_reject_cnt_30d,
    coalesce(t4.video_accept_cnt_1d, 0) as video_connect_succ_cnt_1d,
    coalesce(t4.video_accept_cnt_7d, 0) as video_connect_succ_cnt_7d,
    coalesce(t4.video_accept_cnt_30d, 0) as video_connect_succ_cnt_30d,
    coalesce(t4.video_valid_connect_cnt_1d, 0) as video_valid_connect_cnt_1d,
    coalesce(t4.video_valid_connect_cnt_7d, 0) as video_valid_connect_cnt_7d,
    coalesce(t4.video_valid_connect_cnt_30d, 0) as video_valid_connect_cnt_30d,
    cast(cast(t4.video_accept_cnt_1d as double) / nullif(t4.video_connect_receive_cnt_1d, 0) as decimal(19,6)) as video_accept_rate_1d,
    cast(cast(t4.video_accept_cnt_7d as double) / nullif(t4.video_connect_receive_cnt_7d, 0) as decimal(19,6)) as video_accept_rate_7d,
    cast(cast(t4.video_accept_cnt_30d as double) / nullif(t4.video_connect_receive_cnt_30d, 0) as decimal(19,6)) as video_accept_rate_30d,
    coalesce(t4.video_connect_call_duration_1d, 0) as video_connect_call_duration_1d,
    coalesce(t4.video_connect_call_duration_7d, 0) as video_connect_call_duration_7d,
    coalesce(t4.video_connect_call_duration_30d, 0) as video_connect_call_duration_30d,
    cast(cast(t4.video_connect_call_duration_1d as double) / nullif(t4.video_duration_sample_cnt_1d, 0) as decimal(19,6)) as avg_video_connect_call_duration_1d,
    cast(cast(t4.video_connect_call_duration_7d as double) / nullif(t4.video_duration_sample_cnt_7d, 0) as decimal(19,6)) as avg_video_connect_call_duration_7d,
    cast(cast(t4.video_connect_call_duration_30d as double) / nullif(t4.video_duration_sample_cnt_30d, 0) as decimal(19,6)) as avg_video_connect_call_duration_30d,
    coalesce(t9.chat_round_cnt_7d, 0) as chat_round_cnt_7d,
    coalesce(t9.chat_uv_7d, 0) as chat_uv_7d,
    coalesce(t9.reply_uv_7d, 0) as reply_uv_7d,
    cast(cast(t9.reply_uv_7d as double) / nullif(t9.chat_uv_7d, 0) as decimal(19,6)) as reply_rate_7d,
    coalesce(t9.reply_10_rounds_uv_7d, 0) as reply_10_rounds_uv_7d,
    coalesce(t9.reply_50_rounds_uv_7d, 0) as reply_50_rounds_uv_7d,
    case when coalesce(t9.chat_uv_7d, 0) > 0 then cast(percent_rank() over (partition by if(coalesce(t9.chat_uv_7d, 0) > 0, 1, 0) order by cast(t9.reply_uv_7d as double) / nullif(t9.chat_uv_7d, 0) desc) as decimal(19,6)) end as reply_rate_percentile_7d,
    coalesce(t8.pending_probe_msg_cnt_1d, 0) + coalesce(t13.social_msg_cnt_1d, 0) as receive_msg_cnt_1d,
    coalesce(t8.pending_probe_msg_cnt_7d, 0) + coalesce(t13.social_msg_cnt_7d, 0) as receive_msg_cnt_7d,
    coalesce(t8.pending_probe_msg_cnt_30d, 0) + coalesce(t13.social_msg_cnt_30d, 0) as receive_msg_cnt_30d,
    coalesce(t8.replied_msg_cnt_1d, 0) as replied_msg_cnt_1d,
    coalesce(t8.replied_msg_cnt_7d, 0) as replied_msg_cnt_7d,
    coalesce(t8.replied_msg_cnt_30d, 0) as replied_msg_cnt_30d,
    cast(cast(t8.reply_sec_sum_1d as double) / nullif(t8.replied_valid_cnt_1d, 0) as decimal(19,6)) as avg_reply_interval_sec_1d,
    cast(cast(t8.reply_sec_sum_7d as double) / nullif(t8.replied_valid_cnt_7d, 0) as decimal(19,6)) as avg_reply_interval_sec_7d,
    cast(cast(t8.reply_sec_sum_30d as double) / nullif(t8.replied_valid_cnt_30d, 0) as decimal(19,6)) as avg_reply_interval_sec_30d,
    cast(cast(t8.replied_msg_cnt_1d as double) / nullif(coalesce(t8.pending_probe_msg_cnt_1d, 0) + coalesce(t13.social_msg_cnt_1d, 0), 0) as decimal(19,6)) as msg_reply_rate_1d,
    cast(cast(t8.replied_msg_cnt_7d as double) / nullif(coalesce(t8.pending_probe_msg_cnt_7d, 0) + coalesce(t13.social_msg_cnt_7d, 0), 0) as decimal(19,6)) as msg_reply_rate_7d,
    cast(cast(t8.replied_msg_cnt_30d as double) / nullif(coalesce(t8.pending_probe_msg_cnt_30d, 0) + coalesce(t13.social_msg_cnt_30d, 0), 0) as decimal(19,6)) as msg_reply_rate_30d,
    coalesce(t8.probe_timeout_cnt_7d, 0) as probe_timeout_cnt_7d,
    cast(cast(t8.probe_timeout_cnt_7d as double) / nullif(t8.pending_probe_msg_cnt_7d, 0) as decimal(19,6)) as probe_timeout_rate_7d,
    t10.reply_interval_p50_sec_1d,
    t10.reply_interval_p50_sec_7d,
    t10.reply_interval_p50_sec_30d,
    coalesce(t11.concurrent_chat_male_uv_1d, 0) as concurrent_chat_male_uv_1d,
    coalesce(t11.concurrent_chat_male_uv_7d, 0) as concurrent_chat_male_uv_7d,
    cast(cast(t11.auto_reply_cnt_1d as double) / nullif(t11.fh_net_msg_cnt_1d, 0) as decimal(19,6)) as auto_reply_share_1d,
    cast(cast(t11.auto_reply_cnt_7d as double) / nullif(t11.fh_net_msg_cnt_7d, 0) as decimal(19,6)) as auto_reply_share_7d,
    coalesce(t14.red_conv_cnt, 0) as red_conv_cnt,
    coalesce(t14.yellow_conv_cnt, 0) as yellow_conv_cnt,
    coalesce(t14.dist_stopped_conv_cnt, 0) as dist_stopped_conv_cnt,
    coalesce(t14.earnings_paused_conv_cnt, 0) as earnings_paused_conv_cnt,
    cast(cast(t4.le1s_cnt_1d as double) / nullif(t4.paid_video_cnt_1d, 0) as decimal(19,6)) as video_le_1s_hangup_rate_1d,
    cast(cast(t4.le1s_cnt_7d as double) / nullif(t4.paid_video_cnt_7d, 0) as decimal(19,6)) as video_le_1s_hangup_rate_7d,
    cast(cast(t4.le1s_cnt_30d as double) / nullif(t4.paid_video_cnt_30d, 0) as decimal(19,6)) as video_le_1s_hangup_rate_30d,
    coalesce(t15.blocked_by_male_uv_7d, 0) as blocked_by_male_uv_7d,
    coalesce(t11.break_msg_cnt_1d, 0) as break_msg_cnt_1d,
    coalesce(t11.break_male_uv_1d, 0) as break_male_uv_1d,
    cast(cast(t11.replied_pair_cnt as double) / nullif(t11.break_pair_cnt, 0) as decimal(19,6)) as break_reply_rate_1d,
    coalesce(t11.day_dog_msg_cnt_1d, 0) as day_dog_msg_cnt_1d,
    coalesce(t12.hour_dog_burst_cnt_1d, 0) as hour_dog_burst_cnt_1d,
    coalesce(t11.followup_msg_cnt_1d, 0) as followup_msg_cnt_1d,
    coalesce(t16.card_show_pd_1d, 0) as card_show_pd_1d,
    coalesce(t16.card_show_pd_7d, 0) as card_show_pd_7d,
    coalesce(t16.card_show_pd_30d, 0) as card_show_pd_30d,
    coalesce(t16.card_click_pd_1d, 0) as card_click_pd_1d,
    coalesce(t16.card_click_pd_7d, 0) as card_click_pd_7d,
    coalesce(t16.card_click_pd_30d, 0) as card_click_pd_30d,
    coalesce(t16.list_show_pd_1d, 0) as list_show_pd_1d,
    coalesce(t16.list_show_pd_7d, 0) as list_show_pd_7d,
    coalesce(t16.list_show_pd_30d, 0) as list_show_pd_30d,
    coalesce(t16.list_click_pd_1d, 0) as list_click_pd_1d,
    coalesce(t16.list_click_pd_7d, 0) as list_click_pd_7d,
    coalesce(t16.list_click_pd_30d, 0) as list_click_pd_30d,
    coalesce(t17.swipe_exposed_cnt_1d, 0) as swipe_exposed_cnt_1d,
    coalesce(t17.swipe_right_cnt_1d, 0) as swipe_right_cnt_1d,
    cast(cast(t17.swipe_right_cnt_1d as double) / nullif(t17.swipe_exposed_cnt_1d, 0) as decimal(19,6)) as swipe_right_rate_1d,
    coalesce(t17.swipe_exposed_cnt_7d, 0) as swipe_exposed_cnt_7d,
    coalesce(t17.swipe_right_cnt_7d, 0) as swipe_right_cnt_7d,
    cast(cast(t17.swipe_right_cnt_7d as double) / nullif(t17.swipe_exposed_cnt_7d, 0) as decimal(19,6)) as swipe_right_rate_7d,
    coalesce(t17.swipe_exposed_cnt_30d, 0) as swipe_exposed_cnt_30d,
    coalesce(t17.swipe_right_cnt_30d, 0) as swipe_right_cnt_30d,
    cast(cast(t17.swipe_right_cnt_30d as double) / nullif(t17.swipe_exposed_cnt_30d, 0) as decimal(19,6)) as swipe_right_rate_30d,
    cast(cast(sum(coalesce(t16.card_click_pd_7d, 0)) over () as double) / nullif(sum(coalesce(t16.card_show_pd_7d, 0)) over (), 0) as decimal(19,6)) as card_prior_7d,
    cast(cast(sum(coalesce(t16.list_click_pd_7d, 0)) over () as double) / nullif(sum(coalesce(t16.list_show_pd_7d, 0)) over (), 0) as decimal(19,6)) as list_prior_7d,
    cast((coalesce(t16.card_click_pd_7d, 0) + 50 * cast(cast(sum(coalesce(t16.card_click_pd_7d, 0)) over () as double) / nullif(sum(coalesce(t16.card_show_pd_7d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.card_show_pd_7d, 0) + 50) as decimal(19,6)) as swipe_index_7d,
    cast((coalesce(t16.list_click_pd_7d, 0) + 50 * cast(cast(sum(coalesce(t16.list_click_pd_7d, 0)) over () as double) / nullif(sum(coalesce(t16.list_show_pd_7d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.list_show_pd_7d, 0) + 50) as decimal(19,6)) as greet_index_7d,
    cast(0.5 * (coalesce(t16.card_click_pd_7d, 0) + 50 * cast(cast(sum(coalesce(t16.card_click_pd_7d, 0)) over () as double) / nullif(sum(coalesce(t16.card_show_pd_7d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.card_show_pd_7d, 0) + 50) + 0.5 * (coalesce(t16.list_click_pd_7d, 0) + 50 * cast(cast(sum(coalesce(t16.list_click_pd_7d, 0)) over () as double) / nullif(sum(coalesce(t16.list_show_pd_7d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.list_show_pd_7d, 0) + 50) as decimal(19,6)) as profile_welcome_7d,
    coalesce(t9.chat_round_cnt_1d, 0) as chat_round_cnt_1d,
    coalesce(t9.chat_round_cnt_30d, 0) as chat_round_cnt_30d,
    coalesce(t9.chat_uv_1d, 0) as chat_uv_1d,
    coalesce(t9.chat_uv_30d, 0) as chat_uv_30d,
    coalesce(t9.reply_uv_1d, 0) as reply_uv_1d,
    coalesce(t9.reply_uv_30d, 0) as reply_uv_30d,
    cast(cast(t9.reply_uv_1d as double) / nullif(t9.chat_uv_1d, 0) as decimal(19,6)) as reply_rate_1d,
    cast(cast(t9.reply_uv_30d as double) / nullif(t9.chat_uv_30d, 0) as decimal(19,6)) as reply_rate_30d,
    coalesce(t9.reply_10_rounds_uv_1d, 0) as reply_10_rounds_uv_1d,
    coalesce(t9.reply_10_rounds_uv_30d, 0) as reply_10_rounds_uv_30d,
    coalesce(t9.reply_50_rounds_uv_1d, 0) as reply_50_rounds_uv_1d,
    coalesce(t9.reply_50_rounds_uv_30d, 0) as reply_50_rounds_uv_30d,
    coalesce(t5.ig_online_duration_1d, 0) as ig_online_duration_1d,
    coalesce(t5.ig_online_duration_30d, 0) as ig_online_duration_30d,
    coalesce(t7.withdraw_apply_cnt_1d, 0) as withdraw_apply_cnt_1d,
    coalesce(t7.withdraw_apply_cnt_30d, 0) as withdraw_apply_cnt_30d,
    coalesce(t8.probe_timeout_cnt_1d, 0) as probe_timeout_cnt_1d,
    coalesce(t8.probe_timeout_cnt_30d, 0) as probe_timeout_cnt_30d,
    cast(cast(t8.probe_timeout_cnt_1d as double) / nullif(t8.pending_probe_msg_cnt_1d, 0) as decimal(19,6)) as probe_timeout_rate_1d,
    cast(cast(t8.probe_timeout_cnt_30d as double) / nullif(t8.pending_probe_msg_cnt_30d, 0) as decimal(19,6)) as probe_timeout_rate_30d,
    coalesce(t15.blocked_by_male_uv_1d, 0) as blocked_by_male_uv_1d,
    coalesce(t15.blocked_by_male_uv_30d, 0) as blocked_by_male_uv_30d,
    coalesce(t11.concurrent_chat_male_uv_30d, 0) as concurrent_chat_male_uv_30d,
    cast(cast(t11.auto_reply_cnt_30d as double) / nullif(t11.fh_net_msg_cnt_30d, 0) as decimal(19,6)) as auto_reply_share_30d,
    cast(cast(sum(coalesce(t16.card_click_pd_1d, 0)) over () as double) / nullif(sum(coalesce(t16.card_show_pd_1d, 0)) over (), 0) as decimal(19,6)) as card_prior_1d,
    cast(cast(sum(coalesce(t16.card_click_pd_30d, 0)) over () as double) / nullif(sum(coalesce(t16.card_show_pd_30d, 0)) over (), 0) as decimal(19,6)) as card_prior_30d,
    cast(cast(sum(coalesce(t16.list_click_pd_1d, 0)) over () as double) / nullif(sum(coalesce(t16.list_show_pd_1d, 0)) over (), 0) as decimal(19,6)) as list_prior_1d,
    cast(cast(sum(coalesce(t16.list_click_pd_30d, 0)) over () as double) / nullif(sum(coalesce(t16.list_show_pd_30d, 0)) over (), 0) as decimal(19,6)) as list_prior_30d,
    cast((coalesce(t16.card_click_pd_1d, 0) + 50 * cast(cast(sum(coalesce(t16.card_click_pd_1d, 0)) over () as double) / nullif(sum(coalesce(t16.card_show_pd_1d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.card_show_pd_1d, 0) + 50) as decimal(19,6)) as swipe_index_1d,
    cast((coalesce(t16.card_click_pd_30d, 0) + 50 * cast(cast(sum(coalesce(t16.card_click_pd_30d, 0)) over () as double) / nullif(sum(coalesce(t16.card_show_pd_30d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.card_show_pd_30d, 0) + 50) as decimal(19,6)) as swipe_index_30d,
    cast((coalesce(t16.list_click_pd_1d, 0) + 50 * cast(cast(sum(coalesce(t16.list_click_pd_1d, 0)) over () as double) / nullif(sum(coalesce(t16.list_show_pd_1d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.list_show_pd_1d, 0) + 50) as decimal(19,6)) as greet_index_1d,
    cast((coalesce(t16.list_click_pd_30d, 0) + 50 * cast(cast(sum(coalesce(t16.list_click_pd_30d, 0)) over () as double) / nullif(sum(coalesce(t16.list_show_pd_30d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.list_show_pd_30d, 0) + 50) as decimal(19,6)) as greet_index_30d,
    cast(0.5 * (coalesce(t16.card_click_pd_1d, 0) + 50 * cast(cast(sum(coalesce(t16.card_click_pd_1d, 0)) over () as double) / nullif(sum(coalesce(t16.card_show_pd_1d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.card_show_pd_1d, 0) + 50) + 0.5 * (coalesce(t16.list_click_pd_1d, 0) + 50 * cast(cast(sum(coalesce(t16.list_click_pd_1d, 0)) over () as double) / nullif(sum(coalesce(t16.list_show_pd_1d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.list_show_pd_1d, 0) + 50) as decimal(19,6)) as profile_welcome_1d,
    cast(0.5 * (coalesce(t16.card_click_pd_30d, 0) + 50 * cast(cast(sum(coalesce(t16.card_click_pd_30d, 0)) over () as double) / nullif(sum(coalesce(t16.card_show_pd_30d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.card_show_pd_30d, 0) + 50) + 0.5 * (coalesce(t16.list_click_pd_30d, 0) + 50 * cast(cast(sum(coalesce(t16.list_click_pd_30d, 0)) over () as double) / nullif(sum(coalesce(t16.list_show_pd_30d, 0)) over (), 0) as decimal(19,6))) / (coalesce(t16.list_show_pd_30d, 0) + 50) as decimal(19,6)) as profile_welcome_30d
from (
    -- 女端用户池：四包 + gender + cai_user_type + 未注销 + 注册不晚于 bizdate；买量渠道取 ug 画像维表
    select
        t1.user_id,
        coalesce(nullif(lower(trim(t1.app_name)), ''), 'unknown') as app_name,
        t1.created_at,
        case
            when t1.created_at is null or trim(t1.created_at) = '' then cast(null as string)
            when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), cast(to_date(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as date), 'dd') <= 0 then 'new_today'
            when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), cast(to_date(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as date), 'dd') between 1 and 7 then 'new_1_7d'
            else 'new_gt_7d'
        end as register_type,
        t1.cai_user_type,
        t1.country,
        t1.age,
        coalesce(nullif(trim(t2.channel), ''), nullif(trim(t1.user_source), '')) as user_source,
        case when t1.face_score rlike '^[0-9]+$' then cast(t1.face_score as bigint) else cast(null as bigint) end as face_score,
        case when t1.face_score rlike '^[0-9]+$' and cast(t1.face_score as bigint) >= 70 then 'pretty' else 'non_pretty' end as face_score_type,
        case when t1.sexual_score rlike '^-?[0-9]+$' then cast(t1.sexual_score as bigint) else cast(null as bigint) end as sexual_score,
        case when t1.`condition` rlike '^-?[0-9]+$' then cast(t1.`condition` as bigint) else cast(null as bigint) end as `condition`,
        case when t1.sus_bot rlike '^-?[0-9]+$' then cast(t1.sus_bot as bigint) else cast(null as bigint) end as sus_bot,
        t1.is_face_verified,
        t1.is_pwa_video_verify,
        t1.regulation_status,
        case when t1.longitude rlike '^-?[0-9]+(\\.[0-9]+)?$' and cast(t1.longitude as double) between -180 and 180 then cast(t1.longitude as double) else cast(null as double) end as longitude,
        case when t1.latitude rlike '^-?[0-9]+(\\.[0-9]+)?$' and cast(t1.latitude as double) between -90 and 90 then cast(t1.latitude as double) else cast(null as double) end as latitude,
        nullif(trim(t1.last_visit_time), '') as last_visit_time,
        case when t1.last_visit_time is null or trim(t1.last_visit_time) = '' then cast(null as string) else to_char(to_date(t1.last_visit_time, 'yyyy-MM-dd HH:mi:ss'), 'yyyy-MM-dd') end as last_visit_date
    from sitindw.dim_user_info_df t1
    left join (
        select
            user_id,
            max_by(channel, concat(attr_time, '|', channel)) as channel
        from sitindw.dws_user_ug_profile_df
        where pt = max_pt('sitindw.dws_user_ug_profile_df')
          and user_id is not null
          and channel is not null
          and trim(channel) <> ''
        group by user_id
    ) t2 on t2.user_id = t1.user_id
    where t1.pt = '${bizdate}'
      and lower(trim(t1.app_name)) in ('haven_pwa', 'savvy', 'savvy_android', 'earningai_android')
      and t1.gender = 'female'
      and t1.cai_user_type = 'user'
      and t1.deleted_at is null
      and t1.user_id <> 0
      and (t1.created_at is null or trim(t1.created_at) = '' or cast(to_date(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as date) <= cast(to_date('${bizdate}', 'yyyyMMdd') as date))
) t1
left join (
    -- App 维表按 app_name 反查 app_id 与 platform；女端四包实测各只有一行
    select
        lower(trim(app_name)) as app_name_key,
        max(app_id) as app_id,
        max(platform) as platform
    from sitindw.dim_pub_app_df
    where pt = max_pt('sitindw.dim_pub_app_df')
      and app_name is not null
      and trim(app_name) <> ''
    group by lower(trim(app_name))
) t2 on t2.app_name_key = lower(trim(t1.app_name))
left join (
    -- 在线、Live、恋爱铃、接单触达：源表一行一个用户业务日，这里按用户汇总到 1/7/30 日窗口
    select
        user_id,
        sum(if(pt = '${bizdate}', online_duration, 0)) as online_duration_1d,
        sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), online_duration, 0)) as online_duration_7d,
        sum(online_duration) as online_duration_30d,
        sum(if(pt = '${bizdate}', live_online_duration, 0)) as live_online_duration_1d,
        sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), live_online_duration, 0)) as live_online_duration_7d,
        sum(live_online_duration) as live_online_duration_30d,
        count(distinct if(online_duration > 0 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), pt, null)) as active_days_7d,
        count(distinct if(online_duration > 0, pt, null)) as active_days_30d,
        count(distinct if(live_online_duration > 0 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), pt, null)) as live_days_7d,
        count(distinct if(live_online_duration > 0, pt, null)) as live_days_30d,
        sum(if(pt = '${bizdate}', video_ring_exposure_count, 0)) as video_ring_exposure_count_1d,
        sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), video_ring_exposure_count, 0)) as video_ring_exposure_count_7d,
        sum(video_ring_exposure_count) as video_ring_exposure_count_30d,
        sum(if(pt = '${bizdate}', video_ring_click_count, 0)) as video_ring_click_count_1d,
        sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), video_ring_click_count, 0)) as video_ring_click_count_7d,
        sum(video_ring_click_count) as video_ring_click_count_30d,
        sum(if(pt = '${bizdate}', receive_video_count, 0)) as receive_video_count_1d,
        sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), receive_video_count, 0)) as receive_video_count_7d,
        sum(receive_video_count) as receive_video_count_30d
    from sitindw.dws_user_pwa_behavior_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
      and user_id is not null
    group by user_id
) t3 on t3.user_id = t1.user_id
left join (
    -- 通话：被叫分发口径；call_order_rank 取近 7 日最近一单
    select
        user_id,
        sum(if(is_dispatch = 1 and pt = '${bizdate}', 1, 0)) as video_connect_receive_cnt_1d,
        sum(if(is_dispatch = 1 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as video_connect_receive_cnt_7d,
        sum(if(is_dispatch = 1, 1, 0)) as video_connect_receive_cnt_30d,
        sum(if(is_dispatch = 1 and call_duration > 0 and pt = '${bizdate}', 1, 0)) as video_accept_cnt_1d,
        sum(if(is_dispatch = 1 and call_duration > 0 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as video_accept_cnt_7d,
        sum(if(is_dispatch = 1 and call_duration > 0, 1, 0)) as video_accept_cnt_30d,
        sum(if(is_dispatch = 1 and is_reject = 1 and pt = '${bizdate}', 1, 0)) as video_reject_cnt_1d,
        sum(if(is_dispatch = 1 and is_reject = 1 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as video_reject_cnt_7d,
        sum(if(is_dispatch = 1 and is_reject = 1, 1, 0)) as video_reject_cnt_30d,
        sum(if(is_dispatch = 1 and `status` = 'PAID' and call_duration >= 5 and call_duration < 10000 and pt = '${bizdate}', 1, 0)) as video_valid_connect_cnt_1d,
        sum(if(is_dispatch = 1 and `status` = 'PAID' and call_duration >= 5 and call_duration < 10000 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as video_valid_connect_cnt_7d,
        sum(if(is_dispatch = 1 and `status` = 'PAID' and call_duration >= 5 and call_duration < 10000, 1, 0)) as video_valid_connect_cnt_30d,
        sum(if(is_dispatch = 1 and call_duration > 0 and call_duration < 10000 and pt = '${bizdate}', call_duration, 0)) as video_connect_call_duration_1d,
        sum(if(is_dispatch = 1 and call_duration > 0 and call_duration < 10000 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), call_duration, 0)) as video_connect_call_duration_7d,
        sum(if(is_dispatch = 1 and call_duration > 0 and call_duration < 10000, call_duration, 0)) as video_connect_call_duration_30d,
        sum(if(is_dispatch = 1 and call_duration > 0 and call_duration < 10000 and pt = '${bizdate}', 1, 0)) as video_duration_sample_cnt_1d,
        sum(if(is_dispatch = 1 and call_duration > 0 and call_duration < 10000 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as video_duration_sample_cnt_7d,
        sum(if(is_dispatch = 1 and call_duration > 0 and call_duration < 10000, 1, 0)) as video_duration_sample_cnt_30d,
        sum(if(is_paid_male = 1 and pt = '${bizdate}', 1, 0)) as paid_video_cnt_1d,
        sum(if(is_paid_male = 1 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as paid_video_cnt_7d,
        sum(if(is_paid_male = 1, 1, 0)) as paid_video_cnt_30d,
        sum(if(is_paid_male = 1 and call_duration <= 1 and pt = '${bizdate}', 1, 0)) as le1s_cnt_1d,
        sum(if(is_paid_male = 1 and call_duration <= 1 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as le1s_cnt_7d,
        sum(if(is_paid_male = 1 and call_duration <= 1, 1, 0)) as le1s_cnt_30d,
        sum(if(is_paid_valid = 1 and pt = '${bizdate}', call_duration, 0)) as paid_valid_duration_1d,
        sum(if(is_paid_valid = 1 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), call_duration, 0)) as paid_valid_duration_7d,
        sum(if(is_paid_valid = 1, call_duration, 0)) as paid_valid_duration_30d,
        max_by(case when is_paid_valid = 1 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then call_order_rank end, case when is_paid_valid = 1 and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then concat(created_at, '|', cast(call_order_rank as string)) end) as call_order_rank_7d
    from (
        select
            female_user_id as user_id,
            pt,
            `status`,
            call_duration,
            created_at,
            call_order_rank,
            if(order_type = 'VIDEO_CALL' and create_user_id = male_user_id and `status` <> 'CALL_BACK' and coalesce(reason_type, '') not in ('FEMALE_BUSY', 'MALE_CANCEL_WITHIN_5S', 'INIT_MALE_CANCEL'), 1, 0) as is_dispatch,
            if(reason_type in ('FEMALE_CALL_REJECT', 'FEMALE_NO_RESPONSE', 'FEMALE_NO_RESPONSE_BACKEND'), 1, 0) as is_reject,
            if(order_type = 'VIDEO_CALL' and `status` = 'PAID' and call_duration > 0 and call_duration < 10000, 1, 0) as is_paid_valid,
            if(order_type = 'VIDEO_CALL' and create_user_id = male_user_id and `status` = 'PAID' and call_duration >= 0, 1, 0) as is_paid_male
        from sitindw.dwd_social_call_di
        where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
          and female_user_id is not null
    ) t
    group by user_id
) t4 on t4.user_id = t1.user_id
left join (
    -- IG 已闭合会话
    select
        user_id,
        max(if(pt = '${bizdate}', 1, 0)) as is_ig_active_1d,
        cast(sum(if(pt = '${bizdate}', online_duration, 0)) as bigint) as ig_online_duration_1d,
        cast(sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), online_duration, 0)) as bigint) as ig_online_duration_7d,
        cast(sum(online_duration) as bigint) as ig_online_duration_30d
    from sitindw.dwd_social_online_session_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
      and platform = 'IG'
      and user_id is not null
    group by user_id
) t5 on t5.user_id = t1.user_id
left join (
    -- 创收：正向流水按（用户、日、类型）汇总到分；noise 类型整体剔除
    select
        user_id,
        cast(sum(if(income_type <> 'noise' and pt = '${bizdate}', amount, 0)) as decimal(19,6)) as total_income_usd_1d,
        cast(sum(if(income_type <> 'noise' and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), amount, 0)) as decimal(19,6)) as total_income_usd_7d,
        cast(sum(if(income_type <> 'noise', amount, 0)) as decimal(19,6)) as total_income_usd_30d,
        cast(sum(if(income_type = 'video' and pt = '${bizdate}', amount, 0)) as decimal(19,6)) as video_income_usd_1d,
        cast(sum(if(income_type = 'video' and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), amount, 0)) as decimal(19,6)) as video_income_usd_7d,
        cast(sum(if(income_type = 'video', amount, 0)) as decimal(19,6)) as video_income_usd_30d,
        cast(sum(if(income_type = 'message' and pt = '${bizdate}', amount, 0)) as decimal(19,6)) as message_income_usd_1d,
        cast(sum(if(income_type = 'message' and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), amount, 0)) as decimal(19,6)) as message_income_usd_7d,
        cast(sum(if(income_type = 'message', amount, 0)) as decimal(19,6)) as message_income_usd_30d
    from (
        select
            to_user_id as user_id,
            pt,
            case
                when change_type in ('PWA_USER_BALANCE_CHANGE_TYPE_ONBOARDING_TASK', 'PWA_USER_BALANCE_CHANGE_TYPE_DAILY_TASK', 'PWA_USER_BALANCE_CHANGE_TYPE_WAITING_REWARD', 'PWA_USER_BALANCE_CHANGE_TYPE_MOCK_VIDEO', 'PWA_USER_BALANCE_CHANGE_TYPE_BFF_REWARD', 'PWA_USER_BALANCE_CHANGE_TYPE_SPIN_COST', 'PWA_USER_BALANCE_CHANGE_TYPE_SPIN_WIN', 'PWA_USER_BALANCE_CHANGE_TYPE_SPIN_NOT_ENOUGH_REWARD', 'PWA_USER_BALANCE_CHANGE_TYPE_SEND_GIFT', 'PWA_USER_BALANCE_CHANGE_TYPE_USER_VIDEO_TEST_LOSS') then 'noise'
                when change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_VIDEO_CALL' then 'video'
                when change_type in ('PWA_USER_BALANCE_CHANGE_TYPE_MESSAGE_TEXT', 'PWA_USER_BALANCE_CHANGE_TYPE_PWA4', 'PWA_USER_BALANCE_CHANGE_TYPE_INS_MESSAGE_TEXT') then 'message'
                else 'other'
            end as income_type,
            round(sum(balance_change), 2) as amount
        from sitindw.dwd_trade_pwa_balance_change_di
        where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
          and balance_change > 0
          and to_user_id is not null
        group by to_user_id, pt, change_type
    ) t
    group by user_id
) t6 on t6.user_id = t1.user_id
left join (
    -- 提现：申请金额与单数按日归集，累计提现与首笔时间取全历史
    select
        user_id,
        cast(sum(if(pt = '${bizdate}', amount, 0)) as decimal(19,6)) as withdraw_apply_amount_usd_1d,
        cast(sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), amount, 0)) as decimal(19,6)) as withdraw_apply_amount_usd_7d,
        cast(sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd'), amount, 0)) as decimal(19,6)) as withdraw_apply_amount_usd_30d,
        sum(if(pt = '${bizdate}', 1, 0)) as withdraw_apply_cnt_1d,
        sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as withdraw_apply_cnt_7d,
        sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd'), 1, 0)) as withdraw_apply_cnt_30d,
        cast(sum(amount) as decimal(19,6)) as cum_withdraw_amount_usd,
        min(if(`status` = 'FINISHED', create_time, null)) as first_withdraw_time
    from sitindw.dwd_trade_withdraw_di
    where pt <= '${bizdate}'
      and user_id is not null
    group by user_id
) t7 on t7.user_id = t1.user_id
left join (
    -- 黄红探针口径。已回复 = 有 report-reply 且该消息探针未超时；探针超时按未回复处理。
    -- 一条男方消息可能同时挂 pending 与 probe，按消息取标记后在用户维度计数
    select
        t1.female_uid,
        sum(if(t1.biz_day = '${bizdate}', 1, 0)) as pending_probe_msg_cnt_1d,
        sum(if(t1.biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as pending_probe_msg_cnt_7d,
        count(1) as pending_probe_msg_cnt_30d,
        sum(if(t2.first_reply_at is not null and t1.probe_timeout = 0 and t1.biz_day = '${bizdate}', 1, 0)) as replied_msg_cnt_1d,
        sum(if(t2.first_reply_at is not null and t1.probe_timeout = 0 and t1.biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as replied_msg_cnt_7d,
        sum(if(t2.first_reply_at is not null and t1.probe_timeout = 0, 1, 0)) as replied_msg_cnt_30d,
        sum(if(t2.first_reply_at is not null and t1.probe_timeout = 0 and t2.first_reply_at >= t1.sent_at and t1.biz_day = '${bizdate}', 1, 0)) as replied_valid_cnt_1d,
        sum(if(t2.first_reply_at is not null and t1.probe_timeout = 0 and t2.first_reply_at >= t1.sent_at and t1.biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as replied_valid_cnt_7d,
        sum(if(t2.first_reply_at is not null and t1.probe_timeout = 0 and t2.first_reply_at >= t1.sent_at, 1, 0)) as replied_valid_cnt_30d,
        sum(if(t2.first_reply_at is not null and t1.probe_timeout = 0 and t2.first_reply_at >= t1.sent_at and t1.biz_day = '${bizdate}', datediff(t2.first_reply_at, t1.sent_at, 'ss'), 0)) as reply_sec_sum_1d,
        sum(if(t2.first_reply_at is not null and t1.probe_timeout = 0 and t2.first_reply_at >= t1.sent_at and t1.biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), datediff(t2.first_reply_at, t1.sent_at, 'ss'), 0)) as reply_sec_sum_7d,
        sum(if(t2.first_reply_at is not null and t1.probe_timeout = 0 and t2.first_reply_at >= t1.sent_at, datediff(t2.first_reply_at, t1.sent_at, 'ss'), 0)) as reply_sec_sum_30d,
        sum(if(t1.probe_timeout = 1 and t1.biz_day = '${bizdate}', 1, 0)) as probe_timeout_cnt_1d,
        sum(if(t1.probe_timeout = 1 and t1.biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as probe_timeout_cnt_7d,
        sum(if(t1.probe_timeout = 1, 1, 0)) as probe_timeout_cnt_30d
    from (
        select
            t1.message_id as male_msg_id,
            t1.to_user_id as female_uid,
            t1.biz_day,
            t1.sent_at,
            max(t2.probe_timeout) as probe_timeout
        from msg_scan t1
        inner join (
            -- 消息任务标记：一条消息可能同时挂 pending 与 probe，按消息取标记
            select
                message_id,
                max(if(task_type = 'probe' and rn = 1 and completion_reason = 'TIMEOUT', 1, 0)) as probe_timeout
            from (
                select
                    message_id,
                    task_type,
                    completion_reason,
                    row_number() over (partition by message_id, task_type order by task_created_at desc, task_id desc) as rn
                from sitindw.dwd_social_message_task_di
                where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
                  and message_id is not null
                  and ((task_type = 'pending' and `status` in ('YELLOW', 'RED')) or task_type = 'probe')
            ) t
            group by message_id
        ) t2 on t2.message_id = t1.message_id
        where t1.sender_role = 'real_male'
        group by t1.message_id, t1.to_user_id, t1.biz_day, t1.sent_at
    ) t1
    left join (
        select
            reply_to_message_id as male_msg_id,
            min(sent_at) as first_reply_at
        from msg_scan
        where sender_role = 'female_host'
          and source_tag = 'report-reply'
          and reply_to_message_id is not null
        group by reply_to_message_id
    ) t2 on t2.male_msg_id = cast(t1.male_msg_id as string)
    group by t1.female_uid
) t8 on t8.female_uid = t1.user_id
left join (
    -- 会话窗口：按 chat×日 统计女方发言后紧接男方（F→M）的轮次与女方净消息，再按 1/7/30 日汇总
    select
        female_uid,
        sum(rounds_1d) as chat_round_cnt_1d,
        sum(rounds_7d) as chat_round_cnt_7d,
        sum(rounds_30d) as chat_round_cnt_30d,
        count(distinct if(f_msg_1d > 0, chat_id, null)) as chat_uv_1d,
        count(distinct if(f_msg_7d > 0, chat_id, null)) as chat_uv_7d,
        count(distinct if(f_msg_30d > 0, chat_id, null)) as chat_uv_30d,
        count(distinct if(rounds_1d > 0, chat_id, null)) as reply_uv_1d,
        count(distinct if(rounds_7d > 0, chat_id, null)) as reply_uv_7d,
        count(distinct if(rounds_30d > 0, chat_id, null)) as reply_uv_30d,
        count(distinct if(rounds_1d >= 10, chat_id, null)) as reply_10_rounds_uv_1d,
        count(distinct if(rounds_7d >= 10, chat_id, null)) as reply_10_rounds_uv_7d,
        count(distinct if(rounds_30d >= 10, chat_id, null)) as reply_10_rounds_uv_30d,
        count(distinct if(rounds_1d >= 50, chat_id, null)) as reply_50_rounds_uv_1d,
        count(distinct if(rounds_7d >= 50, chat_id, null)) as reply_50_rounds_uv_7d,
        count(distinct if(rounds_30d >= 50, chat_id, null)) as reply_50_rounds_uv_30d
    from (
        select
            chat_id,
            female_uid,
            sum(if(biz_day = '${bizdate}', rounds, 0)) as rounds_1d,
            sum(if(biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), rounds, 0)) as rounds_7d,
            sum(rounds) as rounds_30d,
            sum(if(biz_day = '${bizdate}', f_msg_cnt, 0)) as f_msg_1d,
            sum(if(biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), f_msg_cnt, 0)) as f_msg_7d,
            sum(f_msg_cnt) as f_msg_30d
        from (
            select
                chat_id,
                from_user_id as female_uid,
                biz_day,
                sum(is_fm) as rounds,
                sum(if(sender_role = 'female_host', 1, 0)) as f_msg_cnt
            from (
                select
                    chat_id,
                    from_user_id,
                    biz_day,
                    sender_role,
                    if(sender_role = 'female_host' and next_side = 'M', 1, 0) as is_fm
                from (
                    select
                        chat_id,
                        from_user_id,
                        biz_day,
                        sender_role,
                        lead(if(sender_role = 'female_host', 'F', 'M')) over (partition by chat_id order by sent_at asc, message_id asc) as next_side
                    from msg_scan
                    where biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd')
                      and sender_role in ('female_host', 'real_male')
                      and (sender_role = 'real_male'
                        or (coalesce(content_type, 0) <> 99
                          and coalesce(sub_type, '') not in ('Status', 'av_call', 'IncreaseChatRound')))
                ) t0
            ) t1
            group by chat_id, from_user_id, biz_day
        ) t2
        group by chat_id, female_uid
    ) t3
    group by female_uid
) t9 on t9.female_uid = t1.user_id
left join (
    -- pair 级首响延迟：该会话窗口内首条男方净消息，到其后首条女方 report-reply 的秒差，按用户取 0.5 分位
    select
        female_uid,
        cast(percentile_approx(cast(case when rr_1d is not null and datediff(rr_1d, m_ts_1d, 'ss') >= 0 then datediff(rr_1d, m_ts_1d, 'ss') end as double), 0.5) as decimal(19,6)) as reply_interval_p50_sec_1d,
        cast(percentile_approx(cast(case when rr_7d is not null and datediff(rr_7d, m_ts_7d, 'ss') >= 0 then datediff(rr_7d, m_ts_7d, 'ss') end as double), 0.5) as decimal(19,6)) as reply_interval_p50_sec_7d,
        cast(percentile_approx(cast(case when rr_30d is not null and datediff(rr_30d, m_ts_30d, 'ss') >= 0 then datediff(rr_30d, m_ts_30d, 'ss') end as double), 0.5) as decimal(19,6)) as reply_interval_p50_sec_30d
    from (
        select
            t1.chat_id,
            t1.from_user_id as female_uid,
            max(t2.m_ts_1d) as m_ts_1d,
            max(t2.m_ts_7d) as m_ts_7d,
            max(t2.m_ts_30d) as m_ts_30d,
            min(case when t1.sent_at >= t2.m_ts_1d and t1.biz_day = '${bizdate}' then t1.sent_at end) as rr_1d,
            min(case when t1.sent_at >= t2.m_ts_7d and t1.biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then t1.sent_at end) as rr_7d,
            min(case when t1.sent_at >= t2.m_ts_30d then t1.sent_at end) as rr_30d
        from msg_scan t1
        inner join (
            select
                chat_id,
                to_user_id as female_uid,
                min(case when biz_day = '${bizdate}' then sent_at end) as m_ts_1d,
                min(case when biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then sent_at end) as m_ts_7d,
                min(sent_at) as m_ts_30d
            from msg_scan
            where sender_role = 'real_male'
            group by chat_id, to_user_id
        ) t2 on t2.chat_id = t1.chat_id and t2.female_uid = t1.from_user_id
        where t1.sender_role = 'female_host'
          and t1.source_tag = 'report-reply'
        group by t1.chat_id, t1.from_user_id
    ) t
    group by female_uid
) t10 on t10.female_uid = t1.user_id
left join (
    -- 并行会话、自动代回、击穿、追发、舔狗；击穿回复率 = 会话内存在晚于首条击穿消息的男方消息
    select
        t1.female_uid,
        count(distinct case when is_male = 1 and biz_day = '${bizdate}' then male_uid end) as concurrent_chat_male_uv_1d,
        count(distinct case when is_male = 1 and biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then male_uid end) as concurrent_chat_male_uv_7d,
        count(distinct case when is_male = 1 then male_uid end) as concurrent_chat_male_uv_30d,
        sum(if(is_auto = 1 and biz_day = '${bizdate}', 1, 0)) as auto_reply_cnt_1d,
        sum(if(is_fh_net = 1 and biz_day = '${bizdate}', 1, 0)) as fh_net_msg_cnt_1d,
        sum(if(is_auto = 1 and biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as auto_reply_cnt_7d,
        sum(if(is_auto = 1, 1, 0)) as auto_reply_cnt_30d,
        sum(if(is_fh_net = 1 and biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as fh_net_msg_cnt_7d,
        sum(if(is_fh_net = 1, 1, 0)) as fh_net_msg_cnt_30d,
        sum(if(is_break = 1 and biz_day = '${bizdate}', 1, 0)) as break_msg_cnt_1d,
        count(distinct case when is_break = 1 and biz_day = '${bizdate}' then to_user_id end) as break_male_uv_1d,
        sum(if(is_day_dog = 1 and biz_day = '${bizdate}', 1, 0)) as day_dog_msg_cnt_1d,
        sum(if(is_followup = 1 and biz_day = '${bizdate}', 1, 0)) as followup_msg_cnt_1d,
        max(t2.break_pair_cnt) as break_pair_cnt,
        max(t2.replied_pair_cnt) as replied_pair_cnt
    from (
        select
            if(sender_role = 'real_male', to_user_id, from_user_id) as female_uid,
            case when sender_role = 'real_male' then from_user_id end as male_uid,
            to_user_id,
            biz_day,
            biz_hour,
            if(sender_role = 'real_male', 1, 0) as is_male,
            if(sender_role = 'female_host' and source_tag = 'green-auto-send', 1, 0) as is_auto,
            if(sender_role = 'female_host' and coalesce(content_type, 0) <> 99, 1, 0) as is_fh_net,
            if(strategy in ('pity_random', 'pity_random_v2') and sender_role = 'female_host', 1, 0) as is_break,
            if(strategy = 'pity_random_v2' and sender_role = 'female_host', 1, 0) as is_day_dog,
            if(strategy in ('timed_followup_minute', 'timed_followup_hour', 'timed_followup_day') and sender_role = 'female_host', 1, 0) as is_followup
        from msg_scan
    ) t1
    left join (
        select
            t1.female_uid,
            count(distinct t1.chat_id) as break_pair_cnt,
            count(distinct case when t2.sent_at > t1.first_break_at then t1.chat_id end) as replied_pair_cnt
        from (
            select
                from_user_id as female_uid,
                chat_id,
                min(sent_at) as first_break_at
            from msg_scan
            where sender_role = 'female_host'
              and strategy in ('pity_random', 'pity_random_v2')
              and biz_day = '${bizdate}'
            group by from_user_id, chat_id
        ) t1
        left join (
            select
                chat_id,
                sent_at
            from msg_scan
            where sender_role = 'real_male'
              and biz_day = '${bizdate}'
        ) t2 on t2.chat_id = t1.chat_id
        group by t1.female_uid
    ) t2 on t2.female_uid = t1.female_uid
    group by t1.female_uid
) t11 on t11.female_uid = t1.user_id
left join (
    -- 小时爆发舔狗：（女、男、小时）分组 >= 2 条 pity_random_v2 的组合数
    select
        female_uid,
        count(1) as hour_dog_burst_cnt_1d
    from (
        select
            from_user_id as female_uid,
            to_user_id,
            biz_hour,
            count(1) as msg_cnt
        from msg_scan
        where sender_role = 'female_host'
          and strategy = 'pity_random_v2'
          and biz_day = '${bizdate}'
        group by from_user_id, to_user_id, biz_hour
    ) t
    where msg_cnt >= 2
    group by female_uid
) t12 on t12.female_uid = t1.user_id
left join (
    -- 社交卡按任务数计：1 个 social_auth 任务等价 1 条 freeExchangeRequest 卡片；pt 为任务创建日
    select
        user_id as female_uid,
        count(distinct if(pt = '${bizdate}', task_id, null)) as social_msg_cnt_1d,
        count(distinct if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), task_id, null)) as social_msg_cnt_7d,
        count(distinct task_id) as social_msg_cnt_30d
    from sitindw.dwd_social_message_task_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
      and task_type = 'social_auth'
      and user_id is not null
    group by user_id
) t13 on t13.female_uid = t1.user_id
left join (
    -- 会话风险灯与处置开关：取 dws_pair_chat_feature_df 的当前态快照（pair 粒度），按会话去重
    select
        female_id as user_id,
        count(distinct if(risk_status = 'RED', chat_id, null)) as red_conv_cnt,
        count(distinct if(risk_status = 'YELLOW', chat_id, null)) as yellow_conv_cnt,
        count(distinct if(distribution_stopped = true, chat_id, null)) as dist_stopped_conv_cnt,
        count(distinct if(earnings_paused = true, chat_id, null)) as earnings_paused_conv_cnt
    from sitindw.dws_pair_chat_feature_df
    where pt = '${bizdate}'
      and female_id is not null
    group by female_id
) t14 on t14.user_id = t1.user_id
left join (
    -- 拉黑：近 7 日按拉黑日取，未解除的按拉黑方去重（男用户 UV，不是事件次数）
    select
        blocked_user_id as user_id,
        count(distinct if(pt = '${bizdate}', blocker_user_id, null)) as blocked_by_male_uv_1d,
        count(distinct if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), blocker_user_id, null)) as blocked_by_male_uv_7d,
        count(distinct blocker_user_id) as blocked_by_male_uv_30d
    from sitindw.dwd_social_user_block_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
      and is_active = 1
      and blocked_user_id is not null
      and blocker_user_id is not null
    group by blocked_user_id
) t15 on t15.user_id = t1.user_id
left join (
    -- 划卡与列表人·天：目标 = params.target_id（就是 userinfo.user_id），缺失时回退 target_user_id；
    -- target_type = 'dh' 是数字人卡片，不属于真人女用户，整体剔除；other_user_id 只在 target_id 缺失时出现
    -- 且与 target_user_id 完全重合、其余行不是用户 ID，不使用。按（ssid、业务日、目标用户）去重取人·天，
    -- 事件归类与 dws_female_feature_df 一致
    select
        user_id,
        sum(if(biz_day = '${bizdate}', card_show, 0)) as card_show_pd_1d,
        sum(if(biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), card_show, 0)) as card_show_pd_7d,
        sum(card_show) as card_show_pd_30d,
        sum(if(biz_day = '${bizdate}', card_click, 0)) as card_click_pd_1d,
        sum(if(biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), card_click, 0)) as card_click_pd_7d,
        sum(card_click) as card_click_pd_30d,
        sum(if(biz_day = '${bizdate}', list_show, 0)) as list_show_pd_1d,
        sum(if(biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), list_show, 0)) as list_show_pd_7d,
        sum(list_show) as list_show_pd_30d,
        sum(if(biz_day = '${bizdate}', list_click, 0)) as list_click_pd_1d,
        sum(if(biz_day >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), list_click, 0)) as list_click_pd_7d,
        sum(list_click) as list_click_pd_30d
    from (
        select
            ssid,
            biz_day,
            cast(female_id as bigint) as user_id,
            max(if(event rlike 'matchpage_card_show$' or event rlike 'matchtab_target_show_card$', 1, 0)) as card_show,
            max(case when event rlike 'matchpage_like_clicked$'
                      or (event rlike 'matchpage_like_card$' and app_name <> 'rangers_1952_waffle_android')
                      or (event rlike 'profile_show$' and eventsource = 'match_card')
                      or event rlike 'matchpage_click_profile$' then 1 else 0 end) as card_click,
            max(if(event rlike 'matchtab_target_show_list$', 1, 0)) as list_show,
            max(case when event rlike 'matchpage_like_list$'
                      or event rlike 'like_clicked_list$'
                      or event rlike 'send_wave_to_user$'
                      or (event rlike 'profile_show$' and eventsource = 'match_list')
                      or (app_name = 'rangers_1952_blok' and event rlike 'profile_show$')
                      or (app_name = 'rangers_1952_waffle_android' and event rlike 'matchpage_like_card$') then 1 else 0 end) as list_click
        from (
            select
                ssid,
                substr(pt, 1, 8) as biz_day,
                coalesce(
                    nullif(get_json_object(params, '$.target_id'), ''),
                    nullif(get_json_object(params, '$.target_user_id'), ''),
                    nullif(get_json_object(params, '$.other_user_id'), '')
                ) as female_id,
                app_name,
                event,
                get_json_object(params, '$.source') as eventsource
            from sitindw.dwd_byteplus_event_hi
            where pt between concat(to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd'), '00') and concat('${bizdate}', '23')
              and ssid is not null
              and ssid <> ''
              and coalesce(get_json_object(params, '$.target_type'), '') <> 'dh'
              and event not rlike 'edit_profile_show$|guide_profile_show$'
              and (event rlike 'matchpage_card_show$'
                or event rlike 'matchtab_target_show_card$'
                or event rlike 'matchtab_target_show_list$'
                or event rlike 'matchpage_like_card$'
                or event rlike 'matchpage_like_clicked$'
                or event rlike 'matchpage_like_list$'
                or event rlike 'like_clicked_list$'
                or event rlike 'send_wave_to_user$'
                or event rlike 'profile_show$'
                or event rlike 'matchpage_click_profile$')
        ) t1
        where female_id is not null
          and female_id rlike '^[0-9]+$'
        group by ssid, biz_day, cast(female_id as bigint)
    ) t2
    group by user_id
    having sum(card_show) + sum(card_click) + sum(list_show) + sum(list_click) > 0
) t16 on t16.user_id = t1.user_id
left join (
    -- 服务端划卡曝光与右滑
    select
        target_id as user_id,
        sum(if(pt = '${bizdate}', 1, 0)) as swipe_exposed_cnt_1d,
        sum(if(pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as swipe_exposed_cnt_7d,
        count(1) as swipe_exposed_cnt_30d,
        sum(if(is_like = true and pt = '${bizdate}', 1, 0)) as swipe_right_cnt_1d,
        sum(if(is_like = true and pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as swipe_right_cnt_7d,
        sum(if(is_like = true, 1, 0)) as swipe_right_cnt_30d
    from sitindw.dwd_social_swipe_di
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -29, 'dd'), 'yyyyMMdd') and '${bizdate}'
      and target_type = 'female_user'
      and target_id is not null
    group by target_id
) t17 on t17.user_id = t1.user_id
;
