-- dwd_social_message_task_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
-- 消息风控任务  dwd_social_message_task_di
-- 版本：v5  编制 2026-12-02
-- 粒度：一行一个任务（task_id）
-- 调度：随基础数仓工作流日调度；参数 bizdate = $[yyyymmdd-1]（美东业务日）
-- 目标分区：pt = 任务创建日（动态分区，回刷近 90 天）
-- 上游：ods_prod_pg_dora_archat_anomaly_task_rt（活动任务）、
--       ods_prod_pg_dora_archat_completed_anomaly_task_rt（归档任务）
--********************************************************************--
-- 口径说明：
-- 1. 一行一个任务：活动表按 id、归档表按 task_id（= 原任务 id）取业务主键。
--    两表本身互斥（任务完成是移动到归档表，实测 task_id 跨两表重叠为 0）。归档表内同一
--    task_id 会有多条归档记录：归档表 5,527 万行、task_id 去重后 5,493 万，约 34.7 万重复；
--    近三个月（2026-09-01~11-30）52,327 个重复任务中，pending 的 AUTO_SENT+COMPLETED
--    28,503 个、AUTO_SENT+ESCALATED 23,669 个、AUTO_SENT+USER_DELETED 2 个，probe 的
--    TIMEOUT+TIMEOUT、ESCALATED+TIMEOUT、COMPLETED+TIMEOUT 等 153 个。这些记录是同一任务被
--    两条处理链路并发写入，完成原因不同、完成时间相差毫秒。因此按 task_id 去重：已归档优先于
--    活动任务，其次完成时间晚的优先，最后按归档表自增 id 降序（后写入的覆盖先写入的），
--    保证重跑同一分区取到同一行。completion_reason 保留源表枚举值，不改写、不编码。
-- 2. 业务主键用 task_id 而不是归档表自增 id：任务归档后源表行 id 会变（归档表有自己的自增 id），
--    用 task_id 才能保证重跑同一分区得到同一个主键值。
-- 3. 分区：pt = 任务创建日（活动表 created_at、归档表 task_created_at 的美东日期）；
--    创建时间为空的行不落表。归档晚于创建，脚本回刷近 90 天：实测近三个月 33,675,370 个
--    已归档任务里有 97,897 个（0.29%）归档滞后超过 15 天、70,239 个超过 30 天、687 个超过
--    60 天，最大滞后 88 天，90 天窗口覆盖已观察到的全部尾单；超过 90 天才归档的极端情况
--    需要全量重刷对应分区。活动与归档两支用同一窗口，保证被重写的分区不会被删掉活动行。
-- 4. status 是任务创建时的风险等级快照（GREEN / YELLOW / RED / GREEN_AUTO_SENDING），
--    不是任务状态；task_type 取值 pending / probe / video_tips / social_auth / rollback，保留源码值。
-- 5. message_id = msgcenter_message_id（消息中心消息 id，可关联 dwd_sitin_message_hi.message_id），
--    非消息类任务（如 social_auth）为空；trigger_message_id 是 TIM 口径的触发消息 id，
--    与 message_id 不是一套 ID，原样保留。
-- 6. completion_reason 只有归档行有（TIMEOUT、AUTO_SENT、ESCALATED、COMPLETED 等），
--    活动行为 NULL，不补空串，下游用 is_archived 区分。
-- 7. 源表是 TIMESTAMP；项目会话时区为 America/New_York，to_char 直接渲染美东墙钟字符串。
--********************************************************************--

create table if not exists dwd_social_message_task_di
(
    task_id            bigint  comment '任务 ID（活动表 id、归档表 task_id），业务主键，唯一',
    conversation_id    string  comment '所属会话 ID',
    user_id            bigint  comment '任务所属女用户 ID',
    target_user_id     bigint  comment '聊天对方（男）用户 ID',
    task_type          string  comment '任务类型：pending、probe、video_tips、social_auth、rollback',
    status             string  comment '风险等级快照（非任务状态）：GREEN、YELLOW、RED、GREEN_AUTO_SENDING',
    probe_type         string  comment '探针类型（probe 专用）：voice、selfie；其它任务为空',
    message_id         bigint  comment '消息中心消息 ID（msgcenter_message_id），用于关联 dwd_sitin_message_hi.message_id；非消息类任务为空',
    trigger_message_id string  comment '源表触发消息 ID（TIM 口径原值，与 message_id 不是一套 ID）',
    completion_reason  string  comment '任务完成原因：TIMEOUT、AUTO_SENT、ESCALATED、COMPLETED 等；活动任务为空',
    is_archived        int     comment '是否已归档：1 已归档（来自 completed 表）、0 活动任务',
    task_created_at    string  comment '任务创建时间，美东 yyyy-MM-dd HH:mi:ss',
    task_completed_at  string  comment '任务完成时间，美东 yyyy-MM-dd HH:mi:ss；活动任务为空'
)
comment '消息风控任务表：一行一个任务（黄红判定 pending、探针 probe、社交卡授权 social_auth 等），活动与归档合并，按任务创建日分区'
partitioned by (pt string comment '任务创建日 yyyyMMdd（美东）')
stored as aliorc
lifecycle 36500;

insert overwrite table dwd_social_message_task_di partition (pt)
select
    task_id,
    conversation_id,
    user_id,
    target_user_id,
    task_type,
    status,
    probe_type,
    message_id,
    trigger_message_id,
    completion_reason,
    is_archived,
    to_char(task_created_at, 'yyyy-MM-dd HH:mi:ss') as task_created_at,
    to_char(task_completed_at, 'yyyy-MM-dd HH:mi:ss') as task_completed_at,
    to_char(task_created_at, 'yyyyMMdd') as pt
from (
    select
        task_id,
        conversation_id,
        user_id,
        target_user_id,
        task_type,
        status,
        probe_type,
        message_id,
        trigger_message_id,
        completion_reason,
        is_archived,
        task_created_at,
        task_completed_at,
        archive_id,
        row_number() over (partition by task_id order by is_archived desc, task_completed_at desc, archive_id desc) as rn
    from (
        -- 活动任务：没有完成原因，完成时间为空
        select
            id as task_id,
            conversation_id,
            user_id,
            target_user_id,
            task_type,
            `status` as status,
            probe_type,
            bigint(msgcenter_message_id) as message_id,
            trigger_message_id,
            cast(null as string) as completion_reason,
            0 as is_archived,
            created_at as task_created_at,
            cast(null as timestamp) as task_completed_at,
            cast(null as bigint) as archive_id
        from sitindw.ods_prod_pg_dora_archat_anomaly_task_rt
        where created_at >= cast(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -89, 'dd') as timestamp)
          and created_at < cast(dateadd(to_date('${bizdate}', 'yyyyMMdd'), 1, 'dd') as timestamp)

        union all

        -- 归档任务：task_id 是原任务 id，completion_reason 与 completed_at 只有这里有
        select
            task_id,
            conversation_id,
            user_id,
            target_user_id,
            task_type,
            `status`,
            probe_type,
            bigint(msgcenter_message_id) as message_id,
            trigger_message_id,
            completion_reason,
            1 as is_archived,
            task_created_at,
            completed_at as task_completed_at,
            id as archive_id
        from sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt
        where task_created_at >= cast(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -89, 'dd') as timestamp)
          and task_created_at < cast(dateadd(to_date('${bizdate}', 'yyyyMMdd'), 1, 'dd') as timestamp)
    ) t
) t
where rn = 1
;
