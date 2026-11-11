-- dwd_trade_ai_cost_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：飞书多维表格「每日推理成本汇总表」（feishu2ods 全量抽取到 sitindw.ods_trade_ai_cost_json_df，
--    JSON 原样、按业务日分区、先删再填）；本脚本读该表当天分区：pt = '${bizdate}'。
-- 2. 一行 = 一天（成本日期，美国时间）；按 cost_date 动态分区写入，本次快照里出现的分区全部覆盖；
--    表格里修改历史行后重跑本脚本即可刷新，不需要单独的补数脚本。
-- 3. 金额取值：ODS JSON 键含 cost（如 $.llm_cost_before_discount），本表按数仓规范统一落成
--    {语义}_amount（llm_before_discount_amount）；值形如 "$6,079.07"，去掉 $ 与千分位逗号后
--    cast decimal(19,4)；空单元格（JSON null）落 NULL。
-- 4. cost_date 取 JSON cost_date 的前 10 位（yyyy-MM-dd，美国时间）；pt = cost_date 的 yyyyMMdd。
-- 5. 不做去重：记录与表格一一对应，同一天出现多行按原样保留。
-- 6. 只保留 cost_date 非空的行：源头表格遗留的整行空行（无日期）会被过滤，不进入 DWD。

create table if not exists dwd_trade_ai_cost_di (
    cost_date                       string         comment '成本日期（美国时间），yyyy-MM-dd',
    llm_before_discount_amount      decimal(19,4)  comment '每日 LLM 推理成本，折前（美元）',
    llm_after_discount_amount       decimal(19,4)  comment '每日 LLM 推理成本，折后（美元）',
    ai_asset_before_discount_amount decimal(19,4)  comment 'AI 素材推理成本，折前（美元）',
    ai_asset_after_discount_amount  decimal(19,4)  comment 'AI 素材推理成本，折后（美元）',
    coding_before_discount_amount   decimal(19,4)  comment '员工 coding 推理成本，折前（美元）',
    coding_after_discount_amount    decimal(19,4)  comment '员工 coding 推理成本，折后（美元）'
) comment '每日推理成本汇总（来源飞书多维表格；按成本日期分区，每次全量重刷）'
partitioned by (pt string comment '成本日期（美国时间），yyyyMMdd')
stored as aliorc
lifecycle 36500;

-- 按 cost_date 动态分区写入：本次快照里出现的分区全部覆盖（历史修正随新快照刷新）。
insert overwrite table dwd_trade_ai_cost_di partition (pt)
select
    substr(get_json_object(json, '$.cost_date'), 1, 10) as cost_date,
    -- get_json_object 取不到键与显式 null 都返回 NULL，这里都按空值处理
    cast(nullif(regexp_replace(trim(get_json_object(json, '$.llm_cost_before_discount')), '[$,]', ''), '') as decimal(19,4)) as llm_before_discount_amount,
    cast(nullif(regexp_replace(trim(get_json_object(json, '$.llm_cost_after_discount')), '[$,]', ''), '') as decimal(19,4)) as llm_after_discount_amount,
    cast(nullif(regexp_replace(trim(get_json_object(json, '$.ai_asset_cost_before_discount')), '[$,]', ''), '') as decimal(19,4)) as ai_asset_before_discount_amount,
    cast(nullif(regexp_replace(trim(get_json_object(json, '$.ai_asset_cost_after_discount')), '[$,]', ''), '') as decimal(19,4)) as ai_asset_after_discount_amount,
    cast(nullif(regexp_replace(trim(get_json_object(json, '$.coding_cost_before_discount')), '[$,]', ''), '') as decimal(19,4)) as coding_before_discount_amount,
    cast(nullif(regexp_replace(trim(get_json_object(json, '$.coding_cost_after_discount')), '[$,]', ''), '') as decimal(19,4)) as coding_after_discount_amount,
    to_char(to_date(substr(get_json_object(json, '$.cost_date'), 1, 10), 'yyyy-mm-dd'), 'yyyymmdd') as pt
from sitindw.ods_trade_ai_cost_json_df
where pt = '${bizdate}' and get_json_object(json, '$.cost_date') is not null;
