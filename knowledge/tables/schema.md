# 表结构

由 `python -m src.sync_schema --source odps` 从 MaxCompute 元数据生成，共 21 张表。**不要手工编辑**——改注释请改数仓，然后重新同步。

## DIM（6 张）

### `dim_byteplus_user_profile_df`

BytePlus 用户画像展开

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `app_id` | BIGINT | BytePlus 应用 ID（21 个应用；当前 pt 内每行都有值） |
| `ssid` | STRING | 用户统计口径 ID（DataFinder 默认用户标识；实测本表内唯一，= 分组粒度） |
| `user_unique_id` | STRING | 用户唯一标识（可空 9.75% = 匿名用户；与 ssid 1:1） |
| `device_id` | BIGINT | 设备 ID（非键：一个用户可能跨设备） |
| `uid` | STRING | 应用侧账号 ID（profile.uid，20 个应用）；⚠️ 实测 **≠ user_unique_id**（67.6 万行不等），别混用 |
| `user_name` | STRING | 昵称（profile.user_name，20 个应用，PII，勿外发）；**未做哨兵过滤**（自由文本，盲滤会删真昵称） |
| `client_ip` | STRING | 最近客户端 IP（profile.last_client_ip，PII，勿外发） |
| `first_event_ts` | BIGINT | 首次事件时间，**秒**（profile.first_event_ts）；2147483647(=2^31-1) 与非法值已置 NULL |
| `first_event_time` | STRING | 首次事件时间（美东 yyyy-MM-dd HH:mi:ss），由 first_event_ts×1000 换算 |
| `last_active_ts` | BIGINT | 最近活跃时间，**毫秒**（profile.last_active_date）；0 与非法值已置 NULL |
| `last_active_time` | STRING | 最近活跃时间（美东 yyyy-MM-dd HH:mi:ss） |
| `last_active_date` | STRING | 最近活跃日期（美东 yyyy-MM-dd），按天分析用 |
| `update_ts` | BIGINT | 画像更新时间，**毫秒**（ODS.update_ts）；每次属性更新都会变 |
| `update_time` | STRING | 画像更新时间（美东 yyyy-MM-dd HH:mi:ss） |
| `os_name` | STRING | 操作系统，已归一为小写（profile.last_os_name）：ios/android/windows/linux/mac/unknown |
| `os_version` | STRING | 系统版本（profile.last_os_version） |
| `platform` | STRING | 平台，已归一为小写（profile.last_platform）：ios/android/wap/app/web/h5（源值 ios/Android 大小写不一） |
| `sdk_lib` | STRING | 埋点 SDK 宿主（profile.last_sdk_lib）：ios/android 等 |
| `sdk_version` | STRING | 埋点 SDK 版本（profile.last_sdk_version） |
| `device_brand` | STRING | 设备品牌，已归一为小写（profile.last_device_brand，如 apple） |
| `device_model` | STRING | 设备机型（profile.last_device_model，如 iphone13,3） |
| `resolution` | STRING | 屏幕分辨率（profile.last_resolution，形如 1170*2532） |
| `network_type` | STRING | 网络类型（profile.last_network_type）：wifi/mobile/5g/4g/3g/2g/unknown |
| `network_carrier` | STRING | 运营商（profile.last_network_carrier；大量为 unknown） |
| `country_id` | STRING | 国家码 = **GeoNames 数字码**（profile.last_loc_country_id，⚠️ 未翻译原码）：6252001=美国, 2635167=英国… 完整码表未收录；已只保留正整数（滤掉字面量 null 与负数码） |
| `province_id` | STRING | 省/州 GeoNames 码（profile.last_loc_province_id，未翻译）；已只保留正整数（源含 null/-1/-2/-3） |
| `city_id` | STRING | 城市 GeoNames 码（profile.last_loc_city_id，未翻译）；已只保留正整数（⚠️ 源里 38.93% 是字面量 null） |
| `region` | STRING | 国家/地区二字码（profile.last_region）：US/CN/GB/FR… |
| `app_region` | STRING | 应用侧地区码（profile.last_app_region） |
| `language` | STRING | 语言原始值（profile.last_language）：en/en-us/es/pt/zh/zh-cn… 共 433 种（含区域变体） |
| `language_main` | STRING | 主语言（由 language 取 "-" 前并小写）：en-us→en；做语言分组建议用它 |
| `app_language` | STRING | 应用内语言（profile.last_app_language） |
| `is_us` | BOOLEAN | 是否美国（country_id=6252001）；与日活画像口径同一判据。⚠️ **三态**：TRUE=美国 / FALSE=非美国 / NULL=画像缺国家（10.9%）→ 要区分「未知」时用 is_us IS NOT NULL |
| `is_us_en` | BOOLEAN | 是否「美国+英语」（country_id=6252001 AND language=en）；**对齐日活口径**，注意 en-us 不算。⚠️ 同 is_us，缺国家时为 NULL |
| `timezone` | BIGINT | 时区偏移小时（profile.last_timezone，如 -5/-4/+8） |
| `tz_name` | STRING | IANA 时区名（profile.last_tz_name，如 America/New_York） |
| `app_channel` | STRING | 安装渠道（profile.last_app_channel）：app store/android/nalo_android/…（含 unknown） |
| `package` | STRING | 埋点上报的包名（profile.last_package） |
| `app_package` | STRING | 应用最新包名（profile.last_app_package） |
| `app_version` | STRING | 应用最新版本（profile.last_app_version） |
| `app_version_minor` | STRING | 应用次版本号（profile.last_app_version_minor，覆盖率 41.6%/13 个应用） |
| `app_version_profile` | STRING | 画像里的版本（profile.version，20 个应用；与 last_app_version 可能不同源） |
| `ab_version` | STRING | 命中的 AB 实验 ID 列表（profile.last_ab_version，**逗号分隔**，非单值，勿当维度直接 group by） |
| `browser` | STRING | 浏览器（profile.last_browser）⚠️ 实测**恒为 unknown**（1 个取值），暂无分析价值 |
| `browser_version` | STRING | 浏览器版本（profile.last_browser_version）⚠️ 实测**恒为 unknown** |
| `presence_app_name` | STRING | 产品线名（profile.presence_app_name，如 haven；13 个应用） |
| `is_registered` | BOOLEAN | 是否已注册（profile.is_registered，20 个应用） |
| `is_invited` | BOOLEAN | 是否被邀请（profile.is_invited，20 个应用；实测只有 false） |
| `is_vip` | BOOLEAN | 是否 VIP（profile.is_vip，14 个应用） |
| `is_paid` | BOOLEAN | 是否付费（profile.is_paid，10 个应用） |
| `is_recharge` | BOOLEAN | 是否充值过（profile.is_recharge，10 个应用） |
| `is_humans_available` | BOOLEAN | 是否有真人可聊（profile.is_humans_available，11 个应用） |
| `is_notification_enabled` | BOOLEAN | 是否开启通知（profile.is_notification_enabled，11 个应用） |
| `enable_notification_permission` | BOOLEAN | 通知权限是否授予（profile.enable_notification_permission，11 个应用；与上一列语义不同） |
| `is_newui` | BOOLEAN | 是否新 UI（profile.is_newui，9 个应用） |
| `is_old` | BOOLEAN | 是否老用户（profile.is_old，9 个应用） |
| `use_rec_bot` | BOOLEAN | 是否用推荐机器人（profile.useRecBot，9 个应用） |
| `in_rv` | BOOLEAN | 是否在 RV 实验里（profile.inRV，10 个应用；实测只有 false） |
| `sandbox_payment` | BOOLEAN | 是否沙箱支付（profile.sandbox_payment，10 个应用；test 流量识别用） |
| `is_fraud` | BOOLEAN | 是否欺诈（profile.is_fraud，**仅 2 个应用**；源值混有垃圾 "AIPrison.isFraudKey" 53,376 行 → 已置 NULL） |
| `organic` | STRING | 归因来源（profile.organic）：Organic/Non-organic/official（10 个应用） |
| `media_source` | STRING | 媒体渠道（profile.media_source）：Facebook Ads/tiktokglobal_int/googleadwords_int/restricted…（10 个应用） |
| `campaign` | STRING | 投放计划名（profile.campaign，14 个应用；自由文本，含中文，非维度）；已滤字面量 <null> |
| `information_completion` | STRING | 资料完善度（profile.information_completion，形如 "36%"，10 个应用；STRING 不是数值） |
| `race` | STRING | 种族，已归一为小写（profile.race）：white/black/brown/asian/hispanic/unrecognized（9 个应用） |
| `user_gender` | STRING | 性别 · DataFinder 属性（20 个应用），已归一（profile.user_gender）：male/female/non_binary/others→NULL（源 16 种：大小写不一、空串、数字码 1/2/3、nonbinary/non_binary/NON_BINARY） |
| `gender` | STRING | 性别 · 应用业务字段，已归一（profile.gender，11 个应用）：male/female/non_binary/others→NULL；⚠️ 与 user_gender 不同源，别混用 |
| `user_age` | BIGINT | 年龄（profile.user_age，20 个应用）：已清洗，仅保留 1~100；实测脏值 ≤0 与 >100 共 42.3 万行已置 NULL |
| `user_device_id` | STRING | 设备唯一标识（profile.user_device_id，11 个应用；PII，勿外发） |
| `current_token` | BIGINT | 当前代币/次数余额（profile.current_token，20 个应用；源类型混 str/int，已统一为 BIGINT） |
| `sus_bot` | BIGINT | 疑似机器人风险分（profile.sus_bot，10 个应用；0 = 无风险） |
| `facescore` | BIGINT | 颜值分（profile.facescore，9 个应用） |
| `profile` | STRING | 画像 JSON 原文（未展开的 102 个长尾键都在此；要补字段不必回 ODS 重取） |
| `pt` | STRING | 快照日期，格式 yyyyMMdd（与 ODS 同口径，UTC0） |

### `dim_pub_app_df`

appid映射维表全量快照

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `app_id` | BIGINT | app_id |
| `app_name` | STRING | app_name |
| `platform` | STRING | ios/android |
| `pt` | STRING | 快照日期，yyyyMMdd |

### `dim_trade_fee_rate_df`

商业化抽成费率全量快照

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `channel` | STRING | 支付渠道：apple pay、google pay、waffo、onerway、payer_max、clink 等 |
| `rate` | DECIMAL(10,4) | 抽成费率，如 0.30 = 30%；填 0 表示不抽成；null 表示费率待定 |
| `pt` | STRING | 快照日期，yyyyMMdd |

### `dim_trade_product_price_df`

商品价格全量快照

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `product_id` | STRING | 商品 ID |
| `price_usd` | DECIMAL(10,2) | 配置价格，美元 |
| `product_type` | STRING | SUBSCRIPTION 订阅，COIN 金币 |
| `pt` | STRING | 快照日期，yyyyMMdd |

### `dim_ug_promotion_detail_df`

增长投放账号维表

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `channel` | STRING | 投放渠道：Facebook / Google / TikTok |
| `ad_id` | STRING | 广告ID |
| `ad_name` | STRING | 广告名称 |
| `account_id` | STRING | 账号ID |
| `account_name` | STRING | 账号名称 |
| `campaign_id` | STRING | 投放计划ID |
| `campaign_name` | STRING | 投放计划名称 |
| `adset_id` | STRING | 广告组ID |
| `adset_name` | STRING | 广告组名称 |
| `promoted_app_id` | STRING | ⚠️ 缺注释 |
| `app_package` | STRING | 应用包名 |
| `app_store` | STRING | 应用市场 |
| `app_store_url` | STRING | 应用市场链接 |
| `pt` | STRING | ⚠️ 缺注释 |

> ⚠️ 有 2 个字段没有注释，模型只能靠猜。字段注释是取数 agent 的能力上限，建议回数仓补齐。

### `dim_user_info_df`

用户信息全量快照维表

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户 ID |
| `username` | STRING | 用户名 |
| `nickname` | STRING | 昵称 |
| `gender` | STRING | 性别名称；0、NULL=unknown；1=male，2=female，3=non_binary；未识别码=unknown |
| `age` | BIGINT | 年龄 |
| `birthday` | STRING | 生日；NULL 或空串=unknown |
| `race` | STRING | 种族名称；0、NULL=unknown；1=white，2=black，3=hispanic，4=asian，5=non_black，6=brown；未识别码=unknown |
| `app_name` | STRING | 所属 App 名称；通过 dim_pub_app_df 维表映射；无匹配=unknown |
| `platform` | STRING | 客户端平台名称；0、NULL=unknown；1=ios，2=android，3=pc；未识别码=unknown |
| `cai_user_type` | STRING | 用户类型名称；0、NULL=unknown；1=user，2=cai_bot，3=digital_human，4=user_fake；未识别码=unknown |
| `regulation_status` | STRING | 账号状态名称；NULL=unknown；0=active，1=kgroup，2=banned，3=admin，4=collaborator，5=suspended，6=reported；未识别码=unknown |
| `locale` | STRING | 语言代码；NULL=unknown；0=en，1=es，2=de，3=id，4=fil，5=it，6=fr，7=pt，8=in；未识别码=unknown |
| `pending` | BOOLEAN | 资料待完善标识：true=占位用户，false=已完善资料 |
| `user_source` | STRING | 注册或归因来源 |
| `apps_flyer_id` | STRING | AppsFlyer 用户 ID |
| `ref_code` | STRING | 推荐码 |
| `phone_number` | STRING | 手机号码 |
| `email` | STRING | 邮箱 |
| `ins_id` | STRING | Instagram ID |
| `ins_avatar` | STRING | Instagram 头像 |
| `country` | STRING | 国家；无地区记录=unknown |
| `region` | STRING | 地区；无地区记录=unknown |
| `province` | STRING | 省或州；无地区记录=unknown |
| `city` | STRING | 城市；无地区记录=unknown |
| `zip_code` | STRING | 邮政编码 |
| `preferred_location` | STRING | 偏好城市和省州 |
| `longitude` | STRING | 经度 |
| `latitude` | STRING | 纬度 |
| `ip` | STRING | IP 地址；无地区记录=unknown |
| `face_score` | STRING | 颜值分；NULL 或源值 0=unknown |
| `sexual_score` | STRING | 性吸引力分数；NULL 或源值 0=unknown |
| `condition` | STRING | 状态分；NULL 或源值 0=unknown |
| `sus_bot` | STRING | 疑似机器人风险分；NULL 或源值 0=unknown |
| `height` | STRING | 身高；NULL 或 0=unknown |
| `is_face_verified` | BOOLEAN | 是否通过人脸验证 |
| `is_pwa_video_verify` | BOOLEAN | 是否通过 PWA 视频验证 |
| `profession` | STRING | 职业 |
| `education` | STRING | 教育信息 |
| `bio` | STRING | 个人简介 |
| `avatar_id` | STRING | 头像 ID |
| `profile_image` | STRING | 主页图片 |
| `custom_avatar` | STRING | 自定义头像 |
| `review_custom_avatar` | STRING | 待审核自定义头像 |
| `selfie` | STRING | 自拍图片 |
| `beautified_avatar` | STRING | 美化头像 |
| `avatar_desc` | STRING | 头像描述 |
| `photo_style` | STRING | 照片风格 |
| `photo_describe` | STRING | 照片描述 |
| `emoji_avatar` | STRING | Emoji 头像 |
| `emoji_avatar_grey` | STRING | 灰色或休眠状态 Emoji 头像 |
| `emoji_avatar_work` | STRING | 工作状态 Emoji 头像 |
| `created_at` | STRING | 注册时间；格式 yyyy-MM-dd HH:mm:ss |
| `updated_at` | STRING | 用户更新时间；格式 yyyy-MM-dd HH:mm:ss |
| `deleted_at` | STRING | 用户删除时间；NULL 表示未删除，格式 yyyy-MM-dd HH:mm:ss |
| `last_visit_time` | STRING | 最近访问时间；源字段为 timestamp，格式 yyyy-MM-dd HH:mm:ss；无操作记录或源值 NULL 时保留 NULL，美东时间 |
| `pt` | STRING | 快照日期，格式 yyyyMMdd |

## DWD（11 张）

### `dwd_appsflyer_event_di`

AffsFlyer回传埋点明细数据

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `id` | BIGINT | ⚠️ 缺注释 |
| `source` | STRING | 广告渠道 |
| `app_id` | STRING | ⚠️ 缺注释 |
| `event_name` | STRING | 事件名称 |
| `push_time` | STRING | 事件推送时间(美东时间) |
| `revenue` | DECIMAL(38,18) | 付费金额 |
| `currency` | STRING | 货币 |
| `campaign` | STRING | 投放计划名称 |
| `media_source` | STRING | 媒体渠道 |
| `ad_id` | STRING | 广告ID |
| `adset` | STRING | 广告组名称 |
| `country` | STRING | 国家 |
| `device_id` | STRING | 设备ID |
| `install_time` | STRING | 安装时间（美东时间） |
| `is_retargeting` | BIGINT | 是否重定向 |
| `payload` | STRING | 自定义参数(json格式) |
| `user_id` | BIGINT | 用户ID |
| `adset_id` | STRING | 广告组ID |
| `event_time` | STRING | 事件时间（美东时间） |
| `pt` | STRING | 事件推送日期(美东时间) |

> ⚠️ 有 2 个字段没有注释，模型只能靠猜。字段注释是取数 agent 的能力上限，建议回数仓补齐。

### `dwd_byteplus_event_hi`

BytePlus 埋点实时明细（公共字段解析）；分区 = 美东事件小时 yyyyMMddHH

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `kafka_partition` | BIGINT | Kafka 分区号（源 ODS._partition_） |
| `kafka_offset` | BIGINT | 分区内偏移量（源 ODS._offset_）；(kafka_partition,kafka_offset) 唯一，去重/回溯用 |
| `ingest_ms` | BIGINT | 入库时间戳，毫秒（源 ODS._timestamp_，北京时钟） |
| `trace_id` | STRING | 链路追踪 ID（header.trace_id） |
| `log_type` | STRING | 日志类型：mario_event=客户端埋点事件 / server=服务端上报 / launch / terminate |
| `event` | STRING | 事件名（源 event_name；沿用批量表 ods_byteplus_origin_event_di 的列名） |
| `event_id` | STRING | 事件 ID（源为 uint64，含 2^64-1 哨兵 → 必须 STRING） |
| `seq_id` | BIGINT | 客户端事件序号（源 seq_id） |
| `rnd` | STRING | 事件去重串（源 rnd，实测 ne0011 / pb0000） |
| `session_id` | STRING | 会话 ID（**可空**；注意 ≠ ssid） |
| `ssid` | STRING | 用户统计口径 ID |
| `event_time` | TIMESTAMP_NTZ | 客户端事件发生时间（**美东墙上时间**，DST 自适应；NTZ=不带时区，值即美东显示值） |
| `event_time_ms` | BIGINT | 客户端事件发生时间，毫秒时间戳（源 local_time_ms）—— pt 由它算出 |
| `server_time` | BIGINT | 服务端接收时间，UTC 秒（源 server_time） |
| `server_time_ts` | TIMESTAMP_NTZ | 服务端接收时间（**美东墙上时间**） |
| `ingest_lag_ms` | BIGINT | 入库延迟 = ingest_ms - event_time_ms |
| `app_id` | BIGINT | BytePlus 应用 ID（header.app_id，与 metadata/apps 同源） |
| `app_install_id` | STRING | 安装 ID（header.install_id） |
| `app_package` | STRING | 包名（header.app_package） |
| `app_name` | STRING | 应用名（header.app_name） |
| `app_version` | STRING | 应用版本（header.app_version） |
| `app_version_minor` | STRING | 应用版本（数字形态，header.app_version_minor；实测可能为空串） |
| `app_channel` | STRING | 应用渠道（header.app_channel） |
| `app_language` | STRING | 应用语言（header.app_language） |
| `ab_version` | STRING | A/B 实验分组（header.ab_version）—— **逗号分隔的实验 ID 列表** |
| `os_name` | STRING | 操作系统（header.os_name）—— 含 mac/linux/windows |
| `os_version` | STRING | 系统版本（header.os_version） |
| `platform` | STRING | 运行形态（header.platform）：ios/Android/app/web/wap/h5 —— **与 os_name 语义不同** |
| `device_model` | STRING | 设备型号（header.device_model） |
| `device_brand` | STRING | 设备品牌（header.device_brand，Android 专有） |
| `device_manufacturer` | STRING | 设备厂商（header.device_manufacturer，Android 专有） |
| `device_timezone` | BIGINT | **设备所在**时区偏移（小时，header.timezone）—— ≠ 本表分区的美东时区 |
| `tz_name` | STRING | 设备时区名（header.tz_name，如 America/Chicago） |
| `tz_offset` | BIGINT | 设备时区偏移（秒，header.tz_offset） |
| `screen_resolution` | STRING | 分辨率（header.resolution） |
| `screen_density` | STRING | 屏幕密度档（header.display_density） |
| `network_type` | STRING | 网络类型（header.access：wifi/mobile/5g…） |
| `network_carrier` | STRING | 运营商（header.carrier；实测常为空串） |
| `client_ip` | STRING | 客户端 IP（header.client_ip） |
| `mcc_mnc` | STRING | 移动国家码+网络码（header.mcc_mnc） |
| `language` | STRING | 系统语言（header.language） |
| `region` | STRING | 地区（header.region） |
| `app_region` | STRING | 应用地区（header.app_region） |
| `data_center` | STRING | 数据中心（header.data_center，如 mya/myb） |
| `sdk_version` | STRING | SDK 版本（header.sdk_version_v2） |
| `sdk_lib` | STRING | SDK 形态（header.sdk_lib） |
| `user_agent` | STRING | UA（header.user_agent） |
| `user_unique_id` | STRING | 登录用户 ID |
| `user_id` | STRING | 业务用户 ID（user.user_id，雪花 ID） |
| `device_id` | STRING | 设备 ID（user.device_id） |
| `user_is_login` | BOOLEAN | 是否登录（user.user_is_login）；⚠️ NULL = 未上报，≠ false |
| `user_is_auth` | BOOLEAN | 是否认证（user.user_is_auth） |
| `is_upgrade_user` | BOOLEAN | 是否升级用户（user.is_upgrade_user） |
| `user_type` | BIGINT | 用户类型（user.user_type） |
| `idfa` | STRING | IDFA（user.idfa；实测常见全 0 占位） |
| `web_id` | STRING | Web ID（user.web_id） |
| `debug_flag` | BOOLEAN | 调试态（debug_flag）；⚠️ NULL = 未上报，≠ false |
| `staging_flag` | BOOLEAN | 预发态（staging_flag） |
| `params` | STRING | 事件参数 JSON 原文（键随事件而变，且可能以 $ 开头） |
| `header_custom` | STRING | header.custom JSON 原文（含 bd_did / register_time / pwa_url 等私有字段） |
| `raw_value` | STRING | 整条消息体原文（= ODS._value_） |
| `pt` | STRING | 美东事件小时 yyyyMMddHH（America/New_York，DST 自适应） |

### `dwd_currency_flow_di`

货币流水表

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `id` | BIGINT | 流水 ID |
| `from_user_id` | BIGINT | 支出用户 ID |
| `to_user_id` | BIGINT | 收入用户 ID |
| `type` | STRING | 货币变更类型 |
| `op_type` | TINYINT | 操作类型：1=增加，2=减少 |
| `coin_value` | BIGINT | 金币变动数量 |
| `left_coin` | BIGINT | 金币余额 |
| `ext` | STRING | 扩展信息 |
| `created_at` | STRING | 创建时间（源值），格式 yyyy-MM-dd HH:mm:ss |
| `pt` | STRING | 源日期，格式 yyyyMMdd |

### `dwd_social_call_di`

DWD 社交域用户通话订单明细表，一条通话订单一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `id` | BIGINT | 通话订单 ID，业务主键 |
| `male_user_id` | BIGINT | 男方用户 ID，发起或付费方，同时作为用户归属关联键 |
| `female_user_id` | BIGINT | 女方用户 ID，被叫或收益方 |
| `create_user_id` | BIGINT | 发起方用户 ID，来源 create_user_id；允许为空，不作为 App 归属键 |
| `app_name` | STRING | 男方用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；无匹配为 unknown |
| `order_type` | STRING | 通话类型：VIDEO_CALL 真人视频通话；MOCK_VIDEO 模拟或数字人视频通话 |
| `status` | STRING | 订单状态：PAID 已接通并计费；INIT 已发起未接通；MISS_CALL 未接或漏接 |
| `reason_type` | STRING | 结束或未接原因：NORMAL、NORMAL_MALE_HANG_UP、TIM_CALLBACK_FINISH、MALE_CANCEL_WITHIN_5S、MALE_CANCEL_TIMEOUT_5S、FEMALE_BUSY、FEMALE_NO_RESPONSE、FEMALE_NO_RESPONSE_BACKEND、FEMALE_CALL_REJECT、INIT_FEMALE_CANCEL、INIT_MALE_CANCEL；INIT 未接通时为空 |
| `call_duration` | BIGINT | 总通话时长，单位秒；免费时长不额外叠加；源值为空时输出 0；异常值 -1 保留 |
| `free_call_duration` | BIGINT | 免费额度，单位秒；先抵扣后计费 |
| `amount` | DECIMAL(19,4) | 女方实际收入，单位美元；约等于 price 乘以计费分钟数；免费窗口内为 0 |
| `price` | DECIMAL(19,4) | 每分钟单价，单位美元；计费分钟按总通话时长扣除免费额度后计算 |
| `call_order_rank` | BIGINT | 下单时女方视频质量等级快照，取值 0-5；底表字段可空，业务取不到时通常写 0 |
| `created_at` | STRING | 通话发起时间，源值格式 yyyy-MM-dd HH:mi:ss |
| `updated_at` | STRING | 通话记录更新时间，源值格式 yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 业务日期，格式 yyyyMMdd |

### `dwd_trade_aliyun_bill_di`

阿里云实例账单明细

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `billing_cycle` | STRING | 账期，yyyy-MM |
| `billing_time` | STRING | 账单日期，yyyy-MM-dd |
| `product_code` | STRING | 产品代码 |
| `product_name` | STRING | 产品名称（已清洗特殊空格） |
| `product_detail` | STRING | 产品明细 |
| `product_type` | STRING | 产品类型 |
| `commodity_code` | STRING | 商品代码 |
| `pip_code` | STRING | 计费产品代码 |
| `subscription_type` | STRING | 订阅类型：Subscription/PayAsYouGo |
| `item_type` | STRING | 账单类型：SubscriptionOrder/PayAsYouGoBill/Refund/Adjustment/WipeZero |
| `billing_item` | STRING | 计费项 |
| `billing_type` | STRING | 计费类型 |
| `instance_id` | STRING | 实例ID |
| `instance_spec` | STRING | 实例规格 |
| `instance_config` | STRING | 实例配置 |
| `instance_nick_name` | STRING | 实例昵称 |
| `region` | STRING | 地域 |
| `zone` | STRING | 可用区 |
| `internet_ip` | STRING | 公网IP |
| `intranet_ip` | STRING | 私网IP |
| `resource_group` | STRING | 资源组 |
| `cost_unit` | STRING | 财务单元（未分配时为 Not Allocated） |
| `tag` | STRING | 标签 |
| `account_id` | STRING | 账号ID |
| `currency` | STRING | 币种 |
| `list_price` | DECIMAL(19,4) | 单价 |
| `list_price_unit` | STRING | 单价单位 |
| `pretax_gross_amount` | DECIMAL(19,4) | 官网价 |
| `discount_amount` | DECIMAL(19,4) | 优惠金额 |
| `coupon_amount` | DECIMAL(19,4) | 优惠券抵扣金额 |
| `resource_package_amount` | DECIMAL(19,4) | 资源包抵扣金额 |
| `pretax_amount` | DECIMAL(19,4) | 应付金额 |
| `usage` | STRING | 用量 |
| `usage_unit` | STRING | 用量单位 |
| `service_period` | STRING | 服务周期 |
| `service_period_unit` | STRING | 服务周期单位 |
| `source_account` | STRING | 来源账号（配置里的 name，多账号时区分归属） |
| `pt` | STRING | 数据日期，yyyyMMdd |

### `dwd_trade_clink_settlement_di`

Clink 结算明细：逐笔交易（含渠道费、净结算额），按交易日期（美东）分区

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `tenant_name` | STRING | 租户名（源 Tenant name） |
| `merchant_name` | STRING | 商户名（源 Merchant name） |
| `merchant_id` | STRING | 商户 ID（源 Merchant ID） |
| `transaction_type` | STRING | 交易类型：payment 支付、refund 退款、dispute 拒付（渠道原值） |
| `order_id` | STRING | Clink 订单号（源 Order ID） |
| `txn_id` | STRING | 渠道交易号（源 Txn ID，可能为空） |
| `merchant_reference` | STRING | 商户侧参考号（源 Merchant reference） |
| `pay_method` | STRING | 支付方式：APPLEPAY、CARD、CASHAPP 等（源 Payment method） |
| `created_time` | STRING | 交易创建时间（UTC，源 Created time），原样保留 |
| `created_time_et` | STRING | 交易创建时间（美东），由 UTC 换算，yyyy-MM-dd HH:mm:ss |
| `settlement_time` | STRING | 结算时间（源 Settlement time，可能为空） |
| `transaction_amount` | DECIMAL(19,10) | 交易金额（交易币种） |
| `transaction_currency` | STRING | 交易币种（源 Transaction currency） |
| `payment_amount` | DECIMAL(19,10) | 支付金额（支付币种） |
| `payment_currency` | STRING | 支付币种（源 Payment currency） |
| `settlement_currency` | STRING | 结算币种（源 Settlement currency） |
| `exchange_rate` | STRING | 汇率（源 Exchange rate，原样保留，可能为空） |
| `settlement_amount` | DECIMAL(19,10) | 结算金额（结算币种） |
| `fee_amount` | DECIMAL(19,10) | 渠道费（负数=向商户收取） |
| `deposit_amount` | DECIMAL(19,10) | 保证金/预扣款（负数=扣） |
| `tax_settlement_amount` | DECIMAL(19,10) | 税费结算额（结算币种） |
| `net_settlement_amount` | DECIMAL(19,10) | 净结算额 |
| `tax_amount` | DECIMAL(19,10) | 税额 |
| `tax_currency` | STRING | 税币种（源 Tax currency） |
| `tax_exchange_rate` | STRING | 税汇率（源 Tax exchange rate，原样保留） |
| `payout_batch_number` | STRING | 打款批次号（源 Payout batch number） |
| `description` | STRING | 备注（源 Description） |
| `pt` | STRING | 交易日期（美东），yyyyMMdd |

### `dwd_trade_onerway_settlement_di`

Onerway 结算明细：按结算批次展开的逐笔交易，含各项费用与结算净额

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `settlement_date` | STRING | 结算日期（源 Settlement Date），yyyy-MM-dd |
| `settlement_batch_id` | STRING | 结算批次号（源 Settlement Batch ID） |
| `transaction_id` | STRING | 交易流水号（源 Transaction ID） |
| `merchant_order_id` | STRING | 商户订单号（源 Merchant Order ID） |
| `product_type` | STRING | 产品类型（源 Production Type），如 CARD |
| `card_type` | STRING | 卡组织：VISA、MASTERCARD 等 |
| `app_id` | STRING | 应用 ID（源 APP ID） |
| `transaction_url` | STRING | 交易来源站点/应用地址 |
| `order_currency` | STRING | 订单币种 |
| `order_amount` | DECIMAL(19,10) | 订单金额，订单币种 |
| `transaction_type` | STRING | 交易类型：SALE 支付、REFUND 退款、CB 拒付、CB_APPEAL 拒付申诉、APP_FEE、MONTHLY_FEE |
| `transaction_status` | STRING | 交易状态：S 成功、F 失败等，渠道原值 |
| `settlement_currency` | STRING | 结算币种 |
| `transaction_amount` | DECIMAL(19,10) | 交易金额，结算币种；退款为负 |
| `processing_fee_amount` | DECIMAL(19,10) | 处理费，负数为向商户收取 |
| `fee_amount` | DECIMAL(19,10) | 手续费 |
| `interchange_fee_amount` | DECIMAL(19,10) | 交换费（IC++ 模式） |
| `scheme_fee_amount` | DECIMAL(19,10) | 卡组织费（IC++ 模式） |
| `markup_amount` | DECIMAL(19,10) | 加价（IC++ 模式） |
| `deposit_amount` | DECIMAL(19,10) | 保证金 |
| `settlement_amount` | DECIMAL(19,10) | 单笔结算金额 = 交易金额 + 各项费用 |
| `settlement_status` | STRING | 结算状态：SETTLE/OPS/OP 等 |
| `wallet_type_code` | STRING | 钱包类型码 |
| `merchant_order_time` | STRING | 商户下单时间，yyyy-MM-dd HH:mm:ss |
| `platform_type` | STRING | 平台类型，源里整列为空 |
| `platform_fee_amount` | DECIMAL(19,10) | 平台费 |
| `fraud_administration_fee_amount` | DECIMAL(19,10) | 欺诈管理费 |
| `card_product` | STRING | 卡产品，渠道原值 |
| `card_category` | STRING | 卡类别，渠道原值：D/C/P 等 |
| `decision_management_fee_amount` | DECIMAL(19,10) | 风控决策费 |
| `fee_percentage` | STRING | 手续费率（源原值，带 % 的百分数如 1.000000%；空串转 null） |
| `markup_fixed_amount` | DECIMAL(19,10) | 固定加价金额，源多为空串 |
| `markup_fixed_currency` | STRING | 固定加价币种 |
| `markup_percentage` | STRING | 加价率（源原值，带 % 的百分数如 1.000000%；空串转 null） |
| `transaction_complete_time` | STRING | 交易完成时间，yyyy-MM-ddTHH:mm:ss |
| `original_transaction_id` | STRING | 原交易流水号，退款/拒付关联 |
| `original_merchant_order_id` | STRING | 原商户订单号（源 Original transaction merchant order ID） |
| `remark` | STRING | 备注 |
| `other_charges_amount` | DECIMAL(19,10) | 其他费用 |
| `transaction_time_gmt8` | STRING | 交易时间（东八区），源值原样保留；格式 yyyy-MM-ddTHH:mm:ss，少量为 yyyy-MM-ddTHH:mm |
| `transaction_time_et` | STRING | 交易时间（美东），由东八区换算，yyyy-MM-dd HH:mm:ss |
| `pt` | STRING | 交易日期（美东），yyyyMMdd |

### `dwd_trade_payment_di`

营收支付交易明细

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `record_id` | STRING | 源记录 ID，用于溯源：iOS/Android 为源表 id，Unified 为交易流水表 id |
| `order_id` | STRING | 支付订单号：iOS 为 ios_transaction_id，Android 为源表 order_id，Unified 为 provider_tx_id |
| `user_id` | BIGINT | 支付用户 ID |
| `app_name` | STRING | 产品名称，由 dim_pub_app_df 按 userinfo.app_name 映射；无匹配为 unknown |
| `platform` | STRING | 用户所属平台：ios、android，由 dim_pub_app_df 映射；无匹配为 unknown |
| `product_id` | STRING | 商品 ID |
| `product_type` | STRING | 商品类型：subscription 订阅，coin 金币；无匹配为 unknown |
| `pay_source` | STRING | 支付来源：ios、android 为应用内购，unified 为三方网关/信用卡支付 |
| `channel` | STRING | 支付渠道：内购为 apple pay/google pay，unified 为网关名：waffo、onerway、payer_max、clink |
| `pay_method` | STRING | 支付方式，仅 Unified 有值：APPLE_PAY、GOOGLE_PAY、CREDIT_CARD 等 |
| `currency` | STRING | 交易币种，仅 Unified 有值，如 USD |
| `amount` | DECIMAL(19,4) | 支付金额，美元；Unified 为真实金额，IAP 取自商品价目表，未命中为 0 |
| `is_new_user` | INT | 是否新用户：1 是，0 否（支付日与 userinfo.created_at 同天） |
| `pay_time` | STRING | 支付时间，yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 支付日期，yyyyMMdd |

### `dwd_trade_refund_di`

退款交易明细

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `record_id` | STRING | 源记录 ID，用于溯源：iOS/Android 为源表 id，Unified 为退款流水表 id |
| `order_id` | STRING | 退款订单号：iOS 为 ios_transaction_id，Android 为通知 orderId，Unified 为 provider_tx_id |
| `user_id` | BIGINT | 退款用户 ID，Android 通知源无用户时为空 |
| `app_name` | STRING | 产品名称，由 dim_pub_app_df 映射；无匹配为 unknown |
| `platform` | STRING | 用户所属平台：ios、android，由 dim_pub_app_df 映射；无匹配为 unknown |
| `product_id` | STRING | 商品 ID |
| `product_type` | STRING | 商品类型：subscription 订阅，coin 金币；无匹配为 unknown |
| `pay_source` | STRING | 支付来源：ios、android 为应用内购，unified 为三方网关/信用卡支付 |
| `channel` | STRING | 退款渠道：内购为 apple pay/google pay，unified 为网关名：waffo、onerway、payer_max、clink |
| `pay_method` | STRING | 支付方式，仅 Unified 有值：APPLE_PAY、GOOGLE_PAY、CREDIT_CARD 等 |
| `currency` | STRING | 交易币种，仅 Unified 有值，如 USD |
| `amount` | DECIMAL(19,4) | 退款金额，美元，正数；Unified 为真实金额，IAP 取自商品价目表，未命中为 0 |
| `is_new_user` | INT | 是否新用户：1 是，0 否（退款日与 userinfo.created_at 同天） |
| `refund_time` | STRING | 退款时间，yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 退款日期，yyyyMMdd |

### `dwd_trade_waffo_settlement_di`

Waffo 结算明细：按结算批次展开的逐笔交易，含手续费、税费与结算净额

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `merchant_id` | STRING | 商户 ID（源 Merchant Id） |
| `sub_merchant_id` | STRING | 二级商户 ID（源 Sub Merchant Id） |
| `settlement_batch_id` | STRING | 结算批次号（源 Settlement Batch Id） |
| `settlement_date` | STRING | 结算日期（源 Settlement Date），文件生成日，yyyy-MM-dd |
| `order_id` | STRING | Waffo 订单号（源 Order Id）：支付 A 开头、拒付 D 开头、拒付预警 CBA- 开头 |
| `merchant_order_id` | STRING | 商户订单号（源 Merchant Order Id） |
| `payment_request_id` | STRING | 支付请求号（源 Payment Request Id） |
| `original_order_id` | STRING | 原交易订单号（源 Original Order Id），退款/拒付关联 |
| `order_amount` | DECIMAL(19,10) | 订单金额，订单币种 |
| `order_currency` | STRING | 订单币种 |
| `order_amount_settle` | DECIMAL(19,10) | 订单金额，结算币种 |
| `transaction_type` | STRING | 交易类型：PAYMENT 支付、REFUND 退款、CHARGEBACK 拒付、CHARGEBACK_ALERT 拒付预警 |
| `event_type` | STRING | 事件类型（源 Event Type）：正常支付为空，另有 AUTHORIZATION_FAILURE、FIRST_CB_PRE_DEDUCT 等 |
| `payment_method_type` | STRING | 支付方式大类（源 Payment Method Type） |
| `payment_method` | STRING | 支付方式（源 Payment Method）：DC_VISA、CC_MASTERCARD 等 |
| `payment_option` | STRING | 支付子方式（源 Payment Option），如 CROSSBORDER |
| `payment_request_datetime` | STRING | 支付请求时间（UTC+8，源值原样保留），yyyy-MM-dd HH:mm:ss |
| `payment_request_datetime_et` | STRING | 支付请求时间（美东），由 UTC+8 换算，yyyy-MM-dd HH:mm:ss |
| `payment_date` | STRING | 支付日期（UTC+8，源值原样保留），yyyy-MM-dd |
| `payment_time` | STRING | 支付时间（UTC+8，源值原样保留），HH:mm:ss |
| `product_name` | STRING | 产品名（源 Product Name）：SUBSCRIPTION / ONE_TIME_PAYMENT |
| `forex_currency_pair` | STRING | 结算汇兑币对（源 Forex Currency Pair），无换汇为空 |
| `forex_rate` | DECIMAL(19,10) | 汇率（源 Forex Rate） |
| `fee_amount` | DECIMAL(19,10) | 通道费，原币（源 Fee Amount） |
| `fee_amount_settle` | DECIMAL(19,10) | 通道费，结算币（源 Fee Amount (Settlement Currency)） |
| `fee_currency` | STRING | 通道费币种（源 Fee Currency） |
| `tax_amount` | DECIMAL(19,10) | 税费，原币（源 Tax Amount） |
| `tax_amount_settle` | DECIMAL(19,10) | 税费，结算币（源 Tax Amount (Settlement Currency)） |
| `tax_currency` | STRING | 税费币种（源 Tax Currency） |
| `settlement_amount` | DECIMAL(19,10) | 结算净额，结算币（源 Settlement Amount） |
| `settlement_currency` | STRING | 结算币种（源 Settlement Currency） |
| `comments` | STRING | 备注（源 Comments） |
| `pt` | STRING | 交易日期（美东），yyyyMMdd |

### `dwd_ug_ad_data_di`

三渠道广告各层明细

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `channel` | STRING | 投放渠道：Facebook / Google / TikTok |
| `level` | STRING | 层级。Facebook：account / campaign / adset / ad；TikTok、Google：account / campaign / adgroup / ad |
| `level_id` | STRING | 本层对象官方 ID，取 $.id |
| `level_name` | STRING | 本层对象官方名称，取 $.name |
| `currency` | STRING | 消耗币种，一般为 USD；仅账户层有值。spend 是这个币种，未做汇率换算 |
| `status` | STRING | 本层对象状态原值，按渠道取字段。Facebook 账户为 account_status 整数；计划/广告组/广告为 status。TikTok 账户为 account_status；计划/广告组/广告为 operation_status。Google 账户为 account_status；计划/广告组/广告为 status。含义见 status_name |
| `status_name` | STRING | 本层对象状态含义，按渠道、层级各自枚举映射 |
| `spend` | DOUBLE | 买量花费，账户币种（一般为 USD，未做汇率换算）；对账和 ROI 用这个。Google 已从 cost_micros/1e6 换算。不要用 budget 当花费 |
| `impressions` | BIGINT | 展示次数（曝光） |
| `clicks` | BIGINT | 点击次数 |
| `ctr` | DOUBLE | 点击率（%） |
| `cpc` | DOUBLE | 单次点击成本 |
| `cpm` | DOUBLE | 千次展示成本 |
| `installs` | BIGINT | 安装数，脚本按渠道挑一个：Facebook 优先 mobile_app_install 否则 omni；TikTok 优先 app_install 否则 skan；Google 为 DOWNLOAD 类别转化。insights 为 null 时为 0。不要和 conversions 相加 |
| `conversions` | DOUBLE | 平台主转化次数，不一定是安装。TikTok：insights.conversion；Google：insights.conversions（可能带小数）；Facebook 无对应字段为空。不要和 installs 相加 |
| `purchase_cnt` | BIGINT | 付费次数，不是金额。Facebook：App 付费 fb_mobile_purchase；TikTok：insights.purchase；Google 无单独付费次数为空 |
| `purchase_value` | DOUBLE | 付费金额，不是买量花费。Facebook：App 付费金额；TikTok：total_purchase_value；Google 无单独付费金额为空。ROAS 用付费金额/spend |
| `payload` | STRING | 原始 JSON。渠道私有字段暂不拆列，需要时从这里取 |
| `pt` | STRING | 分区日期，yyyyMMdd，北京时间（因为投放账号都是挂在北京时区下） |

## DWS（4 张）

### `dws_ug_level_stat_di`

投放转化统计

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `channel` | STRING | 广告渠道 |
| `level` | STRING | 层级 |
| `level_id` | STRING | 本层对象官方 ID |
| `level_name` | STRING | 本层对象官方名称 |
| `currency` | STRING | 消耗币种，一般为 USD |
| `status` | STRING | 本层对象状态原值 |
| `status_name` | STRING | 本层对象状态含义，按渠道、层级各自枚举映射 |
| `spend` | DOUBLE | 买量花费，账户币种（一般为 USD，未做汇率换算）；对账和 ROI 用这个 |
| `impressions` | BIGINT | 展示次数（曝光） |
| `clicks` | BIGINT | 点击次数 |
| `ctr` | DOUBLE | 点击率（%） |
| `cpc` | DOUBLE | 单次点击成本 |
| `cpm` | DOUBLE | 千次展示成本 |
| `installs` | BIGINT | 安装数，脚本按渠道挑一个：Facebook 优先 mobile_app_install 否则 omni；TikTok 优先 app_install 否则 skan；Google 为 DOWNLOAD 类别转化。insights 为 null 时为 0。不要和 conversions 相加 |
| `conversions` | DOUBLE | 平台主转化次数，不一定是安装。TikTok：insights.conversion；Google：insights.conversions（可能带小数）；Facebook 无对应字段为空。不要和 installs 相加 |
| `purchase_cnt` | BIGINT | 付费次数，不是金额。Facebook：App 付费 fb_mobile_purchase；TikTok：insights.purchase；Google 无单独付费次数为空 |
| `purchase_value` | DOUBLE | 付费金额 |
| `revenue` | DOUBLE | 基于af付费归因事件关联统计得到的 付费金额 |
| `roas` | DOUBLE | ROAS = revenue/spend |
| `new_revenue` | DOUBLE | 基于af付费归因事件关联统计得到的 新用户付费金额 |
| `pt` | STRING | 分区日期，yyyyMMdd，北京时间（因为投放账号都是挂在北京时区下） |

### `dws_user_active_profile_df`

用户活跃标签

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户ID |
| `last_visit_time` | STRING | 末次活跃时间，美东时间 yyyy-MM-dd HH:mi:SS格式 |
| `last_visit_date` | STRING | 末次活跃日期，美东时间 yyyy-MM-dd格式 |
| `video_ring_exposure_count` | BIGINT | 近7日恋爱铃被曝光次数（女端） |
| `video_ring_click_count` | BIGINT | 近7日恋爱铃被点击次数（女端） |
| `video_ring_ctr` | DOUBLE | 近7日恋爱铃CTR（女端）（点击次数 / 曝光次数） |
| `video_connect_recieve_cnt` | BIGINT | 近7日收到视频来电次数（女端） |
| `video_connect_succ_cnt` | BIGINT | 近7日视频通话（接通）次数（女端） |
| `video_connect_call_duration` | BIGINT | 近7日视频通话总时长（秒）（女端） |
| `avg_video_connect_call_duration` | DOUBLE | 近7日平均视频通话总时长（秒）（女端） |
| `pt` | STRING | 日期，格式 yyyyMMdd |

### `dws_user_profile_df`

注册用户标签

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户ID |
| `username` | STRING | 用户名 |
| `nickname` | STRING | 昵称 |
| `gender` | STRING | 性别名称；0、NULL=unknown；1=male，2=female，3=non_binary；未识别码=unknown |
| `age` | BIGINT | 年龄 |
| `birthday` | STRING | 生日；NULL 或空串=unknown |
| `race` | STRING | 种族名称；0、NULL=unknown；1=white，2=black，3=hispanic，4=asian，5=non_black，6=brown；未识别码=unknown |
| `app_name` | STRING | 所属 App 名称；通过 dim_pub_app_df 维表映射；无匹配=unknown |
| `platform` | STRING | 客户端平台名称；0、NULL=unknown；1=ios，2=android，3=pc；未识别码=unknown |
| `cai_user_type` | STRING | 用户类型名称；0、NULL=unknown；1=user，2=cai_bot，3=digital_human，4=user_fake；未识别码=unknown |
| `regulation_status` | STRING | 账号状态名称；NULL=unknown；0=active，1=kgroup，2=banned，3=admin，4=collaborator，5=suspended，6=reported；未识别码=unknown |
| `locale` | STRING | 语言代码；NULL=unknown；0=en，1=es，2=de，3=id，4=fil，5=it，6=fr，7=pt，8=in；未识别码=unknown |
| `pending` | BOOLEAN | 资料待完善标识：true=占位用户，false=已完善资料 |
| `user_source` | STRING | 注册或归因来源 |
| `apps_flyer_id` | STRING | AppsFlyer 用户 ID |
| `ref_code` | STRING | 推荐码 |
| `phone_number` | STRING | 手机号码 |
| `email` | STRING | 邮箱 |
| `ins_id` | STRING | Instagram ID |
| `ins_avatar` | STRING | Instagram 头像 |
| `country` | STRING | 国家；无地区记录=unknown |
| `region` | STRING | 地区；无地区记录=unknown |
| `province` | STRING | 省或州；无地区记录=unknown |
| `city` | STRING | 城市；无地区记录=unknown |
| `zip_code` | STRING | 邮政编码 |
| `preferred_location` | STRING | 偏好城市和省州 |
| `longitude` | DOUBLE | 经度 |
| `latitude` | DOUBLE | 纬度 |
| `ip` | STRING | IP 地址；无地区记录=unknown |
| `face_score` | BIGINT | 颜值分；NULL 或源值 0=unknown |
| `sexual_score` | BIGINT | 性吸引力分数；NULL 或源值 0=unknown |
| `condition` | BIGINT | 状态分；NULL 或源值 0=unknown |
| `sus_bot` | BIGINT | 疑似机器人风险分；NULL 或源值 0=unknown |
| `height` | BIGINT | 身高；NULL 或 0=unknown |
| `is_face_verified` | BOOLEAN | 是否通过人脸验证 |
| `is_pwa_video_verify` | BOOLEAN | 是否通过 PWA 视频验证 |
| `profession` | STRING | 职业 |
| `education` | STRING | 教育信息 |
| `bio` | STRING | 个人简介 |
| `avatar_id` | STRING | 头像 ID |
| `profile_image` | STRING | 主页图片 |
| `custom_avatar` | STRING | 自定义头像 |
| `review_custom_avatar` | STRING | 待审核自定义头像 |
| `selfie` | STRING | 自拍图片 |
| `beautified_avatar` | STRING | 美化头像 |
| `avatar_desc` | STRING | 头像描述 |
| `photo_style` | STRING | 照片风格 |
| `photo_describe` | STRING | 照片描述 |
| `emoji_avatar` | STRING | Emoji 头像 |
| `emoji_avatar_grey` | STRING | 灰色或休眠状态 Emoji 头像 |
| `emoji_avatar_work` | STRING | 工作状态 Emoji 头像 |
| `created_at` | STRING | 注册时间；格式 yyyy-MM-dd HH:mm:ss |
| `updated_at` | STRING | 用户更新时间；格式 yyyy-MM-dd HH:mm:ss |
| `deleted_at` | STRING | 用户删除时间；NULL 表示未删除，格式 yyyy-MM-dd HH:mm:ss |
| `last_visit_time` | STRING | 最近访问时间；源字段为 timestamp，格式 yyyy-MM-dd HH:mm:ss；无操作记录或源值 NULL 时保留 NULL，美东时间 |
| `last_visit_date` | STRING | 末次活跃日期，美东时间 yyyy-MM-dd格式 |
| `video_ring_exposure_count` | BIGINT | 近7日恋爱铃被曝光次数（女端） |
| `video_ring_click_count` | BIGINT | 近7日恋爱铃被点击次数（女端） |
| `video_ring_ctr` | DOUBLE | 近7日恋爱铃CTR（女端）（点击次数 / 曝光次数） |
| `video_connect_recieve_cnt` | BIGINT | 近7日收到视频来电次数（女端） |
| `video_connect_succ_cnt` | BIGINT | 近7日视频通话（接通）次数（女端） |
| `video_connect_call_duration` | BIGINT | 近7日视频通话总时长（秒）（女端） |
| `avg_video_connect_call_duration` | DOUBLE | 近7日平均视频通话总时长（秒）（女端） |
| `channel` | STRING | 广告渠道 |
| `account_id` | STRING | 账号ID |
| `account_name` | STRING | 账号名称 |
| `campaign_id` | STRING | 投放计划ID |
| `campaign_name` | STRING | 投放计划名称 |
| `adset_id` | STRING | 广告组ID |
| `adset_name` | STRING | 广告组名称 |
| `ad_id` | STRING | 广告ID |
| `ad_name` | STRING | 广告名称 |
| `promoted_app_id` | STRING | 推广应用ID |
| `app_package` | STRING | 应用包名 |
| `app_store` | STRING | 应用市场 |
| `app_store_url` | STRING | 应用市场链接 |
| `af_payload` | STRING | appflyer事件自定义参数 |
| `attr_time` | STRING | 归因事件时间（美东时区） yyyy-MM-dd HH:mm:ss |
| `push_time` | STRING | 注册事件推送时间（美东时区） yyyy-MM-dd HH:mm:ss |
| `pt` | STRING | 日期，格式 yyyyMMdd |

### `dws_user_ug_profile_df`

投放转化注册用户归因信息

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户ID |
| `channel` | STRING | 广告渠道 |
| `account_id` | STRING | 账号ID |
| `account_name` | STRING | 账号名称 |
| `campaign_id` | STRING | 投放计划ID |
| `campaign_name` | STRING | 投放计划名称 |
| `adset_id` | STRING | 广告组ID |
| `adset_name` | STRING | 广告组名称 |
| `ad_id` | STRING | 广告ID |
| `ad_name` | STRING | 广告名称 |
| `promoted_app_id` | STRING | 推广应用ID |
| `app_package` | STRING | 应用包名 |
| `app_store` | STRING | 应用市场 |
| `app_store_url` | STRING | 应用市场链接 |
| `af_payload` | STRING | appflyer事件自定义参数 |
| `attr_time` | STRING | 归因事件时间（美东时区） yyyy-MM-dd HH:mm:ss |
| `push_time` | STRING | 注册事件推送时间（美东时区） yyyy-MM-dd HH:mm:ss |
| `pt` | STRING | ⚠️ 缺注释 |

> ⚠️ 有 1 个字段没有注释，模型只能靠猜。字段注释是取数 agent 的能力上限，建议回数仓补齐。

