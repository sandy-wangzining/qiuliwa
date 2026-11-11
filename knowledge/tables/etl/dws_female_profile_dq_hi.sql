-- dws_female_profile_dq_hi
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 女端画像链路·数据质量断言（每小时跑一次，写 dws_female_profile_dq_hi）
-- 链路：dws_female_feature_df -> dws_female_profile_pd_hf -> dws_female_profile_hf -> dws_female_profile_hf_5min
-- 判定：查询 passed=FALSE 的行，有则告警
WITH h AS (
    SELECT COUNT(*) AS users
        ,SUM(IF(recieve_msg_cnt IS NULL, 1, 0)) AS null_cnt
        ,SUM(recieve_msg_cnt) AS recv
        ,SUM(replied_msg_cnt) AS repl
    FROM sitindw.dws_female_profile_hf
    WHERE pt = MAX_PT('sitindw.dws_female_profile_hf')
)
,d AS (
    SELECT COUNT(*) AS users5
    FROM sitindw.dws_female_profile_hf_5min
    WHERE pt = TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH')
)
,p AS (
    SELECT MIN(day) AS min_pd_day
    FROM sitindw.dws_female_profile_pd_hf
    WHERE pt = MAX_PT('sitindw.dws_female_profile_pd_hf')
)
,chk AS (
    -- 1) recieve_msg_cnt 的 NULL 率（当前生产实测约 99.8%，必然报红）
    SELECT 1 AS ord, 'null_rate_recv' AS check_name
        ,CAST(h.null_cnt AS DOUBLE) / h.users AS actual, 0.01 AS expect
        ,IF(CAST(h.null_cnt AS DOUBLE) / h.users <= 0.01, TRUE, FALSE) AS passed
        ,CONCAT('null=', CAST(h.null_cnt AS STRING), ' users=', CAST(h.users AS STRING)) AS detail
    FROM h
    UNION ALL
    -- 2) hf 行数在合理区间（抓突然的空分区/翻倍）
    SELECT 2, 'hf_users_band', CAST(h.users AS DOUBLE), 1000000
        ,IF(h.users BETWEEN 850000 AND 1100000, TRUE, FALSE)
        ,CONCAT('users=', CAST(h.users AS STRING))
    FROM h
    UNION ALL
    -- 3) hf 接收总量在合理区间
    SELECT 3, 'hf_recv_band', CAST(h.recv AS DOUBLE), 300000
        ,IF(h.recv BETWEEN 200000 AND 400000, TRUE, FALSE)
        ,CONCAT('recv=', CAST(h.recv AS STRING))
    FROM h
    UNION ALL
    -- 4) hf 新鲜度：MAX_PT 距今不超过 2 小时
    SELECT 4, 'hf_freshness_h'
        ,CAST(IF(MAX_PT('sitindw.dws_female_profile_hf') >= TO_CHAR(DATEADD(TO_DATE(TO_CHAR(CURRENT_TIMESTAMP(), 'yyyyMMddHH', 'America/New_York'), 'yyyyMMddHH'), -2, 'hh'), 'yyyyMMddHH'), 0, 1) AS DOUBLE), 0
        ,IF(MAX_PT('sitindw.dws_female_profile_hf') >= TO_CHAR(DATEADD(TO_DATE(TO_CHAR(CURRENT_TIMESTAMP(), 'yyyyMMddHH', 'America/New_York'), 'yyyyMMddHH'), -2, 'hh'), 'yyyyMMddHH'), TRUE, FALSE)
        ,CONCAT('hf_pt=', MAX_PT('sitindw.dws_female_profile_hf'))
    FROM h
    UNION ALL
    -- 5) pd_hf 的窗口下界与 hf 声明的 D-6 下界一致（抓「断崖」类窗口搬家事故）
    -- 5) pd_hf 的窗口下界必须 = feature_df 基线日 + 1 天（抓「基线没推进/推进过头」）
    SELECT 5, 'pd_window_align'
        ,CAST((SELECT min_pd_day FROM p) AS DOUBLE), CAST(TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_feature_df'), 'yyyyMMdd'), 1, 'dd'), 'yyyyMMdd') AS DOUBLE)
        ,IF((SELECT min_pd_day FROM p) = TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_feature_df'), 'yyyyMMdd'), 1, 'dd'), 'yyyyMMdd'), TRUE, FALSE)
        ,CONCAT('pd_min_day=', (SELECT min_pd_day FROM p), ' expect=', TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_feature_df'), 'yyyyMMdd'), 1, 'dd'), 'yyyyMMdd'),
                ' feature_df_pt=', MAX_PT('sitindw.dws_female_feature_df'))
    FROM h
    UNION ALL
    -- 6) 5min 的 pt 必须等于 hf.pt + 1 小时
    SELECT 6, 'pt_link'
        ,CAST(IF(MAX_PT('sitindw.dws_female_profile_hf_5min')
                 = TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH'), 1, 0) AS DOUBLE), 1
        ,IF(MAX_PT('sitindw.dws_female_profile_hf_5min')
            = TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH'), TRUE, FALSE)
        ,CONCAT('5min_pt=', COALESCE(MAX_PT('sitindw.dws_female_profile_hf_5min'), 'NULL')
               ,' expect=', TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.dws_female_profile_hf'), 'yyyyMMddHH'), 1, 'hh'), 'yyyyMMddHH'))
    FROM h
    UNION ALL
    -- 7) 5min 的用户数必须等于 hf
    SELECT 7, 'users_match'
        ,CAST((SELECT users5 FROM d) AS DOUBLE), CAST(h.users AS DOUBLE)
        ,IF((SELECT users5 FROM d) = h.users, TRUE, FALSE)
        ,CONCAT('5min_users=', CAST((SELECT users5 FROM d) AS STRING), ' hf_users=', CAST(h.users AS STRING))
    FROM h
)
INSERT OVERWRITE TABLE dws_female_profile_dq_hi PARTITION (pt)
SELECT check_name, actual, expect, passed, detail
    ,MAX_PT('sitindw.dws_female_profile_hf') AS pt
FROM chk
ORDER BY ord;
