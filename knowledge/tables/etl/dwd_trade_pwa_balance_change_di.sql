-- dwd_trade_pwa_balance_change_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PG dora 库表 pwa_user_balance_change_history（MC 同步表 ods_prod_pg_dora_archat_pwa_user_balance_change_history_rt，
--    实时同步、无分区、追加型账本，id 全表唯一），一条源记录对应本表一条记录，不去重、不过滤；
-- 2. 金额单位为美元（非金币；金币流水见 dwd_currency_flow_di）：balance_change / left_balance 源为 string，落表转 decimal(19,4)；
--    balance_change 正数入账、负数出账；left_balance 为 user_balance 按 balance_type 子账户（video / ai_persona / referral_bonus）快照，非账户总额；
-- 3. from_user_id / to_user_id 为资金流向两端：入账 from=付款方（如男方）、to=归属人（女端收款）；出账 from=本人、to=对手方；
--    系统类 / 无对手方为 -1、0 或本人（SPIN_WIN / SPIN_COST / WAITING_REWARD 恒 from = to）；
-- 4. 时间保留源值，不做时区转换；pt = created_at 的日期，格式 yyyyMMdd；
-- 5. 对账注意：后端 UserBalance.store() 手动设余额恰为 61.59 时，balance_change 记 10.00、left_balance 仍为真实值；
-- 6. change_type 为 PWA_USER_BALANCE_CHANGE_TYPE_* 枚举，定义 28 种、生产在用 26 种（CHAT_ORDER / IG_CE 无数据），
--    含义与实测方向（+ 入账 / - 出账 / ± 双向）：
--   PWA_USER_BALANCE_CHANGE_TYPE_VIDEO_CALL              视频通话女方收益，+
--   PWA_USER_BALANCE_CHANGE_TYPE_VOICE_CALL              语音通话收益（默认 $0.3/分钟），+
--   PWA_USER_BALANCE_CHANGE_TYPE_MESSAGE_TEXT            文字消息收益，+
--   PWA_USER_BALANCE_CHANGE_TYPE_LIVE_STREAM             直播收益（旧），+
--   PWA_USER_BALANCE_CHANGE_TYPE_CHAT_ORDER              聊天订单收益（无数据）
--   PWA_USER_BALANCE_CHANGE_TYPE_DAILY_TASK              日常任务奖励，+
--   PWA_USER_BALANCE_CHANGE_TYPE_ONBOARDING_TASK         新用户引导任务奖励，+
--   PWA_USER_BALANCE_CHANGE_TYPE_TUTORIAL_TASK           新手教程任务奖励，+
--   PWA_USER_BALANCE_CHANGE_TYPE_SEND_GIFT               送礼消费，-
--   PWA_USER_BALANCE_CHANGE_TYPE_WAITING_REWARD          挂机等待 / INS 交换奖励，+
--   PWA_USER_BALANCE_CHANGE_TYPE_SPIN_COST               转盘下注消耗，-
--   PWA_USER_BALANCE_CHANGE_TYPE_SPIN_WIN                转盘中奖，+
--   PWA_USER_BALANCE_CHANGE_TYPE_RECEIVE_GIFT            收到礼物，+
--   PWA_USER_BALANCE_CHANGE_TYPE_SPIN_NOT_ENOUGH_REWARD  转盘余额不足补偿，+
--   PWA_USER_BALANCE_CHANGE_TYPE_USER_VIDEO_TEST_REWARD  视频测试奖励，+
--   PWA_USER_BALANCE_CHANGE_TYPE_USER_VIDEO_TEST_LOSS    扣减视频测试收益，-
--   PWA_USER_BALANCE_CHANGE_TYPE_INS_MESSAGE_TEXT        INS 消息交换收益，+
--   PWA_USER_BALANCE_CHANGE_TYPE_INS_FOLLOW_REWARD       关注 Instagram 奖励，+
--   PWA_USER_BALANCE_CHANGE_TYPE_MOCK_VIDEO              模拟视频通话收益，+
--   PWA_USER_BALANCE_CHANGE_TYPE_BFF_REWARD              BFF 裂变奖励，+
--   PWA_USER_BALANCE_CHANGE_TYPE_DATING_APP              dating app 消息收益，+
--   PWA_USER_BALANCE_CHANGE_TYPE_IG_HOSTING              IG 托管消息收益，+
--   PWA_USER_BALANCE_CHANGE_TYPE_IG_CE                   IG CE 交换收益（无数据）
--   PWA_USER_BALANCE_CHANGE_TYPE_PWA4                    Sitin 4.0 消息收益，±
--   PWA_USER_BALANCE_CHANGE_TYPE_LIVE_GIFT               Live 服务礼物收益，+
--   PWA_USER_BALANCE_CHANGE_TYPE_GUARANTEE               小美池保底补差，+
--   PWA_USER_BALANCE_CHANGE_TYPE_LIVE_DATE               Live 服务 Date 收益，+
--   PWA_USER_BALANCE_CHANGE_TYPE_STREAK_CHECKIN          连续签到奖励，+

create table if not exists dwd_trade_pwa_balance_change_di
(
    record_id             bigint         comment '源记录 ID，溯源 pwa_user_balance_change_history.id，全表唯一',
    from_user_id          bigint         comment '资金来源方：入账为付款方（如男方），出账为本人；系统类 / 无来源为 -1、0 或本人',
    to_user_id            bigint         comment '资金接收方：入账为余额归属人（女端收款），出账为对手方；无对手方为 -1、0 或本人',
    change_type           string         comment '余额变动类型（PWA_USER_BALANCE_CHANGE_TYPE_*），含义见脚本头注释',
    balance_change        decimal(19,4)  comment '本次变动额，美元；正数入账、负数出账；最多 4 位小数',
    left_balance          decimal(19,4)  comment '变动后余额，美元；为 user_balance 按 balance_type 子账户（video/ai_persona/referral_bonus）快照，非账户总额',
    call_order_id         bigint         comment '通话订单 ID（user_call_order.id），通话结算类流水写入',
    ins_exchange_order_id bigint         comment 'INS 兑换订单 ID（user_ins_exchange_order.id），INS 类流水写入',
    ext_id                string         comment '外部/业务扩展 ID，回指来源单据；主要为 PWA4 流水携带',
    created_at            string         comment '余额变动时间，yyyy-MM-dd HH:mi:ss，不做时区转换'
)
comment 'DWD 交易域女端（PWA）用户美元余额变动流水明细表，一条余额变动流水一行'
partitioned by (pt string comment '业务日期，格式 yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 静态分区；ODS 实时表无分区，按 created_at 过滤业务日。

insert overwrite table dwd_trade_pwa_balance_change_di partition (pt = '${bizdate}')
select
    id as record_id,
    from_user_id,
    to_user_id,
    change_type,
    cast(balance_change as decimal(19,4)) as balance_change,
    cast(left_balance as decimal(19,4)) as left_balance,
    call_order_id,
    ins_exchange_order_id,
    ext_id,
    date_format(created_at, 'yyyy-MM-dd HH:mi:ss') as created_at
from sitindw.ods_prod_pg_dora_archat_pwa_user_balance_change_history_rt
where date_format(created_at, 'yyyyMMdd') = '${bizdate}'
;
