-- dwd_social_call_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 社交域用户通话订单明细：一条源订单对应一条 DWD 记录。
-- male_user_id 用于关联 userinfo 并退化男方用户 app_name，create_user_id 保留源值。
-- amount = 0 的免费通话仍保留，收入口径由下游按 order_type/status/amount 筛选。

create table if not exists dwd_social_call_di
(
    id                  bigint          comment '通话订单 ID，业务主键',
    male_user_id        bigint          comment '男方用户 ID，发起或付费方，同时作为用户归属关联键',
    female_user_id      bigint          comment '女方用户 ID，被叫或收益方',
    create_user_id      bigint          comment '发起方用户 ID，来源 create_user_id；允许为空，不作为 App 归属键',
    app_name            string          comment '男方用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；无匹配为 unknown',
    order_type          string          comment '通话类型：VIDEO_CALL 真人视频通话；MOCK_VIDEO 模拟或数字人视频通话',
    `status`            string          comment '订单状态：PAID 已接通并计费；INIT 已发起未接通；MISS_CALL 未接或漏接',
    reason_type         string          comment '结束或未接原因：NORMAL、NORMAL_MALE_HANG_UP、TIM_CALLBACK_FINISH、MALE_CANCEL_WITHIN_5S、MALE_CANCEL_TIMEOUT_5S、FEMALE_BUSY、FEMALE_NO_RESPONSE、FEMALE_NO_RESPONSE_BACKEND、FEMALE_CALL_REJECT、INIT_FEMALE_CANCEL、INIT_MALE_CANCEL；INIT 未接通时为空',
    call_duration       bigint          comment '总通话时长，单位秒；免费时长不额外叠加；源值为空时输出 0；异常值 -1 保留',
    free_call_duration  bigint          comment '免费额度，单位秒；先抵扣后计费',
    amount              decimal(19, 4)  comment '女方实际收入，单位美元；约等于 price 乘以计费分钟数；免费窗口内为 0',
    price               decimal(19, 4)  comment '每分钟单价，单位美元；计费分钟按总通话时长扣除免费额度后计算',
    call_order_rank     bigint          comment '下单时女方视频质量等级快照，取值 0-5；底表字段可空，业务取不到时通常写 0',
    created_at          string          comment '通话发起时间，源值格式 yyyy-MM-dd HH:mi:ss',
    updated_at          string          comment '通话记录更新时间，源值格式 yyyy-MM-dd HH:mi:ss'
)
comment 'DWD 社交域用户通话订单明细表，一条通话订单一行'
partitioned by (pt string comment '业务日期，格式 yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 分区。
-- ODS 实时表无分区，按 create_at 过滤业务日期。
-- 通过 male_user_id 关联 userinfo 取得男方用户 App ID，同时保留 create_user_id 源值。
-- App ID 通过 dim_pub_app_df 映射为产品名称；维表按 bizdate 当天分区取值。

insert overwrite table dwd_social_call_di partition (pt = '${bizdate}')
select
    t1.id,
    t1.male_user_id,
    t1.female_user_id,
    t1.create_user_id,
    coalesce(t3.app_name, 'unknown') as app_name,
    t1.order_type,
    t1.`status`,
    case when trim(t1.reason_type) = '' then cast(null as string) else t1.reason_type end as reason_type,
    coalesce(t1.call_duration, 0) as call_duration,
    t1.free_call_duration,
    cast(t1.amount as decimal(19, 4)) as amount,
    cast(t1.price as decimal(19, 4)) as price,
    t1.call_order_rank,
    date_format(t1.create_at, 'yyyy-MM-dd HH:mi:ss') as created_at,
    date_format(t1.update_at, 'yyyy-MM-dd HH:mi:ss') as updated_at
from
(
    -- male_user_id 是男方发起或付费方；create_user_id 原样保留。
    select
        id,
        male_user_id,
        female_user_id,
        create_user_id,
        order_type,
        `status`,
        reason_type,
        call_order_rank,
        call_duration,
        free_call_duration,
        amount,
        price,
        create_at,
        update_at
    from sitindw.ods_prod_pg_dora_archat_user_call_order_rt
    where date_format(create_at, 'yyyyMMdd') = '${bizdate}'
) t1
-- 用户表使用内连接，按 male_user_id 关联；无法关联男方用户的订单不进入 DWD。
inner join
(
    select
        user_id,
        app_name
    from sitindw.ods_prod_pg_dora_archat_userinfo_rt
) t2
    on t1.male_user_id = t2.user_id
-- 将用户 App ID 映射为产品名称；维表按 bizdate 当天分区取值。
left join
(
    select
        app_id,
        app_name
    from sitindw.dim_pub_app_df
    where pt = max_pt('sitindw.dim_pub_app_df')
) t3
    on t3.app_id = cast(t2.app_name as bigint)
;
