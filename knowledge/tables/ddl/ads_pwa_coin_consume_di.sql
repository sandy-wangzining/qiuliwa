-- ads_pwa_coin_consume_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_pwa_coin_consume_di(
    face_score_type STRING COMMENT '颜值类型：小美、非小美、ALL 全部',
    register_type STRING COMMENT '注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部',
    pwa_text_coin BIGINT COMMENT 'PWA 文字消息金币：男性付款方流向 PWA 收款用户（cai_user_type=user）的 USER_MESSAGE_TEXT 消耗金币合计',
    pwa_video_coin BIGINT COMMENT 'PWA 视频通话金币：男性付款方流向 PWA 收款用户（cai_user_type=user）的 USER_MESSAGE_VIDEO 消耗金币合计',
    pwa_gift_coin BIGINT COMMENT 'PWA 送礼金币：男性付款方流向 PWA 收款用户（cai_user_type=user）的 SEND_GIFT 消耗金币合计',
    pwa_coin BIGINT COMMENT 'PWA 小计：同组文字消息、视频通话、送礼金币合计',
    dh_text_coin BIGINT COMMENT 'DH 文字消息金币：男性付款方流向 DH 收款人（cai_user_type=digital_human）的 USER_MESSAGE_TEXT 消耗金币合计',
    dh_video_coin BIGINT COMMENT 'DH 视频通话金币：男性付款方流向 DH 收款人（cai_user_type=digital_human）的 USER_MESSAGE_VIDEO 消耗金币合计',
    dh_gift_coin BIGINT COMMENT 'DH 送礼金币：男性付款方流向 DH 收款人（cai_user_type=digital_human）的 SEND_GIFT 消耗金币合计',
    dh_coin BIGINT COMMENT 'DH 小计：同组文字消息、视频通话、送礼金币合计',
    total_coin BIGINT COMMENT '消耗合计：同组 PWA 小计与 DH 小计之和',
    dh_coin_rate DECIMAL(19,4) COMMENT 'DH 占比：同组 DH 小计除以消耗合计，分母为 0 时为 NULL，保留 4 位比例',
    pwa_receiver_uv BIGINT COMMENT 'PWA 收款人数：同组 cai_user_type=user 的收款人去重数',
    top5_receiver_uv BIGINT COMMENT 'TOP5% 人数：同组 PWA 收款用户按收到金币降序取前 ceil(人数×5%) 的人数，各层级独立排名，不能相加还原总体 TOP',
    top5_coin BIGINT COMMENT 'TOP5% 金币：该排名集合的收到金币合计，各层级独立排名，不能相加还原总体 TOP',
    top5_coin_rate DECIMAL(19,4) COMMENT 'TOP5% 占比：该排名集合金币除以同组全部 PWA 金币，分母为 0 时为 NULL，保留 4 位比例',
    top10_receiver_uv BIGINT COMMENT 'TOP10% 人数：同组 PWA 收款用户按收到金币降序取前 ceil(人数×10%) 的人数，各层级独立排名，不能相加还原总体 TOP',
    top10_coin BIGINT COMMENT 'TOP10% 金币：该排名集合的收到金币合计，各层级独立排名，不能相加还原总体 TOP',
    top10_coin_rate DECIMAL(19,4) COMMENT 'TOP10% 占比：该排名集合金币除以同组全部 PWA 金币，分母为 0 时为 NULL，保留 4 位比例',
    top20_receiver_uv BIGINT COMMENT 'TOP20% 人数：同组 PWA 收款用户按收到金币降序取前 ceil(人数×20%) 的人数，各层级独立排名，不能相加还原总体 TOP',
    top20_coin BIGINT COMMENT 'TOP20% 金币：该排名集合的收到金币合计，各层级独立排名，不能相加还原总体 TOP',
    top20_coin_rate DECIMAL(19,4) COMMENT 'TOP20% 占比：该排名集合金币除以同组全部 PWA 金币，分母为 0 时为 NULL，保留 4 位比例'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='PWA-DH 金币消耗拆分日报') LIFECYCLE 36500;
