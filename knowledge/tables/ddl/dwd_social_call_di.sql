-- dwd_social_call_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_social_call_di(
    id BIGINT COMMENT '通话订单 ID，业务主键',
    male_user_id BIGINT COMMENT '男方用户 ID，发起或付费方，同时作为用户归属关联键',
    female_user_id BIGINT COMMENT '女方用户 ID，被叫或收益方',
    create_user_id BIGINT COMMENT '发起方用户 ID，来源 create_user_id；允许为空，不作为 App 归属键',
    app_name STRING COMMENT '男方用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；无匹配为 unknown',
    order_type STRING COMMENT '通话类型：VIDEO_CALL 真人视频通话；MOCK_VIDEO 模拟或数字人视频通话',
    `status` STRING COMMENT '订单状态：PAID 已接通并计费；INIT 已发起未接通；MISS_CALL 未接或漏接',
    reason_type STRING COMMENT '结束或未接原因：NORMAL、NORMAL_MALE_HANG_UP、TIM_CALLBACK_FINISH、MALE_CANCEL_WITHIN_5S、MALE_CANCEL_TIMEOUT_5S、FEMALE_BUSY、FEMALE_NO_RESPONSE、FEMALE_NO_RESPONSE_BACKEND、FEMALE_CALL_REJECT、INIT_FEMALE_CANCEL、INIT_MALE_CANCEL；INIT 未接通时为空',
    call_duration BIGINT COMMENT '总通话时长，单位秒；免费时长不额外叠加；源值为空时输出 0；异常值 -1 保留',
    free_call_duration BIGINT COMMENT '免费额度，单位秒；先抵扣后计费',
    amount DECIMAL(19,4) COMMENT '女方实际收入，单位美元；约等于 price 乘以计费分钟数；免费窗口内为 0',
    price DECIMAL(19,4) COMMENT '每分钟单价，单位美元；计费分钟按总通话时长扣除免费额度后计算',
    call_order_rank BIGINT COMMENT '下单时女方视频质量等级快照，取值 0-5；底表字段可空，业务取不到时通常写 0',
    created_at STRING COMMENT '通话发起时间，源值格式 yyyy-MM-dd HH:mi:ss',
    updated_at STRING COMMENT '通话记录更新时间，源值格式 yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='DWD 社交域用户通话订单明细表，一条通话订单一行') LIFECYCLE 36500;
