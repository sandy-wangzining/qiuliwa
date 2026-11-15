-- dwd_social_user_swipe_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- ============================================================
-- dwd_social_user_swipe_di：用户划卡历史明细（5 分钟增量）
--
-- 目录：数据体系/基础数仓（目标表不带前缀）
--
-- 口径说明：
--   1. 一条划卡记录一行，record_id = 源 id。
--   2. target_type：1=female_user → pwa，3=dh_card → dh。
--   3. 记录用户每次划卡动作：1 右滑，2 左滑。
--   4. swiped_at 源为 PostgreSQL UTC，落表转美东；pt = 划卡时间的美东业务日。
--   5. match_status / matched_at / updated_at 保留，对应本表
--      match_status / matched_time / update_time；DELAYED 匹配可能晚几十天。
--
-- 执行说明：
--   1. 首次必须先执行 dwd_social_user_swipe_di_backfill.sql。
--   2. 每 5 分钟跑一次；以 ODS changelog 最新分区为基准，扫描最近 2 小时的 ODS 分区。
--   3. ODS changelog 的 pt 是更新写入时间的小时分区，不是源记录 swiped_at 的业务日期。
--   4. 受影响分区 = changed 中出现的 pt，合并 base 后重写这些分区。
-- ============================================================

create table if not exists dwd_social_user_swipe_di
(
    record_id        bigint  comment '源记录 ID（user_swipe_history.id）',
    source_event_id  string  comment '源划卡事件幂等键',
    swipe_user_id    bigint  comment '划卡男用户 ID',
    target_user_id   bigint  comment '被划目标用户 ID',
    target_type      string  comment '目标类型：pwa（真人女）/ dh（数字人）',
    card_type        string  comment '卡片类型：online_real / offline_real / dh',
    swipe_action     bigint  comment '划卡动作：1 右滑，2 左滑',
    view_duration_ms bigint  comment '卡片浏览时长，毫秒',
    swipe_time       string  comment '划卡时间，yyyy-MM-dd HH:mi:ss，美东',
    target_username  string  comment '划卡当刻目标用户名快照',
    create_time      string  comment '记录落库时间，yyyy-MM-dd HH:mi:ss，美东',
    match_status     bigint  comment '匹配状态：0=NONE，1=INSTANT，2=DELAYED',
    matched_time     string  comment '匹配完成时间，yyyy-MM-dd HH:mi:ss，美东；未匹配为 NULL',
    update_time      string  comment '记录更新时间，yyyy-MM-dd HH:mi:ss，美东'
)
comment '用户划卡历史明细表，一条划卡记录一行'
partitioned by (pt string comment '划卡日期 yyyyMMdd（美东）')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

with changed as
(
    select
        record_id,
        source_event_id,
        swipe_user_id,
        target_user_id,
        target_type,
        card_type,
        swipe_action,
        view_duration_ms,
        swipe_time,
        target_username,
        create_time,
        match_status,
        matched_time,
        update_time,
        pt,
        _operation_type_
    from
    (
        select
            id as record_id,
            source_event_id,
            swipe_user_id,
            target_user_id,
            case target_type
                when 1 then 'pwa'
                when 3 then 'dh'
                else 'unknown'
            end as target_type,
            case card_type
                when 1 then 'online_real'
                when 2 then 'offline_real'
                when 3 then 'dh'
                else 'unknown'
            end as card_type,
            swipe_action,
            view_duration_ms,
            to_char(cast(swiped_at as datetime), 'yyyy-MM-dd HH:mi:ss') as swipe_time,
            target_username,
            to_char(cast(created_at as datetime), 'yyyy-MM-dd HH:mi:ss') as create_time,
            match_status,
            to_char(cast(matched_at as datetime), 'yyyy-MM-dd HH:mi:ss') as matched_time,
            to_char(cast(updated_at as datetime), 'yyyy-MM-dd HH:mi:ss') as update_time,
            to_char(cast(swiped_at as datetime), 'yyyyMMdd') as pt,
            _sequence_id_,
            _operation_type_,
            row_number() over (partition by id order by _sequence_id_ desc) as rn
        from sitindw.ods_dora_archat_user_swipe_history_changelog_rt
        where pt >= to_char(dateadd(to_date(max_pt('sitindw.ods_dora_archat_user_swipe_history_changelog_rt'), 'yyyyMMddHH'), -2, 'hh'), 'yyyyMMddHH')
          and pt <= max_pt('sitindw.ods_dora_archat_user_swipe_history_changelog_rt')
          and swipe_user_id is not null
          and target_user_id is not null
          and swiped_at is not null
    ) t
    where rn = 1
),
changed_pt as
(
    select distinct pt
    from changed
)

insert overwrite table dwd_social_user_swipe_di partition (pt)
select
    t1.record_id,
    t1.source_event_id,
    t1.swipe_user_id,
    t1.target_user_id,
    t1.target_type,
    t1.card_type,
    t1.swipe_action,
    t1.view_duration_ms,
    t1.swipe_time,
    t1.target_username,
    t1.create_time,
    t1.match_status,
    t1.matched_time,
    t1.update_time,
    t1.pt
from
(
    select
        record_id,
        source_event_id,
        swipe_user_id,
        target_user_id,
        target_type,
        card_type,
        swipe_action,
        view_duration_ms,
        swipe_time,
        target_username,
        create_time,
        match_status,
        matched_time,
        update_time,
        pt,
        row_number() over (partition by record_id order by is_changed desc) as rn,
        _operation_type_
    from
    (
        select
            t1.record_id,
            t1.source_event_id,
            t1.swipe_user_id,
            t1.target_user_id,
            t1.target_type,
            t1.card_type,
            t1.swipe_action,
            t1.view_duration_ms,
            t1.swipe_time,
            t1.target_username,
            t1.create_time,
            t1.match_status,
            t1.matched_time,
            t1.update_time,
            t1.pt,
            0 as is_changed,
            cast(null as string) as _operation_type_
        from sitindw.dwd_social_user_swipe_di t1
        inner join changed_pt t2 on t1.pt = t2.pt

        union all

        select
            record_id,
            source_event_id,
            swipe_user_id,
            target_user_id,
            target_type,
            card_type,
            swipe_action,
            view_duration_ms,
            swipe_time,
            target_username,
            create_time,
            match_status,
            matched_time,
            update_time,
            pt,
            1 as is_changed,
            _operation_type_
        from changed
    ) merged
) t1
inner join changed_pt t2 on t1.pt = t2.pt
where rn = 1
  and coalesce(_operation_type_, '') <> 'D';
