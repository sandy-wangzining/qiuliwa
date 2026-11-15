-- dwd_trade_pwa_message_revenue_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PG dora 库表 ai_persona_message_revenue（MC 同步表 ods_prod_pg_dora_archat_ai_persona_message_revenue_rt，
--    实时同步、无分区，主键 id 全表唯一），一条源记录对应本表一条记录，不去重、不过滤；
-- 2. 业务：PWA 女端 AI Persona（AI 托管消息，即「消息金」）收益明细：female_user_id 为收益方（女方）、male_user_id 为对话男方；
--    source 为消息来源（源侧 MessageSource 枚举），四类含义与金额规则（源侧写入逻辑）：
--   tim  dating app 文字消息：msg_index 按会话 1..20 循环，命中 1、3、9 记 240，否则记 52
--   ce   IG CE 交换：按 ce_request_id 归属分档（等于男方 / 等于女方两档）
--   ig   IG 托管消息：取同会话最近一条 ce 收益的 1/10
--   pwa4 Sitin 4.0 消息收益：可正可负（负数为会话结算冲正/扣回）
--   以上为源侧主要写入规则；实测金额值域更丰富（含版本调档与倍数行），落表以源表原值为准；
-- 3. 金额：源字段 revenue 单位为 1/10000 美元（美分×100），落表改名 amount 并转美元 decimal(19,4)，正负保留；
--    换算：整数除以 10000 的小数位最多 4 位，decimal(19,4) 全值域无损；中间容器用 decimal(38,10) 给足精度，除法结果会升位、须显式 cast 回 decimal(19,4)（否则报 ODPS-0130071）；
-- 4. 时间保留源值，不做时区转换；pt = created_at 的美东业务日（MC 会话时区 America/New_York，夏令时自适应）；
-- 5. 与 dwd_trade_pwa_balance_change_di（女方余额变动流水）对账：source 与 change_type 映射（2026-10 实测）为 tim→DATING_APP、
--    ig→IG_HOSTING、pwa4→PWA4（三类按日逐笔精确一致）、ce→INS_FOLLOW_REWARD（与关注 Instagram 奖励共用该类型，存在未落流水尾差，
--    精确对账须按双方用户 ID、金额、时间逐笔匹配）；匹配行 amount（美元）等于 balance_change。

create table if not exists dwd_trade_pwa_message_revenue_di
(
    record_id       bigint         comment '源记录 ID，溯源 ai_persona_message_revenue.id，全表唯一',
    female_user_id  bigint         comment '收益方用户 ID（女方，PWA 端）',
    male_user_id    bigint         comment '对话男方用户 ID',
    session_key     string         comment '会话键，女方与男方用户 ID 小号在前、下划线拼接',
    msg_index       bigint         comment '会话内消息循环序号 1..20（仅 tim 来源）；其他来源恒 0',
    source          string         comment '消息来源：tim dating app、ce IG CE、ig IG 托管、pwa4 Sitin4.0',
    msg             string         comment '消息内容（男方侧）；ce、pwa4 来源为空',
    ai_msg          string         comment 'AI 消息内容；ce、pwa4 来源为空',
    amount          decimal(19,4)  comment '消息收益金额，美元；源单位为 1/10000 美元；负数表示冲正/扣回',
    ce_request_id   bigint         comment 'CE 请求发起方用户 ID，等于 male_user_id 或 female_user_id（仅 ce 来源）',
    created_at      string         comment '记录创建时间，yyyy-MM-dd HH:mi:ss，不做时区转换',
    updated_at      string         comment '记录更新时间，yyyy-MM-dd HH:mi:ss，不做时区转换'
)
comment 'DWD 交易域女端（PWA）AI Persona 消息收益明细表，一条消息收益记录一行'
partitioned by (pt string comment '业务日期，格式 yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 静态分区；ODS 实时表无分区，按 created_at 过滤业务日。

insert overwrite table dwd_trade_pwa_message_revenue_di partition (pt = '${bizdate}')
select
    id as record_id,
    female_id as female_user_id,
    male_id as male_user_id,
    session_key,
    msg_index,
    source,
    msg,
    ai_msg,
    cast(cast(revenue as decimal(38,10)) / 10000 as decimal(19,4)) as amount,
    ce_request_id,
    date_format(created_at, 'yyyy-MM-dd HH:mi:ss') as created_at,
    date_format(updated_at, 'yyyy-MM-dd HH:mi:ss') as updated_at
from sitindw.ods_prod_pg_dora_archat_ai_persona_message_revenue_rt
where date_format(created_at, 'yyyyMMdd') = '${bizdate}'
;
