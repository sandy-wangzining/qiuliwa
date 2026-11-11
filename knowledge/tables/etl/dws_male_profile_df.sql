-- dws_male_profile_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- ============================================================
-- dws_male_profile_df：男端用户画像宽表（5 分钟全量重算，建表 + 一条 insert）
--
-- 目录：数据体系/基础数仓（目标表不带前缀）
--
-- 口径说明：
--   1. 主表：sitindw.dim_user_info_df 最新分区中的男用户。
--   2. app_name 取 dim_user_info_df.app_name；app_id 经 dim_pub_app_df 反查，未命中为 unknown。
--   3. 关联用户列表直接由 dim_user_device_df 全量重算：
--      同 device_id 或 bd_did 的用户互相关联，不做传递闭包。
--   4. 关系列表从 mapping 全量重算（mapping 取 dim_user_device_df 最新分区），不依赖结果表上一分区。
--   5. 本表 pt、update_time 统一美东；update_time 仅在用户画像列内容变化时更新，目标分区用 ${bizdate}，节点参数必须为当天。
--   6. 排除匿名用户和占位账号 user_id = '0'。
--   7. relate_user_id_list 为方括号数组字符串，如 [1,2,3]；无关联为 []。
--   8. swipe_match_info：当前男用户自己账号的划卡曝光；将上一分区 DWS 数组与最近 2 天
--      DWD 划卡按 (target_user_id, target_type) 合并去重，取最近一次 show_at；
--      target_type = pwa/dh；show_at 转美东；不包含同 device_id / bd_did 关联账号的划卡。
--   9. 划卡曝光源：dwd_social_user_swipe_di（已按划卡记录落明细）；
--      只扫最近 2 天，历史曝光从 DWS 上一分区继承。
--
-- 执行说明：
--   1. 首次必须先执行 dim_user_device_df_backfill.sql、
--      dwd_social_user_swipe_di_backfill.sql 和 dws_male_profile_df_backfill.sql。
--   2. 参数 ${bizdate}：目标分区日期 yyyyMMdd（美东）；节点参数必须配置为当天。
--   3. 每 5 分钟跑一次；依赖 dim_user_device_df、dwd_social_user_swipe_di、
--      dim_pub_app_df、dim_user_info_df。
--   4. swipe_match_info 读取上一分区 DWS 数据与最近 2 天 DWD 数据，按 target 合并去重。
-- ============================================================

create table if not exists dws_male_profile_df
(
    user_id             string  comment '男端用户 ID（userinfo.user_id，字符串）',
    app_id              string  comment '男用户 App 码值（userinfo.app_name，未命中为 unknown）',
    app_name            string  comment '男用户 App 名称（dim_pub_app_df 映射，未命中为 unknown）',
    relate_user_id_list string  comment '同 device_id 或 bd_did 的其他 user_id 数组：方括号包裹、英文逗号分隔、字符串升序、不含自己；如 [1,2,3]，无关联为 []',
    swipe_match_info    string  comment '当前男用户自己的划卡曝光 JSON 数组：[{"target_user_id":"...","target_type":"dh/pwa","show_at":"yyyy-MM-dd HH:mi:ss"}]',
    update_time         string  comment '用户画像列内容最后变化时间，美东时间 yyyy-MM-dd HH:mi:ss'
)
partitioned by (pt string comment '快照日期 yyyyMMdd（美东）')
stored as aliorc
tblproperties ('comment' = '男端用户画像宽表：全部男用户（userinfo gender=1 且未删除），一行一个 user_id；含关联用户和本人划卡曝光')
lifecycle 90;

with mapping as
(
    select
        user_id,
        device_id,
        bd_did
    from sitindw.dim_user_device_df
    where pt = max_pt('sitindw.dim_user_device_df')
      and user_id <> '0'
),
old_profile as
(
    select
        user_id,
        update_time,
        app_id,
        app_name,
        relate_user_id_list,
        swipe_match_info
    from sitindw.dws_male_profile_df
    where pt = max_pt('sitindw.dws_male_profile_df')
),
swipe_merged as
(
    select
        t1.user_id,
        concat('[', concat_ws(',', sort_array(collect_set(to_json(named_struct(
            'target_user_id', t1.target_user_id,
            'target_type', t1.target_type,
            'show_at', t1.show_at
        ))))), ']') as swipe_match_info
    from
    (
        select
            t1.user_id,
            t1.target_user_id,
            t1.target_type,
            max(t1.show_at) as show_at
        from
        (
            select
                t1.user_id,
                item.target_user_id as target_user_id,
                item.target_type as target_type,
                item.show_at as show_at
            from old_profile t1
            lateral view explode(from_json(coalesce(t1.swipe_match_info, '[]'), 'array<struct<target_user_id:string,target_type:string,show_at:string>>')) t2 as item

            union all

            select
                cast(t1.swipe_user_id as string) as user_id,
                cast(t1.target_user_id as string) as target_user_id,
                t1.target_type,
                t1.swipe_time as show_at
            from
            (
                select
                    swipe_user_id,
                    target_user_id,
                    target_type,
                    max(swipe_time) as swipe_time
                from sitindw.dwd_social_user_swipe_di
                where pt >= to_char(dateadd(to_date(max_pt('sitindw.dwd_social_user_swipe_di'), 'yyyyMMdd'), -2, 'dd'), 'yyyyMMdd')
                  and pt <= max_pt('sitindw.dwd_social_user_swipe_di')
                  and (target_type = 'pwa' or target_type = 'dh')
                  and swipe_user_id is not null
                  and target_user_id is not null
                  and swipe_time is not null
                group by swipe_user_id, target_user_id, target_type
            ) t1
        ) t1
        group by t1.user_id, t1.target_user_id, t1.target_type
    ) t1
    group by t1.user_id
)

insert overwrite table dws_male_profile_df partition (pt = '${bizdate}')
select
    t1.user_id,
    t1.app_id,
    t1.app_name,
    t1.relate_user_id_list,
    t1.swipe_match_info,
    case
        when t2.user_id is not null
          and t1.app_id = t2.app_id
          and t1.app_name = t2.app_name
          and t1.relate_user_id_list = t2.relate_user_id_list
          and t1.swipe_match_info = t2.swipe_match_info
        then t2.update_time
        else to_char(current_timestamp(), 'yyyy-MM-dd HH:mi:ss', 'America/New_York')
    end as update_time
from
(
    select
        t1.user_id,
        t1.app_id,
        t1.app_name,
        t1.relate_user_id_list,
        coalesce(t2.swipe_match_info, '[]') as swipe_match_info
    from
    (
        select
            t1.user_id,
            t1.app_id,
            t1.app_name,
            coalesce(t2.relate_user_id_list, '[]') as relate_user_id_list
        from
        (
            select
                cast(t1.user_id as string) as user_id,
                coalesce(t2.app_id, 'unknown') as app_id,
                coalesce(t1.app_name, 'unknown') as app_name
            from sitindw.dim_user_info_df t1
            left join sitindw.dim_pub_app_df t2 on t2.app_name = t1.app_name and t2.pt = max_pt('sitindw.dim_pub_app_df')
            where t1.pt = max_pt('sitindw.dim_user_info_df')
              and t1.gender = 'male'
              and t1.deleted_at is null
        ) t1
        left join
        (
            select
                t1.user_id,
                concat('[', coalesce(concat_ws(',', sort_array(collect_set(t2.relate_user))), ''), ']') as relate_user_id_list
            from mapping t1
            left join
            (
                select
                    t1.user_id,
                    t2.user_id as relate_user
                from mapping t1
                inner join mapping t2 on t1.device_id = t2.device_id and t1.user_id <> t2.user_id

                union all

                select
                    t1.user_id,
                    t2.user_id as relate_user
                from mapping t1
                inner join mapping t2 on t1.bd_did = t2.bd_did and t1.user_id <> t2.user_id
            ) t2 on t1.user_id = t2.user_id
            group by t1.user_id
        ) t2 on t1.user_id = t2.user_id
    ) t1
    left join swipe_merged t2 on t1.user_id = t2.user_id
) t1
left join old_profile t2 on t1.user_id = t2.user_id;
