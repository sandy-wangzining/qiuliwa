-- dwd_social_call_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_social_call_di(
    id BIGINT COMMENT '通话订单 ID，业务主键；唯一',
    male_user_id BIGINT COMMENT '男方用户 ID，发起或付费方，同时是用户归属关联键；键，非维度',
    female_user_id BIGINT COMMENT '女方用户 ID，被叫或收益方；键，非维度',
    create_user_id BIGINT COMMENT '发起方用户 ID（源值原样保留，不作 App 归属键）；键，非维度',
    app_name STRING COMMENT '男方用户所属产品名称；无匹配为 unknown',
    order_type STRING COMMENT '通话类型；VIDEO_CALL / MOCK_VIDEO / VOICE_CALL；非通话值 REFERRAL_BONUS/UNRECOGNIZED 会出现在部分分区（未剔除）；AI_PERSONA 代码有、实测 0 行。注意： 取通话口径用白名单，接通率只许用 VIDEO_CALL',
    `status` STRING COMMENT '注意： 结算状态（不是接通状态）；PAID / INIT / MISS_CALL / CALL_BACK；PAID = 订单已结算关闭，近 7 天 VIDEO_CALL 的 PAID 有 48.2% 是 0 秒空单',
    reason_type STRING COMMENT '结束或未接原因（一列多义：含非通话收益码）；INIT 未接通时为空。 权威 = proto CallOrderFinishReasonType',
    call_duration BIGINT COMMENT '总通话时长，单位秒；免费时长不额外叠加；源值为空输出 0；异常值 -1 保留',
    free_call_duration BIGINT COMMENT '免费额度，单位秒；注意： 不是普通「免费额度」：仅当男方是订阅会员时才触发分段计价 —— 这段秒数女方只按 subscriber_free_video_price(0.4/分钟) 计（源表文档「结算公式定论」②）',
    amount DECIMAL(19,4) COMMENT '女方收益，单位美元（注意： 不是男方支付金额，代码注释明写存在「男方扣减但女方未加钱 → amount = 0」）；注意： 三段计价（release/online finish()，实测 100% 收口）：① 女发起（create_user_id = female_user_id）0.2×biz；② 男会员+免费额度 0.4×fbiz + price×pbiz；③ 正常 price×biz → 精确取数直接用本字段，别用 price 复算；近 7 天 0 秒单为 0，全表有 187 行例外',
    price DECIMAL(19,4) COMMENT '每分钟单价，单位美元；注意： 结算时按配置/AB 实验重算的快照，非固定费率表；MOCK_VIDEO 的 price 是由客户端总额 ÷ biz 反推的导出值；且并非总是最后用于算 amount 的价（女发起/会员免费两档会绕过它）；计费分钟数 = floor(秒/60) + (秒%60>=30?1:0)',
    call_order_rank BIGINT COMMENT '下单时女方视频质量等级快照，取值 0-5；底表可空，业务取不到时通常写 0',
    created_at STRING COMMENT '通话发起时间；格式 yyyy-MM-dd HH:mi:ss',
    updated_at STRING COMMENT '通话记录更新时间；格式 yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='社交域用户通话订单明细：由通话订单贴源表清洗而来，把 app_name 从数字码退化成产品名称， 并统一了通话类型 / 状态 / 金额的口径。做通话时长、接通率、女方收入类分析应优先用这张表， 而不是直接用 ODS 贴源表。') LIFECYCLE 36500;
