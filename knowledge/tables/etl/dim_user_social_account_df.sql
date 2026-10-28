-- dim_user_social_account_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 用户社交账号维表，行 = 用户 × 社交平台，源表唯一键 (user_id, card_type)，一名用户在一个平台一个账号；
-- 2. 数据来源：PG dora 库表 user_contact_card（contact-exchange-service 多平台社交账号，MC 同步表
--    ods_prod_pg_dora_archat_user_contact_card_rt，实时同步、无分区、当前态）；
-- 3. 每日全量快照，历史分区重跑反映重跑时点的用户状态，不用于还原历史时点状态；
-- 4. app_name 由 userinfo.app_name 经 sitindw.dim_pub_app_df 映射；无法关联用户或未命中映射为 unknown；
-- 5. 时间字段保留源值（MC 项目时区为美东，date_format 输出即美东墙上时间）；dim_pub_app_df 须先于本任务产出 ${bizdate} 分区。

create table if not exists dim_user_social_account_df
(
    user_id     bigint  comment '用户 ID',
    card_type   string  comment '社交平台：IG(Instagram)、SNAPCHAT、X',
    account_id  string  comment '该平台上的账号 id；card_type=IG 时即 Instagram account_id',
    nickname    string  comment '该社交账号昵称',
    avatar_url  string  comment '该社交账号头像 URL',
    app_name    string  comment '用户所属 App 名称；userinfo.app_name 通过 sitindw.dim_pub_app_df 映射；无匹配=unknown',
    created_at  string  comment '绑定时间；格式 yyyy-MM-dd HH:mi:ss',
    updated_at  string  comment '更新时间；格式 yyyy-MM-dd HH:mi:ss'
)
comment '用户社交账号全量快照维表，一名用户在一个平台一个账号'
partitioned by (pt string comment '快照日期，yyyyMMdd')
stored as aliorc lifecycle 36500;

-- 每日全量覆盖 ${bizdate} 快照分区，仅保留截至 ${bizdate} 已绑定的账号。
-- ODS 为无分区 RT 当前态表；userinfo 按 user_id 关联取用户 App 归属，dim_pub_app_df 映射产品名。

insert overwrite table dim_user_social_account_df partition (pt = '${bizdate}')
select
    t1.user_id,
    t1.card_type,
    t1.account_id,
    t1.nickname,
    t1.avatar_url,
    coalesce(nullif(trim(t3.app_name), ''), 'unknown') as app_name,
    date_format(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as created_at,
    date_format(t1.updated_at, 'yyyy-MM-dd HH:mi:ss') as updated_at
from sitindw.ods_prod_pg_dora_archat_user_contact_card_rt t1
-- 关联用户表取 App 归属；无法关联用户的少量账号 app_name 落 unknown
left join
(
    select
        user_id,
        app_name
    from sitindw.ods_prod_pg_dora_archat_userinfo_rt
) t2 on t1.user_id = t2.user_id
-- userinfo.app_name 为 App ID，经 dim_pub_app_df 映射为产品名；维表取 bizdate 当天分区
left join
(
    select
        app_id,
        app_name
    from sitindw.dim_pub_app_df
    where pt = '${bizdate}'
) t3 on t2.app_name = t3.app_id
where date_format(t1.created_at, 'yyyyMMdd') <= '${bizdate}'
;
