-- dwd_social_user_block_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
-- 用户拉黑关系  dwd_social_user_block_di
-- 版本：v3  编制 2026-12-02
-- 粒度：一行一次拉黑（user_block.id）
-- 调度：随基础数仓工作流日调度；参数 bizdate = $[yyyymmdd-1]（美东业务日）
-- 目标分区：pt = 拉黑日（动态分区，回刷近 120 天）
-- 上游：ods_prod_pg_dora_archat_user_block_rt
--********************************************************************--
-- 口径说明：
-- 1. 一行一次拉黑：源表 user_block 一条记录一行，id 为业务主键（唯一）。
-- 2. 方向：源表 user_id 是拉黑方（男）、target_id 是被拉黑方（女），落表改成
--    blocker_user_id / blocked_user_id，避免下游再猜方向。
-- 3. 解除：deleted_at 非空表示已解除，is_active 落 1/0；解除会改写历史行，
--    所以脚本回刷近 120 天。实测全表 28,788 次解除里有 4,995 次（17.3%）发生在拉黑
--    15 天之后、2,310 次（8.0%）超过 30 天、494 次超过 60 天、93 次超过 90 天、2 次超过
--    120 天，最长 122 天；120 天窗口覆盖 99.99%，更早的解除需要全量重刷对应分区。
--    本表只有 79 万行，回刷 120 天的扫描成本可忽略。
-- 4. 分区：pt = created_at 的美东日期（拉黑日）；创建时间为空的行不落表（分区键必须非空）。
-- 5. 源表是 TIMESTAMP；项目会话时区为 America/New_York，to_char 直接渲染美东墙钟字符串。
--********************************************************************--

create table if not exists dwd_social_user_block_di
(
    block_id        bigint  comment '拉黑记录 ID（源 user_block.id），业务主键，唯一',
    blocker_user_id bigint  comment '拉黑方用户 ID（源 user_id，男方）',
    blocked_user_id bigint  comment '被拉黑方用户 ID（源 target_id，女方）',
    is_active       int     comment '当前是否仍拉黑：1 未解除、0 已解除',
    created_at      string  comment '拉黑时间，美东 yyyy-MM-dd HH:mi:ss',
    deleted_at      string  comment '解除拉黑时间，美东 yyyy-MM-dd HH:mi:ss；未解除为空'
)
comment '用户拉黑关系表：一行一次拉黑（blocker 拉黑 blocked），按拉黑日分区，近 120 天滚动重写以同步解除状态'
partitioned by (pt string comment '拉黑日 yyyyMMdd（美东）')
stored as aliorc
lifecycle 36500;

insert overwrite table dwd_social_user_block_di partition (pt)
select
    block_id,
    blocker_user_id,
    blocked_user_id,
    is_active,
    to_char(created_at, 'yyyy-MM-dd HH:mi:ss') as created_at,
    to_char(deleted_at, 'yyyy-MM-dd HH:mi:ss') as deleted_at,
    to_char(created_at, 'yyyyMMdd') as pt
from (
    select
        id as block_id,
        user_id as blocker_user_id,
        target_id as blocked_user_id,
        if(deleted_at is null, 1, 0) as is_active,
        created_at,
        deleted_at
    from sitindw.ods_prod_pg_dora_archat_user_block_rt
    where created_at >= cast(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -119, 'dd') as timestamp)
      and created_at < cast(dateadd(to_date('${bizdate}', 'yyyyMMdd'), 1, 'dd') as timestamp)
) t
;
