-- ods_traffic_xmp_campaign_json_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

set -e
cd /home/work/wangzining/python/api2ods
./venv/bin/python -m api2ods --job jobs/xmp_facebook_campaign.json --bizdate "${bizdate}"
./venv/bin/python -m api2ods --job jobs/xmp_google_campaign.json --bizdate "${bizdate}"
./venv/bin/python -m api2ods --job jobs/xmp_tiktok_campaign.json --bizdate "${bizdate}"
