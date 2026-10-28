-- dwd_social_message_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_social_message_di(
    message_id BIGINT COMMENT '消息 ID，业务主键；Snowflake 64-bit，同会话内时间有序，全局唯一',
    chat_id STRING COMMENT '会话 ID：chat:{小id:大id}（十进制串按字典序拼接，非数值序），渠道无关',
    channel STRING COMMENT '渠道名称：tim（后续扩展 ig / snap）',
    source_platform STRING COMMENT '发送端平台（TIM OptPlatform）：iOS、Android、iPad、Web（PWA 网页端）、RESTAPI（服务端代发）；空值归 unknown',
    dedup_key STRING COMMENT '入站去重键（TIM 为 MsgKey），与 chat_id、channel 组合唯一',
    out_idem_key STRING COMMENT '出站幂等键，出站消息回声落库时回填；直发消息为空',
    from_user_id BIGINT COMMENT '发送方用户 ID',
    to_user_id BIGINT COMMENT '接收方用户 ID',
    dh_user_id BIGINT COMMENT '出站代发消息的人格账号 ID；直发消息为空',
    from_role STRING COMMENT '发送方角色名称（源 sender_role 物化值）：real_male 真人男、female_host 真人女、dh 数字人、unknown 未知',
    from_gender STRING COMMENT '发送方性别名称（维表发送日快照）：male（源码值 1）、female（2）、non_binary（3）、unknown（0 或缺失）',
    from_app_name STRING COMMENT '发送方所属产品名称（维表发送日快照）；无匹配为 unknown',
    to_gender STRING COMMENT '接收方性别名称（维表发送日快照）：male（源码值 1）、female（2）、non_binary（3）、unknown（0 或缺失）',
    to_app_name STRING COMMENT '接收方所属产品名称（维表发送日快照）；无匹配为 unknown',
    content_type STRING COMMENT '内容类型名称：text（源码值 1）、image（2）、voice（3）、video（4 预留）、custom（5）、gift（6）、other（99 或未识别）',
    msg_type STRING COMMENT 'TIM 原始元素类型（原样保真；缺失为 unknown）',
    sub_type STRING COMMENT 'TIM 自定义消息子类型（Desc 原样保真，仅 TIMCustomElem 有值）；空 Desc 的通话信令由源侧归一为 av_call',
    content STRING COMMENT '消息正文，按 msg_type 提取：文本为原文、图片为最优 URL（缩略图优先）、语音为 URL、自定义为 Data 原样 JSON、其余为空',
    transcript STRING COMMENT '富媒体转写文本（异步回填）：语音 ASR、图片视觉描述、视频通话摘要（由 user-service 生成）',
    transcript_status STRING COMMENT '转写状态名称：not_required 无需或未转（源码值 0）、success 成功（1）、failed_passthrough 失败放行（2）、pending 待回填（3）、running 转写中（4）、unknown 未知',
    source_tag STRING COMMENT '出站业务标签：greeting、normal_reply、green-auto-send、report-reply、male-dh-reply 等；直发消息为空',
    biz_ext STRING COMMENT '消息级业务扩展 JSON，常见键：isAiReply、isLastSegment、replyMode、replyKind、from 等',
    client_ip STRING COMMENT '发送方 IP（TIM ClientIP；服务端发送时为调用方服务器 IP）',
    send_time STRING COMMENT '真实发送时刻（TIM MsgTime），yyyy-MM-dd HH:mi:ss，美东时间',
    create_time STRING COMMENT '落库时刻，yyyy-MM-dd HH:mi:ss，美东时间'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，格式 yyyyMMdd；美东业务日，等于 send_time 的日期'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='DWD 社交域消息中心消息明细表，一条消息一行；收发双方性别与 App 由用户维表按发送日快照退化、发送方身份与平台取源侧物化值、枚举名称化、时间美东字符串，pt 为发送日（美东）') LIFECYCLE 36500;
