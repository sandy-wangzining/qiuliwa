-- ods_onerway_settlement_details_json_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

#!/bin/bash
# Onerway 结算明细同步（API → sitindw.ods_onerway_settlement_details_json_di）
# 交易回扫 90 天，结算回扫 90 天；bizdate 为空（IDE 手动运行）时同样 90 天；脚本内部按美东日期解释
# 接口当天返回 0 条时写空分区并继续（--allow-empty），不报错
# 注意：调度账号必须用 work（/home/work 路径只有 work 账号能进）

# bizdate 为空（IDE 手动运行）时不传该参数，由 api2ods 默认取美东昨天
cd /home/work/wangzining/python/api2ods
if [ -n "${bizdate}" ]; then
  ./venv/bin/python -m api2ods --job jobs/onerway_settlement_details.json --bizdate "${bizdate}" --days 90 --allow-empty
else
  ./venv/bin/python -m api2ods --job jobs/onerway_settlement_details.json --days 90 --allow-empty
fi
