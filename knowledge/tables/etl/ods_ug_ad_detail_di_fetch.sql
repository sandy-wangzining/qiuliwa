-- ods_ug_ad_detail_di_fetch
-- 由 DataWorks GetNodeCode 拉取（项目 sitindw）

#!/bin/bash
#********************************************************************#
##author:王钊
##create time:2026-08-25 09:34:06
#********************************************************************#

# 抓取各层级广告数据
cd /home/work/git_projects/data_cron_job/ug_data/sync_data
sh ./run.sh ${bizdate} ${days}
