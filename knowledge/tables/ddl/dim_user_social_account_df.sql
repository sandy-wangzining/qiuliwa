-- dim_user_social_account_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dim_user_social_account_df(
    user_id BIGINT COMMENT '用户 ID',
    card_type STRING COMMENT '社交平台：IG(Instagram)、SNAPCHAT、X',
    account_id STRING COMMENT '该平台上的账号 id；card_type=IG 时即 Instagram account_id',
    nickname STRING COMMENT '该社交账号昵称',
    avatar_url STRING COMMENT '该社交账号头像 URL',
    app_name STRING COMMENT '用户所属 App 名称；userinfo.app_name 通过 sitindw.dim_pub_app_df 映射；无匹配=unknown',
    created_at STRING COMMENT '绑定时间；格式 yyyy-MM-dd HH:mi:ss',
    updated_at STRING COMMENT '更新时间；格式 yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '快照日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='用户社交账号全量快照维表，一名用户在一个平台一个账号') LIFECYCLE 36500;
