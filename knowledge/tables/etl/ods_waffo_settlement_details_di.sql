-- ods_waffo_settlement_details_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

#!/bin/bash
# Waffo 结算明细同步（SFTP settlement_details → sitindw.ods_waffo_settlement_details_di，pt=结算文件日期）
# 调度：每天跑一次（T-1 口径），只处理该日期 = bizdate 的结算批次，晚一天入库
# 重复跑先删再填（--force 忽略台账、重写该日分区），幂等
# 缺该日文件只告警并继续（--force），同时发飞书群通知；漏跑/补数用 --start-date/--end-date 另行指定
# 注意：调度账号必须用 work（/home/work 路径只有 work 账号能进）

# cd /home/work/wangzining/python/waffo_settlement_sync
# ./venv/bin/python waffo_settlement_sync.py --bizdate "${bizdate}"

# bizdate 为空（IDE 手动运行）时不传该参数，由工具默认取美东昨天
cd /home/work/wangzining/python/sftp2ods
if [ -n "${bizdate}" ]; then
  ./venv/bin/sftp2ods --job jobs/waffo_settlement.json --bizdate "${bizdate}" --force
else
  ./venv/bin/sftp2ods --job jobs/waffo_settlement.json --force
fi
