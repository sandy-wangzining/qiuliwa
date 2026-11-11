# 数据指标知识库 — sitindw

> 口径来源：从 DataWorks 拉取的线上 ETL 脚本（项目 `sitindw`，共 102 个节点，见 `knowledge/tables/etl/`）。
> 本文档是**取数 agent 的知识来源**，改这里就等于改 agent 的回答口径。
> 与 `knowledge/metrics/*.yaml` 保持一致——卡片是机器读的，本文是人读的。

**全局约定**

| 项 | 约定 |
|---|---|
| 分区字段 | 全部是 `pt`（不是 `dt`），格式 `yyyyMMdd` |
| 分区时区 | **投放域的几张表按北京时间**（投放账号挂在北京时区下，ETL 里有显式的 `FROM_UTC_TIMESTAMP(..., 'Asia/Shanghai')` 换算）；交易与社交域按美东 |
| 分层 | 只从 DIM / DWD / DWS 取数，不碰 ODS（原始同步）和 ADS |

---

## 一、核心指标 — 通话收入

### 原始字段

来源表 `sitindw.dwd_social_call_di`（DWD 社交域用户通话订单明细，一条通话订单一行）。

| 字段名称 | 字段定义 | SQL定义 | 来源表和字段 |
| --- | --- | --- | --- |
| 日期 | 分区日期，`yyyyMMdd` | `pt` | `sitindw.dwd_social_call_di.pt` |
| 通话订单ID | 业务主键 | `id` | `sitindw.dwd_social_call_di.id` |
| 男方用户ID | 发起或付费方，同时作为用户归属关联键 | `male_user_id` | `sitindw.dwd_social_call_di.male_user_id` |
| 女方用户ID | 被叫或收益方 | `female_user_id` | `sitindw.dwd_social_call_di.female_user_id` |
| 产品名称 | **男方用户所属产品**，由 userinfo 经 `dim_pub_app_df` 映射，无匹配为 `unknown` | `app_name` | `sitindw.dwd_social_call_di.app_name` |
| 通话类型 | `VIDEO_CALL` 真人视频；`VOICE_CALL` 真人语音；`MOCK_VIDEO` 模拟或数字人；`REFERRAL_BONUS` / `UNRECOGNIZED` 是非通话值 | `order_type` | `sitindw.dwd_social_call_di.order_type` |
| 订单状态 | `PAID` 已结算关闭（**不是接通状态**；0 秒空单也是 PAID）；`INIT` 已发起未接通；`MISS_CALL` 未接或漏接 | `status` | `sitindw.dwd_social_call_di.status` |
| 通话时长 | 总时长（秒），免费时长不额外叠加 | `call_duration` | `sitindw.dwd_social_call_di.call_duration` |
| 免费额度 | 单位秒，先抵扣后计费 | `free_call_duration` | `sitindw.dwd_social_call_di.free_call_duration` |
| 女方收入 | 单位美元；约等于 `price` × 计费分钟数；免费窗口内为 0 | `amount` | `sitindw.dwd_social_call_di.amount` |
| 每分钟单价 | 单位美元 | `price` | `sitindw.dwd_social_call_di.price` |
| 视频质量等级 | 下单时女方等级快照，0-5 | `call_order_rank` | `sitindw.dwd_social_call_di.call_order_rank` |

### 计算指标

| 指标名称 | 字段定义 | SQL定义 |
| --- | --- | --- |
| 通话收入 | 当日已结算（PAID）的通话中，女方获得的总收入（0 秒空单/免费额度金额为 0） | `sum(amount)` |
| 已结算通话数 | 状态为 PAID 的通话笔数（含 0 秒空单） | `sum(if(status = 'PAID', 1, 0))` |
| 真正接通通话数 | 已结算且通话时长 > 0 的通话笔数 | `sum(if(status = 'PAID' AND call_duration > 0, 1, 0))` |
| 通话总时长（分钟） | 已结算通话的总时长 | `sum(if(status = 'PAID', call_duration, 0)) / 60` |
| 通话下单用户数 | 有已结算（PAID）通话订单的男方用户去重数（含 0 秒空单；不要求 amount > 0） | `count(distinct if(status = 'PAID', male_user_id, null))` |
| 有收入通话用户数 | 已结算且女方收入 > 0 的男方用户去重数 | `count(distinct if(status = 'PAID' AND amount > 0, male_user_id, null))` |

### 筛选条件

```sql
where pt = '${bizdate}'
  and status = 'PAID'      -- 只有已结算（PAID）的通话产生收入；PAID 不是接通状态
  and order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')  -- 排除 REFERRAL_BONUS / UNRECOGNIZED 等非通话值
```

### 注意事项

> ⚠️ ETL 原话：「**amount = 0 的免费通话仍保留，收入口径由下游按 order_type/status/amount 筛选**」。
> 也就是说过滤条件必须由取数侧自己加——底表不做筛选。

> ⚠️ `amount` 是**女方收入**，不是男方支付金额。两者因平台抽成不同而不相等，不要互相验证。

> ⚠️ `status` 是**结算状态，不是接通状态**：20261027 实测 5,295 笔 PAID 中 2,247 笔为 0 秒、3,861 笔 `amount = 0`。要真正接通数用 `call_duration > 0`，要有收入用户用 `amount > 0`。

> ⚠️ 不过滤 `status` 虽然金额仍是 0（未接通的订单 amount 为 0），但用它统计**通话数**会虚高。

> ⚠️ `order_type` 含 `MOCK_VIDEO`（模拟/数字人）和 `VOICE_CALL`（真人语音）。只看真人**视频**过滤 `VIDEO_CALL`；真人通话（视频+语音）用 `order_type IN ('VIDEO_CALL','VOICE_CALL')`。`REFERRAL_BONUS` / `UNRECOGNIZED` 是非通话值，通话指标要显式排除。

> 💡 `app_name` 是**男方**用户所属产品。用它按产品拆分时，口径是「男方归属的产品」。

### SQL参考模板

```sql
select pt,
       app_name as `产品`,
       order_type as `通话类型`,
       sum(amount) as `通话收入`
from sitindw.dwd_social_call_di
where pt = '20260925'
  and status = 'PAID'
  and order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
group by pt, app_name, order_type
order by `通话收入` desc
```

---

## 二、核心指标 — 支付金额

### 原始字段

来源表 `sitindw.dwd_trade_payment_di`（营收支付交易明细，一条交易一行）。

| 字段名称 | 字段定义 | SQL定义 | 来源表和字段 |
| --- | --- | --- | --- |
| 日期 | 分区日期，`yyyyMMdd` | `pt` | `sitindw.dwd_trade_payment_di.pt` |
| 源记录ID | iOS/Android 为源表 id，Unified 为交易流水表 id | `record_id` | `sitindw.dwd_trade_payment_di.record_id` |
| 支付订单号 | iOS 为 `ios_transaction_id`，Android 为源表 `order_id`，Unified 为 `provider_tx_id` | `order_id` | `sitindw.dwd_trade_payment_di.order_id` |
| 支付用户ID | — | `user_id` | `sitindw.dwd_trade_payment_di.user_id` |
| 产品名称 | 由 `dim_pub_app_df` 按 `userinfo.app_name` 映射，无匹配为 `unknown` | `app_name` | `sitindw.dwd_trade_payment_di.app_name` |
| 平台 | `ios` / `android`，无匹配为 `unknown` | `platform` | `sitindw.dwd_trade_payment_di.platform` |
| 商品类型 | `subscription` 订阅；`coin` 金币；无匹配为 `unknown` | `product_type` | `sitindw.dwd_trade_payment_di.product_type` |
| 支付来源 | `ios`/`android` 为应用内购；`unified` 为三方网关/信用卡 | `pay_source` | `sitindw.dwd_trade_payment_di.pay_source` |
| 支付渠道 | 内购为 apple pay / google pay；unified 为网关名（waffo、onerway、payer_max、clink） | `channel` | `sitindw.dwd_trade_payment_di.channel` |
| 支付方式 | 仅 Unified 有值：`APPLE_PAY`、`GOOGLE_PAY`、`CREDIT_CARD` | `pay_method` | `sitindw.dwd_trade_payment_di.pay_method` |
| 币种 | 仅 Unified 有值 | `currency` | `sitindw.dwd_trade_payment_di.currency` |
| 支付金额 | 单位美元；Unified 为真实金额，IAP 取自商品价目表，未命中为 0 | `amount` | `sitindw.dwd_trade_payment_di.amount` |
| 是否新用户 | 支付日与注册日同天 | `is_new_user` | `sitindw.dwd_trade_payment_di.is_new_user` |

### 计算指标

| 指标名称 | 字段定义 | SQL定义 |
| --- | --- | --- |
| 支付金额 | 当日支付成功的交易金额 | `sum(amount)` |
| 支付笔数 | 当日支付交易笔数 | `count(1)` |
| 付费用户数 | 当日有支付行为的用户去重数 | `count(distinct user_id)` |
| 新用户支付金额 | 当日新用户贡献的支付金额 | `sum(if(is_new_user = 1, amount, 0))` |

### 筛选条件

无。本表已经是「支付成功」的明细，不需要额外过滤。

### 注意事项

> ⚠️ **这是流水（毛收入），不是净收入。** 退款在 `dwd_trade_refund_di`；
> 渠道手续费与结算净额在 `dwd_trade_clink_settlement_di` / `dwd_trade_onerway_settlement_di` /
> `dwd_trade_waffo_settlement_di`。要净额必须另行关联，**不要拿本表当净收入**。

> ⚠️ ETL 明确了三条来源的去重规则：**iOS / Android 不去重**（符合条件的源记录逐行保留，
> iOS `environment` 允许 NULL）；**Unified 按 `provider_tx_id` 去重**，`created_at` 降序取最新一条，
> 交易类型含 `PAY` 与网关续费 `SUBSCRIPTION_RENEWAL`（与后端营收口径一致）。

> ⚠️ 三个来源 union all 后 **inner join userinfo**——关联不上用户则整条丢弃。
> 所以「支付表的总金额」可能略小于网关侧的对账数，差异来自用户信息缺失。

> ⚠️ IAP 的 `amount` 取自商品价目表，**未命中商品时为 0**。所以 IAP 金额依赖价目表维护的完整度。

> 💡 历史上曾对 iOS/Android 源表做 22 个 App 的白名单过滤，**该过滤已停用**（ETL 里保留注释备查）。
> 如果你看到旧文档提到「22 个 App 白名单」，那是过时信息。

### SQL参考模板

```sql
select pt,
       app_name as `产品`,
       platform as `平台`,
       product_type as `商品类型`,
       sum(amount) as `支付金额`,
       count(1) as `支付笔数`,
       count(distinct user_id) as `付费用户数`
from sitindw.dwd_trade_payment_di
where pt = '20260925'
group by pt, app_name, platform, product_type
order by `支付金额` desc
```

---

## 三、核心指标 — 投放花费

### 原始字段

来源表 `sitindw.dws_ug_level_stat_di`（投放转化统计）。
**这张表是四层混存的**，每一层各自聚合一份，见「注意事项」。

| 字段名称 | 字段定义 | SQL定义 | 来源表和字段 |
| --- | --- | --- | --- |
| 日期 | 分区日期，`yyyyMMdd`，**北京时间** | `pt` | `sitindw.dws_ug_level_stat_di.pt` |
| 广告渠道 | `Facebook` / `Google` / `TikTok` | `channel` | `sitindw.dws_ug_level_stat_di.channel` |
| 层级 | **`ad` / `adset` / `campaign` / `account` 四层** | `level` | `sitindw.dws_ug_level_stat_di.level` |
| 本层对象ID | 该层对象的官方 ID | `level_id` | `sitindw.dws_ug_level_stat_di.level_id` |
| 本层对象名称 | 该层对象的官方名称 | `level_name` | `sitindw.dws_ug_level_stat_di.level_name` |
| 消耗币种 | 一般为 USD；**仅账户层有值** | `currency` | `sitindw.dws_ug_level_stat_di.currency` |
| 买量花费 | 账户币种（一般 USD，**未做汇率换算**）；对账和 ROI 用这个 | `spend` | `sitindw.dws_ug_level_stat_di.spend` |
| 曝光 | 展示次数 | `impressions` | `sitindw.dws_ug_level_stat_di.impressions` |
| 点击 | 点击次数 | `clicks` | `sitindw.dws_ug_level_stat_di.clicks` |
| 安装数 | 脚本按渠道挑一个口径；insights 为 null 时记 0 | `installs` | `sitindw.dws_ug_level_stat_di.installs` |
| 平台转化数 | 平台主转化，**不一定是安装** | `conversions` | `sitindw.dws_ug_level_stat_di.conversions` |
| 投放产生的付费金额 | 基于 AF 付费归因事件统计 | `revenue` | `sitindw.dws_ug_level_stat_di.revenue` |
| 新用户付费金额 | 同上，口径限定为新用户 | `new_revenue` | `sitindw.dws_ug_level_stat_di.new_revenue` |

### 计算指标

| 指标名称 | 字段定义 | SQL定义 |
| --- | --- | --- |
| 投放花费 | 当日广告投放花费（账户币种） | `sum(spend)` |
| 曝光 / 点击 / 安装 | 同上口径的计数 | `sum(impressions)` / `sum(clicks)` / `sum(installs)` |

### 筛选条件

```sql
where pt = '${bizdate}'
  and level = 'account'    -- 必须锁单层
```

### 注意事项

> ⚠️ **必须带 `level` 过滤，这是本表最容易算错的地方。**
> 同一批花费在 `account` / `campaign` / `adset` / `ad` 四层各存一份（ETL 里是四次 `union all`），
> 不锁层直接 `sum(spend)` 会翻几倍。按渠道看总量用 `level = 'account'`，
> 看某个计划用 `level = 'campaign'`。

> ⚠️ 表里**只有 `spend > 0` 的行**（ETL 结尾 `where nvl(spend, 0) > 0`）。
> 所以「某渠道今天没花费」表现为**没有行**，不是 `spend = 0`。统计渠道数时注意这点。

> ⚠️ `spend` 是**账户币种原始值，未做汇率换算**。跨渠道跨币种相加前先确认 `currency` 一致
> （`currency` 只有账户层有值）。ETL 原话：「不要用 budget 当花费」。

> ⚠️ `installs` 和 `conversions` **不要相加**（一个是安装口径、一个是平台主转化口径，会重复计数）。
> 同理 `revenue` 和 `purchase_value` 也不是一回事：前者是 AF 归因口径，后者是平台上报口径。

> 💡 分区按**北京时间**（投放账号挂在北京时区下），与交易域的美东时区不同。

### SQL参考模板

```sql
select pt,
       channel as `渠道`,
       level_name as `账户`,
       sum(spend) as `投放花费`
from sitindw.dws_ug_level_stat_di
where pt = '20260925'
  and level = 'account'
group by pt, channel, level_name
order by `投放花费` desc
```

---

## 四、核心指标 — 投放 ROAS

### 原始字段

同「投放花费」，来源表 `sitindw.dws_ug_level_stat_di`。额外的两个字段：

| 字段名称 | 字段定义 | SQL定义 | 来源表和字段 |
| --- | --- | --- | --- |
| ROAS | 行级回报率，`revenue / spend`，仅 `spend > 0` 时有值 | `roas` | `sitindw.dws_ug_level_stat_di.roas` |
| 新用户付费金额 | 安装距付费 **< 24 小时**的付费金额 | `new_revenue` | `sitindw.dws_ug_level_stat_di.new_revenue` |

### 计算指标

| 指标名称 | 字段定义 | SQL定义 |
| --- | --- | --- |
| ROAS（投放回报率） | 归因付费金额 / 投放花费 | `sum(revenue) / nullif(sum(spend), 0)` |
| 新用户 ROAS | 新用户付费金额 / 投放花费 | `sum(new_revenue) / nullif(sum(spend), 0)` |

### 筛选条件

```sql
where pt = '${bizdate}'
  and level = 'account'
```

### 注意事项

> ⚠️ **禁止 `sum(roas)` 或 `avg(roas)`。** 表里的 `roas` 是**行级值**，
> 各行花费差异很大，直接平均会被小花费的行带偏。只能 `sum(分子) / sum(分母)` 重算。

> ⚠️ 必须带 `level` 过滤——分子分母都会跨层重复计算，不锁层结果完全失真。

> ⚠️ **ROAS 是归因口径**（`revenue` 来自 AF 付费归因事件），与支付表里的实际到账金额不是一回事，
> 不要拿两边互相验证——对不上是正常的。

> 💡 「新用户」在 ETL 里的定义是**安装时间与付费时间间隔小于 24 小时**，
> 不是「注册当天付费」。用 `new_revenue` 时口径由 ETL 固定，取数侧不需要再加条件。

### SQL参考模板

```sql
select channel as `渠道`,
       sum(revenue) as `归因付费金额`,
       sum(spend) as `投放花费`,
       sum(revenue) / nullif(sum(spend), 0) as `ROAS`
from sitindw.dws_ug_level_stat_di
where pt >= '20260919' and pt <= '20260925'
  and level = 'account'
group by channel
order by `ROAS` desc
```

---

## 附：本次补齐的字段注释

下面 5 个字段原先没有 `COMMENT`，已按线上 ETL 与实测数据分布补上。
可执行的 DDL 见 `knowledge/tables/ddl_comments_pending.sql`（**待人工审查后执行**）。

| 表 | 字段 | 补的注释 | 判断依据 |
| --- | --- | --- | --- |
| `dwd_appsflyer_event_di` | `id` | 源表主键 ID（AF 回传事件所属 PG 表的主键） | ODS 的 ETL 是 PostgreSQL 抽取任务，`splitPk = "id"`；实测取值连续递增 |
| `dwd_appsflyer_event_di` | `app_id` | AppsFlyer 应用标识（iOS `id`+数字 / Android 包名） | 实测取值形如 `id6806165621`、`com.rubymatch.app`；与 `dim_pub_app_df.app_id` 不是同一套编号 |
| `dim_ug_promotion_detail_df` | `promoted_app_id` | 广告平台侧的推广应用 ID（取自渠道 API payload） | ETL 里 `GET_JSON_OBJECT(payload, '$.promoted_app_id')`；Facebook 值为大段数字 |
| `dim_ug_promotion_detail_df` | `pt` | 分区日期，北京时间 | ETL `partition (pt = '${bizdate}')`；同域注释明确写投放账号挂北京时区 |
| `dws_user_ug_profile_df` | `pt` | 产出批次日期（bizdate），**非注册/归因事件日期** | ETL 读 `dwd_appsflyer_event_di where pt >= '${bizdate}'` + 每 user_id 取最新归因；实测 pt=20260925 的行里 attr_time 有 2026-07-08 |

最后一条尤其值得注意：`dws_user_ug_profile_df` 按 `pt = 昨天` 查，拿到的是
「截至该批次仍有效的最新一次注册归因」，和「昨天注册的用户」完全是两件事。
