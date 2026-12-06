-- dim_user_info_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 用户信息全量快照，一名用户一条记录。
-- 以 userinfo 为主表，按 user_id 关联唯一的用户地区记录。
-- 按 user_id 关联用户最近操作记录，获取最近访问时间。
-- dt 为快照日期，格式 yyyyMMdd；源时间保留原值，不做时区转换。
-- app_name 编码通过关联 dim_pub_app_df 维表映射为名称。
-- 枚举和默认 0 指标按业务规则转换；用户输入文本不做枚举转换。
-- 枚举码与名称字段不重复落列：使用原字段名承载名称值，原码值写入字段注释。
-- 源字段默认码 0 在维表统一展示为 unknown；业务有效码 0（如 active、en）保留业务名称。
-- 数据来自 RT 当前态表，历史分区重跑反映重跑时可见的用户状态，不用于还原历史时点状态。
-- userinfo、user_geo_location_rt 和 user_last_operation_rt 均为无分区 RT 当前态表。
-- userinfo.user_id 为主键，用户地区表和用户最近操作表均按 user_id 一名用户一条记录关联。
-- dim_pub_app_df 取最新分区（max_pt），不要求本任务执行前完成当天分区。

create table if not exists dim_user_info_df
(
    user_id                 bigint   comment '用户 ID',
    username                string   comment '用户名',
    nickname                string   comment '昵称',
    gender                  string   comment '性别名称；0、NULL=unknown；1=male，2=female，3=non_binary；未识别码=unknown',
    age                     bigint   comment '年龄',
    birthday                string   comment '生日；NULL 或空串=unknown',
    race                    string   comment '种族名称；0、NULL=unknown；1=white，2=black，3=hispanic，4=asian，5=non_black，6=brown；未识别码=unknown',
    app_name                string   comment '所属 App 名称；userinfo.app_name 通过 sitindw.dim_pub_app_df 映射；无匹配=unknown',
    platform                string   comment '客户端平台名称；0、NULL=unknown；1=ios，2=android，3=pc；未识别码=unknown',
    cai_user_type           string   comment '用户类型名称；0、NULL=unknown；1=user，2=cai_bot，3=digital_human，4=user_fake；未识别码=unknown',
    regulation_status       string   comment '账号状态名称；NULL=unknown；0=active，1=kgroup，2=banned，3=admin，4=collaborator，5=suspended，6=reported；未识别码=unknown',
    locale                  string   comment '语言代码；NULL=unknown；0=en，1=es，2=de，3=id，4=fil，5=it，6=fr，7=pt，8=in；未识别码=unknown',
    pending                 boolean  comment '资料待完善标识；源字段 NULL 按 false 处理：true=占位用户，false=已完善资料或源值 NULL',
    user_source             string   comment '注册或归因来源',
    apps_flyer_id           string   comment 'AppsFlyer 用户 ID',
    ref_code                string   comment '推荐码',
    phone_number            string   comment '手机号码',
    email                   string   comment '邮箱',
    ins_id                  string   comment 'Instagram ID',
    ins_avatar              string   comment 'Instagram 头像',
    country                 string   comment '国家；无地区记录、NULL 或空串=unknown',
    region                  string   comment '地区；无地区记录、NULL 或空串=unknown',
    province                string   comment '省或州；无地区记录、NULL 或空串=unknown',
    city                    string   comment '城市；无地区记录、NULL 或空串=unknown',
    zip_code                string   comment '邮政编码',
    preferred_location      string   comment '偏好城市和省州',
    longitude               string   comment '经度；源值 NULL 或 0=unknown，源字段类型为 decimal(38,18)',
    latitude                string   comment '纬度；源值 NULL 或 0=unknown，源字段类型为 decimal(38,18)',
    ip                      string   comment 'IP 地址；无地区记录、NULL 或空串=unknown',
    face_score              string   comment '颜值分；NULL 或源值 0=unknown',
    sexual_score            string   comment '性吸引力分数；NULL 或源值 0=unknown',
    condition               string   comment '状态分；NULL 或源值 0=unknown',
    sus_bot                 string   comment '疑似机器人风险分；NULL 或源值 0=unknown',
    height                  string   comment '身高；NULL 或源值 0=unknown',
    is_face_verified        boolean  comment '是否通过人脸验证',
    is_pwa_video_verify     boolean  comment '是否通过 PWA 视频验证',
    profession              string   comment '职业',
    education               string   comment '教育信息',
    bio                     string   comment '个人简介',
    avatar_id               string   comment '头像 ID',
    profile_image           string   comment '主页图片',
    custom_avatar           string   comment '自定义头像',
    review_custom_avatar    string   comment '待审核自定义头像',
    selfie                  string   comment '自拍图片',
    beautified_avatar       string   comment '美化头像',
    avatar_desc             string   comment '头像描述',
    photo_style             string   comment '照片风格',
    photo_describe          string   comment '照片描述',
    emoji_avatar            string   comment 'Emoji 头像',
    emoji_avatar_grey       string   comment '灰色或休眠状态 Emoji 头像',
    emoji_avatar_work       string   comment '工作状态 Emoji 头像',
    created_at              string   comment '注册时间；格式 yyyy-MM-dd HH:mi:ss',
    updated_at              string   comment '用户更新时间；格式 yyyy-MM-dd HH:mi:ss',
    deleted_at              string   comment '用户删除时间；NULL 表示未删除，格式 yyyy-MM-dd HH:mi:ss',
    last_visit_time         string   comment '最近访问时间；源字段为 timestamp，格式 yyyy-MM-dd HH:mi:ss；无操作记录或源值 NULL 时保留 NULL'
)
comment '用户信息全量快照维表'
partitioned by (pt string comment '分区日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 20260909 新增字段
-- alter table dim_user_info_df add columns if not exists (last_visit_time string comment '最近访问时间；源字段为 timestamp，格式 yyyy-MM-dd HH:mi:ss；无操作记录或源值 NULL 时保留 NULL');

-- 每日全量覆盖 ${bizdate} 快照分区，仅保留截至 ${bizdate} 创建的用户。
insert overwrite table dim_user_info_df partition (pt = '${bizdate}')
select
    t1.user_id,
    t1.username,
    t1.nickname,
    case
        when t1.gender is null or t1.gender = 0 then 'unknown'
        when t1.gender = 1 then 'male'
        when t1.gender = 2 then 'female'
        when t1.gender = 3 then 'non_binary'
        else 'unknown'
    end as gender,
    t1.age,
    coalesce(nullif(trim(t1.birthday), ''), 'unknown') as birthday,
    case
        when t1.race is null or t1.race = 0 then 'unknown'
        when t1.race = 1 then 'white'
        when t1.race = 2 then 'black'
        when t1.race = 3 then 'hispanic'
        when t1.race = 4 then 'asian'
        when t1.race = 5 then 'non_black'
        when t1.race = 6 then 'brown'
        else 'unknown'
    end as race,
    coalesce(nullif(trim(t3.app_name), ''), 'unknown') as app_name,
    case
        when t1.platform is null or t1.platform = 0 then 'unknown'
        when t1.platform = 1 then 'ios'
        when t1.platform = 2 then 'android'
        when t1.platform = 3 then 'pc'
        else 'unknown'
    end as platform,
    case
        when t1.cai_user_type is null or t1.cai_user_type = 0 then 'unknown'
        when t1.cai_user_type = 1 then 'user'
        when t1.cai_user_type = 2 then 'cai_bot'
        when t1.cai_user_type = 3 then 'digital_human'
        when t1.cai_user_type = 4 then 'user_fake'
        else 'unknown'
    end as cai_user_type,
    case
        when t1.regulation_status is null then 'unknown'
        when t1.regulation_status = 0 then 'active'
        when t1.regulation_status = 1 then 'kgroup'
        when t1.regulation_status = 2 then 'banned'
        when t1.regulation_status = 3 then 'admin'
        when t1.regulation_status = 4 then 'collaborator'
        when t1.regulation_status = 5 then 'suspended'
        when t1.regulation_status = 6 then 'reported'
        else 'unknown'
    end as regulation_status,
    case
        when t1.locale is null then 'unknown'
        when t1.locale = 0 then 'en'
        when t1.locale = 1 then 'es'
        when t1.locale = 2 then 'de'
        when t1.locale = 3 then 'id'
        when t1.locale = 4 then 'fil'
        when t1.locale = 5 then 'it'
        when t1.locale = 6 then 'fr'
        when t1.locale = 7 then 'pt'
        when t1.locale = 8 then 'in'
        else 'unknown'
    end as locale,
    coalesce(t1.pending, false) as pending,
    t1.user_source,
    t1.apps_flyer_id,
    t1.ref_code,
    t1.phone_number,
    t1.email,
    t1.ins_id,
    t1.ins_avatar,
    coalesce(nullif(trim(t2.country), ''), 'unknown') as country,
    coalesce(nullif(trim(t2.region), ''), 'unknown') as region,
    coalesce(nullif(trim(t2.province), ''), 'unknown') as province,
    coalesce(nullif(trim(t2.city), ''), 'unknown') as city,
    t1.zip_code,
    t1.preferred_location,
    case when t1.longitude is null or t1.longitude = 0 then 'unknown' else cast(t1.longitude as string) end as longitude,
    case when t1.latitude is null or t1.latitude = 0 then 'unknown' else cast(t1.latitude as string) end as latitude,
    coalesce(nullif(trim(t2.ip), ''), 'unknown') as ip,
    case when t1.face_score is null or t1.face_score = 0 then 'unknown' else cast(t1.face_score as string) end as face_score,
    case when t1.sexual_score is null or t1.sexual_score = 0 then 'unknown' else cast(t1.sexual_score as string) end as sexual_score,
    case when t1.condition is null or t1.condition = 0 then 'unknown' else cast(t1.condition as string) end as condition,
    case when t1.sus_bot is null or t1.sus_bot = 0 then 'unknown' else cast(t1.sus_bot as string) end as sus_bot,
    case when t1.height is null or t1.height = 0 then 'unknown' else cast(t1.height as string) end as height,
    t1.is_face_verified,
    t1.is_pwa_video_verify,
    t1.profession,
    t1.education,
    t1.bio,
    t1.avatar_id,
    t1.profile_image,
    t1.custom_avatar,
    t1.review_custom_avatar,
    t1.selfie,
    t1.beautified_avatar,
    t1.avatar_desc,
    t1.photo_style,
    t1.photo_describe,
    t1.emoji_avatar,
    t1.emoji_avatar_grey,
    t1.emoji_avatar_work,
    date_format(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as created_at,
    date_format(t1.updated_at, 'yyyy-MM-dd HH:mi:ss') as updated_at,
    date_format(t1.deleted_at, 'yyyy-MM-dd HH:mi:ss') as deleted_at,
    date_format(t4.last_visit_time, 'yyyy-MM-dd HH:mi:ss') as last_visit_time
from sitindw.ods_prod_pg_dora_archat_userinfo_rt t1
left join
(
    select
        user_id,
        country,
        region,
        province,
        city,
        ip
    from sitindw.ods_prod_pg_dora_archat_user_geo_location_rt
) t2
    on t1.user_id = t2.user_id
left join
(
    select
        app_id,
        app_name
        from sitindw.dim_pub_app_df
        where pt = max_pt('sitindw.dim_pub_app_df')
    ) t3
    on t1.app_name = t3.app_id
left join
(
    select
        user_id
        ,max(last_visit_time) last_visit_time
    from
        (
            select
                user_id,
                last_visit_time
            from sitindw.ods_prod_pg_dora_archat_user_last_operation_rt -- 主要是男端活跃记录

            union all
            
            select
                user_id,
                updated_at last_visit_time
            from sitindw.ods_prod_pg_dora_archat_user_online_status_record_rt -- 主要是女端活跃记录
        ) union_active_detail
    GROUP BY 
        user_id
) t4
    on t1.user_id = t4.user_id
where date_format(t1.created_at, 'yyyyMMdd') <= '${bizdate}'
;