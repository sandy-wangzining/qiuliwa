-- ods_trade_aliyun_bill_di
-- 由 DataWorks GetNodeCode 拉取（项目 sitindw）

#!/bin/bash

# 阿里云按天账单明细同步（写入 MaxCompute ods_trade_aliyun_bill_di）
# 每天回滚最近 15 天（含 bizdate），覆盖式重写日分区；业务日期由调度参数 bizdate 传入
# 注意：调度账号必须用 work（/home/work 路径只有 work 账号能进）

cd /home/work/wangzining/dataworks/ods_trade_aliyun_bill_di
./venv/bin/python aliyun_bill_sync_daily.py --bizdate "${bizdate}"
