-- dwd_currency_flow_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 一条源记录对应一条 DWD 记录。
-- created_at 保留源时间，不做时区转换；pt 格式为 yyyyMMdd；op_type：1=增加，2=减少。
--
-- type 业务含义：
--   USER_COIN_CHANGE_TYPE_BUY_COIN                       购买金币，增加
--   USER_COIN_CHANGE_TYPE_SEND_GIFT                      发送礼物，消耗
--   USER_COIN_CHANGE_TYPE_CHECK_IN                       签到奖励，增加
--   USER_COIN_CHANGE_TYPE_REFUND                         退款扣回，减少
--   USER_COIN_CHANGE_TYPE_NEW_USER                       新用户注册赠送，增加
--   USER_COIN_CHANGE_TYPE_USER_SUB                       用户订阅赠送，增加
--   USER_COIN_CHANGE_TYPE_USER_MESSAGE_TEXT              发送文本消息，消耗
--   USER_COIN_CHANGE_TYPE_USER_MESSAGE_VIDEO             发送视频消息，消耗
--   USER_COIN_CHANGE_TYPE_USER_MESSAGE_AUDIO             发送音频消息，消耗
--   USER_COIN_CHANGE_TYPE_USER_NEW_REWARD_VIDEO          新用户首次视频奖励，增加
--   USER_COIN_CHANGE_TYPE_USER_NEW_REWARD_AUDIO          新用户首次音频奖励，增加
--   USER_COIN_CHANGE_TYPE_USER_NEW_REWARD_TEXT           新用户首次文本奖励，增加
--   USER_COIN_CHANGE_TYPE_USER_SUPER_LIKE                Super Like，消耗
--   USER_COIN_CHANGE_TYPE_STREAK_CHECKIN                 连续签到奖励，增加
--   USER_COIN_CHANGE_TYPE_USER_INS_EXCHANGE_ORDER_REFUND INS 交换订单退款，增加
--   USER_COIN_CHANGE_TYPE_USER_INS_EXCHANGE_COST         INS 交换订单，消耗
--
-- 生产库当前实际存在以上 16 种 type，未发现未映射类型。
-- 每日执行本文件，覆盖 ${bizdate} 分区。

create table if not exists dwd_currency_flow_di
(
    id           bigint comment '流水 ID',
    from_user_id bigint comment '支出用户 ID',
    to_user_id   bigint comment '收入用户 ID',
    `type`       string comment '货币变更类型',
    op_type      tinyint comment '操作类型：1=增加，2=减少',
    coin_value   bigint comment '金币变动数量',
    left_coin    bigint comment '金币余额',
    ext          string comment '扩展信息',
    created_at   string comment '创建时间（源值），格式 yyyy-MM-dd HH:mi:ss'
)
comment '货币流水表'
partitioned by
(
    pt string comment '源日期，格式 yyyyMMdd'
)
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500
;

insert overwrite table dwd_currency_flow_di partition(pt = '${bizdate}')
select
    id,
    from_user_id,
    to_user_id,
    `type`,
    case
        when `type` in (
            'USER_COIN_CHANGE_TYPE_BUY_COIN',
            'USER_COIN_CHANGE_TYPE_CHECK_IN',
            'USER_COIN_CHANGE_TYPE_NEW_USER',
            'USER_COIN_CHANGE_TYPE_USER_SUB',
            'USER_COIN_CHANGE_TYPE_USER_NEW_REWARD_VIDEO',
            'USER_COIN_CHANGE_TYPE_USER_NEW_REWARD_AUDIO',
            'USER_COIN_CHANGE_TYPE_USER_NEW_REWARD_TEXT',
            'USER_COIN_CHANGE_TYPE_STREAK_CHECKIN',
            'USER_COIN_CHANGE_TYPE_USER_INS_EXCHANGE_ORDER_REFUND'
        ) then cast(1 as tinyint)
        when `type` in (
            'USER_COIN_CHANGE_TYPE_SEND_GIFT',
            'USER_COIN_CHANGE_TYPE_REFUND',
            'USER_COIN_CHANGE_TYPE_USER_MESSAGE_TEXT',
            'USER_COIN_CHANGE_TYPE_USER_MESSAGE_VIDEO',
            'USER_COIN_CHANGE_TYPE_USER_MESSAGE_AUDIO',
            'USER_COIN_CHANGE_TYPE_USER_SUPER_LIKE',
            'USER_COIN_CHANGE_TYPE_USER_INS_EXCHANGE_COST'
        ) then cast(2 as tinyint)
        else cast(null as tinyint)
    end as op_type,
    coin_value,
    left_coin,
    ext,
    date_format(created_at, 'yyyy-MM-dd HH:mi:ss') as created_at
from sitindw.ods_prod_pg_dora_archat_user_coin_change_history_rt
where date_format(created_at, 'yyyyMMdd') = '${bizdate}'
;