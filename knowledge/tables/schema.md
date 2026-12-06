# 表结构

由 `python -m src.sync_schema --source odps` 从 MaxCompute 元数据生成，共 78 张表。**不要手工编辑**——改注释请改数仓，然后重新同步。

## DIM（9 张）

### `dim_ab_group_df`

实验分组维表，experiment × group 一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `experiment_id` | BIGINT | 实验 ID |
| `experiment_name` | STRING | 实验名称，可能改 |
| `group_id` | BIGINT | 分组 ID |
| `group_name` | STRING | 分组名称 |
| `is_control` | INT | 是否对照组，1 是 0 否 |
| `ratio` | BIGINT | 分组比例里的份数 |
| `started_time` | STRING | 实验开始时间，yyyy-MM-dd HH:mi:ss，美东 |
| `ended_time` | STRING | 结束时间，yyyy-MM-dd HH:mi:ss，美东；运行中为空串 |
| `updated_time` | STRING | 本行最后改动时间，yyyy-MM-dd HH:mi:ss，美东 |
| `pt` | STRING | 快照日期，yyyyMMdd |

### `dim_byteplus_user_profile_df`

BytePlus 用户画像展开

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `app_id` | BIGINT | BytePlus 应用 ID（21 个应用；当前 pt 内每行都有值） |
| `ssid` | STRING | 用户统计口径 ID（DataFinder 默认用户标识；实测本表内唯一，= 分组粒度） |
| `user_unique_id` | STRING | 用户唯一标识（可空 9.75% = 匿名用户；与 ssid 1:1） |
| `device_id` | BIGINT | 设备 ID（非键：一个用户可能跨设备） |
| `uid` | STRING | 应用侧账号 ID（profile.uid，20 个应用）；注意： 实测 ≠ user_unique_id（67.6 万行不等），别混用 |
| `user_name` | STRING | 昵称（profile.user_name，20 个应用，PII，勿外发）；未做哨兵过滤（自由文本，盲滤会删真昵称） |
| `client_ip` | STRING | 最近客户端 IP（profile.last_client_ip，PII，勿外发） |
| `first_event_ts` | BIGINT | 首次事件时间，秒（profile.first_event_ts）；2147483647(=2^31-1) 与非法值已置 NULL |
| `first_event_time` | STRING | 首次事件时间（美东 yyyy-MM-dd HH:mi:ss），由 first_event_ts×1000 换算 |
| `last_active_ts` | BIGINT | 最近活跃时间，毫秒（profile.last_active_date）；0 与非法值已置 NULL |
| `last_active_time` | STRING | 最近活跃时间（美东 yyyy-MM-dd HH:mi:ss） |
| `last_active_date` | STRING | 最近活跃日期（美东 yyyy-MM-dd），按天分析用 |
| `update_ts` | BIGINT | 画像更新时间，毫秒（ODS.update_ts）；每次属性更新都会变 |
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
| `country_id` | STRING | 国家码 = GeoNames 数字码（profile.last_loc_country_id，注意： 未翻译原码）：6252001=美国, 2635167=英国… 完整码表未收录；已只保留正整数（滤掉字面量 null 与负数码） |
| `province_id` | STRING | 省/州 GeoNames 码（profile.last_loc_province_id，未翻译）；已只保留正整数（源含 null/-1/-2/-3） |
| `city_id` | STRING | 城市 GeoNames 码（profile.last_loc_city_id，未翻译）；已只保留正整数（注意： 源里 38.93% 是字面量 null） |
| `region` | STRING | 国家/地区二字码（profile.last_region）：US/CN/GB/FR… |
| `app_region` | STRING | 应用侧地区码（profile.last_app_region） |
| `language` | STRING | 语言原始值（profile.last_language）：en/en-us/es/pt/zh/zh-cn… 共 433 种（含区域变体） |
| `language_main` | STRING | 主语言（由 language 取 "-" 前并小写）：en-us→en；做语言分组建议用它 |
| `app_language` | STRING | 应用内语言（profile.last_app_language） |
| `is_us` | BOOLEAN | 是否美国（country_id=6252001）；与日活画像口径同一判据。注意： 三态：TRUE=美国 / FALSE=非美国 / NULL=画像缺国家（10.9%）→ 要区分「未知」时用 is_us IS NOT NULL |
| `is_us_en` | BOOLEAN | 是否「美国+英语」（country_id=6252001 AND language=en）；对齐日活口径，注意 en-us 不算。注意： 同 is_us，缺国家时为 NULL。注意： 这是一个已确认的口径缺口（web/PWA 端报 en-us 被判非 us_en）→ |
| `timezone` | BIGINT | 时区偏移小时（profile.last_timezone，如 -5/-4/+8） |
| `tz_name` | STRING | IANA 时区名（profile.last_tz_name，如 America/New_York） |
| `app_channel` | STRING | 安装渠道（profile.last_app_channel）：app store/android/nalo_android/…（含 unknown） |
| `package` | STRING | 埋点上报的包名（profile.last_package） |
| `app_package` | STRING | 应用最新包名（profile.last_app_package） |
| `app_version` | STRING | 应用最新版本（profile.last_app_version） |
| `app_version_minor` | STRING | 应用次版本号（profile.last_app_version_minor，覆盖率 41.6%/13 个应用） |
| `app_version_profile` | STRING | 画像里的版本（profile.version，20 个应用；与 last_app_version 可能不同源） |
| `ab_version` | STRING | 命中的 AB 实验 ID 列表（profile.last_ab_version，逗号分隔，非单值，勿当维度直接 group by） |
| `browser` | STRING | 浏览器（profile.last_browser）；实测 2026-11-02 共 13 种取值：unknown 7,704,860 / NULL 1,101,201 / chrome 983,994 / safari 125,327 / weixin 4,889 / microsoft edge 2,657 / firefox 2,236 / lark 1,610（合计 9,927,808 行）⇒ 不是恒为 unknown，端侧分布可用，但要先排除 unknown 与 NULL（合计 88.7%） |
| `browser_version` | STRING | 浏览器版本（profile.last_browser_version）；实测 2026-11-02 共 1,598 种取值（chrome 主版本号 120/138/147 等为主），不是恒为 unknown；与 browser 一起过滤 unknown / NULL 后再用 |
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
| `is_fraud` | BOOLEAN | 是否欺诈（profile.is_fraud，仅 2 个应用；源值混有垃圾 "AIPrison.isFraudKey" 53,376 行 → 已置 NULL） |
| `organic` | STRING | 归因来源（profile.organic）：Organic/Non-organic/official（10 个应用） |
| `media_source` | STRING | 媒体渠道（profile.media_source）：Facebook Ads/tiktokglobal_int/googleadwords_int/restricted…（10 个应用） |
| `campaign` | STRING | 投放计划名（profile.campaign，14 个应用；自由文本，含中文，非维度）；已滤字面量 <null> |
| `information_completion` | STRING | 资料完善度（profile.information_completion，形如 "36%"，10 个应用；STRING 不是数值） |
| `race` | STRING | 种族，已归一为小写（profile.race）：white/black/brown/asian/hispanic/unrecognized（9 个应用） |
| `user_gender` | STRING | 性别 · DataFinder 属性（20 个应用），已归一（profile.user_gender）：male/female/non_binary/others→NULL（源 16 种：大小写不一、空串、数字码 1/2/3、nonbinary/non_binary/NON_BINARY） |
| `gender` | STRING | 性别 · 应用业务字段，已归一（profile.gender，11 个应用）：male/female/non_binary/others→NULL；注意： 与 user_gender 不同源，别混用 |
| `user_age` | BIGINT | 年龄（profile.user_age，20 个应用）：已清洗，仅保留 1~100；实测脏值 ≤0 与 >100 共 42.3 万行已置 NULL |
| `user_device_id` | STRING | 设备唯一标识（profile.user_device_id，11 个应用；PII，勿外发） |
| `current_token` | BIGINT | 当前代币/次数余额（profile.current_token，20 个应用；源类型混 str/int，已统一为 BIGINT） |
| `sus_bot` | BIGINT | 疑似机器人风险分（profile.sus_bot，10 个应用；0 = 无风险） |
| `facescore` | BIGINT | 颜值分（profile.facescore，9 个应用） |
| `profile` | STRING | 画像 JSON 原文（未展开的 102 个长尾键都在此；要补字段不必回 ODS 重取） |
| `pt` | STRING | 快照日期，格式 yyyyMMdd（与 ODS 同口径，UTC0） |

### `dim_pub_app_df`

全集团 App 维表：把各业务表里的 app_id（数字编码）翻译成 app_name 和 platform。 凡是要「按 App 看」的分析，基本都要 join 这张表。

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `app_id` | BIGINT | app_id；1~68 整数 |
| `app_name` | STRING | app_name；（全小写） |
| `platform` | STRING | ios / android；实测只有 ios（46 行）/ android（22 行） |
| `byteplus_id` | STRING | BytePlus AppId，无配置为 null；实测 41/68 个 App 有值（38 个去重 AppId，3 对 iOS/Android 共用同一个）；映射节 |
| `app_package` | STRING | 应用商店标识：Android 为包名，iOS 为 id + Apple 数字 ID；无配置为 null |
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
| `app_id` | BIGINT | App ID，关联 matrix appid / dim_pub_app_df.app_id |
| `product_id` | STRING | 商品 ID |
| `price` | DECIMAL(10,2) | 配置价格，美元 |
| `product_type` | STRING | subscription 订阅，coin 金币 |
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

### `dim_user_device_df`

BytePlus 用户-设备维表：一行一个 user_id + device_id + bd_did 组合，用于同设备用户关联

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | STRING | BytePlus 应用账号（user_unique_id；数字 ID、UUID 或应用账号） |
| `device_id` | STRING | 设备 ID（user.device_id；可为空，但 device_id 和 bd_did 至少一个非空） |
| `bd_did` | STRING | BytePlus 设备 ID（header.custom.bd_did；可为空） |
| `create_time` | STRING | 用户-设备首次出现时间（最早 server_time，美东时间 yyyy-MM-dd HH:mi:ss） |
| `pt` | STRING | 快照日期 yyyyMMdd（美东） |

### `dim_user_info_df`

Dora 交友（archat）用户信息全量快照维表：用户基础资料 + 地区 + 最近访问时间， 并把性别、种族、平台、用户类型等数字码值翻译成业务名称。做用户画像分析、 给事实表补性别/国家维度时用这张表。

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户 ID；主键 |
| `username` | STRING | 用户名；键（367 万 distinct） |
| `nickname` | STRING | 昵称；键（243 万 distinct） |
| `gender` | STRING | 性别名称；male/female/non_binary/unknown；注意： unknown 里含占位用户（源 Gender.UNSPECIFIED） |
| `age` | BIGINT | 年龄；97 个取值；0 与 -1 疑为无效值 |
| `birthday` | STRING | 生日；NULL 或空串=unknown |
| `race` | STRING | 种族名称 |
| `app_name` | STRING | 所属 App 名称；31 个取值；无匹配=unknown |
| `platform` | STRING | 客户端平台名称；ios/android/pc/unknown |
| `cai_user_type` | STRING | 用户类型名称；user/cai_bot/digital_human/user_fake/unknown |
| `regulation_status` | STRING | 账号状态名称；active/kgroup/banned/admin/collaborator/suspended/reported/unknown |
| `locale` | STRING | 语言代码；en/es/de/id/fil/it/fr/pt/in/unknown |
| `pending` | BOOLEAN | 占位用户标识（true = 快速登录落的占位记录；源 userinfo.pending）；源 NULL 按 false 处理；注意： true 的用户满 7 天会被物理删除 |
| `user_source` | STRING | 注册或归因来源；11 个取值 |
| `apps_flyer_id` | STRING | AppsFlyer 用户 ID；键（57 万 distinct） |
| `ref_code` | STRING | 推荐码；半维度（626 distinct，99.99% NULL） |
| `phone_number` | STRING | 手机号码；键（22 万 distinct） |
| `email` | STRING | 邮箱；键（2 万 distinct） |
| `ins_id` | STRING | Instagram ID |
| `ins_avatar` | STRING | Instagram 头像 |
| `country` | STRING | 国家；237 distinct；无地区记录或空=unknown |
| `region` | STRING | 地区；724 distinct |
| `province` | STRING | 省或州；6,553 distinct（键，非维度） |
| `city` | STRING | 城市；3,876 distinct（键，非维度） |
| `zip_code` | STRING | 邮政编码 |
| `preferred_location` | STRING | 偏好城市和省州 |
| `longitude` | STRING | 经度（上游设备原始 GPS）；源 decimal(38,18)；NULL 或 0=unknown。注意： 0 是「未上报」哨兵值（proto3 double 默认值被写库），真坐标上游只占 0.36% 且 83% 是女性；/gpsReport 无条件覆盖→ 只有最后一次上报值，无历史 |
| `latitude` | STRING | 纬度（同上）；注意： 0 不是赤道 |
| `ip` | STRING | IP 地址；无地区记录或空=unknown |
| `face_score` | STRING | 颜值分；NULL 或源值 0=unknown |
| `sexual_score` | STRING | 性吸引力分数 |
| `condition` | STRING | 状态分 |
| `sus_bot` | STRING | 疑似机器人风险分 |
| `height` | STRING | 身高 |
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
| `emoji_avatar_grey` | STRING | 灰色/休眠状态 Emoji 头像 |
| `emoji_avatar_work` | STRING | 工作状态 Emoji 头像 |
| `created_at` | STRING | 注册时间；格式 yyyy-MM-dd HH:mi:ss |
| `updated_at` | STRING | 用户更新时间 |
| `deleted_at` | STRING | 用户删除时间；NULL=未删除 |
| `last_visit_time` | STRING | 最近访问时间；无操作记录或 NULL 时保留 NULL（20260909 新增） |
| `pt` | STRING | 快照日期，格式 yyyyMMdd |

### `dim_user_social_account_df`

用户社交账号全量快照维表，一名用户在一个平台一个账号

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户 ID |
| `card_type` | STRING | 社交平台：IG(Instagram)、SNAPCHAT、X |
| `account_id` | STRING | 该平台上的账号 id；card_type=IG 时即 Instagram account_id |
| `nickname` | STRING | 该社交账号昵称 |
| `avatar_url` | STRING | 该社交账号头像 URL |
| `app_name` | STRING | 用户所属 App 名称；userinfo.app_name 通过 sitindw.dim_pub_app_df 映射；无匹配=unknown |
| `created_at` | STRING | 绑定时间；格式 yyyy-MM-dd HH:mi:ss |
| `updated_at` | STRING | 更新时间；格式 yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 快照日期，yyyyMMdd |

## DWD（33 张）

### `dwd_ab_enrollment_di`

实验进组明细，experiment × user 一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `experiment_id` | BIGINT | 实验 ID |
| `user_id` | BIGINT | 用户 ID，PG user_id 转 bigint |
| `app_id` | BIGINT | App 编号，同 matrix_app_info.appid |
| `group_id` | BIGINT | 分组 ID |
| `service` | STRING | 接入方 |
| `first_exposed_time` | STRING | 首次曝光时间，yyyy-MM-dd HH:mi:ss，美东 |
| `created_time` | STRING | PG 写库时间，yyyy-MM-dd HH:mi:ss，美东；仅追溯/增量 |
| `pt` | STRING | 首次曝光美东日期，yyyyMMdd |

### `dwd_ab_user_chat_target_di`

AB实验用户-聊天对象台账（按 first_seen 去重）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `experiment_id` | BIGINT | 实验 ID |
| `user_id` | BIGINT | 用户 ID |
| `target_id` | STRING | 聊天对象 ID（事件 params.target_id） |
| `first_seen_time` | STRING | 首次出现时间，美东 yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | first_seen 美东日期 yyyyMMdd |

### `dwd_appsflyer_event_di`

AffsFlyer回传埋点明细数据

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `id` | BIGINT | 源表主键透传（= ODS id = PG records_YYYYMM.id）；单分区内唯一，不等于 AppsFlyer 事件 ID |
| `source` | STRING | 广告渠道 |
| `app_id` | STRING | 应用 ID（iOS 数字 id 与 Android 包名混存） |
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
| `session_id` | STRING | 会话 ID（可空；注意 ≠ ssid） |
| `ssid` | STRING | 用户统计口径 ID |
| `event_time` | TIMESTAMP_NTZ | 客户端事件发生时间（美东墙上时间，DST 自适应；NTZ=不带时区，值即美东显示值） |
| `event_time_ms` | BIGINT | 客户端事件发生时间，毫秒时间戳（源 local_time_ms）—— pt 由它算出 |
| `server_time` | BIGINT | 服务端接收时间，UTC 秒（源 server_time） |
| `server_time_ts` | TIMESTAMP_NTZ | 服务端接收时间（美东墙上时间） |
| `ingest_lag_ms` | BIGINT | 入库延迟 = ingest_ms - event_time_ms |
| `app_id` | BIGINT | BytePlus 应用 ID（header.app_id，与 metadata/apps 同源） |
| `app_install_id` | STRING | 安装 ID（header.install_id） |
| `app_package` | STRING | 包名（header.app_package） |
| `app_name` | STRING | 应用名（header.app_name） |
| `app_version` | STRING | 应用版本（header.app_version） |
| `app_version_minor` | STRING | 应用版本（数字形态，header.app_version_minor；实测可能为空串） |
| `app_channel` | STRING | 应用渠道（header.app_channel） |
| `app_language` | STRING | 应用语言（header.app_language） |
| `ab_version` | STRING | A/B 实验分组（header.ab_version）—— 逗号分隔的实验 ID 列表 |
| `os_name` | STRING | 操作系统（header.os_name）—— 含 mac/linux/windows |
| `os_version` | STRING | 系统版本（header.os_version） |
| `platform` | STRING | 运行形态（header.platform）：ios/Android/app/web/wap/h5 —— 与 os_name 语义不同 |
| `device_model` | STRING | 设备型号（header.device_model） |
| `device_brand` | STRING | 设备品牌（header.device_brand，Android 专有） |
| `device_manufacturer` | STRING | 设备厂商（header.device_manufacturer，Android 专有） |
| `device_timezone` | BIGINT | 设备所在时区偏移（小时，header.timezone）—— ≠ 本表分区的美东时区 |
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
| `user_is_login` | BOOLEAN | 是否登录（user.user_is_login）；注意： NULL = 未上报，≠ false |
| `user_is_auth` | BOOLEAN | 是否认证（user.user_is_auth） |
| `is_upgrade_user` | BOOLEAN | 是否升级用户（user.is_upgrade_user） |
| `user_type` | BIGINT | 用户类型（user.user_type） |
| `idfa` | STRING | IDFA（user.idfa；实测常见全 0 占位） |
| `web_id` | STRING | Web ID（user.web_id） |
| `debug_flag` | BOOLEAN | 调试态（debug_flag）；注意： NULL = 未上报，≠ false |
| `staging_flag` | BOOLEAN | 预发态（staging_flag） |
| `params` | STRING | 事件参数 JSON 原文（键随事件而变，且可能以 $ 开头） |
| `header_custom` | STRING | header.custom JSON 原文（含 bd_did / register_time / pwa_url 等私有字段） |
| `raw_value` | STRING | 整条消息体原文（= ODS._value_） |
| `pt` | STRING | 美东事件小时 yyyyMMddHH（America/New_York，DST 自适应） |

### `dwd_currency_flow_di`

货币（金币）流水表 —— 记录金币的每一次增加与减少，含买卖、赠送、签到、消息消耗等。 是分析金币消耗结构 / 经济系统健康度的表。

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `id` | BIGINT | 流水 ID；主键 |
| `from_user_id` | BIGINT | 支出用户 ID；增加类流水可能为空 |
| `to_user_id` | BIGINT | 收入用户 ID；消耗类流水可能为空 |
| `type` | STRING | 货币变更类型；8 个实测取值 |
| `op_type` | TINYINT | 操作类型；1=增加 / 2=减少 |
| `coin_value` | BIGINT | 金币变动数量；正数，方向看 op_type |
| `left_coin` | BIGINT | 金币余额（变动后）；— |
| `ext` | STRING | 扩展信息 |
| `created_at` | STRING | 创建时间（源值）；yyyy-MM-dd HH:mi:ss，未做时区转换 |
| `pt` | STRING | 源日期，格式 yyyyMMdd |

### `dwd_llm_calls_hi`

llm_calls 按美东小时分区副本；pt = call_ts 的 America/New_York 小时(yyyyMMddHH)。由 llm_calls_rt 一次性初始化 + llm_calls changelog 每小时整小时重建，供按小时裁剪读取

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `call_ts` | TIMESTAMP | LLM 调用时间（源主键 1/4）—— pt 的取值来源 |
| `trace_id` | STRING | 链路 ID（源主键 2/4）—— 下游按它关联 llm_raw / agent_runs |
| `attempt` | BIGINT | 第几次尝试（源主键 3/4；实测恒为 1） |
| `phase` | STRING | 调用阶段（源主键 4/4）：main / pre_hook:<Hook 名> / post_hook:AIPoliceHook:<步> |
| `ingested_at` | TIMESTAMP | 采集侧入库时间（写入 obs 库的时刻，晚于业务时间） |
| `event_version` | BIGINT | 事件契约版本（实测恒为 1） |
| `service` | STRING | 上报服务名（实测恒为 aichat-v2） |
| `env` | STRING | 环境标识（实测恒为 dora-k8s） |
| `chat_id` | STRING | 会话 id |
| `user_id` | STRING | 用户 id |
| `persona` | STRING | 人格 / 配置档（部分为 NULL） |
| `provider` | STRING | 上游供应商（deepseek / aliyun-official2-deepseek-0813 / …） |
| `model` | STRING | 模型名（deepseek-v4-flash / deepseek-v4-pro / …） |
| `model_family` | STRING | 模型族（约 38% 为 NULL） |
| `is_retry` | BOOLEAN | 是否重试（实测全为 FALSE） |
| `retry_reason` | STRING | 重试原因（实测全为 NULL） |
| `routing_reason` | STRING | 路由原因（取 llm_calls.routing_reason）；实测 2026-11-02 不再全为 NULL（79,939 行里 1,033 行有值，主要是 intent_exclusion:*），其余为 NULL |
| `latency_ms` | BIGINT | 调用耗时（毫秒） |
| `actual_latency_ms` | BIGINT | 实际耗时（实测全为 NULL） |
| `ok` | BOOLEAN | 本次调用是否成功 |
| `cancelled` | BOOLEAN | 是否被取消 |
| `http_status` | BIGINT | HTTP 状态码（成功 200；失败样本 503 / 429 / 403 / 502 / 500 / 504） |
| `error_class` | STRING | 错误类型：cancelled / upstream_5xx / timeout / unknown / rate_limit / upstream_4xx / network / parse |
| `error_msg` | STRING | 错误信息 |
| `prompt_tokens` | BIGINT | 输入 token 数 |
| `output_tokens` | BIGINT | 输出 token 数 |
| `extra` | STRING | 附加字段 JSON（含 unknown_enum 记录未识别的 phase） |
| `span_id` | STRING | 该次调用的 span id |
| `parent_span_id` | STRING | 父 span id（归到所属 hook / 主链路） |
| `intent` | STRING | 意图（取值同 agent_runs.intent） |
| `cost_usd` | DECIMAL(38,18) | 本次调用成本（美元；实测全为 NULL，预留列） |
| `pt` | STRING | 美东小时 yyyyMMddHH（America/New_York）= TO_CHAR(call_ts, yyyyMMddHH, America/New_York) |

### `dwd_llm_raw_hi`

llm_raw 按美东小时分区副本；pt = call_ts 的 America/New_York 小时(yyyyMMddHH)。由 ods_obs_observability_llm_raw_changelog_rt 整小时重建，供按小时裁剪读取

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `call_ts` | TIMESTAMP | LLM 调用时间（源主键 1/3，不可变）——★ pt 的取值来源 |
| `trace_id` | STRING | 链路 ID（源主键 2/3）——下游按它关联 |
| `span_id` | STRING | span ID（源主键 3/3） |
| `request` | STRING | LLM 请求体（大文本，体积主要来源；实测 ~9.3 KB/行、max 1.6 MB） |
| `response` | STRING | LLM 响应体（大文本；实测 ~0.9 KB/行） |
| `pt` | STRING | 美东小时 yyyyMMddHH（America/New_York，DST 自适应）= TO_CHAR(call_ts,...,America/New_York) |

### `dwd_sitin_event_hi`

SITIN 埋点实时明细（公共字段解析）：一条 Kafka 消息 = 一行，分区为美东事件小时 yyyyMMddHH

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `kafka_partition` | BIGINT | Kafka 分区号 |
| `kafka_offset` | BIGINT | 分区内偏移量 |
| `ingest_ms` | BIGINT | 入库时间戳毫秒 |
| `trace_id` | STRING | 链路追踪 ID |
| `track_id` | BIGINT | 埋点 SDK track_id，含负值不可当唯一键 |
| `event` | STRING | 事件名 |
| `event_type` | STRING | 埋点类型 |
| `distinct_id` | STRING | 埋点用户标识 |
| `event_time` | TIMESTAMP | 事件发生时间，美东墙上时间 |
| `event_time_ms` | BIGINT | 事件发生时间毫秒戳 |
| `ingest_lag_ms` | BIGINT | 入库延迟毫秒 |
| `event_hour_bj` | STRING | 事件发生时刻的北京小时 yyyyMMddHH |
| `lib_name` | STRING | SDK 类型 |
| `lib_method` | STRING | 埋点方式 |
| `lib_version` | STRING | SDK 版本 |
| `lib_detail` | STRING | SDK 埋点位置 |
| `is_login_id` | BOOLEAN | 是否登录态上报 |
| `properties` | STRING | 事件属性 JSON 原文 |
| `headers` | STRING | Kafka 消息头原文 |
| `raw_value` | STRING | 整条消息体原文 |
| `pt` | STRING | 分区字段，美东事件小时 yyyyMMddHH |

### `dwd_sitin_message_hi`

消息中心主表（PG message 实时镜像）按美东业务日分区副本；pt = TO_CHAR(created_at,\"yyyyMMdd\",\"America/New_York\")

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `message_id` | BIGINT | 消息唯一 id（Snowflake：41ms 时间戳 + 16 worker + 6 seq，时间有序≈append；全局唯一） |
| `chat_id` | STRING | 会话 id：chat:{pairKey}；pairKey = 两用户 id 升序拼接（minId:maxId）；渠道无关 |
| `channel` | STRING | 渠道：tim（后续扩展 ig / snap） |
| `dedup_key` | STRING | 入站去重键（TIM=MsgKey，IG=mid） |
| `out_idem_key` | STRING | 出站幂等键（回声落库时从 CloudCustomData._mc 回填） |
| `from_user_id` | BIGINT | 发送方用户 id |
| `to_user_id` | BIGINT | 接收方用户 id |
| `dh_user_id` | BIGINT | DH/女方人格账号（出站及女方相关时有值） |
| `sender_role` | STRING | 发件人身份（落库时物化，下游免查 user:info）：real_male / female_host / dh / unknown |
| `gender` | BIGINT | 发送方性别：1 男 / 2 女 / 3 非二元 / 0 未知 |
| `source_app` | BIGINT | 来源 App（user:info 的 appName 枚举；0 = unknown_app_name） |
| `content_type` | BIGINT | 归一化语义类型（由 msg_type+sub_type 归一）：1 文本 / 2 图片 / 3 语音 / 4 视频 / 5 自定义 / 6 礼物 / 99 其它 |
| `msg_type` | STRING | TIM 原始元素类型（保真） |
| `sub_type` | STRING | TIMCustomElem 的 Desc（保真） |
| `content` | STRING | 消息文本内容 |
| `transcript` | STRING | 富媒体转写文本（视频通话由 user-service 异步回填） |
| `transcript_status` | BIGINT | 转写状态：0 无需/未转 / 1 成功 / 2 失败放行 / 3 待回填 / 4 转写中 |
| `reply_to_message_id` | BIGINT | 引用（回复）的消息 id（无外键） |
| `reason_type` | STRING | 端上呼叫原因（仅男端），原样落库 |
| `source_tag` | STRING | 出站业务标签（分析审计用） |
| `biz_ext` | STRING | 消息级业务扩展（TIM CloudCustomData，JSON） |
| `client_ip` | STRING | 发送方 IP（TIM ClientIP） |
| `source_platform` | STRING | 来源平台（TIM OptPlatform） |
| `recalled` | BOOLEAN | 是否已撤回 |
| `recalled_at` | TIMESTAMP | 撤回时间 |
| `delivery_status` | STRING | 出站投递状态（仅 out）：sent / delivered / failed |
| `delivered_at` | TIMESTAMP | 投递成功时间 |
| `sent_at` | TIMESTAMP | 真实发送时刻（TIM MsgTime）—— 口径上「发送日」用它，不是 pt |
| `created_at` | TIMESTAMP | 落库时刻 —— ★ pt 的取值来源（美东业务日就由它换算） |
| `strategy` | STRING | 消息策略标签：normal_reply / male_dh_reply / timed_followup_minute / timed_followup_hour / timed_followup_day / chase_followup / pity_random_v2 / pity_random / greeting / manual_human / unknown；NULL = 系统/信令消息 |
| `pt` | STRING | 美东时区 yyyyMMddHH |

### `dwd_sitin_obs_event_hi`

observability events 当前态（一 span 一行），按事件时间 ts 的美东小时分区

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `ts` | TIMESTAMP | ⚠️ 缺注释 |
| `trace_id` | STRING | ⚠️ 缺注释 |
| `span_id` | STRING | ⚠️ 缺注释 |
| `parent_span_id` | STRING | ⚠️ 缺注释 |
| `ingested_at` | TIMESTAMP | ⚠️ 缺注释 |
| `event_version` | BIGINT | ⚠️ 缺注释 |
| `service` | STRING | ⚠️ 缺注释 |
| `env` | STRING | ⚠️ 缺注释 |
| `kind` | STRING | ⚠️ 缺注释 |
| `name` | STRING | ⚠️ 缺注释 |
| `phase` | STRING | ⚠️ 缺注释 |
| `outcome` | STRING | ⚠️ 缺注释 |
| `duration_ms` | BIGINT | ⚠️ 缺注释 |
| `error_class` | STRING | ⚠️ 缺注释 |
| `error_msg` | STRING | ⚠️ 缺注释 |
| `attributes` | STRING | ⚠️ 缺注释 |
| `pt` | STRING | 美东小时 yyyyMMddHH（由 ts 换算） |

> ⚠️ 有 16 个字段没有注释，模型只能靠猜。字段注释是取数 agent 的能力上限，建议回数仓补齐。

### `dwd_social_call_di`

社交域用户通话订单明细：由通话订单贴源表清洗而来，把 app_name 从数字码退化成产品名称， 并统一了通话类型 / 状态 / 金额的口径。做通话时长、接通率、女方收入类分析应优先用这张表， 而不是直接用 ODS 贴源表。

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `id` | BIGINT | 通话订单 ID，业务主键；唯一 |
| `male_user_id` | BIGINT | 男方用户 ID，发起或付费方，同时是用户归属关联键；键，非维度 |
| `female_user_id` | BIGINT | 女方用户 ID，被叫或收益方；键，非维度 |
| `create_user_id` | BIGINT | 发起方用户 ID（源值原样保留，不作 App 归属键）；键，非维度 |
| `app_name` | STRING | 男方用户所属产品名称；无匹配为 unknown |
| `order_type` | STRING | 通话类型；VIDEO_CALL / MOCK_VIDEO / VOICE_CALL；非通话值 REFERRAL_BONUS/UNRECOGNIZED 会出现在部分分区（未剔除）；AI_PERSONA 代码有、实测 0 行。注意： 取通话口径用白名单，接通率只许用 VIDEO_CALL |
| `status` | STRING | 注意： 结算状态（不是接通状态）；PAID / INIT / MISS_CALL / CALL_BACK；PAID = 订单已结算关闭，近 7 天 VIDEO_CALL 的 PAID 有 48.2% 是 0 秒空单 |
| `reason_type` | STRING | 结束或未接原因（一列多义：含非通话收益码）；INIT 未接通时为空。 权威 = proto CallOrderFinishReasonType |
| `call_duration` | BIGINT | 总通话时长，单位秒；免费时长不额外叠加；源值为空输出 0；异常值 -1 保留 |
| `free_call_duration` | BIGINT | 免费额度，单位秒；注意： 不是普通「免费额度」：仅当男方是订阅会员时才触发分段计价 —— 这段秒数女方只按 subscriber_free_video_price(0.4/分钟) 计（源表文档「结算公式定论」②） |
| `amount` | DECIMAL(19,4) | 女方收益，单位美元（注意： 不是男方支付金额，代码注释明写存在「男方扣减但女方未加钱 → amount = 0」）；注意： 三段计价（release/online finish()，实测 100% 收口）：① 女发起（create_user_id = female_user_id）0.2×biz；② 男会员+免费额度 0.4×fbiz + price×pbiz；③ 正常 price×biz → 精确取数直接用本字段，别用 price 复算；近 7 天 0 秒单为 0，全表有 187 行例外 |
| `price` | DECIMAL(19,4) | 每分钟单价，单位美元；注意： 结算时按配置/AB 实验重算的快照，非固定费率表；MOCK_VIDEO 的 price 是由客户端总额 ÷ biz 反推的导出值；且并非总是最后用于算 amount 的价（女发起/会员免费两档会绕过它）；计费分钟数 = floor(秒/60) + (秒%60>=30?1:0) |
| `call_order_rank` | BIGINT | 下单时女方视频质量等级快照，取值 0-5；底表可空，业务取不到时通常写 0 |
| `created_at` | STRING | 通话发起时间；格式 yyyy-MM-dd HH:mi:ss |
| `updated_at` | STRING | 通话记录更新时间；格式 yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 业务日期，格式 yyyyMMdd |

### `dwd_social_message_di`

DWD 社交域消息中心消息明细表，一条消息一行；收发双方性别与 App 由用户维表按发送日快照退化、发送方身份与平台取源侧物化值、枚举名称化、时间美东字符串，pt 为发送日（美东）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `message_id` | BIGINT | 消息 ID，业务主键；Snowflake 64-bit，同会话内时间有序，全局唯一 |
| `chat_id` | STRING | 会话 ID：chat:{小id:大id}（十进制串按字典序拼接，非数值序），渠道无关 |
| `channel` | STRING | 渠道名称：tim（后续扩展 ig / snap） |
| `source_platform` | STRING | 发送端平台（TIM OptPlatform）：iOS、Android、iPad、Web（PWA 网页端）、RESTAPI（服务端代发）；空值归 unknown |
| `dedup_key` | STRING | 入站去重键（TIM 为 MsgKey），与 chat_id、channel 组合唯一 |
| `out_idem_key` | STRING | 出站幂等键，出站消息回声落库时回填；直发消息为空 |
| `from_user_id` | BIGINT | 发送方用户 ID |
| `to_user_id` | BIGINT | 接收方用户 ID |
| `dh_user_id` | BIGINT | 出站代发消息的人格账号 ID；直发消息为空 |
| `from_role` | STRING | 发送方角色名称（源 sender_role 物化值）：real_male 真人男、female_host 真人女、dh 数字人、unknown 未知 |
| `from_gender` | STRING | 发送方性别名称（维表发送日快照）：male（源码值 1）、female（2）、non_binary（3）、unknown（0 或缺失） |
| `from_app_name` | STRING | 发送方所属产品名称（维表发送日快照）；无匹配为 unknown |
| `to_gender` | STRING | 接收方性别名称（维表发送日快照）：male（源码值 1）、female（2）、non_binary（3）、unknown（0 或缺失） |
| `to_app_name` | STRING | 接收方所属产品名称（维表发送日快照）；无匹配为 unknown |
| `content_type` | STRING | 内容类型名称：text（源码值 1）、image（2）、voice（3）、video（4 预留）、custom（5）、gift（6）、other（99 或未识别） |
| `msg_type` | STRING | TIM 原始元素类型（原样保真；缺失为 unknown） |
| `sub_type` | STRING | TIM 自定义消息子类型（Desc 原样保真，仅 TIMCustomElem 有值）；空 Desc 的通话信令由源侧归一为 av_call |
| `content` | STRING | 消息正文，按 msg_type 提取：文本为原文、图片为最优 URL（缩略图优先）、语音为 URL、自定义为 Data 原样 JSON、其余为空 |
| `transcript` | STRING | 富媒体转写文本（异步回填）：语音 ASR、图片视觉描述、视频通话摘要（由 user-service 生成） |
| `transcript_status` | STRING | 转写状态名称：not_required 无需或未转（源码值 0）、success 成功（1）、failed_passthrough 失败放行（2）、pending 待回填（3）、running 转写中（4）、unknown 未知 |
| `source_tag` | STRING | 出站业务标签：greeting、normal_reply、green-auto-send、report-reply、male-dh-reply 等；直发消息为空 |
| `biz_ext` | STRING | 消息级业务扩展 JSON，常见键：isAiReply、isLastSegment、replyMode、replyKind、from 等 |
| `client_ip` | STRING | 发送方 IP（TIM ClientIP；服务端发送时为调用方服务器 IP） |
| `send_time` | STRING | 真实发送时刻（TIM MsgTime），yyyy-MM-dd HH:mi:ss，美东时间 |
| `create_time` | STRING | 落库时刻，yyyy-MM-dd HH:mi:ss，美东时间 |
| `pt` | STRING | 业务日期，格式 yyyyMMdd；美东业务日，等于 send_time 的日期 |

### `dwd_social_message_task_di`

消息风控任务表：一行一个任务（黄红判定 pending、探针 probe、社交卡授权 social_auth 等），活动与归档合并，按任务创建日分区

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `task_id` | BIGINT | 任务 ID（活动表 id、归档表 task_id），业务主键，唯一 |
| `conversation_id` | STRING | 所属会话 ID |
| `user_id` | BIGINT | 任务所属女用户 ID |
| `target_user_id` | BIGINT | 聊天对方（男）用户 ID |
| `task_type` | STRING | 任务类型：pending、probe、video_tips、social_auth、rollback |
| `status` | STRING | 风险等级快照（非任务状态）：GREEN、YELLOW、RED、GREEN_AUTO_SENDING |
| `probe_type` | STRING | 探针类型（probe 专用）：voice、selfie；其它任务为空 |
| `message_id` | BIGINT | 消息中心消息 ID（msgcenter_message_id），用于关联 dwd_sitin_message_hi.message_id；非消息类任务为空 |
| `trigger_message_id` | STRING | 源表触发消息 ID（TIM 口径原值，与 message_id 不是一套 ID） |
| `completion_reason` | STRING | 任务完成原因：TIMEOUT、AUTO_SENT、ESCALATED、COMPLETED 等；活动任务为空 |
| `is_archived` | INT | 是否已归档：1 已归档（来自 completed 表）、0 活动任务 |
| `task_created_at` | STRING | 任务创建时间，美东 yyyy-MM-dd HH:mi:ss |
| `task_completed_at` | STRING | 任务完成时间，美东 yyyy-MM-dd HH:mi:ss；活动任务为空 |
| `pt` | STRING | 任务创建日 yyyyMMdd（美东） |

### `dwd_social_online_session_di`

DWD 社交域素人设备在线会话明细表，一条已闭合会话一行；平台归一、时间为美东字符串，pt 为会话开始日（美东）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `record_id` | STRING | 源会话 ID（ULID），业务主键，唯一 |
| `user_id` | BIGINT | 素人用户 ID，对应 userinfo.user_id |
| `platform` | STRING | 平台名称：IG（源 IG 与 INSTAGRAM 合并）、SNAPCHAT 及后续新增平台原样保留，空值归 unknown |
| `online_duration` | DECIMAL(19,4) | 会话时长，单位秒，等于 disconnect_time 减 connect_time，由源 duration_ms 除以 1000 |
| `connect_time` | STRING | 会话开始时间（设备 WS 上线），yyyy-MM-dd HH:mi:ss，美东时间 |
| `disconnect_time` | STRING | 会话结束时间（WS 断开），yyyy-MM-dd HH:mi:ss，美东时间 |
| `create_time` | STRING | 会话记录落库时间（断开时写入），yyyy-MM-dd HH:mi:ss，美东时间 |
| `pt` | STRING | 业务日期，格式 yyyyMMdd；等于 connect_time 的美东日期 |

### `dwd_social_swipe_di`

DWD 社交域男性划卡行为明细表，一条划卡记录一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `record_id` | BIGINT | 源记录 ID，溯源 male_swipe_record.record_id（源表主键 record_id + swipe_time） |
| `male_user_id` | BIGINT | 划卡男用户 ID |
| `app_name` | STRING | 男方用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；无匹配为 unknown |
| `target_id` | BIGINT | 被划目标用户 ID（target_type = female_user 为真人女用户、dh_card 为数字人用户），均来自 userinfo |
| `target_type` | STRING | 目标类型名称：female_user（源码值 1）、dh_card（源码值 3）；未识别为 unknown |
| `is_like` | BOOLEAN | 是否右滑喜欢；true = 右滑，false = 左滑 |
| `view_duration` | DECIMAL(19,4) | 卡片浏览时长，单位秒，保留毫秒（源为毫秒） |
| `swipe_time` | STRING | 划卡时间，yyyy-MM-dd HH:mi:ss，美东时间；源为毫秒 epoch |
| `card_type` | STRING | 卡片类型名称：online_real（源码值 1）、offline_real（源码值 2）、dh（源码值 3）；未识别为 unknown |
| `created_at` | STRING | 记录落库时间，yyyy-MM-dd HH:mi:ss，美东时间 |
| `pt` | STRING | 业务日期，格式 yyyyMMdd |

### `dwd_social_user_block_di`

用户拉黑关系表：一行一次拉黑（blocker 拉黑 blocked），按拉黑日分区，近 120 天滚动重写以同步解除状态

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `block_id` | BIGINT | 拉黑记录 ID（源 user_block.id），业务主键，唯一 |
| `blocker_user_id` | BIGINT | 拉黑方用户 ID（源 user_id，男方） |
| `blocked_user_id` | BIGINT | 被拉黑方用户 ID（源 target_id，女方） |
| `is_active` | INT | 当前是否仍拉黑：1 未解除、0 已解除 |
| `created_at` | STRING | 拉黑时间，美东 yyyy-MM-dd HH:mi:ss |
| `deleted_at` | STRING | 解除拉黑时间，美东 yyyy-MM-dd HH:mi:ss；未解除为空 |
| `pt` | STRING | 拉黑日 yyyyMMdd（美东） |

### `dwd_social_user_swipe_di`

Dora 用户划卡历史明细表，一条划卡记录一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `record_id` | BIGINT | 源记录 ID（user_swipe_history.id） |
| `source_event_id` | STRING | 源划卡事件幂等键 |
| `swipe_user_id` | BIGINT | 划卡男用户 ID |
| `target_user_id` | BIGINT | 被划目标用户 ID |
| `target_type` | STRING | 目标类型：pwa（真人女）/ dh（数字人） |
| `card_type` | STRING | 卡片类型：online_real / offline_real / dh |
| `swipe_action` | BIGINT | 划卡动作：1 右滑，2 左滑 |
| `view_duration_ms` | BIGINT | 卡片浏览时长，毫秒 |
| `swipe_time` | STRING | 划卡时间，yyyy-MM-dd HH:mi:ss，美东 |
| `target_username` | STRING | 划卡当刻目标用户名快照 |
| `create_time` | STRING | 记录落库时间，yyyy-MM-dd HH:mi:ss，美东 |
| `match_status` | BIGINT | 匹配状态：0=NONE，1=INSTANT，2=DELAYED |
| `matched_time` | STRING | 匹配完成时间，yyyy-MM-dd HH:mi:ss，美东；未匹配为 NULL |
| `update_time` | STRING | 记录更新时间，yyyy-MM-dd HH:mi:ss，美东 |
| `pt` | STRING | 划卡日期 yyyyMMdd（美东） |

### `dwd_trade_ai_cost_di`

每日推理成本汇总（来源飞书多维表格；按成本日期分区，每次全量重刷）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `cost_date` | STRING | 成本日期（美国时间），yyyy-MM-dd |
| `llm_before_discount_amount` | DECIMAL(19,4) | 每日 LLM 推理成本，折前（美元） |
| `llm_after_discount_amount` | DECIMAL(19,4) | 每日 LLM 推理成本，折后（美元） |
| `ai_asset_before_discount_amount` | DECIMAL(19,4) | AI 素材推理成本，折前（美元） |
| `ai_asset_after_discount_amount` | DECIMAL(19,4) | AI 素材推理成本，折后（美元） |
| `coding_before_discount_amount` | DECIMAL(19,4) | 员工 coding 推理成本，折前（美元） |
| `coding_after_discount_amount` | DECIMAL(19,4) | 员工 coding 推理成本，折后（美元） |
| `pt` | STRING | 成本日期（美国时间），yyyyMMdd |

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
| `order_status` | STRING | 订单状态：Success 等（源 Order status，20260929 起有值） |
| `customer_id` | STRING | Clink 客户号（源 Customer ID，可能为空，20260929 起有值） |
| `ip_country` | STRING | IP 国家（源 IP country，可能为空，20260929 起有值） |
| `created_time_utc` | STRING | 交易创建时间（UTC 原文，源 Created time (UTC)，20261109 起新增） |
| `settlement_time_utc` | STRING | 结算时间（UTC 原文，源 Settlement time (UTC)，20261109 起新增，可能为空） |
| `charge_created_time` | STRING | 扣款/charge 创建时间（源 Charge created time，20261120 起有值，可能为空） |
| `charge_created_time_utc` | STRING | 扣款/charge 创建时间（UTC 原文，源 Charge created time (UTC)，20261120 起有值，可能为空） |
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

商业化营收的支付明细事实表：把三条互不相干的支付链路（iOS 内购、Android 内购、 unified 三方网关/信用卡）union all 成一张同构明细，统一 pay_source / channel / amount / app_name 口径，供 ads_core_index_di（按 App）与 ads_commercialization_di（分渠道含抽成）汇总。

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
| `amount` | DECIMAL(19,4) | 支付金额，美元；Unified 为真实金额，IAP 取自商品价目表最新分区（2026-09-29 起），未命中为 0 |
| `is_new_user` | INT | 是否新用户：1 是，0 否（支付日与 userinfo.created_at 同天） |
| `pay_time` | STRING | 支付时间，yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 支付日期，yyyyMMdd |

### `dwd_trade_pwa_balance_change_di`

DWD 交易域女端（PWA）用户美元余额变动流水明细表，一条余额变动流水一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `record_id` | BIGINT | 源记录 ID，溯源 pwa_user_balance_change_history.id，全表唯一 |
| `from_user_id` | BIGINT | 资金来源方：入账为付款方（如男方），出账为本人；系统类 / 无来源为 -1、0 或本人 |
| `to_user_id` | BIGINT | 资金接收方：入账为余额归属人（女端收款），出账为对手方；无对手方为 -1、0 或本人 |
| `change_type` | STRING | 余额变动类型（PWA_USER_BALANCE_CHANGE_TYPE_*），含义见脚本头注释 |
| `balance_change` | DECIMAL(19,4) | 本次变动额，美元；正数入账、负数出账；最多 4 位小数 |
| `left_balance` | DECIMAL(19,4) | 变动后余额，美元；为 user_balance 按 balance_type 子账户（video/ai_persona/referral_bonus）快照，非账户总额 |
| `call_order_id` | BIGINT | 通话订单 ID（user_call_order.id），通话结算类流水写入 |
| `ins_exchange_order_id` | BIGINT | INS 兑换订单 ID（user_ins_exchange_order.id），INS 类流水写入 |
| `ext_id` | STRING | 外部/业务扩展 ID，回指来源单据；主要为 PWA4 流水携带 |
| `created_at` | STRING | 余额变动时间，yyyy-MM-dd HH:mi:ss，不做时区转换 |
| `pt` | STRING | 业务日期，格式 yyyyMMdd |

### `dwd_trade_pwa_message_revenue_di`

DWD 交易域女端（PWA）AI Persona 消息收益明细表，一条消息收益记录一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `record_id` | BIGINT | 源记录 ID，溯源 ai_persona_message_revenue.id，全表唯一 |
| `female_user_id` | BIGINT | 收益方用户 ID（女方，PWA 端） |
| `male_user_id` | BIGINT | 对话男方用户 ID |
| `session_key` | STRING | 会话键，女方与男方用户 ID 小号在前、下划线拼接 |
| `msg_index` | BIGINT | 会话内消息循环序号 1..20（仅 tim 来源）；其他来源恒 0 |
| `source` | STRING | 消息来源：tim dating app、ce IG CE、ig IG 托管、pwa4 Sitin4.0 |
| `msg` | STRING | 消息内容（男方侧）；ce、pwa4 来源为空 |
| `ai_msg` | STRING | AI 消息内容；ce、pwa4 来源为空 |
| `amount` | DECIMAL(19,4) | 消息收益金额，美元；源单位为 1/10000 美元；负数表示冲正/扣回 |
| `ce_request_id` | BIGINT | CE 请求发起方用户 ID，等于 male_user_id 或 female_user_id（仅 ce 来源） |
| `created_at` | STRING | 记录创建时间，yyyy-MM-dd HH:mi:ss，不做时区转换 |
| `updated_at` | STRING | 记录更新时间，yyyy-MM-dd HH:mi:ss，不做时区转换 |
| `pt` | STRING | 业务日期，格式 yyyyMMdd |

### `dwd_trade_refund_di`

商业化营收的退款明细事实表：把三条链路的退款（iOS 内购退款、Android 内购退款、 unified 网关退款）union all 成同构明细，供 ads_core_index_di / ads_commercialization_di 计算 refund_amount / refund_count / refund_rate / 净营收。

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
| `amount` | DECIMAL(19,4) | 退款金额，美元，正数；Unified 为真实金额，IAP 取自商品价格维表最新分区（2026-09-29 起），未命中为 0 |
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
| `payment_date` | STRING | 支付日期（UTC+8，源值原样保留），yyyy-MM-dd |
| `payment_time` | STRING | 支付时间（UTC+8，源值原样保留），HH:mm:ss |
| `payment_datetime_et` | STRING | 支付时间（美东），由 payment_date + payment_time 按 UTC+8 换算，yyyy-MM-dd HH:mm:ss |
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
| `tax_type` | STRING | 税类型（源 Tax type）；实测 2026-11-02 pt 20260901~20261021 共 13,365 行全为 NULL，列已建但上游未给值，勿当有效数据用 |
| `iof_amount` | DECIMAL(19,10) | IOF 金额（源 IOF Amount）；实测 2026-11-02 pt 20260901~20261021 共 13,365 行全为 NULL，勿当有效数据用 |
| `iof_amount_settle` | DECIMAL(19,10) | IOF 金额（结算币种，源 IOF Amount (Settlement Currency)）；实测全为 NULL，勿当有效数据用 |
| `iof_currency` | STRING | IOF 币种（源 IOF Currency）；实测全为 NULL，勿当有效数据用 |
| `payment_method_country` | STRING | 支付方式国家（源 Payment Method Country） |
| `order_description` | STRING | 订单描述（源 Order Description，20261106 起新增，可能为空） |
| `pt` | STRING | 支付日期（美东），yyyyMMdd |

### `dwd_trade_withdraw_audit_di`

DWD 交易域提现自动审批审计明细表，一条审计记录一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `record_id` | BIGINT | 审计记录 ID，源自 withdraw_auto_approve_audit.id，主键 |
| `withdraw_id` | BIGINT | 提现单 ID，关联 dwd_trade_withdraw_di.withdraw_id；每单至多一行 |
| `user_id` | BIGINT | 提现用户 ID（女方） |
| `app_name` | STRING | 用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；未命中为 unknown |
| `amount` | DECIMAL(19,4) | 提现金额，美元 |
| `ab_group` | BIGINT | AB 实验分组：userId 个位数（0-9），仅实验组（auto_approve_digits）才会被自动处理 |
| `decision` | STRING | 决策结果：APPROVE 自动批、REJECT 自动拒、HUMAN 转人工 |
| `reason` | STRING | 决策原因：whitelist_hit 白名单命中、shadow_ban 影子封禁自动拒、ab_control_group 对照组、allow_payment_false、regulation、face_low、age_high、first_order、user_amount_limit_24h 用户 24h 额度熔断、haipay_balance_low、haipay_balance_unknown、concurrent_decision 并发锁冲突等；另有 *_query_failed、*_noop_or_failed 兜底原因 |
| `dry_run` | BOOLEAN | 是否模拟：true=只记录本会怎么判、未真正翻状态；false=真实执行 |
| `snapshot` | STRING | 决策时上下文快照 JSON，含 amount_limit_24h 当时生效的用户 24h 自动批上限 |
| `audit_time` | STRING | 审计时间，yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 审计日期，yyyyMMdd |

### `dwd_trade_withdraw_di`

DWD 交易域用户提现/打款任务明细表，一笔提现申请一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `withdraw_id` | BIGINT | 提现单 ID，源自 user_withdraw_task.id，业务主键 |
| `user_id` | BIGINT | 提现用户 ID（女方） |
| `app_name` | STRING | 用户所属产品名称，由 userinfo.app_name 经 dim_pub_app_df 映射；未命中为 unknown |
| `channel` | STRING | 打款渠道：paypal、haipay；空值输出 unknown |
| `provider_withdraw_id` | STRING | 渠道方打款单号 |
| `status` | STRING | 任务状态：PENDING 待审核、APPROVED 待出金、SENDING 出金中、FINISHED 完成、FAILED 失败、REJECTED 拒绝、UNKNOWN 待人工处理 |
| `earning_type` | STRING | 收益来源类型：video 视频、ai_persona AI 人设、referral_bonus 推荐奖励 |
| `cashout_source` | STRING | 提现来源场景：NORMAL 常规、SIGN_UP 注册、ONBOARDING 新手引导；决定 HaiPay 打款路由 |
| `amount` | DECIMAL(19,4) | 提现金额，美元 |
| `ai_persona_amount` | DECIMAL(19,4) | 合并提现时从 ai_persona 池冻结的金额（video 部分 = amount 减此值）；单池提现为空 |
| `is_allow_payment` | INT | 是否允许打款：1 是，0 否；0 为可提现不打款（命中 shadow-ban 或风控 deny），即便批了也不会打钱 |
| `reason` | STRING | 失败或说明原因，自由文本（如 PayPal batch status: DENIED、No PayPal account bound）；无为空 |
| `ext` | STRING | 扩展信息 JSON：raw_resp 渠道原始响应或 payout_item 打款详情 |
| `create_time` | STRING | 任务创建时间，yyyy-MM-dd HH:mi:ss |
| `update_time` | STRING | 任务更新时间，yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 创建日期，yyyyMMdd |

### `dwd_traffic_af_event_di`

AF/Adjust 回传事件；与 PG records_YYYYMM 的 16 个业务字段一致；pt=事件时间美东日；event_time 为空的行不进入

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `source` | STRING | AF media_source / Adjust network；与 media_source 同值 |
| `app_id` | STRING | 应用 ID：AF 为 bundle_id/app_id，Adjust 为数字 app_id |
| `event_name` | STRING | 事件名，如 af_purchase、ad_purchase、af_complete_registration |
| `event_time` | STRING | 事件时间原值：AF 为 UTC 字符串，Adjust 为 unix 秒；pt 分区另按美东事件日 |
| `revenue` | DECIMAL(19,4) | USD 收入 |
| `currency` | STRING | 金额币种，当前基本为 USD |
| `campaign` | STRING | 投放计划名称 |
| `media_source` | STRING | 媒体源，与 source 同值 |
| `ad_id` | STRING | 广告 ID：AF af_ad_id；Adjust 为空，ID 在 payload.adgroup |
| `adset` | STRING | 广告组名称：AF af_adset；Adjust 为空，广告组在 payload.adgroup |
| `country` | STRING | 国家/地区代码：AF 通常为空，Adjust 有 country |
| `device_id` | STRING | 广告标识：AF advertising_id/idfa；Adjust advertising_id |
| `install_time` | STRING | 安装时间原值：AF UTC 字符串，Adjust unix 秒 |
| `is_retargeting` | BIGINT | 是否再营销：1 是，0 否 |
| `payload` | STRING | 原始参数 JSON；click 等未展开字段从这里取 |
| `created_at` | STRING | 回传入队时间，北京时间 yyyy-MM-dd HH:mm:ss |
| `pt` | STRING | 事件日期（America/New_York）yyyyMMdd；只由 event_time 转换，event_time 为空的行不进入 |

### `dwd_traffic_xmp_ad_di`

XMP 三渠道广告粒度投放明细（天×账户×系列×广告组×广告×产品×平台×包名；不含 geo）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `channel` | STRING | 渠道：facebook / google / tiktok（XMP module 原值） |
| `account_id` | STRING | 广告账户 ID |
| `account_name` | STRING | 广告账户名称 |
| `campaign_id` | STRING | 广告系列 ID |
| `campaign_name` | STRING | 广告系列名称 |
| `adset_id` | STRING | 广告组 ID（Google 为 ad group） |
| `adset_name` | STRING | 广告组名称 |
| `ad_id` | STRING | 广告 ID |
| `ad_name` | STRING | 广告名称 |
| `app_name` | STRING | 产品名称，由 dim_pub_app_df 按 store_package_id + platform 映射；无匹配为 unknown |
| `platform` | STRING | 应用平台：ios / android（XMP os 原值） |
| `store_package_id` | STRING | 商店包名 |
| `product_id` | STRING | XMP 产品 ID |
| `product_name` | STRING | XMP 产品名称 |
| `currency` | STRING | 消耗币种（当前均为 USD，未做汇率换算） |
| `spend` | DECIMAL(19,6) | 买量消耗，XMP cost 原值；对账、ROI 用这个 |
| `impressions` | BIGINT | 展示次数 |
| `clicks` | BIGINT | 点击次数 |
| `installs` | BIGINT | 安装数，XMP mobile_app_install 原值 |
| `conversions` | DECIMAL(19,6) | 平台主转化次数：Google 取 conversion，TikTok 取 conversion，Facebook 无统一口径为空；不要和 installs 相加 |
| `conversions_value` | DECIMAL(19,6) | 转化价值：Facebook 取 purchase_value，Google 取 conversions_value，TikTok 取 total_purchase_value |
| `purchase_cnt` | BIGINT | 付费次数：Facebook 取 purchase，TikTok 取 total_purchase，Google 为空 |
| `purchase_value` | DECIMAL(19,6) | 付费金额：Facebook 取 purchase_value，TikTok 取 total_purchase_value，Google 为空 |
| `af_revenue` | DECIMAL(19,6) | AppsFlyer 归因收入 |
| `af_profit` | DECIMAL(19,6) | AppsFlyer 利润 |
| `ctr` | DECIMAL(19,6) | 点击率原值；不可累加，汇总用 sum(clicks) / sum(impressions) 重算 |
| `cpc` | DECIMAL(19,6) | 单次点击成本原值；不可累加，汇总用 sum(spend) / sum(clicks) 重算 |
| `cpm` | DECIMAL(19,6) | 千次展示成本原值；不可累加，汇总用 sum(spend) / sum(impressions) * 1000 重算 |
| `af_total_roas` | DECIMAL(19,6) | AppsFlyer 累计 ROAS 原值；不可累加，汇总用 sum(af_revenue) / sum(spend) 重算 |
| `af_margin` | DECIMAL(19,6) | AppsFlyer 利润率原值；不可累加 |
| `pt` | STRING | 广告日期 yyyyMMdd，账户时区（UTC+8） |

### `dwd_traffic_xmp_adset_di`

XMP 三渠道广告组粒度投放明细（天×账户×系列×广告组×广告×产品×平台×包名；不含 geo）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `channel` | STRING | 渠道：facebook / google / tiktok（XMP module 原值） |
| `account_id` | STRING | 广告账户 ID |
| `account_name` | STRING | 广告账户名称 |
| `campaign_id` | STRING | 广告系列 ID |
| `campaign_name` | STRING | 广告系列名称 |
| `adset_id` | STRING | 广告组 ID（Google 为 ad group） |
| `adset_name` | STRING | 广告组名称 |
| `app_name` | STRING | 产品名称，由 dim_pub_app_df 按 store_package_id + platform 映射；无匹配为 unknown |
| `platform` | STRING | 应用平台：ios / android（XMP os 原值） |
| `store_package_id` | STRING | 商店包名 |
| `product_id` | STRING | XMP 产品 ID |
| `product_name` | STRING | XMP 产品名称 |
| `currency` | STRING | 消耗币种（当前均为 USD，未做汇率换算） |
| `spend` | DECIMAL(19,6) | 买量消耗，XMP cost 原值；对账、ROI 用这个 |
| `impressions` | BIGINT | 展示次数 |
| `clicks` | BIGINT | 点击次数 |
| `installs` | BIGINT | 安装数，XMP mobile_app_install 原值 |
| `conversions` | DECIMAL(19,6) | 平台主转化次数：Google 取 conversion，TikTok 取 conversion，Facebook 无统一口径为空；不要和 installs 相加 |
| `conversions_value` | DECIMAL(19,6) | 转化价值：Facebook 取 purchase_value，Google 取 conversions_value，TikTok 取 total_purchase_value |
| `purchase_cnt` | BIGINT | 付费次数：Facebook 取 purchase，TikTok 取 total_purchase，Google 为空 |
| `purchase_value` | DECIMAL(19,6) | 付费金额：Facebook 取 purchase_value，TikTok 取 total_purchase_value，Google 为空 |
| `af_revenue` | DECIMAL(19,6) | AppsFlyer 归因收入 |
| `af_profit` | DECIMAL(19,6) | AppsFlyer 利润 |
| `ctr` | DECIMAL(19,6) | 点击率原值；不可累加，汇总用 sum(clicks) / sum(impressions) 重算 |
| `cpc` | DECIMAL(19,6) | 单次点击成本原值；不可累加，汇总用 sum(spend) / sum(clicks) 重算 |
| `cpm` | DECIMAL(19,6) | 千次展示成本原值；不可累加，汇总用 sum(spend) / sum(impressions) * 1000 重算 |
| `af_total_roas` | DECIMAL(19,6) | AppsFlyer 累计 ROAS 原值；不可累加，汇总用 sum(af_revenue) / sum(spend) 重算 |
| `af_margin` | DECIMAL(19,6) | AppsFlyer 利润率原值；不可累加 |
| `pt` | STRING | 广告日期 yyyyMMdd，账户时区（UTC+8） |

### `dwd_traffic_xmp_campaign_di`

XMP 三渠道广告系列粒度投放明细（天×账户×系列×广告组×广告×产品×平台×包名；不含 geo）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `channel` | STRING | 渠道：facebook / google / tiktok（XMP module 原值） |
| `account_id` | STRING | 广告账户 ID |
| `account_name` | STRING | 广告账户名称 |
| `campaign_id` | STRING | 广告系列 ID |
| `campaign_name` | STRING | 广告系列名称 |
| `app_name` | STRING | 产品名称，由 dim_pub_app_df 按 store_package_id + platform 映射；无匹配为 unknown |
| `platform` | STRING | 应用平台：ios / android（XMP os 原值） |
| `store_package_id` | STRING | 商店包名 |
| `product_id` | STRING | XMP 产品 ID |
| `product_name` | STRING | XMP 产品名称 |
| `currency` | STRING | 消耗币种（当前均为 USD，未做汇率换算） |
| `spend` | DECIMAL(19,6) | 买量消耗，XMP cost 原值；对账、ROI 用这个 |
| `impressions` | BIGINT | 展示次数 |
| `clicks` | BIGINT | 点击次数 |
| `installs` | BIGINT | 安装数，XMP mobile_app_install 原值 |
| `conversions` | DECIMAL(19,6) | 平台主转化次数：Google 取 conversion，TikTok 取 conversion，Facebook 无统一口径为空；不要和 installs 相加 |
| `conversions_value` | DECIMAL(19,6) | 转化价值：Facebook 取 purchase_value，Google 取 conversions_value，TikTok 取 total_purchase_value |
| `purchase_cnt` | BIGINT | 付费次数：Facebook 取 purchase，TikTok 取 total_purchase，Google 为空 |
| `purchase_value` | DECIMAL(19,6) | 付费金额：Facebook 取 purchase_value，TikTok 取 total_purchase_value，Google 为空 |
| `af_revenue` | DECIMAL(19,6) | AppsFlyer 归因收入 |
| `af_profit` | DECIMAL(19,6) | AppsFlyer 利润 |
| `ctr` | DECIMAL(19,6) | 点击率原值；不可累加，汇总用 sum(clicks) / sum(impressions) 重算 |
| `cpc` | DECIMAL(19,6) | 单次点击成本原值；不可累加，汇总用 sum(spend) / sum(clicks) 重算 |
| `cpm` | DECIMAL(19,6) | 千次展示成本原值；不可累加，汇总用 sum(spend) / sum(impressions) * 1000 重算 |
| `af_total_roas` | DECIMAL(19,6) | AppsFlyer 累计 ROAS 原值；不可累加，汇总用 sum(af_revenue) / sum(spend) 重算 |
| `af_margin` | DECIMAL(19,6) | AppsFlyer 利润率原值；不可累加 |
| `pt` | STRING | 广告日期 yyyyMMdd，账户时区（UTC+8） |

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

## DWS（18 张）

### `dws_ab_user_behavior_di`

AB实验用户日行为宽表（稀疏，只存当天有行为的用户）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `experiment_id` | BIGINT | 实验 ID |
| `user_id` | BIGINT | 用户 ID（PG user_id / 事件 user_unique_id 转 bigint） |
| `app_id` | BIGINT | App 编号，同 dwd_ab_enrollment_di.app_id |
| `group_id` | BIGINT | 分组 ID |
| `launch_count` | BIGINT | app_launch 次数 |
| `msg_send_count` | BIGINT | 发消息条数 |
| `msg_receive_count` | BIGINT | 收消息条数 |
| `chat_round_count` | BIGINT | 对话轮数 |
| `new_chat_target_count` | BIGINT | 当天首次出现的聊天对象数 |
| `session_duration_sec` | DECIMAL(19,4) | 使用时长，秒，单次上限 10800 |
| `pay_count` | BIGINT | 支付成功笔数 |
| `pay_amount` | DECIMAL(19,4) | 付费金额，美元 |
| `dtc_pay_amount` | DECIMAL(19,4) | 三方支付金额，美元 |
| `like_count` | BIGINT | 右滑次数 |
| `pwa_like_count` | BIGINT | pwa 卡片右滑次数 |
| `dh_like_count` | BIGINT | dh 卡片右滑次数 |
| `pwa_swipe_count` | BIGINT | pwa 卡片划卡次数 |
| `dh_swipe_count` | BIGINT | dh 卡片划卡次数 |
| `swipe_count` | BIGINT | 划卡次数 |
| `call_duration_sec` | DECIMAL(19,4) | 视频通话时长，秒，单次上限 3600 |
| `block_flag` | TINYINT | 当天是否拉黑过 |
| `report_flag` | TINYINT | 当天是否举报过 |
| `d1_retain_flag` | TINYINT | 24-48h 内是否 app_launch |
| `d3_retain_flag` | TINYINT | 72-96h 内是否 app_launch |
| `d7_retain_flag` | TINYINT | 168-192h 内是否 app_launch |
| `d1_chat_flag` | TINYINT | 24-48h 内是否发过消息 |
| `updated_time` | STRING | 本行最后更新时间，美东 yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 美东日期 yyyyMMdd |

### `dws_female_feature_df`

女端用户标签

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户ID（= ES 文档 _id） |
| `longitude` | DOUBLE | 经度；源表实测大面积 NULL（pt=20261011 女端非空仅 2.29%） |
| `latitude` | DOUBLE | 纬度；源表实测大面积 NULL（同 longitude） |
| `video_ring_exposure_count` | BIGINT | 近7日恋爱铃被曝光次数（女端） |
| `video_ring_click_count` | BIGINT | 近7日恋爱铃被点击次数（女端） |
| `video_ring_ctr` | DOUBLE | 近7日恋爱铃CTR（女端）（点击次数 / 曝光次数） |
| `video_connect_recieve_cnt` | BIGINT | 近7日收到视频来电次数（女端） |
| `video_connect_succ_cnt` | BIGINT | 近7日视频通话（接通）次数（女端） |
| `video_connect_call_duration` | BIGINT | 近7日视频通话总时长（秒）（女端） |
| `avg_video_connect_call_duration` | DOUBLE | 近7日平均视频通话总时长（秒）（女端） |
| `last_visit_time` | STRING | 最近访问时间；yyyy-MM-dd HH:mm:ss，美东；无记录或源值 NULL 时保留 NULL（实测非空仅 13.98%） |
| `last_visit_date` | STRING | 末次活跃日期；yyyy-MM-dd，美东（实测非空仅 13.98%） |
| `chat_round_cnt` | BIGINT | 窗口内（当天+过去3天，美东业务日）总对话轮数：该用户所有 chat 的轮数之和；一轮 = 一个女方发言段后紧跟一个男方发言段（男方没回不算） |
| `chat_uv` | BIGINT | 窗口内对话人数 = distinct chat_id（窗口内聊过天的会话数） |
| `reply_uv` | BIGINT | 窗口内有回复人数 = 至少被回复过 1 轮的 distinct chat_id 数 |
| `reply_rate` | DOUBLE | 被回复率 = reply_uv / chat_uv，取值 [0,1]；窗口内一条消息都没发过的女号为 NULL |
| `reply_10_rounds_uv` | BIGINT | 窗口内回复轮数 ≥10 的 distinct chat_id 数 |
| `reply_50_rounds_uv` | BIGINT | 窗口内回复轮数 ≥50 的 distinct chat_id 数 |
| `reply_rate_percentile` | DOUBLE | 被回复率的人群排名分位值 = percent_rank() over (order by reply_rate desc)：0 = 最顶、越大越靠后（并列同值），不是「第几名」，NULL = 窗口内没聊过天 |
| `recieve_msg_cnt` | BIGINT | 近7日收到消息数 |
| `replied_msg_cnt` | BIGINT | 近7日回复消息数 |
| `avg_reply_interval_sec` | DOUBLE | 近7日平均回复间隔（秒） |
| `card_show_pd` | BIGINT | 近7个美东日划卡曝光人·天 |
| `card_click_pd` | BIGINT | 近7个美东日划卡点击人·天 |
| `list_show_pd` | BIGINT | 近7个美东日列表曝光人·天 |
| `list_click_pd` | BIGINT | 近7个美东日列表点击人·天 |
| `card_prior` | DOUBLE | 右滑率先验，全体女端共用 |
| `list_prior` | DOUBLE | 招呼率先验，全体女端共用 |
| `swipe_index` | DOUBLE | 右滑指数 |
| `greet_index` | DOUBLE | 招呼指数 |
| `profile_welcome` | DOUBLE | 0.5*右滑指数+0.5*招呼指数 |
| `pt` | STRING | 日期，格式 yyyyMMdd |

### `dws_female_profile_df`

女端用户画像标签

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户ID（= ES 文档 _id） |
| `longitude` | DOUBLE | 经度；源表实测大面积 NULL（pt=20261011 女端非空仅 2.29%） |
| `latitude` | DOUBLE | 纬度；源表实测大面积 NULL（同 longitude） |
| `video_ring_exposure_count` | BIGINT | 近7日恋爱铃被曝光次数（女端） |
| `video_ring_click_count` | BIGINT | 近7日恋爱铃被点击次数（女端） |
| `video_ring_ctr` | DOUBLE | 近7日恋爱铃CTR（女端）（点击次数 / 曝光次数） |
| `video_connect_recieve_cnt` | BIGINT | 近7日收到视频来电次数（女端） |
| `video_connect_succ_cnt` | BIGINT | 近7日视频通话（接通）次数（女端） |
| `video_connect_call_duration` | BIGINT | 近7日视频通话总时长（秒）（女端） |
| `avg_video_connect_call_duration` | DOUBLE | 近7日平均视频通话总时长（秒）（女端） |
| `last_visit_time` | STRING | 最近访问时间；yyyy-MM-dd HH:mm:ss，美东；无记录或源值 NULL 时保留 NULL（实测非空仅 13.98%） |
| `last_visit_date` | STRING | 末次活跃日期；yyyy-MM-dd，美东（实测非空仅 13.98%） |
| `chat_round_cnt` | BIGINT | 窗口内（当天+过去3天，美东业务日）总对话轮数：该用户所有 chat 的轮数之和；一轮 = 一个女方发言段后紧跟一个男方发言段（男方没回不算） |
| `chat_uv` | BIGINT | 窗口内对话人数 = distinct chat_id（窗口内聊过天的会话数） |
| `reply_uv` | BIGINT | 窗口内有回复人数 = 至少被回复过 1 轮的 distinct chat_id 数 |
| `reply_rate` | DOUBLE | 被回复率 = reply_uv / chat_uv，取值 [0,1]；窗口内一条消息都没发过的女号为 NULL |
| `reply_10_rounds_uv` | BIGINT | 窗口内回复轮数 ≥10 的 distinct chat_id 数 |
| `reply_50_rounds_uv` | BIGINT | 窗口内回复轮数 ≥50 的 distinct chat_id 数 |
| `reply_rate_percentile` | DOUBLE | 被回复率的人群排名分位值 = percent_rank() over (order by reply_rate desc)：0 = 最顶、越大越靠后（并列同值），不是「第几名」，NULL = 窗口内没聊过天 |
| `recieve_msg_cnt` | BIGINT | 近7日收到消息数 |
| `replied_msg_cnt` | BIGINT | 近7日回复消息数 |
| `avg_reply_interval_sec` | DOUBLE | 近7日平均回复间隔（秒） |
| `card_show_pd` | BIGINT | 近7个美东日划卡曝光人·天 |
| `card_click_pd` | BIGINT | 近7个美东日划卡点击人·天 |
| `list_show_pd` | BIGINT | 近7个美东日列表曝光人·天 |
| `list_click_pd` | BIGINT | 近7个美东日列表点击人·天 |
| `card_prior` | DOUBLE | 右滑率先验，全体女端共用 |
| `list_prior` | DOUBLE | 招呼率先验，全体女端共用 |
| `swipe_index` | DOUBLE | 右滑指数 |
| `greet_index` | DOUBLE | 招呼指数 |
| `profile_welcome` | DOUBLE | 0.5*右滑指数+0.5*招呼指数 |
| `pt` | STRING | 日期，格式 yyyyMMdd |

### `dws_female_profile_dq_hi`

女端画像链路·数据质量断言（feature_df -> pd_hf -> hf -> hf_5min）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `check_name` | STRING | 断言名 |
| `actual` | DOUBLE | 实测值 |
| `expect` | DOUBLE | 期望值/阈值 |
| `passed` | BOOLEAN | 是否通过 |
| `detail` | STRING | 失败时的上下文 |
| `pt` | STRING | 美东小时 yyyyMMddHH = MAX_PT(hf) |

### `dws_female_profile_hf`

女端用户画像小时快照。在天级最新分区上合入其后新到的小时埋点与消息，一行一个女用户

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户ID |
| `longitude` | DOUBLE | 经度 |
| `latitude` | DOUBLE | 纬度 |
| `video_ring_exposure_count` | BIGINT | 近7日恋爱铃被曝光次数（女端） |
| `video_ring_click_count` | BIGINT | 近7日恋爱铃被点击次数（女端） |
| `video_ring_ctr` | DOUBLE | 近7日恋爱铃CTR（女端） |
| `video_connect_recieve_cnt` | BIGINT | 近7日收到视频来电次数（女端） |
| `video_connect_succ_cnt` | BIGINT | 近7日视频通话（接通）次数（女端） |
| `video_connect_call_duration` | BIGINT | 近7日视频通话总时长（秒）（女端） |
| `avg_video_connect_call_duration` | DOUBLE | 近7日平均视频通话时长（秒）（女端） |
| `last_visit_time` | STRING | 最近访问时间，美东 |
| `last_visit_date` | STRING | 末次活跃日期，美东 |
| `chat_round_cnt` | BIGINT | 窗口内总对话轮数 |
| `chat_uv` | BIGINT | 窗口内对话人数 |
| `reply_uv` | BIGINT | 窗口内有回复人数 |
| `reply_rate` | DOUBLE | 被回复率 |
| `reply_10_rounds_uv` | BIGINT | 回复轮数≥10的会话数 |
| `reply_50_rounds_uv` | BIGINT | 回复轮数≥50的会话数 |
| `reply_rate_percentile` | DOUBLE | 被回复率分位值 |
| `recieve_msg_cnt` | BIGINT | 近7日收到消息数 |
| `replied_msg_cnt` | BIGINT | 近7日已回复条数 |
| `avg_reply_interval_sec` | DOUBLE | 近7日平均回复间隔（秒） |
| `card_show_pd` | BIGINT | 划卡曝光人·天 |
| `card_click_pd` | BIGINT | 划卡点击人·天 |
| `list_show_pd` | BIGINT | 列表曝光人·天 |
| `list_click_pd` | BIGINT | 列表点击人·天 |
| `card_prior` | DOUBLE | 右滑率先验 |
| `list_prior` | DOUBLE | 招呼率先验 |
| `swipe_index` | DOUBLE | 右滑指数 |
| `greet_index` | DOUBLE | 招呼指数 |
| `profile_welcome` | DOUBLE | 0.5*右滑指数+0.5*招呼指数 |
| `reply_interval_valid_cnt` | BIGINT | 近7日有效回复数，用于平均回复间隔的分母 |
| `age` | BIGINT | 年龄；源 age=0/-1 视为无效并落 NULL（实测占 24.5%） |
| `race` | STRING | 种族名称；unknown=未填（源 0/NULL），不是 NULL |
| `zip_code` | STRING | 邮编；unknown=未填 |
| `profession` | STRING | 职业；unknown=未填 |
| `education` | STRING | 学历；unknown=未填 |
| `face_score` | DOUBLE | 颜值分；unknown=未填，落 NULL（不要当 0） |
| `sexual_score` | DOUBLE | 性吸引力分；unknown=未填，落 NULL |
| `platform` | STRING | 客户端平台 ios/android/pc/unknown |
| `app_name` | STRING | 来源 App，如 rangers_1952_waffle |
| `is_face_verified` | BOOLEAN | 是否通过人脸验证（真值来源，不要用 user_common_task 118） |
| `has_ins_id` | BOOLEAN | 是否绑定 Instagram（源 ins_id 非空）；≠ Google 授权 |
| `blocked_male_cnt_7d` | BIGINT | 近7天被多少个不同男方拉黑（user_block 男→女，已剔已解除/自拉黑/注销方）；无拉黑=0 |
| `block_rate_3d` | DOUBLE | 近3天被拉黑男数/近3天chat_uv；分子分母同窗口；chat_uv<50 时为 NULL |
| `reported_cnt_7d` | BIGINT | 近7天被举报次数（埋点g_report_user，被举报人=target_id；数字人由下游join池子剔除）；无举报=0 |
| `reply_rate_prd` | DOUBLE | PRD口径回复率=(已回+100*大盘率)/(收到+100)；收到=0时等于大盘率(≈0.1446) |
| `probe_task_cnt_7d` | BIGINT | 近7天探针(probe)任务数；含被退役(ESCALATED)与AI代发(AUTO_SENT)，是分母基数 |
| `probe_completed_cnt_7d` | BIGINT | 近7天探针任务中 completion_reason=COMPLETED（人回完成，唯一纯人力信号） |
| `probe_timeout_cnt_7d` | BIGINT | 近7天探针任务中 completion_reason=TIMEOUT（超时未处理） |
| `probe_auto_sent_cnt_7d` | BIGINT | 近7天探针任务中 completion_reason=AUTO_SENT（系统自动代发=AI回，非人力）；勿藏进完成率分母 |
| `pwa_income_total` | DOUBLE | 累计入账(美元,as-of=本分区整点pt:00美东):全部正数流水(通话/任务/签到/送礼)之和;0=从未入账;不含提现与消费 |
| `pwa_income_video` | DOUBLE | 其中通话收入(美元,change_type=VIDEO_CALL,同as-of窗口);0=无通话收入 |
| `male_rounds_7d` | BIGINT | 7天男方turn数(回复率分母);美东业务日D-6~D |
| `human_round_cnt_7d` | BIGINT | 7天手回轮数(回复率分子);手回=sender_role=female_host且isAiReply=false |
| `reply_rate_base_7d` | DOUBLE | 大盘手回率=SUM(手回轮)/SUM(男方turn),交付池内口径;平滑基准 |
| `reply_rate_msg_7d` | DOUBLE | PRD口径回复率=(手回轮+100*大盘率)/(男方turn+100) |
| `reply_speed_sample_cnt_7d` | BIGINT | 回复速度样本数(人回消息且之前有男方消息) |
| `reply_speed_p50_sec_7d` | DOUBLE | 回复速度中位数(秒)=人回sent_at-上一条男方sent_at |
| `reply_speed_p90_sec_7d` | DOUBLE | 回复速度P90(秒);同口径 |
| `video_connect_cnt_7d` | BIGINT | 7天视频接通次数;reason_type白名单或通话时长>0 |
| `video_female_miss_cnt_7d` | BIGINT | 7天女方未接次数(FEMALE_BUSY/NO_RESPONSE/CALL_REJECT) |
| `video_answer_rate_prd_7d` | DOUBLE | PRD口径视频接通率=接通/(接通+女方未接);分母0为NULL;已排除男方取消 |
| `video_avg_duration_sec_7d` | DOUBLE | 接通且时长>0的均时长(秒) |
| `rounds_total_7d` | BIGINT | 7天女方turn总数(含AI代回) |
| `human_chat_cnt_7d` | BIGINT | 7天有手回的会话数 |
| `human_msg_cnt_7d` | BIGINT | 7天手回消息条数 |
| `human_active_hours_7d` | DOUBLE | 持续口径1:各手回轮次首末时长之和(小时) |
| `human_span_hours_7d` | DOUBLE | 持续口径2:最早到最晚手回跨度(小时) |
| `human_active_days_7d` | BIGINT | 持续口径3:有手回的天数1~7 |
| `human_round_share_7d` | DOUBLE | 手回轮/女方总turn;总turn为0时NULL |
| `geohash_6` | STRING | geohash精度6由经纬派生;NULL=无经纬;MaxCompute无ST_Geohash故用算术位交织 |
| `pwa_status` | STRING | PWA在线状态枚举(跑批时刻快照) |
| `online_updated_at` | TIMESTAMP | 在线状态更新时间 |
| `swipe_show_cnt_7d` | BIGINT | 7天被划到次数(target_type=1) |
| `swipe_like_cnt_7d` | BIGINT | 7天被右滑次数(is_like) |
| `liked_rate_7d` | DOUBLE | 被右滑率=右滑/曝光;曝光为0时NULL |
| `male_pair_uv_7d` | BIGINT | 7天带来收益的男方人数(正数流水from_user_id) |
| `pair_income_usd_7d` | DOUBLE | 7天女方收益(美元,to_user_id正数流水) |
| `income_per_pair_7d` | DOUBLE | pair均被消费=收益/男方人数;人数为0时NULL |
| `pt` | STRING | 美东小时 yyyyMMddHH |

### `dws_female_profile_hf_5min`

女端画像 5 分钟快照（hf 最新小时分区 + 最新消息/埋点增量）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 用户ID（= ES 文档 _id） |
| `longitude` | DOUBLE | 经度 |
| `latitude` | DOUBLE | 纬度 |
| `video_ring_exposure_count` | BIGINT | 近7日恋爱铃被曝光次数（女端） |
| `video_ring_click_count` | BIGINT | 近7日恋爱铃被点击次数（女端） |
| `video_ring_ctr` | DOUBLE | 近7日恋爱铃CTR（女端） |
| `video_connect_recieve_cnt` | BIGINT | 近7日收到视频来电次数（女端） |
| `video_connect_succ_cnt` | BIGINT | 近7日视频通话（接通）次数（女端） |
| `video_connect_call_duration` | BIGINT | 近7日视频通话总时长（秒）（女端） |
| `avg_video_connect_call_duration` | DOUBLE | 近7日平均视频通话时长（秒）（女端） |
| `last_visit_time` | STRING | 最近访问时间；美东 yyyy-MM-dd HH:mm:ss |
| `last_visit_date` | STRING | 末次活跃日期；美东 yyyy-MM-dd |
| `chat_round_cnt` | BIGINT | 窗口内总对话轮数 |
| `chat_uv` | BIGINT | 窗口内对话人数 = distinct chat_id |
| `reply_uv` | BIGINT | 窗口内有回复人数 |
| `reply_rate` | DOUBLE | 被回复率 = reply_uv / chat_uv |
| `reply_10_rounds_uv` | BIGINT | 窗口内回复轮数 >=10 的会话数 |
| `reply_50_rounds_uv` | BIGINT | 窗口内回复轮数 >=50 的会话数 |
| `reply_rate_percentile` | DOUBLE | 被回复率人群分位值 |
| `recieve_msg_cnt` | BIGINT | 近7日收到消息数（含 H0 之后增量） |
| `replied_msg_cnt` | BIGINT | 近7日回复消息数（含 H0 之后增量） |
| `avg_reply_interval_sec` | DOUBLE | 近7日平均回复间隔（秒） |
| `card_show_pd` | BIGINT | 近7日划卡曝光人·天（含 H0 之后增量） |
| `card_click_pd` | BIGINT | 近7日划卡点击人·天 |
| `list_show_pd` | BIGINT | 近7日列表曝光人·天 |
| `list_click_pd` | BIGINT | 近7日列表点击人·天 |
| `card_prior` | DOUBLE | 右滑率先验 |
| `list_prior` | DOUBLE | 招呼率先验 |
| `swipe_index` | DOUBLE | 右滑指数 |
| `greet_index` | DOUBLE | 招呼指数 |
| `profile_welcome` | DOUBLE | 0.5*右滑指数+0.5*招呼指数 |
| `src_hf_pt` | STRING | 本行所基于的 dws_female_profile_hf 分区（美东小时 yyyyMMddHH） |
| `reply_interval_valid_cnt` | BIGINT | 有效回复数，用于平均回复间隔的分母 |
| `age` | BIGINT | 年龄；源 age=0/-1 视为无效并落 NULL（实测占 24.5%） |
| `race` | STRING | 种族名称；unknown=未填（源 0/NULL），不是 NULL |
| `zip_code` | STRING | 邮编；unknown=未填 |
| `profession` | STRING | 职业；unknown=未填 |
| `education` | STRING | 学历；unknown=未填 |
| `face_score` | DOUBLE | 颜值分；unknown=未填，落 NULL（不要当 0） |
| `sexual_score` | DOUBLE | 性吸引力分；unknown=未填，落 NULL |
| `platform` | STRING | 客户端平台 ios/android/pc/unknown |
| `app_name` | STRING | 来源 App，如 rangers_1952_waffle |
| `is_face_verified` | BOOLEAN | 是否通过人脸验证（真值来源，不要用 user_common_task 118） |
| `has_ins_id` | BOOLEAN | 是否绑定 Instagram（源 ins_id 非空）；≠ Google 授权 |
| `blocked_male_cnt_7d` | BIGINT | 近7天被多少个不同男方拉黑（user_block 男→女，已剔已解除/自拉黑/注销方）；无拉黑=0 |
| `block_rate_3d` | DOUBLE | 近3天被拉黑男数/近3天chat_uv；分子分母同窗口；chat_uv<50 时为 NULL |
| `reported_cnt_7d` | BIGINT | 近7天被举报次数（埋点g_report_user，被举报人=target_id；数字人由下游join池子剔除）；无举报=0 |
| `reply_rate_prd` | DOUBLE | PRD口径回复率=(已回+100*大盘率)/(收到+100)；收到=0时等于大盘率(≈0.1446) |
| `probe_task_cnt_7d` | BIGINT | 近7天探针(probe)任务数；含被退役(ESCALATED)与AI代发(AUTO_SENT)，是分母基数 |
| `probe_completed_cnt_7d` | BIGINT | 近7天探针任务中 completion_reason=COMPLETED（人回完成，唯一纯人力信号） |
| `probe_timeout_cnt_7d` | BIGINT | 近7天探针任务中 completion_reason=TIMEOUT（超时未处理） |
| `probe_auto_sent_cnt_7d` | BIGINT | 近7天探针任务中 completion_reason=AUTO_SENT（系统自动代发=AI回，非人力）；勿藏进完成率分母 |
| `pwa_income_total` | DOUBLE | 累计入账(美元,as-of=hf基线+changelog增量):全部正数流水(通话/任务/签到/送礼)之和;0=从未入账;不含提现与消费 |
| `pwa_income_video` | DOUBLE | 其中通话收入(美元,change_type=VIDEO_CALL,同as-of窗口);0=无通话收入 |
| `male_rounds_7d` | BIGINT | 7天男方turn数(回复率分母);美东业务日D-6~D;本节点只复制hf基线 |
| `human_round_cnt_7d` | BIGINT | 7天手回轮数(回复率分子);手回=sender_role=female_host且isAiReply=false |
| `reply_rate_base_7d` | DOUBLE | 大盘手回率=SUM(手回轮)/SUM(男方turn),交付池内口径 |
| `reply_rate_msg_7d` | DOUBLE | PRD口径回复率=(手回轮+100*大盘率)/(男方turn+100) |
| `reply_speed_sample_cnt_7d` | BIGINT | 回复速度样本数(人回消息且之前有男方消息) |
| `reply_speed_p50_sec_7d` | DOUBLE | 回复速度中位数(秒)=人回sent_at-上一条男方sent_at |
| `reply_speed_p90_sec_7d` | DOUBLE | 回复速度P90(秒);同口径 |
| `video_connect_cnt_7d` | BIGINT | 7天视频接通次数;reason_type白名单或通话时长>0 |
| `video_female_miss_cnt_7d` | BIGINT | 7天女方未接次数(FEMALE_BUSY/NO_RESPONSE/CALL_REJECT) |
| `video_answer_rate_prd_7d` | DOUBLE | PRD口径视频接通率=接通/(接通+女方未接);分母0为NULL;已排除男方取消 |
| `video_avg_duration_sec_7d` | DOUBLE | 接通且时长>0的均时长(秒) |
| `rounds_total_7d` | BIGINT | 7天女方turn总数(含AI代回) |
| `human_chat_cnt_7d` | BIGINT | 7天有手回的会话数 |
| `human_msg_cnt_7d` | BIGINT | 7天手回消息条数 |
| `human_active_hours_7d` | DOUBLE | 持续口径1:各手回轮次首末时长之和(小时) |
| `human_span_hours_7d` | DOUBLE | 持续口径2:最早到最晚手回跨度(小时) |
| `human_active_days_7d` | BIGINT | 持续口径3:有手回的天数1~7 |
| `human_round_share_7d` | DOUBLE | 手回轮/女方总turn;总turn为0时NULL |
| `geohash_6` | STRING | geohash精度6由经纬派生;NULL=无经纬 |
| `pwa_status` | STRING | PWA在线状态枚举(跑批时刻快照) |
| `online_updated_at` | TIMESTAMP | 在线状态更新时间 |
| `swipe_show_cnt_7d` | BIGINT | 7天被划到次数(target_type=1) |
| `swipe_like_cnt_7d` | BIGINT | 7天被右滑次数(is_like) |
| `liked_rate_7d` | DOUBLE | 被右滑率=右滑/曝光;曝光为0时NULL |
| `male_pair_uv_7d` | BIGINT | 7天带来收益的男方人数(正数流水from_user_id) |
| `pair_income_usd_7d` | DOUBLE | 7天女方收益(美元,to_user_id正数流水) |
| `income_per_pair_7d` | DOUBLE | pair均被消费=收益/男方人数;人数为0时NULL |
| `pt` | STRING | 美东小时分区 yyyyMMddHH |

### `dws_female_profile_pd_hf`

女端画像的人天键。一行是男方 ssid × 美东日 × 女用户，供 5 分钟任务按人去重

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `ssid` | STRING | 男方 ssid |
| `day` | STRING | 美东日 yyyyMMdd |
| `female_id` | STRING | 女用户 params.target_id |
| `card_show` | BIGINT | 这一人天划卡曝光是否已计 |
| `card_click` | BIGINT | 这一人天划卡点击是否已计 |
| `list_show` | BIGINT | 这一人天是否已计列表曝光 |
| `list_click` | BIGINT | 这一人天是否已计列表点击 |
| `card_show_raw` | BIGINT | 门限前·用户级 card_show 计数 |
| `card_click_raw` | BIGINT | 门限前·用户级 card_click 计数 |
| `list_show_raw` | BIGINT | 门限前·用户级 list_show 计数 |
| `list_click_raw` | BIGINT | 门限前·用户级 list_click 计数 |
| `app_card_show_n` | BIGINT | 门限判据·app 当日 card_show 总数 |
| `app_card_click_n` | BIGINT | 门限判据·app 当日 card_click 总数 |
| `app_list_show_n` | BIGINT | 门限判据·app 当日 list_show 总数 |
| `app_list_click_n` | BIGINT | 门限判据·app 当日 list_click 总数 |
| `app_name` | STRING | 应用名；门限按 app 级判定，必须落库才能重算 |
| `pt` | STRING | 美东小时 yyyyMMddHH，与 dws_female_profile_hf 同一分区 |

### `dws_female_profile_wide_df`

女端用户画像宽表：一行一个 PWA 女用户（haven_pwa、savvy、savvy_android、earningai_android），覆盖基础画像、供给质量、活跃、收益提现、视频接单、消息履约、风控、击穿、曝光与先验指数

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | BIGINT | 女端用户 ID（dim_user_info_df.user_id），主键，一行一个女用户 |
| `app_id` | BIGINT | 女端 App 码值（dim_pub_app_df 按 app_name 反查；女端四包为 3、32、33、113；未命中为 NULL） |
| `app_name` | STRING | App 名称（dim_user_info_df.app_name；为 NULL 或空串输出 unknown） |
| `platform` | STRING | 客户端平台 ios、android（取 dim_pub_app_df.platform，不取 dim_user_info_df.platform） |
| `created_at` | STRING | 注册时间，美东 yyyy-MM-dd HH:mi:ss（dim_user_info_df.created_at） |
| `register_type` | STRING | 注册新老分层：new_today（差值 <= 0）、new_1_7d（1 至 7）、new_gt_7d（> 7）；无注册时间为 NULL |
| `cai_user_type` | STRING | 账号类型（dim_user_info_df.cai_user_type）：user、cai_bot、digital_human、user_fake |
| `country` | STRING | 国家代码（dim_user_info_df.country） |
| `age` | BIGINT | 年龄（dim_user_info_df.age；0 与 -1 为无效值，原样保留） |
| `user_source` | STRING | 获客渠道或注册来源：优先 dws_user_ug_profile_df.channel，缺失时取 dim_user_info_df.user_source |
| `face_score` | BIGINT | 颜值评分（dim_user_info_df.face_score 字符串转 BIGINT；非数值输出 NULL，源值 0 原样保留） |
| `face_score_type` | STRING | 颜值分层：face_score >= 70 为 pretty，否则为非 pretty（含 NULL、0 与非数值兜底） |
| `sexual_score` | BIGINT | 尺度或性感评分（dim_user_info_df.sexual_score） |
| `condition_code` | BIGINT | 算法或运营供给分层状态码（dim_user_info_df.condition） |
| `suspect_bot_score` | BIGINT | 疑似机器或作弊风险分（dim_user_info_df.sus_bot） |
| `call_order_rank_7d` | BIGINT | 视频质量等级 0~5：近 7 日最近一单有效付费视频通话下单时的女方等级快照（dwd_social_call_di.call_order_rank） |
| `is_face_verified` | BOOLEAN | 是否通过人脸验证（dim_user_info_df.is_face_verified） |
| `is_pwa_video_verify` | BOOLEAN | 是否完成 PWA 视频认证（dim_user_info_df.is_pwa_video_verify） |
| `regulation_status` | STRING | 风控监管状态：active、banned、suspended、reported 等（dim_user_info_df.regulation_status） |
| `longitude` | DOUBLE | 经度（dim_user_info_df.longitude 字符串按小数正则转 DOUBLE 并校验 -180~180；NULL 或 0 为未上报哨兵值；敏感：位置；S2） |
| `latitude` | DOUBLE | 纬度（dim_user_info_df.latitude 字符串按小数正则转 DOUBLE 并校验 -90~90；NULL 或 0 为未上报哨兵值，0 不是赤道；敏感：位置；S2） |
| `last_visit_time` | STRING | 最近访问时间，美东 yyyy-MM-dd HH:mi:ss（dim_user_info_df.last_visit_time；实测非空率低） |
| `last_visit_date` | STRING | 末次活跃日期，美东 yyyy-MM-dd（last_visit_time 取日期） |
| `online_duration_1d` | BIGINT | 当日在线时长，秒（dws_user_pwa_behavior_di.online_duration 合计） |
| `online_duration_7d` | BIGINT | 近 7 日在线时长，秒（online_duration 合计，含当天） |
| `online_duration_30d` | BIGINT | 近 30 日在线时长，秒（online_duration 合计，含当天） |
| `live_online_duration_1d` | BIGINT | 当日 Live 开播在线时长，秒（live_online_duration 合计） |
| `live_online_duration_7d` | BIGINT | 近 7 日 Live 开播在线时长，秒（含当天） |
| `live_online_duration_30d` | BIGINT | 近 30 日 Live 开播在线时长，秒（含当天） |
| `active_days_7d` | BIGINT | 近 7 日活跃天数：online_duration > 0 的去重业务日数（0~7） |
| `active_days_30d` | BIGINT | 近 30 日活跃天数：online_duration > 0 的去重业务日数（0~30） |
| `live_days_7d` | BIGINT | 近 7 日开播天数：live_online_duration > 0 的去重业务日数（0~7） |
| `live_days_30d` | BIGINT | 近 30 日开播天数：live_online_duration > 0 的去重业务日数（0~30） |
| `live_call_util_rate_1d` | DECIMAL(19,6) | 当日 Live 时长占用率：PAID 视频通话有效秒数（0 < 时长 < 10000）除以 Live 开播秒数，分母为 0 时为 NULL |
| `live_call_util_rate_7d` | DECIMAL(19,6) | 近 7 日 Live 时长占用率：PAID 视频通话有效秒数除以 Live 开播秒数，分母为 0 时为 NULL |
| `live_call_util_rate_30d` | DECIMAL(19,6) | 近 30 日 Live 时长占用率：PAID 视频通话有效秒数除以 Live 开播秒数，分母为 0 时为 NULL |
| `is_ig_active_1d` | INT | 当日是否 IG 活跃：当日存在已闭合 IG 平台在线会话为 1，否则为 0 |
| `ig_online_duration_7d` | BIGINT | 近 7 日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG） |
| `total_income_usd_1d` | DECIMAL(19,6) | 当日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计 |
| `total_income_usd_7d` | DECIMAL(19,6) | 近 7 日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计 |
| `total_income_usd_30d` | DECIMAL(19,6) | 近 30 日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计 |
| `video_income_usd_1d` | DECIMAL(19,6) | 当日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计 |
| `video_income_usd_7d` | DECIMAL(19,6) | 近 7 日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计 |
| `video_income_usd_30d` | DECIMAL(19,6) | 近 30 日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计 |
| `message_income_usd_1d` | DECIMAL(19,6) | 当日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计 |
| `message_income_usd_7d` | DECIMAL(19,6) | 近 7 日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计 |
| `message_income_usd_30d` | DECIMAL(19,6) | 近 30 日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计 |
| `withdraw_apply_amount_usd_1d` | DECIMAL(19,6) | 当日提现申请金额，美元：按创建日归集、全部状态、含 0 金额 |
| `withdraw_apply_amount_usd_7d` | DECIMAL(19,6) | 近 7 日提现申请金额，美元：全部状态、含 0 金额 |
| `withdraw_apply_amount_usd_30d` | DECIMAL(19,6) | 近 30 日提现申请金额，美元：全部状态、含 0 金额 |
| `withdraw_apply_cnt_7d` | BIGINT | 近 7 日提现申请单数（全部状态，含 0 金额） |
| `cum_withdraw_amount_usd` | DECIMAL(19,6) | 截至 bizdate 全历史累计提现金额，美元（遍历 pt <= bizdate 全部提现分区；全部状态，含被拒/失败/待审，与 ads_pwa_activity_di 成材口径一致） |
| `is_chengcai` | INT | 是否已成材：全部状态的累计提现金额 >= 50 美元为 1，否则为 0（与 ads_pwa_activity_di.chengcai_new_users 同口径） |
| `first_withdraw_time` | STRING | 历史首笔有效提现（status=FINISHED）创建时间，美东 yyyy-MM-dd HH:mi:ss；无有效提现为 NULL |
| `video_ring_exposure_count_1d` | BIGINT | 当日恋爱铃被曝光次数（记在被展示女端行） |
| `video_ring_exposure_count_7d` | BIGINT | 近 7 日恋爱铃被曝光次数 |
| `video_ring_exposure_count_30d` | BIGINT | 近 30 日恋爱铃被曝光次数 |
| `video_ring_click_count_1d` | BIGINT | 当日恋爱铃被点击次数 |
| `video_ring_click_count_7d` | BIGINT | 近 7 日恋爱铃被点击次数 |
| `video_ring_click_count_30d` | BIGINT | 近 30 日恋爱铃被点击次数 |
| `video_ring_ctr_1d` | DECIMAL(19,6) | 当日恋爱铃 CTR：点击次数除以曝光次数，曝光为 0 时为 NULL |
| `video_ring_ctr_7d` | DECIMAL(19,6) | 近 7 日恋爱铃 CTR：点击次数除以曝光次数，曝光为 0 时为 NULL |
| `video_ring_ctr_30d` | DECIMAL(19,6) | 近 30 日恋爱铃 CTR：点击次数除以曝光次数，曝光为 0 时为 NULL |
| `video_connect_receive_cnt_1d` | BIGINT | 当日收到视频来电次数（被叫主口径）：order_type = VIDEO_CALL、create_user_id = male_user_id、status <> CALL_BACK，且 reason_type 不在 FEMALE_BUSY、MALE_CANCEL_WITHIN_5S、INIT_MALE_CANCEL 内 |
| `video_connect_receive_cnt_7d` | BIGINT | 近 7 日收到视频来电次数（被叫主口径） |
| `video_connect_receive_cnt_30d` | BIGINT | 近 30 日收到视频来电次数（被叫主口径） |
| `receive_video_count_1d` | BIGINT | 当日在线收到系统分发视频次数（行为日表触达口径，含 mock） |
| `receive_video_count_7d` | BIGINT | 近 7 日在线收到系统分发视频次数（含 mock） |
| `receive_video_count_30d` | BIGINT | 近 30 日在线收到系统分发视频次数（含 mock） |
| `video_accept_cnt_1d` | BIGINT | 当日女用户接受视频次数：被叫分发口径且 call_duration > 0 |
| `video_accept_cnt_7d` | BIGINT | 近 7 日女用户接受视频次数：被叫分发口径且 call_duration > 0 |
| `video_accept_cnt_30d` | BIGINT | 近 30 日女用户接受视频次数：被叫分发口径且 call_duration > 0 |
| `video_reject_cnt_1d` | BIGINT | 当日拒接或超时未接受次数：被叫分发口径且 reason_type 为 FEMALE_CALL_REJECT、FEMALE_NO_RESPONSE、FEMALE_NO_RESPONSE_BACKEND |
| `video_reject_cnt_7d` | BIGINT | 近 7 日拒接或超时未接受次数 |
| `video_reject_cnt_30d` | BIGINT | 近 30 日拒接或超时未接受次数 |
| `video_connect_succ_cnt_1d` | BIGINT | 当日视频接通次数：被叫分发口径且 call_duration > 0（与 video_accept_cnt_1d 同口径） |
| `video_connect_succ_cnt_7d` | BIGINT | 近 7 日视频接通次数（与 video_accept_cnt 同口径） |
| `video_connect_succ_cnt_30d` | BIGINT | 近 30 日视频接通次数（与 video_accept_cnt_30d 同口径） |
| `video_valid_connect_cnt_1d` | BIGINT | 当日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000 |
| `video_valid_connect_cnt_7d` | BIGINT | 近 7 日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000 |
| `video_valid_connect_cnt_30d` | BIGINT | 近 30 日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000 |
| `video_accept_rate_1d` | DECIMAL(19,6) | 当日视频接受率或接通率：video_accept_cnt_1d 除以 video_connect_receive_cnt_1d，分母为 0 时为 NULL |
| `video_accept_rate_7d` | DECIMAL(19,6) | 近 7 日视频接受率：video_accept_cnt_7d 除以 video_connect_receive_cnt_7d，分母为 0 时为 NULL |
| `video_accept_rate_30d` | DECIMAL(19,6) | 近 30 日视频接受率：video_accept_cnt_30d 除以 video_connect_receive_cnt_30d，分母为 0 时为 NULL |
| `video_connect_call_duration_1d` | BIGINT | 当日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计 |
| `video_connect_call_duration_7d` | BIGINT | 近 7 日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计 |
| `video_connect_call_duration_30d` | BIGINT | 近 30 日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计 |
| `avg_video_connect_call_duration_1d` | DECIMAL(19,6) | 当日平均视频通话时长，秒：video_connect_call_duration_1d 除以同口径接通次数（0<call_duration<10000），分母为 0 时为 NULL |
| `avg_video_connect_call_duration_7d` | DECIMAL(19,6) | 近 7 日平均视频通话时长，秒：video_connect_call_duration_7d 除以同口径接通次数（0<call_duration<10000），分母为 0 时为 NULL |
| `avg_video_connect_call_duration_30d` | DECIMAL(19,6) | 近 30 日平均视频通话时长，秒：video_connect_call_duration_30d 除以同口径接通次数（0<call_duration<10000），分母为 0 时为 NULL |
| `chat_round_cnt_7d` | BIGINT | 近 7 日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计 |
| `chat_uv_7d` | BIGINT | 近 7 日对话会话数（distinct chat_id） |
| `reply_uv_7d` | BIGINT | 近 7 日被回复过至少 1 轮的会话数 |
| `reply_rate_7d` | DECIMAL(19,6) | 近 7 日被回复率：reply_uv_7d 除以 chat_uv_7d，NULL 表示窗口内没聊过天 |
| `reply_10_rounds_uv_7d` | BIGINT | 近 7 日回复轮数 >= 10 的会话数 |
| `reply_50_rounds_uv_7d` | BIGINT | 近 7 日回复轮数 >= 50 的会话数 |
| `reply_rate_percentile_7d` | DECIMAL(19,6) | 被回复率人群分位值 0~1（窗口内有会话的女端用户内 percent_rank，按 reply_rate_7d 降序：0 最靠前、1 最靠后，并列同值；无会话为 NULL） |
| `receive_msg_cnt_1d` | BIGINT | 当日收到消息数（黄红探针加社交卡）：男方 real_male 消息挂黄红或探针任务，加 social_auth 任务数 |
| `receive_msg_cnt_7d` | BIGINT | 近 7 日收到消息数（黄红探针加社交卡） |
| `receive_msg_cnt_30d` | BIGINT | 近 30 日收到消息数（黄红探针加社交卡） |
| `replied_msg_cnt_1d` | BIGINT | 当日已回复条数：有 report-reply 且该消息探针未超时算已回复 |
| `replied_msg_cnt_7d` | BIGINT | 近 7 日已回复条数：有 report-reply 且该消息探针未超时算已回复 |
| `replied_msg_cnt_30d` | BIGINT | 近 30 日已回复条数：有 report-reply 且该消息探针未超时算已回复 |
| `avg_reply_interval_sec_1d` | DECIMAL(19,6) | 当日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_1d）；无样本为 NULL |
| `avg_reply_interval_sec_7d` | DECIMAL(19,6) | 近 7 日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_7d）；无样本为 NULL |
| `avg_reply_interval_sec_30d` | DECIMAL(19,6) | 近 30 日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_30d）；无样本为 NULL |
| `msg_reply_rate_1d` | DECIMAL(19,6) | 当日消息回复率：replied_msg_cnt_1d 除以 receive_msg_cnt_1d，分母为 0 时为 NULL |
| `msg_reply_rate_7d` | DECIMAL(19,6) | 近 7 日消息回复率：replied_msg_cnt_7d 除以 receive_msg_cnt_7d，分母为 0 时为 NULL |
| `msg_reply_rate_30d` | DECIMAL(19,6) | 近 30 日消息回复率：replied_msg_cnt_30d 除以 receive_msg_cnt_30d，分母为 0 时为 NULL |
| `probe_timeout_cnt_7d` | BIGINT | 近 7 日探针超时未回条数：探针任务以 TIMEOUT 归档的男方消息数 |
| `probe_timeout_rate_7d` | DECIMAL(19,6) | 近 7 日探针超时率：probe_timeout_cnt_7d 除以近 7 日黄红探针消息数（pending+probe，PRD 分母 pending_probe_msg_cnt_7d）；超时按该消息最新一条 probe 任务判定，分母为 0 时为 NULL |
| `reply_interval_p50_sec_1d` | DECIMAL(19,6) | 当日真人回复延迟 P50，秒：pair 级首条 report-reply 相对首条净消息的延迟（sent_at >= 首条净消息时间） |
| `reply_interval_p50_sec_7d` | DECIMAL(19,6) | 近 7 日真人回复延迟 P50，秒：口径同当日 |
| `reply_interval_p50_sec_30d` | DECIMAL(19,6) | 近 30 日真人回复延迟 P50，秒：口径同当日 |
| `concurrent_chat_male_uv_1d` | BIGINT | 当日并行会话男用户数：给该女发送净消息（content_type <> 99）的去重男用户数 |
| `concurrent_chat_male_uv_7d` | BIGINT | 近 7 日并行会话男用户数：发送净消息的去重男用户数 |
| `auto_reply_share_1d` | DECIMAL(19,6) | 当日自动代回消息占比：source_tag = green-auto-send 条数除以 female_host 净消息条数，分母为 0 时为 NULL |
| `auto_reply_share_7d` | DECIMAL(19,6) | 近 7 日自动代回消息占比：口径同当日 |
| `red_conv_cnt` | BIGINT | 当前红灯会话数：会话状态为 RED 的去重会话数（截至取数时点） |
| `yellow_conv_cnt` | BIGINT | 当前黄灯会话数：会话状态为 YELLOW 的去重会话数 |
| `dist_stopped_conv_cnt` | BIGINT | 当前停分发会话数：distribution_stopped = true 的去重会话数 |
| `earnings_paused_conv_cnt` | BIGINT | 当前暂停收益会话数：earnings_paused = true 的去重会话数 |
| `video_le_1s_hangup_rate_1d` | DECIMAL(19,6) | 当日视频 0-1 秒秒挂率：全部 PAID VIDEO_CALL 男发真人单中 call_duration<=1 的单数除以 PAID 单数，分母为 0 时为 NULL |
| `video_le_1s_hangup_rate_7d` | DECIMAL(19,6) | 近 7 日视频 0-1 秒秒挂率：口径同当日 |
| `video_le_1s_hangup_rate_30d` | DECIMAL(19,6) | 近 30 日视频 0-1 秒秒挂率：口径同当日 |
| `blocked_by_male_uv_7d` | BIGINT | 近 7 日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重 |
| `break_msg_cnt_1d` | BIGINT | 当日击穿次数（该女发起）：strategy 为 pity_random、pity_random_v2 的消息条数 |
| `break_male_uv_1d` | BIGINT | 当日击穿触达男用户数：被该女击穿的男用户去重数 |
| `break_reply_rate_1d` | DECIMAL(19,6) | 当日击穿回复率（代理口径）：击穿后同会话出现任意男方消息的会话数除以当日击穿会话数，分母为 0 时为 NULL |
| `day_dog_msg_cnt_1d` | BIGINT | 当日舔狗击穿消息数（该女发起，strategy = pity_random_v2） |
| `hour_dog_burst_cnt_1d` | BIGINT | 当日小时爆发舔狗次数：单小时内给同一男发 >= 2 条 pity_random_v2 消息的小时男用户组合数 |
| `followup_msg_cnt_1d` | BIGINT | 当日追发消息数（服务端定时追发，strategy 为 timed_followup_minute、timed_followup_hour、timed_followup_day） |
| `card_show_pd_1d` | BIGINT | 当日划卡曝光人·天：matchpage_card_show 或 matchtab_target_show_card 的目标为该女、按 ssid 按天去重 |
| `card_show_pd_7d` | BIGINT | 近 7 日划卡曝光人·天 |
| `card_show_pd_30d` | BIGINT | 近 30 日划卡曝光人·天 |
| `card_click_pd_1d` | BIGINT | 当日划卡点击人·天：卡面点击或进入主页事件的目标为该女、按 ssid 按天去重 |
| `card_click_pd_7d` | BIGINT | 近 7 日划卡点击人·天 |
| `card_click_pd_30d` | BIGINT | 近 30 日划卡点击人·天 |
| `list_show_pd_1d` | BIGINT | 当日列表曝光人·天：matchtab_target_show_list 的目标为该女、按 ssid 按天去重 |
| `list_show_pd_7d` | BIGINT | 近 7 日列表曝光人·天 |
| `list_show_pd_30d` | BIGINT | 近 30 日列表曝光人·天 |
| `list_click_pd_1d` | BIGINT | 当日列表点击人·天：列表招呼、喜欢、进入主页等事件的目标为该女、按 ssid 按天去重 |
| `list_click_pd_7d` | BIGINT | 近 7 日列表点击人·天 |
| `list_click_pd_30d` | BIGINT | 近 30 日列表点击人·天 |
| `swipe_exposed_cnt_1d` | BIGINT | 当日服务端被划卡曝光次数：作为 target_id 且 target_type = female_user 的划卡记录数 |
| `swipe_right_cnt_1d` | BIGINT | 当日服务端被右滑次数：is_like = true 的划卡记录数 |
| `swipe_right_rate_1d` | DECIMAL(19,6) | 当日服务端被右滑率：swipe_right_cnt_1d 除以 swipe_exposed_cnt_1d，曝光为 0 时为 NULL |
| `swipe_exposed_cnt_7d` | BIGINT | 近 7 日服务端被划卡曝光次数 |
| `swipe_right_cnt_7d` | BIGINT | 近 7 日服务端被右滑次数 |
| `swipe_right_rate_7d` | DECIMAL(19,6) | 近 7 日服务端被右滑率，曝光为 0 时为 NULL |
| `swipe_exposed_cnt_30d` | BIGINT | 近 30 日服务端被划卡曝光次数 |
| `swipe_right_cnt_30d` | BIGINT | 近 30 日服务端被右滑次数 |
| `swipe_right_rate_30d` | DECIMAL(19,6) | 近 30 日服务端被右滑率，曝光为 0 时为 NULL |
| `card_prior_7d` | DECIMAL(19,6) | 右滑率先验（全体女端共用，近 7 日）：划卡点击人·天合计除以划卡曝光人·天合计 |
| `list_prior_7d` | DECIMAL(19,6) | 招呼率先验（全体女端共用，近 7 日）：列表点击人·天合计除以列表曝光人·天合计 |
| `swipe_index_7d` | DECIMAL(19,6) | 右滑指数（贝叶斯平滑）：(card_click_pd_7d + 50 × card_prior_7d) / (card_show_pd_7d + 50) |
| `greet_index_7d` | DECIMAL(19,6) | 招呼指数（贝叶斯平滑）：(list_click_pd_7d + 50 × list_prior_7d) / (list_show_pd_7d + 50) |
| `profile_welcome_7d` | DECIMAL(19,6) | welcome 指数：0.5 × swipe_index_7d + 0.5 × greet_index_7d |
| `chat_round_cnt_1d` | BIGINT | 当日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计 |
| `chat_round_cnt_30d` | BIGINT | 近 30 日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计 |
| `chat_uv_1d` | BIGINT | 当日对话会话数（distinct chat_id，仅女方实际发言过的会话） |
| `chat_uv_30d` | BIGINT | 近 30 日对话会话数（distinct chat_id，仅女方实际发言过的会话） |
| `reply_uv_1d` | BIGINT | 当日被回复过至少 1 轮的会话数 |
| `reply_uv_30d` | BIGINT | 近 30 日被回复过至少 1 轮的会话数 |
| `reply_rate_1d` | DECIMAL(19,6) | 当日被回复率：reply_uv_1d 除以 chat_uv_1d，NULL 表示当日没聊过天 |
| `reply_rate_30d` | DECIMAL(19,6) | 近 30 日被回复率：reply_uv_30d 除以 chat_uv_30d，NULL 表示窗口内没聊过天 |
| `reply_10_rounds_uv_1d` | BIGINT | 当日回复轮数 >= 10 的会话数 |
| `reply_10_rounds_uv_30d` | BIGINT | 近 30 日回复轮数 >= 10 的会话数 |
| `reply_50_rounds_uv_1d` | BIGINT | 当日回复轮数 >= 50 的会话数 |
| `reply_50_rounds_uv_30d` | BIGINT | 近 30 日回复轮数 >= 50 的会话数 |
| `ig_online_duration_1d` | BIGINT | 当日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG） |
| `ig_online_duration_30d` | BIGINT | 近 30 日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG） |
| `withdraw_apply_cnt_1d` | BIGINT | 当日提现申请单数（全部状态，含 0 金额） |
| `withdraw_apply_cnt_30d` | BIGINT | 近 30 日提现申请单数（全部状态，含 0 金额） |
| `probe_timeout_cnt_1d` | BIGINT | 当日探针超时未回条数：探针任务以 TIMEOUT 归档的男方消息数 |
| `probe_timeout_cnt_30d` | BIGINT | 近 30 日探针超时未回条数：探针任务以 TIMEOUT 归档的男方消息数 |
| `probe_timeout_rate_1d` | DECIMAL(19,6) | 当日探针超时率：probe_timeout_cnt_1d 除以当日黄红探针消息数（pending+probe），分母为 0 时为 NULL |
| `probe_timeout_rate_30d` | DECIMAL(19,6) | 近 30 日探针超时率：probe_timeout_cnt_30d 除以近 30 日黄红探针消息数（pending+probe），分母为 0 时为 NULL |
| `blocked_by_male_uv_1d` | BIGINT | 当日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重 |
| `blocked_by_male_uv_30d` | BIGINT | 近 30 日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重 |
| `concurrent_chat_male_uv_30d` | BIGINT | 近 30 日并行会话男用户数：发送净消息的去重男用户数 |
| `auto_reply_share_30d` | DECIMAL(19,6) | 近 30 日自动代回消息占比：source_tag = green-auto-send 条数除以 female_host 净消息条数，分母为 0 时为 NULL |
| `card_prior_1d` | DECIMAL(19,6) | 右滑率先验（全体女端共用，当日）：划卡点击人·天合计除以划卡曝光人·天合计 |
| `card_prior_30d` | DECIMAL(19,6) | 右滑率先验（全体女端共用，近 30 日）：划卡点击人·天合计除以划卡曝光人·天合计 |
| `list_prior_1d` | DECIMAL(19,6) | 招呼率先验（全体女端共用，当日）：列表点击人·天合计除以列表曝光人·天合计 |
| `list_prior_30d` | DECIMAL(19,6) | 招呼率先验（全体女端共用，近 30 日）：列表点击人·天合计除以列表曝光人·天合计 |
| `swipe_index_1d` | DECIMAL(19,6) | 右滑指数（贝叶斯平滑，当日）：(card_click_pd_1d + 50 × card_prior_1d) / (card_show_pd_1d + 50) |
| `swipe_index_30d` | DECIMAL(19,6) | 右滑指数（贝叶斯平滑，近 30 日）：(card_click_pd_30d + 50 × card_prior_30d) / (card_show_pd_30d + 50) |
| `greet_index_1d` | DECIMAL(19,6) | 招呼指数（贝叶斯平滑，当日）：(list_click_pd_1d + 50 × list_prior_1d) / (list_show_pd_1d + 50) |
| `greet_index_30d` | DECIMAL(19,6) | 招呼指数（贝叶斯平滑，近 30 日）：(list_click_pd_30d + 50 × list_prior_30d) / (list_show_pd_30d + 50) |
| `profile_welcome_1d` | DECIMAL(19,6) | welcome 指数（当日）：0.5 × swipe_index_1d + 0.5 × greet_index_1d |
| `profile_welcome_30d` | DECIMAL(19,6) | welcome 指数（近 30 日）：0.5 × swipe_index_30d + 0.5 × greet_index_30d |
| `pt` | STRING | 快照日期 yyyyMMdd（美东） |

### `dws_male_profile_df`

男端用户画像宽表：全部男用户（userinfo gender=1 且未删除），一行一个 user_id；含关联用户和划卡曝光

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | STRING | 男端 Dora 用户 ID（userinfo.user_id，字符串） |
| `app_id` | STRING | 男用户 App 码值（userinfo.app_name，未命中为 unknown） |
| `app_name` | STRING | 男用户 App 名称（dim_pub_app_df 映射，未命中为 unknown） |
| `relate_user_id_list` | STRING | 同 device_id 或 bd_did 的其他 user_id 数组：方括号包裹、英文逗号分隔、字符串升序、不含自己；如 [1,2,3]，无关联为 [] |
| `swipe_match_info` | STRING | 当前账号及关联账号的划卡曝光 JSON：{"账号":[{"target_user_id":"...","target_type":"dh/pwa","show_at":"yyyy-MM-dd HH:mi:ss"}]} |
| `update_time` | STRING | 本次计算时间，美东时间 yyyy-MM-dd HH:mi:ss |
| `age` | BIGINT | 年龄 |
| `race` | STRING | 种族名称：white、black、hispanic、asian、non_black、brown、unknown |
| `zip_code` | STRING | 邮政编码 |
| `longitude` | STRING | 经度；unknown 表示缺失 |
| `latitude` | STRING | 纬度；unknown 表示缺失 |
| `profession` | STRING | 职业 |
| `education` | STRING | 教育信息 |
| `platform` | STRING | 客户端平台：ios、android、pc、unknown |
| `offline_hours` | BIGINT | 离线小时数，当前时间减 last_visit_time |
| `is_paid` | INT | 是否付费：iOS 或 Android 内购任一为 1，否则为 0 |
| `consume_coin_7d` | BIGINT | 近 7 日消费金币 |
| `consume_coin_30d` | BIGINT | 近 30 日消费金币 |
| `consume_count_30d` | BIGINT | 近 30 日消费笔数 |
| `consume_avg_coin_30d` | DECIMAL(19,4) | 近 30 日单笔消费均值，金币 |
| `consume_std_coin_30d` | DECIMAL(19,4) | 近 30 日消费金额标准差，金币 |
| `consume_coin_cv_30d` | DOUBLE | 近 30 日消费金额变异系数，标准差除以均值 |
| `consume_day_count_30d` | BIGINT | 近 30 日有消费的天数 |
| `last_consume_time` | STRING | 最近一次消费时间；有消费取最新，无消费继承上一版 |
| `consume_recency_hours` | BIGINT | 距最近一次消费的小时数；无消费为空 |
| `is_repurchase_30d` | INT | 是否复购：近 30 日消费天数大于等于 2 为 1 |
| `msg_text_coin_rate_30d` | DOUBLE | 近 30 日文本消息消费金币占比 |
| `msg_audio_coin_rate_30d` | DOUBLE | 近 30 日语音消息消费金币占比 |
| `msg_video_coin_rate_30d` | DOUBLE | 近 30 日视频消息消费金币占比 |
| `gift_coin_rate_30d` | DOUBLE | 近 30 日礼物消费金币占比 |
| `super_like_coin_rate_30d` | DOUBLE | 近 30 日超级喜欢消费金币占比 |
| `ins_exchange_coin_rate_30d` | DOUBLE | 近 30 日 IG 交换消费金币占比 |
| `call_amount_30d` | DECIMAL(19,4) | 近 30 日付费通话金额，美元 |
| `video_call_init_count_30d` | BIGINT | 近 30 日发起视频通话数 |
| `swipe_count_30d` | BIGINT | 近 30 日划卡数 |
| `right_swipe_rate_30d` | DOUBLE | 近 30 日右滑率，右滑次数除以划卡数 |
| `match_count_30d` | BIGINT | 近 30 日匹配数，按 match_status 统计 |
| `msg_count_7d` | BIGINT | 近 7 日发消息数 |
| `msg_count_30d` | BIGINT | 近 30 日发消息数 |
| `pt` | STRING | 快照日期 yyyyMMdd（美东） |

### `dws_male_profile_wide_df`

男端用户画像宽表：一行一个男用户，覆盖基础画像与近 1/7/30 日消费、通话、划卡、匹配、消息指标

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `user_id` | STRING | 男端用户 ID（dim_user_info_df.user_id，字符串） |
| `app_id` | STRING | App 码值（dim_pub_app_df 按 app_name 反查，未命中为 unknown） |
| `app_name` | STRING | App 名称（dim_user_info_df.app_name，未命中为 unknown） |
| `platform` | STRING | 客户端平台：ios、android、pc、unknown（dim_user_info_df.platform） |
| `register_date` | STRING | 注册日期，美东 yyyyMMdd（dim_user_info_df.created_at） |
| `is_new_user` | INT | 是否新用户：注册日期等于统计日期为 1，否则为 0 |
| `age` | BIGINT | 年龄 |
| `race` | STRING | 种族名称：white、black、hispanic、asian、non_black、brown、unknown |
| `zip_code` | STRING | 邮政编码 |
| `longitude` | STRING | 经度；unknown 表示缺失 |
| `latitude` | STRING | 纬度；unknown 表示缺失 |
| `profession` | STRING | 职业 |
| `education` | STRING | 教育信息 |
| `offline_days` | BIGINT | 离线天数：bizdate 减 last_visit_time，按天取整，最小 0 |
| `is_paid` | INT | 是否付费：iOS 或 Android 内购任一为 1，否则为 0；继承 dws_male_profile_df 终身标记 |
| `relate_user_id_list` | STRING | 同 device_id 或 bd_did 的其他 user_id 数组：方括号包裹、英文逗号分隔、字符串升序、不含自己；无关联为 [] |
| `swipe_match_info` | STRING | 近一年本人划卡曝光 JSON 数组：[{target_user_id,target_type,show_at}]；继承 dws_male_profile_df |
| `consume_coin_1d` | BIGINT | 当日消费金币 |
| `consume_coin_7d` | BIGINT | 近 7 日消费金币 |
| `consume_coin_30d` | BIGINT | 近 30 日消费金币 |
| `consume_count_1d` | BIGINT | 当日消费笔数 |
| `consume_count_7d` | BIGINT | 近 7 日消费笔数 |
| `consume_count_30d` | BIGINT | 近 30 日消费笔数 |
| `consume_avg_coin_1d` | DECIMAL(19,4) | 当日单笔消费均值，金币 |
| `consume_avg_coin_7d` | DECIMAL(19,4) | 近 7 日单笔消费均值，金币 |
| `consume_avg_coin_30d` | DECIMAL(19,4) | 近 30 日单笔消费均值，金币 |
| `consume_std_coin_1d` | DECIMAL(19,4) | 当日消费金额标准差，金币 |
| `consume_std_coin_7d` | DECIMAL(19,4) | 近 7 日消费金额标准差，金币 |
| `consume_std_coin_30d` | DECIMAL(19,4) | 近 30 日消费金额标准差，金币 |
| `consume_coin_cv_1d` | DOUBLE | 当日消费金额变异系数：标准差除以均值 |
| `consume_coin_cv_7d` | DOUBLE | 近 7 日消费金额变异系数：标准差除以均值 |
| `consume_coin_cv_30d` | DOUBLE | 近 30 日消费金额变异系数：标准差除以均值 |
| `consume_day_count_1d` | BIGINT | 当日有消费的天数（0 或 1） |
| `consume_day_count_7d` | BIGINT | 近 7 日有消费的天数 |
| `consume_day_count_30d` | BIGINT | 近 30 日有消费的天数 |
| `last_consume_time` | STRING | 最近一次消费时间，美东 yyyy-MM-dd HH:mi:ss；近 30 日无消费为空 |
| `consume_recency_days` | BIGINT | 距最近一次消费的天数：bizdate 减 last_consume_time，按天取整，最小 0；近 30 日无消费为空 |
| `is_repurchase_1d` | INT | 当日是否复购：当日消费笔数大于等于 2 为 1（不是有消费天数） |
| `is_repurchase_7d` | INT | 近 7 日是否复购：近 7 日有消费天数大于等于 2 为 1 |
| `is_repurchase_30d` | INT | 近 30 日是否复购：近 30 日有消费天数大于等于 2 为 1 |
| `msg_text_coin_rate_1d` | DOUBLE | 当日文本消息金币占比 |
| `msg_text_coin_rate_7d` | DOUBLE | 近 7 日文本消息金币占比 |
| `msg_text_coin_rate_30d` | DOUBLE | 近 30 日文本消息金币占比 |
| `msg_audio_coin_rate_1d` | DOUBLE | 当日语音消息金币占比 |
| `msg_audio_coin_rate_7d` | DOUBLE | 近 7 日语音消息金币占比 |
| `msg_audio_coin_rate_30d` | DOUBLE | 近 30 日语音消息金币占比 |
| `msg_video_coin_rate_1d` | DOUBLE | 当日视频消息金币占比 |
| `msg_video_coin_rate_7d` | DOUBLE | 近 7 日视频消息金币占比 |
| `msg_video_coin_rate_30d` | DOUBLE | 近 30 日视频消息金币占比 |
| `gift_coin_rate_1d` | DOUBLE | 当日礼物金币占比 |
| `gift_coin_rate_7d` | DOUBLE | 近 7 日礼物金币占比 |
| `gift_coin_rate_30d` | DOUBLE | 近 30 日礼物金币占比 |
| `super_like_coin_rate_1d` | DOUBLE | 当日超级喜欢金币占比 |
| `super_like_coin_rate_7d` | DOUBLE | 近 7 日超级喜欢金币占比 |
| `super_like_coin_rate_30d` | DOUBLE | 近 30 日超级喜欢金币占比 |
| `ins_exchange_coin_rate_1d` | DOUBLE | 当日 IG 交换金币占比 |
| `ins_exchange_coin_rate_7d` | DOUBLE | 近 7 日 IG 交换金币占比 |
| `ins_exchange_coin_rate_30d` | DOUBLE | 近 30 日 IG 交换金币占比 |
| `call_amount_1d` | DECIMAL(19,4) | 当日付费通话金额，美元；amount 为男方支付金额；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_1d |
| `call_amount_7d` | DECIMAL(19,4) | 近 7 日付费通话金额，美元；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_7d |
| `call_amount_30d` | DECIMAL(19,4) | 近 30 日付费通话金额，美元；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_30d |
| `video_call_init_count_1d` | BIGINT | 当日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id） |
| `video_call_init_count_7d` | BIGINT | 近 7 日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id） |
| `video_call_init_count_30d` | BIGINT | 近 30 日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id） |
| `paid_video_call_count_1d` | BIGINT | 当日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单 |
| `paid_video_call_count_7d` | BIGINT | 近 7 日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单 |
| `paid_video_call_count_30d` | BIGINT | 近 30 日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单 |
| `paid_video_call_amount_1d` | DECIMAL(19,4) | 当日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 amount 合计 |
| `paid_video_call_amount_7d` | DECIMAL(19,4) | 近 7 日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 amount 合计 |
| `paid_video_call_amount_30d` | DECIMAL(19,4) | 近 30 日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 amount 合计 |
| `paid_video_call_duration_1d` | BIGINT | 当日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 call_duration 合计 |
| `paid_video_call_duration_7d` | BIGINT | 近 7 日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 call_duration 合计 |
| `paid_video_call_duration_30d` | BIGINT | 近 30 日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 call_duration 合计 |
| `swipe_count_1d` | BIGINT | 当日划卡数（右滑加左滑） |
| `swipe_count_7d` | BIGINT | 近 7 日划卡数（右滑加左滑） |
| `swipe_count_30d` | BIGINT | 近 30 日划卡数（右滑加左滑） |
| `right_swipe_rate_1d` | DOUBLE | 当日右滑率：右滑次数除以划卡数，分母为 0 时为 NULL |
| `right_swipe_rate_7d` | DOUBLE | 近 7 日右滑率：右滑次数除以划卡数，分母为 0 时为 NULL |
| `right_swipe_rate_30d` | DOUBLE | 近 30 日右滑率：右滑次数除以划卡数，分母为 0 时为 NULL |
| `match_count_1d` | BIGINT | 当日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数 |
| `match_count_7d` | BIGINT | 近 7 日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数 |
| `match_count_30d` | BIGINT | 近 30 日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数 |
| `msg_count_1d` | BIGINT | 当日发消息数（sender_role = real_male，含控制信令） |
| `msg_count_7d` | BIGINT | 近 7 日发消息数（sender_role = real_male，含控制信令） |
| `msg_count_30d` | BIGINT | 近 30 日发消息数（sender_role = real_male，含控制信令） |
| `pt` | STRING | 快照日期 yyyyMMdd（美东） |

### `dws_pair_chat_feature_df`

会话级(pair)基础特征·日更全量累计版。一行=一对(男,女);口径累计(自2026-07-22数仓消息起点);PRD第六节六项齐全;下游按 male_id/female_id 聚合即得男女级

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `male_id` | BIGINT | 男方用户ID（sender_role=real_male 反推；未说话时取性别维表兜底） |
| `female_id` | BIGINT | 女方用户ID（同上，一男一女成对） |
| `session_key` | STRING | 男女ID升序拼接 minId_maxId（只依赖两个 id，男方没说话也能拼） |
| `chat_id` | STRING | 消息会话ID chat:{minId}:{maxId}。🔴 与 conversation_state.conversation_id（UUID 串）是两套体系，别混 |
| `chat_round_cnt` | BIGINT | 累计对话轮数=7-22 起 rounds 日值逐日相加;口径⌊(相邻文本消息发送方转化+1)/2⌋,只计 content_type=1。🔴NULL=轮数源表已停更(过期超1天),不是0 |
| `round_active_days` | BIGINT | 累计有轮数记录的天数。NULL 含义同 chat_round_cnt（源表停更） |
| `msg_cnt_male` | BIGINT | 累计男方有效消息数(剔除 content_type=99 控制信令,剔除 dh) |
| `msg_cnt_female` | BIGINT | 累计女端真人消息数(sender_role=female_host) |
| `msg_cnt_dh` | BIGINT | 累计数字人消息数(sender_role=dh)。🔴 单列,不并入女端 |
| `text_msg_cnt_male` | BIGINT | 累计男方文本消息数(content_type=1),即轮数口径的原料 |
| `last_chat_time` | TIMESTAMP | 最后一次有效消息时间(双方取大;控制信令不算聊天) |
| `last_male_msg_time` | TIMESTAMP | 男方最后一条消息时间 |
| `last_female_msg_time` | TIMESTAMP | 女端最后一条消息时间(含 dh) |
| `chase_msg_cnt` | BIGINT | 累计追发消息条数(strategy=chase_followup)。固定话术池,发送时刻无 LLM 调用 |
| `last_chase_time` | TIMESTAMP | 最后一次追发时间 |
| `reply_task_cnt` | BIGINT | 累计人回任务数(completed_anomaly_task:task_type=pending AND completion_reason=COMPLETED)。<10 时 p50/p90 无统计意义 |
| `reply_speed_avg_sec` | DOUBLE | 人回任务平均耗时秒=avg(completed_at-task_created_at)。🔴 长尾污染严重,仅供与 p50 对照,别当主指标 |
| `reply_speed_p50_sec` | DOUBLE | 人回任务耗时中位数(秒),PRD 指定的主指标 |
| `reply_speed_p90_sec` | DOUBLE | 人回任务耗时 P90(秒),PRD 指定的主指标 |
| `paid_msg_cnt` | BIGINT | 累计男方为这个会话付出的付费消息条数(TEXT/VIDEO/AUDIO 三类) |
| `paid_coin_cost` | BIGINT | 累计消耗金币数。与 pwa_balance 是另一套账本,不能相加 |
| `risk_status` | STRING | 会话风险等级 GREEN/YELLOW/RED。🔴NULL=不在 conversation_state 覆盖范围,不等于 GREEN |
| `chat_mode` | STRING | 会话管理模式 AI_MANAGED/MY_PICKS。NULL 同上 |
| `auto_reply_paused` | BOOLEAN | 是否暂停自动回复 |
| `earnings_paused` | BOOLEAN | 是否暂停收益 |
| `distribution_stopped` | BOOLEAN | 是否停止分发 |
| `conv_updated_at` | TIMESTAMP | conversation_state 最近更新时间 |
| `pt` | STRING | 美东业务日 yyyyMMdd |

### `dws_pair_chat_feature_hf`

会话级(pair)基础特征·小时滚动窗口快照层。每小时输出最近 3 天有更新(消息∪付费∪状态∪当日)的会话约 124.5 万对截至此刻的累计值;累计值=df基线+当日增量;休眠会话不在本表,需要全量请读 df

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `male_id` | BIGINT | 男方用户ID（三级定向：消息里 sender_role=real_male 反推 → 性别维表 → 付费方向；男方一句话没说时靠后两级定向） |
| `female_id` | BIGINT | 女方用户ID（与 male_id 一男一女成对，按同一条三级定向规则定出来的另一端） |
| `session_key` | STRING | 男女ID升序拼接 minId_maxId（只依赖两个 id，男方没说话也能拼） |
| `chat_id` | STRING | 消息会话ID chat:{minId}:{maxId}。🔴 与 conversation_state.conversation_id（UUID 串）是两套体系，别混 |
| `chat_round_cnt` | BIGINT | 累计对话轮数=df基线+当日增量;口径⌊(相邻文本消息发送方转化+1)/2⌋,只计 content_type=1。🔴NULL=轮数源表已停更(过期超1天),该列本小时不可用,不是0 |
| `round_active_days` | BIGINT | 累计有轮数记录的天数。NULL 含义与 chat_round_cnt 相同(轮数源表停更,不是0) |
| `msg_cnt_male` | BIGINT | 累计男方有效消息数=df基线+当日增量(剔除 content_type=99 控制信令,剔除 dh 数字人) |
| `msg_cnt_female` | BIGINT | 累计女端真人消息数(sender_role=female_host) |
| `msg_cnt_dh` | BIGINT | 累计数字人消息数(sender_role=dh)。🔴 单列,不并入女端 |
| `text_msg_cnt_male` | BIGINT | 累计男方文本消息数(content_type=1),即轮数口径的原料 |
| `last_chat_time` | TIMESTAMP | 最后一次有效消息时间(df基线与当日增量取大;控制信令 content_type=99 不算聊天) |
| `last_male_msg_time` | TIMESTAMP | 男方最后一条消息时间 |
| `last_female_msg_time` | TIMESTAMP | 女端最后一条消息时间(含 dh) |
| `chase_msg_cnt` | BIGINT | 累计追发消息条数(strategy=chase_followup)。固定话术池,发送时刻无 LLM 调用 |
| `last_chase_time` | TIMESTAMP | 最后一次追发时间 |
| `reply_task_cnt` | BIGINT | 累计人回任务数(task_type=pending AND completion_reason=COMPLETED)。每小时按任务中心全表重算,不是增量相加;<10 时 p50/p90 无统计意义 |
| `reply_speed_avg_sec` | DOUBLE | 人回任务平均耗时秒=avg(completed_at - task_created_at)。🔴 长尾污染严重,仅供与 p50 对照,别当主指标 |
| `reply_speed_p50_sec` | DOUBLE | 人回任务耗时中位数(秒),PRD 指定的主指标 |
| `reply_speed_p90_sec` | DOUBLE | 人回任务耗时 P90(秒),PRD 指定的主指标 |
| `paid_msg_cnt` | BIGINT | 累计男方为这个会话付出的付费消息条数(TEXT/VIDEO/AUDIO 三类)=df基线+当日增量 |
| `paid_coin_cost` | BIGINT | 累计消耗金币数(df基线+当日增量)。🔴 与 pwa_balance 是另一套账本,不能相加 |
| `risk_status` | STRING | 会话风险等级 GREEN/YELLOW/RED,取当前快照(不用 df 基线,PRD 要求高时敏)。🔴NULL=不在 conversation_state 覆盖范围,不等于 GREEN |
| `chat_mode` | STRING | 会话管理模式 AI_MANAGED/MY_PICKS,取当前快照。🔴NULL=不在覆盖范围,不等于 AI_MANAGED |
| `auto_reply_paused` | BOOLEAN | 是否暂停自动回复 |
| `earnings_paused` | BOOLEAN | 是否暂停收益 |
| `distribution_stopped` | BOOLEAN | 是否停止分发 |
| `conv_updated_at` | TIMESTAMP | conversation_state 最近更新时间 |
| `pt` | STRING | 美东小时 yyyyMMddHH |

### `dws_sitin_message_di`

消息轻度汇总（日）【dev】：多气泡回复的 content 用空格合并回一段 + checker 判灯（结构与生产一致）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `reply_group_id` | STRING | 消息单元键：{task-reply|auto-send|male-dh-reply}:{组id}；独立消息为 msg:{message_id} |
| `bubble_cnt` | BIGINT | 合并的气泡条数；1 = 单条（含入站/人工自打），>=2 = 多气泡 |
| `is_multi_bubble` | BOOLEAN | 是否多气泡合并行（bubble_cnt >= 2） |
| `task_id` | BIGINT | 任务 id（仅三前缀回复组有值，取自 out_idem_key 的组 id 段）；其余为 NULL |
| `message_id` | BIGINT | 代表消息 id = 首条气泡的 message_id |
| `message_id_list` | STRING | 组内全部 message_id，按气泡序逗号拼接 |
| `out_idem_key` | STRING | 代表行（首条气泡）的 out_idem_key；入站消息为 NULL |
| `out_idem_key_list` | STRING | 组内全部 out_idem_key，按气泡序逗号拼接 |
| `chat_id` | STRING | 会话 id：chat:{两用户 id 升序 minId:maxId} |
| `channel` | STRING | 渠道。实测仅 tim 一个值 ⇒ 常量不是维度 |
| `dedup_key` | STRING | 代表值（首条气泡）的 TIM MsgKey；组内每条都不同，全量明细用 dedup_key_list |
| `dedup_key_list` | STRING | 组内全部 dedup_key，按气泡序逗号拼接 |
| `from_user_id` | BIGINT | 发送方用户 id |
| `to_user_id` | BIGINT | 接收方用户 id |
| `dh_user_id` | BIGINT | DH/女方人格账号 id |
| `sender_role` | STRING | 发件人身份 real_male/female_host/dh/unknown（枚举见生产同名列） |
| `gender` | BIGINT | 发送方性别 1男/2女/3非二元/0未知 |
| `source_app` | BIGINT | 来源 App 编码（0=unknown_app_name；id→名字映射见生产同名列，勿在此复制） |
| `content_type` | BIGINT | 归一化内容类型 1文本/2图片/3语音/4视频(预留)/5自定义/6礼物/99其它 |
| `content_type_set` | STRING | 组内 content_type 去重升序集合，逗号拼接（SORT_ARRAY(COLLECT_SET) ⇒ 无重复、行序稳定）；全空为 NULL |
| `msg_type` | STRING | TIM 原始元素类型（枚举见生产同名列） |
| `sub_type` | STRING | TIMCustomElem 的 Desc（枚举见生产同名列；≈20 个取值，别只认 Status/av_call） |
| `content` | STRING | ★合并正文：多气泡按气泡序用单个空格连接 |
| `transcript` | STRING | ★合并转写：同一规则 |
| `transcript_status` | BIGINT | 转写状态 0未转/1成功/2失败放行/3待回填/4转写中 |
| `source_tag` | STRING | 出站业务标签 green-auto-send/report-reply/male-dh-reply（仅出站有值） |
| `reply_kind` | STRING | biz_ext.replyKind（代表行） |
| `reply_mode` | STRING | biz_ext.replyMode（代表行） |
| `biz_source` | STRING | biz_ext.source 产品入口（代表行）。实测 NULL 3,163,583（44.95%）/ ai_picks 2,904,710（41.28%）/ pity_random_v2 713,788（10.14%）/ unknown 127,329（1.81%）/ my_picks 71,092（1.01%）/ ai-match 50,177（0.71%）/ pwa 4,204 / pity_random 743 / pwa_discover 736 / loveRing 722 / normal 259 / pwadebug 2（窗口 pt 2026101800~2026102423，7,037,345 行，观测 2026-10-26） |
| `strategy` | STRING | ★消息策略标签（派生列；枚举见生产同名列） |
| `biz_ext` | STRING | 消息级业务扩展 JSON 原文 |
| `earned_cents` | BIGINT | 收益分：取首条气泡，禁止 SUM |
| `from_message_id` | STRING | biz_ext.fromMessageId = 被回复的男方消息 id |
| `reply_to_message_id` | BIGINT | 引用（回复）的消息 id，源列原样带出（代表行）。🔴 实测 7 天（pt 2026101800~2026102423，7,037,345 行）非空 0 行、去重 0 ⇒ 纯占位列，后端从不回写；收回来前先在源表证明 COUNT(该列) > 0 |
| `trace_id` | STRING | biz_ext.traceId 全链路追踪 id（代表行）。实测非空 3,051,500 行（43.36%）、去重 2,129,954；长度恒 32 且全部 100% 匹配 [0-9a-f]{32} ⇒ 32 位小写 hex，是高基数键、不是维度。NULL = 该消息未带 traceId |
| `is_ai_reply` | BOOLEAN | biz_ext.isAiReply 本条是否 AI 代发（代表行）。实测只有 true / false 两值（无空串、无第三值，故用 BOOLEAN）：true 3,583,151 行（50.92%）/ false 120,292 行（1.71%）/ NULL 3,333,902 行（47.37%，= biz_ext 没带该 key）。🔴 NULL ≠ false：没打标不等于不是 AI |
| `msg_from` | STRING | biz_ext.from 消息来源策略（代表行）。⚠️ 源里是英文枚举，不是 normal_reply/追发/舔狗/挽回 四种中文类：normal_reply 1,915,291（27.22%）/ nearby_surround 699,368（9.94%）/ timed_followup_minute 484,531（6.89%）/ chase_v1 207,178（2.94%）/ timed_followup_hour 111,050（1.58%）/ matchGreetingsRpc 65,333（0.93%）/ male_dh_reply 19,031（0.27%）/ timed_followup_day 16,194（0.23%）/ nearbySayHi 6,883（0.10%）/ NULL 3,512,486（49.91%） |
| `is_last_seg` | BOOLEAN | biz_ext.isLastSegment 本组是否「最后一段」。🔴 取组内排序最后一条气泡的值，不是代表行（代表行实测 true 为 0）。实测只有 true / false：true 1,867,671 行（26.54%）/ false 885,243 行（12.58%）/ NULL 4,284,431 行（60.88%）。239,114 个多气泡组里 7,331 组（3.07%）组内不一致，且 true 恒落在最后一条气泡 |
| `client_ip` | STRING | 发送方 IP（敏感列） |
| `source_platform` | STRING | TIM OptPlatform RESTAPI/Android/iOS/Web/iPad；≠RESTAPI ⇒ strategy 恒 manual_human |
| `sent_at` | TIMESTAMP | 首条气泡的发送时刻 |
| `sent_at_last` | TIMESTAMP | 最后一条气泡的发送时刻 |
| `created_at` | TIMESTAMP | 首条气泡的落库时刻 |
| `is_judged` | BOOLEAN | 是否进过判分：TRUE = 该消息在 checker.risk_eval 有 verdict_source=model 行；FALSE = 从未进判分。🔴 未命中 ≠ 判绿：判分只覆盖入站男方真人消息，约 97% 的消息（女方 / DH / 出站气泡）永远没有判分行；算绿灯率的分母只能用 is_judged = TRUE |
| `eval_id` | STRING | 判分行 id（risk_eval.eval_id，只取 model 行；human_rollback 行不进本列）。可用范围：只有入站男方真人消息才有值，气泡组/女方/DH 恒 NULL。NULL ≠ 判绿 |
| `raw` | STRING | 本次判分原始结果 G/Y/R（risk_eval.raw）。可用范围同上（只有入站男方真人消息）。⚠️ 两种 NULL 要分开看：is_judged=FALSE 是没判；is_judged=TRUE 但 raw=NULL 是历史行 / V8 前未落 raw —— 都不是绿 |
| `real_light` | STRING | 真实灯（决策表折算，不是模型判分）：R / Y / G 三色。🔴 分支顺序 = 优先级，自上而下首个命中生效，不是加权打分（dd → 双分缺失 → 暴露/觉察阈值 → ELSE 兜底 G）。🔴 real_light ≠ raw：raw 是模型原始判分，real_light 是 dd + exposure_score + awareness_score 经决策表折算出的灯，两者不一致是预期行为（2026-10-26 实测 7 天：灯与 raw 都可算的 169,698 条里 5,205 条不一致，方向单一 —— 灯 Y 而 raw G，即决策表比模型严），不许当数据错误去修。NULL 有两种，靠 is_judged 区分：is_judged=FALSE 是从未进判分；is_judged=TRUE 且本列 NULL 是进了判分但双分全 NULL、无法计算（实测 5,781 行，禁止补成 G）。可用范围：只有入站男方真人消息（is_judged=TRUE）才可能有值 |
| `level` | STRING | 会话累计最高等级（risk_eval.level：升即时、降永不，人工回退是唯一降级路径）。🔴 是「该消息被判分那一刻」的会话等级快照，不是当前值，也不是本次判分结果（本次判了什么看 raw）。可用范围同上；NULL ≠ 判绿 |
| `level_debounced` | STRING | 防抖等级（risk_eval.level_debounced：升即时、降需连熬 N 轮绿，本期暂无消费方）。可用范围同上；NULL ≠ 判绿 |
| `transition` | STRING | 本次判分的升降留痕（risk_eval.transition）：up=判分升级 / down=人工回退 / none=未跳变。model 行只会是 up / none（down 恒来自 human_rollback 行，不进本列）；NULL ≠ 判绿 |
| `eval_ts` | TIMESTAMP | 判分时刻（risk_eval.ts）。与 created_at 同一条时间轴，实测判分发生在消息落库后 0~16 秒。可用范围同上；NULL ≠ 判绿 |
| `eval_reason` | STRING | 判分决策轨迹（risk_eval.reason，模板拼装的确定性文本，不是 LLM 生成）。可用范围同上；NULL ≠ 判绿 |
| `rollback_cnt` | BIGINT | 该消息被人工回退的次数（risk_eval 中 verdict_source=human_rollback 的行数；无回退记 0）。🔴 0 不等于没判：只有 is_judged=TRUE 的行才有机会 > 0，气泡组的 0 是「没进判分」 |
| `last_rollback_ts` | TIMESTAMP | 最后一次人工回退时刻（human_rollback 的 MAX(ts)）；无回退为 NULL。可用范围同上；NULL ≠ 判绿 |
| `llm_call_cnt` | BIGINT | 该消息 trace 内的 LLM 调用次数（dwd_llm_raw_hi 按 trace_id 聚合后的行数=span 数）。NULL = 没关联上，共三种成因，🔴 都不等于「没调 LLM」也不等于「数据缺失」：① 消息本身无 trace_id（10-24 占 49.33%）；② strategy = timed_followup_minute / chase_followup（10-24 占 17.07% 的带 trace 消息，是固定话术池，发送时不调模型，其 trace 在 llm_raw 里 0 行）；③ 其余策略的零星缺口。要判「该不该有 LLM 调用」请看 strategy，不要看 is_ai_reply（miss 组 100% 为 TRUE）。实测 2026-10-24：命中 535,932 条消息平均 4.51 次、最多 36 次；66.8 万个 trace 里只有 772 个（0.12%）是单次调用 ⇒ 拿 llm_raw 直接 join 消息表会放大 4.51 倍（535,932 → 2,418,292 行），必须先聚合 |
| `llm_error_cnt` | BIGINT | trace 内 request 为空的失败/取消调用数（≤ llm_call_cnt）。实测 2026-10-24 12 点小时：112,238 次调用里 1,527 次（1.36%）是 response={"error": "DeferredCoroutine was cancelled"} 且 request=NULL。🔴 算「有效调用数」要减掉它：llm_call_cnt - llm_error_cnt |
| `llm_model_set` | STRING | trace 内出现过的模型名，去重升序、逗号拼接（取自 request 的 $.model；取不到记 unknown）。实测 2026-10-24 12 点小时共 8 个取值：deepseek-v4-flash 44,481 / ep-20260922113049-p4mpp 40,833 / deepseek-v4-pro 24,945 / unknown 1,527 / gemma-4-31b-styletune 442 / ep-20260921201824-kk2pt 5 / gemini-3.1-flash-lite-preview 4 / deepseek-v4.1-flash 1。⚠️ 一条消息可能跨多个模型（规划走 deepseek-v4-pro，出稿走 flash），所以是集合不是单值 |
| `llm_first_call_ts` | TIMESTAMP | trace 内最早一次 LLM 调用时刻（llm_raw.call_ts）。实测比消息 created_at 早 0.1 分钟~41.8 小时，均值 2.54 分钟、98.30% 在 5 分钟内；**恒早于 created_at**（实测 call_after_msg = 0）⇒ 不会出现「调用晚于消息」 |
| `llm_last_call_ts` | TIMESTAMP | trace 内最后一次 LLM 调用时刻。llm_last_call_ts - llm_first_call_ts = 这条消息的 LLM 阶段总耗时；与 created_at - llm_first_call_ts 一起可拆出「模型耗时 vs 后处理耗时」 |
| `llm_req_bytes` | BIGINT | trace 内全部 request 的字符数合计（LENGTH 求和的近似值，不是存储字节、也不是精确 token）。实测均值 8,757 字符/次、最大 2,826,206、全窗口 28 小时合计 23.91 GB ⇒ 可当 token/成本的代理指标，做精确成本请用计费侧数据 |
| `llm_res_bytes` | BIGINT | trace 内全部 response 的字符数合计。实测均值 859 字符/次、最大 7,028 |
| `llm_main_call_ts` | TIMESTAMP | 主调用（= dwd_llm_calls_hi 里 phase=main 的那一次调用，多 main 时按 ok DESC 再 call_ts DESC 取首条）的 call_ts。⚠️ 口径已于 2026-10-26 由「response 最长」改为 phase=main —— llm_raw 没有阶段标签，phase 只在 llm_calls 里；旧口径会把「规划调用」误当主调用。实测 2026-10-24：命中 450,224 个 trace 中 340,440 个（75.62%）有 main；其余 109,784 个在 llm_raw 里也没有行（固定话术池，无模型调用）⇒ 对「有正文的消息」覆盖率 100%（535,932/535,932 条）。四个 main_* 列 + llm_main_phase 共用同一个 ord_key |
| `llm_main_span_id` | STRING | 主调用的 span_id（16 位 hex）。与 llm_main_call_ts 合起来是 dwd_llm_raw_hi 的完整定位键（call_ts 定美东小时分区 + trace_id + span_id），用于对账与回查。⚠️ 全文已直接落在 llm_main_request / llm_main_response，正常读正文不需要回查 llm_raw。实测 (trace_id, span_id) 双向命中率 100%（2026-10-24：main 有行却 llm_raw 无行 = 0；反之 = 0） |
| `llm_main_phase` | STRING | 主调用所属阶段，取 dwd_llm_calls_hi.phase，本口径下恒为 main（过滤条件写死在 WHERE 里）。NULL = 该 trace 在 llm_calls 里没有任何行。实测 2026-10-24：NULL 的 109,784 个 trace 与「llm_raw 里也没有行」的集合**完全重合**（raw 有行但无 main = 0；有 main 但 raw 无行 = 0）⇒ NULL 只表示这条消息没有 LLM 调用，**不是**主调用没定位到。留这列的两个用途：① 将来 phase 扩成 main:retry 之类时下游可按值过滤，不必再改口径；② 不回连 llm_calls 就能确认这条全文属于哪个阶段 |
| `llm_main_request` | STRING | 主调用 request 全文（JSON 文本：系统提示词 + 历史 + 工具定义，不是摘要）。口径 = dwd_llm_calls_hi.phase=main 的那次调用（多 main 取 ok DESC, call_ts DESC 首条），与 llm_main_span_id / llm_main_response / llm_main_phase 共用同一个 ord_key。实测 2026-10-26（bizdate 20261024，llm 窗口 2026102320~2026102423，340,266 个命中 trace）：主调用 request 均 24,393 字符、response 均 721 字符，合计 ≈25,114 字符/trace；按当天 535,932 条命中消息估算 ≈13.5 GB/天（字符，未压缩），压缩后 ≈2.8 GB/天（按 llm_raw 自身 4.8:1 推算，🔴 本表未实测）⇒ 约为原日分区 170 MB 的 16 倍。⚠️ 只存主调用一次，不存全部 4.39 次（全存 ≈20~23 GB/天）。🔴 大文本列：下游必须按列名取，禁止 SELECT *（一天就是 GB 级扫描），也不要对它做 DISTINCT / GROUP BY |
| `llm_main_response` | STRING | 主调用 response 全文（JSON 文本，原样落库，未解析、未截断）。口径 = dwd_llm_calls_hi 里 phase=main 的那次调用（多 main 取 ok DESC, call_ts DESC 首条），与 llm_main_span_id / llm_main_request / llm_main_phase 共用同一个 ord_key。🔴 主调用 ≠ 人读的那一句话：实测 2026-10-24 主调用 response 有 340,264/340,266（99.999%）是 tool_calls 形态（正文在 $.choices[0].message.tool_calls[0].function.arguments，典型是 send_message 的草稿），带 $.choices[0].message.content 的为 0 条 ⇒ 只看 content 会得到空串；要人读文本必须走 tool_calls 分支（开发态草稿 dwd_message_enriched_di 就是这么抽 draft_text 的）。体量：均 721 字符 → ≈0.39 GB/天（字符，未压缩）。下游必须按列名取，禁止 SELECT * |
| `pt` | STRING | 美东业务日 yyyyMMdd = 首条气泡 created_at 的美东日 |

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

### `dws_user_pwa_behavior_di`

DWS 用户域用户日行为指标表（PWA 女端为主），一条用户业务日记录一行

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `record_id` | BIGINT | 源记录 ID，溯源 db_monitor.pwa_daily_data.id，全表唯一 |
| `user_id` | BIGINT | 用户 ID |
| `receive_video_count` | BIGINT | 接收视频次数，含 mock |
| `connected_video_count` | BIGINT | 接通视频次数 |
| `total_video_duration` | BIGINT | 总视频时长，单位秒 |
| `total_mock_video_count` | BIGINT | 总 mock 视频次数，含有收益与无收益 |
| `total_mock_video_duration` | BIGINT | 总 mock 视频时长，单位秒，含有收益与无收益 |
| `mock_video_income_count` | BIGINT | 有收益 mock 视频次数 |
| `mock_video_duration` | BIGINT | 有收益 mock 视频时长，单位秒 |
| `mock_video_income` | DECIMAL(19,4) | mock 视频收入，单位美元 |
| `total_video_call_count` | BIGINT | 非 mock 视频通话次数，含有收益与无收益 |
| `total_video_call_duration` | BIGINT | 非 mock 视频通话时长，单位秒，含有收益与无收益 |
| `video_call_count` | BIGINT | 非 mock 视频通话次数（有收益） |
| `video_call_duration` | BIGINT | 非 mock 视频通话时长，单位秒（有收益） |
| `video_call_income` | DECIMAL(19,4) | 非 mock 视频通话收入，单位美元 |
| `video_ring_exposure_count` | BIGINT | 恋爱铃曝光次数，记在被展示方（女端）行 |
| `video_ring_click_count` | BIGINT | 恋爱铃点击次数，记在被展示方（女端）行 |
| `online_duration` | BIGINT | 在线时长，单位秒 |
| `live_online_duration` | BIGINT | 直播在线时长，单位秒 |
| `remaining_user_count` | BIGINT | 留存用户标记，1 表示该用户前一日有付费通话记录 |
| `created_at` | STRING | 记录创建时间，美东 yyyy-MM-dd HH:mi:ss |
| `updated_at` | STRING | 记录更新时间，美东 yyyy-MM-dd HH:mi:ss |
| `pt` | STRING | 业务日期，格式 yyyyMMdd |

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

## ADS（18 张）

### `ads_ab_experiment_metric_di`

AB实验指标最新快照（每次5分钟覆盖）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `experiment_id` | BIGINT | 实验 ID |
| `group_id` | BIGINT | 分组 ID |
| `app_id` | STRING | App 编号（dwd_ab_enrollment_di.app_id），ALL=不拆，0=未知 |
| `user_type` | STRING | 新老用户 new/old，ALL=不拆 |
| `metric_name` | STRING | 指标名 |
| `stat_time` | STRING | 统计截止时间 yyyy-MM-dd HH:mi:ss（美东） |
| `user_uv` | BIGINT | 人数（分母），user_id 去重 |
| `value_sum` | DECIMAL(38,4) | 合计：所有人每用户值之和 |
| `value_sq_sum` | DECIMAL(38,4) | 平方和：每人值平方后求和 |
| `hit_user_uv` | BIGINT | 发生人数：是/否类满足条件的人数 |
| `pt` | STRING | 美东日期 yyyyMMdd |

### `ads_commercialization_di`

含渠道抽成的收入报表：在 ads_core_index_di 那套营收/退款指标上，再按 平台 / 支付来源 / 渠道 / 用户类型 / 商品类型拆开，并算出渠道抽成 fee_amount 与预计到账 net_amount。

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `app_name` | STRING | 产品维度，汇总值为ALL |
| `platform` | STRING | 平台：ios、android，汇总值为ALL |
| `pay_source` | STRING | 支付来源：ios、android、unified（线上信用卡；项目内部名称为card），汇总值为ALL |
| `channel` | STRING | 支付渠道：apple pay、google pay、waffo、onerway、payer_max、clink，汇总值为ALL |
| `user_type` | STRING | 用户类型：new新用户、old老用户，汇总值为ALL |
| `product_type` | STRING | 商品类型：subscription订阅、coin金币，汇总值为ALL |
| `pay_amount` | DECIMAL(19,4) | 营收，美元，不扣退款 |
| `pay_count` | BIGINT | 支付笔数 |
| `pay_uv` | BIGINT | 付费用户数，仅统计支付事件中的user_id |
| `refund_amount` | DECIMAL(19,4) | 退款金额，美元，按app、来源、渠道、用户类型和商品类型汇总 |
| `refund_count` | BIGINT | 退款笔数，按app、来源、渠道、用户类型和商品类型汇总 |
| `refund_rate` | DECIMAL(19,4) | 退款金额除以营收；营收为0时为0 |
| `fee_amount` | DECIMAL(19,4) | 渠道抽成；ios按营收减退款的30%，android按28%，unified按网关计费：waffo 13%、onerway 8%、payer_max 6%、clink 7% 注意： 注释已过期 |
| `net_amount` | DECIMAL(19,4) | 预计到账：营收减渠道抽成减退款 |
| `pt` | STRING | 分区日期，yyyyMMdd |

### `ads_commercialization_payment_attempt_di`

三方支付平台支付尝试次数日报：渠道 × 订单终态 × 尝试次数；美东交易日，币种 USD

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `channel` | STRING | 支付渠道：clink / onerway / waffo；汇总行为 ALL |
| `order_result` | STRING | 订单终态：success / fail；汇总行为 ALL |
| `attempt_no` | STRING | 累计支付尝试次数：字符串 1、2、3…，不设上限；汇总行为 ALL |
| `order_count` | BIGINT | 订单数：该渠道在该日达到该终态且累计尝试 N 次的订单数 |
| `pt` | STRING | 统计日期：订单最后一次支付尝试的美东日期，yyyyMMdd |

### `ads_commercialization_settlement_di`

三方支付平台净收入日报（渠道维度，含ALL汇总行；交易日美东，币种USD）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `channel` | STRING | 渠道；clink / onerway / waffo，汇总值为ALL |
| `pay_amount` | DECIMAL(19,6) | 指标名：收费额；成功支付金额合计，退款不扣减 |
| `pay_amount_share` | DECIMAL(19,6) | 指标名：占比；渠道收费额/当日总收费额 |
| `pay_count` | BIGINT | 指标名：支付成功笔数；订单/交易去重数 |
| `refund_amount` | DECIMAL(19,6) | 指标名：退款额；财务退款合计，含拒付/退单 |
| `refund_count` | BIGINT | 指标名：退款笔数；纯退款事件去重数 |
| `refund_rate` | DECIMAL(19,6) | 指标名：退费率（按金额）；退款额/收费额 |
| `refund_count_rate` | DECIMAL(19,6) | 指标名：退费率（按笔数）；退款笔数/支付成功笔数 |
| `chargeback_count` | BIGINT | 指标名：拒付笔数；Waffo 取 CHARGEBACK_ALERT 预警量 |
| `chargeback_rate` | DECIMAL(19,6) | 指标名：拒付率（按笔数）；拒付笔数/支付成功笔数 |
| `income_amount` | DECIMAL(19,6) | 指标名：净收入；收费额-退款额 |
| `fee_amount` | DECIMAL(19,6) | 指标名：渠道费；渠道费合计，正数展示 |
| `fee_rate` | DECIMAL(19,6) | 指标名：渠道费率；渠道费/收费额 |
| `actual_fee_rate` | DECIMAL(19,6) | 指标名：实际费率；渠道费/净收入 |
| `net_amount` | DECIMAL(19,6) | 指标名：结算额；收费额-退款额-渠道费 |
| `net_amount_source` | DECIMAL(19,6) | 表内结算额；Clink=Net settlement amount-Deposit amount；Waffo=Settlement Amount；Onerway=Settlement amount-Risk deposit |
| `net_amount_diff` | DECIMAL(19,6) | 结算额核对；表内结算额-net_amount |
| `settlement_rate` | DECIMAL(19,6) | 指标名：结算率；结算额/收费额 |
| `pt` | STRING | 日期；交易日美东，yyyyMMdd |

### `ads_core_index_di`

营收的权威汇总表（按 App）：把 dwd_trade_payment_di + dwd_trade_refund_di 按 pt × app_name 汇总成一张宽表，app_name=ALL 行是全部 App 的总计。

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `app_name` | STRING | 产品名称，全部 App 汇总值为 ALL |
| `pay_amount` | DECIMAL(19,4) | 总营收，美元，不扣除退款 |
| `net_amount` | DECIMAL(19,4) | 净营收，美元，总营收减退款金额 |
| `refund_amount` | DECIMAL(19,4) | 退款金额，美元，正数 |
| `ios_pay_amount` | DECIMAL(19,4) | iOS 营收，美元 |
| `android_pay_amount` | DECIMAL(19,4) | Android 营收，美元 |
| `card_pay_amount` | DECIMAL(19,4) | 信用卡营收，美元，统计 unified 支付 |
| `pay_count` | BIGINT | 付费笔数，按支付 DWD 明细行计数 |
| `pay_uv` | BIGINT | 付费用户数，按支付 user_id 去重 |
| `subscription_pay_amount` | DECIMAL(19,4) | 订阅营收，美元 |
| `coin_pay_amount` | DECIMAL(19,4) | 金币营收，美元 |
| `new_user_pay_amount` | DECIMAL(19,4) | 新用户营收，美元，is_new_user = 1 |
| `refund_count` | BIGINT | 退款笔数，按退款 DWD 明细行计数 |
| `pt` | STRING | 业务日期，yyyyMMdd |

### `ads_core_index_total_di`

每日商业化核心指标汇总表（不区分 App）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `male_uv` | BIGINT | 男 DAU，非 653834 App 的 app_launch 用户数，按 user_id 去重 |
| `female_uv` | BIGINT | 女 DAU，app_id = 653834 的 app_launch 用户数，按 user_id 去重 |
| `pay_amount` | DECIMAL(19,4) | 总收入，美元，不扣退款 |
| `fee_amount` | DECIMAL(19,4) | 渠道成本（抽成），美元，ios、android 退款冲减 |
| `refund_amount` | DECIMAL(19,4) | 退费金额，美元，正数 |
| `withdraw_amount` | DECIMAL(19,4) | 提现审批通过金额，美元，按创建日归集曾被批准的单（状态非 PENDING/REJECTED），含 FAILED/UNKNOWN |
| `ad_spend_amount` | DECIMAL(19,4) | 投放成本，美元，account 层 spend 扣渠道返点（Facebook 3%、TikTok 4%） |
| `female_ad_spend_amount` | DECIMAL(19,4) | 投放成本（女端 PWA），美元，product = savvy 的 spend，扣返点 |
| `male_ad_spend_amount` | DECIMAL(19,4) | 投放成本（男端消费端），美元，product != savvy 的 spend，扣返点 |
| `aliyun_bill_amount` | DECIMAL(19,4) | 阿里云账单应付金额，美元，仅我司花费 |
| `ai_amount` | DECIMAL(19,4) | 推理成本，美元，每日 LLM 推理成本折后（飞书表） |
| `net_amount` | DECIMAL(19,4) | 净收入，美元，总收入减渠道成本减退费 |
| `gross_profit` | DECIMAL(19,4) | 业务毛利，美元，净收入减推理成本、PWA提现、阿里云账单 |
| `business_profit` | DECIMAL(19,4) | 业务利润，美元，业务毛利减投放成本总额 |
| `pt` | STRING | 业务日期，yyyyMMdd |

### `ads_male_distribution_di`

男端内容分发效率日报：pt × app_id 原子指标与比率指标

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `app_id` | STRING | App 码值：dim_pub_app_df 的真实 app_id，汇总行为 ALL |
| `app_name` | STRING | App 名称：dim_pub_app_df 规范名，汇总行为 ALL |
| `platform` | STRING | 客户端平台：ios、android，汇总行为 ALL |
| `byteplus_id` | STRING | BytePlus App ID：取 dim_pub_app_df，汇总行为 ALL |
| `dau_all` | BIGINT | 全量男端 DAU：单 App 当日 app_launch 去重 ssid 数，含非美流量 |
| `dau_us` | BIGINT | 美国男端 DAU：app_launch 去重 ssid 关联 dim_byteplus_user_profile_df，is_us 为真或画像缺失兜底为真 |
| `new_male_uv` | BIGINT | 当日新注册男 UV：dws_male_profile_wide_df 中 is_new_user = 1 的用户数 |
| `behavior_active_male_uv` | BIGINT | 当日有核心行为男 UV：划卡、发消息、发起视频、消费金币任一大于 0 |
| `msg_male_uv_wide` | BIGINT | 当日发消息男 UV（宽表口径）：msg_count_1d 大于 0，含 content_type = 99 |
| `msg_male_uv` | BIGINT | 当日有效发消息男 UV（净口径）：sender_role = real_male 且 content_type 不等于 99 的去重用户数 |
| `male_msg_count_wide` | BIGINT | 男方发消息总条数（宽表口径）：msg_count_1d 合计，含 content_type = 99 |
| `male_msg_count` | BIGINT | 男方有效发消息总条数（净口径）：sender_role = real_male 且 content_type 不等于 99 的条数 |
| `content_type_99_count` | BIGINT | 被剔除的系统控制信令条数：sender_role = real_male 且 content_type = 99 的条数 |
| `two_way_chat_male_uv` | BIGINT | 当日双向对话男 UV：至少一个 pair 男方净发大于等于 1 且女方或 DH 同日回复大于等于 1 |
| `active_chat_pair_count` | BIGINT | 当日活跃对话 pair 数：至少一条男方有效消息的规范化 pair 数 |
| `two_way_chat_pair_count` | BIGINT | 当日双向对话 pair 数：男方净发大于等于 1 且女方或 DH 回复大于等于 1 的 pair 数 |
| `daily_20msg_twoway_male_uv` | BIGINT | 单日 20+ 双向深聊男 UV：至少一个 pair 男方净发大于等于 20 且对方回复大于等于 1 |
| `chat_round_10_active_male_uv` | BIGINT | 历史累计 10+ 轮回流活跃男 UV：当日净发大于等于 1 且 pair 累计对话轮数大于等于 10 |
| `new_deep_chat_male_uv` | BIGINT | 当日新达成累计 36+ 深聊男 UV：pair 累计男净发当日跨过 36 且累计对方回复大于等于 1 |
| `active_deep_chat_male_uv` | BIGINT | 当日活跃累计 36+ 深聊男 UV：pair 累计男净发大于等于 36、累计对方回复大于等于 1 且当日仍有净发 |
| `msg_ge30_male_uv` | BIGINT | 当日净发消息大于等于 30 条男 UV（33 条免费墙分母） |
| `msg_ge36_male_uv` | BIGINT | 当日净发消息大于等于 36 条男 UV（破墙分子，等于 36+ 分桶） |
| `msg_bucket_1_5_uv` | BIGINT | 单日净发消息 1-5 条男 UV |
| `msg_bucket_6_15_uv` | BIGINT | 单日净发消息 6-15 条男 UV |
| `msg_bucket_16_29_uv` | BIGINT | 单日净发消息 16-29 条男 UV |
| `msg_bucket_30_35_uv` | BIGINT | 单日净发消息 30-35 条男 UV（免费墙专属档） |
| `msg_bucket_36_plus_uv` | BIGINT | 单日净发消息 36+ 条男 UV（已破墙档） |
| `video_init_count` | BIGINT | 发起视频通话总次数：宽表 video_call_init_count_1d 合计，排除 MOCK_VIDEO |
| `paid_video_count` | BIGINT | 真实付费接通视频次数：PAID、VIDEO_CALL、amount 大于 0、时长大于 0 |
| `paid_video_duration_sec` | BIGINT | 真实付费接通视频总时长，秒 |
| `paid_video_duration_min` | DOUBLE | 真实付费接通视频总时长，分钟：秒数除以 60（单位换算，非比率） |
| `paid_video_amount` | DECIMAL(19,4) | 真实付费接通视频金额，美元；排除 MOCK_VIDEO 与 0 元单 |
| `video_le1s_hangup_count` | BIGINT | 0-1 秒无效视频挂断订单数：PAID、VIDEO_CALL、时长 0~1 秒 |
| `video_le1s_hangup_male_init_count` | BIGINT | 男方发起的 0-1 秒无效视频挂断订单数：PAID、VIDEO_CALL、时长 0~1 秒、create_user_id = male_user_id |
| `consume_coin_total` | BIGINT | 男端消耗总金币：六类消费场景金币合计 |
| `pay_amount` | DECIMAL(19,4) | 数仓真实现金支付总额，美元：dwd_trade_payment_di 中 amount 大于 0 |
| `pay_uv` | BIGINT | 数仓真实现金付费男 UV：按 App 去重 user_id |
| `dh_male_msg_count` | BIGINT | 男方发给数字人 DH 的有效消息数：pair 累计存在 DH 消息的 pair 内男方当日净发条数 |
| `pwa_male_msg_count` | BIGINT | 男方发给真人女 PWA 的有效消息数：pair 累计不含 DH 的男方当日净发条数 |
| `breakthrough_pair_count` | BIGINT | 当日收到击穿触达的 pair 数：pair 内存在 strategy 为 pity_random 或 pity_random_v2 的消息 |
| `breakthrough_replied_pair_count` | BIGINT | 击穿后男方有效回复 pair 数：击穿 pair 中男方当日净发大于等于 1 |
| `pwa_new_deep_pair_count` | BIGINT | 当日新达成真人 PWA 深聊 pair 数：新达成累计 36+ 且 pair 累计不含 DH |
| `organic_pwa_new_deep_pair_count` | BIGINT | 自然主动建联真人 PWA 新深聊 pair 数：首条历史消息由 real_male 发起 |
| `human_replied_pair_count` | BIGINT | 真人 report-reply 回复 pair 数：男方当日净发大于等于 1 且女方存在 source_tag = report-reply 的真人回复 |
| `msg_penetration_rate` | DECIMAL(19,4) | 净发消息渗透率：msg_male_uv 除以 dau_all，分母为 0 时为 NULL |
| `avg_male_msg_per_sender` | DECIMAL(19,4) | 人均净发消息条数：male_msg_count 除以 msg_male_uv，分母为 0 时为 NULL |
| `two_way_conversion_rate` | DECIMAL(19,4) | 双向对话转化率：two_way_chat_male_uv 除以 msg_male_uv，分母为 0 时为 NULL |
| `daily_pair_reply_rate` | DECIMAL(19,4) | 单日 Pair 有效回复率：two_way_chat_pair_count 除以 active_chat_pair_count，分母为 0 时为 NULL |
| `daily_20msg_deep_rate` | DECIMAL(19,4) | 单日 20+ 双向深聊渗透率：daily_20msg_twoway_male_uv 除以 dau_all，分母为 0 时为 NULL |
| `chat_round_10_active_rate` | DECIMAL(19,4) | 历史累计 10+ 轮活跃渗透率：chat_round_10_active_male_uv 除以 dau_all，分母为 0 时为 NULL |
| `new_deep_36msg_rate` | DECIMAL(19,4) | 今日新达成累计 36+ 渗透率：new_deep_chat_male_uv 除以 dau_all，分母为 0 时为 NULL |
| `paywall_break_rate` | DECIMAL(19,4) | 33 条免费墙破墙率：msg_ge36_male_uv 除以 msg_ge30_male_uv，分母为 0 时为 NULL |
| `arpu_all` | DECIMAL(19,4) | 男端全盘 ARPU，美元：pay_amount 除以 dau_all，分母为 0 时为 NULL |
| `dh_msg_rate` | DECIMAL(19,4) | DH 对话消息占比：dh_male_msg_count 除以 male_msg_count，分母为 0 时为 NULL |
| `breakthrough_pair_rate` | DECIMAL(19,4) | 击穿驱动 Pair 占比：breakthrough_pair_count 除以 active_chat_pair_count，分母为 0 时为 NULL |
| `organic_pwa_deep_rate` | DECIMAL(19,4) | 真人 PWA 自然主动深聊占比：organic_pwa_new_deep_pair_count 除以 pwa_new_deep_pair_count，分母为 0 时为 NULL |
| `human_report_reply_rate` | DECIMAL(19,4) | 真人人工有效回复率：human_replied_pair_count 除以 active_chat_pair_count，分母为 0 时为 NULL |
| `video_le1s_hangup_rate` | DECIMAL(19,4) | 0-1 秒无效视频挂断率：video_le1s_hangup_count 除以 video_init_count，分母为 0 时为 NULL |
| `human_reply_sec_p50` | DOUBLE | 真人 report-reply 首响延迟 P50，秒：男方当日首条净发之后的女方首条 report-reply 减男方首条净发 |
| `male_msg_p50` | DOUBLE | 男方单日净发消息数 P50，条：仅统计当日净发大于 0 的男用户 |
| `exposed_real_female_uv` | BIGINT | 被划卡曝光到的真人女 UV：matchpage_card_show 或 matchtab_target_show_card 的目标用户中 cai_user_type = user 的去重数 |
| `pt` | STRING | 统计日期，yyyyMMdd（美东） |

### `ads_male_overview_di`

男端业务指标与留存看板日报

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `app_name` | STRING | 应用名：dim_pub_app_df 的 app_name（按 byteplus_id 关联），ALL 全部（跨 App 求和、不去重） |
| `user_type` | STRING | 用户类型：新用户、老用户、ALL 全部；留存列按用户类型分别计算 |
| `dau` | BIGINT | 活跃人数（DAU）：app_launch 当日去重 ssid 数，同一 App 内去重；新用户行即新用户 cohort 人数、老用户行即老用户 cohort 人数、ALL 行为全部活跃用户数（各自为留存率分母） |
| `revenue_amount` | DECIMAL(19,4) | 收入，美元：server_payment_success（isTest 非 true）的 amount_usd 合计，只统计当日活跃用户 |
| `arpu` | DECIMAL(19,4) | ARPU，美元/人：收入除以 dau，分母为 0 时为 NULL |
| `pay_uv` | BIGINT | 付费用户数：当日有 *_recharge_result 或 *_subscription_result（非 test）的去重 ssid 数 |
| `pay_rate` | DECIMAL(19,4) | 付费率：付费用户数除以 dau，分母为 0 时为 NULL |
| `usage_seconds` | BIGINT | 使用时长，秒：app_terminate 的 session_duration 合计（不剔 3 小时以上记录） |
| `usage_minutes_per_active_user` | DECIMAL(19,4) | 人均使用时长，分钟/人：使用时长除以 60 再除以 dau，分母为 0 时为 NULL |
| `usage_ge10m_uv` | BIGINT | 10 分钟以上用户数：当日累计 session_duration ≥ 600 秒的去重 ssid 数 |
| `usage_ge10m_rate` | DECIMAL(19,4) | 10 分钟以上用户占比：10 分钟以上用户数除以 dau，分母为 0 时为 NULL |
| `usage_ge30m_uv` | BIGINT | 30 分钟以上用户数：当日累计 session_duration ≥ 1800 秒的去重 ssid 数 |
| `usage_ge30m_rate` | DECIMAL(19,4) | 30 分钟以上用户占比：30 分钟以上用户数除以 dau，分母为 0 时为 NULL |
| `receive_message_uv` | BIGINT | 收消息用户数：iOS *_receive_message_from_user_inchat、Android g_receive_message_from_user，无上述事件的 App 用通用 *_receive_message_from_user 的当日去重 ssid 数 |
| `receive_message_rate` | DECIMAL(19,4) | 收消息渗透率：收消息用户数除以 dau，分母为 0 时为 NULL |
| `send_message_uv` | BIGINT | 发消息用户数：当日发送至少一条消息的去重 ssid 数，只统计客户端 *_send_message_to_user 事件 |
| `send_message_rate` | DECIMAL(19,4) | 发消息渗透率：发消息用户数除以 dau，分母为 0 时为 NULL |
| `video_uv` | BIGINT | 视频用户数：当日 *_call_connected 的去重 ssid 数 |
| `video_rate` | DECIMAL(19,4) | 视频渗透率：视频用户数除以 dau，分母为 0 时为 NULL |
| `receive_message_count` | BIGINT | 接收消息条数：iOS *_receive_message_from_user_inchat、Android g_receive_message_from_user，无上述事件的 App 用通用 *_receive_message_from_user 的事件条数 |
| `receive_message_per_active_user` | DECIMAL(19,4) | 人均收消息数，条/人：接收消息条数除以收消息用户数，分母为 0 时为 NULL |
| `send_message_count` | BIGINT | 发送消息条数：当日客户端 *_send_message_to_user 事件条数 |
| `send_message_per_active_user` | DECIMAL(19,4) | 人均发消息数，条/人：发送消息条数除以发消息用户数，分母为 0 时为 NULL |
| `video_seconds` | DECIMAL(19,4) | 视频时长，秒：*_call_end 的 call_duration 合计（不设 3600 上限） |
| `video_minutes_per_active_user` | DECIMAL(19,4) | 人均视频时长，分钟/人：视频时长除以 60 再除以视频用户数，分母为 0 时为 NULL |
| `break_uv` | BIGINT | 击穿用户数：当日 *_chat_list_new_added 且 source=pity_random_v2 的去重 ssid 数 |
| `break_rate` | DECIMAL(19,4) | 击穿渗透率：击穿用户数除以 dau，分母为 0 时为 NULL |
| `break_count` | BIGINT | 击穿次数：当日 *_chat_list_new_added 且 source=pity_random_v2 的事件条数 |
| `break_per_active_user` | DECIMAL(19,4) | 人均击穿次数，次/人：击穿次数除以击穿用户数，分母为 0 时为 NULL |
| `break_pair_count` | BIGINT | 击穿 pair 数：当日 (ssid, target_id) 去重数，target_id 取 target_id、other_user_id、receiver_user_id 中第一个非空值，三者为空的事件不计入 pair |
| `break_replied_pair_count` | BIGINT | 击穿回复 pair 数：击穿 pair 中同一 (ssid, target_id) 当日存在客户端 *_send_message_to_user 的 pair 数 |
| `break_reply_rate` | DECIMAL(19,4) | 击穿回复率：击穿回复 pair 数除以击穿 pair 数，分母为 0 时为 NULL |
| `send_message_ge10_uv` | BIGINT | 发消息 ≥10 条用户数：当日累计发送消息条数 ≥10 的去重 ssid 数 |
| `send_message_ge10_rate` | DECIMAL(19,4) | 发消息 ≥10 条用户占比：发消息 ≥10 条用户数除以 dau，分母为 0 时为 NULL |
| `send_message_ge30_uv` | BIGINT | 发消息 ≥30 条用户数：当日累计发送消息条数 ≥30 的去重 ssid 数 |
| `send_message_ge30_rate` | DECIMAL(19,4) | 发消息 ≥30 条用户占比：发消息 ≥30 条用户数除以 dau，分母为 0 时为 NULL |
| `voice_message_uv` | BIGINT | 语音消息用户数：当日收消息事件 message_type=voice 的去重 ssid 数 |
| `voice_message_rate` | DECIMAL(19,4) | 语音消息渗透率：语音消息用户数除以 dau，分母为 0 时为 NULL |
| `follow_send_uv` | BIGINT | 追发用户数：业务口径待确认，暂不产出，输出 NULL |
| `follow_send_rate` | DECIMAL(19,4) | 追发渗透率：业务口径待确认，暂不产出，输出 NULL |
| `day_dog_uv` | BIGINT | 天级舔狗用户数：业务口径待确认，暂不产出，输出 NULL |
| `day_dog_rate` | DECIMAL(19,4) | 天级舔狗渗透率：业务口径待确认，暂不产出，输出 NULL |
| `hour_dog_uv` | BIGINT | 小时舔狗用户数：业务口径待确认，暂不产出，输出 NULL |
| `hour_dog_rate` | DECIMAL(19,4) | 小时舔狗渗透率：业务口径待确认，暂不产出，输出 NULL |
| `retention_d1_uv` | BIGINT | D1 留存人数：新用户行 = 新用户 cohort、老用户行 = 老用户 cohort、ALL 行 = 全部活跃 cohort 中 cohort 日 + 1 当天有 app_launch 的去重 ssid 数；未观察为 NULL |
| `retention_d1_rate` | DECIMAL(19,4) | D1 留存率：D1 留存人数除以本行 dau（新用户/老用户/ALL 各自 cohort 人数），分母为 0 或未观察时为 NULL |
| `retention_d3_uv` | BIGINT | D3 留存人数：新用户行 = 新用户 cohort、老用户行 = 老用户 cohort、ALL 行 = 全部活跃 cohort 中 cohort 日 + 3 当天有 app_launch 的去重 ssid 数；未观察为 NULL |
| `retention_d3_rate` | DECIMAL(19,4) | D3 留存率：D3 留存人数除以本行 dau（新用户/老用户/ALL 各自 cohort 人数），分母为 0 或未观察时为 NULL |
| `retention_d7_uv` | BIGINT | D7 留存人数：新用户行 = 新用户 cohort、老用户行 = 老用户 cohort、ALL 行 = 全部活跃 cohort 中 cohort 日 + 7 当天有 app_launch 的去重 ssid 数；未观察为 NULL |
| `retention_d7_rate` | DECIMAL(19,4) | D7 留存率：D7 留存人数除以本行 dau（新用户/老用户/ALL 各自 cohort 人数），分母为 0 或未观察时为 NULL |
| `pt` | STRING | 业务日期，yyyyMMdd |

### `ads_pwa_activity_di`

PWA 女端活跃与规模日报

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `face_score_type` | STRING | 颜值类型：小美、非小美、ALL 全部 |
| `register_type` | STRING | 注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部 |
| `active_users` | BIGINT | 活跃人数（在线用户数）：用户行为日表当日按 user_id 去重的用户数，含在线时长为 0 的用户 |
| `ig_auth_users` | BIGINT | IG 活跃人数：当日有 IG 平台在线会话（connect_time 当天）且当日活跃的女端用户数，不限绑定日期；仅含已闭合会话 |
| `golive_users` | BIGINT | Live 人数：Live 秒数大于 0 的用户数 |
| `call_users_any` | BIGINT | 通话人数：通话时长大于 0 且小于 10000 秒的去重女端人数 |
| `chengcai_new_users` | BIGINT | 已成材人数：日末累计提现 amount >= 50 美元且日初累计未达标的用户数（全部提现状态），不等于成材存量 |
| `online_hours` | DECIMAL(19,4) | 在线时长，小时：在线秒数合计除以 3600 |
| `live_hours` | DECIMAL(19,4) | Live 时长，小时：Live 秒数合计除以 3600 |
| `live_rate` | DECIMAL(19,6) | Live 率：Live 人数除以活跃人数，分母为 0 时为 NULL |
| `online_minutes_per_active_user` | DECIMAL(19,4) | 人均在线时长，分钟：在线秒数合计除以 60 除以活跃人数，分母为 0 时为 NULL |
| `live_minutes_per_active_user` | DECIMAL(19,4) | 人均 live 时长，分钟：Live 秒数合计除以 60 除以活跃人数，分母为 0 时为 NULL |
| `live_call_hours_ratio` | DECIMAL(19,6) | Live 时长占用率（通话时长/live 时长，比例）：有效通话秒数合计除以 Live 秒数合计，分母为 0 时为 NULL |
| `live_duration_p10_minutes` | DECIMAL(19,4) | live 时长分位数·P10，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p20_minutes` | DECIMAL(19,4) | live 时长分位数·P20，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p30_minutes` | DECIMAL(19,4) | live 时长分位数·P30，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p40_minutes` | DECIMAL(19,4) | live 时长分位数·P40，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p50_minutes` | DECIMAL(19,4) | live 时长分位数·P50，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p60_minutes` | DECIMAL(19,4) | live 时长分位数·P60，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p70_minutes` | DECIMAL(19,4) | live 时长分位数·P70，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p80_minutes` | DECIMAL(19,4) | live 时长分位数·P80，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p90_minutes` | DECIMAL(19,4) | live 时长分位数·P90，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p95_minutes` | DECIMAL(19,4) | live 时长分位数·P95，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_duration_p100_minutes` | DECIMAL(19,4) | live 时长分位数·P100，分钟/用户：组内用户级 Live 分钟数样本（过滤 Live 秒数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `live_users_b0` | BIGINT | live时长分布·0：当日用户日 Live 分钟数等于 0 的活跃人数，含未开播 0 档 |
| `live_users_b0_5` | BIGINT | live时长分布·(0-5]：当日用户日 Live 分钟数落入 (0, 5] 的活跃人数 |
| `live_users_b5_10` | BIGINT | live时长分布·(5,10]：当日用户日 Live 分钟数落入 (5, 10] 的活跃人数 |
| `live_users_b10_30` | BIGINT | live时长分布·(10,30]：当日用户日 Live 分钟数落入 (10, 30] 的活跃人数 |
| `live_users_b30_60` | BIGINT | live时长分布·(30,60]：当日用户日 Live 分钟数落入 (30, 60] 的活跃人数 |
| `live_users_b60_120` | BIGINT | live时长分布·(60,120]：当日用户日 Live 分钟数落入 (60, 120] 的活跃人数 |
| `live_users_b120p` | BIGINT | live时长分布·(120+]：当日用户日 Live 分钟数落入 (120, +∞) 的活跃人数 |
| `pt` | STRING | 业务日期，yyyyMMdd |

### `ads_pwa_call_order_di`

PWA 女端通话与接单日报

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `face_score_type` | STRING | 颜值类型：小美、非小美、ALL 全部 |
| `register_type` | STRING | 注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部 |
| `video_order_count` | BIGINT | 通话订单数：PAID、VIDEO_CALL、call_duration > 0 的订单数，不排除 ≥10000 秒的订单 |
| `paid_call_count` | BIGINT | 付费通话订单数：通话订单中 amount > 0 的单数 |
| `valid_call_users` | BIGINT | 5s+有效通话用户数：时长 ≥5 且 <10000 秒的去重女端人数（含边界 5） |
| `call_users_ge60s` | BIGINT | 60s+视频通话用户数：时长 ≥60 且 <10000 秒的去重女端人数（含边界 60） |
| `long_call_users` | BIGINT | 120s+长视频通话用户：时长 ≥120 且 <10000 秒的去重女端人数（含边界 120） |
| `valid_call_count` | BIGINT | 通话超 5s 订单数量：时长 ≥5 且 <10000 秒的订单数（含边界 5） |
| `call_count_ge60s` | BIGINT | 通话超 60s 订单数量：时长 ≥60 且 <10000 秒的订单数（含边界 60） |
| `long_call_count` | BIGINT | 通话超 120s 订单数量：时长 ≥120 且 <10000 秒的订单数（含边界 120） |
| `call_rate` | DECIMAL(19,6) | 通话率（分母=Live开播人数）：valid_call_users 除以 golive_users，分母为 0 时为 NULL |
| `call_rate_of_active` | DECIMAL(19,6) | 通话率（分母=活跃人数）：valid_call_users 除以 active_users，分母为 0 时为 NULL |
| `call_minutes_per_active_user` | DECIMAL(19,4) | 人均通话时长-活跃（分钟）：有效通话时长（duration < 10000 秒合计除以 60）除以活跃人数，分母为 0 时为 NULL |
| `call_minutes_per_call_user` | DECIMAL(19,4) | 人均通话时长-通话用户（分钟）：有效通话时长除以 valid_call_users，分母为 0 时为 NULL |
| `orders_per_active_user` | DECIMAL(19,6) | 人均通话订单数（单）：video_order_count 除以活跃人数，分母为 0 时为 NULL |
| `valid_orders_per_active_user` | DECIMAL(19,6) | 人均5s+有效通话订单数（单）：valid_call_count 除以活跃人数，分母为 0 时为 NULL |
| `ge60s_orders_per_active_user` | DECIMAL(19,6) | 人均60s+通话订单数（单）：call_count_ge60s 除以活跃人数，分母为 0 时为 NULL |
| `long_orders_per_active_user` | DECIMAL(19,6) | 人均120s+长通话订单数（单）：long_call_count 除以活跃人数，分母为 0 时为 NULL |
| `call_duration_p10_minutes` | DECIMAL(19,4) | 通话时长分位数·P10，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p20_minutes` | DECIMAL(19,4) | 通话时长分位数·P20，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p30_minutes` | DECIMAL(19,4) | 通话时长分位数·P30，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p40_minutes` | DECIMAL(19,4) | 通话时长分位数·P40，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p50_minutes` | DECIMAL(19,4) | 通话时长分位数·P50，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p60_minutes` | DECIMAL(19,4) | 通话时长分位数·P60，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p70_minutes` | DECIMAL(19,4) | 通话时长分位数·P70，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p80_minutes` | DECIMAL(19,4) | 通话时长分位数·P80，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p90_minutes` | DECIMAL(19,4) | 通话时长分位数·P90，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p95_minutes` | DECIMAL(19,4) | 通话时长分位数·P95，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_duration_p100_minutes` | DECIMAL(19,4) | 通话时长分位数·P100，分钟/单：组内订单级 duration / 60.0 样本（过滤 duration < 10000），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p10` | DECIMAL(19,4) | 通话订单数分位数·P10，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p20` | DECIMAL(19,4) | 通话订单数分位数·P20，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p30` | DECIMAL(19,4) | 通话订单数分位数·P30，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p40` | DECIMAL(19,4) | 通话订单数分位数·P40，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p50` | DECIMAL(19,4) | 通话订单数分位数·P50，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p60` | DECIMAL(19,4) | 通话订单数分位数·P60，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p70` | DECIMAL(19,4) | 通话订单数分位数·P70，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p80` | DECIMAL(19,4) | 通话订单数分位数·P80，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p90` | DECIMAL(19,4) | 通话订单数分位数·P90，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p95` | DECIMAL(19,4) | 通话订单数分位数·P95，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_orders_p100` | DECIMAL(19,4) | 通话订单数分位数·P100，单/女用户：组内用户级订单数样本（时长 < 10000 的订单数，过滤订单数 > 0），连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `pt` | STRING | 业务日期，yyyyMMdd |

### `ads_pwa_coin_consume_di`

PWA-DH 金币消耗拆分日报

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `face_score_type` | STRING | 颜值类型：小美、非小美、ALL 全部 |
| `register_type` | STRING | 注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部 |
| `pwa_text_coin` | BIGINT | PWA 文字消息金币：男性付款方流向 PWA 收款用户（cai_user_type=user）的 USER_MESSAGE_TEXT 消耗金币合计 |
| `pwa_video_coin` | BIGINT | PWA 视频通话金币：男性付款方流向 PWA 收款用户（cai_user_type=user）的 USER_MESSAGE_VIDEO 消耗金币合计 |
| `pwa_gift_coin` | BIGINT | PWA 送礼金币：男性付款方流向 PWA 收款用户（cai_user_type=user）的 SEND_GIFT 消耗金币合计 |
| `pwa_coin` | BIGINT | PWA 小计：同组文字消息、视频通话、送礼金币合计 |
| `dh_text_coin` | BIGINT | DH 文字消息金币：男性付款方流向 DH 收款人（cai_user_type=digital_human）的 USER_MESSAGE_TEXT 消耗金币合计 |
| `dh_video_coin` | BIGINT | DH 视频通话金币：男性付款方流向 DH 收款人（cai_user_type=digital_human）的 USER_MESSAGE_VIDEO 消耗金币合计 |
| `dh_gift_coin` | BIGINT | DH 送礼金币：男性付款方流向 DH 收款人（cai_user_type=digital_human）的 SEND_GIFT 消耗金币合计 |
| `dh_coin` | BIGINT | DH 小计：同组文字消息、视频通话、送礼金币合计 |
| `total_coin` | BIGINT | 消耗合计：同组 PWA 小计与 DH 小计之和 |
| `dh_coin_rate` | DECIMAL(19,4) | DH 占比：同组 DH 小计除以消耗合计，分母为 0 时为 NULL，保留 4 位比例 |
| `pwa_receiver_uv` | BIGINT | PWA 收款人数：同组 cai_user_type=user 的收款人去重数 |
| `top5_receiver_uv` | BIGINT | TOP5% 人数：同组 PWA 收款用户按收到金币降序取前 ceil(人数×5%) 的人数，各层级独立排名，不能相加还原总体 TOP |
| `top5_coin` | BIGINT | TOP5% 金币：该排名集合的收到金币合计，各层级独立排名，不能相加还原总体 TOP |
| `top5_coin_rate` | DECIMAL(19,4) | TOP5% 占比：该排名集合金币除以同组全部 PWA 金币，分母为 0 时为 NULL，保留 4 位比例 |
| `top10_receiver_uv` | BIGINT | TOP10% 人数：同组 PWA 收款用户按收到金币降序取前 ceil(人数×10%) 的人数，各层级独立排名，不能相加还原总体 TOP |
| `top10_coin` | BIGINT | TOP10% 金币：该排名集合的收到金币合计，各层级独立排名，不能相加还原总体 TOP |
| `top10_coin_rate` | DECIMAL(19,4) | TOP10% 占比：该排名集合金币除以同组全部 PWA 金币，分母为 0 时为 NULL，保留 4 位比例 |
| `top20_receiver_uv` | BIGINT | TOP20% 人数：同组 PWA 收款用户按收到金币降序取前 ceil(人数×20%) 的人数，各层级独立排名，不能相加还原总体 TOP |
| `top20_coin` | BIGINT | TOP20% 金币：该排名集合的收到金币合计，各层级独立排名，不能相加还原总体 TOP |
| `top20_coin_rate` | DECIMAL(19,4) | TOP20% 占比：该排名集合金币除以同组全部 PWA 金币，分母为 0 时为 NULL，保留 4 位比例 |
| `pt` | STRING | 业务日期，yyyyMMdd |

### `ads_pwa_distribution_interaction_di`

PWA 女端分发与互动日报

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `face_score_type` | STRING | 颜值类型：小美、非小美、ALL 全部 |
| `register_type` | STRING | 注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部 |
| `distributed_users` | BIGINT | 被分发人数（划卡/视频/消息）：划卡目标、发消息女端、在线上线用户三集合并集按 user_id 去重，三个渠道人数不能相加；「视频」渠道为在线日表接单用户（receive_video_count > 0），与视频分发人数（PAID 视频通话）口径不同 |
| `swipe_distributed_users` | BIGINT | 划卡分发人数：当日有划卡记录（target_type = female_user）的去重目标用户数 |
| `message_distributed_users` | BIGINT | 消息分发人数：当日 PWA4 正向流水去重收款女端数（与消息分发流水 FINISH 消息逐条对应） |
| `video_distributed_users` | BIGINT | 视频分发人数（有接单人数）：PAID 视频通话（时长大于 0）去重女端数，与在线日表接单标记口径不同 |
| `message_received_users` | BIGINT | 收消息人数（女用户）：当日收到 ≥1 条男方消息的 PWA 女端去重人数，判定为 msg 非空且 trim 后非空（源侧 msg_index ≥ 1 的 msg 即男端原文，两条件实测人数一致），不限定 source |
| `swipe_male_users_per_user` | DECIMAL(19,4) | 人均被划卡男用户数（人）：目标用户级去重男用户数的组内均值 |
| `swipe_exposure_count` | BIGINT | 划卡曝光次数（PV）：划卡记录条数 |
| `swipe_right_swipe_count` | BIGINT | 右滑次数（PV）：is_like = true 的记录条数 |
| `swipe_male_users_p10` | DECIMAL(19,4) | 被划卡分发男用户分位数·P10，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p20` | DECIMAL(19,4) | 被划卡分发男用户分位数·P20，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p30` | DECIMAL(19,4) | 被划卡分发男用户分位数·P30，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p40` | DECIMAL(19,4) | 被划卡分发男用户分位数·P40，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p50` | DECIMAL(19,4) | 被划卡分发男用户分位数·P50，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p60` | DECIMAL(19,4) | 被划卡分发男用户分位数·P60，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p70` | DECIMAL(19,4) | 被划卡分发男用户分位数·P70，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p80` | DECIMAL(19,4) | 被划卡分发男用户分位数·P80，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p90` | DECIMAL(19,4) | 被划卡分发男用户分位数·P90，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p95` | DECIMAL(19,4) | 被划卡分发男用户分位数·P95，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `swipe_male_users_p100` | DECIMAL(19,4) | 被划卡分发男用户分位数·P100，去重男用户/目标用户：目标级样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p10` | DECIMAL(19,4) | 通话男用户分位数·P10，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p20` | DECIMAL(19,4) | 通话男用户分位数·P20，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p30` | DECIMAL(19,4) | 通话男用户分位数·P30，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p40` | DECIMAL(19,4) | 通话男用户分位数·P40，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p50` | DECIMAL(19,4) | 通话男用户分位数·P50，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p60` | DECIMAL(19,4) | 通话男用户分位数·P60，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p70` | DECIMAL(19,4) | 通话男用户分位数·P70，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p80` | DECIMAL(19,4) | 通话男用户分位数·P80，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p90` | DECIMAL(19,4) | 通话男用户分位数·P90，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p95` | DECIMAL(19,4) | 通话男用户分位数·P95，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `call_male_users_p100` | DECIMAL(19,4) | 通话男用户分位数·P100，去重男用户/女用户：女端级时长 < 10000 秒订单去重男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p10` | DECIMAL(19,6) | 右滑率分位数·P10，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p20` | DECIMAL(19,6) | 右滑率分位数·P20，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p30` | DECIMAL(19,6) | 右滑率分位数·P30，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p40` | DECIMAL(19,6) | 右滑率分位数·P40，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p50` | DECIMAL(19,6) | 右滑率分位数·P50，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p60` | DECIMAL(19,6) | 右滑率分位数·P60，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p70` | DECIMAL(19,6) | 右滑率分位数·P70，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p80` | DECIMAL(19,6) | 右滑率分位数·P80，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p90` | DECIMAL(19,6) | 右滑率分位数·P90，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p95` | DECIMAL(19,6) | 右滑率分位数·P95，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `right_swipe_rate_p100` | DECIMAL(19,6) | 右滑率分位数·P100，比例：目标级 likes / exposures 样本连续线性插值并 round 6，无样本为 NULL，不能相加或平均 |
| `message_male_users_p10` | DECIMAL(19,4) | 消息分发男用户分位数·P10，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p20` | DECIMAL(19,4) | 消息分发男用户分位数·P20，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p30` | DECIMAL(19,4) | 消息分发男用户分位数·P30，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p40` | DECIMAL(19,4) | 消息分发男用户分位数·P40，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p50` | DECIMAL(19,4) | 消息分发男用户分位数·P50，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p60` | DECIMAL(19,4) | 消息分发男用户分位数·P60，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p70` | DECIMAL(19,4) | 消息分发男用户分位数·P70，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p80` | DECIMAL(19,4) | 消息分发男用户分位数·P80，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p90` | DECIMAL(19,4) | 消息分发男用户分位数·P90，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p95` | DECIMAL(19,4) | 消息分发男用户分位数·P95，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `message_male_users_p100` | DECIMAL(19,4) | 消息分发男用户分位数·P100，去重男用户/发消息女用户：女端级去重 PWA4 付款男用户样本连续线性插值并 round 4，无样本为 NULL，不能相加或平均 |
| `pt` | STRING | 业务日期，yyyyMMdd |

### `ads_pwa_income_withdraw_di`

PWA 女端收入与提现日报

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `face_score_type` | STRING | 颜值类型：小美、非小美、ALL 全部 |
| `register_type` | STRING | 注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部 |
| `real_income` | DECIMAL(19,4) | 收入金额，美元：女用户按 change_type 先把正向流水汇总到美分，再对组内用户级 total 收入（大于 0）求和 |
| `income_users` | BIGINT | 有收入人数：当日同组 total 收入大于 0 的女用户数 |
| `income_rate` | DECIMAL(19,6) | 有收入率：有收入人数除以活跃人数，分母为 0 时为 NULL |
| `income_per_active_user` | DECIMAL(19,4) | 人均收入-活跃，美元：收入金额除以活跃人数，分母为 0 时为 NULL |
| `income_per_income_user` | DECIMAL(19,4) | 人均收入-有收入，美元：收入金额除以有收入人数，分母为 0 时为 NULL |
| `message_income_per_active_user` | DECIMAL(19,4) | 人均消息收入，美元：消息收入除以活跃人数，分母为 0 时为 NULL |
| `video_income_per_active_user` | DECIMAL(19,4) | 人均视频收入，美元：视频收入除以活跃人数，分母为 0 时为 NULL |
| `withdraw_apply_users` | BIGINT | 提现申请用户数：当日创建提现任务的去重用户数（全部状态，含 0 金额） |
| `withdraw_apply_count` | BIGINT | 提现单数：按 create_at 归日的提现任务单数（全部状态，含 0 金额） |
| `withdraw_passed_users` | BIGINT | 提现通过用户数：status 为 FINISHED 或 APPROVED、按 update_time（最后状态变化时间）归日的去重用户数（APPROVED 不等同实际到账） |
| `withdraw_apply_amount` | DECIMAL(19,4) | 提现金额，美元：当日创建提现任务的 amount 合计（全部状态，含 UNKNOWN） |
| `withdraw_apply_amount_per_apply_user` | DECIMAL(19,4) | 人均提现金额，美元：提现金额除以提现申请用户数，分母为 0 时为 NULL |
| `withdraw_order_amount_avg` | DECIMAL(19,4) | 提现单单均金额，美元：仅正金额提现单的金额平均值，按单而非用户 |
| `income_p10_usd` | DECIMAL(19,4) | 总收入分位数·P10，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p20_usd` | DECIMAL(19,4) | 总收入分位数·P20，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p30_usd` | DECIMAL(19,4) | 总收入分位数·P30，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p40_usd` | DECIMAL(19,4) | 总收入分位数·P40，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p50_usd` | DECIMAL(19,4) | 总收入分位数·P50，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p60_usd` | DECIMAL(19,4) | 总收入分位数·P60，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p70_usd` | DECIMAL(19,4) | 总收入分位数·P70，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p80_usd` | DECIMAL(19,4) | 总收入分位数·P80，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p90_usd` | DECIMAL(19,4) | 总收入分位数·P90，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p95_usd` | DECIMAL(19,4) | 总收入分位数·P95，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `income_p100_usd` | DECIMAL(19,4) | 总收入分位数·P100，美元/有收入用户：组内 total 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p10_usd` | DECIMAL(19,4) | 消息收入分位数·P10，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p20_usd` | DECIMAL(19,4) | 消息收入分位数·P20，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p30_usd` | DECIMAL(19,4) | 消息收入分位数·P30，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p40_usd` | DECIMAL(19,4) | 消息收入分位数·P40，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p50_usd` | DECIMAL(19,4) | 消息收入分位数·P50，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p60_usd` | DECIMAL(19,4) | 消息收入分位数·P60，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p70_usd` | DECIMAL(19,4) | 消息收入分位数·P70，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p80_usd` | DECIMAL(19,4) | 消息收入分位数·P80，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p90_usd` | DECIMAL(19,4) | 消息收入分位数·P90，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p95_usd` | DECIMAL(19,4) | 消息收入分位数·P95，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `message_income_p100_usd` | DECIMAL(19,4) | 消息收入分位数·P100，美元/有消息收入用户：组内 message 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p10_usd` | DECIMAL(19,4) | 视频收入分位数·P10，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p20_usd` | DECIMAL(19,4) | 视频收入分位数·P20，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p30_usd` | DECIMAL(19,4) | 视频收入分位数·P30，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p40_usd` | DECIMAL(19,4) | 视频收入分位数·P40，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p50_usd` | DECIMAL(19,4) | 视频收入分位数·P50，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p60_usd` | DECIMAL(19,4) | 视频收入分位数·P60，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p70_usd` | DECIMAL(19,4) | 视频收入分位数·P70，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p80_usd` | DECIMAL(19,4) | 视频收入分位数·P80，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p90_usd` | DECIMAL(19,4) | 视频收入分位数·P90，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p95_usd` | DECIMAL(19,4) | 视频收入分位数·P95，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `video_income_p100_usd` | DECIMAL(19,4) | 视频收入分位数·P100，美元/有视频收入用户：组内 video 大于 0 样本连续线性插值，无样本为 NULL，不能相加或平均 |
| `withdraw_orders_0_5` | BIGINT | 提现单金额分布（单）·0.5：全部状态、正金额单中单笔金额精确等于 0.5 美元的单数 |
| `withdraw_orders_2_6` | BIGINT | 提现单金额分布（单）·2.6：全部状态、正金额单中单笔金额精确等于 2.6 美元的单数 |
| `withdraw_orders_4_1` | BIGINT | 提现单金额分布（单）·4.1：全部状态、正金额单中单笔金额精确等于 4.1 美元的单数 |
| `withdraw_orders_5` | BIGINT | 提现单金额分布（单）·5：全部状态、正金额单中单笔金额精确等于 5 美元的单数 |
| `withdraw_orders_10` | BIGINT | 提现单金额分布（单）·10：全部状态、正金额单中单笔金额精确等于 10 美元的单数 |
| `withdraw_orders_12` | BIGINT | 提现单金额分布（单）·12：全部状态、正金额单中单笔金额精确等于 12 美元的单数 |
| `withdraw_orders_15` | BIGINT | 提现单金额分布（单）·15：全部状态、正金额单中单笔金额精确等于 15 美元的单数 |
| `withdraw_orders_20` | BIGINT | 提现单金额分布（单）·20：全部状态、正金额单中单笔金额精确等于 20 美元的单数 |
| `withdraw_orders_25` | BIGINT | 提现单金额分布（单）·25：全部状态、正金额单中单笔金额精确等于 25 美元的单数 |
| `withdraw_orders_50` | BIGINT | 提现单金额分布（单）·50：全部状态、正金额单中单笔金额精确等于 50 美元的单数 |
| `withdraw_orders_100` | BIGINT | 提现单金额分布（单）·100：全部状态、正金额单中单笔金额精确等于 100 美元的单数 |
| `withdraw_orders_other` | BIGINT | 提现单金额分布（单）·其他非标：正金额单中不等于 11 个标准金额的其他非标单数 |
| `withdraw_orders_le_0_5` | BIGINT | 提现单金额区间分布（单）·≤0.5：单笔金额落入 (0, 0.5] 美元的正金额提现单数 |
| `withdraw_orders_0_5_2_6` | BIGINT | 提现单金额区间分布（单）·(0.5,2.6]：单笔金额落入 (0.5, 2.6] 美元的正金额提现单数 |
| `withdraw_orders_2_6_5` | BIGINT | 提现单金额区间分布（单）·(2.6,5]：单笔金额落入 (2.6, 5] 美元的正金额提现单数 |
| `withdraw_orders_5_15` | BIGINT | 提现单金额区间分布（单）·(5,15]：单笔金额落入 (5, 15] 美元的正金额提现单数 |
| `withdraw_orders_15_25` | BIGINT | 提现单金额区间分布（单）·(15,25]：单笔金额落入 (15, 25] 美元的正金额提现单数 |
| `withdraw_orders_25_50` | BIGINT | 提现单金额区间分布（单）·(25,50]：单笔金额落入 (25, 50] 美元的正金额提现单数 |
| `withdraw_orders_gt_50` | BIGINT | 提现单金额区间分布（单）·(50+]：单笔金额落入 (50, +∞) 美元的正金额提现单数 |
| `withdraw_amount_le_0_5_usd` | DECIMAL(19,4) | 提现单金额区间分布（USD）·≤0.5：单笔金额落入 (0, 0.5] 美元的提现单金额合计 |
| `withdraw_amount_0_5_2_6_usd` | DECIMAL(19,4) | 提现单金额区间分布（USD）·(0.5,2.6]：单笔金额落入 (0.5, 2.6] 美元的提现单金额合计 |
| `withdraw_amount_2_6_5_usd` | DECIMAL(19,4) | 提现单金额区间分布（USD）·(2.6,5]：单笔金额落入 (2.6, 5] 美元的提现单金额合计 |
| `withdraw_amount_5_15_usd` | DECIMAL(19,4) | 提现单金额区间分布（USD）·(5,15]：单笔金额落入 (5, 15] 美元的提现单金额合计 |
| `withdraw_amount_15_25_usd` | DECIMAL(19,4) | 提现单金额区间分布（USD）·(15,25]：单笔金额落入 (15, 25] 美元的提现单金额合计 |
| `withdraw_amount_25_50_usd` | DECIMAL(19,4) | 提现单金额区间分布（USD）·(25,50]：单笔金额落入 (25, 50] 美元的提现单金额合计 |
| `withdraw_amount_gt_50_usd` | DECIMAL(19,4) | 提现单金额区间分布（USD）·(50+]：单笔金额落入 (50, +∞) 美元的提现单金额合计 |
| `withdraw_mid_orders_approved` | BIGINT | 提现单中间态分布（单）·APPROVED：按 create_at 归日、取数时状态为 APPROVED 的单数（非历史当天末状态） |
| `withdraw_mid_orders_sending` | BIGINT | 提现单中间态分布（单）·SENDING：按 create_at 归日、取数时状态为 SENDING 的单数（非历史当天末状态） |
| `withdraw_mid_orders_pending` | BIGINT | 提现单中间态分布（单）·PENDING：按 create_at 归日、取数时状态为 PENDING 的单数（非历史当天末状态） |
| `withdraw_mid_amount_approved_usd` | DECIMAL(19,4) | 提现单中间态分布（USD）·APPROVED：状态为 APPROVED 的提现任务金额合计，UNKNOWN 不单列但仍计入提现金额（withdraw_apply_amount） |
| `withdraw_mid_amount_sending_usd` | DECIMAL(19,4) | 提现单中间态分布（USD）·SENDING：状态为 SENDING 的提现任务金额合计，UNKNOWN 不单列但仍计入提现金额（withdraw_apply_amount） |
| `withdraw_mid_amount_pending_usd` | DECIMAL(19,4) | 提现单中间态分布（USD）·PENDING：状态为 PENDING 的提现任务金额合计，UNKNOWN 不单列但仍计入提现金额（withdraw_apply_amount） |
| `pt` | STRING | 业务日期，yyyyMMdd |

### `ads_pwa_msg_income_di`

PWA女端消息金日粒度数据

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `video_usd` | DECIMAL(20,2) | 视频收入（USD） |
| `green_usd` | DECIMAL(20,4) | 绿灯收入（USD，已扣探针） |
| `yellow_usd` | DECIMAL(20,4) | 黄灯收入（USD，已扣探针） |
| `red_usd` | DECIMAL(20,4) | 红灯收入（USD，已扣探针） |
| `voice_usd` | DECIMAL(20,4) | 语音探针收入（USD） |
| `selfie_usd` | DECIMAL(20,4) | 图片探针收入（USD） |
| `text_usd` | DECIMAL(20,2) | 文字收入合计 = 三色(扣探针) + 两类探针 |
| `total_usd` | DECIMAL(20,2) | 总收入 = 视频 + 文字合计 |
| `green_n` | BIGINT | 绿灯条数（已扣探针） |
| `yellow_n` | BIGINT | 黄灯条数（已扣探针） |
| `red_n` | BIGINT | 红灯条数（已扣探针） |
| `voice_n` | BIGINT | 语音探针条数 |
| `selfie_n` | BIGINT | 图片探针条数 |
| `text_n` | BIGINT | 文字条数合计 |
| `pt` | STRING | 美东自然日 yyyyMMdd |

### `ads_pwa_new_user_income_di`

PWA 女端新增用户收入留存日报

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `face_score_type` | STRING | 颜值类型：小美、非小美、ALL 全部 |
| `register_type` | STRING | 注册时长类型：当日新增（即新增用户）、新增1-7天、新增7天以上、ALL 全部 |
| `income_users` | BIGINT | 有收入用户数：本单元 cohort 日有消息金或视频正向收入（并集去重）的用户数，留存比率的分母 |
| `message_income_users` | BIGINT | 消息金收入用户数：本单元 cohort 日有消息金正向流水的用户数，与视频人数可重叠 |
| `video_income_users` | BIGINT | 视频收入用户数：本单元 cohort 日有视频正向流水的用户数，与消息人数可重叠 |
| `new_income_users` | BIGINT | 新增且有收入：本单元新增用户中有消息金或视频正向收入的用户数（register_type = 当日新增 单元即文档口径） |
| `new_users` | BIGINT | 新增用户数：cohort 日当天快照中注册日等于 cohort 日的 PWA 女端用户数（register_type = 当日新增 单元即文档口径） |
| `new_income_rate` | DECIMAL(19,6) | 新增有收入渗透率：新增且有收入除以新增用户数，分母为 0 时为 NULL |
| `only_message_users` | BIGINT | 仅消息金：本单元有收入用户中仅消息金有收入的人数（与仅视频互斥，两类都有的不计入） |
| `only_video_users` | BIGINT | 仅视频：本单元有收入用户中仅视频有收入的人数（与仅消息金互斥，两类都有的不计入） |
| `income_d1_users` | BIGINT | D1有收入人数：本单元有收入用户中 cohort 日 + 1 再次有收入的用户数，未观察为 NULL |
| `income_d2_users` | BIGINT | D2有收入人数：本单元有收入用户中 cohort 日 + 2 再次有收入的用户数，未观察为 NULL |
| `income_d3_users` | BIGINT | D3有收入人数：本单元有收入用户中 cohort 日 + 3 再次有收入的用户数，未观察为 NULL |
| `income_d4_users` | BIGINT | D4有收入人数：本单元有收入用户中 cohort 日 + 4 再次有收入的用户数，未观察为 NULL |
| `income_d5_users` | BIGINT | D5有收入人数：本单元有收入用户中 cohort 日 + 5 再次有收入的用户数，未观察为 NULL |
| `income_d6_users` | BIGINT | D6有收入人数：本单元有收入用户中 cohort 日 + 6 再次有收入的用户数，未观察为 NULL |
| `income_d7_users` | BIGINT | D7有收入人数：本单元有收入用户中 cohort 日 + 7 再次有收入的用户数，未观察为 NULL |
| `income_d14_users` | BIGINT | D14有收入人数：本单元有收入用户中 cohort 日 + 14 再次有收入的用户数，未观察为 NULL |
| `income_d1_rate` | DECIMAL(19,6) | D1 有收入率：D1有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL |
| `income_d2_rate` | DECIMAL(19,6) | D2 有收入率：D2有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL |
| `income_d3_rate` | DECIMAL(19,6) | D3 有收入率：D3有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL |
| `income_d4_rate` | DECIMAL(19,6) | D4 有收入率：D4有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL |
| `income_d5_rate` | DECIMAL(19,6) | D5 有收入率：D5有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL |
| `income_d6_rate` | DECIMAL(19,6) | D6 有收入率：D6有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL |
| `income_d7_rate` | DECIMAL(19,6) | D7 有收入率：D7有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL |
| `income_d14_rate` | DECIMAL(19,6) | D14 有收入率：D14有收入人数除以有收入用户数，分母为 0 或未观察时为 NULL |
| `first_withdraw_users` | BIGINT | 新增注册人数（完成首次提现）：cohort 日当天注册且当天完成对应档位首次提现的用户数，首次提现金额 app 3/32/33 为 0.5 美元、app 113 为 1.4 美元，不筛提现状态 |
| `pt` | STRING | cohort 业务日期（D0），yyyyMMdd |

### `ads_pwa_overview_di`

PWA 女端经营大盘日报

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `face_score_type` | STRING | 颜值类型：小美、非小美、ALL 全部 |
| `register_type` | STRING | 注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部 |
| `active_users` | BIGINT | 活跃人数：用户行为日表当日按 user_id 去重的用户数，含在线时长为 0 的用户 |
| `golive_users` | BIGINT | Live 总人数：Live 秒数大于 0 的用户数 |
| `message_income_users` | BIGINT | 有消息收入人数：消息收入大于 0 的用户数 |
| `video_income_users` | BIGINT | 有视频收入人数：视频收入大于 0 的用户数 |
| `real_income` | DECIMAL(19,4) | 总收入，美元：视频收入、消息收入与其他创收收入之和 |
| `video_income` | DECIMAL(19,4) | 视频收入，美元 |
| `message_income` | DECIMAL(19,4) | 消息收入，美元 |
| `valid_call_hours` | DECIMAL(19,4) | 通话总时长，小时：有效通话秒数合计除以 3600 |
| `live_hours` | DECIMAL(19,4) | Live 总时长，小时：Live 秒数合计除以 3600 |
| `live_call_hours_ratio` | DECIMAL(19,4) | Live 时长占用率：通话总时长除以 Live 总时长，分母为 0 时为 NULL |
| `video_order_count` | BIGINT | 总通话数：PAID、视频通话、时长大于 0 的订单数 |
| `call_valid_rate` | DECIMAL(19,4) | 有效通话占比：有效通话数除以总通话数，分母为 0 时为 NULL |
| `paid_call_share_of_orders` | DECIMAL(19,4) | 付费通话数占比：付费通话数除以总通话数，分母为 0 时为 NULL |
| `active_users_ge15min` | BIGINT | 在线时长≥15min活跃人数（DAU）：当日在线秒数合计 ≥ 900 秒的活跃用户数（含边界 15 分钟） |
| `pt` | STRING | 业务日期，yyyyMMdd |

### `ads_pwa_retention_di`

PWA 女端新增用户留存日报（分应用首提 Cohort）

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `face_score_type` | STRING | 颜值类型：小美、非小美、ALL 全部 |
| `retention_type` | STRING | 留存类型：新增留存（当前固定） |
| `onboarding_cohort_users` | BIGINT | 新增人数（分应用首提 Cohort）：当日注册且当日历史首次申请金额严格等于对应首提档位的 PWA 女用户数，注册日与首次申请日均按美东自然日，不筛提现状态 |
| `onboarding_cohort_d1_users` | BIGINT | D1 留存人数：同一 D0 cohort 在 D0+1 当日在线时长大于 0 的用户数，未观察为 NULL |
| `onboarding_cohort_d1_rate` | DECIMAL(19,6) | D1 留存率：D1 留存人数除以新增人数，分母为 0 或未观察时为 NULL |
| `onboarding_cohort_d3_users` | BIGINT | D3 留存人数：同一 D0 cohort 在 D0+3 当日在线时长大于 0 的用户数，未观察为 NULL |
| `onboarding_cohort_d3_rate` | DECIMAL(19,6) | D3 留存率：D3 留存人数除以新增人数，分母为 0 或未观察时为 NULL |
| `onboarding_cohort_d4_users` | BIGINT | D4 留存人数：同一 D0 cohort 在 D0+4 当日在线时长大于 0 的用户数，未观察为 NULL |
| `onboarding_cohort_d4_rate` | DECIMAL(19,6) | D4 留存率：D4 留存人数除以新增人数，分母为 0 或未观察时为 NULL |
| `onboarding_cohort_d5_users` | BIGINT | D5 留存人数：同一 D0 cohort 在 D0+5 当日在线时长大于 0 的用户数，未观察为 NULL |
| `onboarding_cohort_d5_rate` | DECIMAL(19,6) | D5 留存率：D5 留存人数除以新增人数，分母为 0 或未观察时为 NULL |
| `onboarding_cohort_d6_users` | BIGINT | D6 留存人数：同一 D0 cohort 在 D0+6 当日在线时长大于 0 的用户数，未观察为 NULL |
| `onboarding_cohort_d6_rate` | DECIMAL(19,6) | D6 留存率：D6 留存人数除以新增人数，分母为 0 或未观察时为 NULL |
| `onboarding_cohort_d7_users` | BIGINT | D7 留存人数：同一 D0 cohort 在 D0+7 当日在线时长大于 0 的用户数，未观察为 NULL |
| `onboarding_cohort_d7_rate` | DECIMAL(19,6) | D7 留存率：D7 留存人数除以新增人数，分母为 0 或未观察时为 NULL |
| `onboarding_cohort_d14_users` | BIGINT | D14 留存人数：同一 D0 cohort 在 D0+14 当日在线时长大于 0 的用户数，未观察为 NULL |
| `onboarding_cohort_d14_rate` | DECIMAL(19,6) | D14 留存率：D14 留存人数除以新增人数，分母为 0 或未观察时为 NULL |
| `onboarding_cohort_d30_users` | BIGINT | D30 留存人数：当前 D30 未实现，恒为 NULL |
| `onboarding_cohort_d30_rate` | DECIMAL(19,6) | D30 留存率：当前 D30 未实现，恒为 NULL |
| `pt` | STRING | cohort 业务日期（D0），yyyyMMdd |

### `ads_pwa_user_index_di`

女端用户 群体级特征

分区：`pt`

| 字段 | 类型 | 注释 |
|---|---|---|
| `video_ring_click_count` | BIGINT | 近7日恋爱铃被点击次数（女端） |
| `video_ring_exposure_count` | BIGINT | 近7日恋爱铃被曝光次数（女端） |
| `video_ring_ctr` | DOUBLE | 近7日恋爱铃CTR( = 被点击次数 / 被曝光次数) |
| `video_connect_recieve_cnt` | BIGINT | 近7日收到视频来电次数（女端） |
| `video_connect_succ_cnt` | BIGINT | 近7日视频通话（接通）次数（女端） |
| `video_connect_succ_rate` | DOUBLE | 近7日视频通话（接通）率（女端） = （接通）次数 / 收到视频来电次数 |
| `video_connect_call_duration` | BIGINT | 近7日视频通话总时长（秒）（女端） |
| `video_connect_call_avg_duration` | DOUBLE | 近7日视频通话平均时长（秒）（女端）= 总通话时长 / 总接通次数 |
| `pt` | STRING | ⚠️ 缺注释 |

> ⚠️ 有 1 个字段没有注释，模型只能靠猜。字段注释是取数 agent 的能力上限，建议回数仓补齐。

