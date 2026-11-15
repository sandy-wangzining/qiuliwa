-- dws_user_profile_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-14 18:53:47
--********************************************************************--

with base_profile as (
    SELECT  
        user_id -- 用户 ID
        ,username -- 用户名
        ,nickname -- 昵称
        ,gender -- 性别名称；0、NULL=unknown；1=male，2=female，3=non_binary；未识别码=unknown
        ,age -- 年龄
        ,birthday -- 生日；NULL 或空串=unknown
        ,race -- 种族名称；0、NULL=unknown；1=white，2=black，3=hispanic，4=asian，5=non_black，6=brown；未识别码=unknown
        ,app_name -- 所属 App 名称；通过 dim_pub_app_df 维表映射；无匹配=unknown
        ,platform -- 客户端平台名称；0、NULL=unknown；1=ios，2=android，3=pc；未识别码=unknown
        ,cai_user_type -- 用户类型名称；0、NULL=unknown；1=user，2=cai_bot，3=digital_human，4=user_fake；未识别码=unknown
        ,regulation_status -- 账号状态名称；NULL=unknown；0=active，1=kgroup，2=banned，3=admin，4=collaborator，5=suspended，6=reported；未识别码=unknown
        ,locale -- 语言代码；NULL=unknown；0=en，1=es，2=de，3=id，4=fil，5=it，6=fr，7=pt，8=in；未识别码=unknown
        ,pending -- 资料待完善标识：true=占位用户，false=已完善资料
        ,user_source -- 注册或归因来源
        ,if(LENGTH(trim(apps_flyer_id))>0,trim(apps_flyer_id),null) apps_flyer_id -- AppsFlyer 用户 ID
        ,ref_code -- 推荐码
        ,phone_number -- 手机号码
        ,if(LENGTH(trim(email))>0,trim(email),null) email -- 邮箱
        ,ins_id -- Instagram ID
        ,ins_avatar -- Instagram 头像
        ,country -- 国家；无地区记录=unknown
        ,if(nvl(region,'') not in ('0',''),region,null) region -- 地区；无地区记录=unknown
        ,if(nvl(province,'') not in ('0',''),province,null) province -- 省或州；无地区记录=unknown
        ,if(nvl(city,'') not in ('0',''),city,null) city -- 城市；无地区记录=unknown
        ,zip_code -- 邮政编码
        ,preferred_location -- 偏好城市和省州
        ,double(longitude) longitude -- 经度
        ,double(latitude) latitude -- 纬度
        ,ip -- IP 地址；无地区记录=unknown
        ,BIGINT(face_score) face_score -- 颜值分；NULL 或源值 0=unknown
        ,BIGINT(sexual_score) sexual_score -- 性吸引力分数；NULL 或源值 0=unknown
        ,BIGINT(condition) condition -- 状态分；NULL 或源值 0=unknown
        ,BIGINT(sus_bot) sus_bot -- 疑似机器人风险分；NULL 或源值 0=unknown
        ,BIGINT(condition) height -- 身高；NULL 或 0=unknown
        ,is_face_verified -- 是否通过人脸验证
        ,is_pwa_video_verify -- 是否通过 PWA 视频验证
        ,profession -- 职业
        ,education -- 教育信息
        ,bio -- 个人简介
        ,avatar_id -- 头像 ID
        ,profile_image -- 主页图片
        ,custom_avatar -- 自定义头像
        ,review_custom_avatar -- 待审核自定义头像
        ,selfie -- 自拍图片
        ,beautified_avatar -- 美化头像
        ,avatar_desc -- 头像描述
        ,photo_style -- 照片风格
        ,photo_describe -- 照片描述
        ,emoji_avatar -- Emoji 头像
        ,emoji_avatar_grey -- 灰色或休眠状态 Emoji 头像
        ,emoji_avatar_work -- 工作状态 Emoji 头像
        ,created_at -- 注册时间；格式 yyyy-MM-dd HH:mm:ss，美东时间
        ,updated_at -- 用户更新时间；格式 yyyy-MM-dd HH:mm:ss，美东时间
        ,deleted_at -- 用户删除时间；NULL 表示未删除，格式 yyyy-MM-dd HH:mm:ss，美东时间
        ,last_visit_time -- 最近访问时间；源字段为 timestamp，格式 yyyy-MM-dd HH:mm:ss；无操作记录或源值 NULL 时保留 NULL，美东时间
    FROM    sitindw.dim_user_info_df
    WHERE   pt = '${bizdate}'
    and     not pending -- 剔除未完善资料，处于占位状态的用户
)


,active_profile as (
    SELECT 
        user_id
        ,last_visit_date -- 末次活跃日期，美东时间 yyyy-MM-dd格式
        ,video_ring_exposure_count -- 近7日恋爱铃被曝光次数（女端）
        ,video_ring_click_count -- 近7日恋爱铃被点击次数（女端）
        ,video_ring_ctr -- 近7日恋爱铃CTR（女端）（点击次数 / 曝光次数）
        
        ,video_connect_recieve_cnt -- 近7日收到视频来电次数（女端）
        ,video_connect_succ_cnt -- 近7日视频通话（接通）次数（女端）
        ,video_connect_call_duration -- 近7日视频通话总时长（秒）（女端）
        ,avg_video_connect_call_duration -- 近7日平均视频通话总时长（秒）（女端）
    FROM sitindw.dws_user_active_profile_df
    where pt = '${bizdate}'
)

-- 投放归因信息
,ug_attr_profile as (
    select
        user_id -- 用户ID
        ,channel -- 广告渠道
        ,account_id -- 账号ID
        ,account_name -- 账号名称
        ,campaign_id -- 投放计划ID
        ,campaign_name -- 投放计划名称
        ,adset_id -- 广告组ID
        ,adset_name -- 广告组名称
        ,ad_id -- 广告ID
        ,ad_name -- 广告名称
        ,promoted_app_id
        ,app_package -- 应用包名
        ,app_store -- 应用市场
        ,app_store_url -- 应用市场链接
        ,af_payload -- appflyer事件自定义参数
        ,attr_time -- 归因事件时间（美东时区）
        ,push_time -- 注册事件推送时间（美东时区）
    from sitindw.dws_user_ug_profile_df 
    WHERE pt = '${bizdate}'
)

INSERT OVERWRITE TABLE dws_user_profile_df partition (pt = '${bizdate}')
SELECT
    base_profile.user_id user_id -- 用户 ID
    ,username -- 用户名
    ,nickname -- 昵称
    ,gender -- 性别名称；0、NULL=unknown；1=male，2=female，3=non_binary；未识别码=unknown
    ,age -- 年龄
    ,birthday -- 生日；NULL 或空串=unknown
    ,race -- 种族名称；0、NULL=unknown；1=white，2=black，3=hispanic，4=asian，5=non_black，6=brown；未识别码=unknown
    ,app_name -- 所属 App 名称；通过 dim_pub_app_df 维表映射；无匹配=unknown
    ,platform -- 客户端平台名称；0、NULL=unknown；1=ios，2=android，3=pc；未识别码=unknown
    ,cai_user_type -- 用户类型名称；0、NULL=unknown；1=user，2=cai_bot，3=digital_human，4=user_fake；未识别码=unknown
    ,regulation_status -- 账号状态名称；NULL=unknown；0=active，1=kgroup，2=banned，3=admin，4=collaborator，5=suspended，6=reported；未识别码=unknown
    ,locale -- 语言代码；NULL=unknown；0=en，1=es，2=de，3=id，4=fil，5=it，6=fr，7=pt，8=in；未识别码=unknown
    ,pending -- 资料待完善标识：true=占位用户，false=已完善资料
    ,user_source -- 注册或归因来源
    ,apps_flyer_id -- AppsFlyer 用户 ID
    ,ref_code -- 推荐码
    ,phone_number -- 手机号码
    ,email -- 邮箱
    ,ins_id -- Instagram ID
    ,ins_avatar -- Instagram 头像
    ,country -- 国家；无地区记录=unknown
    ,region -- 地区；无地区记录=unknown
    ,province -- 省或州；无地区记录=unknown
    ,city -- 城市；无地区记录=unknown
    ,zip_code -- 邮政编码
    ,preferred_location -- 偏好城市和省州
    ,longitude -- 经度
    ,latitude -- 纬度
    ,ip -- IP 地址；无地区记录=unknown
    ,face_score -- 颜值分；NULL 或源值 0=unknown
    ,sexual_score -- 性吸引力分数；NULL 或源值 0=unknown
    ,condition -- 状态分；NULL 或源值 0=unknown
    ,sus_bot -- 疑似机器人风险分；NULL 或源值 0=unknown
    ,height -- 身高；NULL 或 0=unknown
    ,is_face_verified -- 是否通过人脸验证
    ,is_pwa_video_verify -- 是否通过 PWA 视频验证
    ,profession -- 职业
    ,education -- 教育信息
    ,bio -- 个人简介
    ,avatar_id -- 头像 ID
    ,profile_image -- 主页图片
    ,custom_avatar -- 自定义头像
    ,review_custom_avatar -- 待审核自定义头像
    ,selfie -- 自拍图片
    ,beautified_avatar -- 美化头像
    ,avatar_desc -- 头像描述
    ,photo_style -- 照片风格
    ,photo_describe -- 照片描述
    ,emoji_avatar -- Emoji 头像
    ,emoji_avatar_grey -- 灰色或休眠状态 Emoji 头像
    ,emoji_avatar_work -- 工作状态 Emoji 头像
    ,created_at -- 注册时间；格式 yyyy-MM-dd HH:mm:ss，美东时间
    ,updated_at -- 用户更新时间；格式 yyyy-MM-dd HH:mm:ss，美东时间
    ,deleted_at -- 用户删除时间；NULL 表示未删除，格式 yyyy-MM-dd HH:mm:ss，美东时间
    ,last_visit_time -- 最近访问时间；源字段为 timestamp，格式 yyyy-MM-dd HH:mm:ss；无操作记录或源值 NULL 时保留 NULL，美东时间
    
    ,last_visit_date -- 末次活跃日期，美东时间 yyyy-MM-dd格式
    ,video_ring_exposure_count -- 近7日恋爱铃被曝光次数（女端）
    ,video_ring_click_count -- 近7日恋爱铃被点击次数（女端）
    ,video_ring_ctr -- 近7日恋爱铃CTR（女端）（点击次数 / 曝光次数）
    
    ,video_connect_recieve_cnt -- 近7日收到视频来电次数（女端）
    ,video_connect_succ_cnt -- 近7日视频通话（接通）次数（女端）
    ,video_connect_call_duration -- 近7日视频通话总时长（秒）（女端）
    ,avg_video_connect_call_duration -- 近7日平均视频通话总时长（秒）（女端）
    
    ,channel -- 广告渠道
    ,account_id -- 账号ID
    ,account_name -- 账号名称
    ,campaign_id -- 投放计划ID
    ,campaign_name -- 投放计划名称
    ,adset_id -- 广告组ID
    ,adset_name -- 广告组名称
    ,ad_id -- 广告ID
    ,ad_name -- 广告名称
    ,promoted_app_id
    ,app_package -- 应用包名
    ,app_store -- 应用市场
    ,app_store_url -- 应用市场链接
    ,af_payload -- appflyer事件自定义参数
    ,attr_time -- 归因事件时间（美东时区）
    ,push_time -- 注册事件推送时间（美东时区）
FROM
    base_profile

    left join 
    
    active_profile
    on base_profile.user_id = active_profile.user_id

    left join 
    
    ug_attr_profile -- 投放归因信息
    on base_profile.user_id = ug_attr_profile.user_id
;
