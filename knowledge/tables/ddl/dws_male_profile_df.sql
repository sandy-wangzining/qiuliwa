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
    update_time STRING COMMENT '本次计算时间，美东时间 yyyy-MM-dd HH:mi:ss',
    age BIGINT COMMENT '年龄',
    race STRING COMMENT '种族名称：white、black、hispanic、asian、non_black、brown、unknown',
    zip_code STRING COMMENT '邮政编码',
    longitude STRING COMMENT '经度；unknown 表示缺失',
    latitude STRING COMMENT '纬度；unknown 表示缺失',
    profession STRING COMMENT '职业',
    education STRING COMMENT '教育信息',
    platform STRING COMMENT '客户端平台：ios、android、pc、unknown',
    offline_hours BIGINT COMMENT '离线小时数，当前时间减 last_visit_time',
    is_paid INT COMMENT '是否付费：iOS 或 Android 内购任一为 1，否则为 0',
    consume_coin_7d BIGINT COMMENT '近 7 日消费金币',
    consume_coin_30d BIGINT COMMENT '近 30 日消费金币',
    consume_count_30d BIGINT COMMENT '近 30 日消费笔数',
    consume_avg_coin_30d DECIMAL(19,4) COMMENT '近 30 日单笔消费均值，金币',
    consume_std_coin_30d DECIMAL(19,4) COMMENT '近 30 日消费金额标准差，金币',
    consume_coin_cv_30d DOUBLE COMMENT '近 30 日消费金额变异系数，标准差除以均值',
    consume_day_count_30d BIGINT COMMENT '近 30 日有消费的天数',
    last_consume_time STRING COMMENT '最近一次消费时间；有消费取最新，无消费继承上一版',
    consume_recency_hours BIGINT COMMENT '距最近一次消费的小时数；无消费为空',
    is_repurchase_30d INT COMMENT '是否复购：近 30 日消费天数大于等于 2 为 1',
    msg_text_coin_rate_30d DOUBLE COMMENT '近 30 日文本消息消费金币占比',
    msg_audio_coin_rate_30d DOUBLE COMMENT '近 30 日语音消息消费金币占比',
    msg_video_coin_rate_30d DOUBLE COMMENT '近 30 日视频消息消费金币占比',
    gift_coin_rate_30d DOUBLE COMMENT '近 30 日礼物消费金币占比',
    super_like_coin_rate_30d DOUBLE COMMENT '近 30 日超级喜欢消费金币占比',
    ins_exchange_coin_rate_30d DOUBLE COMMENT '近 30 日 IG 交换消费金币占比',
    call_amount_30d DECIMAL(19,4) COMMENT '近 30 日付费通话金额，美元',
    video_call_init_count_30d BIGINT COMMENT '近 30 日发起视频通话数',
    swipe_count_30d BIGINT COMMENT '近 30 日划卡数',
    right_swipe_rate_30d DOUBLE COMMENT '近 30 日右滑率，右滑次数除以划卡数',
    match_count_30d BIGINT COMMENT '近 30 日匹配数，按 match_status 统计',
    msg_count_7d BIGINT COMMENT '近 7 日发消息数',
    msg_count_30d BIGINT COMMENT '近 30 日发消息数'
)
PARTITIONED BY (
    pt STRING COMMENT '快照日期 yyyyMMdd（美东）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='男端用户画像宽表：全部男用户（userinfo gender=1 且未删除），一行一个 user_id；含关联用户和划卡曝光') LIFECYCLE 36500;
