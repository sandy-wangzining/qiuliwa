-- ods_onerway_settlement_details_json_di
-- 由 DataWorks GetNodeCode 拉取（项目 sitindw）

#!/bin/bash
#   结算明细写入 ods_onerway_settlement_details_json_di）
# 交易回滚 30 天（要沿用旧口径就改成 --days 10）；结算回扫 21 天；脚本内部按美东日期解释
# 注意：调度账号必须用 work（/home/work 路径只有 work 账号能进）

cd /home/work/wangzining/python/api2ods
./venv/bin/python -m api2ods --job jobs/onerway_settlement_details.json --bizdate "${bizdate}" --days 21
