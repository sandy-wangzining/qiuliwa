-- ods_clink_settlement_details_di
-- 由 DataWorks GetNodeCode 拉取（项目 sitindw）

#!/bin/bash
# Clink 结算同步（SFTP 结算文件 → sitindw.ods_clink_settlement_details_di，pt=结算文件日期）
# 调度时间：每天美西 0 点（北京 15:00），Clink 文件已在当天 10:00（北京）生成
# 每天跑一次：下载新结算文件并写入对应 pt（重复跑先删再填、已上传自动跳过，不会拉重）
# 缺文件（内部断档、或到 bizdate 的文件没生成）直接报错，并自动发飞书群通知
# ${bizdate} 由 DataWorks 传入（YYYYMMDD），作为文件必须齐到哪天的硬上界
# 注意：调度账号必须用 work（/home/work 路径只有 work 账号能进）

cd /home/work/wangzining/python/clink_settlement_sync
./venv/bin/python clink_settlement_sync.py --bizdate "${bizdate}"
