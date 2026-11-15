-- dws_female_profile_pd_hf
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dws_female_profile_pd_hf(
    ssid STRING COMMENT '男方 ssid',
    `day` STRING COMMENT '美东日 yyyyMMdd',
    female_id STRING COMMENT '女用户 params.target_id',
    card_show BIGINT COMMENT '这一人天划卡曝光是否已计',
    card_click BIGINT COMMENT '这一人天划卡点击是否已计',
    list_show BIGINT COMMENT '这一人天是否已计列表曝光',
    list_click BIGINT COMMENT '这一人天是否已计列表点击',
    card_show_raw BIGINT COMMENT '门限前·用户级 card_show 计数',
    card_click_raw BIGINT COMMENT '门限前·用户级 card_click 计数',
    list_show_raw BIGINT COMMENT '门限前·用户级 list_show 计数',
    list_click_raw BIGINT COMMENT '门限前·用户级 list_click 计数',
    app_card_show_n BIGINT COMMENT '门限判据·app 当日 card_show 总数',
    app_card_click_n BIGINT COMMENT '门限判据·app 当日 card_click 总数',
    app_list_show_n BIGINT COMMENT '门限判据·app 当日 list_show 总数',
    app_list_click_n BIGINT COMMENT '门限判据·app 当日 list_click 总数',
    app_name STRING COMMENT '应用名；门限按 app 级判定，必须落库才能重算'
)
PARTITIONED BY (
    pt STRING COMMENT '美东小时 yyyyMMddHH，与 dws_female_profile_hf 同一分区'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='女端画像的人天键。一行是男方 ssid × 美东日 × 女用户，供 5 分钟任务按人去重') LIFECYCLE 36500;
