-- dwd_social_message_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：aichat-msgcenter 消息中心（PG 源 message_center.message）的贴源实时表
--    sitindw.ods_prod_pg_aichat_message_center_public_rt（无分区）；
--    message_id 全局唯一（PG 主键），不做去重、不做过滤。
-- 2. 时间语义：pt = 发送时刻（sent_at）的美东业务日；send_time / create_time 为美东时间字符串
--    （MC 会话时区 America/New_York，date_format 直出，与 dwd_trade_payment_di 时间处理一致）。
-- 3. 用户属性：from_gender / from_app_name / to_gender / to_app_name 取自用户维表 dim_user_info_df，
--    按发送日 pt = pt 逐日关联当天快照（消息发送当天的用户状态，结果可复现、不随用户后续变更漂移）；
--    未关联（快照缺失）或未命中（数字人无 App 归属）为 unknown。
--    收发双方统一走维表：源表只物化发送方属性（gender / source_app / source_platform），接收方没有；
--    20260901~20261013 的 124 万个（发送用户 × 发送日）组合实测，维表性别与源性别一致 99.78%，不
--    一致的全部是「维表更全」（源 user:info 缺失记 0、维表有值 1,463 条）或「当日快照缺行」
--    （1,246 条），「维表不知道而源知道」为 0 条，故维表口径不劣于源、且收发双方对称。
--    发送方身份与平台不做维表退化，直接取源侧物化值：from_role（源 sender_role，仅改名）、
--    source_platform（源 source_platform，空为 unknown）。source_platform 表达「这条消息从哪个端发出」
--    （20260901~20261013 实测：iOS 13.8%、Android 21.0%、iPad 0.06%、Web 0.10%、RESTAPI 64.6%
--    服务端代发、空 0.48%）；维表客户端平台是「用户在用哪个端」，代发与网页端消息在维表天然为空
--    （消息级 56.5% unknown），两者不是同一口径（消息级逐条对照：两边都给出客户端且一致 34.5%、
--    真实冲突 986 条），故本表只落源口径。
--    与 dwd_social_call_di / dwd_social_swipe_di 的差别：那两张表取 userinfo 当前态 + dim_pub_app_df
--    当天分区，本表取发送日快照；取值实测等价（性别 0 差异、用户级 App 差 1/39,427）。
-- 4. 枚举名称化：content_type、transcript_status 由源码数字转可读名称（源码值见字段注释）；from_gender /
--    to_gender 名称由用户维表直出。全表 100% 无值的预留字段（recalled / recalled_at / delivery_status /
--    delivered_at / reply_to_message_id / reason_type）不落表，后端启用写入后再补列。
-- 5. 状态可变、分区可重写：源表是 PG 当前态镜像，同一 message_id 的 transcript（异步回填）等字段会在
--    后续运行中变化，故每日重写回看窗口内的分区；分区滚出窗口后即冻结，不再捕捉晚到更新。
-- 6. 回看窗口：按发送日回看 bizdate-7 ~ bizdate 共 8 天，动态分区覆盖写出（每个写入分区为该发送日
--    全量）。窗口依据（20260901~20261013 实测 1.12 亿条）：同日落库 99.7%，晚到 1-7 天累计 36.4 万条
--    （0.32%），无晚到 7 天以上的记录；窗口同时覆盖转写异步回填的修正。超 7 天的异常晚到需重跑对应
--    发送日批次。

SET odps.sql.metering.value.max=100;

create table if not exists dwd_social_message_di
(
    message_id        bigint  comment '消息 ID，业务主键；Snowflake 64-bit，同会话内时间有序，全局唯一',
    chat_id           string  comment '会话 ID：chat:{小id:大id}（十进制串按字典序拼接，非数值序），渠道无关',
    channel           string  comment '渠道名称：tim（后续扩展 ig / snap）',
    source_platform   string  comment '发送端平台（TIM OptPlatform）：iOS、Android、iPad、Web（PWA 网页端）、RESTAPI（服务端代发）；空值归 unknown',
    dedup_key         string  comment '入站去重键（TIM 为 MsgKey），与 chat_id、channel 组合唯一',
    out_idem_key      string  comment '出站幂等键，出站消息回声落库时回填；直发消息为空',
    from_user_id      bigint  comment '发送方用户 ID',
    to_user_id        bigint  comment '接收方用户 ID',
    dh_user_id        bigint  comment '出站代发消息的人格账号 ID；直发消息为空',
    from_role         string  comment '发送方角色名称（源 sender_role 物化值）：real_male 真人男、female_host 真人女、dh 数字人、unknown 未知',
    from_gender       string  comment '发送方性别名称（维表发送日快照）：male（源码值 1）、female（2）、non_binary（3）、unknown（0 或缺失）',
    from_app_name     string  comment '发送方所属产品名称（维表发送日快照）；无匹配为 unknown',
    to_gender         string  comment '接收方性别名称（维表发送日快照）：male（源码值 1）、female（2）、non_binary（3）、unknown（0 或缺失）',
    to_app_name       string  comment '接收方所属产品名称（维表发送日快照）；无匹配为 unknown',
    content_type      string  comment '内容类型名称：text（源码值 1）、image（2）、voice（3）、video（4 预留）、custom（5）、gift（6）、other（99 或未识别）',
    msg_type          string  comment 'TIM 原始元素类型（原样保真；缺失为 unknown）',
    sub_type          string  comment 'TIM 自定义消息子类型（Desc 原样保真，仅 TIMCustomElem 有值）；空 Desc 的通话信令由源侧归一为 av_call',
    content           string  comment '消息正文，按 msg_type 提取：文本为原文、图片为最优 URL（缩略图优先）、语音为 URL、自定义为 Data 原样 JSON、其余为空',
    transcript        string  comment '富媒体转写文本（异步回填）：语音 ASR、图片视觉描述、视频通话摘要（由 user-service 生成）',
    transcript_status string  comment '转写状态名称：not_required 无需或未转（源码值 0）、success 成功（1）、failed_passthrough 失败放行（2）、pending 待回填（3）、running 转写中（4）、unknown 未知',
    source_tag        string  comment '出站业务标签：greeting、normal_reply、green-auto-send、report-reply、male-dh-reply 等；直发消息为空',
    biz_ext           string  comment '消息级业务扩展 JSON，常见键：isAiReply、isLastSegment、replyMode、replyKind、from 等',
    client_ip         string  comment '发送方 IP（TIM ClientIP；服务端发送时为调用方服务器 IP）',
    send_time         string  comment '真实发送时刻（TIM MsgTime），yyyy-MM-dd HH:mi:ss，美东时间',
    create_time       string  comment '落库时刻，yyyy-MM-dd HH:mi:ss，美东时间'
)
comment 'DWD 社交域消息中心消息明细表，一条消息一行；收发双方性别与 App 由用户维表按发送日快照退化、发送方身份与平台取源侧物化值、枚举名称化、时间美东字符串，pt 为发送日（美东）'
partitioned by (pt string comment '业务日期，格式 yyyyMMdd；美东业务日，等于 send_time 的日期')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，回看 bizdate-7 ~ bizdate 共 8 天，动态分区覆盖写出；收发双方性别与 App 按发送日快照映射
-- （左连接不丢消息，未命中为 unknown），发送方角色与平台取源物化值。调度依赖：dim_user_info_df 的
-- bizdate 当日快照须先于本任务产出。

with user_info as (
    -- 用户属性映射（历史时点口径）：取窗口内逐日快照（名称已翻译），按发送日 pt = pt 关联当天状态。
    select
        user_id,
        gender,
        app_name,
        pt
    from sitindw.dim_user_info_df
    where pt between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -7, 'dd'), 'yyyymmdd') and '${bizdate}'
)

insert overwrite table dwd_social_message_di partition (pt)
select
    t1.message_id,
    t1.chat_id,
    t1.channel,
    coalesce(nullif(trim(t1.source_platform), ''), 'unknown') as source_platform,
    t1.dedup_key,
    t1.out_idem_key,
    t1.from_user_id,
    t1.to_user_id,
    t1.dh_user_id,
    t1.sender_role as from_role,
    coalesce(t2.gender, 'unknown') as from_gender,
    coalesce(t2.app_name, 'unknown') as from_app_name,
    coalesce(t3.gender, 'unknown') as to_gender,
    coalesce(t3.app_name, 'unknown') as to_app_name,
    case
        when t1.content_type = 1 then 'text'
        when t1.content_type = 2 then 'image'
        when t1.content_type = 3 then 'voice'
        when t1.content_type = 4 then 'video'
        when t1.content_type = 5 then 'custom'
        when t1.content_type = 6 then 'gift'
        else 'other'
    end as content_type,
    t1.msg_type,
    t1.sub_type,
    t1.content,
    t1.transcript,
    case
        when t1.transcript_status = 0 then 'not_required'
        when t1.transcript_status = 1 then 'success'
        when t1.transcript_status = 2 then 'failed_passthrough'
        when t1.transcript_status = 3 then 'pending'
        when t1.transcript_status = 4 then 'running'
        else 'unknown'
    end as transcript_status,
    t1.source_tag,
    t1.biz_ext,
    t1.client_ip,
    date_format(t1.sent_at, 'yyyy-MM-dd HH:mi:ss') as send_time,
    date_format(t1.created_at, 'yyyy-MM-dd HH:mi:ss') as create_time,
    t1.pt
from
(
    select
        message_id,
        chat_id,
        channel,
        from_user_id,
        to_user_id,
        dh_user_id,
        sender_role,
        source_platform,
        content_type,
        msg_type,
        sub_type,
        content,
        transcript,
        transcript_status,
        biz_ext,
        source_tag,
        dedup_key,
        out_idem_key,
        client_ip,
        sent_at,
        created_at,
        date_format(sent_at, 'yyyyMMdd') as pt
    from sitindw.ods_prod_pg_aichat_message_center_public_rt
    -- 回看窗口（bizdate-7 ~ bizdate），按发送日过滤；pt 为 yyyyMMdd 字符串可直接比较。
    where date_format(sent_at, 'yyyyMMdd') between to_char(dateadd(to_date('${bizdate}', 'yyyymmdd'), -7, 'dd'), 'yyyymmdd') and '${bizdate}'
) t1
left join user_info t2 on t1.from_user_id = t2.user_id and t1.pt = t2.pt
left join user_info t3 on t1.to_user_id = t3.user_id and t1.pt = t3.pt
;
