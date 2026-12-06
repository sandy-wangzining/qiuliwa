-- dwd_social_swipe_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PG prod-pg-strategy 库表 strategy_feature.male_swipe_record（MC 同步表
--    sitindw.ods_prod_pg_strategy_strategy_feature_male_swipe_record_rt，实时同步、无分区、追加型，
--    record_id + swipe_time 组成主键）；一条源记录对应本表一条记录，不去重、不过滤。
-- 2. 时间语义：swipe_time 源为毫秒 epoch，落表转 yyyy-MM-dd HH:mi:ss（美东时间），pt = 划卡时间
--    （swipe_time）的美东业务日；源表在 PG 侧亦按 swipe_time 范围分区，晚到记录按 swipe_time 落回历史
--    分区，必要时重跑对应业务日分区；created_at 为记录落库时间，仅作留痕。
-- 3. App 维度退化：male_user_id 关联 userinfo 取 App 码值，经 dim_pub_app_df 映射为产品名称；
--    男方无法关联或维表未命中时为 unknown（划卡记录保留，使用左连接，同 dwd_social_call_di 口径）。
-- 4. 枚举落表为名称值（源码值写入括号，未识别为 unknown）：target_type = female_user（源码值 1）、
--    dh_card（源码值 3）；card_type = online_real（源码值 1）、offline_real（源码值 2）、dh（源码值 3）；
--    is_like = true 为右滑喜欢。

create table if not exists dwd_social_swipe_di
(
    record_id     bigint         comment '源记录 ID，溯源 male_swipe_record.record_id（源表主键 record_id + swipe_time）',
    male_user_id  bigint         comment '划卡男用户 ID',
    app_name      string         comment '男方用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；无匹配为 unknown',
    target_id     bigint         comment '被划目标用户 ID（target_type = female_user 为真人女用户、dh_card 为数字人用户），均来自 userinfo',
    target_type   string         comment '目标类型名称：female_user（源码值 1）、dh_card（源码值 3）；未识别为 unknown',
    is_like       boolean        comment '是否右滑喜欢；true = 右滑，false = 左滑',
    view_duration decimal(19,4)  comment '卡片浏览时长，单位秒，保留毫秒（源为毫秒）',
    swipe_time    string         comment '划卡时间，yyyy-MM-dd HH:mi:ss，美东时间；源为毫秒 epoch',
    card_type     string         comment '卡片类型名称：online_real（源码值 1）、offline_real（源码值 2）、dh（源码值 3）；未识别为 unknown',
    created_at    string         comment '记录落库时间，yyyy-MM-dd HH:mi:ss，美东时间'
)
comment 'DWD 社交域男性划卡行为明细表，一条划卡记录一行'
partitioned by (pt string comment '业务日期，格式 yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 静态分区；ODS 实时表无分区，按 swipe_time 的美东业务日过滤；
-- 男方用户表使用左连接退化 App 归属，dim_pub_app_df 维表按 bizdate 当天分区取值。

insert overwrite table dwd_social_swipe_di partition (pt = '${bizdate}')
select
    t1.record_id,
    t1.male_user_id,
    coalesce(t3.app_name, 'unknown') as app_name,
    t1.target_id,
    case when t1.target_type = 1 then 'female_user' when t1.target_type = 3 then 'dh_card' else 'unknown' end as target_type,
    t1.is_like,
    cast(cast(t1.view_duration_ms as decimal(19,4)) / 1000 as decimal(19,4)) as view_duration,
    date_format(cast(from_unixtime(cast(t1.swipe_time / 1000 as bigint)) as timestamp), 'yyyy-MM-dd HH:mi:ss') as swipe_time,
    case when t1.card_type = 1 then 'online_real' when t1.card_type = 2 then 'offline_real' when t1.card_type = 3 then 'dh' else 'unknown' end as card_type,
    date_format(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as created_at
from (
    select
        record_id,
        male_user_id,
        target_id,
        target_type,
        is_like,
        view_duration_ms,
        swipe_time,
        card_type,
        created_at
    from sitindw.ods_prod_pg_strategy_strategy_feature_male_swipe_record_rt
    -- 源为毫秒 epoch：from_unixtime 按会话时区（America/New_York，项目默认）渲染，to_char 结果即美东日历日。
    where to_char(from_unixtime(cast(swipe_time / 1000 as bigint)), 'yyyyMMdd') = '${bizdate}'
) t1
-- 用户表左连接：关联不到的男方仍保留划卡记录，App 归属落 unknown。
left join (
    select
        user_id,
        app_name
    from sitindw.ods_prod_pg_dora_archat_userinfo_rt
) t2 on t1.male_user_id = t2.user_id
-- 将用户 App 码值映射为产品名称；维表按 bizdate 当天分区取值。
left join (
    select
        app_id,
        app_name
    from sitindw.dim_pub_app_df
    where pt = max_pt('sitindw.dim_pub_app_df')
) t3 on t3.app_id = cast(t2.app_name as bigint)
;
