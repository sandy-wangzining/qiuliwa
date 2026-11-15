-- dwd_trade_withdraw_audit_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PG dora 库表 withdraw_auto_approve_audit（MC 同步表 ods_prod_pg_dora_archat_withdraw_auto_approve_audit_rt，
--    实时同步的全量最新状态、无分区），按 created_at 过滤审计日期，每次覆盖 ${bizdate} 当天。
-- 2. 提现自动审批钩子的决策审计，只记录钩子处理过的单（总开关关闭时不写）：每单至多一行（withdraw_id 唯一、ON CONFLICT 幂等）。
--    decision：APPROVE 自动批、REJECT 自动拒（shadow-ban）、HUMAN 转人工；reason 为命中/未过的门名或兜底原因。
-- 3. dry_run：true 为模拟期（2026-09-10 起），只记录「本会怎么判」、未真正翻状态；false 为真实执行（2026-09-22 12:06 起）。
-- 4. amount 源为 decimal(38,18)，统一转 decimal(19,4)；snapshot 为 JSON，含 amount_limit_24h（决策时生效的用户 24h 自动批上限）。
-- 5. app_name 由 user_id 关联 userinfo.app_name 再经 dim_pub_app_df 映射，未命中 unknown。
-- 6. 时间字段保留源值，不做时区转换。

create table if not exists dwd_trade_withdraw_audit_di
(
    record_id    bigint         comment '审计记录 ID，源自 withdraw_auto_approve_audit.id，主键',
    withdraw_id  bigint         comment '提现单 ID，关联 dwd_trade_withdraw_di.withdraw_id；每单至多一行',
    user_id      bigint         comment '提现用户 ID（女方）',
    app_name     string         comment '用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；未命中为 unknown',
    amount       decimal(19,4)  comment '提现金额，美元',
    ab_group     bigint         comment 'AB 实验分组：userId 个位数（0-9），仅实验组（auto_approve_digits）才会被自动处理',
    decision     string         comment '决策结果：APPROVE 自动批、REJECT 自动拒、HUMAN 转人工',
    reason       string         comment '决策原因：whitelist_hit 白名单命中、shadow_ban 影子封禁自动拒、ab_control_group 对照组、allow_payment_false、regulation、face_low、age_high、first_order、user_amount_limit_24h 用户 24h 额度熔断、haipay_balance_low、haipay_balance_unknown、concurrent_decision 并发锁冲突等；另有 *_query_failed、*_noop_or_failed 兜底原因',
    dry_run      boolean        comment '是否模拟：true=只记录本会怎么判、未真正翻状态；false=真实执行',
    `snapshot`   string         comment '决策时上下文快照 JSON，含 amount_limit_24h 当时生效的用户 24h 自动批上限',
    audit_time   string         comment '审计时间，yyyy-MM-dd HH:mi:ss'
)
comment 'DWD 交易域提现自动审批审计明细表，一条审计记录一行'
partitioned by (pt string comment '审计日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 分区；ODS 无分区，按 created_at 过滤当天。
-- 用户经 user_id 关联 userinfo 取 App ID，再经 dim_pub_app_df 映射 app_name（维表按 bizdate 当天分区）。

insert overwrite table dwd_trade_withdraw_audit_di partition (pt = '${bizdate}')
select
    t1.id as record_id,
    t1.withdraw_id,
    t1.user_id,
    coalesce(t3.app_name, 'unknown') as app_name,
    cast(t1.amount as decimal(19,4)) as amount,
    t1.ab_group,
    t1.decision,
    t1.reason,
    t1.dry_run,
    t1.`snapshot`,
    date_format(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as audit_time
from
(
    select
        id,
        withdraw_id,
        user_id,
        amount,
        ab_group,
        decision,
        reason,
        dry_run,
        `snapshot`,
        created_at
    from sitindw.ods_prod_pg_dora_archat_withdraw_auto_approve_audit_rt
    where date_format(created_at, 'yyyyMMdd') = '${bizdate}'
) t1
left join (
    select
        user_id,
        app_name
    from sitindw.ods_prod_pg_dora_archat_userinfo_rt
) t2 on t1.user_id = t2.user_id
-- 将用户 App ID 映射为产品名称；维表按 bizdate 当天分区取值。
left join (
    select
        app_id,
        app_name
    from sitindw.dim_pub_app_df
    where pt = '${bizdate}'
) t3 on t3.app_id = cast(t2.app_name as bigint)
;
