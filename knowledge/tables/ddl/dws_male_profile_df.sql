-- dws_male_profile_df
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dws_male_profile_df(
    user_id STRING COMMENT '男端 Dora 用户 ID（userinfo.user_id，字符串）',
    app_id STRING COMMENT '男用户 App 码值（userinfo.app_name，未命中为 unknown）',
    app_name STRING COMMENT '男用户 App 名称（dim_pub_app_df 映射，未命中为 unknown）',
    relate_user_id_list STRING COMMENT '同 device_id 或 bd_did 的其他 user_id 数组：方括号包裹、英文逗号分隔、字符串升序、不含自己；如 [1,2,3]，无关联为 []',
    swipe_match_info STRING COMMENT '当前账号及关联账号的划卡曝光 JSON：{"账号":[{"target_user_id":"...","target_type":"dh/pwa","show_at":"yyyy-MM-dd HH:mi:ss"}]}',
    update_time STRING COMMENT '本次计算时间，美东时间 yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '快照日期 yyyyMMdd（美东）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='男端用户画像宽表：全部男用户（userinfo gender=1 且未删除），一行一个 user_id；含关联用户和划卡曝光') LIFECYCLE 90;
