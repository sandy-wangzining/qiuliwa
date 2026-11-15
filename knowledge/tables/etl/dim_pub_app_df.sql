-- dim_pub_app_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PG 应用主档 archat.matrix_app_info（MC 同步表 ods_prod_pg_dora_archat_matrix_app_info_rt）；
--    Android 包名取 archat.matrix_google_play_config（ods_prod_pg_dora_archat_matrix_google_play_config_rt）；
--    iOS App Store 数字 ID 取 archat.matrix_apple_store_config（ods_prod_pg_dora_archat_matrix_apple_store_config_rt）。
-- 2. app_name、platform 统一转小写；appid 9/11/12 保留维表历史命名 dora_android、doni_android、jovia_android（主档名分别为 ETERNA、DONI、KVIO），其余取主档名。
-- 3. 软删（deleted = true）不输出；不按 app_status 过滤，PENDING/OFFLINE 仍输出，避免用户已产生交易但无映射。
-- 4. byteplus_id 取 byteplus_key_config.app_id（BytePlus AppId），按 appid 关联（配置表 appid 唯一），无配置为 null。
-- 5. app_package：Android 取 package_name，iOS 取 'id' + app_apple_id（与 XMP store_package_id 同格式），无配置为 null。
-- 6. 包名映射按 app_info 平台过滤：com.vampire.mila 同时配置 appid 49（iOS）和 54（Android），Android 只保留 54（流水验证走 54）。
-- 7. 同一 app_apple_id 对应多个 appid（gracechat 4/31、aurafriends 5/19）不做去重，两行都会带同一个 app_package。

create table if not exists dim_pub_app_df (
    app_id      bigint  comment 'app_id',
    app_name    string  comment 'app_name',
    platform    string  comment 'ios/android',
    byteplus_id string  comment 'BytePlus AppId，无配置为 null',
    app_package string  comment '应用商店标识：Android 为包名，iOS 为 id + Apple 数字 ID；无配置为 null'
) comment 'appid映射维表全量快照'
partitioned by (pt string comment '快照日期，yyyyMMdd')
stored as aliorc lifecycle 36500;

-- 20260928 新增字段：byteplus_id（BytePlus AppId，无配置为 null）
-- alter table dim_pub_app_df add columns if not exists (byteplus_id string comment 'BytePlus AppId，无配置为 null');

-- 20261022 新增字段：app_package（应用商店标识：Android 为包名，iOS 为 id + Apple 数字 ID；无配置为 null）
-- alter table dim_pub_app_df add columns if not exists (app_package string  comment '应用商店标识：Android 为包名，iOS 为 id + Apple 数字 ID；无配置为 null');

insert overwrite table dim_pub_app_df partition (pt = '${bizdate}')
select
    t1.appid as app_id,
    case
        when t1.appid = 9 then 'dora_android'
        when t1.appid = 11 then 'doni_android'
        when t1.appid = 12 then 'jovia_android'
        else lower(t1.app_name)
    end as app_name,
    lower(t1.platform) as platform,
    t2.app_id as byteplus_id,
    case
        when lower(t1.platform) = 'android' then t3.package_name
        when lower(t1.platform) = 'ios' and t4.app_apple_id is not null then concat('id', cast(t4.app_apple_id as string))
        else null
    end as app_package
from sitindw.ods_prod_pg_dora_archat_matrix_app_info_rt t1
left join
(
    select
        appid,
        app_id
    from sitindw.ods_prod_pg_dora_archat_matrix_byteplus_key_config_rt
    where deleted = false
) t2 on t1.appid = t2.appid
left join
(
    select
        appid,
        package_name
    from sitindw.ods_prod_pg_dora_archat_matrix_google_play_config_rt
    where deleted = false
) t3 on t1.appid = t3.appid and lower(t1.platform) = 'android'
left join
(
    select
        appid,
        app_apple_id
    from sitindw.ods_prod_pg_dora_archat_matrix_apple_store_config_rt
    where deleted = false
) t4 on t1.appid = t4.appid and lower(t1.platform) = 'ios'
where t1.deleted = false
order by app_id asc
;
