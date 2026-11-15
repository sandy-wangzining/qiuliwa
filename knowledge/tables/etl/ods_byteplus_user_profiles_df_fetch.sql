-- ods_byteplus_user_profiles_df_fetch
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

#!/bin/bash
#********************************************************************#
##author:王钊
##create time:2026-08-25 09:34:06
#********************************************************************#

cd /home/work/git_projects/data_cron_job/byteplus/offline_sync
sh ./start.sh --date ${bizdate} --env prod --type user_profiles
