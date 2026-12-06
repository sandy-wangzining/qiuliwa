-- ads_pwa_call_order_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.ads_pwa_call_order_di(
    face_score_type STRING COMMENT '颜值类型：小美、非小美、ALL 全部',
    register_type STRING COMMENT '注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部',
    video_order_count BIGINT COMMENT '通话订单数：PAID、VIDEO_CALL、call_duration > 0 的订单数，不排除 ≥10000 秒的订单',
    paid_call_count BIGINT COMMENT '付费通话订单数：通话订单中 amount > 0 的单数',
    valid_call_users BIGINT COMMENT '5s+有效通话用户数：时长 ≥5 且 <10000 秒的去重女端人数（含边界 5）',
    call_users_ge60s BIGINT COMMENT '60s+视频通话用户数：时长 ≥60 且 <10000 秒的去重女端人数（含边界 60）',
    long_call_users BIGINT COMMENT '120s+长视频通话用户：时长 ≥120 且 <10000 秒的去重女端人数（含边界 120）',
    valid_call_count BIGINT COMMENT '通话超 5s 订单数量：时长 ≥5 且 <10000 秒的订单数（含边界 5）',
    call_count_ge60s BIGINT COMMENT '通话超 60s 订单数量：时长 ≥60 且 <10000 秒的订单数（含边界 60）',
    long_call_count BIGINT COMMENT '通话超 120s 订单数量：时长 ≥120 且 <10000 秒的订单数（含边界 120）',
    call_rate DECIMAL(19,6) COMMENT '通话率（分母=Live开播人数）：valid_call_users 除以 golive_users，分母为 0 时为 NULL',
    call_rate_of_active DECIMAL(19,6) COMMENT '通话率（分母=活跃人数）：valid_call_users 除以 active_users，分母为 0 时为 NULL',
    call_minutes_per_active_user DECIMAL(19,4) COMMENT '人均通话时长-活跃（分钟）：有效通话时长（duration < 10000 秒合计除以 60）除以活跃人数，分母为 0 时为 NULL',
    call_minutes_per_call_user DECIMAL(19,4) COMMENT '人均通话时长-通话用户（分钟）：有效通话时长除以 valid_call_users，分母为 0 时为 NULL',
    orders_per_active_user DECIMAL(19,6) COMMENT '人均通话订单数（单）：video_order_count 除以活跃人数，分母为 0 时为 NULL',
    valid_orders_per_active_user DECIMAL(19,6) COMMENT '人均5s+有效通话订单数（单）：valid_call_count 除以活跃人数，分母为 0 时为 NULL',
    ge60s_orders_per_active_user DECIMAL(19,6) COMMENT '人均60s+通话订单数（单）：call_count_ge60s 除以活跃人数，分母为 0 时为 NULL',
    long_orders_per_active_user DECIMAL(19,6) COMMENT '人均120s+长通话订单数（单）：long_call_count 除以活跃人数，分母为 0 时为 NULL',
    call_duration_p10_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P10，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p20_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P20，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p30_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P30，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p40_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P40，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p50_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P50，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p60_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P60，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p70_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P70，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p80_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P80，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p90_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P90，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p95_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P95，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_duration_p100_minutes DECIMAL(19,4) COMMENT '通话时长分位数·P100，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p10 DECIMAL(19,4) COMMENT '通话订单数分位数·P10，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p20 DECIMAL(19,4) COMMENT '通话订单数分位数·P20，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p30 DECIMAL(19,4) COMMENT '通话订单数分位数·P30，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p40 DECIMAL(19,4) COMMENT '通话订单数分位数·P40，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p50 DECIMAL(19,4) COMMENT '通话订单数分位数·P50，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p60 DECIMAL(19,4) COMMENT '通话订单数分位数·P60，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p70 DECIMAL(19,4) COMMENT '通话订单数分位数·P70，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p80 DECIMAL(19,4) COMMENT '通话订单数分位数·P80，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p90 DECIMAL(19,4) COMMENT '通话订单数分位数·P90，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p95 DECIMAL(19,4) COMMENT '通话订单数分位数·P95，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均',
    call_orders_p100 DECIMAL(19,4) COMMENT '通话订单数分位数·P100，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='PWA 女端通话与接单日报') LIFECYCLE 36500;
