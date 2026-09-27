-- dim_pub_app_df
-- 由 DataWorks GetNodeCode 拉取（项目 sitindw）

-- 口径说明：
-- 1. 数据来源：PG 应用主档 archat.matrix_app_info（MC 同步表见下方来源表）。
-- 2. app_name、platform 统一转小写；appid 9/11/12 保留维表历史命名 dora_android、
--    doni_android、jovia_android（主档名分别为 ETERNA、DONI、KVIO），其余取主档名。
-- 3. 软删（deleted = true）不输出；不按 app_status 过滤，PENDING/OFFLINE 仍输出，
--    避免用户已产生交易但无映射。
-- 4. 原手工枚举版本见脚本末尾注释留档。

create table if not exists dim_pub_app_df (
    app_id   bigint comment 'app_id',
    app_name string comment 'app_name',
    platform string comment 'ios/android'
) comment 'appid映射维表全量快照'
partitioned by (pt string comment '快照日期，yyyyMMdd')
stored as aliorc lifecycle 36500;

insert overwrite table dim_pub_app_df partition (pt = '${bizdate}')
select
    appid as app_id,
    case
        when appid = 9 then 'dora_android'
        when appid = 11 then 'doni_android'
        when appid = 12 then 'jovia_android'
        else lower(app_name)
    end as app_name,
    lower(platform) as platform
from sitindw.ods_prod_pg_dora_archat_matrix_app_info_rt
where deleted = false
order by app_id asc
;

-- 以下为老的手appid映射（已由上方配置表逻辑替代，保留备查）
-- insert overwrite table dim_pub_app_df partition (pt = '${bizdate}')
--     select 0 as app_id,'unknown' as app_name,'unknown' as platform
--     union all select 1,'af','ios'
--     union all select 2,'haven','ios'
--     union all select 3,'haven_pwa','ios'
--     union all select 4,'gracechat','ios'
--     union all select 5,'wave','ios'
--     union all select 6,'balafriends','ios'
--     union all select 7,'lovia','ios'
--     union all select 8,'dora','ios'
--     union all select 9,'dora_android','android'
--     union all select 10,'poka','ios'
--     union all select 11,'doni_android','android'
--     union all select 12,'jovia_android','android'
--     union all select 13,'luma','ios'
--     union all select 14,'romi','ios'
--     union all select 15,'elara','ios'
--     union all select 16,'doni_ios','ios'
--     union all select 17,'yula','ios'
--     union all select 18,'romi_android','android'
--     union all select 19,'aura','ios'
--     union all select 20,'calai_usa','ios'
--     union all select 21,'kira','ios'
--     union all select 22,'vika','ios'
--     union all select 23,'kira_android','android'
--     union all select 24,'nalo','ios'
--     union all select 25,'nalo_android','android'
--     union all select 26,'riva','ios'
--     union all select 27,'mora','ios'
--     union all select 28,'ruby','ios'
--     union all select 29,'vika_android','android'
--     union all select 30,'ruby_android','android'
--     union all select 31,'gcv2','ios'
--     union all select 32,'savvy','ios'
--     union all select 33,'savvy_android','android'
--     union all select 34,'kairo','ios'
--     union all select 35,'iris','ios'
--     union all select 36,'iris_android','android'
--     union all select 37,'lumi','ios'
--     union all select 38,'lumi_android','android'
--     union all select 39,'vera','ios'
--     union all select 40,'soria','ios'
--     union all select 41,'sitin','ios'
--     union all select 42,'sitin_android','android'
--     union all select 43,'intro','ios'
--     union all select 44,'buzzme','ios'
--     union all select 45,'pitch','ios'
-- ;
