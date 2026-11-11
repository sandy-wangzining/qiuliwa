-- dwd_social_online_session_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_social_online_session_di(
    record_id STRING COMMENT '源会话 ID（ULID），业务主键，唯一',
    user_id BIGINT COMMENT '素人用户 ID，对应 userinfo.user_id',
    platform STRING COMMENT '平台名称：IG（源 IG 与 INSTAGRAM 合并）、SNAPCHAT 及后续新增平台原样保留，空值归 unknown',
    online_duration DECIMAL(19,4) COMMENT '会话时长，单位秒，等于 disconnect_time 减 connect_time，由源 duration_ms 除以 1000',
    connect_time STRING COMMENT '会话开始时间（设备 WS 上线），yyyy-MM-dd HH:mi:ss，美东时间',
    disconnect_time STRING COMMENT '会话结束时间（WS 断开），yyyy-MM-dd HH:mi:ss，美东时间',
    create_time STRING COMMENT '会话记录落库时间（断开时写入），yyyy-MM-dd HH:mi:ss，美东时间'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，格式 yyyyMMdd；等于 connect_time 的美东日期'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='DWD 社交域素人设备在线会话明细表，一条已闭合会话一行；平台归一、时间为美东字符串，pt 为会话开始日（美东）') LIFECYCLE 36500;
