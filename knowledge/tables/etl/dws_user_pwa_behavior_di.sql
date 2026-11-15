-- dws_user_pwa_behavior_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PG db_monitor 库表 pwa_daily_data_et（MC 同步表 sitindw.ods_prod_pg_alert_db_monitor_pwa_daily_data_et_rt，
--    实时同步、无分区，按 (user_id, vesting_date) upsert 累加），一条源记录对应本表一条记录，不去重、不过滤；
-- 2. 粒度：user_id × 业务日 一行；业务日 = vesting_date（DATE，America/New_York 自然日），
--    pt = date_format(vesting_date, 'yyyyMMdd')；
-- 3. 单位：所有时长字段单位为秒；收入字段单位为美元；金额由 decimal(38,18) 转 decimal(19,4)；
-- 4. 业务范围：PWA 女端用户行为为主；通话、恋爱铃、收入按女方行写入（后端取 femaleUserId / 被展示方），
--    在线时长按网关心跳记录、不校验性别（存在极少量男端行）；
-- 5. 本表不做维度退化（不关联 userinfo / dim_pub_app_df），App 归属等维度由下游按需自行关联；
-- 6. 调度：源行自业务日起持续 upsert 约 2 天（业务日+2 凌晨后稳定），本脚本只覆盖 ${bizdate} 单分区，
--    请将调度实例的业务日对准已稳定的日期（如调度日 -2），或在数据稳定后手动回刷该分区。

create table if not exists dws_user_pwa_behavior_di
(
    record_id                 bigint         comment '源记录 ID，溯源 db_monitor.pwa_daily_data_et.id，全表唯一',
    user_id                   bigint         comment '用户 ID',
    receive_video_count       bigint         comment '接收视频次数，含 mock',
    connected_video_count     bigint         comment '接通视频次数',
    total_video_duration      bigint         comment '总视频时长，单位秒',
    total_mock_video_count    bigint         comment '总 mock 视频次数，含有收益与无收益',
    total_mock_video_duration bigint         comment '总 mock 视频时长，单位秒，含有收益与无收益',
    mock_video_income_count   bigint         comment '有收益 mock 视频次数',
    mock_video_duration       bigint         comment '有收益 mock 视频时长，单位秒',
    mock_video_income         decimal(19,4)  comment 'mock 视频收入，单位美元',
    total_video_call_count    bigint         comment '非 mock 视频通话次数，含有收益与无收益',
    total_video_call_duration bigint         comment '非 mock 视频通话时长，单位秒，含有收益与无收益',
    video_call_count          bigint         comment '非 mock 视频通话次数（有收益）',
    video_call_duration       bigint         comment '非 mock 视频通话时长，单位秒（有收益）',
    video_call_income         decimal(19,4)  comment '非 mock 视频通话收入，单位美元',
    video_ring_exposure_count bigint         comment '恋爱铃曝光次数，记在被展示方（女端）行',
    video_ring_click_count    bigint         comment '恋爱铃点击次数，记在被展示方（女端）行',
    online_duration           bigint         comment '在线时长，单位秒',
    live_online_duration      bigint         comment '直播在线时长，单位秒',
    remaining_user_count      bigint         comment '留存用户标记，1 表示该用户前一日有付费通话记录',
    created_at                string         comment '记录创建时间，美东 yyyy-MM-dd HH:mi:ss',
    updated_at                string         comment '记录更新时间，美东 yyyy-MM-dd HH:mi:ss'
)
comment 'DWS 用户域用户日行为指标表（PWA 女端为主），一条用户业务日记录一行'
partitioned by (pt string comment '业务日期，格式 yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 单分区；源表无分区，按 vesting_date 的美东日期过滤业务日。

insert overwrite table dws_user_pwa_behavior_di partition (pt = '${bizdate}')
select
    id as record_id,
    user_id,
    receive_video_count,
    connected_video_count,
    total_video_duration,
    total_mock_video_count,
    total_mock_video_duration,
    mock_video_income_count,
    mock_video_duration,
    cast(mock_video_income as decimal(19, 4)) as mock_video_income,
    total_video_call_count,
    total_video_call_duration,
    video_call_count,
    video_call_duration,
    cast(video_call_income as decimal(19, 4)) as video_call_income,
    video_ring_exposure_count,
    video_ring_click_count,
    online_duration,
    live_online_duration,
    remaining_user_count,
    date_format(create_time, 'yyyy-MM-dd HH:mi:ss') as created_at,
    date_format(update_time, 'yyyy-MM-dd HH:mi:ss') as updated_at
from sitindw.ods_prod_pg_alert_db_monitor_pwa_daily_data_et_rt
where to_char(vesting_date, 'yyyyMMdd') = '${bizdate}'
;
