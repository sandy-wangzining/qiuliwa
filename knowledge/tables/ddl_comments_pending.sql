-- 补齐 sitindw 里 5 个缺失的字段注释
--
-- 依据：从 DataWorks 拉取的线上 ETL 脚本（knowledge/tables/etl/）+ 实测数据分布。
-- 每条的判断依据都写在注释里，你可以逐条核对。
--
-- **这些是 DDL，请审查后再执行**（我只改了 COMMENT，不动数据，但生产库的改动该由人来发）。
-- MaxCompute 改列注释是元数据操作，不重写数据，秒级完成。
--
-- 注意事项：普通字段用 CHANGE COLUMN；分区字段的注释语法各版本略有差异，
-- 如果 `PARTITIONED BY (...)` 那条报语法错，说明当前 MaxCompute 版本不支持改分区列注释，
-- 那就把注释写进文档（knowledge/tables/schema.md）而不是表里。


-- ── 1. dwd_appsflyer_event_di.id ────────────────────────────────
-- 依据：ods_appsflyer_event_di 的 ETL 是 PostgreSQL 抽取任务，
--       `"splitPk": "id"`，说明 id 是源 PG 表的主键/分片键。
--       实测取值连续递增（1250106、1250107、1250108…），符合自增主键特征。
ALTER TABLE sitindw.dwd_appsflyer_event_di
    CHANGE COLUMN id id BIGINT COMMENT '源表主键 ID：AF 回传事件所属 PostgreSQL 表的主键，用于溯源到源记录';


-- ── 2. dwd_appsflyer_event_di.app_id ────────────────────────────
-- 依据：实测取值形如 id6806165621（iOS）、com.rubymatch.app（Android），
--       是 AppsFlyer 后台的应用标识（iOS 用 id+App Store 数字 ID，Android 用包名）。
--       与 dim_pub_app_df.app_id（1、2、3… 的序列号）**不是同一套编号**，不能直接关联。
ALTER TABLE sitindw.dwd_appsflyer_event_di
    CHANGE COLUMN app_id app_id STRING COMMENT 'AppsFlyer 应用标识：iOS 为 id+数字（如 id6806165621），Android 为包名（如 com.rubymatch.app）。注意与 dim_pub_app_df.app_id（序列号）不是同一套编号，不能直接关联';


-- ── 3. dim_ug_promotion_detail_df.promoted_app_id ───────────────
-- 依据：ETL 里取自渠道 API 的 payload：GET_JSON_OBJECT(payload, '$.promoted_app_id')。
--       实测 Facebook 值为 1081629886799171 这类大段数字（Facebook 的应用 ID），
--       且与同行的 app_package 配对出现；未命中渠道时为空。
--       它不是 app store id，也不是 dim_pub_app_df.app_id。
ALTER TABLE sitindw.dim_ug_promotion_detail_df
    CHANGE COLUMN promoted_app_id promoted_app_id STRING COMMENT '广告平台侧的推广应用 ID（取自渠道 API payload 的 promoted_app_id），与 app_package 配对使用；各渠道编号体系不同，未命中时为空';


-- ── 4. dim_ug_promotion_detail_df.pt ────────────────────────────
-- 依据：ETL 结尾 `INSERT OVERWRITE TABLE dim_ug_promotion_detail_df partition (pt = ''${bizdate}'')`，
--       而 ${bizdate} 是调度日期参数。同域的 dws_ug_level_stat_di 注释明确写「北京时间，
--       因为投放账号都是挂在北京时区下」。
ALTER TABLE sitindw.dim_ug_promotion_detail_df
    PARTITIONED BY (pt STRING COMMENT '分区日期，yyyyMMdd，北京时间（投放账号挂在北京时区下）');


-- ── 5. dws_user_ug_profile_df.pt ────────────────────────────────
-- 依据：ETL 里 `INSERT OVERWRITE ... partition (pt = ''${bizdate}'')`，
--       而数据源是 `dwd_appsflyer_event_di where pt >= ''${bizdate}''`
--       + ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY push_time DESC) = 1。
--
--       ⚠️ 这条最容易被误解：pt **不是**注册/归因的事件日期，而是**产出批次日期**。
--       实测也印证：pt=20260925 的行里 attr_time 有 2026-07-08 这样的旧值。
--       按 pt=昨天 查，拿到的是「截至该批次仍有效的最新一次注册归因」，
--       和「昨天注册的用户」完全是两件事。
ALTER TABLE sitindw.dws_user_ug_profile_df
    PARTITIONED BY (pt STRING COMMENT '分区日期，yyyyMMdd，为作业产出批次日期（bizdate），非注册/归因事件日期；同分区内每个 user_id 只保留最新一次注册归因（af_complete_registration 且非 organic）');
