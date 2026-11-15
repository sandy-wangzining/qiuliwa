-- dwd_social_online_session_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：Social Proxy 服务 PG archat 库 sp_v3_online_session 的实时同步贴源表
--    sitindw.ods_prod_pg_dora_archat_sp_v3_online_session_rt（无分区主键表，设备 WS 断开时追加一行）。
-- 2. 粒度：一条已闭合会话一行；record_id 全局唯一，不去重、不合并。同一 user_id 同一 platform
--    可能因重连或多设备产生重叠会话，本表按源记录原样保留。
-- 3. 时间：MC 会话时区为 America/New_York，connect_time、disconnect_time、create_time 由源时间
--    直出美东字符串；pt 取会话开始日（美东）。
-- 4. 回看窗口：源表在会话断开时才落库。实测 238.7 万条会话中，开始日与断开日的日期差为 0 天
--    2,372,559 条、1 天 14,471 条、2 天 13 条、3 天 2 条、4 天及以上 0 条。每日回看
--    bizdate-4 ~ bizdate 共 5 天，覆盖实测最大 3 天并留 1 天余量，动态分区覆盖写出。
-- 5. 平台归一：仅将 IG、INSTAGRAM 合并为 IG；SNAPCHAT 及后续新增平台原样保留，空值归 unknown。
-- 6. 维度：本表不做维度退化，不关联 userinfo、dim_user_info_df；App 归属等用户属性由下游按需关联。
-- 7. 边界：本表只含已闭合会话；当前仍在线的会话不落表（源侧在 Redis），不在本表范围。

create table if not exists dwd_social_online_session_di
(
    record_id       string         comment '源会话 ID（ULID），业务主键，唯一',
    user_id         bigint         comment '素人用户 ID，对应 userinfo.user_id',
    platform        string         comment '平台名称：IG（源 IG 与 INSTAGRAM 合并）、SNAPCHAT 及后续新增平台原样保留，空值归 unknown',
    online_duration decimal(19,4)  comment '会话时长，单位秒，等于 disconnect_time 减 connect_time，由源 duration_ms 除以 1000',
    connect_time    string         comment '会话开始时间（设备 WS 上线），yyyy-MM-dd HH:mi:ss，美东时间',
    disconnect_time string         comment '会话结束时间（WS 断开），yyyy-MM-dd HH:mi:ss，美东时间',
    create_time     string         comment '会话记录落库时间（断开时写入），yyyy-MM-dd HH:mi:ss，美东时间'
)
comment 'DWD 社交域素人设备在线会话明细表，一条已闭合会话一行；平台归一、时间为美东字符串，pt 为会话开始日（美东）'
partitioned by (pt string comment '业务日期，格式 yyyyMMdd；等于 connect_time 的美东日期')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

insert overwrite table dwd_social_online_session_di partition (pt)
select
    id as record_id,
    cast(creator_id as bigint) as user_id,
    case
        when upper(trim(platform)) in ('IG', 'INSTAGRAM') then 'IG'
        else coalesce(nullif(trim(platform), ''), 'unknown')
    end as platform,
    cast(cast(duration_ms as decimal(19,4)) / 1000 as decimal(19,4)) as online_duration,
    date_format(connected_at, 'yyyy-MM-dd HH:mi:ss') as connect_time,
    date_format(disconnected_at, 'yyyy-MM-dd HH:mi:ss') as disconnect_time,
    date_format(created_at, 'yyyy-MM-dd HH:mi:ss') as create_time,
    date_format(connected_at, 'yyyyMMdd') as pt
from sitindw.ods_prod_pg_dora_archat_sp_v3_online_session_rt
where date_format(connected_at, 'yyyyMMdd') between to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -4, 'dd'), 'yyyyMMdd') and '${bizdate}'
;
