-- dim_byteplus_user_profile_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-21 21:03:18
--********************************************************************--


-- ============================================================
-- 加工
-- ============================================================
-- ⚠️ 参数：`${bizdate}` = 快照日 yyyyMMdd（源 ODS 与本表同一分区名）
-- ⚠️ 跑之前先确认源分区**非空**（上游有断档，见文件头「使用前必读」），否则本表被 OVERWRITE 成 0 行。
-- 结构：内层 = 把 JSON 逐键取成字符串（**不做任何转换**）；外层 = 归一化 + 渲染 + 列清单。
INSERT OVERWRITE TABLE dim_byteplus_user_profile_df PARTITION (pt = '${bizdate}')
SELECT
    -- ===== ① 标识（粒度：一行 = 一个 (app_id + ssid) 的用户）=====
    p.app_id                                    -- BytePlus 应用 ID：**第一粒度键**，21 个应用（来源 = ODS 直读列，本分区内每行都有值）
    ,p.ssid                                     -- 用户统计口径 ID：**第二粒度键**，DataFinder 默认用户标识，实测本表内唯一（≠ 会话 ID，见 knowledge/tables/ods_byteplus_event_rt.md「ssid 到底是什么」）
    ,p.user_unique_id                           -- 用户唯一标识：**只有登录用户才有**；NULL（9.75%）= 匿名未登录用户，与 ssid 1:1
    ,p.device_id                                -- 设备 ID：**非粒度键**（一个用户可跨多设备、一台设备也可有多用户），只在做设备维度分析时用
    ,NULLIF(TRIM(p.uid_raw), '')                       AS uid              -- 应用侧账号 ID（profile.uid）：业务系统内的账号；⚠️ 实测 67.6 万行 **≠ user_unique_id**，两者不可互换
    ,NULLIF(TRIM(p.user_name_raw), '')                 AS user_name        -- 🔴 用户昵称（PII，勿外发）：228.9 万去重值；**刻意不做哨兵过滤** —— 'NoneYa'/'nillabean' 都是真实昵称，盲滤等于删真实用户
    ,NULLIF(TRIM(p.client_ip_raw), '')                 AS client_ip        -- 🔴 最近一次客户端 IP（PII，勿外发）：可反查地域，属敏感字段

    -- ===== ② 时间（原始 epoch 与美东渲染**两套都留**：epoch 便于自行换算，渲染串便于直接看/按天聚合）=====
    -- 🔴 坑①：`first_event_ts` 是**秒**、`last_active_date` 是**毫秒**（差 1000 倍，混用会算出 1970 年）
    -- 🔴 坑②：哨兵值 2147483647(=2^31−1，38,093 行) 与 0(2,567 行) 都是「未上报」，一律置 NULL，绝不能当真实时间
    -- 🔴 坑③：格式符 `mi` 才是分钟、`mm` 是**月**（Oracle 式 pattern），写成 mm 会在 12 月渲染出 19:12:00
    ,IF(p.first_event_ts_raw RLIKE '^[0-9]+$' AND p.first_event_ts_raw <> '2147483647',
        CAST(p.first_event_ts_raw AS BIGINT), NULL)    AS first_event_ts   -- 首次事件时间 · 原始 epoch（**秒**；×1000 才是毫秒）
    ,IF(p.first_event_ts_raw RLIKE '^[0-9]+$' AND p.first_event_ts_raw <> '2147483647',
        TO_CHAR(FROM_UTC_TIMESTAMP(CAST(p.first_event_ts_raw AS BIGINT) * 1000, 'UTC'),
                'yyyy-MM-dd HH:mi:ss', 'America/New_York'), NULL) AS first_event_time  -- 首次事件时间 · 美东墙上时间（STRING，yyyy-MM-dd HH:mi:ss）
    ,IF(p.last_active_ms_raw RLIKE '^[0-9]+$' AND p.last_active_ms_raw <> '0',
        CAST(p.last_active_ms_raw AS BIGINT), NULL)    AS last_active_ts    -- 最近活跃时间 · 原始 epoch（**毫秒**；⚠️ 与 first_event_ts 单位不同）
    ,IF(p.last_active_ms_raw RLIKE '^[0-9]+$' AND p.last_active_ms_raw <> '0',
        TO_CHAR(FROM_UTC_TIMESTAMP(CAST(p.last_active_ms_raw AS BIGINT), 'UTC'),
                'yyyy-MM-dd HH:mi:ss', 'America/New_York'), NULL) AS last_active_time  -- 最近活跃时间 · 美东墙上时间（到秒）
    ,IF(p.last_active_ms_raw RLIKE '^[0-9]+$' AND p.last_active_ms_raw <> '0',
        TO_CHAR(FROM_UTC_TIMESTAMP(CAST(p.last_active_ms_raw AS BIGINT), 'UTC'),
                'yyyy-MM-dd', 'America/New_York'), NULL) AS last_active_date  -- 最近活跃**日期** · 美东（只到天，按天留存/回流分析用）
    ,IF(p.update_ts_raw RLIKE '^[0-9]+$',
        CAST(p.update_ts_raw AS BIGINT), NULL)         AS update_ts         -- 画像更新时间 · 原始 epoch（**毫秒**，来源 ODS 直读列 update_ts 非 JSON）；每次属性更新都会变
    ,IF(p.update_ts_raw RLIKE '^[0-9]+$',
        TO_CHAR(FROM_UTC_TIMESTAMP(CAST(p.update_ts_raw AS BIGINT), 'UTC'),
                'yyyy-MM-dd HH:mi:ss', 'America/New_York'), NULL) AS update_time  -- 画像更新时间 · 美东墙上时间（到秒）

    -- ===== ③ 设备 / 系统（通用核心：21/21 个应用都会写）=====
    ,LOWER(NULLIF(TRIM(p.os_name_raw), ''))            AS os_name           -- 操作系统名，已归一为**小写**（源 ios/Android 大小写不一）：ios / android / windows / linux / mac / unknown
    ,NULLIF(TRIM(p.os_version_raw), '')                AS os_version        -- 操作系统版本号（如 17.4.1；自由文本，版本比较需自行解析）
    ,LOWER(NULLIF(TRIM(p.platform_raw), ''))           AS platform          -- 平台/端类型，已归一为**小写**：ios / android / wap / app / web / h5
    ,LOWER(NULLIF(TRIM(p.sdk_lib_raw), ''))            AS sdk_lib           -- 埋点 SDK 宿主（ios / android 等）：上报端用的 SDK 实现
    ,NULLIF(TRIM(p.sdk_version_raw), '')               AS sdk_version       -- 埋点 SDK 版本号：排查「埋点字段为何缺失」时常看
    ,LOWER(NULLIF(TRIM(p.device_brand_raw), ''))       AS device_brand      -- 设备品牌，已归一为**小写**（如 apple / samsung / xiaomi）
    ,NULLIF(TRIM(p.device_model_raw), '')              AS device_model      -- 设备机型代号（如 iphone13,3）：机型分布分析用
    ,NULLIF(TRIM(p.resolution_raw), '')                AS resolution        -- 屏幕分辨率，形如 1170*2532（STRING，非两个数值列）
    ,LOWER(NULLIF(TRIM(p.network_type_raw), ''))       AS network_type      -- 网络类型，已归一为**小写**：wifi / mobile / 5g / 4g / 3g / 2g / unknown
    ,NULLIF(TRIM(p.network_carrier_raw), '')           AS network_carrier   -- 运营商名（⚠️ 大量为 unknown，实际可用率低）

    -- ===== ④ 地域 / 语言（通用核心）=====
    -- 🔴 坑：GeoNames 码里混有**字面量哨兵字符串**（不是 NULL、不是空串）：city_id = 'null' 高达 3,762,014 行（38.93%）、
    --    province_id = 'null' 325,705 行，另有负数码 -1/-2/-3。这里只保留**纯正整数**，其余（含 'null'/负数/空串）→ NULL。
    ,IF(TRIM(p.country_id_raw) RLIKE '^[0-9]+$', TRIM(p.country_id_raw), NULL)  AS country_id   -- 国家码 = **GeoNames 数字码**（保留原码未翻译）：6252001=美国、2635167=英国…完整码表**未收录**，需要国家名请补维表
    ,IF(TRIM(p.province_id_raw) RLIKE '^[0-9]+$', TRIM(p.province_id_raw), NULL) AS province_id -- 省/州 GeoNames 码（未翻译）：已滤掉 'null' 与负数码
    ,IF(TRIM(p.city_id_raw) RLIKE '^[0-9]+$', TRIM(p.city_id_raw), NULL)        AS city_id      -- 城市 GeoNames 码（未翻译）：⚠️ 源里 38.93% 是字面量 'null'，能用的只剩约六成
    ,NULLIF(TRIM(p.region_raw), '')                    AS region            -- 国家/地区**二字码**（US / CN / GB / FR…）：与 country_id 是两套编码，勿混用
    ,NULLIF(TRIM(p.app_region_raw), '')                AS app_region        -- 应用侧自报地区码：与上面 GeoNames/ISO 都不是同一套
    ,NULLIF(TRIM(p.language_raw), '')                  AS language          -- 语言**原始值**（含区域变体）：en / en-us / es / pt / zh / zh-cn…共 433 种
    -- 主语言：取 `-` 前的语种并小写（en-us → en）。⚠️ 必须先 NULLIF 去空串，否则空串会命中正则返回 ''；REGEXP_EXTRACT 必须带捕获组
    ,LOWER(REGEXP_EXTRACT(NULLIF(TRIM(p.language_raw), ''), '^([a-zA-Z]+)')) AS language_main  -- 主语言（en / es / pt / zh…）：**做语言分组建议用它**，否则会被 en/en-us 拆成两个类
    ,NULLIF(TRIM(p.app_language_raw), '')              AS app_language      -- 应用内界面语言（与上报语言 language 可能不同源）
    ,TRIM(p.country_id_raw) = '6252001'                AS is_us             -- 是否美国（country_id=6252001），与日活画像口径**同一判据**；⚠️ **三态**：TRUE=美国 / FALSE=非美国 / NULL=画像缺国家(10.9%)，要区分「未知」用 `is_us IS NOT NULL`
    -- ⭐ 口径对齐：日活指标 byteplus_app_launch_dau_us_en 要的是 last_language **精确等于 'en'**，故这里用**原始** language（en-us 82.4 万行**不算**）；实测 us=7,351,490 / en=6,978,836 / us_en=6,355,366 与该指标文档一致
    ,(TRIM(p.country_id_raw) = '6252001' AND TRIM(p.language_raw) = 'en') AS is_us_en  -- 是否「美国+英语」：**与官方日活口径同源**；同 is_us，缺国家时为 NULL（不是 FALSE）
    ,IF(p.timezone_raw RLIKE '^-?[0-9]+$',
        CAST(p.timezone_raw AS BIGINT), NULL)          AS timezone          -- 时区偏移**小时数**（如 -5/-4/+8）：⚠️ 只是偏移量，不含夏令时规则；做精确换算请用 tz_name
    ,NULLIF(TRIM(p.tz_name_raw), '')                   AS tz_name           -- IANA 时区名（如 America/New_York）：含夏令时规则，跨时区换算应以它为准

    -- ===== ⑤ 应用（版本 / 渠道 / 实验）=====
    ,LOWER(NULLIF(TRIM(p.app_channel_raw), ''))        AS app_channel       -- 安装渠道，已归一为**小写**：app store / android / nalo_android…（含 unknown）：渠道归因分析用
    ,NULLIF(TRIM(p.package_raw), '')                   AS package           -- 埋点上报时的**包名**（上报端自报，可能是宿主壳包）
    ,NULLIF(TRIM(p.app_package_raw), '')               AS app_package       -- 应用**最新**包名（与上一列可能不同源）
    ,NULLIF(TRIM(p.app_version_raw), '')               AS app_version       -- 应用**最新**版本号：版本分布/灰度分析用
    ,NULLIF(TRIM(p.app_version_minor_raw), '')         AS app_version_minor -- 应用次版本号：⚠️ 覆盖率仅 41.6%（13 个应用），缺失属正常
    ,NULLIF(TRIM(p.version_raw), '')                   AS app_version_profile -- 画像里记录的应用版本：⚠️ 与 app_version **可能不同源**，做版本口径时只说清用了哪个
    ,NULLIF(TRIM(p.ab_version_raw), '')                AS ab_version        -- 命中的 AB 实验 ID 列表：⚠️ **逗号分隔的多值**（不是一个 ID），不可直接 group by 当维度
    ,NULLIF(TRIM(p.browser_raw), '')                   AS browser           -- 浏览器：⚠️ 实测**恒为 unknown**（只有 1 个取值），暂无分析价值
    ,NULLIF(TRIM(p.browser_version_raw), '')           AS browser_version   -- 浏览器版本：⚠️ 实测**恒为 unknown**
    ,NULLIF(TRIM(p.presence_app_name_raw), '')         AS presence_app_name -- 产品线/品牌名（如 haven，13 个应用有）：多应用归同一产品线时用

    -- ===== ⑥ 业务标签 · 布尔（字符串 'true'/'false' → BOOLEAN；其余含 NULL/垃圾值 → NULL，即**三态**）=====
    -- 🔴 坑：**禁用 `CAST(x AS BOOLEAN)`** —— MaxCompute 把 'false' 也转成 TRUE，全列会变 true。
    -- 实测 16 个布尔键里 15 个干净（只有 true/false/NULL）；唯一例外 is_fraud 混进垃圾值，靠这里 CASE 的 ELSE 兜成 NULL（不报错也不误判）。
    ,CASE WHEN p.is_registered_raw = 'true' THEN TRUE WHEN p.is_registered_raw = 'false' THEN FALSE ELSE NULL END AS is_registered  -- 是否已**注册**（20 个应用）
    ,CASE WHEN p.is_invited_raw = 'true' THEN TRUE WHEN p.is_invited_raw = 'false' THEN FALSE ELSE NULL END AS is_invited  -- 是否被**邀请**（20 个应用；实测只有 false）
    ,CASE WHEN p.is_vip_raw = 'true' THEN TRUE WHEN p.is_vip_raw = 'false' THEN FALSE ELSE NULL END AS is_vip  -- 是否 **VIP**（14 个应用）
    ,CASE WHEN p.is_paid_raw = 'true' THEN TRUE WHEN p.is_paid_raw = 'false' THEN FALSE ELSE NULL END AS is_paid  -- 是否**付费**用户（10 个应用）：付费状态标签，非金额
    ,CASE WHEN p.is_recharge_raw = 'true' THEN TRUE WHEN p.is_recharge_raw = 'false' THEN FALSE ELSE NULL END AS is_recharge  -- 是否**充值过**（10 个应用；与 is_paid 语义不同，可同时为真）
    ,CASE WHEN p.is_humans_available_raw = 'true' THEN TRUE WHEN p.is_humans_available_raw = 'false' THEN FALSE ELSE NULL END AS is_humans_available  -- 当前是否有**真人可聊**（11 个应用）：社交/陪伴类产品的供给侧标签
    ,CASE WHEN p.is_notification_enabled_raw = 'true' THEN TRUE WHEN p.is_notification_enabled_raw = 'false' THEN FALSE ELSE NULL END AS is_notification_enabled  -- 用户在**应用内是否开启**通知开关（11 个应用）
    ,CASE WHEN p.enable_notif_perm_raw = 'true' THEN TRUE WHEN p.enable_notif_perm_raw = 'false' THEN FALSE ELSE NULL END AS enable_notification_permission  -- **系统通知权限**是否授予（11 个应用）：⚠️ 与上一列语义不同（一个是 app 开关、一个是系统权限），别混用
    ,CASE WHEN p.is_newui_raw = 'true' THEN TRUE WHEN p.is_newui_raw = 'false' THEN FALSE ELSE NULL END AS is_newui  -- 是否已切到**新 UI**（9 个应用）：改版灰度分析用
    ,CASE WHEN p.is_old_raw = 'true' THEN TRUE WHEN p.is_old_raw = 'false' THEN FALSE ELSE NULL END AS is_old  -- 是否**老用户**（9 个应用）：⚠️ 各应用「老」的定义未必一致
    ,CASE WHEN p.use_rec_bot_raw = 'true' THEN TRUE WHEN p.use_rec_bot_raw = 'false' THEN FALSE ELSE NULL END AS use_rec_bot  -- 是否使用**推荐机器人**（9 个应用）
    ,CASE WHEN p.in_rv_raw = 'true' THEN TRUE WHEN p.in_rv_raw = 'false' THEN FALSE ELSE NULL END AS in_rv  -- 是否被划入 **RV 实验**（10 个应用；实测只有 false）
    ,CASE WHEN p.sandbox_payment_raw = 'true' THEN TRUE WHEN p.sandbox_payment_raw = 'false' THEN FALSE ELSE NULL END AS sandbox_payment  -- 是否走**沙箱支付**（10 个应用）：识别测试流量的常用判据
    -- 垃圾值 'AIPrison.isFraudKey'（53,376 行）落到 ELSE → NULL（这正是**不能**用 CAST AS BOOLEAN 的原因）
    ,CASE WHEN p.is_fraud_raw = 'true' THEN TRUE WHEN p.is_fraud_raw = 'false' THEN FALSE ELSE NULL END AS is_fraud  -- 是否被判**欺诈**（⚠️ **仅 2 个应用**，跨应用无可比性）

    -- ===== ⑦ 业务标签 · 枚举 / 数值 =====
    ,NULLIF(TRIM(p.organic_raw), '')                   AS organic           -- **归因来源**类型（10 个应用）：Organic / Non-organic / official
    -- ⚠️ 结构化短文本要滤**字面量哨兵**（不是 NULL、不是空串）：实测 campaign 有 '<null>' 55,064 行、media_source 有 'null'/'None' 48 行
    -- 判据用**精确等值**（不模糊匹配），避免误伤真实值；自由文本列（如 campaign 的业务名）不做模糊清洗
    ,IF(LOWER(NULLIF(TRIM(p.media_source_raw), '')) IN ('null','none','<null>','(null)','nil'),
        NULL, NULLIF(TRIM(p.media_source_raw), ''))    AS media_source      -- **媒体渠道**（10 个应用）：Facebook Ads / tiktokglobal_int / googleadwords_int / restricted…：投放归因用
    ,IF(LOWER(NULLIF(TRIM(p.campaign_raw), '')) IN ('null','none','<null>','(null)','nil'),
        NULL, NULLIF(TRIM(p.campaign_raw), ''))        AS campaign          -- **投放计划名**（14 个应用）：自由文本、含中文，⚠️ **高基数非维度**，别直接 group by（要分析先归类）
    ,NULLIF(TRIM(p.info_completion_raw), '')           AS information_completion -- **资料完善度**（10 个应用）：形如 `'36%'` 的字符串，⚠️ 不是数值，算数前需自行去 % 转 DOUBLE
    ,LOWER(NULLIF(TRIM(p.race_raw), ''))               AS race              -- **种族**（9 个应用），已归一为小写：white / black / brown / asian / hispanic / unrecognized
    -- 性别归一（DataFinder 属性）：大小写不一 + 数字码 1/2/3 + 三种 nonbinary 拼写 → 统一；其余（UNSPECIFIED/UNKNOWN/空串/数字码）→ NULL
    -- ⚠️ 数字码 1/2/3（57,607 行，仅 1 个应用）**官方未给码表**，故**不猜**它是 male/female，一律 NULL；原值可在 profile 原文回溯
    ,CASE LOWER(NULLIF(TRIM(p.user_gender_raw), ''))
         WHEN 'male'       THEN 'male'
         WHEN 'female'     THEN 'female'
         WHEN 'nonbinary'  THEN 'non_binary'
         WHEN 'non_binary' THEN 'non_binary'
         WHEN 'non-binary' THEN 'non_binary'
         ELSE NULL   -- 'UNSPECIFIED'/'UNKNOWN'/空串/数字码 1/2/3（含义未确认）→ NULL
     END                                               AS user_gender       -- **性别 · DataFinder 属性**（口径侧，16 种原始取值已归一）：male / female / non_binary
    ,CASE LOWER(NULLIF(TRIM(p.gender_raw), ''))
         WHEN 'male'       THEN 'male'
         WHEN 'female'     THEN 'female'
         WHEN 'nonbinary'  THEN 'non_binary'
         WHEN 'non_binary' THEN 'non_binary'
         WHEN 'non-binary' THEN 'non_binary'
         ELSE NULL
     END                                               AS gender            -- **性别 · 应用业务字段**（11 个应用）：⚠️ 与 user_gender **不同源**，两者可能不一致，别混用或互相覆盖
    -- 年龄：只接受纯数字且落在 1~100（实测脏值：-1、564 等，≤0 与 >100 共 42.3 万行 → NULL）
    ,IF(p.user_age_raw RLIKE '^-?[0-9]+$' AND CAST(p.user_age_raw AS BIGINT) BETWEEN 1 AND 100,
        CAST(p.user_age_raw AS BIGINT), NULL)          AS user_age          -- **年龄**（20 个应用，已清洗到 1~100）：越界值一律 NULL，不裁剪到边界（避免造假数据）
    ,NULLIF(TRIM(p.user_device_id_raw), '')            AS user_device_id    -- 🔴 **设备唯一标识**（11 个应用，PII，勿外发）：与 ODS 的 device_id 列不是同一个东西
    ,IF(p.current_token_raw RLIKE '^-?[0-9]+$',
        CAST(p.current_token_raw AS BIGINT), NULL)     AS current_token     -- **当前代币/次数余额**（20 个应用）：源类型混 str/int，已统一为 BIGINT；余额类分析用
    ,IF(p.sus_bot_raw RLIKE '^-?[0-9]+$',
        CAST(p.sus_bot_raw AS BIGINT), NULL)           AS sus_bot           -- **疑似机器人风险分**（10 个应用）：0 = 无风险，值越大越可疑
    ,IF(p.facescore_raw RLIKE '^-?[0-9]+$',
        CAST(p.facescore_raw AS BIGINT), NULL)         AS facescore         -- **颜值分**（9 个应用）：应用自算的分数，各应用量纲可能不同

    -- ===== ⑧ 兜底 =====
    ,p.profile                                         AS profile           -- **画像 JSON 原文**：未展开的 103 个长尾键全在这里（要补字段无需回 ODS 重取），占体积，下游不用可忽略
FROM
(
    SELECT
        -- ===== 直读列（本身就在 ODS 列里，不经 JSON 解析）=====
          app_id                                            -- 应用 ID：ODS 直读，粒度键之一
        , ssid                                              -- 用户统计口径 ID：ODS 直读，粒度键之一（实测唯一）
        , user_unique_id                                    -- 用户唯一标识：ODS 直读，可空 = 匿名
        , device_id                                         -- 设备 ID：ODS 直读，非粒度键
        , CAST(update_ts AS STRING)                 AS update_ts_raw   -- 画像更新时间：ODS 直读（毫秒）；转 STRING 只为下面统一按「纯数字串」校验，不参与解析

        -- ===== 标识 / 敏感（JSON 键名 → 原始语义）=====
        , GET_JSON_OBJECT(profile, '$.uid')                 AS uid_raw            -- profile.uid = 应用侧账号 ID（与 user_unique_id 不等）
        , GET_JSON_OBJECT(profile, '$.user_name')           AS user_name_raw      -- profile.user_name = 用户昵称（PII）
        , GET_JSON_OBJECT(profile, '$.last_client_ip')      AS client_ip_raw      -- profile.last_client_ip = 最近客户端 IP（PII）

        -- ===== 时间（🔴 单位不同：first_event_ts 是**秒**，last_active_date 是**毫秒**）=====
        , GET_JSON_OBJECT(profile, '$.first_event_ts')      AS first_event_ts_raw -- 首次事件时间（**秒**）：2147483647 是「未上报」哨兵
        , GET_JSON_OBJECT(profile, '$.last_active_date')    AS last_active_ms_raw -- 最近活跃时间（**毫秒**）：JSON 键名叫 date 但实际是毫秒戳；0 是「未上报」哨兵

        -- ===== 设备 / 系统（通用核心：21/21 应用都写）=====
        , GET_JSON_OBJECT(profile, '$.last_os_name')        AS os_name_raw        -- 最近操作系统名（ios/Android，大小写不一）
        , GET_JSON_OBJECT(profile, '$.last_os_version')     AS os_version_raw     -- 最近操作系统版本号
        , GET_JSON_OBJECT(profile, '$.last_platform')       AS platform_raw       -- 最近平台/端类型（ios/android/wap/app/web/h5）
        , GET_JSON_OBJECT(profile, '$.last_sdk_lib')        AS sdk_lib_raw        -- 最近埋点 SDK 宿主
        , GET_JSON_OBJECT(profile, '$.last_sdk_version')    AS sdk_version_raw    -- 最近埋点 SDK 版本号
        , GET_JSON_OBJECT(profile, '$.last_device_brand')   AS device_brand_raw   -- 最近设备品牌
        , GET_JSON_OBJECT(profile, '$.last_device_model')   AS device_model_raw   -- 最近设备机型代号
        , GET_JSON_OBJECT(profile, '$.last_resolution')     AS resolution_raw     -- 最近屏幕分辨率（形如 1170*2532）
        , GET_JSON_OBJECT(profile, '$.last_network_type')   AS network_type_raw   -- 最近网络类型（wifi/5g/4g…）
        , GET_JSON_OBJECT(profile, '$.last_network_carrier') AS network_carrier_raw -- 最近运营商名（大量 unknown）

        -- ===== 地域 / 语言（通用核心；⚠️ 地域码多含字面量 'null'）=====
        , GET_JSON_OBJECT(profile, '$.last_loc_country_id')  AS country_id_raw    -- 最近国家码 = GeoNames 数字码（6252001=美国）
        , GET_JSON_OBJECT(profile, '$.last_loc_province_id') AS province_id_raw  -- 最近省/州 GeoNames 码（325,705 行是字面量 'null'）
        , GET_JSON_OBJECT(profile, '$.last_loc_city_id')     AS city_id_raw      -- 最近城市 GeoNames 码（3,762,014 行 = 38.93% 是字面量 'null'）
        , GET_JSON_OBJECT(profile, '$.last_region')          AS region_raw        -- 最近国家/地区二字码（US/CN/GB…）
        , GET_JSON_OBJECT(profile, '$.last_app_region')      AS app_region_raw    -- 应用侧自报地区码（另一套编码）
        , GET_JSON_OBJECT(profile, '$.last_language')        AS language_raw      -- 最近语言**原始值**（含 en-us 等区域变体）：日活口径要的是它精确等于 'en'
        , GET_JSON_OBJECT(profile, '$.last_app_language')    AS app_language_raw  -- 应用内界面语言
        , GET_JSON_OBJECT(profile, '$.last_timezone')        AS timezone_raw      -- 最近时区**偏移小时数**（-5/-4/+8）
        , GET_JSON_OBJECT(profile, '$.last_tz_name')         AS tz_name_raw       -- 最近 IANA 时区名（America/New_York，含夏令时规则）

        -- ===== 应用（版本 / 渠道 / 实验）=====
        , GET_JSON_OBJECT(profile, '$.last_app_channel')     AS app_channel_raw    -- 最近安装渠道
        , GET_JSON_OBJECT(profile, '$.last_package')         AS package_raw        -- 最近埋点上报包名
        , GET_JSON_OBJECT(profile, '$.last_app_package')     AS app_package_raw    -- 最近应用包名
        , GET_JSON_OBJECT(profile, '$.last_app_version')     AS app_version_raw    -- 最近应用版本号
        , GET_JSON_OBJECT(profile, '$.last_app_version_minor') AS app_version_minor_raw -- 最近应用次版本号（覆盖 41.6%）
        , GET_JSON_OBJECT(profile, '$.version')              AS version_raw        -- 画像里的应用版本（与 last_app_version 可能不同源）
        , GET_JSON_OBJECT(profile, '$.last_ab_version')      AS ab_version_raw     -- 命中的 AB 实验 ID 列表（**逗号分隔**）
        , GET_JSON_OBJECT(profile, '$.last_browser')         AS browser_raw        -- 最近浏览器（实测恒为 unknown）
        , GET_JSON_OBJECT(profile, '$.last_browser_version') AS browser_version_raw -- 最近浏览器版本（实测恒为 unknown）
        , GET_JSON_OBJECT(profile, '$.presence_app_name')    AS presence_app_name_raw -- 产品线/品牌名（如 haven）

        -- ===== 业务标签 · 布尔（源值是**字符串** "true"/"false"，不是真 bool）=====
        -- ⚠️ 这些键只取**原样字符串**，转 BOOLEAN 的判定统一放在外层（一律 `= 'true'`）
        , GET_JSON_OBJECT(profile, '$.is_registered')        AS is_registered_raw  -- 是否已注册（20 个应用）
        , GET_JSON_OBJECT(profile, '$.is_invited')           AS is_invited_raw     -- 是否被邀请（20 个应用；实测只有 false）
        , GET_JSON_OBJECT(profile, '$.is_vip')               AS is_vip_raw         -- 是否 VIP（12 个应用）
        , GET_JSON_OBJECT(profile, '$.is_paid')              AS is_paid_raw        -- 是否付费（10 个应用）
        , GET_JSON_OBJECT(profile, '$.is_recharge')          AS is_recharge_raw    -- 是否充值过（10 个应用）
        , GET_JSON_OBJECT(profile, '$.is_humans_available')  AS is_humans_available_raw -- 是否有真人可聊（11 个应用）
        , GET_JSON_OBJECT(profile, '$.is_notification_enabled') AS is_notification_enabled_raw -- 应用内通知开关是否开启（11 个应用）
        , GET_JSON_OBJECT(profile, '$.enable_notification_permission') AS enable_notif_perm_raw -- 系统通知权限是否授予（11 个应用；与上一键语义不同）
        , GET_JSON_OBJECT(profile, '$.is_newui')             AS is_newui_raw       -- 是否新 UI（9 个应用）
        , GET_JSON_OBJECT(profile, '$.is_old')               AS is_old_raw         -- 是否老用户（9 个应用）
        , GET_JSON_OBJECT(profile, '$.useRecBot')            AS use_rec_bot_raw    -- 是否用推荐机器人（9 个应用；⚠️ 键名含大写 R/B，非 snake_case）
        , GET_JSON_OBJECT(profile, '$.inRV')                 AS in_rv_raw          -- 是否在 RV 实验（10 个应用；⚠️ 键名含大写）
        , GET_JSON_OBJECT(profile, '$.sandbox_payment')      AS sandbox_payment_raw -- 是否沙箱支付（10 个应用）
        , GET_JSON_OBJECT(profile, '$.is_fraud')             AS is_fraud_raw       -- 是否欺诈（仅 2 个应用；混有垃圾值 'AIPrison.isFraudKey'）

        -- ===== 业务标签 · 枚举 / 数值 =====
        , GET_JSON_OBJECT(profile, '$.organic')              AS organic_raw        -- 归因来源类型（Organic/Non-organic/official）
        , GET_JSON_OBJECT(profile, '$.media_source')         AS media_source_raw   -- 媒体渠道（含字面量 'null'/'None' 哨兵）
        , GET_JSON_OBJECT(profile, '$.campaign')             AS campaign_raw       -- 投放计划名（含字面量 '<null>' 哨兵，自由文本）
        , GET_JSON_OBJECT(profile, '$.information_completion') AS info_completion_raw -- 资料完善度（形如 '36%' 的字符串）
        , GET_JSON_OBJECT(profile, '$.race')                 AS race_raw           -- 种族
        , GET_JSON_OBJECT(profile, '$.user_gender')          AS user_gender_raw    -- 性别 · DataFinder 属性（16 种原始写法）
        , GET_JSON_OBJECT(profile, '$.gender')               AS gender_raw         -- 性别 · 应用业务字段（与上一键不同源）
        , GET_JSON_OBJECT(profile, '$.user_age')             AS user_age_raw       -- 年龄（含 -1 / 564 等脏值）
        , GET_JSON_OBJECT(profile, '$.user_device_id')       AS user_device_id_raw -- 🔴 设备唯一标识（PII，与 ODS 的 device_id 列不同物）
        , GET_JSON_OBJECT(profile, '$.current_token')        AS current_token_raw  -- 当前代币/次数余额（源类型混 str/int）
        , GET_JSON_OBJECT(profile, '$.sus_bot')              AS sus_bot_raw        -- 疑似机器人风险分（0 = 无风险）
        , GET_JSON_OBJECT(profile, '$.facescore')            AS facescore_raw      -- 颜值分

        -- ===== 兜底原文：103 个未展开的长尾键全在这条 JSON 里 =====
        , profile                                                              -- 画像 JSON 原文（整列透传，本层不做任何解析）
    FROM   sitindw.ods_byteplus_user_profiles_df
    WHERE  pt = '${bizdate}'                                                    -- 只取目标快照日；⚠️ 跑前确认该分区非空（上游有断档）
) p
;
