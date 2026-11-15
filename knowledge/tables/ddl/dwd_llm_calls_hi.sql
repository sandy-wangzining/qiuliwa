-- dwd_llm_calls_hi
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dwd_llm_calls_hi(
    call_ts TIMESTAMP COMMENT 'LLM 调用时间（源主键 1/4）—— pt 的取值来源',
    trace_id STRING COMMENT '链路 ID（源主键 2/4）—— 下游按它关联 llm_raw / agent_runs',
    attempt BIGINT COMMENT '第几次尝试（源主键 3/4；实测恒为 1）',
    phase STRING COMMENT '调用阶段（源主键 4/4）：main / pre_hook:<Hook 名> / post_hook:AIPoliceHook:<步>',
    ingested_at TIMESTAMP COMMENT '采集侧入库时间（写入 obs 库的时刻，晚于业务时间）',
    event_version BIGINT COMMENT '事件契约版本（实测恒为 1）',
    service STRING COMMENT '上报服务名（实测恒为 aichat-v2）',
    env STRING COMMENT '环境标识（实测恒为 dora-k8s）',
    chat_id STRING COMMENT '会话 id',
    user_id STRING COMMENT '用户 id',
    persona STRING COMMENT '人格 / 配置档（部分为 NULL）',
    provider STRING COMMENT '上游供应商（deepseek / aliyun-official2-deepseek-0813 / …）',
    `model` STRING COMMENT '模型名（deepseek-v4-flash / deepseek-v4-pro / …）',
    model_family STRING COMMENT '模型族（约 38% 为 NULL）',
    is_retry BOOLEAN COMMENT '是否重试（实测全为 FALSE）',
    retry_reason STRING COMMENT '重试原因（实测全为 NULL）',
    routing_reason STRING COMMENT '路由原因（取 llm_calls.routing_reason）；实测 2026-11-02 不再全为 NULL（79,939 行里 1,033 行有值，主要是 intent_exclusion:*），其余为 NULL',
    latency_ms BIGINT COMMENT '调用耗时（毫秒）',
    actual_latency_ms BIGINT COMMENT '实际耗时（实测全为 NULL）',
    ok BOOLEAN COMMENT '本次调用是否成功',
    cancelled BOOLEAN COMMENT '是否被取消',
    http_status BIGINT COMMENT 'HTTP 状态码（成功 200；失败样本 503 / 429 / 403 / 502 / 500 / 504）',
    error_class STRING COMMENT '错误类型：cancelled / upstream_5xx / timeout / unknown / rate_limit / upstream_4xx / network / parse',
    error_msg STRING COMMENT '错误信息',
    prompt_tokens BIGINT COMMENT '输入 token 数',
    output_tokens BIGINT COMMENT '输出 token 数',
    extra STRING COMMENT '附加字段 JSON（含 unknown_enum 记录未识别的 phase）',
    span_id STRING COMMENT '该次调用的 span id',
    parent_span_id STRING COMMENT '父 span id（归到所属 hook / 主链路）',
    intent STRING COMMENT '意图（取值同 agent_runs.intent）',
    cost_usd DECIMAL(38,18) COMMENT '本次调用成本（美元；实测全为 NULL，预留列）'
)
PARTITIONED BY (
    pt STRING COMMENT '美东小时 yyyyMMddHH（America/New_York）= TO_CHAR(call_ts, yyyyMMddHH, America/New_York)'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='llm_calls 按美东小时分区副本；pt = call_ts 的 America/New_York 小时(yyyyMMddHH)。由 llm_calls_rt 一次性初始化 + llm_calls changelog 每小时整小时重建，供按小时裁剪读取') LIFECYCLE 36500;
