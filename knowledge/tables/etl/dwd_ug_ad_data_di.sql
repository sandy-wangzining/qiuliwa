-- dwd_ug_ad_data_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-01 10:11:49
--********************************************************************--

with ug_detail as (
    SELECT
        CASE channel
            WHEN 'fb' THEN 'Facebook'
            WHEN 'gg' THEN 'Google'
            WHEN 'tt' THEN 'TikTok'
            ELSE channel
        END AS channel  -- 投放渠道：Facebook / Google / TikTok
        ,level  -- 层级。Facebook：account / campaign / adset / ad；TikTok、Google：account / campaign / adgroup / ad
        ,GET_JSON_OBJECT(payload, '$.id') AS level_id  -- 本层对象官方 ID，取 $.id
        ,GET_JSON_OBJECT(payload, '$.name') AS level_name  -- 本层对象官方名称，取 $.name
        ,IF(level = 'account', GET_JSON_OBJECT(payload, '$.currency'), NULL) AS currency  -- 消耗币种，一般为 USD；仅账户层有值。spend 是这个币种，未做汇率换算
        ,CASE
            WHEN channel = 'fb' AND level = 'account' THEN GET_JSON_OBJECT(payload, '$.account_status')
            WHEN channel = 'fb' AND level IN ('campaign', 'adset', 'ad') THEN GET_JSON_OBJECT(payload, '$.status')
            WHEN channel = 'tt' AND level = 'account' THEN GET_JSON_OBJECT(payload, '$.account_status')
            WHEN channel = 'tt' AND level IN ('campaign', 'adgroup', 'ad') THEN GET_JSON_OBJECT(payload, '$.operation_status')
            WHEN channel = 'gg' AND level = 'account' THEN GET_JSON_OBJECT(payload, '$.account_status')
            WHEN channel = 'gg' AND level IN ('campaign', 'adgroup', 'ad') THEN GET_JSON_OBJECT(payload, '$.status')
            ELSE NULL
        END AS status  -- 本层对象状态原值，按渠道取字段。Facebook 账户为 account_status 整数；计划/广告组/广告为 status。TikTok 账户为 account_status；计划/广告组/广告为 operation_status。Google 账户为 account_status；计划/广告组/广告为 status。含义见 status_name
        ,CASE channel
            WHEN 'fb' THEN
                CASE level
                    WHEN 'account' THEN
                        CASE GET_JSON_OBJECT(payload, '$.account_status')
                            WHEN '1' THEN 'ACTIVE（活跃）'
                            WHEN '2' THEN 'DISABLED（已停用）'
                            WHEN '3' THEN 'UNSETTLED（未结清）'
                            WHEN '7' THEN 'PENDING_RISK_REVIEW（风控审核中）'
                            WHEN '8' THEN 'PENDING_SETTLEMENT（待结算）'
                            WHEN '9' THEN 'IN_GRACE_PERIOD（宽限期）'
                            WHEN '100' THEN 'PENDING_CLOSURE（待关闭）'
                            WHEN '101' THEN 'CLOSED（已关闭）'
                            WHEN '201' THEN 'ANY_ACTIVE（任意活跃，筛选用）'
                            WHEN '202' THEN 'ANY_CLOSED（任意关闭，筛选用）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.account_status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.account_status'), '）'))
                        END
                    WHEN 'campaign' THEN
                        CASE GET_JSON_OBJECT(payload, '$.status')
                            WHEN 'ACTIVE' THEN 'ACTIVE（活跃）'
                            WHEN 'PAUSED' THEN 'PAUSED（已暂停）'
                            WHEN 'DELETED' THEN 'DELETED（已删除）'
                            WHEN 'ARCHIVED' THEN 'ARCHIVED（已归档）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.status'), '）'))
                        END
                    WHEN 'adset' THEN
                        CASE GET_JSON_OBJECT(payload, '$.status')
                            WHEN 'ACTIVE' THEN 'ACTIVE（活跃）'
                            WHEN 'PAUSED' THEN 'PAUSED（已暂停）'
                            WHEN 'DELETED' THEN 'DELETED（已删除）'
                            WHEN 'ARCHIVED' THEN 'ARCHIVED（已归档）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.status'), '）'))
                        END
                    WHEN 'ad' THEN
                        CASE GET_JSON_OBJECT(payload, '$.status')
                            WHEN 'ACTIVE' THEN 'ACTIVE（活跃）'
                            WHEN 'PAUSED' THEN 'PAUSED（已暂停）'
                            WHEN 'DELETED' THEN 'DELETED（已删除）'
                            WHEN 'ARCHIVED' THEN 'ARCHIVED（已归档）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.status'), '）'))
                        END
                    ELSE NULL
                END
            WHEN 'tt' THEN
                CASE level
                    WHEN 'account' THEN
                        CASE GET_JSON_OBJECT(payload, '$.account_status')
                            WHEN 'STATUS_ENABLE' THEN 'STATUS_ENABLE（已开通）'
                            WHEN 'STATUS_DISABLE' THEN 'STATUS_DISABLE（已停用）'
                            WHEN 'STATUS_PENDING_CONFIRM' THEN 'STATUS_PENDING_CONFIRM（申请待审核）'
                            WHEN 'STATUS_PENDING_VERIFIED' THEN 'STATUS_PENDING_VERIFIED（待验证）'
                            WHEN 'STATUS_CONFIRM_FAIL' THEN 'STATUS_CONFIRM_FAIL（审核不通过）'
                            WHEN 'STATUS_LIMIT' THEN 'STATUS_LIMIT（惩罚限制）'
                            WHEN 'STATUS_WAIT_FOR_BPM_AUDIT' THEN 'STATUS_WAIT_FOR_BPM_AUDIT（待 BPM 审核）'
                            WHEN 'STATUS_WAIT_FOR_PUBLIC_AUTH' THEN 'STATUS_WAIT_FOR_PUBLIC_AUTH（待对公验证）'
                            WHEN 'STATUS_SELF_SERVICE_UNAUDITED' THEN 'STATUS_SELF_SERVICE_UNAUDITED（自助待审）'
                            WHEN 'STATUS_CONTRACT_PENDING' THEN 'STATUS_CONTRACT_PENDING（合同待处理）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.account_status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.account_status'), '）'))
                        END
                    WHEN 'campaign' THEN
                        CASE GET_JSON_OBJECT(payload, '$.operation_status')
                            WHEN 'ENABLE' THEN 'ENABLE（启用）'
                            WHEN 'DISABLE' THEN 'DISABLE（停用）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.operation_status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.operation_status'), '）'))
                        END
                    WHEN 'adgroup' THEN
                        CASE GET_JSON_OBJECT(payload, '$.operation_status')
                            WHEN 'ENABLE' THEN 'ENABLE（启用）'
                            WHEN 'DISABLE' THEN 'DISABLE（停用）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.operation_status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.operation_status'), '）'))
                        END
                    WHEN 'ad' THEN
                        CASE GET_JSON_OBJECT(payload, '$.operation_status')
                            WHEN 'ENABLE' THEN 'ENABLE（启用）'
                            WHEN 'DISABLE' THEN 'DISABLE（停用）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.operation_status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.operation_status'), '）'))
                        END
                    ELSE NULL
                END
            WHEN 'gg' THEN
                CASE level
                    WHEN 'account' THEN
                        CASE GET_JSON_OBJECT(payload, '$.account_status')
                            WHEN 'ENABLED' THEN 'ENABLED（已启用）'
                            WHEN 'CANCELED' THEN 'CANCELED（已取消）'
                            WHEN 'SUSPENDED' THEN 'SUSPENDED（已暂停）'
                            WHEN 'CLOSED' THEN 'CLOSED（已关闭）'
                            WHEN 'UNKNOWN' THEN 'UNKNOWN（未知）'
                            WHEN 'UNSPECIFIED' THEN 'UNSPECIFIED（未指定）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.account_status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.account_status'), '）'))
                        END
                    WHEN 'campaign' THEN
                        CASE GET_JSON_OBJECT(payload, '$.status')
                            WHEN 'ENABLED' THEN 'ENABLED（启用）'
                            WHEN 'PAUSED' THEN 'PAUSED（已暂停）'
                            WHEN 'REMOVED' THEN 'REMOVED（已删除）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.status'), '）'))
                        END
                    WHEN 'adgroup' THEN
                        CASE GET_JSON_OBJECT(payload, '$.status')
                            WHEN 'ENABLED' THEN 'ENABLED（启用）'
                            WHEN 'PAUSED' THEN 'PAUSED（已暂停）'
                            WHEN 'REMOVED' THEN 'REMOVED（已删除）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.status'), '）'))
                        END
                    WHEN 'ad' THEN
                        CASE GET_JSON_OBJECT(payload, '$.status')
                            WHEN 'ENABLED' THEN 'ENABLED（启用）'
                            WHEN 'PAUSED' THEN 'PAUSED（已暂停）'
                            WHEN 'REMOVED' THEN 'REMOVED（已删除）'
                            ELSE IF(GET_JSON_OBJECT(payload, '$.status') IS NULL, NULL, CONCAT('UNKNOWN（', GET_JSON_OBJECT(payload, '$.status'), '）'))
                        END
                    ELSE NULL
                END
            ELSE NULL
        END AS status_name  -- 本层对象状态含义，按渠道、层级各自枚举映射
        ,nvl(CAST(GET_JSON_OBJECT(payload, '$.insights.spend') AS DOUBLE), 0) AS spend  -- 买量花费，账户币种（一般为 USD，未做汇率换算）；对账和 ROI 用这个。Google 已从 cost_micros/1e6 换算。不要用 budget 当花费
        ,nvl(CAST(GET_JSON_OBJECT(payload, '$.insights.impressions') AS BIGINT), 0) AS impressions  -- 展示次数（曝光）
        ,nvl(CAST(GET_JSON_OBJECT(payload, '$.insights.clicks') AS BIGINT), 0) AS clicks  -- 点击次数
        ,CAST(GET_JSON_OBJECT(payload, '$.insights.ctr') AS DOUBLE) AS ctr  -- 点击率（%）
        ,CAST(GET_JSON_OBJECT(payload, '$.insights.cpc') AS DOUBLE) AS cpc  -- 单次点击成本
        ,CAST(GET_JSON_OBJECT(payload, '$.insights.cpm') AS DOUBLE) AS cpm  -- 千次展示成本
        ,nvl(CAST(GET_JSON_OBJECT(payload, '$.installs') AS BIGINT), 0) AS installs  -- 安装数，脚本按渠道挑一个：Facebook 优先 mobile_app_install 否则 omni；TikTok 优先 app_install 否则 skan；Google 为 DOWNLOAD 类别转化。insights 为 null 时为 0。不要和 conversions 相加
        ,nvl(CASE channel
            WHEN 'tt' THEN CAST(GET_JSON_OBJECT(payload, '$.insights.conversion') AS DOUBLE)
            WHEN 'gg' THEN CAST(GET_JSON_OBJECT(payload, '$.insights.conversions') AS DOUBLE)
            ELSE NULL
        END, 0) AS conversions  -- 平台主转化次数，不一定是安装。TikTok：insights.conversion；Google：insights.conversions（可能带小数）；Facebook 无对应字段为空。不要和 installs 相加
        ,nvl(CASE channel
            WHEN 'fb' THEN CAST(REGEXP_EXTRACT(
                NVL(GET_JSON_OBJECT(payload, '$.insights.actions'), '')
                ,'"action_type": *"app_custom_event.fb_mobile_purchase", *"value": *"([^"]*)"'
                ,1
            ) AS BIGINT)
            WHEN 'tt' THEN CAST(GET_JSON_OBJECT(payload, '$.insights.purchase') AS BIGINT)
            ELSE NULL
        END, 0) AS purchase_cnt  -- 付费次数，不是金额。Facebook：App 付费 fb_mobile_purchase；TikTok：insights.purchase；Google 无单独付费次数为空
        ,nvl(CASE channel
            WHEN 'fb' THEN CAST(REGEXP_EXTRACT(
                NVL(GET_JSON_OBJECT(payload, '$.insights.action_values'), '')
                ,'"action_type": *"app_custom_event.fb_mobile_purchase", *"value": *"([^"]*)"'
                ,1
            ) AS DOUBLE)
            WHEN 'tt' THEN CAST(GET_JSON_OBJECT(payload, '$.insights.total_purchase_value') AS DOUBLE)
            ELSE NULL
        END, 0) AS purchase_value  -- 付费金额，不是买量花费。Facebook：App 付费金额；TikTok：total_purchase_value；Google 无单独付费金额为空。ROAS 用付费金额/spend
        ,payload  -- 原始 JSON。渠道私有字段暂不拆列，需要时从这里取
        ,GET_JSON_OBJECT(payload, '$.stat_time') pt
    FROM sitindw.ods_ug_ad_detail_di
    WHERE pt = '${bizdate}'
    AND channel IN ('fb', 'tt', 'gg')
    AND (
            (channel = 'fb' AND level IN ('account', 'campaign', 'adset', 'ad'))
            OR (channel IN ('tt', 'gg') AND level IN ('account', 'campaign', 'adgroup', 'ad'))
        )
    -- AND CAST(GET_JSON_OBJECT(payload, '$.insights.spend') AS DOUBLE) > 0
)

-- 消耗看 spend（账户币种，一般为 USD）。安装看 installs。
-- 仅保留 insights.spend > 0 的记录（有买量消耗）。
INSERT OVERWRITE TABLE dwd_ug_ad_data_di PARTITION (pt)
SELECT
    channel  -- 投放渠道：Facebook / Google / TikTok
    ,level  -- 层级。Facebook：account / campaign / adset / ad；TikTok、Google：account / campaign / adgroup / ad
    ,level_id  -- 本层对象官方 ID，取 $.id
    ,level_name  -- 本层对象官方名称，取 $.name
    ,currency  -- 消耗币种，一般为 USD；仅账户层有值。spend 是这个币种，未做汇率换算
    ,status  -- 本层对象状态原值，按渠道取字段。Facebook 账户为 account_status 整数；计划/广告组/广告为 status。TikTok 账户为 account_status；计划/广告组/广告为 operation_status。Google 账户为 account_status；计划/广告组/广告为 status。含义见 status_name
    ,status_name  -- 本层对象状态含义，按渠道、层级各自枚举映射
    ,spend  -- 买量花费，账户币种（一般为 USD，未做汇率换算）；对账和 ROI 用这个。Google 已从 cost_micros/1e6 换算。不要用 budget 当花费
    ,impressions  -- 展示次数（曝光）
    ,clicks  -- 点击次数
    ,ctr  -- 点击率（%）
    ,cpc  -- 单次点击成本
    ,cpm  -- 千次展示成本
    ,installs  -- 安装数，脚本按渠道挑一个：Facebook 优先 mobile_app_install 否则 omni；TikTok 优先 app_install 否则 skan；Google 为 DOWNLOAD 类别转化。insights 为 null 时为 0。不要和 conversions 相加
    ,conversions  -- 平台主转化次数，不一定是安装。TikTok：insights.conversion；Google：insights.conversions（可能带小数）；Facebook 无对应字段为空。不要和 installs 相加
    ,purchase_cnt  -- 付费次数，不是金额。Facebook：App 付费 fb_mobile_purchase；TikTok：insights.purchase；Google 无单独付费次数为空
    ,purchase_value  -- 付费金额，不是买量花费。Facebook：App 付费金额；TikTok：total_purchase_value；Google 无单独付费金额为空。ROAS 用付费金额/spend
    ,payload  -- 原始 JSON。渠道私有字段暂不拆列，需要时从这里取
    ,pt
FROM
    (
        SELECT
            channel  -- 投放渠道：Facebook / Google / TikTok
            ,level  -- 层级。Facebook：account / campaign / adset / ad；TikTok、Google：account / campaign / adgroup / ad
            ,level_id  -- 本层对象官方 ID，取 $.id
            ,level_name  -- 本层对象官方名称，取 $.name
            ,currency  -- 消耗币种，一般为 USD；仅账户层有值。spend 是这个币种，未做汇率换算
            ,status  -- 本层对象状态原值，按渠道取字段。Facebook 账户为 account_status 整数；计划/广告组/广告为 status。TikTok 账户为 account_status；计划/广告组/广告为 operation_status。Google 账户为 account_status；计划/广告组/广告为 status。含义见 status_name
            ,status_name  -- 本层对象状态含义，按渠道、层级各自枚举映射
            ,spend  -- 买量花费，账户币种（一般为 USD，未做汇率换算）；对账和 ROI 用这个。Google 已从 cost_micros/1e6 换算。不要用 budget 当花费
            ,impressions  -- 展示次数（曝光）
            ,clicks  -- 点击次数
            ,ctr  -- 点击率（%）
            ,cpc  -- 单次点击成本
            ,cpm  -- 千次展示成本
            ,installs  -- 安装数，脚本按渠道挑一个：Facebook 优先 mobile_app_install 否则 omni；TikTok 优先 app_install 否则 skan；Google 为 DOWNLOAD 类别转化。insights 为 null 时为 0。不要和 conversions 相加
            ,conversions  -- 平台主转化次数，不一定是安装。TikTok：insights.conversion；Google：insights.conversions（可能带小数）；Facebook 无对应字段为空。不要和 installs 相加
            ,purchase_cnt  -- 付费次数，不是金额。Facebook：App 付费 fb_mobile_purchase；TikTok：insights.purchase；Google 无单独付费次数为空
            ,purchase_value  -- 付费金额，不是买量花费。Facebook：App 付费金额；TikTok：total_purchase_value；Google 无单独付费金额为空。ROAS 用付费金额/spend
            ,payload  -- 原始 JSON。渠道私有字段暂不拆列，需要时从这里取
            ,pt
            ,row_number() over (
                partition by
                    pt
                    ,channel  -- 投放渠道：Facebook / Google / TikTok
                    ,level  -- 层级。Facebook：account / campaign / adset / ad；TikTok、Google：account / campaign / adgroup / ad
                    ,level_id  -- 本层对象官方 ID，取 $.id
                order by
                    spend desc
            ) as rk
        FROM ug_detail
    ) rk_detail
WHERE rk = 1
;
