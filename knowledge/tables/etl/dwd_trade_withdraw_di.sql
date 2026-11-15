-- dwd_trade_withdraw_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PG dora 库表 user_withdraw_task（MC 同步表 ods_prod_pg_dora_archat_user_withdraw_task_rt，
--    实时同步的全量最新状态、无分区），按 create_at 动态分区写入最近 15 天（bizdate-14 起）。
--    日常状态流转集中在创建后 2 天内（97% 在 1 天内），窗口内分区每日重写、状态随最新收敛；更早分区不再变化，整表刷新跑 backfill 脚本。
-- 2. 一笔提现申请一行。status 状态机：PENDING → APPROVED → SENDING → FINISHED/FAILED/REJECTED，UNKNOWN 为待人工处理。
-- 3. 源字段 platform 为打款渠道（paypal/haipay），与数仓用户平台 platform 语义冲突，落表改名为 channel；空值输出 unknown。
-- 4. amount 源为 string、转 decimal(19,4)；merge_ai_amount（decimal(38,18)）落表改名 ai_persona_amount。
-- 5. app_name 由 user_id 关联 userinfo.app_name 再经 dim_pub_app_df 映射，未命中 unknown；关联不上 userinfo 的提现单保留（left join）。
-- 6. allow_payment 落表转 int 标记 is_allow_payment：1 是，0 否（与 is_new_user 同风格），空值保留为空。
-- 7. 时间字段保留源值，不做时区转换。

create table if not exists dwd_trade_withdraw_di
(
    withdraw_id           bigint         comment '提现单 ID，源自 user_withdraw_task.id，业务主键',
    user_id               bigint         comment '提现用户 ID（女方）',
    app_name              string         comment '用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；未命中为 unknown',
    channel               string         comment '打款渠道：paypal、haipay；空值输出 unknown',
    provider_withdraw_id  string         comment '渠道方打款单号',
    `status`              string         comment '任务状态：PENDING 待审核、APPROVED 待出金、SENDING 出金中、FINISHED 完成、FAILED 失败、REJECTED 拒绝、UNKNOWN 待人工处理',
    earning_type          string         comment '收益来源类型：video 视频、ai_persona AI 人设、referral_bonus 推荐奖励',
    cashout_source        string         comment '提现来源场景：NORMAL 常规、SIGN_UP 注册、ONBOARDING 新手引导；决定 HaiPay 打款路由',
    amount                decimal(19,4)  comment '提现金额，美元',
    ai_persona_amount     decimal(19,4)  comment '合并提现时从 ai_persona 池冻结的金额（video 部分 = amount 减此值）；单池提现为空',
    is_allow_payment      int            comment '是否允许打款：1 是，0 否；0 为可提现不打款（命中 shadow-ban 或风控 deny），即便批了也不会打钱',
    reason                string         comment '失败或说明原因，自由文本（如 PayPal batch status: DENIED、No PayPal account bound）；无为空',
    ext                   string         comment '扩展信息 JSON：raw_resp 渠道原始响应或 payout_item 打款详情',
    create_time           string         comment '任务创建时间，yyyy-MM-dd HH:mi:ss',
    update_time           string         comment '任务更新时间，yyyy-MM-dd HH:mi:ss'
)
comment 'DWD 交易域用户提现/打款任务明细表，一笔提现申请一行'
partitioned by (pt string comment '创建日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 动态分区写入最近 15 天（含 bizdate）：状态流转集中在创建后 2 天内，窗口内分区每日重写、状态随最新收敛。
-- 用户经 user_id 关联 userinfo 取 App ID，再经 dim_pub_app_df 映射 app_name（维表按 bizdate 当天分区）。
-- 关联不上 userinfo 的提现单保留，app_name 为 unknown。

insert overwrite table dwd_trade_withdraw_di partition (pt)
select
    t1.id as withdraw_id,
    t1.user_id,
    coalesce(t3.app_name, 'unknown') as app_name,
    coalesce(nullif(trim(t1.platform), ''), 'unknown') as channel,
    t1.external_withdraw_id as provider_withdraw_id,
    t1.`status`,
    t1.earning_type,
    t1.cashout_source,
    cast(t1.amount as decimal(19,4)) as amount,
    cast(t1.merge_ai_amount as decimal(19,4)) as ai_persona_amount,
    case when t1.allow_payment then 1 when t1.allow_payment = false then 0 else null end as is_allow_payment,
    t1.reason,
    t1.extras as ext,
    date_format(t1.create_at, 'yyyy-MM-dd HH:mi:ss') as create_time,
    date_format(t1.update_at, 'yyyy-MM-dd HH:mi:ss') as update_time,
    date_format(t1.create_at, 'yyyyMMdd') as pt
from
(
    select
        id,
        user_id,
        platform,
        external_withdraw_id,
        `status`,
        earning_type,
        cashout_source,
        amount,
        merge_ai_amount,
        allow_payment,
        reason,
        extras,
        create_at,
        update_at
    from sitindw.ods_prod_pg_dora_archat_user_withdraw_task_rt
    where date_format(create_at, 'yyyyMMdd') between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -14, 'dd'), 'yyyymmdd') and '${bizdate}'
) t1
-- 用户表用左连接：关联不上时提现单仍保留，app_name 落 unknown。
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
