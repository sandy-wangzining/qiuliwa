-- ods_byteplus_user_profiles_df_fetch
-- 由 DataWorks GetNodeCode 拉取（项目 sitindw）

#!/bin/bash
#********************************************************************#
##author:王钊
##create time:2026-08-25 09:34:06
#********************************************************************#

cd /home/work/git_projects/data_cron_job/byteplus/offline_sync
sh ./start.sh --date ${bizdate} --env prod --type user_profiles
