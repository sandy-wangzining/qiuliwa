-- dwd_social_swipe_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_social_swipe_di(
    record_id BIGINT COMMENT '源记录 ID，溯源 male_swipe_record.record_id（源表主键 record_id + swipe_time）',
    male_user_id BIGINT COMMENT '划卡男用户 ID',
    app_name STRING COMMENT '男方用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；无匹配为 unknown',
    target_id BIGINT COMMENT '被划目标用户 ID（target_type = female_user 为真人女用户、dh_card 为数字人用户），均来自 userinfo',
    target_type STRING COMMENT '目标类型名称：female_user（源码值 1）、dh_card（源码值 3）；未识别为 unknown',
    is_like BOOLEAN COMMENT '是否右滑喜欢；true = 右滑，false = 左滑',
    view_duration DECIMAL(19,4) COMMENT '卡片浏览时长，单位秒，保留毫秒（源为毫秒）',
    swipe_time STRING COMMENT '划卡时间，yyyy-MM-dd HH:mi:ss，美东时间；源为毫秒 epoch',
    card_type STRING COMMENT '卡片类型名称：online_real（源码值 1）、offline_real（源码值 2）、dh（源码值 3）；未识别为 unknown',
    created_at STRING COMMENT '记录落库时间，yyyy-MM-dd HH:mi:ss，美东时间'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='DWD 社交域男性划卡行为明细表，一条划卡记录一行') LIFECYCLE 36500;
