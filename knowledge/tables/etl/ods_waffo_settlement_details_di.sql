-- ods_waffo_settlement_details_di
-- 由 DataWorks GetNodeCode 拉取（项目 sitindw）

#!/bin/bash
# Waffo 结算明细同步（SFTP settlement_details → sitindw.ods_waffo_settlement_details_di，pt=结算文件日期）
# 调度：每天跑一次（T-1 口径），只处理该日期 = bizdate 的结算批次，晚一天入库
# 重复跑先删再填、已上传自动跳过，不会拉重
# 缺该日文件直接报错，并自动发飞书群通知；漏跑/补数用 --start-date/--end-date 另行指定
# 注意：调度账号必须用 work（/home/work 路径只有 work 账号能进）

cd /home/work/wangzining/python/waffo_settlement_sync
./venv/bin/python waffo_settlement_sync.py --bizdate "${bizdate}"
