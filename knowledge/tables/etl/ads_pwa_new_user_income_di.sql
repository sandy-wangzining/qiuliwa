-- ads_pwa_new_user_income_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PWA 女端新增用户收入留存日报，动态分区重写最近 15 天（cohort 业务日 bizdate-14 起，含 bizdate）。
--    用户信息取 dim_user_info_df 窗口内各天快照（按（用户、快照日）取 cohort 日当天口径）作为主表，左关联窗口内收入用户日；
--    收入来自 dwd_trade_pwa_balance_change_di（源 dora.pwa_user_balance_change_history，pt 为流水业务日）；
--    首次提现来自 dwd_trade_withdraw_di（源 dora.user_withdraw_task，按创建日分区，扫描创建日 bizdate-14 至 bizdate）。
-- 2. 分区与刷新：分区 pt = cohort 日（D0），汇总主体为窗口内 PWA 女端用户日（按各快照日当天口径；
--    是否新用户、是否有收入为行标记，无活动的用户日按 0 值参与汇总）；
--    Dk（k = 1 至 7、14）留存要等 cohort 日 + k 当天的收入数据产出后才能算出；尚未到该日（未观察）的人数与比率输出 NULL；
--    窗口内分区每日重写、随观察推进补齐（cohort 日 + 14 天后数据完整、分区冻结），更早分区不再变化。
-- 3. 用户范围（与 ads_pwa_overview_di 等 PWA ADS 一致，按各快照日当天口径）：app_name 为 haven_pwa、savvy、savvy_android、earningai_android
--    （源 userinfo.app_name IN (3, 32, 33, 113) 经 dim_pub_app_df 映射）、gender = 'female'、deleted_at is null；
--    收入行额外要求 to_user_id > 0。
-- 4. 维度（face_score_type、register_type 与 ads_pwa_overview_di 等 PWA ADS 一致）：face_score_type 小美（cohort 日当天快照 face_score >= 70）/
--    非小美（含 unknown、0）；register_type 按注册日期与 cohort 日差值：<= 0 当日新增（即新增用户）、1 至 7 新增1-7天、大于 7 新增7天以上；
--    group by cohort 日与两个维度 with cube 后过滤 cohort 日为空的行，得到两个维度各自及共同的 ALL 汇总（cohort 日不汇总）。
-- 5. 收入口径：仅消息金与视频两类正向流水（balance_change > 0）：消息金 = PWA4 + MESSAGE_TEXT + INS_MESSAGE_TEXT，
--    视频 = VIDEO_CALL；有收入用户 = 当日命中任一类型的去重用户；消息、视频人数可重叠。
-- 6. 留存口径：先按用户 × cohort 日算留存命中标志（本单元 D0 有收入用户中、在 cohort 日 + k 当天再次有收入的用户，
--    参考 ads_user_active_retention_status 的 sum(if(日期差)) 写法），再按维度汇总；分母为单元内 D0 有收入用户
--    （register_type 取 当日新增 即文档新增版口径、取 ALL 即全量版口径）；k = 1 至 7、14；比率 = 分子 / 分母，分母为 0 或未观察（尚未到该日）时为 NULL。
-- 7. 新增口径：新增用户数 = 快照中注册日等于 cohort 日的 PWA 女端用户数；新增有收入渗透率 = 新增且有收入 / 新增用户数；
--    仅消息金 / 仅视频 = 单元内收入用户的互斥分类（register_type = 当日新增 单元即文档口径；两类都有收入的不计入两者）。
-- 8. 新增完成首次提现口径（对齐 ads_pwa_retention_di 的分应用首提 Cohort）：cohort 日当天注册且在当天完成对应档位首次提现的用户数；
--    直接取 cohort 日当天提现分区内每用户最早一笔申请（按 create_time 排序），该笔金额须严格等于对应档位
--    （app 3/32/33 即 haven_pwa、savvy、savvy_android 为 0.5 美元，app 113 即 earningai_android 为 1.4 美元），不筛提现状态；
--    首提未发生在 cohort 日当天的用户不计入；register_type = 当日新增 单元即文档口径，其他注册时长单元与 new_users 一样输出 0。
-- 9. 边界：用户画像与用户范围均按 cohort 日的当天快照（历史分区分层固定、不随快照更新漂移）；与样例 SQL 的差异：
--    样例取 userinfo 当前态、收入侧未按 PWA 女端范围过滤（本表对齐 ads_pwa_overview_di 等做了过滤，个别人数可能不同）；
--    Dk 命中按 dwd_trade_pwa_balance_change_di 的 pt 归日，与样例 SQL 的 cohort 日 + 偏移一致，不做额外时区转换。
--    新增完成首提与 ads_pwa_retention_di 的同日首提 Cohort 口径一致（均按 cohort 日快照取 app 档位与当天首笔）。
--
-- 变更记录：
-- 20261112 新增 first_withdraw_users（新增注册人数（完成首次提现））：cohort 日当天注册且当天完成对应档位首次提现
--      （首次提现金额 app 3/32/33 为 0.5 美元、app 113 为 1.4 美元，不筛提现状态）的用户数。

create table if not exists ads_pwa_new_user_income_di
(
    face_score_type      string         comment '颜值类型：小美、非小美、ALL 全部',
    register_type        string         comment '注册时长类型：当日新增（即新增用户）、新增1-7天、新增7天以上、ALL 全部',
    income_users         bigint         comment '有收入用户数：本单元 cohort 日有消息金或视频正向收入（并集去重）的用户数，留存比率的分母',
    message_income_users bigint         comment '消息金收入用户数：本单元 cohort 日有消息金正向流水的用户数，与视频人数可重叠',
    video_income_users   bigint         comment '视频收入用户数：本单元 cohort 日有视频正向流水的用户数，与消息人数可重叠',
    new_income_users     bigint         comment '新增且有收入：本单元新增用户中有消息金或视频正向收入的用户数（register_type = 当日新增 单元即文档口径）',
    new_users            bigint         comment '新增用户数：cohort 日当天快照中注册日等于 cohort 日的 PWA 女端用户数（register_type = 当日新增 单元即文档口径）',
    new_income_rate      decimal(19,6)  comment '新增有收入渗透率：新增且有收入除以新增用户数，分母为 0 时为 NULL',
    only_message_users   bigint         comment '仅消息金：本单元有收入用户中仅消息金有收入的人数（与仅视频互斥，两类都有的不计入）',
    only_video_users     bigint         comment '仅视频：本单元有收入用户中仅视频有收入的人数（与仅消息金互斥，两类都有的不计入）',
    income_d1_users      bigint         comment 'D1有收入人数：本单元有收入用户中 cohort 日 + 1 再次有收入的用户数，未观察（尚未到该日）为 NULL',
    income_d2_users      bigint         comment 'D2有收入人数：本单元有收入用户中 cohort 日 + 2 再次有收入的用户数，未观察（尚未到该日）为 NULL',
    income_d3_users      bigint         comment 'D3有收入人数：本单元有收入用户中 cohort 日 + 3 再次有收入的用户数，未观察（尚未到该日）为 NULL',
    income_d4_users      bigint         comment 'D4有收入人数：本单元有收入用户中 cohort 日 + 4 再次有收入的用户数，未观察（尚未到该日）为 NULL',
    income_d5_users      bigint         comment 'D5有收入人数：本单元有收入用户中 cohort 日 + 5 再次有收入的用户数，未观察（尚未到该日）为 NULL',
    income_d6_users      bigint         comment 'D6有收入人数：本单元有收入用户中 cohort 日 + 6 再次有收入的用户数，未观察（尚未到该日）为 NULL',
    income_d7_users      bigint         comment 'D7有收入人数：本单元有收入用户中 cohort 日 + 7 再次有收入的用户数，未观察（尚未到该日）为 NULL',
    income_d14_users     bigint         comment 'D14有收入人数：本单元有收入用户中 cohort 日 + 14 再次有收入的用户数，未观察（尚未到该日）为 NULL',
    income_d1_rate       decimal(19,6)  comment 'D1 有收入率：D1有收入人数除以有收入用户数，分母为 0 或未观察（尚未到该日）时为 NULL',
    income_d2_rate       decimal(19,6)  comment 'D2 有收入率：D2有收入人数除以有收入用户数，分母为 0 或未观察（尚未到该日）时为 NULL',
    income_d3_rate       decimal(19,6)  comment 'D3 有收入率：D3有收入人数除以有收入用户数，分母为 0 或未观察（尚未到该日）时为 NULL',
    income_d4_rate       decimal(19,6)  comment 'D4 有收入率：D4有收入人数除以有收入用户数，分母为 0 或未观察（尚未到该日）时为 NULL',
    income_d5_rate       decimal(19,6)  comment 'D5 有收入率：D5有收入人数除以有收入用户数，分母为 0 或未观察（尚未到该日）时为 NULL',
    income_d6_rate       decimal(19,6)  comment 'D6 有收入率：D6有收入人数除以有收入用户数，分母为 0 或未观察（尚未到该日）时为 NULL',
    income_d7_rate       decimal(19,6)  comment 'D7 有收入率：D7有收入人数除以有收入用户数，分母为 0 或未观察（尚未到该日）时为 NULL',
    income_d14_rate      decimal(19,6)  comment 'D14 有收入率：D14有收入人数除以有收入用户数，分母为 0 或未观察（尚未到该日）时为 NULL',
    first_withdraw_users bigint         comment '新增注册人数（完成首次提现）：cohort 日当天注册且当天完成对应档位首次提现的用户数，首次提现金额 app 3/32/33 为 0.5 美元、app 113 为 1.4 美元，不筛提现状态'
)
comment 'PWA 女端新增用户收入留存日报'
partitioned by (pt string comment 'cohort 业务日期（D0），yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 20261112 新增字段 first_withdraw_users（新增注册人数（完成首次提现））
-- alter table ads_pwa_new_user_income_di add columns (first_withdraw_users bigint comment '新增注册人数（完成首次提现）：cohort 日当天注册且当天完成对应档位首次提现的用户数，首次提现金额 app 3/32/33 为 0.5 美元、app 113 为 1.4 美元，不筛提现状态');

-- 每日执行，动态分区重写最近 15 天（cohort 日 bizdate-14 起）：以用户维表窗口内各天快照为主表（PWA 女端范围、按 cohort 日
-- 当天口径），左关联收入用户日（pwa_income_days）与当天首笔提现（内联子查询）标记是否收入、新增与新增完成首提；
-- 留存先按用户 × cohort 日出命中标志（sum(if(cohort 日 = 收入日 - k, 1, 0))，参考 ads_user_active_retention_status 的写法），
-- 再按 cohort 日与两个维度 with cube 汇总、过滤 cohort 日为空的行（比率按同组分子、分母计算）。

with pwa_income_days as (
    -- 窗口内逐用户逐日收入标记（仅消息金与视频两类正向流水；收入流水不单独限用户范围，由维表侧统一限定）
    select
        to_user_id,
        pt,
        max(case when change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_VIDEO_CALL' then 1 else 0 end) as is_video_income,
        max(case
            when change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_PWA4'
              or change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_MESSAGE_TEXT'
              or change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_INS_MESSAGE_TEXT'
            then 1 else 0 end) as is_message_income
    from sitindw.dwd_trade_pwa_balance_change_di
    where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -14, 'dd'), 'yyyyMMdd')
      and pt <= '${bizdate}'
      and to_user_id > 0
      and balance_change > 0
      and (change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_VIDEO_CALL'
        or change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_PWA4'
        or change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_MESSAGE_TEXT'
        or change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_INS_MESSAGE_TEXT')
    group by to_user_id, pt
)

insert overwrite table ads_pwa_new_user_income_di partition (pt)
select
    coalesce(face_score_type, 'ALL') as face_score_type,
    coalesce(register_type, 'ALL') as register_type,
    income_users,
    message_income_users,
    video_income_users,
    new_income_users,
    new_users,
    cast(round(cast(new_income_users as double) / nullif(new_users, 0), 6) as decimal(19, 6)) as new_income_rate,
    only_message_users,
    only_video_users,
    income_d1_users,
    income_d2_users,
    income_d3_users,
    income_d4_users,
    income_d5_users,
    income_d6_users,
    income_d7_users,
    income_d14_users,
    cast(round(cast(income_d1_users as double) / nullif(income_users, 0), 6) as decimal(19, 6)) as income_d1_rate,
    cast(round(cast(income_d2_users as double) / nullif(income_users, 0), 6) as decimal(19, 6)) as income_d2_rate,
    cast(round(cast(income_d3_users as double) / nullif(income_users, 0), 6) as decimal(19, 6)) as income_d3_rate,
    cast(round(cast(income_d4_users as double) / nullif(income_users, 0), 6) as decimal(19, 6)) as income_d4_rate,
    cast(round(cast(income_d5_users as double) / nullif(income_users, 0), 6) as decimal(19, 6)) as income_d5_rate,
    cast(round(cast(income_d6_users as double) / nullif(income_users, 0), 6) as decimal(19, 6)) as income_d6_rate,
    cast(round(cast(income_d7_users as double) / nullif(income_users, 0), 6) as decimal(19, 6)) as income_d7_rate,
    cast(round(cast(income_d14_users as double) / nullif(income_users, 0), 6) as decimal(19, 6)) as income_d14_rate,
    first_withdraw_users,
    pt
from (
    select
        pt,
        face_score_type,
        register_type,
        sum(is_income) as income_users,
        sum(is_message_income) as message_income_users,
        sum(is_video_income) as video_income_users,
        sum(is_new_income) as new_income_users,
        sum(is_new_user) as new_users,
        sum(is_first_withdraw) as first_withdraw_users,
        sum(is_only_message) as only_message_users,
        sum(is_only_video) as only_video_users,
        case when pt <= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -1, 'dd'), 'yyyyMMdd') then sum(is_income_d1) end as income_d1_users,
        case when pt <= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -2, 'dd'), 'yyyyMMdd') then sum(is_income_d2) end as income_d2_users,
        case when pt <= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -3, 'dd'), 'yyyyMMdd') then sum(is_income_d3) end as income_d3_users,
        case when pt <= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -4, 'dd'), 'yyyyMMdd') then sum(is_income_d4) end as income_d4_users,
        case when pt <= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -5, 'dd'), 'yyyyMMdd') then sum(is_income_d5) end as income_d5_users,
        case when pt <= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd') then sum(is_income_d6) end as income_d6_users,
        case when pt <= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -7, 'dd'), 'yyyyMMdd') then sum(is_income_d7) end as income_d7_users,
        case when pt <= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -14, 'dd'), 'yyyyMMdd') then sum(is_income_d14) end as income_d14_users
    from (
        select
            t1.user_id,
            t1.pt,
            t1.face_score_type,
            t1.register_type,
            max(t1.is_income) as is_income,
            max(t1.is_message_income) as is_message_income,
            max(t1.is_video_income) as is_video_income,
            max(t1.is_new_user) as is_new_user,
            max(t1.is_first_withdraw) as is_first_withdraw,
            max(if(t1.is_new_user = 1 and t1.is_income = 1, 1, 0)) as is_new_income,
            max(if(t1.is_income = 1 and t1.is_message_income = 1 and t1.is_video_income = 0, 1, 0)) as is_only_message,
            max(if(t1.is_income = 1 and t1.is_video_income = 1 and t1.is_message_income = 0, 1, 0)) as is_only_video,
            sum(if(t1.is_income = 1 and t1.pt = to_char(dateadd(to_date(t2.pt, 'yyyyMMdd'), -1, 'dd'), 'yyyyMMdd'), 1, 0)) as is_income_d1,
            sum(if(t1.is_income = 1 and t1.pt = to_char(dateadd(to_date(t2.pt, 'yyyyMMdd'), -2, 'dd'), 'yyyyMMdd'), 1, 0)) as is_income_d2,
            sum(if(t1.is_income = 1 and t1.pt = to_char(dateadd(to_date(t2.pt, 'yyyyMMdd'), -3, 'dd'), 'yyyyMMdd'), 1, 0)) as is_income_d3,
            sum(if(t1.is_income = 1 and t1.pt = to_char(dateadd(to_date(t2.pt, 'yyyyMMdd'), -4, 'dd'), 'yyyyMMdd'), 1, 0)) as is_income_d4,
            sum(if(t1.is_income = 1 and t1.pt = to_char(dateadd(to_date(t2.pt, 'yyyyMMdd'), -5, 'dd'), 'yyyyMMdd'), 1, 0)) as is_income_d5,
            sum(if(t1.is_income = 1 and t1.pt = to_char(dateadd(to_date(t2.pt, 'yyyyMMdd'), -6, 'dd'), 'yyyyMMdd'), 1, 0)) as is_income_d6,
            sum(if(t1.is_income = 1 and t1.pt = to_char(dateadd(to_date(t2.pt, 'yyyyMMdd'), -7, 'dd'), 'yyyyMMdd'), 1, 0)) as is_income_d7,
            sum(if(t1.is_income = 1 and t1.pt = to_char(dateadd(to_date(t2.pt, 'yyyyMMdd'), -14, 'dd'), 'yyyyMMdd'), 1, 0)) as is_income_d14
        from (
            select
                t1.user_id,
                t1.pt,
                t1.face_score_type,
                -- to_date 返回 DATETIME，须 cast 成 DATE 才能与 t1.register_day 做 datediff，勿省略。
                case
                    when t1.register_day is null then null
                    when datediff(cast(to_date(t1.pt, 'yyyyMMdd') as date), t1.register_day, 'dd') <= 0 then '当日新增'
                    when datediff(cast(to_date(t1.pt, 'yyyyMMdd') as date), t1.register_day, 'dd') >= 1
                      and datediff(cast(to_date(t1.pt, 'yyyyMMdd') as date), t1.register_day, 'dd') <= 7 then '新增1-7天'
                    else '新增7天以上'
                end as register_type,
                case when t2.to_user_id is not null then 1 else 0 end as is_income,
                coalesce(t2.is_message_income, 0) as is_message_income,
                coalesce(t2.is_video_income, 0) as is_video_income,
                t1.is_new_user,
                -- 新增完成首次提现：当天注册且当天首笔提现金额等于对应档位（不筛提现状态）
                case when t1.is_new_user = 1 and t3.user_id is not null then 1 else 0 end as is_first_withdraw
            from (
                -- 用户维表快照（窗口内各天）：PWA 女端范围、按（用户、快照日）取 cohort 日当天的注册日与颜值；
                -- 并标记当天注册的用户（is_new_user = 1 即新增用户行），同时按快照日 app_name 取首提档位金额
                select
                    pt,
                    user_id,
                    to_date(created_at) as register_day,
                    case when to_char(to_date(created_at), 'yyyyMMdd') = pt then 1 else 0 end as is_new_user,
                    case when face_score rlike '^[0-9]+$' and cast(face_score as bigint) >= 70 then '小美' else '非小美' end as face_score_type,
                    cast(case when app_name = 'earningai_android' then 1.4 else 0.5 end as decimal(19, 4)) as first_withdraw_amount
                from sitindw.dim_user_info_df
                where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -14, 'dd'), 'yyyyMMdd')
                  and pt <= '${bizdate}'
                  and (app_name = 'haven_pwa' or app_name = 'savvy' or app_name = 'savvy_android' or app_name = 'earningai_android')
                  and gender = 'female'
                  and deleted_at is null
            ) t1
            left join pwa_income_days t2 on t1.user_id = t2.to_user_id and t1.pt = t2.pt
            left join (
                -- 当天最早一笔提现（不限金额，按 create_time 排序取第一笔；不筛提现状态）
                select
                    user_id,
                    pt,
                    amount
                from (
                    select
                        user_id,
                        pt,
                        cast(amount as decimal(19, 4)) as amount,
                        -- create_time 为 yyyy-MM-dd HH:mi:ss，按字符串排序即时间顺序；to_date 会丢时分秒，不能用于取首笔
                        row_number() over (partition by user_id, pt order by create_time) as rn
                    from sitindw.dwd_trade_withdraw_di
                    where pt >= to_char(dateadd(to_date('${bizdate}', 'yyyyMMdd'), -14, 'dd'), 'yyyyMMdd')
                      and pt <= '${bizdate}'
                ) t
                where rn = 1
            ) t3 on t1.user_id = t3.user_id and t1.pt = t3.pt and t1.first_withdraw_amount = t3.amount
            -- 行粒度为 PWA 女端用户日（当天快照）：是否新增（is_new_user）、新增完成首提（is_first_withdraw）、
            -- 是否有收入（is_income）均为行标记，交由维度汇总
        ) t1
        -- 留存命中判定：关联同一用户窗口内全部收入日，cohort 日 = 收入日 - k（k = 1 至 7、14）
        left join pwa_income_days t2 on t1.user_id = t2.to_user_id
        group by t1.user_id, t1.pt, t1.face_score_type, t1.register_type
    ) t
    group by pt, face_score_type, register_type with cube
) t
where pt is not null
;
