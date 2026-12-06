-- ads_pwa_msg_income_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_pwa_msg_income_di(
    video_usd DECIMAL(20,2) COMMENT '视频收入（USD）',
    green_usd DECIMAL(20,4) COMMENT '绿灯收入（USD，已扣探针）',
    yellow_usd DECIMAL(20,4) COMMENT '黄灯收入（USD，已扣探针）',
    red_usd DECIMAL(20,4) COMMENT '红灯收入（USD，已扣探针）',
    voice_usd DECIMAL(20,4) COMMENT '语音探针收入（USD）',
    selfie_usd DECIMAL(20,4) COMMENT '图片探针收入（USD）',
    text_usd DECIMAL(20,2) COMMENT '文字收入合计 = 三色(扣探针) + 两类探针',
    total_usd DECIMAL(20,2) COMMENT '总收入 = 视频 + 文字合计',
    green_n BIGINT COMMENT '绿灯条数（已扣探针）',
    yellow_n BIGINT COMMENT '黄灯条数（已扣探针）',
    red_n BIGINT COMMENT '红灯条数（已扣探针）',
    voice_n BIGINT COMMENT '语音探针条数',
    selfie_n BIGINT COMMENT '图片探针条数',
    text_n BIGINT COMMENT '文字条数合计'
)
PARTITIONED BY (
    pt STRING COMMENT '美东自然日 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='PWA女端消息金日粒度数据') LIFECYCLE 36500;
