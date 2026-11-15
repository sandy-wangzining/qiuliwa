-- ods_trade_ai_cost_json_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

# 飞书多维表格「每日推理成本汇总表」同步到 MaxCompute：ods_trade_ai_cost_json_df
# 每天全量拉一次，先删再填写入 pt=${bizdate} 分区，重复跑幂等
# 缺少业务日当天数据时会发飞书告警并以退出码 1 结束，不会写库
# 注意：--bizdate 的变量展开必须带引号（bizdate 由 DataWorks 调度参数传入）

cd /home/work/wangzining/python/feishu2ods
./venv/bin/python feishu2ods.py --job jobs/feishu_ai_cost.json --bizdate "${bizdate}"
