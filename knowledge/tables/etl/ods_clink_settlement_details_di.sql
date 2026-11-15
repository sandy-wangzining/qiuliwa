-- ods_clink_settlement_details_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

#!/bin/bash
# Clink 结算同步（SFTP 结算文件 → sitindw.ods_clink_settlement_details_di，pt=结算文件日期）
# 调度时间：每天美西 0 点（北京 15:00），Clink 文件已在当天 10:00（北京）生成
# 每天跑一次：下载新结算文件并写入对应 pt（--force 忽略台账、先删再填，重复跑幂等）
# 缺文件（内部断档、或到 bizdate 的文件没生成）只告警并继续（--force），同时发飞书群通知
# ${bizdate} 由 DataWorks 传入（YYYYMMDD），作为本次处理的业务日
# 注意：调度账号必须用 work（/home/work 路径只有 work 账号能进）

# cd /home/work/wangzining/python/clink_settlement_sync
# ./venv/bin/python clink_settlement_sync.py --bizdate "${bizdate}"

# bizdate 为空（IDE 手动运行）时不传该参数，由工具默认取美东昨天
cd /home/work/wangzining/python/sftp2ods
if [ -n "${bizdate}" ]; then
  ./venv/bin/sftp2ods --job jobs/clink_settlement.json --bizdate "${bizdate}" --force
else
  ./venv/bin/sftp2ods --job jobs/clink_settlement.json --force
fi
