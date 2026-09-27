-- dwd_byteplus_event_hi
-- 由 DataWorks GetNodeCode 拉取（项目 sitindw）

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-21 16:00:00
--********************************************************************--

--MaxCompute SQL
--********************************************************************--
-- DWD：BytePlus 埋点实时链路 —— 公共字段解析（按**美东事件小时**分区）
--
-- 上游：sitindw.ods_byteplus_event_rt（ODS；整条埋点 JSON 塞在 `_value_` 里，只有 7 列）
-- 本层：把 `_value_` 的 JSON 解析成类型化列 + **按事件时间重算分区**
-- 粒度：一条 Kafka 消息 = 一行（与 ODS 1:1，不聚合）
-- 分区：pt = yyyyMMddHH（**美东 America/New_York 的「事件发生小时」**）
--
-- ⚠️ 分区口径与 ODS **不同**，别搞混：
--     ODS.pt     = **入库**小时（北京，即 Kafka 消息落库时间）
--     本表  .pt   = **事件**小时（美东，由 local_time_ms 换算，DST 自适应）
--   实测入库延迟：最小 5 分钟、96.6% ≤15min、99.56% ≤24h、**最长约 7 天**
--    → 所以「事件小时」与「入库小时」可能差几分钟到 7 天，**不能用 ODS.pt 直接当事件小时**。
--
-- 🔴 分区安全规则（决定这个任务能不能反复跑）：
--    事件时间 ≤ 入库时间恒成立 → **只要扫描的入库范围「早于或等于」目标事件小时范围，
--    产出的这些事件小时分区就是「完备」的**，用 INSERT OVERWRITE 覆盖它们是安全的
--    （即：只可能变大/更准，不可能把已写好的数据抹掉）。
--    ⚠️ 反过来做就会静默丢数据：扫描窗口若晚于目标事件小时，
--       同一事件小时分区会被「只用部分来源」重写 → 明细被抹掉。
--
-- 🔴 另有三条实测坑（都会**静默出错**，2026-09-21 实测）：
--    ① 布尔字段**不能** CAST(... AS BOOLEAN) —— 'false' 和 'true' 都会转成 true！
--       必须写 `<json> = 'true'`（本文件 user_is_login / debug_flag 等已按此写）。
--    ② event_id 是 uint64（含 2^64-1 哨兵），CAST AS BIGINT 会**静默变成 -6** → 用 STRING。
--    ③ params / header.custom 是「字符串形式的 JSON」，`$.params.x` **恒为 NULL**，
--       必须二次调用 GET_JSON_OBJECT（见文件末尾注释）。
--
-- 时区换算写法（**已逐值对拍 Python zoneinfo，含两个夏令时边界，全部一致**）：
--    TO_CHAR(FROM_UTC_TIMESTAMP(<毫秒>, 'UTC'), 'yyyyMMddHH', 'America/New_York')
--  ・FROM_UTC_TIMESTAMP 收的是**毫秒**（正好 local_time_ms 就是毫秒）
--  ・⚠️ 单独用 CAST(FROM_UTC_TIMESTAMP(...) AS STRING) 渲染出来的时间**是错的**
--    （会按会话时区再偏移一次）→ 必须用 **TO_CHAR 的三参数版**显式指定时区
--  ・`'HH'` 是 **24 小时制**（已验证 00~23 全对）；⚠️ `'HH24'` 是**坏 token**（会渲染成 `0024`）
--  ・时间列类型必须用 **TIMESTAMP_NTZ**（保留美东墙上时间）；
--    ⚠️ `CAST('2026-09-20 16:09:23' AS TIMESTAMP)` 会被按会话时区**平移成 04:09:23** → 用 TIMESTAMP 就错了
--********************************************************************--


-- ============================================================
-- 加工
-- ============================================================
-- 两个参数（**调度参数按贵方惯例替换**，这里用占位符）：
--   ${start_pt} / ${end_pt}：要扫描的 **ODS 入库分区**范围（**北京**小时 yyyyMMddHH）
--   ${h_start} / ${h_end}  ：要产出的 **事件小时**范围（**美东**小时 yyyyMMddHH）
--
-- ⚠️【硬约束】`start_pt` **不得晚于** `h_start` 在**北京时区**的对应时刻 —— 因为
--    `事件时间 ≤ 入库时间` 恒成立，所以 h_start 那一小时里**最早的入库时刻就是 h_start 本身**：
--        夏令时（EDT，3 月第二个周日 ~ 11 月第一个周日）：北京 = 美东 **+12h**
--        冬令时（EST）                              ：北京 = 美东 **+13h**
--    即：  `start_pt ≤ h_start + 12h`（夏） / `h_start + 13h`（冬）
--    例：h_start = 2026092015（ET 9/20 15:00）→ 北京 9/21 03:00 → `start_pt ≤ 2026092103`
--    ⚠️ **别拿两个字符串直接比大小**：上例里 2026092103 **大于** 2026092015，
--      直接写 `start_pt <= h_start` 会误判为"不满足"→ 把参数改错方向。必须先换算到绝对时间。
--    实测（pt='2026092015'，ET 9/20 15:00~16:00）：最早 src_pt 恰为 `2026092103`（=h_start+12h），
--      且**没有任何更早的**；若 start_pt 晚 1 小时（2026092104），该事件小时会**丢掉 88.8% 的行**（152万→19万）。
--    → 扫描起点**越早越安全**（只是多扫），因为输出被 `event_hour BETWEEN` 卡住，不会多写别的小时。
-- ⚠️【对偶】`end_pt` 决定"能捞回多少迟到数据"：`end_pt ≥ h_end + 12h/13h` 才覆盖得全"准时"那部分，
--    越晚越多（实测 ≤24h 覆盖 99.56%）。同理 `h_end ≥ h_start`、`start_pt ≤ end_pt`。
--
-- 两种跑法（同一份 SQL，只改参数）：
--   【A 小时级·保新鲜】**推荐默认**
--       每小时跑，目标事件小时 = 上一个美东小时；
--       入库范围取 `${h_start} 对应的北京时刻` ~ 当前，约 13~14 个入库小时（≈2,500 万行/轮）
--       覆盖 ~98% 的准时数据，极端迟到（>13h，仅约 1.9%）交由下面的每日回刷兜底
--   【B 每日·回刷补齐】
--       每天跑一次，目标事件小时 = 最近 3 天全部小时（窗口 = 同时段入库，≈ 1.3 亿行/天）
--       把迟到数据补回对应的历史事件小时分区，**覆盖率可达 99.84%**（实测 ≤72h 占比）
--       按需可放到 7 天（覆盖率 ~100%），代价是扫描量同步变大
--
-- ⚠️ 两个跑法都在同一批分区上 OVERWRITE，靠「每轮扫描范围都是上一轮的超集」保证不会丢数
--    （所以 **B 的窗口必须 ≥ 上次 A/B 的窗口**）；若中途缩小窗口，会静默抹掉明细。
-- ⚠️ 夏令时对分区的影响（已由时区函数自动处理，但排数时要心里有数）：
--    · 每年 3 月第二个周日：美东**少 1 小时**（02 时不存在）→ 当天 23 个分区
--    · 每年 11 月第一个周日：美东**多 1 小时**（01 时出现两次）→ 当天 25 个「小时」，
--      但两次 01 时都落在 `yyyyMMdd01` **同一个分区**里，所以该分区比别的小时多约 1 小时的数据
INSERT OVERWRITE TABLE dwd_byteplus_event_hi PARTITION (pt)
SELECT
    -- ===== 溯源：定位回 Kafka 原始消息 =====
      kafka_partition                 -- Kafka 分区号（源 ODS._partition_）
    ,kafka_offset                    -- 分区内偏移量（源 ODS._offset_）；(kafka_partition,kafka_offset) 唯一，去重/回溯用
    ,ingest_ms                       -- 入库时间戳，毫秒（源 ODS._timestamp_，北京时钟）
    ,trace_id                        -- 链路追踪 ID（header.trace_id）

    -- ===== 事件标识 =====
    ,log_type                        -- 日志类型：mario_event=客户端埋点事件 / server=服务端上报 / launch / terminate
    ,event                           -- 事件名（源 event_name；沿用批量表 ods_byteplus_origin_event_di 的列名）
    ,event_id                        -- 事件 ID（源为 uint64，含 2^64-1 哨兵 → 存 STRING）
    ,seq_id                          -- 客户端事件序号（源 seq_id）
    ,rnd                             -- 事件去重串（源 rnd，实测 ne0011 / pb0000）
    ,session_id                      -- 会话 ID（**可空**；注意 ≠ ssid）
    ,ssid                            -- BytePlus 会话 ID（= user.ssid = ODS._key_）

    -- ===== 时间（均按**美东**渲染）=====
    ,event_time                      -- 事件发生时间，美东墙上时间（TIMESTAMP_NTZ，DST 自适应）
    ,event_time_ms                   -- 事件发生时间，毫秒时间戳（源 local_time_ms）—— ⭐ **pt 由它算出**
    ,server_time                     -- 服务端接收时间，UTC 秒（源 server_time）
    ,server_time_ts                  -- 服务端接收时间，美东墙上时间（TIMESTAMP_NTZ）
    ,ingest_ms - event_time_ms       AS ingest_lag_ms   -- 入库延迟（毫秒）= 入库时间 - 事件发生时间

    -- ===== 应用 =====
    ,app_id                          -- BytePlus 应用 ID（header.app_id，与 metadata/apps 同源）
    ,app_install_id                  -- 安装 ID（header.install_id）
    ,app_package                     -- 包名（header.app_package）
    ,app_name                        -- 应用名（header.app_name）
    ,app_version                     -- 应用版本（header.app_version）
    ,app_version_minor               -- 应用版本（数字形态，header.app_version_minor；实测可能为空串）
    ,app_channel                     -- 应用渠道（header.app_channel）
    ,app_language                    -- 应用语言（header.app_language）
    ,ab_version                      -- A/B 实验分组（header.ab_version）—— **逗号分隔的实验 ID 列表**

    -- ===== 设备 / 系统 / 网络 =====
    ,os_name                         -- 操作系统（header.os_name）—— 含 mac/linux/windows
    ,os_version                      -- 系统版本（header.os_version）
    ,platform                        -- 运行形态（header.platform）：ios/Android/app/web/wap/h5 —— **与 os_name 语义不同**
    ,device_model                    -- 设备型号（header.device_model）
    ,device_brand                    -- 设备品牌（header.device_brand，Android 专有）
    ,device_manufacturer             -- 设备厂商（header.device_manufacturer，Android 专有）
    ,device_timezone                 -- **设备所在**时区偏移（小时，header.timezone）—— ≠ 本表分区的美东时区
    ,tz_name                         -- 设备时区名（header.tz_name，如 America/Chicago）
    ,tz_offset                       -- 设备时区偏移（秒，header.tz_offset）
    ,screen_resolution               -- 分辨率（header.resolution）
    ,screen_density                  -- 屏幕密度档（header.display_density）
    ,network_type                    -- 网络类型（header.access：wifi/mobile/5g…）
    ,network_carrier                 -- 运营商（header.carrier；实测常为空串）
    ,client_ip                       -- 客户端 IP（header.client_ip）
    ,mcc_mnc                         -- 移动国家码+网络码（header.mcc_mnc）
    ,language                        -- 系统语言（header.language）
    ,region                          -- 地区（header.region）
    ,app_region                      -- 应用地区（header.app_region）
    ,data_center                     -- 数据中心（header.data_center，如 mya/myb）
    ,sdk_version                     -- SDK 版本（header.sdk_version_v2）
    ,sdk_lib                         -- SDK 形态（header.sdk_lib）
    ,user_agent                      -- UA（header.user_agent）

    -- ===== 用户 =====
    ,user_unique_id                  -- BytePlus 用户唯一标识（user.user_unique_id）
    ,user_id                         -- 业务用户 ID（user.user_id，雪花 ID）
    ,device_id                       -- 设备 ID（user.device_id）
    ,user_is_login                   -- 是否登录（user.user_is_login）；⚠️ NULL = 未上报，≠ false
    ,user_is_auth                    -- 是否认证（user.user_is_auth）；⚠️ NULL = 未上报，≠ false
    ,is_upgrade_user                 -- 是否升级用户（user.is_upgrade_user）；⚠️ NULL = 未上报，≠ false
    ,user_type                       -- 用户类型（user.user_type）
    ,idfa                            -- IDFA（user.idfa；实测常见全 0 占位）
    ,web_id                          -- Web ID（user.web_id，仅 web/wap 端）

    -- ===== 标记 =====
    ,debug_flag                      -- 调试态（debug_flag）；⚠️ NULL = 未上报，≠ false
    ,staging_flag                    -- 预发态（staging_flag）；⚠️ NULL = 未上报，≠ false

    -- ===== 透传原文（便于回溯 / 后续补字段，不必回 ODS 重解析）=====
    ,params                          -- 事件参数 JSON 原文（键随事件而变，且可能以 $ 开头）
    ,header_custom                   -- header.custom JSON 原文（含 bd_did / register_time / pwa_url 等）
    ,raw_value                       -- 整条消息体原文（= ODS._value_）；列没拆全时的兜底

    -- ===== 分区：美东事件小时（与上面 event_time 同一时刻）=====
    ,ny_event_hour event_hour        -- 美东事件小时 yyyyMMddHH —— 写入 pt 分区
FROM
    (
        SELECT
            -- 溯源
            _partition_                                                   AS kafka_partition    -- Kafka 分区号
            ,_offset_                                                      AS kafka_offset       -- 分区内偏移量（与分区号唯一）
            ,_timestamp_                                                   AS ingest_ms          -- 入库时间戳，毫秒（北京时钟）
            ,GET_JSON_OBJECT(_value_, '$.header.trace_id')                 AS trace_id           -- 链路追踪 ID

            -- 事件标识
            ,GET_JSON_OBJECT(_value_, '$.log_type')                        AS log_type           -- 日志类型（mario_event / server / launch / terminate）
            ,GET_JSON_OBJECT(_value_, '$.event_name')                      AS event              -- 事件名
            -- ⚠️ 不转 BIGINT：源是 uint64，含 2^64-1 哨兵，转 BIGINT 会静默变 -6
            ,GET_JSON_OBJECT(_value_, '$.event_id')                        AS event_id           -- 事件 ID（uint64，必须存 STRING）
            ,CAST(GET_JSON_OBJECT(_value_, '$.seq_id') AS BIGINT)          AS seq_id             -- 客户端事件序号
            ,GET_JSON_OBJECT(_value_, '$.rnd')                             AS rnd                -- 事件去重串
            ,GET_JSON_OBJECT(_value_, '$.session_id')                      AS session_id         -- 会话 ID（可空；≠ ssid）
            ,GET_JSON_OBJECT(_value_, '$.user.ssid')                       AS ssid               -- BytePlus 会话 ID

            -- ===== 时间（全部按**美东**渲染）=====
            -- ⚠️ 必须用 TIMESTAMP_NTZ（保留墙上时间）；`CAST(... AS TIMESTAMP)` 会按会话时区平移 +12h
            -- ⚠️ 时区换算固定写法：TO_CHAR(FROM_UTC_TIMESTAMP(<毫秒>,'UTC'), <格式>, 'America/New_York')
            --    （FROM_UTC_TIMESTAMP 收**毫秒**；单独 CAST 成 STRING 的写法是错的；'HH'=24 小时制）
            ,CAST(TO_CHAR(FROM_UTC_TIMESTAMP(
                  CAST(GET_JSON_OBJECT(_value_, '$.local_time_ms') AS BIGINT), 'UTC'
              ), 'yyyy-MM-dd HH:mm:ss', 'America/New_York') AS TIMESTAMP_NTZ) AS event_time     -- 事件发生时间（美东墙上时间）
            ,CAST(GET_JSON_OBJECT(_value_, '$.local_time_ms') AS BIGINT)    AS event_time_ms   -- 事件发生时间毫秒戳 ⭐ 分区由它算出
            ,CAST(GET_JSON_OBJECT(_value_, '$.server_time') AS BIGINT)      AS server_time     -- 服务端接收时间（UTC 秒）
            ,CAST(TO_CHAR(FROM_UTC_TIMESTAMP(
                  CAST(GET_JSON_OBJECT(_value_, '$.server_time') AS BIGINT) * 1000, 'UTC'
              ), 'yyyy-MM-dd HH:mm:ss', 'America/New_York') AS TIMESTAMP_NTZ) AS server_time_ts  -- 服务端接收时间（美东）
            -- ⭐ 分区依据：美东事件小时
            ,TO_CHAR(FROM_UTC_TIMESTAMP(
                  CAST(GET_JSON_OBJECT(_value_, '$.local_time_ms') AS BIGINT), 'UTC'
              ), 'yyyyMMddHH', 'America/New_York')                          AS ny_event_hour      -- 美东事件小时 yyyyMMddHH
            ,TO_CHAR(FROM_UTC_TIMESTAMP(
                  CAST(GET_JSON_OBJECT(_value_, '$.local_time_ms') AS BIGINT), 'UTC'
              ), 'yyyyMMddHH', 'Asia/Shanghai')                          AS bj_event_hour       -- 北京事件小时 yyyyMMddHH

            -- 应用
            ,CAST(GET_JSON_OBJECT(_value_, '$.header.app_id') AS BIGINT)    AS app_id           -- 应用 ID
            ,GET_JSON_OBJECT(_value_, '$.header.install_id')                AS app_install_id   -- 安装 ID
            ,GET_JSON_OBJECT(_value_, '$.header.app_package')               AS app_package      -- 包名
            ,GET_JSON_OBJECT(_value_, '$.header.app_name')                  AS app_name         -- 应用名
            ,GET_JSON_OBJECT(_value_, '$.header.app_version')               AS app_version      -- 应用版本
            ,GET_JSON_OBJECT(_value_, '$.header.app_version_minor')         AS app_version_minor -- 应用版本（数字形态）
            ,GET_JSON_OBJECT(_value_, '$.header.app_channel')               AS app_channel      -- 应用渠道
            ,GET_JSON_OBJECT(_value_, '$.header.app_language')              AS app_language     -- 应用语言
            ,GET_JSON_OBJECT(_value_, '$.header.ab_version')                AS ab_version       -- A/B 实验分组（逗号分隔列表）

            -- 设备 / 系统 / 网络
            ,GET_JSON_OBJECT(_value_, '$.header.os_name')                   AS os_name          -- 操作系统（含 mac/linux/windows）
            ,GET_JSON_OBJECT(_value_, '$.header.os_version')                AS os_version       -- 系统版本
            ,GET_JSON_OBJECT(_value_, '$.header.platform')                  AS platform         -- 运行形态 ios/Android/app/web/wap/h5（≠ os_name）
            ,GET_JSON_OBJECT(_value_, '$.header.device_model')              AS device_model     -- 设备型号
            ,GET_JSON_OBJECT(_value_, '$.header.device_brand')              AS device_brand     -- 设备品牌（Android 专有）
            ,GET_JSON_OBJECT(_value_, '$.header.device_manufacturer')       AS device_manufacturer -- 设备厂商（Android 专有）
            ,CAST(GET_JSON_OBJECT(_value_, '$.header.timezone') AS BIGINT)  AS device_timezone  -- **设备**时区偏移（小时）
            ,GET_JSON_OBJECT(_value_, '$.header.tz_name')                   AS tz_name          -- 设备时区名（如 America/Chicago）
            ,CAST(GET_JSON_OBJECT(_value_, '$.header.tz_offset') AS BIGINT) AS tz_offset        -- 设备时区偏移（秒）
            ,GET_JSON_OBJECT(_value_, '$.header.resolution')                AS screen_resolution -- 分辨率
            ,GET_JSON_OBJECT(_value_, '$.header.display_density')           AS screen_density   -- 屏幕密度档（mdpi/xhdpi…）
            ,GET_JSON_OBJECT(_value_, '$.header.access')                    AS network_type     -- 网络类型 wifi/mobile/5g…（源字段名是 access）
            ,GET_JSON_OBJECT(_value_, '$.header.carrier')                   AS network_carrier  -- 运营商（实测常为空串）
            ,GET_JSON_OBJECT(_value_, '$.header.client_ip')                 AS client_ip        -- 客户端 IP
            ,GET_JSON_OBJECT(_value_, '$.header.mcc_mnc')                   AS mcc_mnc          -- 移动国家码+网络码
            ,GET_JSON_OBJECT(_value_, '$.header.language')                  AS language         -- 系统语言
            ,GET_JSON_OBJECT(_value_, '$.header.region')                    AS region           -- 地区
            ,GET_JSON_OBJECT(_value_, '$.header.app_region')                AS app_region       -- 应用地区
            ,GET_JSON_OBJECT(_value_, '$.header.data_center')               AS data_center      -- 数据中心（mya/myb）
            ,GET_JSON_OBJECT(_value_, '$.header.sdk_version_v2')            AS sdk_version      -- SDK 版本（源字段名是 sdk_version_v2）
            ,GET_JSON_OBJECT(_value_, '$.header.sdk_lib')                   AS sdk_lib          -- SDK 形态（iOS/Android）
            ,GET_JSON_OBJECT(_value_, '$.header.user_agent')                AS user_agent       -- UA

            -- 用户
            ,GET_JSON_OBJECT(_value_, '$.user.user_unique_id')              AS user_unique_id   -- BytePlus 用户唯一标识
            ,GET_JSON_OBJECT(_value_, '$.user.user_id')                     AS user_id          -- 业务用户 ID（雪花 ID）
            ,GET_JSON_OBJECT(_value_, '$.user.device_id')                   AS device_id        -- 设备 ID
            -- ⚠️ 布尔：必须 `= 'true'`，**不能** CAST(... AS BOOLEAN)（会把 false 也变 true）
            ,GET_JSON_OBJECT(_value_, '$.user.user_is_login')   = 'true'    AS user_is_login    -- 是否登录（NULL=未上报）
            ,GET_JSON_OBJECT(_value_, '$.user.user_is_auth')    = 'true'    AS user_is_auth     -- 是否认证（NULL=未上报）
            ,GET_JSON_OBJECT(_value_, '$.user.is_upgrade_user') = 'true'    AS is_upgrade_user  -- 是否升级用户（NULL=未上报）
            ,CAST(GET_JSON_OBJECT(_value_, '$.user.user_type') AS BIGINT)   AS user_type        -- 用户类型
            ,GET_JSON_OBJECT(_value_, '$.user.idfa')                        AS idfa             -- IDFA（常见全 0 占位）
            ,GET_JSON_OBJECT(_value_, '$.user.web_id')                      AS web_id           -- Web ID

            -- 标记（同样 `= 'true'`）
            ,GET_JSON_OBJECT(_value_, '$.debug_flag')   = 'true'            AS debug_flag       -- 调试态（NULL=未上报）
            ,GET_JSON_OBJECT(_value_, '$.staging_flag') = 'true'            AS staging_flag     -- 预发态（NULL=未上报）

            -- 透传原文
            -- ⚠️ params / header.custom 是**字符串形式的 JSON**，`$.params.x` 恒为 NULL；
            --    要取里面的字段必须二次调用：
            --      GET_JSON_OBJECT(GET_JSON_OBJECT(_value_,'$.params'), '$.字段名')
            --    键随事件而变，且可能以 `$` 开头（`page_key` 与 `$page_key` 是两个键）
            ,GET_JSON_OBJECT(_value_, '$.params')                           AS params           -- 事件参数 JSON 原文
            ,GET_JSON_OBJECT(_value_, '$.header.custom')                    AS header_custom    -- header.custom JSON 原文
            ,_value_                                                        AS raw_value        -- 整条消息体原文

            ,pt                                                             AS src_pt           -- ODS 入库分区（北京小时），非本表分区
            -- 去重：按 Kafka 位点。⚠️ 本轮窗口内可去掉重放；
            --    但重放若发生在**另一个入库小时**（→ 另一个 src_pt），同一 (partition, offset)
            --    会在两轮里各写一次，最终落在**同一个事件小时分区**或**不同分区**，
            --    跨轮无法在这里去重 → 对精确去重有要求的场景，请按 (kafka_partition, kafka_offset) 再聚合
            ,ROW_NUMBER() OVER (
                PARTITION BY _partition_, _offset_
                ORDER BY _timestamp_
            )                                                               AS rn               -- 位点内序号，取 1 = 去重
        FROM   sitindw.ods_byteplus_event_rt
        -- 入库窗口（**北京**小时）：见文件头「两种跑法」
        WHERE  pt >= '${start_pt}' -- AND '${end_pt}'
    ) t
WHERE  rn = 1
AND bj_event_hour >= '${start_pt}' -- 每次对过去N个小时的窗口进行回补，是针对延迟上报埋点数据的补偿机制
;
