-- dim_user_device_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- ============================================================
-- dim_user_device_df：5 分钟增量维表（目标表不带前缀）
--
-- 目录：数据体系/基础数仓
--
-- 口径说明：
--   1. 只取 app_launch 埋点（ODS 原始 JSON 的 event_name = 'app_launch'）。
--   2. 一行一个 user_id + device_id + bd_did 组合；device_id、bd_did 至少一个非空。
--   3. 排除匿名用户：user.user_unique_id 等于 user.device_id 或 header.custom.bd_did
--      的记录不参与。
--   4. 排除占位账号 user_id = '0'。
--   5. ODS 源表 pt 是入库小时（北京时区）；本表 pt 和 create_time 统一美东
--      （America/New_York），两者不要混用。
--
-- 执行说明：
--   1. 首次必须先执行 dim_user_device_df_backfill.sql。
--   2. 参数 ${bizdate}：目标分区日期 yyyyMMdd（美东）；节点参数必须配置为当天。
--   3. 每 5 分钟跑一次，且要在 dws_male_profile_df.sql 之前跑：
--      - 取 ODS 最大分区和上一个小时（2 个分区），覆盖迟到 1 小时内的数据；
--      - 取本表最新分区作为 base，与新出现的 user_id + device_id + bd_did 组合合并；
--      - 覆盖当前美东日期分区。
--   4. 同一批 2 个分区数据重复处理，结果幂等。
-- ============================================================

create table if not exists dim_user_device_df
(
    user_id     string  comment 'BytePlus 应用账号（user_unique_id；数字 ID、UUID 或应用账号）',
    device_id   string  comment '设备 ID（user.device_id；可为空，但 device_id 和 bd_did 至少一个非空）',
    bd_did      string  comment 'BytePlus 设备 ID（header.custom.bd_did；可为空）',
    create_time string  comment '用户-设备首次出现时间（最早 local_time_ms 事件时间，美东时间 yyyy-MM-dd HH:mi:ss）'
)
partitioned by (pt string comment '快照日期 yyyyMMdd（美东）')
stored as aliorc
tblproperties ('comment' = 'BytePlus 用户-设备维表：一行一个 user_id + device_id + bd_did 组合，用于同设备用户关联')
lifecycle 90;

insert overwrite table dim_user_device_df partition (pt = '${bizdate}')
select
    user_id,
    device_id,
    bd_did,
    min(create_time) as create_time
from
(
    select
        user_id,
        device_id,
        bd_did,
        to_char(from_utc_timestamp(min(local_time_ms), 'UTC'), 'yyyy-MM-dd HH:mi:ss', 'America/New_York') as create_time
    from
    (
        select
            trim(get_json_object(_value_, '$.user.user_unique_id')) as user_id,
            nullif(trim(get_json_object(_value_, '$.user.device_id')), '') as device_id,
            -- header.custom 是字符串 JSON，必须再套一层 get_json_object
            nullif(trim(get_json_object(get_json_object(_value_, '$.header.custom'), '$.bd_did')), '') as bd_did,
            cast(get_json_object(_value_, '$.local_time_ms') as bigint) as local_time_ms
        from sitindw.ods_byteplus_event_rt
        -- 最大分区 + 上一个小时，覆盖迟到 1 小时内的数据
        where pt >= to_char(dateadd(to_date(max_pt('sitindw.ods_byteplus_event_rt'), 'yyyyMMddHH'), -1, 'hh'), 'yyyyMMddHH')
          and pt <= max_pt('sitindw.ods_byteplus_event_rt')
          and get_json_object(_value_, '$.event_name') = 'app_launch'
    ) t
    where user_id is not null
      and user_id <> ''
      and user_id <> '0'
      -- 用户 ID 含逗号、中括号、空格会破坏后续数组格式，直接排除
      and user_id not rlike '[,\\[\\] ]'
      and local_time_ms is not null
      and (device_id is not null or bd_did is not null)
      -- 排除匿名设备 ID：user_unique_id 等于 device_id / bd_did
      and coalesce(user_id, '') <> coalesce(device_id, '')
      and coalesce(user_id, '') <> coalesce(bd_did, '')
    group by user_id, device_id, bd_did

    union all

    select
        user_id,
        device_id,
        bd_did,
        create_time
    from sitindw.dim_user_device_df
    where pt = max_pt('sitindw.dim_user_device_df')
      and user_id <> '0'
) t
group by user_id, device_id, bd_did;
