# sitindw 指标知识库

全部指标卡片。**加指标 = 在对应域下面追加一节**，格式见 `_模板.md`。

域这一层只是阅读顺序，不进逻辑——指标属于哪个域看它 yaml 里的 `domain` 字段，
所以跨域的指标（比如付费率同时涉及交易和用户）不用硬挑一个。

## 交易域

支付、退款、营收。都基于交易域 DWD 明细表，分区同为美东 T-1 产出。

### payment_amount 支付金额

```yaml
metric: payment_amount
aliases: [支付金额, 支付流水, 付费金额, 充值金额, 流水, 充值情况, 进账, 收入, 营收, 总收入]
alias_blockers: [女端流水, 消息流水, 广告流水]
domain: sitin
definition: 当日支付成功的交易金额（美元），含订阅与金币，含应用内购与三方网关；DWD 支付明细口径
source_table: sitindw.dwd_trade_payment_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(amount) AS payment_amount}
entity_columns:
- {name: app_name, desc: 产品名称（由 dim_pub_app_df 按 userinfo.app_name 映射，无匹配为 unknown）}
- {name: platform, desc: 用户所属平台：ios / android / unknown}
- {name: product_type, desc: 商品类型：subscription 订阅，coin 金币}
- {name: pay_source, desc: 支付来源：ios / android 为应用内购，unified 为三方网关}
- {name: channel, desc: 支付渠道：内购为 apple pay / google pay，unified 为网关名}
- {name: pay_method, desc: 支付方式，仅 unified 有值}
- {name: is_new_user, desc: 是否新用户：1 是，0 否（支付日与注册日同天）}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

同一张卡片上的兄弟表达：支付笔数 = count(1)， 付费用户数 = count(distinct user_id)， 新用户支付金额 = sum(if(is_new_user = 1, amount, 0))。
按类型拆：product_type = 'subscription' 订阅 / 'coin' 金币。

#### 上游

整合三条支付来源：iOS 内购、Android 内购、Unified 三方网关（waffo / onerway / payer_max / clink）， 一条交易一行。
iOS/Android 源记录逐行保留不去重；
Unified 按 provider_tx_id 去重并按 created_at 取最新， 交易类型含 PAY 与网关续费 SUBSCRIPTION_RENEWAL。
三个来源 union all 后 inner join userinfo， 关联不上用户则整条丢弃。
最终产品归属以 userinfo.app_name 为准。

#### 参考 SQL

```sql
select sum(amount) AS payment_amount
from sitindw.dwd_trade_payment_di
where {partition}
```

#### 坑

- 这是流水（毛收入），不是净收入。退款在 dwd_trade_refund_di；
  渠道手续费与结算净额在dwd_trade_clink_settlement_di / dwd_trade_onerway_settlement_di / dwd_trade_waffo_settlement_di，要净额必须另行关联，不要拿本表当净收入
- IAP 的 amount 取自商品价目表，未命中商品时为 0；所以 IAP 金额依赖价目表维护的完整度
- 币种：IAP 金额取自 `dim_trade_product_price_df.price`，该表声明为美元；`currency` 为空是字段缺失，不是币种未知。unified 为 USD。若 matrix 配置了非 USD 价格，仍会混币。
- 三来源 union 后 inner join userinfo，关联不上用户整条丢弃——所以本表总额可能略小于网关对账数
- 历史上曾对 iOS/Android 源表做 22 个 App 的白名单过滤，**该过滤已停用**；旧文档提到白名单是过时信息
- 分区时区按美东推断，待 owner 确认

### pay_count 付费笔数

```yaml
metric: pay_count
aliases: [付费笔数, 支付笔数, 交易笔数, 付费次数, 支付记录数, 支付明细笔数, 成功支付笔数]
domain: sitin
definition: 当日支付成功的交易笔数（按支付明细行计数，不按订单号去重）
source_table: sitindw.dwd_trade_payment_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS pay_count}
entity_columns:
- {name: app_name, desc: 产品名称（由 dim_pub_app_df 按 userinfo.app_name 映射，无匹配为 unknown）}
- {name: platform, desc: 用户所属平台：ios / android / unknown}
- {name: product_type, desc: 商品类型：subscription 订阅，coin 金币}
- {name: pay_source, desc: 支付来源：ios / android 为应用内购，unified 为三方网关}
- {name: channel, desc: 支付渠道：内购为 apple pay / google pay，unified 为网关名}
- {name: is_new_user, desc: 是否新用户：1 是，0 否}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

底表一条交易一行，所以 count(1) 就是笔数。
付费用户数是另一个指标（person 维度），见 pay_uv——一笔一人和一人数笔 是两个不同的数，别混。按产品/平台/类型拆笔数用本卡片的维度。

#### 上游

同 payment_amount：三条来源（iOS 内购、Android 内购、Unified 三方网关）union all 后 inner join userinfo。
unified 已按 provider_tx_id 去重，所以一笔网关交易不会重复计数。

#### 参考 SQL

```sql
select count(1) AS pay_count
from sitindw.dwd_trade_payment_di
where {partition}
```

#### 坑

- **笔数 ≠ 人数**。当天 100 笔支付可能只来自 30 个人，看商业健康度要看人数（pay_uv），看交易活跃度才看笔数
- **「笔」= 支付明细行，不是 `count(distinct order_id)`**：iOS / Android 源表在 ETL 里明确不去重，同一订单可能有多行；要订单数必须显式 `count(distinct order_id)`，不能直接拿本卡片的数当订单数
- unified 网关续费（SUBSCRIPTION_RENEWAL）也计入笔数——续费是真实收款，不该排除
- inner join userinfo 关联不上的记录整条丢弃，所以笔数可能略小于网关对账数
- 分区时区按美东推断，待 owner 确认

### pay_uv 付费用户数

```yaml
metric: pay_uv
aliases: [付费用户数, 付费人数, 支付用户数, 充值用户数, 付费人数去重, 有多少人付费]
domain: sitin
definition: 当日支付成功的去重用户数（按支付 user_id 去重）
source_table: sitindw.dwd_trade_payment_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(distinct user_id) AS pay_uv}
entity_columns:
- {name: app_name, desc: 产品名称（由 dim_pub_app_df 按 userinfo.app_name 映射，无匹配为 unknown）}
- {name: platform, desc: 用户所属平台：ios / android / unknown}
- {name: product_type, desc: 商品类型：subscription 订阅，coin 金币}
- {name: pay_source, desc: 支付来源：ios / android 为应用内购，unified 为三方网关}
- {name: is_new_user, desc: 是否新用户：1 是，0 否}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

一个人当天买三次只算一个。同表的兄弟表达：付费笔数 = count(1)（见 pay_count）， 两者相除就是人均笔数。
按新老用户拆用 is_new_user。

#### 上游

同 payment_amount。user_id 来自支付 DWD，已完成三来源整合；
unified 按 provider_tx_id 去重后每个用户的多笔交易仍各占一行，所以必须 count(distinct) 才是人数。

#### 参考 SQL

```sql
select count(distinct user_id) AS pay_uv
from sitindw.dwd_trade_payment_di
where {partition}
```

#### 坑

- **这是支付口径的付费用户数，不是通话口径。** 通话付费用户数（call_payers）只统计有已结算（PAID）通话订单的男方用户，比这个小得多，两者不可互相验证
- `app_name` 是用户所属 App（`userinfo.app_name` 经 `dim_pub_app_df` 映射），一个用户只归一个 App；按 `app_name` 拆时各 App 用户数之和 = 总数，不会跨 App 重复计数（`unknown` 单独一组）
- 按 `product_type` / `pay_source` / `channel` / `is_new_user` 拆时，一个用户可能落在多个组里（如同时买订阅和金币），各组人数之和会大于总数；按 `app_name` 拆不会，因为 App 是用户归属
- inner join userinfo 关联不上的记录整条丢弃，人数会略小于实际
- 分区时区按美东推断，待 owner 确认

### refund_amount 退款

```yaml
metric: refund_amount
aliases: [退款, 退款金额, 退费, 退单金额, 退款额]
domain: sitin
definition: 当日发生的退款金额（美元，正数）
source_table: sitindw.dwd_trade_refund_di
missing: zero
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(amount) AS refund_amount}
entity_columns:
- {name: app_name, desc: 产品名称（由 dim_pub_app_df 映射，无匹配为 unknown）}
- {name: platform, desc: 用户所属平台：ios / android / unknown}
- {name: product_type, desc: 商品类型：subscription 订阅，coin 金币}
- {name: pay_source, desc: 支付来源：ios / android 为应用内购，unified 为三方网关}
- {name: channel, desc: 退款渠道：内购为 apple pay / google pay，unified 为网关名}
- {name: is_new_user, desc: 是否新用户：1 是，0 否}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

同一张卡片上的兄弟指标：退款笔数 = count(1)， 退款用户数 = count(distinct user_id)， 按平台拆 = sum(if(platform = 'ios', amount, 0)) / sum(if(platform = 'android', amount, 0))。
退款率要自己算：退款金额 / 支付金额（支付金额在 dwd_trade_payment_di，同一分区）。

#### 上游

整合 iOS / Android / Unified 三条来源的退款明细，一条退款记录一行。
底表已完成来源级去重：iOS 按 ios_transaction_id、Android 按通知 JSON 里的 orderId、 unified 按 provider_tx_id，各自取最新一条。
退款金额为正数。

#### 参考 SQL

```sql
select sum(amount) AS refund_amount
from sitindw.dwd_trade_refund_di
where {partition}
```

#### 坑

- **退款归到退款发生的日期（pt），不是原订单的日期**。所以看某天的退款要理解成「那天发生的退」，不是「那天下单后来退了」
- IAP（iOS / Android）的退款金额取自商品价目表，未命中商品时为 0；Unified 用真实退款流水金额
- 币种：IAP 退款金额取自 `dim_trade_product_price_df.price`，该表声明为美元；`currency` 为空是字段缺失，不是币种未知。unified 为 USD。若 matrix 配置了非 USD 价格，仍会混币。
- Android 通知源的 user_id 可能为空，所以 count(distinct user_id) 会少于实际退款笔数
- 这是毛退款额，没有考虑它冲减了哪笔收入的渠道抽成——要净额得跟结算表关联
- 分区时区按美东推断，待 owner 确认

### refund_count 退款笔数

```yaml
metric: refund_count
aliases: [退款笔数, 退款次数, 退单数, 退款订单数, 退款记录, 退款记录数, 退款条数]
domain: sitin
definition: 当日发生的退款笔数（按退款明细行计数）
source_table: sitindw.dwd_trade_refund_di
missing: zero
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS refund_count}
entity_columns:
- {name: app_name, desc: 产品名称（由 dim_pub_app_df 映射，无匹配为 unknown）}
- {name: platform, desc: 用户所属平台：ios / android / unknown}
- {name: product_type, desc: 商品类型：subscription 订阅，coin 金币}
- {name: pay_source, desc: 支付来源：ios / android 为应用内购，unified 为三方网关}
- {name: channel, desc: 退款渠道：内购为 apple pay / google pay，unified 为网关名}
- {name: is_new_user, desc: 是否新用户：1 是，0 否}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

一条退款记录一行，所以 count(1) 就是笔数。
「退款记录」「退款记录数」「退款条数」都属于这张卡，不是退款金额（refund_amount）——问「有没有退款记录」时不能拿金额代答。
兄弟表达：退款金额 = sum(amount)（refund_amount）， 退款用户数 = count(distinct user_id)——但 Android 通知源的 user_id 可能为空， 那个数会偏小，别拿它当权威。

#### 上游

同 refund_amount。
三个来源各自按来源维度去重（iOS 按 ios_transaction_id、 Android 按通知 JSON 的 orderId、unified 按 provider_tx_id），各取最新一条。

#### 参考 SQL

```sql
select count(1) AS refund_count
from sitindw.dwd_trade_refund_di
where {partition}
```

#### 坑

- **退款归到退款发生的日期（pt），不是原订单的日期**。看某天的退款笔数，是「那天发生的退」
- 退款笔数 / 付费笔数 得到的比率要跨表算，而且分子分母不是同一批订单——只能当趋势看，不能当「这批订单的退货率」
- IAP（iOS / Android）的退款金额取自商品价目表，未命中商品时为 0；Unified 用真实退款流水金额。笔数还是算的，但 IAP 未命中商品时金额会偏小
- 分区时区按美东推断，待 owner 确认

### refund_rate 退款率

```yaml
metric: refund_rate
aliases: [退款率, 退款比例, 退费率, 退款占比]
domain: sitin
definition: 当日退款金额 / 当日支付金额（同日口径，美元）
components:
- key: refund
  metric_ref: refund_amount
  table: sitindw.dwd_trade_refund_di
  value: sum(amount)
  filters: []
  missing: zero
- key: payment
  metric_ref: payment_amount
  table: sitindw.dwd_trade_payment_di
  value: sum(amount)
  filters: []
join:
  type: full
  pre_aggregate: true
  keys: [pt]
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'coalesce(refund, 0) / nullif(payment, 0)'}
entity_columns:
- {name: app_name, desc: 产品名称（App）；两侧都按 dim_pub_app_df 映射后对齐，无匹配为 unknown, synonyms: [产品, 应用, app, 产品名称]}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

同日口径：分子是当天发生的退款（按退款发生日归集，不是原订单日）， 分母是当天发生的支付。两张表的分区都按美东切。
分子要 `coalesce(refund, 0)`：某天没有退款时退款子查询不产出行，FULL JOIN 后 refund 为 NULL；不兜底会把「0% 退款」变成 NULL。
如果要算「某天支付的钱最终被退了多少」，那要把退款表往后看分区、 并按 order_id 关联原订单——是另一个口径，不能拿这张卡片的结果当它用。

#### 上游

dwd_trade_refund_di 与 dwd_trade_payment_di 都是交易域的明细表， 分区对齐（同为美东 T-1 产出），所以可以按 pt 直接关联。

#### 参考 SQL

```sql
SELECT coalesce(t1.pt, t2.pt) AS pt,
       coalesce(t1.refund, 0) AS refund,
       t2.payment,
       coalesce(t1.refund, 0) / nullif(t2.payment, 0) AS refund_rate
FROM (SELECT pt, sum(amount) AS refund
   FROM sitindw.dwd_trade_refund_di WHERE {partition}
   GROUP BY pt) t1
FULL OUTER JOIN (SELECT pt, sum(amount) AS payment
   FROM sitindw.dwd_trade_payment_di WHERE {partition}
   GROUP BY pt) t2 ON t1.pt = t2.pt
```

#### 坑

- **这是同日口径，不是同批订单口径。** 今天的退款里包含昨天甚至上个月下单的订单，分子分母不是同一批订单
- 分子为零要兜底：某天没有退款时 `refund` 是 NULL，不 `coalesce` 会得到 NULL；正确的退款率是 0%。
- 退款表**缺分区**也按 0 计（分量声明 `missing: zero`）：缺分区既可能是那一天没有退款，也可能是 ETL 还没跑；卡片口径把「没有退款」当作正常情况，统计范围会注明哪些天按 0 处理。
- 按天/月/维度汇总时，退款率要用 `sum(refund) / sum(payment)` 重算，不能把每天的退款率平均；卡片的多表拼装已经按这个规则做
- 分母（当日支付金额）为 0 时结果是 null，不是 0——没有支付就没有退款率可言。
  **这里和 ads_commercialization_di 不一致**：那张报表的兜底策略是「营收为 0 就给 0」，本卡片给 null。
  0% 是个看着完全合理的值，而「那天没支付」和「退款率 0%」是两件事
- `required_filters` 为空不是漏写：两张表都是全量明细，没有需要锁定的口径过滤
- 退款金额是正数，所以退款率一般是正数；如果看到负数说明上游口径变了
- 币种：IAP 支付/退款金额取自 `dim_trade_product_price_df.price`（声明为美元），`currency` 为空是字段缺失；unified 为 USD。若价目表配置了非 USD 价格，仍会混币。

### net_revenue 净营收

```yaml
metric: net_revenue
aliases: [净营收, 净收入, 净流水, 净收款, 扣除退款后的收入]
domain: sitin
definition: 当日支付金额减去当日退款金额（美元），不扣渠道抽成
components:
- key: pay
  metric_ref: payment_amount
  table: sitindw.dwd_trade_payment_di
  value: sum(amount)
  filters: []
- key: refund
  metric_ref: refund_amount
  table: sitindw.dwd_trade_refund_di
  value: sum(amount)
  filters: []
  missing: zero
join:
  type: full
  pre_aggregate: true
  keys: [pt]
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'coalesce(pay, 0) - coalesce(refund, 0)'}
entity_columns:
- {name: app_name, desc: 产品名称（App）；两侧都按 dim_pub_app_df 映射后对齐，无匹配为 unknown, synonyms: [产品, 应用, app, 产品名称]}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

**两侧都要 coalesce**：某天没有支付时，支付那一侧的子查询不产出行，FULL JOIN 后 `pay` 是 NULL；只给 `refund` 套 coalesce 会得到 `NULL - 数字 = NULL`。正确写法是 `coalesce(pay, 0) - coalesce(refund, 0)`。
退款分量声明了 `missing: zero`：退款表缺分区时按 0 计（缺分区既可能是那天没有退款，也可能是 ETL 还没跑），统计范围会注明哪些天按 0 处理；支付分量仍要求分区已产出。
注意这是毛净额（营收减退款），**没有扣渠道抽成**；
要扣抽成的口径是「预计到账」，那需要按 channel 关联 dim_trade_fee_rate_df。

#### 上游

两边都是交易域 DWD 明细，分区对齐（同为美东 T-1 产出），按 pt 关联。
与 ads_core_index_di 的 net_amount 是同一个口径（那边叫"净营收"）。

#### 参考 SQL

```sql
SELECT coalesce(t1.pt, t2.pt) AS pt,
       coalesce(t1.pay, 0) AS pay,
       coalesce(t2.refund, 0) AS refund,
       coalesce(t1.pay, 0) - coalesce(t2.refund, 0) AS net_revenue
FROM (SELECT pt, sum(amount) AS pay
   FROM sitindw.dwd_trade_payment_di WHERE {partition}
   GROUP BY pt) t1
FULL OUTER JOIN (SELECT pt, sum(amount) AS refund
   FROM sitindw.dwd_trade_refund_di WHERE {partition}
   GROUP BY pt) t2 ON t1.pt = t2.pt
```

#### 坑

- **分子分母不同批订单**：今天的退款里包含更早下单的订单，所以净营收不是「今天这批订单的净额」。同日口径，看趋势可以，别当批次核算
- **没扣渠道抽成**。
  真实到手还要减 fee_amount（按 channel 关联 dim_trade_fee_rate_df 的费率），那是另一个口径
- 两侧都要 coalesce：退款表某天无数据时按 0，支付表某天无数据时也按 0；如果两侧都查不到，查询结果仍是空集（会报「查不到数据」而不是 0）
- 退款表缺分区（包括整天没有分区）按 0 计（`missing: zero`），统计范围会注明；支付表缺分区仍按未产出拒绝
- 与 ads_commercialization_di 的 net_amount 不同：那边还减了抽成（营收 - 抽成 - 退款），本卡片只减退款
- 币种：IAP 支付/退款金额取自 `dim_trade_product_price_df.price`（声明为美元），`currency` 为空是字段缺失；unified 为 USD。若价目表配置了非 USD 价格，仍会混币。

### daily_profit 每日利润

```yaml
metric: daily_profit
aliases: [每日利润, 日利润, 每天利润, 每天的利润, 利润, 每日盈利, 每天赚多少]
alias_blockers: [业务利润, 业务利润率, 利润率, 毛利润, 毛利, 净利润, 净利, 经营利润, 营业利润, 广告利润]
domain: sitin
definition: 当日支付金额减去当日退款金额与 XMP 广告系列投放净花费（按渠道扣返点，金额按来源币种、未换汇）；按天对齐的现金流利润
components:
- key: pay
  table: sitindw.dwd_trade_payment_di
  value: sum(amount)
  filters: []
- key: refund
  table: sitindw.dwd_trade_refund_di
  value: sum(amount)
  filters: []
  missing: zero
- key: media_spend
  table: sitindw.dwd_traffic_xmp_campaign_di
  value: >-
    cast(sum(coalesce(spend, 0) * case channel
    when 'facebook' then 0.97 when 'tiktok' then 0.96 else 1 end)
    as decimal(19,4))
  filters: []
join:
  type: full
  pre_aggregate: true
  keys: [pt]
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'coalesce(pay, 0) - coalesce(refund, 0) - coalesce(media_spend, 0)'}
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

跨交易域与投放域：`pay` 是 `dwd_trade_payment_di` 的 `sum(amount)`，`refund` 是 `dwd_trade_refund_di` 的 `sum(amount)`，`media_spend` 是 `dwd_traffic_xmp_campaign_di` 的净花费——逐行复刻 ADS ETL 的返点公式：`facebook × 0.97`、`tiktok × 0.96`、其余（含 google）× 1，先乘后 `sum`，再 `cast` 成 `decimal(19,4)`。
三个分量各自按 `pt` 预聚合，再 `full join` 对齐，最后 `coalesce(pay, 0) - coalesce(refund, 0) - coalesce(media_spend, 0)`。利润可以为负，不按 0 兜底。
这不是 ADS 的 `business_profit`：本卡片严格按「收入 - 退款 - 投放」只扣两项，不扣渠道抽成、推理成本、阿里云账单与提现。与 ADS 对账时对象是 `pay_amount - refund_amount - ad_spend_amount`（即 `net_amount - ad_spend_amount`），不是 `business_profit`。

#### 上游

支付与退款是交易域 DWD 明细，分区时区按美东推断（待 owner 确认）；投放是 `dwd_traffic_xmp_campaign_di`，`pt` 是账户时区 UTC+8 的广告日，`currency` 是账户币种（当前均为 USD，未做汇率换算）。
三张表按 `pt` 标签同日对齐，不是同一个 UTC 24 小时：交易 `pt=20261115` 是美东 2026-11-15；投放 `pt=20261115` 是北京时间 2026-11-15（约美东 11-14 11:00 至 11-15 11:00）。本卡复刻 ADS ETL 的 `full join ... on pt`，不自行把投放平移一天。

#### 参考 SQL

```sql
SELECT coalesce(t1.pt, t2.pt, t3.pt) AS pt,
       t1.pay, t2.refund, t3.media_spend,
       coalesce(t1.pay, 0) - coalesce(t2.refund, 0) - coalesce(t3.media_spend, 0) AS daily_profit
FROM (SELECT pt, sum(amount) AS pay
      FROM sitindw.dwd_trade_payment_di WHERE {partition}
      GROUP BY pt) t1
FULL OUTER JOIN (SELECT pt, sum(amount) AS refund
      FROM sitindw.dwd_trade_refund_di WHERE {partition}
      GROUP BY pt) t2 ON t1.pt = t2.pt
FULL OUTER JOIN (SELECT pt,
        cast(sum(coalesce(spend, 0) * case channel
          when 'facebook' then 0.97 when 'tiktok' then 0.96 else 1 end)
          as decimal(19,4)) AS media_spend
      FROM sitindw.dwd_traffic_xmp_campaign_di WHERE {partition}
      GROUP BY pt) t3 ON coalesce(t1.pt, t2.pt) = t3.pt
ORDER BY pt
```

#### 坑

- 投放与交易按 `pt` 标签同日对齐，不是同一 UTC 时刻；本卡复刻 ADS ETL 的 `full join on pt`，不自行平移一天。真正的美东日界需要新增 ETL/派生表。
- 返点率同时硬编码在 ADS ETL（`ads_core_index_total_di.sql` 的 t4）与本卡；ETL 变更必须同步本卡，否则两边会静默漂移。
- Google 包含在内、乘 1；ADS 页面头部注释「不含 Google」是过期文档，以 SQL 为准。
- XMP 的 `channel` 目前为小写 `facebook` / `google` / `tiktok`；出现其他大小写或值会按 1 计算返点，需监控。
- 币种：XMP 当前全部 USD；支付/退款中 unified 为 USD，IAP 金额来自 `dim_trade_product_price_df.price`（声明为美元）。若价目表或 XMP 出现非 USD，仍会混币。
- 退款缺分区按 0 计，但缺分区更可能是 ETL 没跑完而不是当天没有退款；统计范围会列出按 0 计的日期，利润可能偏高。
- 支付和 XMP 缺分区仍拒绝执行；但分区检查只看分区是否存在，存在但 0 行时不会自动 fail-closed（退款已出现 0 行分区）。依赖各表 ETL 不保留 0 行分区，验收需逐日 `count(1)` 监控。
- 同日口径不是同批订单：当天退款包含更早下单的订单。
- 利润可以为负，不按 0 兜底。
- `media_spend` 是扣返点后的 XMP 广告系列净花费，不等于 `ug_spend` 或 `xmp_campaign_spend` 的毛花费。
- 支持逐日查询，也支持把逐日行值相加成区间合计；`media_spend` 的 `decimal(19,4)` cast 会带来每天最多 0.0001 的四舍五入差。
- 不支持按产品/渠道拆解：两侧 `app_name` 归属逻辑不同，支付 `channel` 与投放 `channel` 同名不同义。
- 收入沿用支付 DWD 口径：`dwd_trade_payment_di` 内部 inner join userinfo，关联不上的支付不入账。
- 与 ADS 对账时注意 ADS 每天只回刷最近 15 天，月初是历史快照，最后 15 天受任务先后影响。

### clink_settlement_net Clink 结算净额

```yaml
metric: clink_settlement_net
aliases: [Clink结算净额, Clink净结算, Clink结算额, Clink净额, Clink打款金额]
domain: sitin
definition: 当日交易的 Clink 结算净额（结算币种，含支付、退款、拒付），已扣渠道费与保证金
source_table: sitindw.dwd_trade_clink_settlement_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(net_settlement_amount) AS clink_settlement_net}
entity_columns:
- {name: transaction_type, desc: 交易类型：payment 支付、refund 退款、dispute 拒付}
- {name: pay_method, desc: 支付方式：APPLEPAY / CARD / CASHAPP 等}
- {name: settlement_currency, desc: 结算币种}
- {name: ip_country, desc: IP 国家（20260929 起有值，早期分区为空）}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

`net_settlement_amount` 是渠道给的净结算额（= 结算金额 + 渠道费 + 保证金 + 税费调整），**直接求和即可，不要再自己减一遍 fee_amount**。
兄弟表达：渠道费 = sum(fee_amount)（负数是向商户收）、保证金 = sum(deposit_amount)、交易金额 = sum(transaction_amount)（交易币种，跨币种不可直接求和）、笔数 = count(1)。

#### 上游

Clink 结算文件逐笔落 DWD，一条交易一行；`created_time_et` 由 UTC 换算美东，`pt` = 交易日期的美东日。
20261109 起新增 `created_time_utc` / `settlement_time_utc` 两列 UTC 原值；`order_status` / `customer_id` / `ip_country` 自 20260929 起才有值。

#### 参考 SQL

```sql
select sum(net_settlement_amount) AS clink_settlement_net
from sitindw.dwd_trade_clink_settlement_di
where {partition}
```

#### 坑

- **净结算额 ≠ 支付金额**：这是渠道扣费后的到账口径，和 `dwd_trade_payment_di` 的 `amount`（毛流水）不是一回事，两者不能互相校验
- 退款、拒付也在这张表里（`transaction_type` 区分），求和得到的是**净额**；只看支付要加 `transaction_type = 'payment'`
- 跨币种求和没有业务意义：`settlement_currency` 不唯一时必须先按币种分组
- `fee_amount` / `deposit_amount` 本身是负数，直接 `sum` 就是扣减额；加绝对值会导致方向错误

### onerway_settlement_net Onerway 结算净额

```yaml
metric: onerway_settlement_net
aliases: [Onerway结算净额, Onerway净结算, Onerway结算额, Onerway净额]
domain: sitin
definition: 当日交易的 Onerway 单笔结算金额汇总（结算币种，交易金额已加各项手续费）
source_table: sitindw.dwd_trade_onerway_settlement_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(settlement_amount) AS onerway_settlement_net}
entity_columns:
- {name: transaction_type, desc: 交易类型：SALE 支付、REFUND 退款、CB 拒付、CB_APPEAL 拒付申诉、APP_FEE、MONTHLY_FEE}
- {name: card_type, desc: 卡组织：VISA / MASTERCARD 等}
- {name: settlement_currency, desc: 结算币种}
- {name: app_id, desc: 应用 ID}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

`settlement_amount` = 单笔交易金额 + 各项费用（手续费、交换费、卡组织费、加价、保证金等），ETL 里已算好，**直接求和**。
兄弟表达：手续费合计 = sum(fee_amount)、处理费 = sum(processing_fee_amount)、交易金额 = sum(transaction_amount)（结算币种，退款为负）。

#### 上游

Onerway 结算批次展开成逐笔交易；主键是 `settlement_batch_id + transaction_id + transaction_type`——**transaction_type 必须进主键**，因为一笔拒付会同时产生 CB（有金额）与 CB_APPEAL（金额 0）两行。
ODS 滚动窗口会让同一笔出现在多个分区，ETL 按 ODS 分区降序取最新一条。金额源为 6 位小数字符串，落表 decimal(19,6)。

#### 参考 SQL

```sql
select sum(settlement_amount) AS onerway_settlement_net
from sitindw.dwd_trade_onerway_settlement_di
where {partition}
```

#### 坑

- **金额是结算币种**，跨币种求和没有意义；先按 `settlement_currency` 分组
- 退款为负、拒付为负，求和是净值；只看支付要加 `transaction_type = 'SALE'`
- 表数据只到 20261028（2026-11-12 实测），之后没有新分区——**近期查不到数不等于当天没交易**，可能渠道已停用或结算文件未推
- 一笔拒付的 CB 与 CB_APPEAL 是两行（后者金额 0），按 `transaction_id` 去重数笔数会把拒付申诉算漏

### waffo_settlement_net Waffo 结算净额

```yaml
metric: waffo_settlement_net
aliases: [Waffo结算净额, Waffo净结算, Waffo结算额, Waffo净额, Waffo结算金额]
domain: sitin
definition: 当日交易的 Waffo 结算净额（结算币种，已扣通道费与税费）
source_table: sitindw.dwd_trade_waffo_settlement_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(settlement_amount) AS waffo_settlement_net}
entity_columns:
- {name: transaction_type, desc: 交易类型：PAYMENT 支付、REFUND 退款、CHARGEBACK 拒付、CHARGEBACK_ALERT 拒付预警}
- {name: payment_method, desc: 支付方式：DC_VISA / CC_MASTERCARD 等}
- {name: product_name, desc: 产品名：SUBSCRIPTION / ONE_TIME_PAYMENT}
- {name: settlement_currency, desc: 结算币种}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

`settlement_amount` 是渠道给的结算净额，**直接求和**。
兄弟表达：通道费 = sum(fee_amount_settle)、税费 = sum(tax_amount_settle)、订单金额 = sum(order_amount_settle)。

#### 上游

Waffo 结算文件按结算批次平铺，一条结算事件一行（支付/退款/拒付/预警/失败授权）。
`pt` = 支付日期（源为 UTC+8）换算的美东日；每天全量重算（pt ≤ max_pt），因为渠道会补推历史批次，只读最近几天会丢数。

#### 参考 SQL

```sql
select sum(settlement_amount) AS waffo_settlement_net
from sitindw.dwd_trade_waffo_settlement_di
where {partition}
```

#### 坑

- **不能按 order_id 去重**：同一订单的多次失败授权会各占一行（每次都计失败授权费），去重会把费用漏掉
- 拒付预警（`CHARGEBACK_ALERT`）也在这张表里，金额未必为实扣；看真实损失要按 `transaction_type = 'CHARGEBACK'`
- 表数据只到 20261028（2026-11-12 实测），近期无新分区——查不到数不等于没交易
- `tax_type` / `iof_amount` 等列目前上游全为 NULL，不要拿它们做口径

### withdraw_amount 提现金额

```yaml
metric: withdraw_amount
aliases: [提现金额, 提现额, 提现总额, 打款金额, 女端提现, 提现申请金额]
domain: sitin
definition: 当日创建的女端提现申请金额（美元，全部状态，含被拒与失败的申请）
source_table: sitindw.dwd_trade_withdraw_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(amount) AS withdraw_amount}
entity_columns:
- {name: app_name, desc: 产品名称（由 dim_pub_app_df 映射，未命中为 unknown）}
- {name: channel, desc: 打款渠道：paypal / haipay，空值为 unknown}
- {name: status, desc: 任务状态：PENDING / APPROVED / SENDING / FINISHED / FAILED / REJECTED / UNKNOWN}
- {name: earning_type, desc: 收益来源类型：video 视频、ai_persona AI 托管等}
- {name: cashout_source, desc: 提现来源场景：NORMAL 常规、SIGN_UP 注册等}
required_filters: []
refresh: 每日产出 T-1（近 15 天分区每日重写，状态随最新收敛）
owner: 待口径 owner 确认
```

#### 口径

一笔提现申请一行，`amount` 为正数美元。**全状态求和 = 申请额，不是打款额**。
兄弟表达：成功打款金额 = sum(if(status = 'FINISHED', amount, 0))、申请笔数 = count(1)、提现人数 = count(distinct user_id)、不予打款金额 = sum(if(is_allow_payment = 0, amount, 0))。

#### 上游

来自 PG `user_withdraw_task` 实时同步，按 `create_at` 写入最近 15 天动态分区，窗口内每日重写（状态流转 97% 在创建后 1 天内完成），更早分区不再变化。

#### 参考 SQL

```sql
select sum(amount) AS withdraw_amount
from sitindw.dwd_trade_withdraw_di
where {partition}
```

#### 坑

- **pt 是申请创建日，不是打款完成日**：看「今天打出去多少钱」不能按 pt='今天' 求和，要在窗口内按 `status = 'FINISHED'` 和 `update_time` 筛
- 只有最近 15 天的状态是新的，更早分区的状态是当初快照——半个月前的 PENDING 后来变成 FINISHED 不会回写
- `is_allow_payment = 0` 是「可提现但不打款」，仍占一笔申请额
- `ai_persona_amount` 是合并提现里从 AI 托管池冻结的部分，已含在 `amount` 内，**不要再相加**

### withdraw_auto_approve_rate 提现自动审批通过率

```yaml
metric: withdraw_auto_approve_rate
aliases: [提现自动审批通过率, 自动审批通过率, 提现自动批率, 自动审批命中率]
domain: sitin
definition: 当日提现自动审批钩子的决策中 APPROVE（自动批准）的占比，仅统计真实执行（非 dry_run）的审计记录
source_table: sitindw.dwd_trade_withdraw_audit_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(if(decision = 'APPROVE', 1, 0)) / count(1)", is_ratio: true}
entity_columns:
- {name: app_name, desc: 产品名称（由 dim_pub_app_df 映射，未命中为 unknown）}
- {name: decision, desc: 决策结果：APPROVE 自动批、REJECT 自动拒（shadow-ban）、HUMAN 转人工}
- {name: ab_group, desc: AB 实验分组：userId 个位数 0-9，仅实验组参与}
required_filters: ["dry_run = FALSE"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

分子分母都来自同一张审计表：`decision = 'APPROVE'` 的条数 / 全部条数，**且只算真实执行**。
ETL 不过滤 `dry_run`，模拟期（2026-09-10～09-21，2026-09-22 当天两批并存）的记录照样落表，所以这个条件必须写在查询里，参考 SQL 已经带上。
`dry_run` 是 **BOOLEAN**：写 `dry_run = FALSE`；写成 `dry_run = 'false'` 会直接报 `ODPS-0130071`（BOOLEAN 与 STRING 不能比较），白跑一轮。
上面这些解释只能写在正文里，**不能塞进 `required_filters` 的括号说明**：说明里一旦出现单引号（`'false'`），
`guard._NOTE` 就剥不掉它，整段说明会被当成要核对的 SQL 片段——于是这张卡片每次都判"缺少口径过滤"、重试 3 次全败。
兄弟表达：自动批准笔数 = sum(if(decision = 'APPROVE', 1, 0))、转人工笔数 = sum(if(decision = 'HUMAN', 1, 0))、审批金额 = sum(amount)。

#### 上游

PG `withdraw_auto_approve_audit` 实时同步，每个提现单**至多一条**审计记录（withdraw_id 唯一、幂等写入）。
只记录钩子处理过的单：总开关关闭期间不产审计，所以审计量 ≠ 提现申请量。

#### 参考 SQL

```sql
select sum(if(decision = 'APPROVE', 1, 0)) / count(1) AS withdraw_auto_approve_rate
from sitindw.dwd_trade_withdraw_audit_di
where {partition}
  and dry_run = FALSE
```

#### 坑

- **分母是审计条数，不是提现申请数**：钩子没开或没覆盖的单不进审计，拿它和 `dwd_trade_withdraw_di` 的笔数相除得到的比率没有分母含义
- **必须带 `dry_run = FALSE`**：模拟期（2026-09-10～09-21）整段分区都是 `dry_run = TRUE`，2026-09-22 当天 true/false 并存（实测 82 条 true + 237 条 false，两批口径差 0.5pp）。不加这个条件，20260915 这类日期会返回 40.97%——那是「本会怎么判」，不是真实放行率；加了之后这些日期按定义**无数据**（NULL），不是 0
- `REJECT` 是 shadow-ban 自动拒，和人工 `REJECTED` 不是一回事，别混

### pwa_female_income 女端余额入账金额

```yaml
metric: pwa_female_income
aliases: [女端收益, 女端入账, 女端余额入账, PWA入账金额, 女方到账, 女端赚的钱, 女端收入, PWA收入, 女端流水]
domain: sitin
definition: 当日女端（PWA）余额账本里所有正数入账之和（美元，含通话/消息收益与任务奖励）
source_table: sitindw.dwd_trade_pwa_balance_change_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(if(balance_change > 0, balance_change, 0)) AS pwa_female_income"}
entity_columns:
- {name: change_type, desc: 余额变动类型：VIDEO_CALL / VOICE_CALL / MESSAGE_TEXT / DAILY_TASK / SEND_GIFT 等 26 种在用枚举}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

`balance_change` 正数入账、负数出账，一条流水一行。
兄弟表达：净变动 = sum(balance_change)、出账金额 = sum(if(balance_change < 0, -balance_change, 0))、通话收益 = sum(if(change_type = 'PWA_USER_BALANCE_CHANGE_TYPE_VIDEO_CALL', balance_change, 0))。
只要收益不要奖励，就把 `change_type` 限定在通话/消息/直播这几类，排除 `DAILY_TASK` / `ONBOARDING_TASK` / `TUTORIAL_TASK` / `WAITING_REWARD`。

#### 上游

PG `pwa_user_balance_change_history` 实时同步，追加型账本、id 全表唯一，不去重不过滤。
金额单位为**美元**（不是金币；金币流水在 `dwd_currency_flow_di`）。

#### 参考 SQL

```sql
select sum(if(balance_change > 0, balance_change, 0)) AS pwa_female_income
from sitindw.dwd_trade_pwa_balance_change_di
where {partition}
```

#### 坑

- **入账里混着任务奖励和推荐奖励**：直接当「女端通话收益」会偏高，要按 `change_type` 收窄
- `left_balance` 是**子账户**快照（video / ai_persona / referral_bonus），不是账户总额，别拿它当余额看
- 后端手动把余额设成某个值时会走 `UserBalance.store()`，实测出现 `balance_change` 与 `left_balance` 差额不等于真实变动的情况——按账本对账要对 `change_type` 和单据
- 系统类流水（SPIN_WIN / SPIN_COST / WAITING_REWARD）的 from/to 恒为同一人，按资金流向拆「谁付给谁」会算错

### pwa_message_revenue AI 消息金收益

```yaml
metric: pwa_message_revenue
aliases: [消息金收益, AI消息收益, AI托管消息收益, Persona消息收益, PWA消息收益, 消息金收入, AI消息金收入, 消息金, 消息收入, 女端消息收入, PWA消息收入, 消息流水]
domain: sitin
definition: 当日 PWA 女端 AI Persona 托管消息产生的收益金额（美元，含负数冲正）
source_table: sitindw.dwd_trade_pwa_message_revenue_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(amount) AS pwa_message_revenue}
entity_columns:
- {name: source, desc: 消息来源：tim dating app、ce IG CE 交换、ig IG 托管、pwa4 Sitin 4.0}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

一条消息收益记录一行，`amount` 已从源侧 1/10000 美元换算成美元，**正负保留**（pwa4 来源的负数表示结算冲正/扣回），所以直接 sum 就是净收益。
兄弟表达：正收益 = sum(if(amount > 0, amount, 0))、冲正金额 = sum(if(amount < 0, amount, 0))、消息条数 = count(1)、收益女用户数 = count(distinct female_user_id)。

#### 上游

PG `ai_persona_message_revenue` 实时同步，一条源记录一行。源侧金额规则：tim 按会话内 `msg_index` 1/3/9 记 240、其余 52（单位 1/10000 美元）；ig 取同会话最近 ce 收益的 1/10；ce 按发起方分档。
`pt` = `created_at` 的美东业务日。

#### 参考 SQL

```sql
select sum(amount) AS pwa_message_revenue
from sitindw.dwd_trade_pwa_message_revenue_di
where {partition}
```

#### 坑

- **负数不是脏数据**：pwa4 会话结算的冲正/扣回是负数，过滤掉负值会让收益虚高
- 与 `dwd_trade_pwa_balance_change_di` 对账只能按 tim / ig / pwa4 三类逐笔精确对；ce 来源与 INS_FOLLOW_REWARD 共用余额变动类型，存在尾差，不能用日汇总相等来自证
- 金单位是 1/10000 美元（美分×100），不是美分；自己从源表算要先除以 10000

### ai_cost 推理成本（折后）

```yaml
metric: ai_cost
aliases: [推理成本, AI成本, 模型成本, LLM成本, 推理费用, AI花费, 大模型成本]
domain: sitin
definition: 当日推理成本合计（美元，折后），含 LLM 对话、AI 素材、员工 coding 三部分
source_table: sitindw.dwd_trade_ai_cost_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(coalesce(llm_after_discount_amount, 0) + coalesce(ai_asset_after_discount_amount, 0) + coalesce(coding_after_discount_amount, 0)) AS ai_cost"}
required_filters: []
refresh: 每日产出 T-1（来源飞书多维表格，表格改了就重刷历史分区）
owner: 待口径 owner 确认
```

#### 口径

三块成本相加，**用折后金额**（`*_after_discount_amount`）。
兄弟表达：LLM 对话成本 = sum(llm_after_discount_amount)、AI 素材成本 = sum(ai_asset_after_discount_amount)、员工 coding 成本 = sum(coding_after_discount_amount)、折前总成本 = 三个 `before_discount` 字段相加。

#### 上游

数据来自飞书多维表格「每日推理成本汇总表」，经 feishu2ods 全量抽到 ODS 再落 DWD：一行 = 一天（美国时间）。
不来自线上调用日志，**表格没填就没有这一天**。

#### 参考 SQL

```sql
select sum(coalesce(llm_after_discount_amount, 0)
         + coalesce(ai_asset_after_discount_amount, 0)
         + coalesce(coding_after_discount_amount, 0)) AS ai_cost
from sitindw.dwd_trade_ai_cost_di
where {partition}
```

#### 坑

- **这是人工维护的台账，不是计费账单**：数据只到 20261105（2026-11-12 实测），滞后是常态；查最近几天查不到不要当成「成本为 0」
- 折前/折后差异大，口径必须写明用哪个；混用会让成本前后不可比
- 员工 coding 成本也计入合计，只算业务推理成本时要排除 `coding_*`
- 空单元格落 NULL，直接相加得 NULL——必须 `coalesce` 兜 0

### aliyun_bill_amount 阿里云账单金额

```yaml
metric: aliyun_bill_amount
aliases: [阿里云账单, 云账单金额, 阿里云花费, 云成本, 云费用, 服务器账单]
domain: sitin
definition: 当日阿里云账单应付金额合计（各账号、各产品，原币）
source_table: sitindw.dwd_trade_aliyun_bill_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(pretax_amount) AS aliyun_bill_amount}
entity_columns:
- {name: product_name, desc: 产品名称（已清洗特殊空格）}
- {name: product_detail, desc: 产品明细}
- {name: region, desc: 地域}
- {name: subscription_type, desc: 订阅类型：Subscription 包年包月 / PayAsYouGo 按量付费}
- {name: billing_item, desc: 计费项}
- {name: source_account, desc: 归属账号：alibabacloud1 / alibabacloud2 / alibabacloud3}
required_filters: []
refresh: 每日产出 T-1（近 15 天回溯重刷）
owner: 待口径 owner 确认
```

#### 口径

`pretax_amount` 是应付金额（官网价 - 优惠 - 优惠券 - 资源包抵扣），**直接求和**。
兄弟表达：官网价 = sum(pretax_gross_amount)、优惠合计 = sum(discount_amount) + sum(coupon_amount) + sum(resource_package_amount)。
按产品看成本用 `product_name`，按账号看用 `source_account`。

#### 上游

阿里云账单 OpenAPI 逐实例拉取，近 15 天动态分区滚动重刷（当月账单每天在变、会被退款/调账回溯）。
已做归属过滤：`alibabacloud1` / `alibabacloud2` 全量保留，`alibabacloud3`（对方账号）只保留我司在用的 API Key 部分。

#### 参考 SQL

```sql
select sum(pretax_amount) AS aliyun_bill_amount
from sitindw.dwd_trade_aliyun_bill_di
where {partition}
```

#### 坑

- **账单日期（pt）≠ 消费发生日期**：包年包月产品的账单落在扣费日，看「某个业务月的成本」要按 `billing_cycle` 而不是 pt 汇总
- 币种可能不同（`currency`），跨币种求和没有意义
- `alibabacloud3` 是过滤后的部分账号数据，拿它和另外两个账号横向比会低估
- 15 天窗口外的账单不再更新，历史月份的最终值以月底后那次刷新为准

## 社交域

通话订单相关。来源是社交域通话订单明细，付费方是男方。

### call_orders 通话订单数

```yaml
metric: call_orders
aliases: [通话订单数, 通话笔数, 已结算通话笔数, 已结算通话次数]
domain: sitin
definition: 当日已结算（PAID）的通话订单数（含 0 秒空单；PAID 是结算状态，不是接通状态）
source_table: sitindw.dwd_social_call_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'sum(if(status = ''PAID'', 1, 0)) AS call_orders'}
entity_columns:
- {name: app_name, desc: 产品名称（男方用户所属产品）}
- {name: order_type, desc: 通话类型：VIDEO_CALL 真人视频，VOICE_CALL 真人语音，MOCK_VIDEO 模拟或数字人；REFERRAL_BONUS / UNRECOGNIZED 是非通话值}
required_filters: [status = 'PAID'（只有已结算（PAID）的通话才算；PAID 不是接通状态，0 秒空单也会计入）, "order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')（排除 REFERRAL_BONUS / UNRECOGNIZED 等非通话值；表注释说部分分区会出现）"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

兄弟指标：通话收入 = sum(amount)（同样先过滤 status='PAID'）， 通话总时长分钟 = sum(if(status = 'PAID', call_duration, 0)) / 60， 真正接通的通话数 = sum(if(status = 'PAID' AND call_duration > 0, 1, 0))。

#### 上游

社交域通话订单明细，一条通话订单一行。

#### 参考 SQL

```sql
select sum(if(status = 'PAID', 1, 0)) AS call_orders
from sitindw.dwd_social_call_di
where {partition}
  and status = 'PAID'
  and order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
```

#### 坑

- 必须过滤 status = 'PAID'。**PAID 是结算状态，不是接通状态**：20261027 实测 5,295 笔 PAID 里有 2,247 笔（42.4%）`call_duration = 0`。不过滤会把 INIT（未接通）和 MISS_CALL（漏接）算进来。
- 要看真正接通的通话数，用 `sum(if(status = 'PAID' AND call_duration > 0, 1, 0))`，不要用本卡片的订单数。
- order_type 含 MOCK_VIDEO（模拟/数字人）和 VOICE_CALL（真人语音）；只看真人**视频**过滤 VIDEO_CALL，真人通话（视频+语音）用 `order_type IN ('VIDEO_CALL','VOICE_CALL')`。
- 只看收费用量时段的话，还要注意免费额度内 amount 为 0 但订单仍是 PAID。

### call_payers 通话付费用户数

```yaml
metric: call_payers
aliases: [通话付费用户数, 通话付费人数, 通话付费用户]
domain: sitin
definition: 当日有已结算（PAID）通话订单的男方用户去重数（含 0 秒空单；不要求 amount > 0）
source_table: sitindw.dwd_social_call_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'count(distinct if(status = ''PAID'', male_user_id, null)) AS call_payers'}
entity_columns:
- {name: app_name, desc: 产品名称（男方用户所属产品）}
- {name: order_type, desc: 通话类型：VIDEO_CALL 真人视频，VOICE_CALL 真人语音，MOCK_VIDEO 模拟或数字人；REFERRAL_BONUS / UNRECOGNIZED 是非通话值}
required_filters: [status = 'PAID'（只有已结算（PAID）的通话才算；含 0 秒空单/0 金额订单）, "order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')（排除 REFERRAL_BONUS / UNRECOGNIZED 等非通话值）"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

用 male_user_id 而不是 female_user_id——男方是付费方， 这张表按男方归属产品（app_name 也是男方的）。
兄弟表达：有收入通话用户数 = count(distinct if(status = 'PAID' AND amount > 0, male_user_id, null))。

#### 上游

社交域通话订单明细，一条通话订单一行；付费方是男方（male_user_id）。

#### 参考 SQL

```sql
select count(distinct if(status = 'PAID', male_user_id, null)) AS call_payers
from sitindw.dwd_social_call_di
where {partition}
  and status = 'PAID'
  and order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
```

#### 坑

- 必须过滤 status = 'PAID'。PAID 是结算状态，不是接通状态；0 秒空单也会计入。
- 一个用户一天可以有多笔订单，所以是 count(distinct) 不是 count。
- 本卡片的「付费」按 PAID 订单定义，**不等于 amount > 0**：20261027 实测 2,406 个 PAID 男方用户中只有 945 个 amount > 0。只看有收入用户用上面的「有收入通话用户数」表达。
- 按 `order_type` 拆时，一个用户可能同时有 VIDEO_CALL 和 MOCK_VIDEO，两组人数之和会大于总数；`app_name` 是用户归属，不会。
- 这是**通话场景**的付费用户数，比支付口径的 pay_uv 小得多——只有有已结算订单的男方才算。两者不可互相验证。

### call_revenue 通话收入

```yaml
metric: call_revenue
aliases: [通话收入, 通话金额, 通话流水, 女方收入, 通话付费金额, 通话收益, 通话营收, 通话营收额, 通话总营收, 妹子挣的, 通话付费]
domain: sitin
definition: 当日已结算（PAID）的通话中，女方获得的总收入（美元；0 秒空单/免费额度金额为 0）
source_table: sitindw.dwd_social_call_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(amount) AS call_revenue}
entity_columns:
- {name: app_name, desc: 产品名称（男方用户所属产品，由 dim_pub_app_df 映射）}
- {name: order_type, desc: 通话类型：VIDEO_CALL 真人视频，VOICE_CALL 真人语音，MOCK_VIDEO 模拟或数字人；REFERRAL_BONUS / UNRECOGNIZED 是非通话值}
- {name: call_order_rank, desc: 下单时女方视频质量等级快照，0-5}
required_filters: [status = 'PAID'（只有已结算（PAID）的通话产生收入；INIT 未接通、MISS_CALL 漏接的 amount 都是 0；0 秒空单金额为 0）, "order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')（排除 REFERRAL_BONUS / UNRECOGNIZED 等非通话值）"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

同一张卡片上的兄弟表达：已结算订单数 = sum(if(status = 'PAID', 1, 0))， 通话总时长分钟 = sum(if(status = 'PAID', call_duration, 0)) / 60， 付费用户数 = count(distinct if(status = 'PAID', male_user_id, null))， 真正接通的通话数 = sum(if(status = 'PAID' AND call_duration > 0, 1, 0))。
按通话类型拆：order_type = 'VIDEO_CALL' 真人视频 / 'VOICE_CALL' 真人语音 / 'MOCK_VIDEO' 模拟或数字人视频。

#### 上游

社交域通话订单明细，一条通话订单一行。amount 为女方实际收入， 约等于 price（每分钟单价）乘以扣除免费额度后的计费分钟数；免费窗口内为 0。
ETL 原话：「amount = 0 的免费通话仍保留，收入口径由下游按 order_type/status/amount 筛选」—— 底表不做筛选，过滤条件必须由取数侧自己加。

#### 参考 SQL

```sql
select sum(amount) AS call_revenue
from sitindw.dwd_social_call_di
where {partition}
  and status = 'PAID'
  and order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
```

#### 坑

- 必须过滤 status = 'PAID'。**PAID 是结算状态，不是接通状态**：20261027 实测 5,295 笔 PAID 中 2,247 笔为 0 秒、3,861 笔 amount = 0；`sum(amount)` 仍正确，但不能拿订单数当计费通话数。
- 不过滤 status 虽然金额仍是 0，但用它统计通话数会把 INIT（未接通）和 MISS_CALL（漏接）算进来，虚高。
- amount 是女方收入，不是男方支付金额——两者因平台抽成不同而不相等，别人为它们应该对得上。
- order_type 含 MOCK_VIDEO（模拟/数字人通话）和 VOICE_CALL（真人语音）。只看真人**视频**必须过滤 `VIDEO_CALL`；真人通话（视频+语音）用 `order_type IN ('VIDEO_CALL','VOICE_CALL')`。
- app_name 是**男方**用户所属产品。按产品拆分时口径是「男方归属的产品」。
- 分区时区按美东（依据：同域结算表注释明确写美东），ETL 未对该表做时区换算，待 owner 确认。

### swipe_count 划卡次数

```yaml
metric: swipe_count
aliases: [划卡次数, 划卡数, 划卡量, 卡片滑动数, 刷卡次数, 男方划卡量]
domain: sitin
definition: 当日男方划卡总次数（一条划卡记录一次，含右滑与左滑）
source_table: sitindw.dwd_social_swipe_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS swipe_count}
entity_columns:
- {name: app_name, desc: 男方所属产品名称（由 dim_pub_app_df 映射，未命中为 unknown）}
- {name: target_type, desc: 目标类型：female_user 真人女、dh_card 数字人}
- {name: card_type, desc: 卡片类型：online_real 在线真人、offline_real 离线真人、dh 数字人}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

一条划卡记录一行，`count(1)` 就是次数。
兄弟表达：右滑次数 = sum(if(is_like = true, 1, 0))、左滑次数 = sum(if(is_like = false, 1, 0))、划卡人数 = count(distinct male_user_id)、平均浏览时长（秒）= avg(view_duration)。

#### 上游

PG `strategy_feature.male_swipe_record` 实时同步，追加型、不去重不过滤；`pt` = `swipe_time` 的美东业务日，晚到记录会落回历史分区。
App 归属由 `male_user_id` 左连接 userinfo 再经 `dim_pub_app_df` 映射。

#### 参考 SQL

```sql
select count(1) AS swipe_count
from sitindw.dwd_social_swipe_di
where {partition}
```

#### 坑

- `is_like` 是 **BOOLEAN** 类型，别写成 `is_like = 'true'`
- `target_type = 'dh_card'` 是数字人卡片（占划卡量一半左右），只看真人流量必须排除
- 平均浏览时长要先过滤掉异常值：实测有整秒毫秒混用的历史记录，直接 avg 会被长尾拉偏
- 左连接 userinfo，关联不上的记录**保留**并标 `unknown`，所以各 App 划卡数之和等于总数

### swipe_like_rate 右滑率

```yaml
metric: swipe_like_rate
aliases: [右滑率, 喜欢率, 划卡右滑率, 右滑占比, 喜欢比例, 卡片喜欢率]
domain: sitin
definition: 当日男方右滑（喜欢）次数占划卡总次数的比例
source_table: sitindw.dwd_social_swipe_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(if(is_like = true, 1, 0)) / count(1)", is_ratio: true}
entity_columns:
- {name: app_name, desc: 男方所属产品名称（由 dim_pub_app_df 映射，未命中为 unknown）}
- {name: target_type, desc: 目标类型：female_user 真人女、dh_card 数字人}
- {name: card_type, desc: 卡片类型：online_real 在线真人、offline_real 离线真人、dh 数字人}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

分子 `sum(if(is_like = true, 1, 0))`、分母 `count(1)`，都在同一张表里，按天算。
兄弟表达：右滑次数 = 分子本身、划卡次数 = 分母本身（见 swipe_count）。
按天/维度汇总时要用 `sum(右滑) / sum(划卡)` 重算，不能把每天的比率平均。

#### 上游

同 swipe_count：PG 划卡记录实时同步，`pt` = 划卡时间美东业务日。

#### 参考 SQL

```sql
select sum(if(is_like = true, 1, 0)) / count(1) AS swipe_like_rate
from sitindw.dwd_social_swipe_di
where {partition}
```

#### 坑

- **数字人卡片的右滑率明显高于真人**（实测 dh 约 36%、female_user 约 26%），混在一起看会以为整体口味变了——按 `target_type` 拆开看
- 分母为 0 时结果是 NULL，不是 0
- 这是行为比率，不是匹配率：右滑不代表对方也右滑，匹配在 `dwd_social_user_swipe_di` 的 `match_status`

### swipe_match_count 划卡匹配数

```yaml
metric: swipe_match_count
aliases: [划卡匹配数, 匹配数, 匹配成功数, 配对数量, Dora匹配数]
domain: sitin
definition: 当日完成匹配的划卡记录数（match_status 为 INSTANT 或 DELAYED）
source_table: sitindw.dwd_social_user_swipe_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(if(match_status in (1, 2), 1, 0)) AS swipe_match_count"}
entity_columns:
- {name: target_type, desc: 目标类型：pwa 真人女、dh 数字人}
- {name: card_type, desc: 卡片类型：online_real / offline_real 等}
- {name: match_status, desc: 匹配状态：0 NONE 未匹配、1 INSTANT 即时、2 DELAYED 延迟}
required_filters: []
refresh: 每 5 分钟增量产出
owner: 待口径 owner 确认
```

#### 口径

`match_status`：0 = 未匹配、1 = 即时匹配、2 = 延迟匹配。匹配数取 1 与 2 两类。
兄弟表达：划卡次数 = count(1)、右滑次数 = sum(if(swipe_action = 1, 1, 0))、左滑次数 = sum(if(swipe_action = 2, 1, 0))、即时匹配 = sum(if(match_status = 1, 1, 0))。

#### 上游

Dora 划卡历史（PG `user_swipe_history`），5 分钟增量刷新，按 `swiped_at` 的美东业务日落 pt；`DELAYED` 匹配可能晚几十天才回写，所以旧分区的匹配数还会涨。

#### 参考 SQL

```sql
select sum(if(match_status in (1, 2), 1, 0)) AS swipe_match_count
from sitindw.dwd_social_user_swipe_di
where {partition}
```

#### 坑

- **匹配会晚到**：`DELAYED` 可延迟数十天，看近几天的匹配数会偏低，且历史分会追涨——不要拿今天查的数当最终值
- `swipe_action` 是 1 右滑 / 2 左滑，和布尔型 `is_like`（另一张表）编码不同，别混用
- 实测存在左滑（`swipe_action = 2`）却已匹配的记录，说明源侧匹配与划卡不是严格因果，按「右滑才可能匹配」去校验会报错
- 这张表是 Dora（pwa/dh 目标），与 `dwd_social_swipe_di`（strategy 库的男方划卡）**不是同一份数据**，两边笔数对不上是正常的

### online_duration 素人在线时长

```yaml
metric: online_duration
aliases: [在线时长, 素人在线时长, 在线会话时长, 设备在线时长, 在线时间]
domain: sitin
definition: 当日开始的已闭合设备在线会话总时长（秒，按会话开始日归集）
source_table: sitindw.dwd_social_online_session_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(online_duration) AS online_duration}
entity_columns:
- {name: platform, desc: 平台名称：IG（源 IG/INSTAGRAM 合并）、SNAPCHAT 等，空值为 unknown}
required_filters: []
refresh: 每日产出 T-1（回看 5 天）
owner: 待口径 owner 确认
```

#### 口径

一条已闭合会话一行，`online_duration` 为秒（= disconnect_time - connect_time）。
兄弟表达：在线时长（小时）= sum(online_duration) / 3600、会话数 = count(1)、在线人数 = count(distinct user_id)、人均时长 = sum(online_duration) / count(distinct user_id)。

#### 上游

Social Proxy 的 `sp_v3_online_session` 实时同步，**设备 WS 断开时才落一行**；`pt` 取会话开始日（美东），每日回看 bizdate-4 ~ bizdate 覆盖迟到落库。

#### 参考 SQL

```sql
select sum(online_duration) AS online_duration
from sitindw.dwd_social_online_session_di
where {partition}
```

#### 坑

- **只含已闭合会话**：仍在线的会话在 Redis 里、不落表，所以「今天在线时长」在当天是不完整的
- 同一用户同平台可能因重连/多设备产生**重叠会话**，按会话求和会重复计时长；要人均时长先去重
- `pt` 是会话开始日，跨零点的会话整段时长都算在开始那天
- 这张表没有 App 归属维度（不关联 userinfo），要按产品拆必须自行 join

### coin_consume 金币消耗量

```yaml
metric: coin_consume
aliases: [金币消耗, 金币消耗量, 金币支出, 消币量, 金币花费]
domain: sitin
definition: 当日金币减少类流水的金币数量合计（正数）
source_table: sitindw.dwd_currency_flow_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(if(op_type = 2, coin_value, 0)) AS coin_consume"}
entity_columns:
- {name: type, desc: 货币变更类型：USER_MESSAGE_TEXT 文字消息、USER_MESSAGE_VIDEO 视频消息、SEND_GIFT 送礼、BUY_COIN 购买金币、STREAK_CHECKIN 连续签到、USER_SUB 订阅、REFUND 退款}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

`op_type`：1 = 增加、2 = 减少；`coin_value` 恒为正数，方向看 `op_type`——求和前必须按方向筛，直接 `sum(coin_value)` 得到的是「变动总量」，不是消耗量。
兄弟表达：金币发放量 = sum(if(op_type = 1, coin_value, 0))、金币净变动 = sum(if(op_type = 2, -coin_value, coin_value))、购买金币数 = sum(if(type = 'USER_COIN_CHANGE_TYPE_BUY_COIN', coin_value, 0))。

#### 上游

金币账本流水（PG 货币流水表）落 DWD，一条变动一行；`pt` = 源日期，`created_at` **未做时区转换**（源值直出）。

#### 参考 SQL

```sql
select sum(if(op_type = 2, coin_value, 0)) AS coin_consume
from sitindw.dwd_currency_flow_di
where {partition}
```

#### 坑

- **`coin_value` 是正数**，光看它分不出收支；漏了 `op_type` 会算出「消耗 + 发放」，而且是虚高的
- 实测消耗结构极度集中：文字消息消耗占九成以上（实测单日 36.5 万笔 vs 视频消息 0.29 万笔），按类型拆才能看出变化
- `created_at` 没做时区转换，跨时区核对时按 pt 而不是按时间戳边界
- 金币流水与美元余额流水（`dwd_trade_pwa_balance_change_di`）是两套账，不能互相换算

## 消息域

消息中心全量明细与日报汇总。`dwd_social_message_di` 一条消息一行；`dws_sitin_message_di` 一个消息单元（多气泡合并）一行，并带 checker 判灯结果。

### message_count 消息条数

```yaml
metric: message_count
aliases: [消息条数, 消息量, 发消息数, 消息总数, 聊天消息数]
domain: sitin
definition: 当日发送的消息条数（一条消息一行，含入站/出站、真人女/真人男/DH/unknown、文本/图片/语音等全部内容类型）
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_count}
entity_columns:
- {name: from_role, desc: 发送方角色：real_male 真人男 / female_host 真人女 / dh 数字人 / unknown}
- {name: from_gender, desc: 发送方性别（发送日快照）：male / female / non_binary / unknown}
- {name: from_app_name, desc: 发送方所属产品名称（发送日快照）；无匹配为 unknown}
- {name: content_type, desc: 内容类型：text / image / voice / video / custom / gift / other}
- {name: source_platform, desc: 消息发送端：iOS / Android / iPad / Web / RESTAPI（服务端代发）}
- {name: channel, desc: 渠道，当前只有 tim}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

底表是消息中心明细，`message_id` 全局唯一、一条消息一行，所以 `count(1)` 就是消息条数。
兄弟表达：发消息用户数 = `count(distinct from_user_id)`（message_uv）；按发送方角色拆 = `from_role`；按内容拆 = `content_type`。

#### 上游

来源 `dwd_social_message_di`：aichat-msgcenter 消息主表 PG `message_center.message` 的贴源实时表，按发送日（`sent_at`）美东业务日分区。
每日重写最近 8 天分区，不回填超过 7 天的晚到消息。

#### 参考 SQL

```sql
select count(1) AS message_count
from sitindw.dwd_social_message_di
where {partition}
```

#### 坑

- **一条消息 ≠ 一个消息单元**：本卡片按 `dwd_social_message_di` 的原始消息计数；`dws_sitin_message_di` 把多气泡回复合并成一个消息单元，`count(1)` 是消息单元数，通常比本卡片的消息条数小，按气泡数还原要用 `sum(bubble_cnt)`
- 包含入站、出站、真人、DH 的全部消息；只看真人男/女或只看文本要显式过滤 `from_role` / `content_type`
- `from_app_name` 是**发送方**所属产品（发送日快照），不是接收方；DH 消息通常没有产品归属，落 `unknown`
- `source_platform` 是消息发送端（RESTAPI = 服务端代发），不是用户客户端的平台；代发链路占比高，别拿它当用户设备分布
- 数据从 20260901 起；分区 `pt` = 发送时刻的美东日期，不是落库日期
- `dws_sitin_message_di` 的分区按**首条气泡 created_at** 落（本表按 `send_time` 落），同日对比会有少量边界差；跨表对账要按 `message_id` 关联，不要直接比日汇总

### message_uv 发消息用户数

```yaml
metric: message_uv
aliases: [发消息用户数, 发消息人数, 消息用户数, 聊天用户数, 发消息去重人数]
domain: sitin
definition: 当日发送过消息的去重用户数（按消息发送方 from_user_id 去重，含全部发送方角色：真人女 / 真人男 / DH / unknown）
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(distinct from_user_id) AS message_uv}
entity_columns:
- {name: from_role, desc: 发送方角色：real_male / female_host / dh / unknown}
- {name: from_gender, desc: 发送方性别（发送日快照）}
- {name: from_app_name, desc: 发送方所属产品名称（发送日快照）}
- {name: source_platform, desc: 消息发送端：iOS / Android / iPad / Web / RESTAPI}
- {name: channel, desc: 渠道，当前只有 tim}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

同一发送方当天发多条消息只算一个。要看真人男用户，加 `from_role = 'real_male'`；要看真人女，加 `from_role = 'female_host'`。
兄弟表达：消息条数 = `count(1)`（message_count），人均消息条数 = `count(1) / count(distinct from_user_id)`。

#### 上游

同 message_count：`dwd_social_message_di` 按发送日美东分区，一条消息一行。

#### 参考 SQL

```sql
select count(distinct from_user_id) AS message_uv
from sitindw.dwd_social_message_di
where {partition}
```

#### 坑

- **含 DH/数字人**：`from_role = 'dh'` 的发送方也会计入；只统计真人要显式过滤，否则「发消息用户数」会被数字人账号放大
- 不是 DAU：只统计当天**发过消息**的用户，没发消息但登录/浏览的用户不算；日活看 dau
- `from_app_name` 是**发送方的用户 App 归属**（发送日快照，一个用户当天只归一个 App），不是消息发送端；按 `from_app_name` 拆不会重复计数。消息发送端看 `source_platform`（iOS / Android / iPad / Web / RESTAPI），它才是每条消息的端
- 按 `source_platform` 拆时，一个用户可能从多个端发消息，各组人数之和会大于总数；`from_app_name` / `from_gender` 是用户归属，不会重复；`from_role` 通常一用户一角色，但以实际数据为准
- 数据从 20260901 起；`pt` 是发送日，不是落库日

### multi_bubble_rate 多气泡占比

```yaml
metric: multi_bubble_rate
aliases: [多气泡占比, 多气泡率, 多气泡消息占比, 气泡合并率]
domain: sitin
definition: 当日消息单元中，由 2 条及以上气泡合并的多气泡单元占比（按消息单元计数，不按气泡条数）
source_table: sitindw.dws_sitin_message_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'sum(if(bubble_cnt >= 2, 1, 0)) / count(1) AS multi_bubble_rate'}
entity_columns:
- {name: sender_role, desc: 发件人身份：real_male / female_host / dh / unknown}
- {name: content_type, desc: 归一化内容类型：1 文本 / 2 图片 / 3 语音 / 4 视频预留 / 5 自定义 / 6 礼物 / 99 其它}
- {name: source_platform, desc: TIM OptPlatform：RESTAPI / Android / iOS / Web / iPad}
- {name: strategy, desc: 消息策略标签：normal_reply / male_dh_reply / timed_followup_* / chase_followup / pity_random* / greeting / manual_human 等}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

`dws_sitin_message_di` 一行 = 一个消息单元：出站多气泡回复按 `out_idem_key` 的前缀和组 id 合并，入站/直发消息 1:1 透传。
多气泡单元 = `bubble_cnt >= 2`；分母是全部消息单元，所以这个比率的分母不是消息条数。
兄弟表达：消息条数 = `sum(bubble_cnt)`；消息单元数 = `count(1)`；多气泡单元数 = `sum(if(bubble_cnt >= 2, 1, 0))`。

#### 上游

`dwd_sitin_message_hi`（美东小时分区）按 `created_at` 的美东业务日聚合；`content` / `transcript` 多气泡时按气泡序用单个空格合并，单气泡原样返回、组内全空保持 NULL；其余字段取首条气泡，`is_last_seg` 取最后一条气泡。
多气泡只发生在出站代发（`task-reply` / `auto-send` / `male-dh-reply` 三类前缀），入站消息恒为单气泡。

#### 参考 SQL

```sql
select sum(if(bubble_cnt >= 2, 1, 0)) / count(1) AS multi_bubble_rate
from sitindw.dws_sitin_message_di
where {partition}
```

#### 坑

- **分母是消息单元，不是气泡条数**：直接拿 `count(1)` 当消息条数会少算多气泡里的后续气泡；要消息条数用 `sum(bubble_cnt)`
- 入站消息和人工直发消息恒为单气泡（`bubble_cnt = 1`），所以这个比率天然只反映**出站代发**的多气泡行为
- 同一组多气泡的 `content` 是合并后的整段文本；按 `content` 去重/匹配会把整组当成一条
- 分组字段取首条气泡：组内 `sender_role` / `content_type` / `strategy` 实测 0 组不一致，但 `dedup_key` / `message_id` / `out_idem_key` 组内每条都不同，要明细用对应的 `*_list`
- 按 `sender_role` / `content_type` / `source_platform` / `strategy` 拆时，子组占比不能直接平均；整体或多组汇总要用 `sum(多气泡单元) / sum(消息单元)` 重算
- 分区按**首条气泡 `created_at`** 的美东业务日落，不是 `send_time`；跨日组只落在首条气泡那一天（源窗口两端各留 1 天余量）
- `dws_sitin_message_di` 当前分区从 20261014 起（实测 20261014~20261027）；更早日期查不到，不是 0
- `dws_sitin_message_di` 没有 `app_name`；`source_app` 是 App 枚举码（0 = unknown），不能直接当产品名，按产品拆需先确认它与 `dim_pub_app_df.app_id` 的映射

### green_light_rate 绿灯率

```yaml
metric: green_light_rate
aliases: [绿灯率, 真实绿灯率, 判绿率, 消息绿灯占比]
domain: sitin
definition: 当日进入 checker 判分的消息中，真实灯（real_light）为 G 的占比；只统计 is_judged = TRUE 的入站男方真人消息
source_table: sitindw.dws_sitin_message_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'sum(if(real_light = ''G'', 1, 0)) / count(1) AS green_light_rate'}
entity_columns:
- {name: content_type, desc: 归一化内容类型：1 文本 / 2 图片 / 3 语音 / 4 视频预留 / 5 自定义 / 6 礼物 / 99 其它}
- {name: source_platform, desc: TIM OptPlatform：RESTAPI / Android / iOS / Web / iPad}
required_filters: [is_judged = TRUE（只算进过判分的消息；未判分的消息不是绿，不能进分母）]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

分母 = `is_judged = TRUE` 的消息单元数；分子 = 其中 `real_light = 'G'` 的数量。
`real_light` 是 checker 决策表折算出的**真实灯**，不是模型原始判分 `raw`；两者不一致是预期行为（决策表可能比模型严）。
兄弟表达：黄灯数 = `sum(if(real_light = 'Y', 1, 0))`，红灯数 = `sum(if(real_light = 'R', 1, 0))`，判分消息数 = `count(1)`（在 `is_judged = TRUE` 下）。

#### 上游

`dws_sitin_message_di` 左关联 `checker.risk_eval` 的 model 行（`verdict_source = model`），按代表消息 `message_id` 关联；人工回退单独聚合，不进 `raw` / `level` / `real_light`。
判分只覆盖入站男方真人消息（`out_idem_key IS NULL` 且 `sender_role = 'real_male'`）；气泡组、女方、DH、出站消息恒为 `is_judged = FALSE`。

#### 参考 SQL

```sql
select sum(if(real_light = 'G', 1, 0)) / count(1) AS green_light_rate
from sitindw.dws_sitin_message_di
where {partition}
  and is_judged = TRUE
```

#### 坑

- **未命中 ≠ 判绿**：`is_judged = FALSE` 是从未进判分，不是绿；把它算进分母会把绿灯率稀释到几个百分点
- `is_judged = TRUE` 但 `real_light IS NULL` 是进了判分但双分缺失、决策表算不出灯（20261027 实测 4,589/33,205 ≈ 13.8%）；这些行在分母里、但不算 G，不能补成 G
- 按 `content_type` / `source_platform` 拆时，子组绿灯率不能直接平均；整体或多组汇总要用 `sum(G) / sum(is_judged)` 重算
- `real_light ≠ raw`：`raw` 是模型原始判分，`real_light` 是决策表折算；用哪个要按业务问题选，不能混
- 人工回退是**事后**事件：分区跑完后才发生的回退不会自动更新，要最新回退信息需重跑该业务日分区
- 判分只覆盖入站男方真人消息；女方/DH/出站消息没有判分，不能用本卡片回答「全部消息的绿灯率」
- 分区按**首条气泡 `created_at`** 的美东业务日落，不是 `send_time`；跨天消息可能落在落库日而非发送日
- `dws_sitin_message_di` 当前分区从 20261014 起（实测 20261014~20261027）；更早日期查不到，不是 0
- `dws_sitin_message_di` 没有 `app_name`；`source_app` 是 App 枚举码（0 = unknown），不能直接当产品名，按产品拆需先确认它与 `dim_pub_app_df.app_id` 的映射

## 用户域

活跃与女端行为。基于用户日快照表，一人一行；恋爱铃和视频通话是**滚动近 7 日**窗口。

### dau 日活

```yaml
metric: dau
aliases: [日活, 日活跃用户数, 活跃用户数, 日活跃用户, 当天活跃用户数]
domain: sitin
definition: 当日 app_launch 的去重用户数（ssid；美国 + 英语，埋点事件地区/语言口径）
source_table: sitindw.dwd_byteplus_event_hi
layer: DWD
partition: {key: pt, format: yyyymmddhh, timezone: America/New_York}
compute: {expression: count(distinct ssid) AS dau}
required_filters:
- 'event = ''app_launch''（BytePlus app_launch 事件；event 列沿用源 event_name）'
- 'log_type = ''launch''（只取启动日志，排除同名服务端事件）'
- 'platform in (''ios'', ''Android'')（只算移动 App 启动；web/wap/h5 不算 DAU/MAU）'
- 'region = ''US''（事件地区=美国；对应正式口径的美国画像）'
- 'language = ''en''（系统语言=英语；对应正式口径的英语画像）'
entity_columns:
- name: app_name
  desc: 应用名（去掉 rangers_1952_ 前缀；埋点表原始命名）
  expression: "regexp_replace(app_name, '^rangers_1952_', '')"
  synonyms: [app, 应用, 产品]
  values: [aif, attune_ios, bala, between, blok, blush_android, buzzme, buzzme_android, calories, central_ios, cloudpost_ios, coterie_ios, dina_ios, doni_android, dora, doraandroid, earning_android, earningai_android, ellie, elowen_ios, elsewhere_ios, ember_android, encore_ios, fav, flicker, flux_android, haven, hazel, howsy_ios, hush_ios, iris_rn_android, joylo_ios, kairo, kira, kira_android, kora, leno_android, liltide_ios, lobby_ios, lovia, lovia_android, luka_android, luma, lumi_rn_android, lynx_ios, meepl, memories_ios, mila_android, minutes_ios, mora, myisland_ios, nabo_ios, nalo_android, naya_android, nico_ios, nina_ios, noches_ios, nooning_ios, nova_ios, ollie_ios, pitch, popmate_ios, prism_ios, pulse_android, pwa_gracechat, quad, rocco_rn_android, romi, romi_android, ruby_android, sitin, social_android, somora, synca_android, tapln, tastetrace_ios, theo, tova_ios, umi_android, vale_ios, vico_android, waffle_android]
- {name: platform, desc: 运行形态：ios / Android / app / web / wap / h5, values: [ios, Android], synonyms: [平台, 系统, 操作系统]}
refresh: 小时级实时产出（pt = 美东事件小时 yyyyMMddHH）
owner: 待口径 owner 确认
```

#### 口径

`dwd_byteplus_event_hi` 一行 = 一条埋点事件，`event='app_launch'` 是该次启动。
当天日活 = 当天所有 app_launch 事件里 `ssid` 的去重数。
用 `ssid`（BytePlus 默认用户统计口径 ID），不是 `session_id`，也不是 `user_id`；
若业务要「登录用户」口径，应改用 `user_unique_id`，那是一个需要 owner 确认的新指标，不能在这里偷换。
这与 BytePlus/DataFinder 的官方定义一致：活跃用户 = 区间内触发有效事件（这里取
`app_launch`、`app_platform=app`）的去重 SSID；SQL 里用 `platform in ('ios','Android')`
落实移动 App 范围，web/wap/h5 不计入。
正式口径再限定美国 + 英语：`region='US' AND language='en'`。
注意事件表的 `region/language` 是事件头地区/系统语言，不等于 dw_bot 使用的用户画像
`last_loc_country_id/last_language`；ODPS 埋点表与 BytePlus OpenAPI 是两套计算源，
人数允许有个位数到 10% 级差异，对外报数时需注明。
dw_bot 的 2026-09-05 校准：API 事件属性 `region=US + language=en` 为 48,180，
API 画像 `last_loc_country_id + last_language` 为 46,361，前者比后者高约 3.9%；
本卡与前者同源，预期比正式画像口径高约 4%。

`pt` 是**小时分区**（美东 `yyyyMMddHH`）。按天查询时，代码把 8 位日边界扩成
`pt >= 'yyyyMMdd00' AND pt <= 'yyyyMMdd23'`；按天分组的表达式是 `substr(pt,1,8)`。

区间查询的语义：
- 「最近 30 天日活」「最近 30 天每天的日活」= 逐日 DAU 序列（30 行）；
- 「最近 30 天月活/活跃用户数」= 这 30 天内有过 app_launch 的去重用户数（区间活跃，30 天即 MAU 口径），交给 `mau`；
- **不是**把每天的 DAU 相加，那会把跨天重复登录的用户重复计数。

#### 参考 SQL

```sql
select count(distinct ssid) AS dau
from sitindw.dwd_byteplus_event_hi
where {partition}
  and event = 'app_launch'
  and log_type = 'launch'
  and platform in ('ios', 'Android')
  and region = 'US'
  and language = 'en'
```

#### 坑

- 这是**埋点事件口径**，不是 `dws_user_active_profile_df` 的「末次活跃日期」口径；
  两者会给出不同的数，不能混用。
- 埋点表从 **2026-09-13** 起才有分区；问更早的日期会明确报「历史起点」而不是返回 0。
- `pt` 是小时分区，不能写 `pt = '20260925'`——小时表里没有 8 位分区。
- 一天完整 = 24 个小时分区都在。末端只产出了部分小时时，代码会回退到最近完整的一天，不会把半天当整天。
- 实时表：昨日/当日数据仍可能小幅回补；需要冻结口径时隔 1~2 个自然日再取。
- `ssid` 是 BytePlus 的默认用户标识；未登录/多设备用户的合并规则由 BytePlus SDK 决定。
- 用户量级的表，别按 `user_id` 拆明细；可按 `app_name`（去掉 `rangers_1952_` 前缀的埋点名）、
  `platform` 两个声明维度看。app 维度只接受埋点表当前存在的名称（YAML 里的 values 快照）；
  名称不在表里的 app 会明确拒绝，不会静默返回 0。

### mau 月活

```yaml
metric: mau
aliases: [月活, 月活跃用户数, 月活用户数, 区间活跃用户数]
domain: sitin
definition: 区间内 app_launch 的去重用户数（ssid；美国 + 英语，自然月/30 天即 MAU，周区间即 WAU）
source_table: sitindw.dwd_byteplus_event_hi
layer: DWD
partition: {key: pt, format: yyyymmddhh, timezone: America/New_York}
compute: {expression: count(distinct ssid) AS mau}
required_filters:
- 'event = ''app_launch''（BytePlus app_launch 事件；event 列沿用源 event_name）'
- 'log_type = ''launch''（只取启动日志，排除同名服务端事件）'
- 'platform in (''ios'', ''Android'')（只算移动 App 启动；web/wap/h5 不算 DAU/MAU）'
- 'region = ''US''（事件地区=美国；对应正式口径的美国画像）'
- 'language = ''en''（系统语言=英语；对应正式口径的英语画像）'
entity_columns:
- name: app_name
  desc: 应用名（去掉 rangers_1952_ 前缀；埋点表原始命名）
  expression: "regexp_replace(app_name, '^rangers_1952_', '')"
  synonyms: [app, 应用, 产品]
  values: [aif, attune_ios, bala, between, blok, blush_android, buzzme, buzzme_android, calories, central_ios, cloudpost_ios, coterie_ios, dina_ios, doni_android, dora, doraandroid, earning_android, earningai_android, ellie, elowen_ios, elsewhere_ios, ember_android, encore_ios, fav, flicker, flux_android, haven, hazel, howsy_ios, hush_ios, iris_rn_android, joylo_ios, kairo, kira, kira_android, kora, leno_android, liltide_ios, lobby_ios, lovia, lovia_android, luka_android, luma, lumi_rn_android, lynx_ios, meepl, memories_ios, mila_android, minutes_ios, mora, myisland_ios, nabo_ios, nalo_android, naya_android, nico_ios, nina_ios, noches_ios, nooning_ios, nova_ios, ollie_ios, pitch, popmate_ios, prism_ios, pulse_android, pwa_gracechat, quad, rocco_rn_android, romi, romi_android, ruby_android, sitin, social_android, somora, synca_android, tapln, tastetrace_ios, theo, tova_ios, umi_android, vale_ios, vico_android, waffle_android]
- {name: platform, desc: 运行形态：ios / Android / app / web / wap / h5, values: [ios, Android], synonyms: [平台, 系统, 操作系统]}
refresh: 小时级实时产出（pt = 美东事件小时 yyyyMMddHH）
owner: 待口径 owner 确认
```

#### 口径

区间内触发过 `app_launch` 的 `ssid` 去重数（美国 + 英语，事件地区/语言口径）。
`pt` 是小时分区，按区间查询时代码扩成 `00~23` 时；一个完整的 30 天窗口即
30 天 MAU，一个自然月即月活。它**不是**每日 DAU 相加：同一个人多天启动只算一次。
按天看 DAU 用 `dau`；按天看月活没有意义，月活是区间去重值。
与 `dau` 相同，事件表 `region/language` 口径比 dw_bot 的画像 US+EN 口径约高 4%，
对外报数需注明。

#### 参考 SQL

```sql
select count(distinct ssid) AS mau
from sitindw.dwd_byteplus_event_hi
where {partition}
  and event = 'app_launch'
  and log_type = 'launch'
  and platform in ('ios', 'Android')
  and region = 'US'
  and language = 'en'
```

#### 坑

- 与 `dau` 共用同一张小时表；区别只是问法与时间窗口：`dau` 是逐日，`mau` 是区间去重。
- 自然月边界按美东时区（pt 的小时分区是美东）；跨月查询会把边界日按小时裁开。
- 不要用它回答「最近 30 天每天日活」——那要 `dau` 并按天分组。

### dau_global 全球日活

```yaml
metric: dau_global
aliases: [全球日活, 全量日活, 不限地区日活, 全球DAU]
domain: sitin
definition: 当日 app_launch 的去重用户数（ssid；全部地区/语言，埋点事件口径）
source_table: sitindw.dwd_byteplus_event_hi
layer: DWD
partition: {key: pt, format: yyyymmddhh, timezone: America/New_York}
compute: {expression: count(distinct ssid) AS dau_global}
required_filters:
- 'event = ''app_launch''（BytePlus app_launch 事件；event 列沿用源 event_name）'
- 'log_type = ''launch''（只取启动日志，排除同名服务端事件）'
- 'platform in (''ios'', ''Android'')（只算移动 App 启动；web/wap/h5 不算 DAU/MAU）'
entity_columns:
- name: app_name
  desc: 应用名（去掉 rangers_1952_ 前缀；埋点表原始命名）
  expression: "regexp_replace(app_name, '^rangers_1952_', '')"
  synonyms: [app, 应用, 产品]
  values: [aif, attune_ios, bala, between, blok, blush_android, buzzme, buzzme_android, calories, central_ios, cloudpost_ios, coterie_ios, dina_ios, doni_android, dora, doraandroid, earning_android, earningai_android, ellie, elowen_ios, elsewhere_ios, ember_android, encore_ios, fav, flicker, flux_android, haven, hazel, howsy_ios, hush_ios, iris_rn_android, joylo_ios, kairo, kira, kira_android, kora, leno_android, liltide_ios, lobby_ios, lovia, lovia_android, luka_android, luma, lumi_rn_android, lynx_ios, meepl, memories_ios, mila_android, minutes_ios, mora, myisland_ios, nabo_ios, nalo_android, naya_android, nico_ios, nina_ios, noches_ios, nooning_ios, nova_ios, ollie_ios, pitch, popmate_ios, prism_ios, pulse_android, pwa_gracechat, quad, rocco_rn_android, romi, romi_android, ruby_android, sitin, social_android, somora, synca_android, tapln, tastetrace_ios, theo, tova_ios, umi_android, vale_ios, vico_android, waffle_android]
- {name: platform, desc: 运行形态：ios / Android / app / web / wap / h5, values: [ios, Android], synonyms: [平台, 系统, 操作系统]}
refresh: 小时级实时产出（pt = 美东事件小时 yyyyMMddHH）
owner: 待口径 owner 确认
```

#### 口径

与 `dau` 同一张小时表、同一组事件/平台过滤，但**不限制国家语言**。
正式「日活」是 `dau`（美国+英语）；本卡是全量核对口径，二者人数不同，不能混用。
区间查询同样默认展开成逐日序列。

#### 参考 SQL

```sql
select count(distinct ssid) AS dau_global
from sitindw.dwd_byteplus_event_hi
where {partition}
  and event = 'app_launch'
  and log_type = 'launch'
  and platform in ('ios', 'Android')
```

#### 坑

- 全量口径只用于核对；对外报「日活」默认用 `dau` 的美国+英语口径。
- 小时分区完整性、实时回补、app 维度 values 快照与 `dau` 相同。

### mau_global 全球月活

```yaml
metric: mau_global
aliases: [全球月活, 全量月活, 不限地区月活, 全球MAU]
domain: sitin
definition: 区间内 app_launch 的去重用户数（ssid；全部地区/语言，埋点事件口径）
source_table: sitindw.dwd_byteplus_event_hi
layer: DWD
partition: {key: pt, format: yyyymmddhh, timezone: America/New_York}
compute: {expression: count(distinct ssid) AS mau_global}
required_filters:
- 'event = ''app_launch''（BytePlus app_launch 事件；event 列沿用源 event_name）'
- 'log_type = ''launch''（只取启动日志，排除同名服务端事件）'
- 'platform in (''ios'', ''Android'')（只算移动 App 启动；web/wap/h5 不算 DAU/MAU）'
entity_columns:
- name: app_name
  desc: 应用名（去掉 rangers_1952_ 前缀；埋点表原始命名）
  expression: "regexp_replace(app_name, '^rangers_1952_', '')"
  synonyms: [app, 应用, 产品]
  values: [aif, attune_ios, bala, between, blok, blush_android, buzzme, buzzme_android, calories, central_ios, cloudpost_ios, coterie_ios, dina_ios, doni_android, dora, doraandroid, earning_android, earningai_android, ellie, elowen_ios, elsewhere_ios, ember_android, encore_ios, fav, flicker, flux_android, haven, hazel, howsy_ios, hush_ios, iris_rn_android, joylo_ios, kairo, kira, kira_android, kora, leno_android, liltide_ios, lobby_ios, lovia, lovia_android, luka_android, luma, lumi_rn_android, lynx_ios, meepl, memories_ios, mila_android, minutes_ios, mora, myisland_ios, nabo_ios, nalo_android, naya_android, nico_ios, nina_ios, noches_ios, nooning_ios, nova_ios, ollie_ios, pitch, popmate_ios, prism_ios, pulse_android, pwa_gracechat, quad, rocco_rn_android, romi, romi_android, ruby_android, sitin, social_android, somora, synca_android, tapln, tastetrace_ios, theo, tova_ios, umi_android, vale_ios, vico_android, waffle_android]
- {name: platform, desc: 运行形态：ios / Android / app / web / wap / h5, values: [ios, Android], synonyms: [平台, 系统, 操作系统]}
refresh: 小时级实时产出（pt = 美东事件小时 yyyyMMddHH）
owner: 待口径 owner 确认
```

#### 口径

与 `mau` 同一张小时表、同一组事件/平台过滤，但**不限制国家语言**。
正式月活是 `mau`（美国+英语）；本卡是全量核对口径。

#### 参考 SQL

```sql
select count(distinct ssid) AS mau_global
from sitindw.dwd_byteplus_event_hi
where {partition}
  and event = 'app_launch'
  and log_type = 'launch'
  and platform in ('ios', 'Android')
```

#### 坑

- 全量口径只用于核对；对外报「月活」默认用 `mau` 的美国+英语口径。
- 与 `mau` 一样是区间去重，不是每日相加。

### video_ring_ctr 恋爱铃CTR

```yaml
metric: video_ring_ctr
aliases: [恋爱铃CTR, 恋爱铃点击率, 恋爱铃曝光点击率]
domain: sitin
definition: 近 7 日恋爱铃点击次数 / 曝光次数（女端）
source_table: sitindw.dws_user_active_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'sum(video_ring_click_count) / nullif(sum(video_ring_exposure_count), 0) AS video_ring_ctr'}
rolling_window: true
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

**必须用 sum(点击) / sum(曝光) 重算，不能 avg(video_ring_ctr)。
** 底表每行是"某个用户近 7 日的值"，各行曝光量差好几个数量级， 直接平均会被只有几次曝光的长尾用户带偏（和 ug_roas 不能 avg(roas) 是同一个坑）。
nullif 用来避免除零，无人曝光时返回 NULL 而不是报错。
同一张卡片上的兄弟表达：曝光总量 = sum(video_ring_exposure_count)， 点击总量 = sum(video_ring_click_count)。

#### 上游

来自 PG 侧的每日监控表（ods_prod_pg_alert_db_monitor_pwa_daily_data_rt）近 7 日窗口， 按 user_id 汇总后左关联到用户快照上。
**窗口是表自带的**——每行代表"近 7 日"， 不是当天，所以本指标天然是滚动 7 日的口径。

#### 参考 SQL

```sql
select sum(video_ring_click_count) / nullif(sum(video_ring_exposure_count), 0) AS video_ring_ctr
from sitindw.dws_user_active_profile_df
where {partition}
```

#### 坑

- **这是滚动近 7 日的口径，不是当天。** 换分区只能挪动窗口的右端，拿不到单日 CTR——要单日得回到埋点表
- **不能跨天求和**：每个分区都是近 7 日滚动窗口，跨天 `sum` 会把同一批曝光重复计入；看趋势要按天分组，或一次只问一天
- **只统计女端**。男端的恋爱铃曝光点击不在这个字段里
- 分母是曝光**次数**不是曝光人数，所以这个 CTR 是次数口径，和「曝光UV 里多少人点了」不是一回事
- 底表带一列算好的 video_ring_ctr，那是**行级值**，只能看单个用户，聚合时必须重算
- 曝光为 0 时返回 NULL——没有曝光就没有点击率可言，不是 0
- 本表没有 `app_name` / 渠道 / 性别等业务维度，只能看整体；时间粒度由 `pt` 自动算，不要把 `last_visit_date` 当维度

### video_connect_rate 视频接通率

```yaml
metric: video_connect_rate
aliases: [视频接通率, 视频通话接通率, 视频通话成功率]
domain: sitin
definition: 近 7 日视频通话接通次数 / 收到视频来电次数（女端）
source_table: sitindw.dws_user_active_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'sum(video_connect_succ_cnt) / nullif(sum(video_connect_recieve_cnt), 0) AS video_connect_rate'}
rolling_window: true
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

两个分量的定义在上游 ETL 里写死了，取数侧不要再改： 收到来电 = 非 FEMALE_BUSY 且非 CALL_BACK（回拨不算新来电）；
接通 = 在收到来电的基础上再加 call_duration > 0。 所以"没接通"里包含女方忙、用户回拨、接通了但时长为 0 这几种情况。
同卡片的兄弟表达：通话总时长 = sum(video_connect_call_duration)， 平均时长 = sum(时长) / sum(接通次数)（**不能 avg(avg_video_connect_call_duration)**，同样的行级陷阱）。

#### 上游

来自 PG 侧通话订单表（ods_prod_pg_dora_archat_user_call_order_rt）近 7 日窗口， 按 female_user_id 汇总后左关联到用户快照。
**窗口是表自带的**，天然是滚动 7 日口径。

#### 参考 SQL

```sql
select sum(video_connect_succ_cnt) / nullif(sum(video_connect_recieve_cnt), 0) AS video_connect_rate
from sitindw.dws_user_active_profile_df
where {partition}
```

#### 坑

- **这是滚动近 7 日的口径，不是当天**——换分区只是挪窗口右端
- **不能跨天求和**：每个分区都是近 7 日滚动窗口，跨天 `sum` 会把同一批通话重复计入；看趋势要按天分组，或一次只问一天
- **只统计女端**（female_user_id 维度）
- 接通的定义是「非忙线、非回拨、时长 > 0」，其中时长还要求 < 10000 秒（异常值不计入时长）。这三个条件改一个，比率就变，不要自己加过滤条件
- 收到来电次数为 0 时返回 NULL，不是 0
- 和 dwd_social_call_di 的通话订单不是一套：那张是交易域的订单明细（有金额），这张是 PG 侧的呼叫行为统计，同一时段两边对不上是正常的，别互相验证
- 本表没有 `app_name` / 渠道 / 性别等业务维度，只能看整体；时间粒度由 `pt` 自动算，不要把 `last_visit_date` 当维度

### female_reply_rate 女方消息回复率

```yaml
metric: female_reply_rate
aliases: [女方回复率, 女端回复率, 消息回复率, 女号回复率, 女方消息回复率]
domain: sitin
definition: 近 7 天女端收到的黄/红/探针/社交消息中，「有回复且探针未超时」的消息占比（探针超时即使后来打了字也算未回复）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'sum(replied_msg_cnt) / nullif(sum(recieve_msg_cnt), 0) AS female_reply_rate'}
rolling_window: true
required_filters: []
refresh: 每小时重算（覆盖 bizdate 分区）
owner: 待口径 owner 确认
```

#### 口径

底表一行 = 一个女端用户，`recieve_msg_cnt` / `replied_msg_cnt` 是每行用户近 7 天的滚动计数；聚合时必须 `sum(分子) / sum(分母)`，不能 `avg(行级回复率)`。
`replied_msg_cnt` 的「已回复」由业务 2026-10-26 定：文字回复 / 红黄回复 / 探针回复三者之一；**探针任务超时未处理算未回复**，即使她后来打了字。
兄弟表达：收到消息数 = `sum(recieve_msg_cnt)`，回复消息数 = `sum(replied_msg_cnt)`。

#### 上游

`dws_female_profile_df` 的女端用户池来自 `dws_user_profile_df`（`gender = 'female'`、`cai_user_type = 'user'`、`deleted_at IS NULL`）；消息侧取 `dwd_sitin_message_hi` 的 `pt` 近 7 天窗口（`bizdate-6 00` ~ `bizdate 23`，美东）；主任务侧（`pending` 黄/红 + `probe`）取 `ods_prod_pg_dora_archat_anomaly_task_rt` + 归档表，时间界放宽到 `-9` 天以兜住 7 天消息窗口；社交任务按近 7 天（`-6`）从同一对任务表取。
男方侧只取 `sender_role = 'real_male'` 且剔除 `sub_type` 为 `Status` / `av_call` / `IncreaseChatRound` 的三种信令；女方侧只取 `sender_role IN ('female_host','dh')`、`source_tag = 'report-reply'` 且 `fromMessageId` 非空；同时剔除 `recalled = true`。
窗口是**近 7 天滚动**，不是当天；换分区只移动窗口右端。

#### 参考 SQL

```sql
select sum(replied_msg_cnt) / nullif(sum(recieve_msg_cnt), 0) AS female_reply_rate
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- **方向别弄反**：本卡片是「女方回复男方消息」的回复率；`dws_female_profile_df.reply_rate` 是「女方发言被男方接上」的被回复率（`reply_uv / chat_uv`），两者分母和方向都不同，不能互相验证
- **不能跨天求和**：`recieve_msg_cnt` / `replied_msg_cnt` 是每行用户近 7 天的滚动计数，相邻分区的 7 天窗口大面积重叠；跨天区间直接 `sum` 会把同一条消息重复计入。只能按单个分区看，或按天分组看趋势，不要把多天汇总成一个总回复率
- **分母是消息数，不是人数**：不要用 `count(user_id)` 或全量女端用户数当分母；没收到消息的女端 `recieve_msg_cnt` 为 NULL（20261027 实测只有 1,650/970,850 个女端用户有消息）
- **探针超时算未回复**：即使她后来打了字，只要探针任务超时未处理，就不算已回复；这与「有没有回消息」的直觉口径不同（实测旧口径 64.5% → 新口径 17.0%）
- block 用户当前**未实现**（数仓无 user_block 表），block 后仍可能被算作已回复
- `avg_reply_interval_sec` 跨天回复会把均值拉爆（实测单人可达 42,618 秒 ≈ 11.8 小时）；它只能看单用户，不能直接 `avg` 汇总
- `dws_female_profile_df` 没有 `app_name` / `channel` 等业务维度，不能按产品/渠道拆；要按产品拆需另行关联用户维表的 App 归属（女端用户所属产品）
- `dws_female_profile_df` 当前分区从 20261013 起（实测 20261013~20261028）；更早日期查不到，不是 0
- 与 `dwd_social_message_di` 的消息量不是同一套：本卡片是任务/探针口径，只覆盖黄/红/探针/社交消息，不是全部消息明细
- 窗口是近 7 天滚动，不是当天；`dws_female_profile_df` 每小时重算并覆盖 `bizdate` 分区（不是每天只算一次），分区 `pt` 是批次日期（`bizdate`），不是单条消息的发送日；消息窗口是 `bizdate-6` ~ `bizdate`

### user_total 累计注册用户数

```yaml
metric: user_total
aliases: [累计注册用户数, 注册用户总数, 用户总数, 注册总数, 平台用户数, 累计用户数]
domain: sitin
definition: 截至分区日的累计注册用户数（快照口径，一行一个用户，含已删除与资料待完善用户）
source_table: sitindw.dws_user_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(distinct user_id) AS user_total}
entity_columns:
- {name: app_name, desc: 所属产品名称（由 dim_pub_app_df 映射）}
- {name: platform, desc: 客户端平台：ios / android / unknown}
- {name: gender, desc: 性别名称：0 或 NULL 为 unknown}
- {name: country, desc: 国家，无地区记录为 unknown}
- {name: user_source, desc: 注册或归因来源}
required_filters: []
refresh: 每日产出 T-1（全量快照）
owner: 待口径 owner 确认
```

#### 口径

这是一张**全量快照**：每个分区��含截至该日的所有注册用户，一人一行，所以 `count(distinct user_id)` = 累计注册数，**不是当天新增**。
当天新增要减前一天：`今日累计 - 昨日累计`，或按 `created_at` 的日期过滤。
兄弟表达：女端用户数 = sum(if(gender = 'female', 1, 0))、男端用户数、资料待完善用户数 = sum(if(pending = 'true', 1, 0))、已删除用户数 = sum(if(deleted_at is not null, 1, 0))。

#### 上游

PG `userinfo` 全量快照落 DWS，字段含基础资料、地区、近 7 日行为标签和投放归因信息；App 归属由 `dim_pub_app_df` 映射。

#### 参考 SQL

```sql
select count(distinct user_id) AS user_total
from sitindw.dws_user_profile_df
where {partition}
```

#### 坑

- **快照不是增量**：把每天的分区相加会得到「用户数 × 天数」，没有任何业务含义
- 含 `deleted_at` 非空的已删除用户和 `pending = 'true'` 的占位用户，活跃/可运营用户要自行过滤
- `gender` / `platform` / `country` 的 unknown 都是**一个合法分组**（源值 0 或 NULL 落成 unknown），不是缺失数据
- 表里的「近 7 日」标签（`video_ring_*` / `video_connect_*`）是滚动窗口值，跨天不能相加

### female_user_total 女端用户数

```yaml
metric: female_user_total
aliases: [女端用户数, 女用户数, 女方用户数, 女端人数, 女号数量]
domain: sitin
definition: 截至分区日进入女端标签表的用户数（快照去重人数）
source_table: sitindw.dws_female_feature_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(distinct user_id) AS female_user_total}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

女端标签宽表一条用户一行，`count(distinct user_id)` 是当天快照里被打上标签的女端人数。
兄弟表达：近 7 日有收到消息的女端人数 = sum(if(recieve_msg_cnt > 0, 1, 0))、有回复行为的女端人数 = sum(if(replied_msg_cnt > 0, 1, 0))、平均被回复率 = avg(reply_rate)。

#### 上游

女端画像链路的女端入口表（`user_id` = ES 文档 `_id`），字段是近 7 日行为标签与排序指数（`swipe_index` / `greet_index` / `profile_welcome`）；每天由画像任务产出。

#### 参考 SQL

```sql
select count(distinct user_id) AS female_user_total
from sitindw.dws_female_feature_df
where {partition}
```

#### 坑

- **它不等于女端注册总数**：只有进入标签体系（有活跃/行为）的女用户才有行，和 `dws_user_profile_df` 里 `gender = 'female'` 的人数不是同一个数
- 这张表**没有 App / 渠道等业务维度**，不能按产品拆；要拆必须自行关联用户维表
- 分区只有最近几天（实测 20261103 起共 8 个分区），更早日期查不到，不是 0
- `reply_rate` 等比率是行级原值，跨用户直接 `avg` 只代表「人群平均」，不是消息加权回复率

### male_user_total 男端用户数

```yaml
metric: male_user_total
aliases: [男端用户数, 男用户数, 男方用户数, 男端人数, 男号数量]
domain: sitin
definition: 截至分区日的男端用户数（userinfo 中 gender=1 且未删除的去重人数）
source_table: sitindw.dws_male_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(distinct user_id) AS male_user_total}
entity_columns:
- {name: app_name, desc: 男用户 App 名称（由 dim_pub_app_df 映射）}
- {name: app_id, desc: 男用户 App 码值（userinfo.app_name 原始值）}
required_filters: []
refresh: 每日产出 T-1（全量快照）
owner: 待口径 owner 确认
```

#### 口径

男端画像宽表已按「`userinfo.gender = 1` 且未删除」圈定人群，一人一行，`count(distinct user_id)` 就是男端用户数。
兄弟表达：按 App 拆 = 按 `app_name` 分组计数、有划卡曝光的男用户 = sum(if(swipe_match_info is not null, 1, 0))。

#### 上游

男端画像宽表，除 App 归属外还带 `relate_user_id_list`（同设备/同 bd_did 的关联账号）和 `swipe_match_info`（账号及关联账号的划卡曝光 JSON）。

#### 参考 SQL

```sql
select count(distinct user_id) AS male_user_total
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- **`relate_user_id_list` 会让「人」的概念变模糊**：一个小号关联多个 ID 时，按 user_id 计数会重复计人，按设备口径去重要自己展开 JSON
- 这已经是过滤后的男端人群（性别=1 且未删除），不要再和 `dws_user_profile_df` 的 gender 过滤结果核对，两边快照时间点和口径都不同
- 快照表，跨天不能相加

### ug_register_uv 投放归因注册用户数

```yaml
metric: ug_register_uv
aliases: [投放归因注册数, 归因注册用户数, 买量注册数, 渠道注册人数, 投放注册数]
domain: sitin
definition: 截至分区日、带投放归因信息的注册用户数（快照去重人数）
source_table: sitindw.dws_user_ug_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(distinct user_id) AS ug_register_uv}
entity_columns:
- {name: channel, desc: 广告渠道}
- {name: campaign_name, desc: 投放计划名称}
- {name: adset_name, desc: 广告组名称}
- {name: ad_name, desc: 广告名称}
- {name: app_store, desc: 应用市场}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

只含「注册事件能归因到某条广告」的用户，一人一行；`count(distinct user_id)` 是快照累计的归因注册人数。
兄弟表达：按渠道拆人数 = 按 `channel` 分组计数、按计划拆人数 = 按 `campaign_name` 分组计数。

#### 上游

注册用户的 AppsFlyer 归因信息（渠道/账户/计划/广告组/广告/包名 + `af_payload`），与用户维表按 user_id 对齐；`attr_time` 是归因事件时间，`push_time` 是注册事件推送时间。

#### 参考 SQL

```sql
select count(distinct user_id) AS ug_register_uv
from sitindw.dws_user_ug_profile_df
where {partition}
```

#### 坑

- **只覆盖「有归因」的用户**，自然量、归因失败的注册完全不在这里；拿它除以注册总数当「投放占比」会低估
- 快照表，跨天不能相加；判断「某天新增归因注册」要按 `push_time` 的日期过滤
- 同一用户可能因多次重装/再营销出现多条归因记录，必须 `count(distinct user_id)`，不能 `count(1)`
- 归因窗口受 AppsFlyer 侧配置影响（`is_retargeting` 区分再营销），再营销用户是否算新客取决于业务口径

### pwa_video_income 女端视频通话收入

```yaml
metric: pwa_video_income
aliases: [女端视频收入, PWA视频收入, 视频通话收益, 女端通话收入, PWA通话收入, 女端视频通话收入, PWA视频通话收入, 视频收入]
domain: sitin
definition: 当日女端（PWA）非 mock 视频通话产生的收入（美元）
source_table: sitindw.dws_user_pwa_behavior_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(video_call_income) AS pwa_video_income}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

`video_call_income` 是**非 mock**（真人）视频通话中有收益部分的收入，单位美元；mock 视频收入在 `mock_video_income`，两者分开记。
兄弟表达：视频通话次数 = sum(video_call_count)、视频通话时长（秒）= sum(video_call_duration)、接收视频次数 = sum(receive_video_count)、接通次数 = sum(connected_video_count)、mock 视频收入 = sum(mock_video_income)。

#### 上游

PWA 女端日行为指标表，一条用户业务日一行，来源为 db_monitor 的行为汇总；含视频/通话/mock 视频、恋爱铃曝光点击、在线时长等。

#### 参考 SQL

```sql
select sum(video_call_income) AS pwa_video_income
from sitindw.dws_user_pwa_behavior_di
where {partition}
```

#### 坑

- **与 `call_revenue` 不是同一套**：本卡片是 PWA 女端行为汇总口径（含 mock 与非 mock 的拆分），`call_revenue` 来自通话订单 DWD（男方付费、女方收益），两边不能互相验证
- mock 视频（数字人）有单独的收入字段，混进来会让「真人通话收入」偏高
- 这是行为表，不是结算表：退款、冲正不在本表体现
- 只有 PWA 女端用户有行，男端与其他端不在本表范围

## 投放域

买量花费与回报。**时区是北京时间**（投放账号挂在北京时区下），和其他域不一样。

### ug_spend 投放花费

```yaml
metric: ug_spend
aliases: [投放花费, 买量花费, 广告花费, 广告消耗, 投放消耗, 投放费用, 买量花的钱, 广告花了多少, 媒体花费, 渠道花费, 投放成本, 投放]
alias_blockers: [投放效果, 投放表现, 投放转化]
domain: sitin
definition: 当日广告计划层的投放花费（沿用账户原币种，未做汇率换算）
source_table: sitindw.dws_ug_level_stat_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(spend) AS ug_spend}
entity_columns:
- {name: channel, desc: 广告渠道：Facebook / Google / TikTok}
- {name: level_name, desc: 广告计划名称}
- {name: status_name, desc: 广告计划状态}
required_filters: [level = 'campaign'（锁定广告计划层，避免不同层级重复统计）]
blocked_filters:
  currency: 广告计划层没有币种字段值。按币种查账户花费，请选择「账户级花费」。
  level: 该指标固定使用广告计划层。查账户花费，请选择「账户级花费」。
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

同一张卡片上的兄弟表达：曝光 = sum(impressions)，点击 = sum(clicks)， 安装 = sum(installs)，平台转化 = sum(conversions)，平台付费次数 = sum(purchase_cnt)。
按天看趋势时把 pt 加进 GROUP BY。

**层级变更**：上游从 2026-11-02 起不再产出账户层，本指标固定查询计划层。
2026-11-01 的两层花费总额对账一致，但账户和计划的名称、分组与币种字段不同。
旧账户层历史保留原结果；需要查询账户花费时，请使用独立的 `ad_account_spend`，其来源与此指标不同。

#### 上游

三渠道（Facebook / Google / TikTok）广告 API 各层明细按日汇总，经 dim_ug_promotion_detail_df 关联。
ETL 里四个层级是四次 union all 各聚合一份。
spend 为账户币种金额，未做汇率换算 （Google 已从 cost_micros/1e6 换算）。
ETL 原话：「不要用 budget 当花费」。

#### 参考 SQL

```sql
select sum(spend) AS ug_spend
from sitindw.dws_ug_level_stat_di
where {partition}
  and level = 'campaign'
```

#### 坑

- 固定使用 `level = 'campaign'`；查某个计划时按 `level_name` 筛选。
- 表里的行是 **`spend > 0` 或 `revenue > 0`**（ETL 结尾 `where nvl(spend,0) > 0 or nvl(purchase_stat.revenue,0) > 0`）。所以 `spend = 0` 的行可能存在（如 Google 有归因收入但无消耗）；某渠道今天没花费也可能**没有行**，不要用行数判断有没有花费
- spend 沿用账户原币种，未做汇率换算。计划层的 `currency` 为空，无法在此指标中筛选币种。
- installs 和 conversions 不要相加（安装口径 vs 平台主转化口径，会重复计数）
- 与 `daily_profit.media_spend` 不是同一口径：本卡是计划层 `sum(spend)` 毛花费；`media_spend` 来自 XMP 广告系列表并扣了 facebook 0.97 / tiktok 0.96 返点。同一天两者可能差几个百分点，不能互相替代。
- 分区按北京时间（投放账号挂在北京时区下，ETL 里有显式的 Asia/Shanghai 换算）

### ug_roas ROAS

```yaml
metric: ug_roas
aliases: [ROAS, 投放ROI, 广告ROI, 投放回报, 投放回报率, 投放产出比, 投入产出比, ROI]
domain: sitin
definition: 广告计划层的投放回报率 = 归因付费金额 / 投放花费
source_table: sitindw.dws_ug_level_stat_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: 'sum(revenue) / nullif(sum(spend), 0) AS ug_roas'}
entity_columns:
- {name: channel, desc: 广告渠道：Facebook / Google / TikTok}
- {name: level_name, desc: 广告计划名称}
required_filters: [level = 'campaign'（锁定广告计划层，避免不同层级重复统计）]
blocked_filters:
  currency: 广告计划层没有币种字段值，当前 ROAS 不支持按币种筛选。
  level: ROAS 固定使用广告计划层，当前不提供账户层 ROAS。
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

必须用 sum(revenue) / sum(spend) 重算，不能 sum(roas) 也不能 avg(roas)—— 表里的 roas 是行级值，各行花费差异很大，直接平均会被小花费的行带偏。
nullif 用来避免除零，无花费时返回 NULL 而不是报错。
新用户口径同理：sum(new_revenue) / nullif(sum(spend), 0)。

#### 上游

revenue 是基于 AppsFlyer 付费归因事件关联统计得到的付费金额；
new_revenue 是同口径下的新用户付费金额——ETL 里「新用户」的定义是 安装时间与付费时间间隔小于 24 小时，不是「注册当天付费」。

#### 参考 SQL

```sql
select sum(revenue) / nullif(sum(spend), 0) AS ug_roas
from sitindw.dws_ug_level_stat_di
where {partition}
  and level = 'campaign'
```

#### 坑

- 禁止 sum(roas) 或 avg(roas)。ROAS 是比值，只能 sum(分子) / sum(分母)
- 表里可能存在 `spend = 0` 但 `revenue > 0` 的行（如 Google）；`sum(revenue) / sum(spend)` 会把这类收入算进总 ROAS，抬高整体。看总 ROAS 时是否排除 `spend = 0` 需业务确认，按渠道看更稳妥
- 固定使用广告计划层，不支持账户维度和币种筛选。
- ROAS 是归因口径（AF 付费归因事件），与支付表里的实际到账金额不是一回事，不要拿两边互相验证
- new_revenue 的「新用户」口径由 ETL 固定为安装→付费 < 24 小时，取数侧不要再加条件
- 分区按北京时间

### xmp_spend XMP 投放花费

```yaml
metric: xmp_spend
aliases: [XMP投放花费, XMP花费, XMP消耗, XMP广告花费]
domain: sitin
definition: 当日 XMP 三渠道广告消耗（账户币种，一般为 USD，未做汇率换算）
source_table: sitindw.dwd_traffic_xmp_ad_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(spend) AS xmp_spend}
entity_columns:
- {name: channel, desc: 渠道：facebook / google / tiktok}
- {name: app_name, desc: 产品名称，由 dim_pub_app_df 最新分区按 store_package_id + platform 映射；同一包名多个 appid 取 app_name 字典序最大者}
- {name: platform, desc: 应用平台：ios / android}
- {name: product_name, desc: XMP 产品名称}
- {name: account_name, desc: 广告账户名称}
- {name: campaign_name, desc: 广告系列名称}
- {name: adset_name, desc: 广告组名称}
- {name: ad_name, desc: 广告名称}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

`dwd_traffic_xmp_ad_di` 是广告粒度明细，一行 = 广告日期 × 账户 × 系列 × 广告组 × 广告 × 产品 × 平台 × 包名；同一维度组合可能有多行（接口分页的完全重复行已按整行 JSON 去重，不是按业务键去重），`sum(spend)` 就是总消耗，不需要像 `dws_ug_level_stat_di` 那样固定层级。
兄弟表达：曝光 = `sum(impressions)`，点击 = `sum(clicks)`，安装 = `sum(installs)`；CTR / CPC / CPM 不能对行级值求和或平均，必须用 `sum(clicks)/sum(impressions)`、`sum(spend)/sum(clicks)`、`sum(spend)/sum(impressions)*1000` 重算。

#### 上游

XMP 三渠道（Facebook / Google / TikTok）广告 API 的广告层数据，经 `dim_pub_app_df` **最新分区**按 `store_package_id + platform` 映射产品名（同一包名多个 appid 取 `app_name` 字典序最大者）；不含 geo 维度。
XMP 每次写入最近 15 天窗口，按广告日期动态分区覆盖；`dwd_traffic_xmp_ad_di` 的历史全量在 `pt = 'backfill_20250729_20261021'`（Facebook/TikTok 从 2025-07-29，Google 从 2026-03-28 起；`adset` / `campaign` 表对应 `backfill_20250729_20261025`）。

#### 参考 SQL

```sql
select sum(spend) AS xmp_spend
from sitindw.dwd_traffic_xmp_ad_di
where {partition}
```

#### 坑

- **与 ug_spend 不是同一套口径**：`ug_spend` 来自 `dws_ug_level_stat_di`（UG API 链路），XMP 表来自 XMP 三渠道 API；同日同渠道的 spend 可能对不上（实测 20261025 Facebook 4,260.73 vs 5,348.00，TikTok 4,490.84 vs 4,033.89），不要拿两张表互相验证
- XMP 表保留零消耗行（广告结构/素材分析需要），所以「有行」不等于「有花费」；统计有花费的广告数要加 `spend > 0`
- `spend` 是账户币种原值，未做汇率换算；跨币种相加前先确认 `currency` 一致（当前均为 USD）
- 分区 `pt` 是广告日期，按账户时区 UTC+8 切；不是美东
- 不含 geo；Google 广告报表带 geo 时广告层会退化为系列级，故统一不取

### xmp_adset_spend 广告组花费

```yaml
metric: xmp_adset_spend
aliases: [广告组花费, 广告组消耗, 广告组花费金额, XMP广告组花费]
domain: sitin
definition: 当日 XMP 三渠道按广告组粒度汇总的买量消耗（账户币种，一般为 USD）
source_table: sitindw.dwd_traffic_xmp_adset_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(spend) AS xmp_adset_spend}
entity_columns:
- {name: channel, desc: 渠道：facebook / google / tiktok}
- {name: account_name, desc: 广告账户名称}
- {name: campaign_name, desc: 广告系列名称}
- {name: adset_name, desc: 广告组名称}
- {name: app_name, desc: 产品名称（由 dim_pub_app_df 按 store_package_id + platform 映射，未命中为 unknown）}
- {name: platform, desc: 应用平台：ios / android}
- {name: product_name, desc: XMP 产品名称}
required_filters: []
refresh: 每日产出 T-1（近 15 天窗口覆盖写）
owner: 待口径 owner 确认
```

#### 口径

粒度是「广告日 × 渠道 × 账户 × 系列 × 广告组 × App × 产品」，**一条广告组一行，直接求和不会重复计数**。
兄弟表达：展示 = sum(impressions)、点击 = sum(clicks)、安装 = sum(installs)、平台转化 = sum(conversions)、付费次数 = sum(purchase_cnt)、AF 归因收入 = sum(af_revenue)。
CTR / CPC / CPM 与 `af_total_roas` 是行级原值，**不可累加**，汇总要用 `sum(clicks)/sum(impressions)` 这类基础指标重算。

#### 上游

XMP 三渠道（Facebook / Google / TikTok）广告组报表接口，读最近 15 天窗口、按广告日期动态分区覆盖；接口分页的整行重复按 JSON 去重；不含 geo（带 geo 会让 Google 广告层退化为系列级）。

#### 参考 SQL

```sql
select sum(spend) AS xmp_adset_spend
from sitindw.dwd_traffic_xmp_adset_di
where {partition}
```

#### 坑

- **与广告层（`dwd_traffic_xmp_ad_di`）不是同一个数**：广告层更细，实测同一天 Facebook 广告组 24,974 与广告层 5,348 差异巨大——不同表代表不同 XMP 报表口径，不要互相校验
- 保留零消耗行（广告结构分析需要），「有行」不等于「有花费」
- `pt` 是广告日期、按账户时区（UTC+8）切，不是美东
- 跨币种不能相加，先确认 `currency` 一致（当前均为 USD）

### xmp_campaign_spend 广告系列花费

```yaml
metric: xmp_campaign_spend
aliases: [广告系列花费, 广告系列消耗, 系列花费, campaign花费, XMP广告系列花费]
domain: sitin
definition: 当日 XMP 三渠道按广告系列粒度汇总的买量消耗（账户币种，一般为 USD）
source_table: sitindw.dwd_traffic_xmp_campaign_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(spend) AS xmp_campaign_spend}
entity_columns:
- {name: channel, desc: 渠道：facebook / google / tiktok}
- {name: account_name, desc: 广告账户名称}
- {name: campaign_name, desc: 广告系列名称}
- {name: app_name, desc: 产品名称（由 dim_pub_app_df 映射，未命中为 unknown）}
- {name: platform, desc: 应用平台：ios / android}
required_filters: []
refresh: 每日产出 T-1（近 15 天窗口覆盖写）
owner: 待口径 owner 确认
```

#### 口径

粒度是「广告日 × 渠道 × 账户 × 系列 × App × 产品」，系列级已聚合组与广告，**直接求和**。
兄弟表达：展示 = sum(impressions)、点击 = sum(clicks)、安装 = sum(installs)、AF 归因收入 = sum(af_revenue)，以及 `sum(af_revenue) / sum(spend)` 得到的系列级 ROAS。

#### 上游

同 `xmp_adset_spend`，只是报表粒度到系列；历史全量在 `pt = 'backfill_20250729_20261025'`。

#### 参考 SQL

```sql
select sum(spend) AS xmp_campaign_spend
from sitindw.dwd_traffic_xmp_campaign_di
where {partition}
```

#### 坑

- **系列级与广告组级不是加总关系**：两张表各自独立取数，同日同渠道的总和不保证相等（XMP 各报表刷新时点不同）
- 与 `ug_spend`（`dws_ug_level_stat_di`）也不是一套口径，别交叉验证
- `pt` 按账户时区 UTC+8 切，不是美东
- 系列级看不到组与广告维度，要下钻组用 `xmp_adset_spend`

### ad_account_spend 账户级投放花费

```yaml
metric: ad_account_spend
aliases: [账户级花费, 账户投放花费, 账户花费, 各层广告花费, 广告账户消耗, 账户级投放花费]
domain: sitin
definition: 当日三渠道广告账户层级的买量花费（账户币种，一般为 USD）
source_table: sitindw.dwd_ug_ad_data_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(spend) AS ad_account_spend}
entity_columns:
- {name: channel, desc: 投放渠道：Facebook / Google / TikTok}
- {name: level_name, desc: 广告账户名称}
- {name: status_name, desc: 本层对象状态含义}
required_filters: [level = 'account'（同一批花费在 account / campaign / adset / ad / adgroup 五层各存一份，不锁层直接求和会翻几倍）]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

一张表里混着五个层级（`account` / `campaign` / `adset` / `ad` / `adgroup`），每层各存一份花费，**必须锁 `level = 'account'`** 才是总花费。
兄弟表达：展示 = sum(impressions)、点击 = sum(clicks)、安装 = sum(installs)、平台转化 = sum(conversions)、平台付费金额 = sum(purchase_value)。

#### 上游

三渠道广告 API 各层原始明细（Facebook / Google / TikTok），一层一行，字段是渠道私有 JSON 的展开；`payload` 保留原始 JSON 供查私有字段。

#### 参考 SQL

```sql
select sum(spend) AS ad_account_spend
from sitindw.dwd_ug_ad_data_di
where {partition}
  and level = 'account'
```

#### 坑

- **不锁层会翻几倍**：实测同日 `account` 24,232 与 `campaign` 22,542、`ad` 22,542 各是一份独立快照，全加会得到四倍花费
- `level` 取值还有个 `adgroup`（TikTok 专用），五个层级不是四层
- 这是原始明细层，与 `dws_ug_level_stat_di`（有转化归因的汇总层）口径不同；`ug_spend` 是后者的数，两者可能对不上
- `pt` 是北京时间分区
- `install` 与 `conversions` 不要相加（转换口径重叠）

### af_revenue AF 归因收入

```yaml
metric: af_revenue
aliases: [AF归因收入, 归因收入, AF收入, AF回传收入, 触点归因收入, 广告收入, 投放收入, 广告流水]
domain: sitin
definition: 当日 AF/Adjust 回传事件里带金额的购买事件收入合计（USD）
source_table: sitindw.dwd_traffic_af_event_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(revenue) AS af_revenue}
entity_columns:
- {name: event_name, desc: 事件名：af_purchase / ad_purchase / 各产品自定义购买事件 / install 等}
- {name: media_source, desc: 媒体源}
- {name: campaign, desc: 投放计划名称}
- {name: adset, desc: 广告组名称}
- {name: country, desc: 国家/地区代码（AF 通常为空，Adjust 有值）}
required_filters: ["event_name like '%purchase%'（只有购买事件带 revenue；page_show 类事件 revenue 全为 NULL）"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

只有购买类事件（`af_purchase` / `ad_purchase` / `rocco_af_purchase` / `<产品>_af_purchase` / 金币 SKU 事件）带 `revenue`，其余事件恒为 NULL；所以求和结果就是归因收入。
兄弟表达：安装数 = sum(if(event_name in ('install', 'af_install'), 1, 0))、购买事件数 = sum(if(event_name like '%purchase%', 1, 0))、事件总量 = count(1)。

#### 上游

AF / Adjust 回传事件落 DWD，一条回传事件一行；`pt` 是事件时间的美东日，`event_time` 为空的行不进表。

#### 参考 SQL

```sql
select sum(revenue) AS af_revenue
from sitindw.dwd_traffic_af_event_di
where {partition}
  and event_name like '%purchase%'
```

#### 坑

- **新表、数据很少**：实测只有 `pt = '20261109'` 一个分区（2026-11-12 查），日常按天查会大面积查不到数，不是「当天没人付费」
- 购买事件名有多个变体（`af_purchase`、`ad_purchase`、`rocco_af_purchase`、`waffle_af_purchase_coins_500`…），只按 `af_purchase` 过滤会漏掉大部分收入
- **与 `payment_amount` 不是一套**：这是媒体侧回传的归因收入（受归因窗口限制），和数仓支付流水差异很大，不能互相验证
- `revenue` 是 USD，但 `currency` 列仍要确认；AF 的 `country` 通常为空，按国家拆要用 Adjust 的数据
- 同一笔收入可能在 AF 与 AppsFlyer 两张回传表里各出现一次，**跨表相加会重复**

### appsflyer_install AppsFlyer 安装数

```yaml
metric: appsflyer_install
aliases: [AppsFlyer安装数, AF安装数, 安装量, 归因安装数, 安装事件数, 安装数]
domain: sitin
definition: 当日 AppsFlyer 回传的安装事件条数（按回传事件计数，含再营销）
source_table: sitindw.dwd_appsflyer_event_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(if(event_name in ('install', 'af_install'), 1, 0)) AS appsflyer_install"}
entity_columns:
- {name: event_name, desc: 事件名称}
- {name: media_source, desc: 媒体渠道}
- {name: source, desc: 广告渠道}
- {name: campaign, desc: 投放计划名称}
- {name: adset, desc: 广告组名称}
- {name: country, desc: 国家}
- {name: is_retargeting, desc: 是否重定向：1 是，0 否}
- {name: app_id, desc: 应用 ID（iOS 数字 id / Android 包名）}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

安装事件名实测为 `install`（部分产品回传 `af_install`），两类都要算。
兄弟表达：购买事件数 = sum(if(event_name like '%purchase%', 1, 0))、归因收入 = sum(revenue)、去重安装设备数 = count(distinct device_id)、自然量安装 = sum(if(media_source is null or media_source = '', 1, 0))。

#### 上游

AppsFlyer 回传埋点明细（`source` 为广告渠道，`payload` 保留自定义参数），`pt` 是事件推送日期的美东日。

#### 参考 SQL

```sql
select sum(if(event_name in ('install', 'af_install'), 1, 0)) AS appsflyer_install
from sitindw.dwd_appsflyer_event_di
where {partition}
```

#### 坑

- **按事件计数 ≠ 去重设备数**：重装、多设备会让同一 `device_id` 出现多次；要人数用 `count(distinct device_id)`
- 含再营销（`is_retargeting = 1`）的安装，算新客时必须排除
- 安装事件名有 `install` / `af_install` 两种写法，只过滤一种会漏
- 与 `ug_spend` 的 `installs` 口径不同（后者来自媒体侧平台报表），两边对不上是正常的
- 与 `af_revenue` 所在的 `dwd_traffic_af_event_di` 是两张回传表，**不要相加**

## AB 实验 / 风控任务 / 配对会话（生产表补充）

### ab_experiment_enroll_uv 实验入组用户数

```yaml
metric: ab_experiment_enroll_uv
aliases: [实验入组用户数, 实验曝光用户数, 实验进组人数, AB实验用户数, 实验组用户数]
domain: sitin
definition: 指定实验在统计日首次曝光并进组的去重用户数（experiment × user 一行，按首次曝光日分区）
source_table: sitindw.dwd_ab_enrollment_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(distinct user_id) AS ab_experiment_enroll_uv}
entity_columns:
- {name: experiment_id, desc: 实验 ID，需关联 dim_ab_group_df 取实验与分组名称}
- {name: group_id, desc: 分组 ID，需关联 dim_ab_group_df 取是否对照组}
- {name: app_id, desc: App 编号}
- {name: service, desc: 接入方}
required_filters: []
refresh: 每日产出 T-1（随 AB 链路）
owner: 待口径 owner 确认
```

#### 口径

一行 = 一个实验里的一个用户；同一用户可同时进多个实验，按 experiment_id 分组后 `count(distinct user_id)` 才是单个实验的入组人数，不能跨实验相加当总人数。
`group_id` 关联 `dim_ab_group_df`（experiment × group 一行，含 `group_name`、`is_control`）才能得到分组维度。

#### 参考 SQL

```sql
select count(distinct user_id) AS ab_experiment_enroll_uv
from sitindw.dwd_ab_enrollment_di
where {partition}
```

#### 坑

- 入组明细按**首次曝光日**分区；同一用户后续日期不会重复进组，跨天求和会把不同日期的入组人数相加，不是「实验总人数」
- 同一用户可进多个实验、多组，跨实验直接 `count(distinct user_id)` 会去重掉重复用户，必须按 experiment_id 分组
- `created_time` 是 PG 写库时间，只用于追溯/增量，不是入组时间

### ab_experiment_pay_amount 实验组支付金额

```yaml
metric: ab_experiment_pay_amount
aliases: [实验组支付金额, AB实验支付金额, 实验付费金额]
domain: sitin
definition: 实验组用户在统计日的支付金额合计（美元），来自 AB 用户日行为稀疏表
source_table: sitindw.dws_ab_user_behavior_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(pay_amount) AS ab_experiment_pay_amount}
entity_columns:
- {name: experiment_id, desc: 实验 ID}
- {name: group_id, desc: 分组 ID}
- {name: app_id, desc: App 编号}
required_filters: []
refresh: 每日产出 T-1（随 AB 链路）
owner: 待口径 owner 确认
```

#### 口径

表是**稀疏**的：只存当天有行为的用户，一人一天至多一行；`sum(pay_amount)` 是当日有行为用户的支付合计。
兄弟表达：支付笔数 = `sum(pay_count)`；三方支付金额 = `sum(dtc_pay_amount)`。

#### 参考 SQL

```sql
select sum(pay_amount) AS ab_experiment_pay_amount
from sitindw.dws_ab_user_behavior_di
where {partition}
```

#### 坑

- 稀疏表只覆盖当天有行为的进组用户，不能拿它当「实验全量用户」；未产生行为的用户不在行里
- 同一用户每天至多一行，跨天求和可以（金额可加），但要分组实验和组别，不要把不同实验混在一起
- 与 `payment_amount`（全量支付表）口径不同：这里只统计进组且有行为的用户，两者不能互相校验

### ab_experiment_launch_count 实验组 App 启动次数

```yaml
metric: ab_experiment_launch_count
aliases: [实验组启动次数, AB实验启动次数, 实验app_launch]
domain: sitin
definition: 实验组用户在统计日的 App 启动次数合计
source_table: sitindw.dws_ab_user_behavior_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(launch_count) AS ab_experiment_launch_count}
entity_columns:
- {name: experiment_id, desc: 实验 ID}
- {name: group_id, desc: 分组 ID}
- {name: app_id, desc: App 编号}
required_filters: []
refresh: 每日产出 T-1（随 AB 链路）
owner: 待口径 owner 确认
```

#### 参考 SQL

```sql
select sum(launch_count) AS ab_experiment_launch_count
from sitindw.dws_ab_user_behavior_di
where {partition}
```

#### 坑

- 稀疏表只存当天有启动/行为的用户；没有行为的进组用户不在行里，所以不是「全实验组的启动次数」
- 跨天求和可以（次数可加），但要固定 experiment_id 和 group_id



### message_task_count 消息风控任务数

```yaml
metric: message_task_count
aliases: [消息任务数, 风控任务数, 黄红任务数, 探针任务数, 人回任务数]
domain: sitin
definition: 指定业务日创建的消息风控任务数（一行一个任务，任务类型含 pending/probe/video_tips/social_auth/rollback）
source_table: sitindw.dwd_social_message_task_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_task_count}
entity_columns:
- {name: task_type, desc: 任务类型：pending / probe / video_tips / social_auth / rollback}
- {name: status, desc: 风险等级快照：GREEN / YELLOW / RED / GREEN_AUTO_SENDING}
- {name: probe_type, desc: 探针类型：voice / selfie（仅 probe 任务）}
- {name: is_archived, desc: 是否已归档：1 已归档，0 活动任务}
required_filters: []
refresh: 每日产出 T-1（动态分区，回刷近 90 天）
owner: 待口径 owner 确认
```

#### 口径

一行一个任务（`task_id` 唯一），活动表与归档表已按业务主键合并。按任务类型/风险等级过滤后 `count(1)` 即任务数；去重人数用 `count(distinct user_id)`（女用户）或 `count(distinct target_user_id)`（男方）。

#### 参考 SQL

```sql
select count(1) AS message_task_count
from sitindw.dwd_social_message_task_di
where {partition}
```

#### 坑

- 一行一个任务，不是一条消息；与 `dwd_sitin_message_hi` 的消息条数不是一个口径
- `completion_reason` 只在已归档行有值；活动任务为空，统计完成率要区分 `is_archived`
- `message_id` 与 `trigger_message_id` 是两套 ID，前者才是消息中心 ID

### user_block_count 拉黑次数

```yaml
metric: user_block_count
aliases: [拉黑次数, 拉黑记录数, 被拉黑次数, user_block数]
domain: sitin
definition: 指定拉黑日发生的拉黑记录数（一行一次拉黑，含已解除记录）
source_table: sitindw.dwd_social_user_block_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS user_block_count}
entity_columns:
- {name: is_active, desc: 是否仍有效：1 有效，0 已解除（deleted_at 非空）}
- {name: blocker_user_id, desc: 拉黑方（男）用户 ID}
- {name: blocked_user_id, desc: 被拉黑方（女）用户 ID}
required_filters: []
refresh: 每日产出 T-1（动态分区，回刷近 120 天）
owner: 待口径 owner 确认
```

#### 口径

一行一次拉黑（`user_block.id` 唯一）；`count(1)` 是拉黑次数，按用户去重时用 `count(distinct blocker_user_id)` 或 `blocked_user_id`。
`is_active = 0` 表示已解除，但记录仍保留在拉黑日分区。

#### 参考 SQL

```sql
select count(1) AS user_block_count
from sitindw.dwd_social_user_block_di
where {partition}
```

#### 坑

- 解除会改写历史行（回刷近 120 天），同一任务在不同时间重跑结果可能变化，按 `bizdate` 看趋势时要说明快照时间
- 方向已固化为 `blocker_user_id`（拉黑方）/ `blocked_user_id`（被拉黑方），不要沿用源表的 user_id/target_id 猜测方向
- 与 `dws_female_profile_hf.blocked_male_cnt_7d`（滚动 7 天被拉黑人数）不是一个口径：这里是事件明细，那里是画像快照

### male_consume_coin_7d 男性 7 日金币消耗

```yaml
metric: male_consume_coin_7d
aliases: [男性7日金币消耗, 男端近7天消耗金币, 男性金币消耗]
domain: sitin
definition: 指定快照日男性用户近 7 天消耗金币数合计（每人一行快照，含 7 天滚动窗口）
source_table: sitindw.dws_male_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(consume_coin_7d) AS male_consume_coin_7d}
entity_columns:
- {name: age, desc: 年龄}
- {name: race, desc: 人种}
- {name: platform, desc: 客户端平台：ios / android / pc / unknown}
- {name: is_paid, desc: 是否付费：iOS/Android 内购过为 1，否则 0}
required_filters: []
rolling_window: true
refresh: 每日产出（快照表）
owner: 待口径 owner 确认
```

#### 参考 SQL

```sql
select sum(consume_coin_7d) AS male_consume_coin_7d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 每人一行快照，`consume_coin_7d` 是近 7 天滚动计数；跨天直接 `sum` 会把重叠窗口重复计入，只能按单个分区看或按天分组看趋势
- 与 `coin_consume`（dwd 事件表）口径不同：这里是用户画像快照里的滚动值，事件表是逐笔消耗明细
- 兄弟字段：`consume_coin_30d`、`consume_count_30d`、`consume_avg_coin_30d` 等，滚动窗口同样不能跨天相加

## 男端画像指标（dws_male_profile_df 快照字段）

### male_is_paid_uv 男端付费用户数

```yaml
metric: male_is_paid_uv
aliases: [男端付费用户数]
domain: sitin
definition: 男端当日快照中付费用户数（iOS/Android 内购过为 1）
source_table: sitindw.dws_male_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(is_paid) AS male_is_paid_uv}
entity_columns:
- {name: age, desc: 年龄}
- {name: race, desc: 人种}
- {name: platform, desc: 客户端平台：ios / android / pc / unknown}
- {name: is_paid, desc: 是否付费：iOS/Android 内购过为 1，否则 0}
required_filters: []
rolling_window: true
refresh: 每日产出（快照表）
owner: 待口径 owner 确认
```

#### 口径

底表一人一行快照，`is_paid` 是该用户截至快照日的滚动计数/标记；`sum(is_paid)` 是快照内合计。

#### 参考 SQL

```sql
select sum(is_paid) AS male_is_paid_uv
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- **快照滚动值，不能跨天相加**：7 日/30 日窗口在相邻分区大面积重叠，跨天 `sum` 会把同一用户重复计入；只能按单个分区看或按天分组看趋势
- 与事件明细表（`dwd_trade_payment_di`、`dwd_currency_flow_di`）口径不同：这里是画像快照的滚动值，事件表是逐笔明细
- `age` / `race` 等画像字段可能为 unknown，分组时不要当成真实值

### male_consume_coin_30d 男端 30 日金币消耗

```yaml
metric: male_consume_coin_30d
aliases: [男端 30 日金币消耗]
domain: sitin
definition: 男端用户近 30 天消耗金币数合计
source_table: sitindw.dws_male_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(consume_coin_30d) AS male_consume_coin_30d}
entity_columns:
- {name: age, desc: 年龄}
- {name: race, desc: 人种}
- {name: platform, desc: 客户端平台：ios / android / pc / unknown}
- {name: is_paid, desc: 是否付费：iOS/Android 内购过为 1，否则 0}
required_filters: []
rolling_window: true
refresh: 每日产出（快照表）
owner: 待口径 owner 确认
```

#### 口径

底表一人一行快照，`consume_coin_30d` 是该用户截至快照日的滚动计数/标记；`sum(consume_coin_30d)` 是快照内合计。

#### 参考 SQL

```sql
select sum(consume_coin_30d) AS male_consume_coin_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- **快照滚动值，不能跨天相加**：7 日/30 日窗口在相邻分区大面积重叠，跨天 `sum` 会把同一用户重复计入；只能按单个分区看或按天分组看趋势
- 与事件明细表（`dwd_trade_payment_di`、`dwd_currency_flow_di`）口径不同：这里是画像快照的滚动值，事件表是逐笔明细
- `age` / `race` 等画像字段可能为 unknown，分组时不要当成真实值

### male_consume_count_30d 男端 30 日付费次数

```yaml
metric: male_consume_count_30d
aliases: [男端 30 日付费次数]
domain: sitin
definition: 男端用户近 30 天付费次数合计
source_table: sitindw.dws_male_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(consume_count_30d) AS male_consume_count_30d}
entity_columns:
- {name: age, desc: 年龄}
- {name: race, desc: 人种}
- {name: platform, desc: 客户端平台：ios / android / pc / unknown}
- {name: is_paid, desc: 是否付费：iOS/Android 内购过为 1，否则 0}
required_filters: []
rolling_window: true
refresh: 每日产出（快照表）
owner: 待口径 owner 确认
```

#### 口径

底表一人一行快照，`consume_count_30d` 是该用户截至快照日的滚动计数/标记；`sum(consume_count_30d)` 是快照内合计。

#### 参考 SQL

```sql
select sum(consume_count_30d) AS male_consume_count_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- **快照滚动值，不能跨天相加**：7 日/30 日窗口在相邻分区大面积重叠，跨天 `sum` 会把同一用户重复计入；只能按单个分区看或按天分组看趋势
- 与事件明细表（`dwd_trade_payment_di`、`dwd_currency_flow_di`）口径不同：这里是画像快照的滚动值，事件表是逐笔明细
- `age` / `race` 等画像字段可能为 unknown，分组时不要当成真实值

### male_video_call_init_30d 男端 30 日视频发起次数

```yaml
metric: male_video_call_init_30d
aliases: [男端 30 日视频发起次数]
domain: sitin
definition: 男端用户近 30 天发起视频通话次数合计
source_table: sitindw.dws_male_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(video_call_init_count_30d) AS male_video_call_init_30d}
entity_columns:
- {name: age, desc: 年龄}
- {name: race, desc: 人种}
- {name: platform, desc: 客户端平台：ios / android / pc / unknown}
- {name: is_paid, desc: 是否付费：iOS/Android 内购过为 1，否则 0}
required_filters: []
rolling_window: true
refresh: 每日产出（快照表）
owner: 待口径 owner 确认
```

#### 口径

底表一人一行快照，`video_call_init_count_30d` 是该用户截至快照日的滚动计数/标记；`sum(video_call_init_count_30d)` 是快照内合计。

#### 参考 SQL

```sql
select sum(video_call_init_count_30d) AS male_video_call_init_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- **快照滚动值，不能跨天相加**：7 日/30 日窗口在相邻分区大面积重叠，跨天 `sum` 会把同一用户重复计入；只能按单个分区看或按天分组看趋势
- 与事件明细表（`dwd_trade_payment_di`、`dwd_currency_flow_di`）口径不同：这里是画像快照的滚动值，事件表是逐笔明细
- `age` / `race` 等画像字段可能为 unknown，分组时不要当成真实值

### male_match_count_30d 男端 30 日匹配数

```yaml
metric: male_match_count_30d
aliases: [男端 30 日匹配数]
domain: sitin
definition: 男端用户近 30 天划卡匹配数合计
source_table: sitindw.dws_male_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(match_count_30d) AS male_match_count_30d}
entity_columns:
- {name: age, desc: 年龄}
- {name: race, desc: 人种}
- {name: platform, desc: 客户端平台：ios / android / pc / unknown}
- {name: is_paid, desc: 是否付费：iOS/Android 内购过为 1，否则 0}
required_filters: []
rolling_window: true
refresh: 每日产出（快照表）
owner: 待口径 owner 确认
```

#### 口径

底表一人一行快照，`match_count_30d` 是该用户截至快照日的滚动计数/标记；`sum(match_count_30d)` 是快照内合计。

#### 参考 SQL

```sql
select sum(match_count_30d) AS male_match_count_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- **快照滚动值，不能跨天相加**：7 日/30 日窗口在相邻分区大面积重叠，跨天 `sum` 会把同一用户重复计入；只能按单个分区看或按天分组看趋势
- 与事件明细表（`dwd_trade_payment_di`、`dwd_currency_flow_di`）口径不同：这里是画像快照的滚动值，事件表是逐笔明细
- `age` / `race` 等画像字段可能为 unknown，分组时不要当成真实值

### male_msg_count_7d 男端 7 日消息条数

```yaml
metric: male_msg_count_7d
aliases: [男端 7 日消息条数]
domain: sitin
definition: 男端用户近 7 天消息条数合计
source_table: sitindw.dws_male_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(msg_count_7d) AS male_msg_count_7d}
entity_columns:
- {name: age, desc: 年龄}
- {name: race, desc: 人种}
- {name: platform, desc: 客户端平台：ios / android / pc / unknown}
- {name: is_paid, desc: 是否付费：iOS/Android 内购过为 1，否则 0}
required_filters: []
rolling_window: true
refresh: 每日产出（快照表）
owner: 待口径 owner 确认
```

#### 口径

底表一人一行快照，`msg_count_7d` 是该用户截至快照日的滚动计数/标记；`sum(msg_count_7d)` 是快照内合计。

#### 参考 SQL

```sql
select sum(msg_count_7d) AS male_msg_count_7d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- **快照滚动值，不能跨天相加**：7 日/30 日窗口在相邻分区大面积重叠，跨天 `sum` 会把同一用户重复计入；只能按单个分区看或按天分组看趋势
- 与事件明细表（`dwd_trade_payment_di`、`dwd_currency_flow_di`）口径不同：这里是画像快照的滚动值，事件表是逐笔明细
- `age` / `race` 等画像字段可能为 unknown，分组时不要当成真实值

### male_repurchase_uv_30d 男端 30 日复购用户数

```yaml
metric: male_repurchase_uv_30d
aliases: [男端 30 日复购用户数]
domain: sitin
definition: 男端当日快照中近 30 日有复购的用户数
source_table: sitindw.dws_male_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(is_repurchase_30d) AS male_repurchase_uv_30d}
entity_columns:
- {name: age, desc: 年龄}
- {name: race, desc: 人种}
- {name: platform, desc: 客户端平台：ios / android / pc / unknown}
- {name: is_paid, desc: 是否付费：iOS/Android 内购过为 1，否则 0}
required_filters: []
rolling_window: true
refresh: 每日产出（快照表）
owner: 待口径 owner 确认
```

#### 口径

底表一人一行快照，`is_repurchase_30d` 是该用户截至快照日的滚动计数/标记；`sum(is_repurchase_30d)` 是快照内合计。

#### 参考 SQL

```sql
select sum(is_repurchase_30d) AS male_repurchase_uv_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- **快照滚动值，不能跨天相加**：7 日/30 日窗口在相邻分区大面积重叠，跨天 `sum` 会把同一用户重复计入；只能按单个分区看或按天分组看趋势
- 与事件明细表（`dwd_trade_payment_di`、`dwd_currency_flow_di`）口径不同：这里是画像快照的滚动值，事件表是逐笔明细
- `age` / `race` 等画像字段可能为 unknown，分组时不要当成真实值

## DWD/DWS 明细指标（第二批：消息 / 通话 / 投放 / 金币）

### message_text_count 文本消息条数

```yaml
metric: message_text_count
aliases: [文本消息条数]
domain: sitin
definition: 文本消息（content_type=1）条数
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_text_count}
entity_columns:
- {name: from_app_name, desc: from_app_name}
- {name: from_gender, desc: from_gender}
- {name: content_type, desc: content_type}
- {name: channel, desc: channel}
required_filters: ["content_type = 'text'"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

文本消息（content_type=1）条数。

#### 参考 SQL

```sql
select count(1) AS message_text_count
from sitindw.dwd_social_message_di
where {partition}
  and content_type = 'text'
```

#### 坑

- 按内容类型/发送角色过滤后计数；与 message_count（全部消息）口径不同，不能把各类型相加后重复当总量。

### message_image_count 图片消息条数

```yaml
metric: message_image_count
aliases: [图片消息条数]
domain: sitin
definition: 图片消息（content_type=2）条数
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_image_count}
entity_columns:
- {name: from_app_name, desc: from_app_name}
- {name: from_gender, desc: from_gender}
- {name: content_type, desc: content_type}
- {name: channel, desc: channel}
required_filters: ["content_type = 'image'"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

图片消息（content_type=2）条数。

#### 参考 SQL

```sql
select count(1) AS message_image_count
from sitindw.dwd_social_message_di
where {partition}
  and content_type = 'image'
```

#### 坑

- 按内容类型/发送角色过滤后计数；与 message_count（全部消息）口径不同，不能把各类型相加后重复当总量。

### message_voice_count 语音消息条数

```yaml
metric: message_voice_count
aliases: [语音消息条数]
domain: sitin
definition: 语音消息（content_type=3）条数
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_voice_count}
entity_columns:
- {name: from_app_name, desc: from_app_name}
- {name: from_gender, desc: from_gender}
- {name: content_type, desc: content_type}
- {name: channel, desc: channel}
required_filters: ["content_type = 'voice'"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

语音消息（content_type=3）条数。

#### 参考 SQL

```sql
select count(1) AS message_voice_count
from sitindw.dwd_social_message_di
where {partition}
  and content_type = 'voice'
```

#### 坑

- 按内容类型/发送角色过滤后计数；与 message_count（全部消息）口径不同，不能把各类型相加后重复当总量。

### message_video_count 视频消息条数

```yaml
metric: message_video_count
aliases: [视频消息条数]
domain: sitin
definition: 视频消息（content_type=4）条数
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_video_count}
entity_columns:
- {name: from_app_name, desc: from_app_name}
- {name: from_gender, desc: from_gender}
- {name: content_type, desc: content_type}
- {name: channel, desc: channel}
required_filters: ["content_type = 'video'"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

视频消息（content_type=4）条数。

#### 参考 SQL

```sql
select count(1) AS message_video_count
from sitindw.dwd_social_message_di
where {partition}
  and content_type = 'video'
```

#### 坑

- 按内容类型/发送角色过滤后计数；与 message_count（全部消息）口径不同，不能把各类型相加后重复当总量。

### message_gift_count 礼物消息条数

```yaml
metric: message_gift_count
aliases: [礼物消息条数]
domain: sitin
definition: 礼物消息（content_type=6）条数
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_gift_count}
entity_columns:
- {name: from_app_name, desc: from_app_name}
- {name: from_gender, desc: from_gender}
- {name: content_type, desc: content_type}
- {name: channel, desc: channel}
required_filters: ["content_type = 'gift'"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

礼物消息（content_type=6）条数。

#### 参考 SQL

```sql
select count(1) AS message_gift_count
from sitindw.dwd_social_message_di
where {partition}
  and content_type = 'gift'
```

#### 坑

- 按内容类型/发送角色过滤后计数；与 message_count（全部消息）口径不同，不能把各类型相加后重复当总量。

### message_male_send_count 男方发送消息条数

```yaml
metric: message_male_send_count
aliases: [男方发送消息条数]
domain: sitin
definition: 男方（real_male）发送消息条数
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_male_send_count}
entity_columns:
- {name: from_app_name, desc: from_app_name}
- {name: from_gender, desc: from_gender}
- {name: content_type, desc: content_type}
- {name: channel, desc: channel}
required_filters: ["from_role = 'real_male'"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

男方（real_male）发送消息条数。

#### 参考 SQL

```sql
select count(1) AS message_male_send_count
from sitindw.dwd_social_message_di
where {partition}
  and from_role = 'real_male'
```

#### 坑

- 按内容类型/发送角色过滤后计数；与 message_count（全部消息）口径不同，不能把各类型相加后重复当总量。

### message_female_send_count 女方真人消息条数

```yaml
metric: message_female_send_count
aliases: [女方真人消息条数]
domain: sitin
definition: 女方真人（female_host）发送消息条数
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_female_send_count}
entity_columns:
- {name: from_app_name, desc: from_app_name}
- {name: from_gender, desc: from_gender}
- {name: content_type, desc: content_type}
- {name: channel, desc: channel}
required_filters: ["from_role = 'female_host'"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

女方真人（female_host）发送消息条数。

#### 参考 SQL

```sql
select count(1) AS message_female_send_count
from sitindw.dwd_social_message_di
where {partition}
  and from_role = 'female_host'
```

#### 坑

- 按内容类型/发送角色过滤后计数；与 message_count（全部消息）口径不同，不能把各类型相加后重复当总量。

### message_dh_send_count 数字人消息条数

```yaml
metric: message_dh_send_count
aliases: [数字人消息条数]
domain: sitin
definition: 数字人（dh）发送消息条数
source_table: sitindw.dwd_social_message_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(1) AS message_dh_send_count}
entity_columns:
- {name: from_app_name, desc: from_app_name}
- {name: from_gender, desc: from_gender}
- {name: content_type, desc: content_type}
- {name: channel, desc: channel}
required_filters: ["from_role = 'dh'"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

数字人（dh）发送消息条数。

#### 参考 SQL

```sql
select count(1) AS message_dh_send_count
from sitindw.dwd_social_message_di
where {partition}
  and from_role = 'dh'
```

#### 坑

- 按内容类型/发送角色过滤后计数；与 message_count（全部消息）口径不同，不能把各类型相加后重复当总量。

### call_duration_total 通话总时长（秒）

```yaml
metric: call_duration_total
aliases: [通话总时长（秒）, 通话总时长]
domain: sitin
definition: 已结算（PAID）通话的时长合计（秒）
source_table: sitindw.dwd_social_call_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(call_duration) AS call_duration_total}
entity_columns:
- {name: app_name, desc: app_name}
- {name: order_type, desc: order_type}
- {name: status, desc: status}
required_filters: ["status = 'PAID'", "order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

通话时长合计（秒）。

#### 参考 SQL

```sql
select sum(call_duration) AS call_duration_total
from sitindw.dwd_social_call_di
where {partition}
  and status = 'PAID'
  and order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
```

#### 坑

- call_duration 为加通时长；MISS_CALL/异常 -1 需先过滤，建议按 status=PAID 使用。 按订单类型/状态过滤后使用；卡片默认锁定 status = PAID，排除未接通与异常 -1 时长。

### call_duration_avg 平均通话时长（秒）

```yaml
metric: call_duration_avg
aliases: [平均通话时长（秒）, 平均通话时长]
domain: sitin
definition: 已结算（PAID）通话的平均时长（秒/单）
source_table: sitindw.dwd_social_call_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: avg(call_duration) AS call_duration_avg}
entity_columns:
- {name: app_name, desc: app_name}
- {name: order_type, desc: order_type}
- {name: status, desc: status}
required_filters: ["status = 'PAID'", "order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

通话平均时长（秒/单）。

#### 参考 SQL

```sql
select avg(call_duration) AS call_duration_avg
from sitindw.dwd_social_call_di
where {partition}
  and status = 'PAID'
  and order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
```

#### 坑

- 按订单平均，不是按人；MISS_CALL 等未接通订单会拉低均值，需按 status=PAID 过滤。 按订单类型/状态过滤后使用；卡片默认锁定 status = PAID，排除未接通与异常 -1 时长。

### call_free_duration_total 免费通话总时长（秒）

```yaml
metric: call_free_duration_total
aliases: [免费通话总时长（秒）, 免费通话总时长]
domain: sitin
definition: 已结算（PAID）免费通话的时长合计（秒）
source_table: sitindw.dwd_social_call_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(free_call_duration) AS call_free_duration_total}
entity_columns:
- {name: app_name, desc: app_name}
- {name: order_type, desc: order_type}
- {name: status, desc: status}
required_filters: ["status = 'PAID'", "order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

免费通话时长合计（秒）。

#### 参考 SQL

```sql
select sum(free_call_duration) AS call_free_duration_total
from sitindw.dwd_social_call_di
where {partition}
  and status = 'PAID'
  and order_type IN ('VIDEO_CALL','VOICE_CALL','MOCK_VIDEO')
```

#### 坑

- 只统计实际产生的免费时长；与付费金额无关。 按订单类型/状态过滤后使用；卡片默认锁定 status = PAID，排除未接通与异常 -1 时长。

### xmp_impressions XMP 展示数

```yaml
metric: xmp_impressions
aliases: [XMP 展示数]
domain: sitin
definition: XMP 广告展示次数
source_table: sitindw.dwd_traffic_xmp_ad_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(impressions) AS xmp_impressions}
entity_columns:
- {name: channel, desc: channel}
- {name: app_name, desc: app_name}
- {name: platform, desc: platform}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

XMP 广告展示次数。

#### 参考 SQL

```sql
select sum(impressions) AS xmp_impressions
from sitindw.dwd_traffic_xmp_ad_di
where {partition}
```

#### 坑

- 按广告维度汇总；比率字段（ctr/cpc/cpm/roas）不能直接 sum，需用分量重算。

### xmp_clicks XMP 点击数

```yaml
metric: xmp_clicks
aliases: [XMP 点击数]
domain: sitin
definition: XMP 广告点击数
source_table: sitindw.dwd_traffic_xmp_ad_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(clicks) AS xmp_clicks}
entity_columns:
- {name: channel, desc: channel}
- {name: app_name, desc: app_name}
- {name: platform, desc: platform}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

XMP 广告点击数。

#### 参考 SQL

```sql
select sum(clicks) AS xmp_clicks
from sitindw.dwd_traffic_xmp_ad_di
where {partition}
```

#### 坑

- 按广告维度汇总；比率字段（ctr/cpc/cpm/roas）不能直接 sum，需用分量重算。

### xmp_installs XMP 安装数

```yaml
metric: xmp_installs
aliases: [XMP 安装数]
domain: sitin
definition: XMP 归因安装数
source_table: sitindw.dwd_traffic_xmp_ad_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(installs) AS xmp_installs}
entity_columns:
- {name: channel, desc: channel}
- {name: app_name, desc: app_name}
- {name: platform, desc: platform}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

XMP 归因安装数。

#### 参考 SQL

```sql
select sum(installs) AS xmp_installs
from sitindw.dwd_traffic_xmp_ad_di
where {partition}
```

#### 坑

- 按广告维度汇总；比率字段（ctr/cpc/cpm/roas）不能直接 sum，需用分量重算。

### xmp_purchase_value XMP 购买金额

```yaml
metric: xmp_purchase_value
aliases: [XMP 购买金额]
domain: sitin
definition: XMP 平台购买金额（美元）
source_table: sitindw.dwd_traffic_xmp_ad_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(purchase_value) AS xmp_purchase_value}
entity_columns:
- {name: channel, desc: channel}
- {name: app_name, desc: app_name}
- {name: platform, desc: platform}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

XMP 平台购买金额（美元）。

#### 参考 SQL

```sql
select sum(purchase_value) AS xmp_purchase_value
from sitindw.dwd_traffic_xmp_ad_di
where {partition}
```

#### 坑

- 按广告维度汇总；比率字段（ctr/cpc/cpm/roas）不能直接 sum，需用分量重算。

### xmp_af_profit XMP AppsFlyer 利润

```yaml
metric: xmp_af_profit
aliases: [XMP AppsFlyer 利润]
domain: sitin
definition: AppsFlyer 回传利润（美元）
source_table: sitindw.dwd_traffic_xmp_ad_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(af_profit) AS xmp_af_profit}
entity_columns:
- {name: channel, desc: channel}
- {name: app_name, desc: app_name}
- {name: platform, desc: platform}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

AppsFlyer 回传利润（美元）。

#### 参考 SQL

```sql
select sum(af_profit) AS xmp_af_profit
from sitindw.dwd_traffic_xmp_ad_di
where {partition}
```

#### 坑

- 按广告维度汇总；比率字段（ctr/cpc/cpm/roas）不能直接 sum，需用分量重算。

### ug_installs 投放安装数

```yaml
metric: ug_installs
aliases: [投放安装数]
domain: sitin
definition: 广告计划层（level='campaign'）的安装数合计
source_table: sitindw.dws_ug_level_stat_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(installs) AS ug_installs}
entity_columns:
- {name: channel, desc: channel}
- {name: level, desc: level}
- {name: level_name, desc: level_name}
required_filters: [level = 'campaign'（锁定广告计划层，避免跨层级重复统计）]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

投放层级安装数合计。

#### 参考 SQL

```sql
select sum(installs) AS ug_installs
from sitindw.dws_ug_level_stat_di
where {partition}
  and level = 'campaign'
```

#### 坑

- 按投放层级汇总；level 有 account/campaign/adset/ad 四层，必须锁定 level=campaign，否则跨层级相加会重复统计。spend/impressions/clicks/installs/conversions/purchase_cnt/purchase_value 是可加列；revenue/new_revenue 是按 level_id 关联的，重复键行相同，**不能求和**（会翻倍）。roas 等比率字段不能 sum，需用 revenue/spend 重算。

### ug_purchase_value 投放购买金额

```yaml
metric: ug_purchase_value
aliases: [投放购买金额]
domain: sitin
definition: 广告计划层（level='campaign'）的购买金额（美元）
source_table: sitindw.dws_ug_level_stat_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(purchase_value) AS ug_purchase_value}
entity_columns:
- {name: channel, desc: channel}
- {name: level, desc: level}
- {name: level_name, desc: level_name}
required_filters: [level = 'campaign'（锁定广告计划层，避免跨层级重复统计）]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

投放层级购买金额（美元）。

#### 参考 SQL

```sql
select sum(purchase_value) AS ug_purchase_value
from sitindw.dws_ug_level_stat_di
where {partition}
  and level = 'campaign'
```

#### 坑

- 按投放层级汇总；level 有 account/campaign/adset/ad 四层，必须锁定 level=campaign，否则跨层级相加会重复统计。spend/impressions/clicks/installs/conversions/purchase_cnt/purchase_value 是可加列；revenue/new_revenue 是按 level_id 关联的，重复键行相同，**不能求和**（会翻倍）。roas 等比率字段不能 sum，需用 revenue/spend 重算。


### coin_income 金币收入

```yaml
metric: coin_income
aliases: [金币收入]
domain: sitin
definition: 金币流水中的收入方向（op_type=1）金币合计
source_table: sitindw.dwd_currency_flow_di
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: sum(coin_value) AS coin_income}
entity_columns:
- {name: type, desc: type}
required_filters: ["op_type = 1"]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

金币流水中的收入方向（op_type=1）金币合计。

#### 参考 SQL

```sql
select sum(coin_value) AS coin_income
from sitindw.dwd_currency_flow_di
where {partition}
  and op_type = 1
```

#### 坑

- 一行一条金币流水；op_type=1 为收入、2 为支出，不要把收支混加；与 coin_consume（支出）口径相反。

## 女端画像宽表 指标（dws_female_profile_wide_df · fw 自动补充）

### fw_online_duration_1d 当日在线时长，秒（dws_user_pwa_be

```yaml
metric: fw_online_duration_1d
aliases: []
domain: sitin
definition: 当日在线时长，秒（dws_user_pwa_behavior_di.online_duration 合计）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(online_duration_1d) AS fw_online_duration_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日在线时长，秒（dws_user_pwa_behavior_di.online_duration 合计）。

#### 参考 SQL

```sql
select sum(online_duration_1d) AS fw_online_duration_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_online_duration_7d 近 7 日在线时长，秒（online_durat

```yaml
metric: fw_online_duration_7d
aliases: []
domain: sitin
definition: 近 7 日在线时长，秒（online_duration 合计，含当天）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(online_duration_7d) AS fw_online_duration_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日在线时长，秒（online_duration 合计，含当天）。

#### 参考 SQL

```sql
select sum(online_duration_7d) AS fw_online_duration_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_online_duration_30d 近 30 日在线时长，秒（online_dura

```yaml
metric: fw_online_duration_30d
aliases: []
domain: sitin
definition: 近 30 日在线时长，秒（online_duration 合计，含当天）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(online_duration_30d) AS fw_online_duration_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日在线时长，秒（online_duration 合计，含当天）。

#### 参考 SQL

```sql
select sum(online_duration_30d) AS fw_online_duration_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_live_online_duration_1d 当日 Live 开播在线时长，秒（live_on

```yaml
metric: fw_live_online_duration_1d
aliases: []
domain: sitin
definition: 当日 Live 开播在线时长，秒（live_online_duration 合计）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(live_online_duration_1d) AS fw_live_online_duration_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日 Live 开播在线时长，秒（live_online_duration 合计）。

#### 参考 SQL

```sql
select sum(live_online_duration_1d) AS fw_live_online_duration_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_live_online_duration_7d 近 7 日 Live 开播在线时长，秒（含当天）

```yaml
metric: fw_live_online_duration_7d
aliases: []
domain: sitin
definition: 近 7 日 Live 开播在线时长，秒（含当天）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(live_online_duration_7d) AS fw_live_online_duration_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日 Live 开播在线时长，秒（含当天）。

#### 参考 SQL

```sql
select sum(live_online_duration_7d) AS fw_live_online_duration_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_live_online_duration_30d 近 30 日 Live 开播在线时长，秒（含当天

```yaml
metric: fw_live_online_duration_30d
aliases: []
domain: sitin
definition: 近 30 日 Live 开播在线时长，秒（含当天）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(live_online_duration_30d) AS fw_live_online_duration_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日 Live 开播在线时长，秒（含当天）。

#### 参考 SQL

```sql
select sum(live_online_duration_30d) AS fw_live_online_duration_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_active_days_7d 近 7 日活跃天数：online_duratio

```yaml
metric: fw_active_days_7d
aliases: []
domain: sitin
definition: 近 7 日活跃天数：online_duration > 0 的去重业务日数（0~7）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(active_days_7d) AS fw_active_days_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日活跃天数：online_duration > 0 的去重业务日数（0~7）。

#### 参考 SQL

```sql
select sum(active_days_7d) AS fw_active_days_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_active_days_30d 近 30 日活跃天数：online_durati

```yaml
metric: fw_active_days_30d
aliases: []
domain: sitin
definition: 近 30 日活跃天数：online_duration > 0 的去重业务日数（0~30）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(active_days_30d) AS fw_active_days_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日活跃天数：online_duration > 0 的去重业务日数（0~30）。

#### 参考 SQL

```sql
select sum(active_days_30d) AS fw_active_days_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_live_days_7d 近 7 日开播天数：live_online_du

```yaml
metric: fw_live_days_7d
aliases: []
domain: sitin
definition: 近 7 日开播天数：live_online_duration > 0 的去重业务日数（0~7）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(live_days_7d) AS fw_live_days_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日开播天数：live_online_duration > 0 的去重业务日数（0~7）。

#### 参考 SQL

```sql
select sum(live_days_7d) AS fw_live_days_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_live_days_30d 近 30 日开播天数：live_online_d

```yaml
metric: fw_live_days_30d
aliases: []
domain: sitin
definition: 近 30 日开播天数：live_online_duration > 0 的去重业务日数（0~30）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(live_days_30d) AS fw_live_days_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日开播天数：live_online_duration > 0 的去重业务日数（0~30）。

#### 参考 SQL

```sql
select sum(live_days_30d) AS fw_live_days_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_is_ig_active_1d 当日是否 IG 活跃：当日存在已闭合 IG 平台

```yaml
metric: fw_is_ig_active_1d
aliases: []
domain: sitin
definition: 当日是否 IG 活跃：当日存在已闭合 IG 平台在线会话为 1，否则为 0
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(is_ig_active_1d) AS fw_is_ig_active_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日是否 IG 活跃：当日存在已闭合 IG 平台在线会话为 1，否则为 0。

#### 参考 SQL

```sql
select sum(is_ig_active_1d) AS fw_is_ig_active_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_ig_online_duration_7d 近 7 日 IG 托管会话在线总秒数（dwd_s

```yaml
metric: fw_ig_online_duration_7d
aliases: []
domain: sitin
definition: 近 7 日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(ig_online_duration_7d) AS fw_ig_online_duration_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG）。

#### 参考 SQL

```sql
select sum(ig_online_duration_7d) AS fw_ig_online_duration_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_total_income_usd_1d 当日总创收，美元：剔除 10 类系统奖励与 mo

```yaml
metric: fw_total_income_usd_1d
aliases: []
domain: sitin
definition: 当日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(total_income_usd_1d) AS fw_total_income_usd_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计。

#### 参考 SQL

```sql
select sum(total_income_usd_1d) AS fw_total_income_usd_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_total_income_usd_7d 近 7 日总创收，美元：剔除 10 类系统奖励与

```yaml
metric: fw_total_income_usd_7d
aliases: []
domain: sitin
definition: 近 7 日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(total_income_usd_7d) AS fw_total_income_usd_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计。

#### 参考 SQL

```sql
select sum(total_income_usd_7d) AS fw_total_income_usd_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_total_income_usd_30d 近 30 日总创收，美元：剔除 10 类系统奖励

```yaml
metric: fw_total_income_usd_30d
aliases: []
domain: sitin
definition: 近 30 日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(total_income_usd_30d) AS fw_total_income_usd_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日总创收，美元：剔除 10 类系统奖励与 mock 后的正向余额流水合计。

#### 参考 SQL

```sql
select sum(total_income_usd_30d) AS fw_total_income_usd_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_income_usd_1d 当日视频创收，美元：change_type = 

```yaml
metric: fw_video_income_usd_1d
aliases: []
domain: sitin
definition: 当日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_income_usd_1d) AS fw_video_income_usd_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计。

#### 参考 SQL

```sql
select sum(video_income_usd_1d) AS fw_video_income_usd_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_income_usd_7d 近 7 日视频创收，美元：change_type

```yaml
metric: fw_video_income_usd_7d
aliases: []
domain: sitin
definition: 近 7 日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_income_usd_7d) AS fw_video_income_usd_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计。

#### 参考 SQL

```sql
select sum(video_income_usd_7d) AS fw_video_income_usd_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_income_usd_30d 近 30 日视频创收，美元：change_typ

```yaml
metric: fw_video_income_usd_30d
aliases: []
domain: sitin
definition: 近 30 日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_income_usd_30d) AS fw_video_income_usd_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日视频创收，美元：change_type = VIDEO_CALL 的正向余额流水合计。

#### 参考 SQL

```sql
select sum(video_income_usd_30d) AS fw_video_income_usd_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_message_income_usd_1d 当日消息创收，美元：change_type 为 

```yaml
metric: fw_message_income_usd_1d
aliases: []
domain: sitin
definition: 当日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(message_income_usd_1d) AS fw_message_income_usd_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计。

#### 参考 SQL

```sql
select sum(message_income_usd_1d) AS fw_message_income_usd_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_message_income_usd_7d 近 7 日消息创收，美元：change_type

```yaml
metric: fw_message_income_usd_7d
aliases: []
domain: sitin
definition: 近 7 日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(message_income_usd_7d) AS fw_message_income_usd_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计。

#### 参考 SQL

```sql
select sum(message_income_usd_7d) AS fw_message_income_usd_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_message_income_usd_30d 近 30 日消息创收，美元：change_typ

```yaml
metric: fw_message_income_usd_30d
aliases: []
domain: sitin
definition: 近 30 日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(message_income_usd_30d) AS fw_message_income_usd_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日消息创收，美元：change_type 为 MESSAGE_TEXT、PWA4、INS_MESSAGE_TEXT 的正向余额流水合计。

#### 参考 SQL

```sql
select sum(message_income_usd_30d) AS fw_message_income_usd_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_withdraw_apply_amount_usd_1d 当日提现申请金额，美元：按创建日归集、全部状态、

```yaml
metric: fw_withdraw_apply_amount_usd_1d
aliases: []
domain: sitin
definition: 当日提现申请金额，美元：按创建日归集、全部状态、含 0 金额
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(withdraw_apply_amount_usd_1d) AS fw_withdraw_apply_amount_usd_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日提现申请金额，美元：按创建日归集、全部状态、含 0 金额。

#### 参考 SQL

```sql
select sum(withdraw_apply_amount_usd_1d) AS fw_withdraw_apply_amount_usd_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_withdraw_apply_amount_usd_7d 近 7 日提现申请金额，美元：全部状态、含 0 

```yaml
metric: fw_withdraw_apply_amount_usd_7d
aliases: []
domain: sitin
definition: 近 7 日提现申请金额，美元：全部状态、含 0 金额
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(withdraw_apply_amount_usd_7d) AS fw_withdraw_apply_amount_usd_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日提现申请金额，美元：全部状态、含 0 金额。

#### 参考 SQL

```sql
select sum(withdraw_apply_amount_usd_7d) AS fw_withdraw_apply_amount_usd_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_withdraw_apply_amount_usd_30d 近 30 日提现申请金额，美元：全部状态、含 0

```yaml
metric: fw_withdraw_apply_amount_usd_30d
aliases: []
domain: sitin
definition: 近 30 日提现申请金额，美元：全部状态、含 0 金额
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(withdraw_apply_amount_usd_30d) AS fw_withdraw_apply_amount_usd_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日提现申请金额，美元：全部状态、含 0 金额。

#### 参考 SQL

```sql
select sum(withdraw_apply_amount_usd_30d) AS fw_withdraw_apply_amount_usd_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_withdraw_apply_cnt_7d 近 7 日提现申请单数（全部状态，含 0 金额）

```yaml
metric: fw_withdraw_apply_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日提现申请单数（全部状态，含 0 金额）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(withdraw_apply_cnt_7d) AS fw_withdraw_apply_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日提现申请单数（全部状态，含 0 金额）。

#### 参考 SQL

```sql
select sum(withdraw_apply_cnt_7d) AS fw_withdraw_apply_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_cum_withdraw_amount_usd 截至 bizdate 全历史累计提现金额，美元（

```yaml
metric: fw_cum_withdraw_amount_usd
aliases: []
domain: sitin
definition: 截至 bizdate 全历史累计提现金额，美元（遍历 pt <= bizdate 全部提现分区；全部状态，含被拒/失败/待审，与 ads_pwa_activity_di
  成材口径一致）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(cum_withdraw_amount_usd) AS fw_cum_withdraw_amount_usd
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

截至 bizdate 全历史累计提现金额，美元（遍历 pt <= bizdate 全部提现分区；全部状态，含被拒/失败/待审，与 ads_pwa_activity_di 成材口径一致）。

#### 参考 SQL

```sql
select sum(cum_withdraw_amount_usd) AS fw_cum_withdraw_amount_usd
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_is_chengcai 是否已成材：全部状态的累计提现金额 >= 50 

```yaml
metric: fw_is_chengcai
aliases: []
domain: sitin
definition: 是否已成材：全部状态的累计提现金额 >= 50 美元为 1，否则为 0（与 ads_pwa_activity_di.chengcai_new_users
  同口径）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(is_chengcai) AS fw_is_chengcai
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

是否已成材：全部状态的累计提现金额 >= 50 美元为 1，否则为 0（与 ads_pwa_activity_di.chengcai_new_users 同口径）。

#### 参考 SQL

```sql
select sum(is_chengcai) AS fw_is_chengcai
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_ring_exposure_count_1d 当日恋爱铃被曝光次数（记在被展示女端行）

```yaml
metric: fw_video_ring_exposure_count_1d
aliases: []
domain: sitin
definition: 当日恋爱铃被曝光次数（记在被展示女端行）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_exposure_count_1d) AS fw_video_ring_exposure_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日恋爱铃被曝光次数（记在被展示女端行）。

#### 参考 SQL

```sql
select sum(video_ring_exposure_count_1d) AS fw_video_ring_exposure_count_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_ring_exposure_count_7d 近 7 日恋爱铃被曝光次数

```yaml
metric: fw_video_ring_exposure_count_7d
aliases: []
domain: sitin
definition: 近 7 日恋爱铃被曝光次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_exposure_count_7d) AS fw_video_ring_exposure_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日恋爱铃被曝光次数。

#### 参考 SQL

```sql
select sum(video_ring_exposure_count_7d) AS fw_video_ring_exposure_count_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_ring_exposure_count_30d 近 30 日恋爱铃被曝光次数

```yaml
metric: fw_video_ring_exposure_count_30d
aliases: []
domain: sitin
definition: 近 30 日恋爱铃被曝光次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_exposure_count_30d) AS fw_video_ring_exposure_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日恋爱铃被曝光次数。

#### 参考 SQL

```sql
select sum(video_ring_exposure_count_30d) AS fw_video_ring_exposure_count_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_ring_click_count_1d 当日恋爱铃被点击次数

```yaml
metric: fw_video_ring_click_count_1d
aliases: []
domain: sitin
definition: 当日恋爱铃被点击次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_click_count_1d) AS fw_video_ring_click_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日恋爱铃被点击次数。

#### 参考 SQL

```sql
select sum(video_ring_click_count_1d) AS fw_video_ring_click_count_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_ring_click_count_7d 近 7 日恋爱铃被点击次数

```yaml
metric: fw_video_ring_click_count_7d
aliases: []
domain: sitin
definition: 近 7 日恋爱铃被点击次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_click_count_7d) AS fw_video_ring_click_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日恋爱铃被点击次数。

#### 参考 SQL

```sql
select sum(video_ring_click_count_7d) AS fw_video_ring_click_count_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_ring_click_count_30d 近 30 日恋爱铃被点击次数

```yaml
metric: fw_video_ring_click_count_30d
aliases: []
domain: sitin
definition: 近 30 日恋爱铃被点击次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_click_count_30d) AS fw_video_ring_click_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日恋爱铃被点击次数。

#### 参考 SQL

```sql
select sum(video_ring_click_count_30d) AS fw_video_ring_click_count_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_connect_receive_cnt_1d 当日收到视频来电次数（被叫主口径）：order_

```yaml
metric: fw_video_connect_receive_cnt_1d
aliases: []
domain: sitin
definition: 当日收到视频来电次数（被叫主口径）：order_type = VIDEO_CALL、create_user_id = male_user_id、status
  <> CALL_BACK，且 reason_type 不在 FEMALE_BUSY、MALE_CANCEL_WITHIN_5S、INIT_MALE_CANCEL
  内
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_receive_cnt_1d) AS fw_video_connect_receive_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日收到视频来电次数（被叫主口径）：order_type = VIDEO_CALL、create_user_id = male_user_id、status <> CALL_BACK，且 reason_type 不在 FEMALE_BUSY、MALE_CANCEL_WITHIN_5S、INIT_MALE_CANCEL 内。

#### 参考 SQL

```sql
select sum(video_connect_receive_cnt_1d) AS fw_video_connect_receive_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_connect_receive_cnt_7d 近 7 日收到视频来电次数（被叫主口径）

```yaml
metric: fw_video_connect_receive_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日收到视频来电次数（被叫主口径）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_receive_cnt_7d) AS fw_video_connect_receive_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日收到视频来电次数（被叫主口径）。

#### 参考 SQL

```sql
select sum(video_connect_receive_cnt_7d) AS fw_video_connect_receive_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_connect_receive_cnt_30d 近 30 日收到视频来电次数（被叫主口径）

```yaml
metric: fw_video_connect_receive_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日收到视频来电次数（被叫主口径）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_receive_cnt_30d) AS fw_video_connect_receive_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日收到视频来电次数（被叫主口径）。

#### 参考 SQL

```sql
select sum(video_connect_receive_cnt_30d) AS fw_video_connect_receive_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_receive_video_count_1d 当日在线收到系统分发视频次数（行为日表触达口径，

```yaml
metric: fw_receive_video_count_1d
aliases: []
domain: sitin
definition: 当日在线收到系统分发视频次数（行为日表触达口径，含 mock）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(receive_video_count_1d) AS fw_receive_video_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日在线收到系统分发视频次数（行为日表触达口径，含 mock）。

#### 参考 SQL

```sql
select sum(receive_video_count_1d) AS fw_receive_video_count_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_receive_video_count_7d 近 7 日在线收到系统分发视频次数（含 mock

```yaml
metric: fw_receive_video_count_7d
aliases: []
domain: sitin
definition: 近 7 日在线收到系统分发视频次数（含 mock）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(receive_video_count_7d) AS fw_receive_video_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日在线收到系统分发视频次数（含 mock）。

#### 参考 SQL

```sql
select sum(receive_video_count_7d) AS fw_receive_video_count_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_receive_video_count_30d 近 30 日在线收到系统分发视频次数（含 moc

```yaml
metric: fw_receive_video_count_30d
aliases: []
domain: sitin
definition: 近 30 日在线收到系统分发视频次数（含 mock）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(receive_video_count_30d) AS fw_receive_video_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日在线收到系统分发视频次数（含 mock）。

#### 参考 SQL

```sql
select sum(receive_video_count_30d) AS fw_receive_video_count_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_accept_cnt_1d 当日女用户接受视频次数：被叫分发口径且 call

```yaml
metric: fw_video_accept_cnt_1d
aliases: []
domain: sitin
definition: 当日女用户接受视频次数：被叫分发口径且 call_duration > 0
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_accept_cnt_1d) AS fw_video_accept_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日女用户接受视频次数：被叫分发口径且 call_duration > 0。

#### 参考 SQL

```sql
select sum(video_accept_cnt_1d) AS fw_video_accept_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_accept_cnt_7d 近 7 日女用户接受视频次数：被叫分发口径且 c

```yaml
metric: fw_video_accept_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日女用户接受视频次数：被叫分发口径且 call_duration > 0
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_accept_cnt_7d) AS fw_video_accept_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日女用户接受视频次数：被叫分发口径且 call_duration > 0。

#### 参考 SQL

```sql
select sum(video_accept_cnt_7d) AS fw_video_accept_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_accept_cnt_30d 近 30 日女用户接受视频次数：被叫分发口径且 

```yaml
metric: fw_video_accept_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日女用户接受视频次数：被叫分发口径且 call_duration > 0
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_accept_cnt_30d) AS fw_video_accept_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日女用户接受视频次数：被叫分发口径且 call_duration > 0。

#### 参考 SQL

```sql
select sum(video_accept_cnt_30d) AS fw_video_accept_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_reject_cnt_1d 当日拒接或超时未接受次数：被叫分发口径且 rea

```yaml
metric: fw_video_reject_cnt_1d
aliases: []
domain: sitin
definition: 当日拒接或超时未接受次数：被叫分发口径且 reason_type 为 FEMALE_CALL_REJECT、FEMALE_NO_RESPONSE、FEMALE_NO_RESPONSE_BACKEND
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_reject_cnt_1d) AS fw_video_reject_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日拒接或超时未接受次数：被叫分发口径且 reason_type 为 FEMALE_CALL_REJECT、FEMALE_NO_RESPONSE、FEMALE_NO_RESPONSE_BACKEND。

#### 参考 SQL

```sql
select sum(video_reject_cnt_1d) AS fw_video_reject_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_reject_cnt_7d 近 7 日拒接或超时未接受次数

```yaml
metric: fw_video_reject_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日拒接或超时未接受次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_reject_cnt_7d) AS fw_video_reject_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日拒接或超时未接受次数。

#### 参考 SQL

```sql
select sum(video_reject_cnt_7d) AS fw_video_reject_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_reject_cnt_30d 近 30 日拒接或超时未接受次数

```yaml
metric: fw_video_reject_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日拒接或超时未接受次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_reject_cnt_30d) AS fw_video_reject_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日拒接或超时未接受次数。

#### 参考 SQL

```sql
select sum(video_reject_cnt_30d) AS fw_video_reject_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_connect_succ_cnt_1d 当日视频接通次数：被叫分发口径且 call_du

```yaml
metric: fw_video_connect_succ_cnt_1d
aliases: []
domain: sitin
definition: 当日视频接通次数：被叫分发口径且 call_duration > 0（与 video_accept_cnt_1d 同口径）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_succ_cnt_1d) AS fw_video_connect_succ_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日视频接通次数：被叫分发口径且 call_duration > 0（与 video_accept_cnt_1d 同口径）。

#### 参考 SQL

```sql
select sum(video_connect_succ_cnt_1d) AS fw_video_connect_succ_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_connect_succ_cnt_7d 近 7 日视频接通次数（与 video_acce

```yaml
metric: fw_video_connect_succ_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日视频接通次数（与 video_accept_cnt 同口径）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_succ_cnt_7d) AS fw_video_connect_succ_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日视频接通次数（与 video_accept_cnt 同口径）。

#### 参考 SQL

```sql
select sum(video_connect_succ_cnt_7d) AS fw_video_connect_succ_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_connect_succ_cnt_30d 近 30 日视频接通次数（与 video_acc

```yaml
metric: fw_video_connect_succ_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日视频接通次数（与 video_accept_cnt_30d 同口径）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_succ_cnt_30d) AS fw_video_connect_succ_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日视频接通次数（与 video_accept_cnt_30d 同口径）。

#### 参考 SQL

```sql
select sum(video_connect_succ_cnt_30d) AS fw_video_connect_succ_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_valid_connect_cnt_1d 当日有效视频通话接通次数：被叫分发口径、stat

```yaml
metric: fw_video_valid_connect_cnt_1d
aliases: []
domain: sitin
definition: 当日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_valid_connect_cnt_1d) AS fw_video_valid_connect_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000。

#### 参考 SQL

```sql
select sum(video_valid_connect_cnt_1d) AS fw_video_valid_connect_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_valid_connect_cnt_7d 近 7 日有效视频通话接通次数：被叫分发口径、s

```yaml
metric: fw_video_valid_connect_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_valid_connect_cnt_7d) AS fw_video_valid_connect_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000。

#### 参考 SQL

```sql
select sum(video_valid_connect_cnt_7d) AS fw_video_valid_connect_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_valid_connect_cnt_30d 近 30 日有效视频通话接通次数：被叫分发口径、

```yaml
metric: fw_video_valid_connect_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_valid_connect_cnt_30d) AS fw_video_valid_connect_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日有效视频通话接通次数：被叫分发口径、status = PAID、5 <= call_duration < 10000。

#### 参考 SQL

```sql
select sum(video_valid_connect_cnt_30d) AS fw_video_valid_connect_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_connect_call_duration_1d 当日视频通话有效总时长，秒：被叫分发口径且 0 

```yaml
metric: fw_video_connect_call_duration_1d
aliases: []
domain: sitin
definition: 当日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_call_duration_1d) AS fw_video_connect_call_duration_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计。

#### 参考 SQL

```sql
select sum(video_connect_call_duration_1d) AS fw_video_connect_call_duration_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_connect_call_duration_7d 近 7 日视频通话有效总时长，秒：被叫分发口径且

```yaml
metric: fw_video_connect_call_duration_7d
aliases: []
domain: sitin
definition: 近 7 日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_call_duration_7d) AS fw_video_connect_call_duration_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计。

#### 参考 SQL

```sql
select sum(video_connect_call_duration_7d) AS fw_video_connect_call_duration_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_video_connect_call_duration_30d 近 30 日视频通话有效总时长，秒：被叫分发口径

```yaml
metric: fw_video_connect_call_duration_30d
aliases: []
domain: sitin
definition: 近 30 日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_call_duration_30d) AS fw_video_connect_call_duration_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日视频通话有效总时长，秒：被叫分发口径且 0 < call_duration < 10000 的时长合计。

#### 参考 SQL

```sql
select sum(video_connect_call_duration_30d) AS fw_video_connect_call_duration_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_avg_video_connect_call_duration_1d 当日平均视频通话时长，秒：video_conne

```yaml
metric: fw_avg_video_connect_call_duration_1d
aliases: []
domain: sitin
definition: 当日平均视频通话时长，秒：video_connect_call_duration_1d 除以同口径接通次数（0<call_duration<10000），分母为
  0 时为 NULL
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(avg_video_connect_call_duration_1d) AS fw_avg_video_connect_call_duration_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日平均视频通话时长，秒：video_connect_call_duration_1d 除以同口径接通次数（0<call_duration<10000），分母为 0 时为 NULL。

#### 参考 SQL

```sql
select sum(avg_video_connect_call_duration_1d) AS fw_avg_video_connect_call_duration_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_avg_video_connect_call_duration_7d 近 7 日平均视频通话时长，秒：video_co

```yaml
metric: fw_avg_video_connect_call_duration_7d
aliases: []
domain: sitin
definition: 近 7 日平均视频通话时长，秒：video_connect_call_duration_7d 除以同口径接通次数（0<call_duration<10000），分母为
  0 时为 NULL
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(avg_video_connect_call_duration_7d) AS fw_avg_video_connect_call_duration_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日平均视频通话时长，秒：video_connect_call_duration_7d 除以同口径接通次数（0<call_duration<10000），分母为 0 时为 NULL。

#### 参考 SQL

```sql
select sum(avg_video_connect_call_duration_7d) AS fw_avg_video_connect_call_duration_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_avg_video_connect_call_duration_30d 近 30 日平均视频通话时长，秒：video_c

```yaml
metric: fw_avg_video_connect_call_duration_30d
aliases: []
domain: sitin
definition: 近 30 日平均视频通话时长，秒：video_connect_call_duration_30d 除以同口径接通次数（0<call_duration<10000），分母为
  0 时为 NULL
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(avg_video_connect_call_duration_30d) AS fw_avg_video_connect_call_duration_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日平均视频通话时长，秒：video_connect_call_duration_30d 除以同口径接通次数（0<call_duration<10000），分母为 0 时为 NULL。

#### 参考 SQL

```sql
select sum(avg_video_connect_call_duration_30d) AS fw_avg_video_connect_call_duration_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_chat_round_cnt_7d 近 7 日总对话轮数：女方发言段后紧接男方发言计

```yaml
metric: fw_chat_round_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(chat_round_cnt_7d) AS fw_chat_round_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计。

#### 参考 SQL

```sql
select sum(chat_round_cnt_7d) AS fw_chat_round_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_chat_uv_7d 近 7 日对话会话数（distinct chat

```yaml
metric: fw_chat_uv_7d
aliases: []
domain: sitin
definition: 近 7 日对话会话数（distinct chat_id）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(chat_uv_7d) AS fw_chat_uv_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日对话会话数（distinct chat_id）。

#### 参考 SQL

```sql
select sum(chat_uv_7d) AS fw_chat_uv_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_reply_uv_7d 近 7 日被回复过至少 1 轮的会话数

```yaml
metric: fw_reply_uv_7d
aliases: []
domain: sitin
definition: 近 7 日被回复过至少 1 轮的会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_uv_7d) AS fw_reply_uv_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日被回复过至少 1 轮的会话数。

#### 参考 SQL

```sql
select sum(reply_uv_7d) AS fw_reply_uv_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_reply_10_rounds_uv_7d 近 7 日回复轮数 >= 10 的会话数

```yaml
metric: fw_reply_10_rounds_uv_7d
aliases: []
domain: sitin
definition: 近 7 日回复轮数 >= 10 的会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_10_rounds_uv_7d) AS fw_reply_10_rounds_uv_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日回复轮数 >= 10 的会话数。

#### 参考 SQL

```sql
select sum(reply_10_rounds_uv_7d) AS fw_reply_10_rounds_uv_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_reply_50_rounds_uv_7d 近 7 日回复轮数 >= 50 的会话数

```yaml
metric: fw_reply_50_rounds_uv_7d
aliases: []
domain: sitin
definition: 近 7 日回复轮数 >= 50 的会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_50_rounds_uv_7d) AS fw_reply_50_rounds_uv_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日回复轮数 >= 50 的会话数。

#### 参考 SQL

```sql
select sum(reply_50_rounds_uv_7d) AS fw_reply_50_rounds_uv_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_receive_msg_cnt_1d 当日收到消息数（黄红探针加社交卡）：男方 rea

```yaml
metric: fw_receive_msg_cnt_1d
aliases: []
domain: sitin
definition: 当日收到消息数（黄红探针加社交卡）：男方 real_male 消息挂黄红或探针任务，加 social_auth 任务数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(receive_msg_cnt_1d) AS fw_receive_msg_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日收到消息数（黄红探针加社交卡）：男方 real_male 消息挂黄红或探针任务，加 social_auth 任务数。

#### 参考 SQL

```sql
select sum(receive_msg_cnt_1d) AS fw_receive_msg_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_receive_msg_cnt_7d 近 7 日收到消息数（黄红探针加社交卡）

```yaml
metric: fw_receive_msg_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日收到消息数（黄红探针加社交卡）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(receive_msg_cnt_7d) AS fw_receive_msg_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日收到消息数（黄红探针加社交卡）。

#### 参考 SQL

```sql
select sum(receive_msg_cnt_7d) AS fw_receive_msg_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_receive_msg_cnt_30d 近 30 日收到消息数（黄红探针加社交卡）

```yaml
metric: fw_receive_msg_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日收到消息数（黄红探针加社交卡）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(receive_msg_cnt_30d) AS fw_receive_msg_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日收到消息数（黄红探针加社交卡）。

#### 参考 SQL

```sql
select sum(receive_msg_cnt_30d) AS fw_receive_msg_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_replied_msg_cnt_1d 当日已回复条数：有 report-reply 且

```yaml
metric: fw_replied_msg_cnt_1d
aliases: []
domain: sitin
definition: 当日已回复条数：有 report-reply 且该消息探针未超时算已回复
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(replied_msg_cnt_1d) AS fw_replied_msg_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日已回复条数：有 report-reply 且该消息探针未超时算已回复。

#### 参考 SQL

```sql
select sum(replied_msg_cnt_1d) AS fw_replied_msg_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_replied_msg_cnt_7d 近 7 日已回复条数：有 report-repl

```yaml
metric: fw_replied_msg_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日已回复条数：有 report-reply 且该消息探针未超时算已回复
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(replied_msg_cnt_7d) AS fw_replied_msg_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日已回复条数：有 report-reply 且该消息探针未超时算已回复。

#### 参考 SQL

```sql
select sum(replied_msg_cnt_7d) AS fw_replied_msg_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_replied_msg_cnt_30d 近 30 日已回复条数：有 report-rep

```yaml
metric: fw_replied_msg_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日已回复条数：有 report-reply 且该消息探针未超时算已回复
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(replied_msg_cnt_30d) AS fw_replied_msg_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日已回复条数：有 report-reply 且该消息探针未超时算已回复。

#### 参考 SQL

```sql
select sum(replied_msg_cnt_30d) AS fw_replied_msg_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_avg_reply_interval_sec_1d 当日平均回复间隔，秒：仅黄红探针、排除探针超时与

```yaml
metric: fw_avg_reply_interval_sec_1d
aliases: []
domain: sitin
definition: 当日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_1d）；无样本为 NULL
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(avg_reply_interval_sec_1d) AS fw_avg_reply_interval_sec_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_1d）；无样本为 NULL。

#### 参考 SQL

```sql
select sum(avg_reply_interval_sec_1d) AS fw_avg_reply_interval_sec_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_avg_reply_interval_sec_7d 近 7 日平均回复间隔，秒：仅黄红探针、排除探针

```yaml
metric: fw_avg_reply_interval_sec_7d
aliases: []
domain: sitin
definition: 近 7 日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_7d）；无样本为 NULL
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(avg_reply_interval_sec_7d) AS fw_avg_reply_interval_sec_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_7d）；无样本为 NULL。

#### 参考 SQL

```sql
select sum(avg_reply_interval_sec_7d) AS fw_avg_reply_interval_sec_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_avg_reply_interval_sec_30d 近 30 日平均回复间隔，秒：仅黄红探针、排除探

```yaml
metric: fw_avg_reply_interval_sec_30d
aliases: []
domain: sitin
definition: 近 30 日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_30d）；无样本为 NULL
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(avg_reply_interval_sec_30d) AS fw_avg_reply_interval_sec_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日平均回复间隔，秒：仅黄红探针、排除探针超时与负间隔，分母为有效回复数（replied_valid_cnt_30d）；无样本为 NULL。

#### 参考 SQL

```sql
select sum(avg_reply_interval_sec_30d) AS fw_avg_reply_interval_sec_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_concurrent_chat_male_uv_1d 当日并行会话男用户数：给该女发送净消息（cont

```yaml
metric: fw_concurrent_chat_male_uv_1d
aliases: []
domain: sitin
definition: 当日并行会话男用户数：给该女发送净消息（content_type <> 99）的去重男用户数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(concurrent_chat_male_uv_1d) AS fw_concurrent_chat_male_uv_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日并行会话男用户数：给该女发送净消息（content_type <> 99）的去重男用户数。

#### 参考 SQL

```sql
select sum(concurrent_chat_male_uv_1d) AS fw_concurrent_chat_male_uv_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_concurrent_chat_male_uv_7d 近 7 日并行会话男用户数：发送净消息的去重男用

```yaml
metric: fw_concurrent_chat_male_uv_7d
aliases: []
domain: sitin
definition: 近 7 日并行会话男用户数：发送净消息的去重男用户数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(concurrent_chat_male_uv_7d) AS fw_concurrent_chat_male_uv_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日并行会话男用户数：发送净消息的去重男用户数。

#### 参考 SQL

```sql
select sum(concurrent_chat_male_uv_7d) AS fw_concurrent_chat_male_uv_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_red_conv_cnt 当前红灯会话数：会话状态为 RED 的去重会话数

```yaml
metric: fw_red_conv_cnt
aliases: []
domain: sitin
definition: 当前红灯会话数：会话状态为 RED 的去重会话数（截至取数时点）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(red_conv_cnt) AS fw_red_conv_cnt
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当前红灯会话数：会话状态为 RED 的去重会话数（截至取数时点）。

#### 参考 SQL

```sql
select sum(red_conv_cnt) AS fw_red_conv_cnt
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_yellow_conv_cnt 当前黄灯会话数：会话状态为 YELLOW 的去重

```yaml
metric: fw_yellow_conv_cnt
aliases: []
domain: sitin
definition: 当前黄灯会话数：会话状态为 YELLOW 的去重会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(yellow_conv_cnt) AS fw_yellow_conv_cnt
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当前黄灯会话数：会话状态为 YELLOW 的去重会话数。

#### 参考 SQL

```sql
select sum(yellow_conv_cnt) AS fw_yellow_conv_cnt
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_dist_stopped_conv_cnt 当前停分发会话数：distribution_st

```yaml
metric: fw_dist_stopped_conv_cnt
aliases: []
domain: sitin
definition: 当前停分发会话数：distribution_stopped = true 的去重会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(dist_stopped_conv_cnt) AS fw_dist_stopped_conv_cnt
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当前停分发会话数：distribution_stopped = true 的去重会话数。

#### 参考 SQL

```sql
select sum(dist_stopped_conv_cnt) AS fw_dist_stopped_conv_cnt
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_earnings_paused_conv_cnt 当前暂停收益会话数：earnings_pause

```yaml
metric: fw_earnings_paused_conv_cnt
aliases: []
domain: sitin
definition: 当前暂停收益会话数：earnings_paused = true 的去重会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(earnings_paused_conv_cnt) AS fw_earnings_paused_conv_cnt
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当前暂停收益会话数：earnings_paused = true 的去重会话数。

#### 参考 SQL

```sql
select sum(earnings_paused_conv_cnt) AS fw_earnings_paused_conv_cnt
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_blocked_by_male_uv_7d 近 7 日被男用户拉黑的去重男用户数：未解除拉黑

```yaml
metric: fw_blocked_by_male_uv_7d
aliases: []
domain: sitin
definition: 近 7 日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(blocked_by_male_uv_7d) AS fw_blocked_by_male_uv_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重。

#### 参考 SQL

```sql
select sum(blocked_by_male_uv_7d) AS fw_blocked_by_male_uv_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_break_msg_cnt_1d 当日击穿次数（该女发起）：strategy 为 

```yaml
metric: fw_break_msg_cnt_1d
aliases: []
domain: sitin
definition: 当日击穿次数（该女发起）：strategy 为 pity_random、pity_random_v2 的消息条数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(break_msg_cnt_1d) AS fw_break_msg_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日击穿次数（该女发起）：strategy 为 pity_random、pity_random_v2 的消息条数。

#### 参考 SQL

```sql
select sum(break_msg_cnt_1d) AS fw_break_msg_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_break_male_uv_1d 当日击穿触达男用户数：被该女击穿的男用户去重数

```yaml
metric: fw_break_male_uv_1d
aliases: []
domain: sitin
definition: 当日击穿触达男用户数：被该女击穿的男用户去重数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(break_male_uv_1d) AS fw_break_male_uv_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日击穿触达男用户数：被该女击穿的男用户去重数。

#### 参考 SQL

```sql
select sum(break_male_uv_1d) AS fw_break_male_uv_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_day_dog_msg_cnt_1d 当日舔狗击穿消息数（该女发起，strategy 

```yaml
metric: fw_day_dog_msg_cnt_1d
aliases: []
domain: sitin
definition: 当日舔狗击穿消息数（该女发起，strategy = pity_random_v2）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(day_dog_msg_cnt_1d) AS fw_day_dog_msg_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日舔狗击穿消息数（该女发起，strategy = pity_random_v2）。

#### 参考 SQL

```sql
select sum(day_dog_msg_cnt_1d) AS fw_day_dog_msg_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_hour_dog_burst_cnt_1d 当日小时爆发舔狗次数：单小时内给同一男发 >= 

```yaml
metric: fw_hour_dog_burst_cnt_1d
aliases: []
domain: sitin
definition: 当日小时爆发舔狗次数：单小时内给同一男发 >= 2 条 pity_random_v2 消息的小时男用户组合数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(hour_dog_burst_cnt_1d) AS fw_hour_dog_burst_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日小时爆发舔狗次数：单小时内给同一男发 >= 2 条 pity_random_v2 消息的小时男用户组合数。

#### 参考 SQL

```sql
select sum(hour_dog_burst_cnt_1d) AS fw_hour_dog_burst_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_followup_msg_cnt_1d 当日追发消息数（服务端定时追发，strategy

```yaml
metric: fw_followup_msg_cnt_1d
aliases: []
domain: sitin
definition: 当日追发消息数（服务端定时追发，strategy 为 timed_followup_minute、timed_followup_hour、timed_followup_day）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(followup_msg_cnt_1d) AS fw_followup_msg_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日追发消息数（服务端定时追发，strategy 为 timed_followup_minute、timed_followup_hour、timed_followup_day）。

#### 参考 SQL

```sql
select sum(followup_msg_cnt_1d) AS fw_followup_msg_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_card_click_pd_1d 当日划卡点击人·天：卡面点击或进入主页事件的目标

```yaml
metric: fw_card_click_pd_1d
aliases: []
domain: sitin
definition: 当日划卡点击人·天：卡面点击或进入主页事件的目标为该女、按 ssid 按天去重
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(card_click_pd_1d) AS fw_card_click_pd_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日划卡点击人·天：卡面点击或进入主页事件的目标为该女、按 ssid 按天去重。

#### 参考 SQL

```sql
select sum(card_click_pd_1d) AS fw_card_click_pd_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_card_click_pd_7d 近 7 日划卡点击人·天

```yaml
metric: fw_card_click_pd_7d
aliases: []
domain: sitin
definition: 近 7 日划卡点击人·天
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(card_click_pd_7d) AS fw_card_click_pd_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日划卡点击人·天。

#### 参考 SQL

```sql
select sum(card_click_pd_7d) AS fw_card_click_pd_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_card_click_pd_30d 近 30 日划卡点击人·天

```yaml
metric: fw_card_click_pd_30d
aliases: []
domain: sitin
definition: 近 30 日划卡点击人·天
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(card_click_pd_30d) AS fw_card_click_pd_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日划卡点击人·天。

#### 参考 SQL

```sql
select sum(card_click_pd_30d) AS fw_card_click_pd_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_list_click_pd_1d 当日列表点击人·天：列表招呼、喜欢、进入主页等事

```yaml
metric: fw_list_click_pd_1d
aliases: []
domain: sitin
definition: 当日列表点击人·天：列表招呼、喜欢、进入主页等事件的目标为该女、按 ssid 按天去重
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(list_click_pd_1d) AS fw_list_click_pd_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日列表点击人·天：列表招呼、喜欢、进入主页等事件的目标为该女、按 ssid 按天去重。

#### 参考 SQL

```sql
select sum(list_click_pd_1d) AS fw_list_click_pd_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_list_click_pd_7d 近 7 日列表点击人·天

```yaml
metric: fw_list_click_pd_7d
aliases: []
domain: sitin
definition: 近 7 日列表点击人·天
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(list_click_pd_7d) AS fw_list_click_pd_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日列表点击人·天。

#### 参考 SQL

```sql
select sum(list_click_pd_7d) AS fw_list_click_pd_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_list_click_pd_30d 近 30 日列表点击人·天

```yaml
metric: fw_list_click_pd_30d
aliases: []
domain: sitin
definition: 近 30 日列表点击人·天
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(list_click_pd_30d) AS fw_list_click_pd_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日列表点击人·天。

#### 参考 SQL

```sql
select sum(list_click_pd_30d) AS fw_list_click_pd_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_swipe_exposed_cnt_1d 当日服务端被划卡曝光次数：作为 target_i

```yaml
metric: fw_swipe_exposed_cnt_1d
aliases: []
domain: sitin
definition: 当日服务端被划卡曝光次数：作为 target_id 且 target_type = female_user 的划卡记录数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_exposed_cnt_1d) AS fw_swipe_exposed_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日服务端被划卡曝光次数：作为 target_id 且 target_type = female_user 的划卡记录数。

#### 参考 SQL

```sql
select sum(swipe_exposed_cnt_1d) AS fw_swipe_exposed_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_swipe_right_cnt_1d 当日服务端被右滑次数：is_like = tru

```yaml
metric: fw_swipe_right_cnt_1d
aliases: []
domain: sitin
definition: 当日服务端被右滑次数：is_like = true 的划卡记录数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_right_cnt_1d) AS fw_swipe_right_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日服务端被右滑次数：is_like = true 的划卡记录数。

#### 参考 SQL

```sql
select sum(swipe_right_cnt_1d) AS fw_swipe_right_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_swipe_exposed_cnt_7d 近 7 日服务端被划卡曝光次数

```yaml
metric: fw_swipe_exposed_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日服务端被划卡曝光次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_exposed_cnt_7d) AS fw_swipe_exposed_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日服务端被划卡曝光次数。

#### 参考 SQL

```sql
select sum(swipe_exposed_cnt_7d) AS fw_swipe_exposed_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_swipe_right_cnt_7d 近 7 日服务端被右滑次数

```yaml
metric: fw_swipe_right_cnt_7d
aliases: []
domain: sitin
definition: 近 7 日服务端被右滑次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_right_cnt_7d) AS fw_swipe_right_cnt_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日服务端被右滑次数。

#### 参考 SQL

```sql
select sum(swipe_right_cnt_7d) AS fw_swipe_right_cnt_7d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_swipe_exposed_cnt_30d 近 30 日服务端被划卡曝光次数

```yaml
metric: fw_swipe_exposed_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日服务端被划卡曝光次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_exposed_cnt_30d) AS fw_swipe_exposed_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日服务端被划卡曝光次数。

#### 参考 SQL

```sql
select sum(swipe_exposed_cnt_30d) AS fw_swipe_exposed_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_swipe_right_cnt_30d 近 30 日服务端被右滑次数

```yaml
metric: fw_swipe_right_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日服务端被右滑次数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_right_cnt_30d) AS fw_swipe_right_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日服务端被右滑次数。

#### 参考 SQL

```sql
select sum(swipe_right_cnt_30d) AS fw_swipe_right_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_chat_round_cnt_1d 当日总对话轮数：女方发言段后紧接男方发言计一轮（

```yaml
metric: fw_chat_round_cnt_1d
aliases: []
domain: sitin
definition: 当日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(chat_round_cnt_1d) AS fw_chat_round_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计。

#### 参考 SQL

```sql
select sum(chat_round_cnt_1d) AS fw_chat_round_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_chat_round_cnt_30d 近 30 日总对话轮数：女方发言段后紧接男方发言

```yaml
metric: fw_chat_round_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(chat_round_cnt_30d) AS fw_chat_round_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日总对话轮数：女方发言段后紧接男方发言计一轮（F→M），各会话轮数之和；M→F 与末尾女方段不计。

#### 参考 SQL

```sql
select sum(chat_round_cnt_30d) AS fw_chat_round_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_chat_uv_1d 当日对话会话数（distinct chat_id

```yaml
metric: fw_chat_uv_1d
aliases: []
domain: sitin
definition: 当日对话会话数（distinct chat_id，仅女方实际发言过的会话）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(chat_uv_1d) AS fw_chat_uv_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日对话会话数（distinct chat_id，仅女方实际发言过的会话）。

#### 参考 SQL

```sql
select sum(chat_uv_1d) AS fw_chat_uv_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_chat_uv_30d 近 30 日对话会话数（distinct cha

```yaml
metric: fw_chat_uv_30d
aliases: []
domain: sitin
definition: 近 30 日对话会话数（distinct chat_id，仅女方实际发言过的会话）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(chat_uv_30d) AS fw_chat_uv_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日对话会话数（distinct chat_id，仅女方实际发言过的会话）。

#### 参考 SQL

```sql
select sum(chat_uv_30d) AS fw_chat_uv_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_reply_uv_1d 当日被回复过至少 1 轮的会话数

```yaml
metric: fw_reply_uv_1d
aliases: []
domain: sitin
definition: 当日被回复过至少 1 轮的会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_uv_1d) AS fw_reply_uv_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日被回复过至少 1 轮的会话数。

#### 参考 SQL

```sql
select sum(reply_uv_1d) AS fw_reply_uv_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_reply_uv_30d 近 30 日被回复过至少 1 轮的会话数

```yaml
metric: fw_reply_uv_30d
aliases: []
domain: sitin
definition: 近 30 日被回复过至少 1 轮的会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_uv_30d) AS fw_reply_uv_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日被回复过至少 1 轮的会话数。

#### 参考 SQL

```sql
select sum(reply_uv_30d) AS fw_reply_uv_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_reply_10_rounds_uv_1d 当日回复轮数 >= 10 的会话数

```yaml
metric: fw_reply_10_rounds_uv_1d
aliases: []
domain: sitin
definition: 当日回复轮数 >= 10 的会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_10_rounds_uv_1d) AS fw_reply_10_rounds_uv_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日回复轮数 >= 10 的会话数。

#### 参考 SQL

```sql
select sum(reply_10_rounds_uv_1d) AS fw_reply_10_rounds_uv_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_reply_10_rounds_uv_30d 近 30 日回复轮数 >= 10 的会话数

```yaml
metric: fw_reply_10_rounds_uv_30d
aliases: []
domain: sitin
definition: 近 30 日回复轮数 >= 10 的会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_10_rounds_uv_30d) AS fw_reply_10_rounds_uv_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日回复轮数 >= 10 的会话数。

#### 参考 SQL

```sql
select sum(reply_10_rounds_uv_30d) AS fw_reply_10_rounds_uv_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_reply_50_rounds_uv_1d 当日回复轮数 >= 50 的会话数

```yaml
metric: fw_reply_50_rounds_uv_1d
aliases: []
domain: sitin
definition: 当日回复轮数 >= 50 的会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_50_rounds_uv_1d) AS fw_reply_50_rounds_uv_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日回复轮数 >= 50 的会话数。

#### 参考 SQL

```sql
select sum(reply_50_rounds_uv_1d) AS fw_reply_50_rounds_uv_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_reply_50_rounds_uv_30d 近 30 日回复轮数 >= 50 的会话数

```yaml
metric: fw_reply_50_rounds_uv_30d
aliases: []
domain: sitin
definition: 近 30 日回复轮数 >= 50 的会话数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_50_rounds_uv_30d) AS fw_reply_50_rounds_uv_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日回复轮数 >= 50 的会话数。

#### 参考 SQL

```sql
select sum(reply_50_rounds_uv_30d) AS fw_reply_50_rounds_uv_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_ig_online_duration_1d 当日 IG 托管会话在线总秒数（dwd_soci

```yaml
metric: fw_ig_online_duration_1d
aliases: []
domain: sitin
definition: 当日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(ig_online_duration_1d) AS fw_ig_online_duration_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG）。

#### 参考 SQL

```sql
select sum(ig_online_duration_1d) AS fw_ig_online_duration_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_ig_online_duration_30d 近 30 日 IG 托管会话在线总秒数（dwd_

```yaml
metric: fw_ig_online_duration_30d
aliases: []
domain: sitin
definition: 近 30 日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(ig_online_duration_30d) AS fw_ig_online_duration_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日 IG 托管会话在线总秒数（dwd_social_online_session_di，platform = IG）。

#### 参考 SQL

```sql
select sum(ig_online_duration_30d) AS fw_ig_online_duration_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_withdraw_apply_cnt_1d 当日提现申请单数（全部状态，含 0 金额）

```yaml
metric: fw_withdraw_apply_cnt_1d
aliases: []
domain: sitin
definition: 当日提现申请单数（全部状态，含 0 金额）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(withdraw_apply_cnt_1d) AS fw_withdraw_apply_cnt_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日提现申请单数（全部状态，含 0 金额）。

#### 参考 SQL

```sql
select sum(withdraw_apply_cnt_1d) AS fw_withdraw_apply_cnt_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_withdraw_apply_cnt_30d 近 30 日提现申请单数（全部状态，含 0 金额

```yaml
metric: fw_withdraw_apply_cnt_30d
aliases: []
domain: sitin
definition: 近 30 日提现申请单数（全部状态，含 0 金额）
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(withdraw_apply_cnt_30d) AS fw_withdraw_apply_cnt_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日提现申请单数（全部状态，含 0 金额）。

#### 参考 SQL

```sql
select sum(withdraw_apply_cnt_30d) AS fw_withdraw_apply_cnt_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_blocked_by_male_uv_1d 当日被男用户拉黑的去重男用户数：未解除拉黑记录里

```yaml
metric: fw_blocked_by_male_uv_1d
aliases: []
domain: sitin
definition: 当日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(blocked_by_male_uv_1d) AS fw_blocked_by_male_uv_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重。

#### 参考 SQL

```sql
select sum(blocked_by_male_uv_1d) AS fw_blocked_by_male_uv_1d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_blocked_by_male_uv_30d 近 30 日被男用户拉黑的去重男用户数：未解除拉

```yaml
metric: fw_blocked_by_male_uv_30d
aliases: []
domain: sitin
definition: 近 30 日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(blocked_by_male_uv_30d) AS fw_blocked_by_male_uv_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日被男用户拉黑的去重男用户数：未解除拉黑记录里拉黑方去重。

#### 参考 SQL

```sql
select sum(blocked_by_male_uv_30d) AS fw_blocked_by_male_uv_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fw_concurrent_chat_male_uv_30d 近 30 日并行会话男用户数：发送净消息的去重男

```yaml
metric: fw_concurrent_chat_male_uv_30d
aliases: []
domain: sitin
definition: 近 30 日并行会话男用户数：发送净消息的去重男用户数
source_table: sitindw.dws_female_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(concurrent_chat_male_uv_30d) AS fw_concurrent_chat_male_uv_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: user_source
  desc: user_source
- name: register_type
  desc: register_type
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日并行会话男用户数：发送净消息的去重男用户数。

#### 参考 SQL

```sql
select sum(concurrent_chat_male_uv_30d) AS fw_concurrent_chat_male_uv_30d
from sitindw.dws_female_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值


## 男端画像宽表 指标（dws_male_profile_wide_df · mw 自动补充）

### mw_is_new_user 是否新用户：注册日期等于统计日期为 1，否则为 

```yaml
metric: mw_is_new_user
aliases: []
domain: sitin
definition: 是否新用户：注册日期等于统计日期为 1，否则为 0
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(is_new_user) AS mw_is_new_user
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

是否新用户：注册日期等于统计日期为 1，否则为 0。

#### 参考 SQL

```sql
select sum(is_new_user) AS mw_is_new_user
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_is_paid 是否付费：iOS 或 Android 内购任一为

```yaml
metric: mw_is_paid
aliases: []
domain: sitin
definition: 是否付费：iOS 或 Android 内购任一为 1，否则为 0；继承 dws_male_profile_df 终身标记
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(is_paid) AS mw_is_paid
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

是否付费：iOS 或 Android 内购任一为 1，否则为 0；继承 dws_male_profile_df 终身标记。

#### 参考 SQL

```sql
select sum(is_paid) AS mw_is_paid
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_consume_coin_1d 当日消费金币

```yaml
metric: mw_consume_coin_1d
aliases: []
domain: sitin
definition: 当日消费金币
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_coin_1d) AS mw_consume_coin_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日消费金币。

#### 参考 SQL

```sql
select sum(consume_coin_1d) AS mw_consume_coin_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_consume_coin_7d 近 7 日消费金币

```yaml
metric: mw_consume_coin_7d
aliases: []
domain: sitin
definition: 近 7 日消费金币
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_coin_7d) AS mw_consume_coin_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日消费金币。

#### 参考 SQL

```sql
select sum(consume_coin_7d) AS mw_consume_coin_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_consume_coin_30d 近 30 日消费金币

```yaml
metric: mw_consume_coin_30d
aliases: []
domain: sitin
definition: 近 30 日消费金币
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_coin_30d) AS mw_consume_coin_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日消费金币。

#### 参考 SQL

```sql
select sum(consume_coin_30d) AS mw_consume_coin_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_consume_count_1d 当日消费笔数

```yaml
metric: mw_consume_count_1d
aliases: []
domain: sitin
definition: 当日消费笔数
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_count_1d) AS mw_consume_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日消费笔数。

#### 参考 SQL

```sql
select sum(consume_count_1d) AS mw_consume_count_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_consume_count_7d 近 7 日消费笔数

```yaml
metric: mw_consume_count_7d
aliases: []
domain: sitin
definition: 近 7 日消费笔数
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_count_7d) AS mw_consume_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日消费笔数。

#### 参考 SQL

```sql
select sum(consume_count_7d) AS mw_consume_count_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_consume_count_30d 近 30 日消费笔数

```yaml
metric: mw_consume_count_30d
aliases: []
domain: sitin
definition: 近 30 日消费笔数
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_count_30d) AS mw_consume_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日消费笔数。

#### 参考 SQL

```sql
select sum(consume_count_30d) AS mw_consume_count_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_consume_day_count_1d 当日有消费的天数（0 或 1）

```yaml
metric: mw_consume_day_count_1d
aliases: []
domain: sitin
definition: 当日有消费的天数（0 或 1）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_day_count_1d) AS mw_consume_day_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日有消费的天数（0 或 1）。

#### 参考 SQL

```sql
select sum(consume_day_count_1d) AS mw_consume_day_count_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_consume_day_count_7d 近 7 日有消费的天数

```yaml
metric: mw_consume_day_count_7d
aliases: []
domain: sitin
definition: 近 7 日有消费的天数
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_day_count_7d) AS mw_consume_day_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日有消费的天数。

#### 参考 SQL

```sql
select sum(consume_day_count_7d) AS mw_consume_day_count_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_consume_day_count_30d 近 30 日有消费的天数

```yaml
metric: mw_consume_day_count_30d
aliases: []
domain: sitin
definition: 近 30 日有消费的天数
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_day_count_30d) AS mw_consume_day_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日有消费的天数。

#### 参考 SQL

```sql
select sum(consume_day_count_30d) AS mw_consume_day_count_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_is_repurchase_1d 当日是否复购：当日消费笔数大于等于 2 为 1（

```yaml
metric: mw_is_repurchase_1d
aliases: []
domain: sitin
definition: 当日是否复购：当日消费笔数大于等于 2 为 1（不是有消费天数）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(is_repurchase_1d) AS mw_is_repurchase_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日是否复购：当日消费笔数大于等于 2 为 1（不是有消费天数）。

#### 参考 SQL

```sql
select sum(is_repurchase_1d) AS mw_is_repurchase_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_is_repurchase_7d 近 7 日是否复购：近 7 日有消费天数大于等于

```yaml
metric: mw_is_repurchase_7d
aliases: []
domain: sitin
definition: 近 7 日是否复购：近 7 日有消费天数大于等于 2 为 1
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(is_repurchase_7d) AS mw_is_repurchase_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日是否复购：近 7 日有消费天数大于等于 2 为 1。

#### 参考 SQL

```sql
select sum(is_repurchase_7d) AS mw_is_repurchase_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_is_repurchase_30d 近 30 日是否复购：近 30 日有消费天数大于

```yaml
metric: mw_is_repurchase_30d
aliases: []
domain: sitin
definition: 近 30 日是否复购：近 30 日有消费天数大于等于 2 为 1
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(is_repurchase_30d) AS mw_is_repurchase_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日是否复购：近 30 日有消费天数大于等于 2 为 1。

#### 参考 SQL

```sql
select sum(is_repurchase_30d) AS mw_is_repurchase_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_call_amount_1d 当日付费通话金额，美元；amount 为男方支付

```yaml
metric: mw_call_amount_1d
aliases: []
domain: sitin
definition: 当日付费通话金额，美元；amount 为男方支付金额；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用
  paid_video_call_amount_1d
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(call_amount_1d) AS mw_call_amount_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日付费通话金额，美元；amount 为男方支付金额；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_1d。

#### 参考 SQL

```sql
select sum(call_amount_1d) AS mw_call_amount_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_call_amount_7d 近 7 日付费通话金额，美元；含 MOCK_VI

```yaml
metric: mw_call_amount_7d
aliases: []
domain: sitin
definition: 近 7 日付费通话金额，美元；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_7d
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(call_amount_7d) AS mw_call_amount_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日付费通话金额，美元；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_7d。

#### 参考 SQL

```sql
select sum(call_amount_7d) AS mw_call_amount_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_call_amount_30d 近 30 日付费通话金额，美元；含 MOCK_V

```yaml
metric: mw_call_amount_30d
aliases: []
domain: sitin
definition: 近 30 日付费通话金额，美元；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_30d
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(call_amount_30d) AS mw_call_amount_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日付费通话金额，美元；含 MOCK_VIDEO、VOICE_CALL 等全部 PAID 订单，真人视频金额用 paid_video_call_amount_30d。

#### 参考 SQL

```sql
select sum(call_amount_30d) AS mw_call_amount_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_video_call_init_count_1d 当日发起视频通话数（order_type = V

```yaml
metric: mw_video_call_init_count_1d
aliases: []
domain: sitin
definition: 当日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_call_init_count_1d) AS mw_video_call_init_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id）。

#### 参考 SQL

```sql
select sum(video_call_init_count_1d) AS mw_video_call_init_count_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_video_call_init_count_7d 近 7 日发起视频通话数（order_type 

```yaml
metric: mw_video_call_init_count_7d
aliases: []
domain: sitin
definition: 近 7 日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_call_init_count_7d) AS mw_video_call_init_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id）。

#### 参考 SQL

```sql
select sum(video_call_init_count_7d) AS mw_video_call_init_count_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_video_call_init_count_30d 近 30 日发起视频通话数（order_type

```yaml
metric: mw_video_call_init_count_30d
aliases: []
domain: sitin
definition: 近 30 日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_call_init_count_30d) AS mw_video_call_init_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日发起视频通话数（order_type = VIDEO_CALL，按 create_user_id）。

#### 参考 SQL

```sql
select sum(video_call_init_count_30d) AS mw_video_call_init_count_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_paid_video_call_count_1d 当日真实付费视频通话数：status = PAI

```yaml
metric: mw_paid_video_call_count_1d
aliases: []
domain: sitin
definition: 当日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration
  > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(paid_video_call_count_1d) AS mw_paid_video_call_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单。

#### 参考 SQL

```sql
select sum(paid_video_call_count_1d) AS mw_paid_video_call_count_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_paid_video_call_count_7d 近 7 日真实付费视频通话数：status = 

```yaml
metric: mw_paid_video_call_count_7d
aliases: []
domain: sitin
definition: 近 7 日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且
  call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(paid_video_call_count_7d) AS mw_paid_video_call_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单。

#### 参考 SQL

```sql
select sum(paid_video_call_count_7d) AS mw_paid_video_call_count_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_paid_video_call_count_30d 近 30 日真实付费视频通话数：status =

```yaml
metric: mw_paid_video_call_count_30d
aliases: []
domain: sitin
definition: 近 30 日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且
  call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(paid_video_call_count_30d) AS mw_paid_video_call_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日真实付费视频通话数：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的订单数，按 male_user_id 归集；不含 0 秒空单和免费额度内 0 金额订单。

#### 参考 SQL

```sql
select sum(paid_video_call_count_30d) AS mw_paid_video_call_count_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_paid_video_call_amount_1d 当日真实付费视频通话金额，美元：status =

```yaml
metric: mw_paid_video_call_amount_1d
aliases: []
domain: sitin
definition: 当日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且
  call_duration > 0 的 amount 合计
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(paid_video_call_amount_1d) AS mw_paid_video_call_amount_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 amount 合计。

#### 参考 SQL

```sql
select sum(paid_video_call_amount_1d) AS mw_paid_video_call_amount_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_paid_video_call_amount_7d 近 7 日真实付费视频通话金额，美元：statu

```yaml
metric: mw_paid_video_call_amount_7d
aliases: []
domain: sitin
definition: 近 7 日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount >
  0 且 call_duration > 0 的 amount 合计
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(paid_video_call_amount_7d) AS mw_paid_video_call_amount_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 amount 合计。

#### 参考 SQL

```sql
select sum(paid_video_call_amount_7d) AS mw_paid_video_call_amount_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_paid_video_call_amount_30d 近 30 日真实付费视频通话金额，美元：stat

```yaml
metric: mw_paid_video_call_amount_30d
aliases: []
domain: sitin
definition: 近 30 日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount >
  0 且 call_duration > 0 的 amount 合计
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(paid_video_call_amount_30d) AS mw_paid_video_call_amount_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日真实付费视频通话金额，美元：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 amount 合计。

#### 参考 SQL

```sql
select sum(paid_video_call_amount_30d) AS mw_paid_video_call_amount_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_paid_video_call_duration_1d 当日真实付费视频通话时长，秒：status = 

```yaml
metric: mw_paid_video_call_duration_1d
aliases: []
domain: sitin
definition: 当日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且
  call_duration > 0 的 call_duration 合计
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(paid_video_call_duration_1d) AS mw_paid_video_call_duration_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 call_duration 合计。

#### 参考 SQL

```sql
select sum(paid_video_call_duration_1d) AS mw_paid_video_call_duration_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_paid_video_call_duration_7d 近 7 日真实付费视频通话时长，秒：status

```yaml
metric: mw_paid_video_call_duration_7d
aliases: []
domain: sitin
definition: 近 7 日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0
  且 call_duration > 0 的 call_duration 合计
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(paid_video_call_duration_7d) AS mw_paid_video_call_duration_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 call_duration 合计。

#### 参考 SQL

```sql
select sum(paid_video_call_duration_7d) AS mw_paid_video_call_duration_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_paid_video_call_duration_30d 近 30 日真实付费视频通话时长，秒：statu

```yaml
metric: mw_paid_video_call_duration_30d
aliases: []
domain: sitin
definition: 近 30 日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount >
  0 且 call_duration > 0 的 call_duration 合计
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(paid_video_call_duration_30d) AS mw_paid_video_call_duration_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日真实付费视频通话时长，秒：status = PAID 且 order_type = VIDEO_CALL 且 amount > 0 且 call_duration > 0 的 call_duration 合计。

#### 参考 SQL

```sql
select sum(paid_video_call_duration_30d) AS mw_paid_video_call_duration_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_swipe_count_1d 当日划卡数（右滑加左滑）

```yaml
metric: mw_swipe_count_1d
aliases: []
domain: sitin
definition: 当日划卡数（右滑加左滑）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_count_1d) AS mw_swipe_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日划卡数（右滑加左滑）。

#### 参考 SQL

```sql
select sum(swipe_count_1d) AS mw_swipe_count_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_swipe_count_7d 近 7 日划卡数（右滑加左滑）

```yaml
metric: mw_swipe_count_7d
aliases: []
domain: sitin
definition: 近 7 日划卡数（右滑加左滑）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_count_7d) AS mw_swipe_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日划卡数（右滑加左滑）。

#### 参考 SQL

```sql
select sum(swipe_count_7d) AS mw_swipe_count_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_swipe_count_30d 近 30 日划卡数（右滑加左滑）

```yaml
metric: mw_swipe_count_30d
aliases: []
domain: sitin
definition: 近 30 日划卡数（右滑加左滑）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_count_30d) AS mw_swipe_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日划卡数（右滑加左滑）。

#### 参考 SQL

```sql
select sum(swipe_count_30d) AS mw_swipe_count_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_match_count_1d 当日匹配人数：match_status 为 1 

```yaml
metric: mw_match_count_1d
aliases: []
domain: sitin
definition: 当日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(match_count_1d) AS mw_match_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数。

#### 参考 SQL

```sql
select sum(match_count_1d) AS mw_match_count_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_match_count_7d 近 7 日匹配人数：match_status 为

```yaml
metric: mw_match_count_7d
aliases: []
domain: sitin
definition: 近 7 日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(match_count_7d) AS mw_match_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数。

#### 参考 SQL

```sql
select sum(match_count_7d) AS mw_match_count_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_match_count_30d 近 30 日匹配人数：match_status 

```yaml
metric: mw_match_count_30d
aliases: []
domain: sitin
definition: 近 30 日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(match_count_30d) AS mw_match_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日匹配人数：match_status 为 1 或 2 的 target_user_id 去重数。

#### 参考 SQL

```sql
select sum(match_count_30d) AS mw_match_count_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_msg_count_1d 当日发消息数（sender_role = rea

```yaml
metric: mw_msg_count_1d
aliases: []
domain: sitin
definition: 当日发消息数（sender_role = real_male，含控制信令）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(msg_count_1d) AS mw_msg_count_1d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

当日发消息数（sender_role = real_male，含控制信令）。

#### 参考 SQL

```sql
select sum(msg_count_1d) AS mw_msg_count_1d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 当日快照字段：按日分区内合计可跨天相加；分组时按维度过滤，避免把不同维度重复计入
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_msg_count_7d 近 7 日发消息数（sender_role = 

```yaml
metric: mw_msg_count_7d
aliases: []
domain: sitin
definition: 近 7 日发消息数（sender_role = real_male，含控制信令）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(msg_count_7d) AS mw_msg_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日发消息数（sender_role = real_male，含控制信令）。

#### 参考 SQL

```sql
select sum(msg_count_7d) AS mw_msg_count_7d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mw_msg_count_30d 近 30 日发消息数（sender_role =

```yaml
metric: mw_msg_count_30d
aliases: []
domain: sitin
definition: 近 30 日发消息数（sender_role = real_male，含控制信令）
source_table: sitindw.dws_male_profile_wide_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(msg_count_30d) AS mw_msg_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日发消息数（sender_role = real_male，含控制信令）。

#### 参考 SQL

```sql
select sum(msg_count_30d) AS mw_msg_count_30d
from sitindw.dws_male_profile_wide_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值


## 女端画像标签 指标（dws_female_profile_df · fp 自动补充）

### fp_video_ring_exposure_count 近7日恋爱铃被曝光次数（女端）

```yaml
metric: fp_video_ring_exposure_count
aliases: []
domain: sitin
definition: 近7日恋爱铃被曝光次数（女端）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_exposure_count) AS fp_video_ring_exposure_count
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日恋爱铃被曝光次数（女端）。

#### 参考 SQL

```sql
select sum(video_ring_exposure_count) AS fp_video_ring_exposure_count
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_video_ring_click_count 近7日恋爱铃被点击次数（女端）

```yaml
metric: fp_video_ring_click_count
aliases: []
domain: sitin
definition: 近7日恋爱铃被点击次数（女端）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_click_count) AS fp_video_ring_click_count
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日恋爱铃被点击次数（女端）。

#### 参考 SQL

```sql
select sum(video_ring_click_count) AS fp_video_ring_click_count
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_video_connect_recieve_cnt 近7日收到视频来电次数（女端）

```yaml
metric: fp_video_connect_recieve_cnt
aliases: []
domain: sitin
definition: 近7日收到视频来电次数（女端）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_recieve_cnt) AS fp_video_connect_recieve_cnt
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日收到视频来电次数（女端）。

#### 参考 SQL

```sql
select sum(video_connect_recieve_cnt) AS fp_video_connect_recieve_cnt
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_video_connect_succ_cnt 近7日视频通话（接通）次数（女端）

```yaml
metric: fp_video_connect_succ_cnt
aliases: []
domain: sitin
definition: 近7日视频通话（接通）次数（女端）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_succ_cnt) AS fp_video_connect_succ_cnt
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日视频通话（接通）次数（女端）。

#### 参考 SQL

```sql
select sum(video_connect_succ_cnt) AS fp_video_connect_succ_cnt
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_video_connect_call_duration 近7日视频通话总时长（秒）（女端）

```yaml
metric: fp_video_connect_call_duration
aliases: []
domain: sitin
definition: 近7日视频通话总时长（秒）（女端）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_call_duration) AS fp_video_connect_call_duration
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日视频通话总时长（秒）（女端）。

#### 参考 SQL

```sql
select sum(video_connect_call_duration) AS fp_video_connect_call_duration
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_avg_video_connect_call_duration 近7日平均视频通话总时长（秒）（女端）

```yaml
metric: fp_avg_video_connect_call_duration
aliases: []
domain: sitin
definition: 近7日平均视频通话总时长（秒）（女端）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(avg_video_connect_call_duration) AS fp_avg_video_connect_call_duration
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日平均视频通话总时长（秒）（女端）。

#### 参考 SQL

```sql
select sum(avg_video_connect_call_duration) AS fp_avg_video_connect_call_duration
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_chat_round_cnt 窗口内（当天+过去3天，美东业务日）总对话轮数：

```yaml
metric: fp_chat_round_cnt
aliases: []
domain: sitin
definition: 窗口内（当天+过去3天，美东业务日）总对话轮数：该用户所有 chat 的轮数之和；一轮 = 一个女方发言段后紧跟一个男方发言段（男方没回不算）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(chat_round_cnt) AS fp_chat_round_cnt
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

窗口内（当天+过去3天，美东业务日）总对话轮数：该用户所有 chat 的轮数之和；一轮 = 一个女方发言段后紧跟一个男方发言段（男方没回不算）。

#### 参考 SQL

```sql
select sum(chat_round_cnt) AS fp_chat_round_cnt
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_chat_uv 窗口内对话人数 = distinct chat_

```yaml
metric: fp_chat_uv
aliases: []
domain: sitin
definition: 窗口内对话人数 = distinct chat_id（窗口内聊过天的会话数）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(chat_uv) AS fp_chat_uv
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

窗口内对话人数 = distinct chat_id（窗口内聊过天的会话数）。

#### 参考 SQL

```sql
select sum(chat_uv) AS fp_chat_uv
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_reply_uv 窗口内有回复人数 = 至少被回复过 1 轮的 d

```yaml
metric: fp_reply_uv
aliases: []
domain: sitin
definition: 窗口内有回复人数 = 至少被回复过 1 轮的 distinct chat_id 数
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_uv) AS fp_reply_uv
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

窗口内有回复人数 = 至少被回复过 1 轮的 distinct chat_id 数。

#### 参考 SQL

```sql
select sum(reply_uv) AS fp_reply_uv
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_reply_10_rounds_uv 窗口内回复轮数 ≥10 的 distinct c

```yaml
metric: fp_reply_10_rounds_uv
aliases: []
domain: sitin
definition: 窗口内回复轮数 ≥10 的 distinct chat_id 数
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_10_rounds_uv) AS fp_reply_10_rounds_uv
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

窗口内回复轮数 ≥10 的 distinct chat_id 数。

#### 参考 SQL

```sql
select sum(reply_10_rounds_uv) AS fp_reply_10_rounds_uv
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_reply_50_rounds_uv 窗口内回复轮数 ≥50 的 distinct c

```yaml
metric: fp_reply_50_rounds_uv
aliases: []
domain: sitin
definition: 窗口内回复轮数 ≥50 的 distinct chat_id 数
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(reply_50_rounds_uv) AS fp_reply_50_rounds_uv
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

窗口内回复轮数 ≥50 的 distinct chat_id 数。

#### 参考 SQL

```sql
select sum(reply_50_rounds_uv) AS fp_reply_50_rounds_uv
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_recieve_msg_cnt 近7日收到消息数

```yaml
metric: fp_recieve_msg_cnt
aliases: []
domain: sitin
definition: 近7日收到消息数
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(recieve_msg_cnt) AS fp_recieve_msg_cnt
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日收到消息数。

#### 参考 SQL

```sql
select sum(recieve_msg_cnt) AS fp_recieve_msg_cnt
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_replied_msg_cnt 近7日回复消息数

```yaml
metric: fp_replied_msg_cnt
aliases: []
domain: sitin
definition: 近7日回复消息数
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(replied_msg_cnt) AS fp_replied_msg_cnt
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日回复消息数。

#### 参考 SQL

```sql
select sum(replied_msg_cnt) AS fp_replied_msg_cnt
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_avg_reply_interval_sec 近7日平均回复间隔（秒）

```yaml
metric: fp_avg_reply_interval_sec
aliases: []
domain: sitin
definition: 近7日平均回复间隔（秒）
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(avg_reply_interval_sec) AS fp_avg_reply_interval_sec
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日平均回复间隔（秒）。

#### 参考 SQL

```sql
select sum(avg_reply_interval_sec) AS fp_avg_reply_interval_sec
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_card_click_pd 近7个美东日划卡点击人·天

```yaml
metric: fp_card_click_pd
aliases: []
domain: sitin
definition: 近7个美东日划卡点击人·天
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(card_click_pd) AS fp_card_click_pd
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7个美东日划卡点击人·天。

#### 参考 SQL

```sql
select sum(card_click_pd) AS fp_card_click_pd
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### fp_list_click_pd 近7个美东日列表点击人·天

```yaml
metric: fp_list_click_pd
aliases: []
domain: sitin
definition: 近7个美东日列表点击人·天
source_table: sitindw.dws_female_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(list_click_pd) AS fp_list_click_pd
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7个美东日列表点击人·天。

#### 参考 SQL

```sql
select sum(list_click_pd) AS fp_list_click_pd
from sitindw.dws_female_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值


## 男端画像标签 指标（dws_male_profile_df · mp 自动补充）

### mp_is_paid 是否付费：iOS 或 Android 内购任一为

```yaml
metric: mp_is_paid
aliases: []
domain: sitin
definition: 是否付费：iOS 或 Android 内购任一为 1，否则为 0
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(is_paid) AS mp_is_paid
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

是否付费：iOS 或 Android 内购任一为 1，否则为 0。

#### 参考 SQL

```sql
select sum(is_paid) AS mp_is_paid
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_consume_coin_7d 近 7 日消费金币

```yaml
metric: mp_consume_coin_7d
aliases: []
domain: sitin
definition: 近 7 日消费金币
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_coin_7d) AS mp_consume_coin_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日消费金币。

#### 参考 SQL

```sql
select sum(consume_coin_7d) AS mp_consume_coin_7d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_consume_coin_30d 近 30 日消费金币

```yaml
metric: mp_consume_coin_30d
aliases: []
domain: sitin
definition: 近 30 日消费金币
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_coin_30d) AS mp_consume_coin_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日消费金币。

#### 参考 SQL

```sql
select sum(consume_coin_30d) AS mp_consume_coin_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_consume_count_30d 近 30 日消费笔数

```yaml
metric: mp_consume_count_30d
aliases: []
domain: sitin
definition: 近 30 日消费笔数
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_count_30d) AS mp_consume_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日消费笔数。

#### 参考 SQL

```sql
select sum(consume_count_30d) AS mp_consume_count_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_consume_day_count_30d 近 30 日有消费的天数

```yaml
metric: mp_consume_day_count_30d
aliases: []
domain: sitin
definition: 近 30 日有消费的天数
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(consume_day_count_30d) AS mp_consume_day_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日有消费的天数。

#### 参考 SQL

```sql
select sum(consume_day_count_30d) AS mp_consume_day_count_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_is_repurchase_30d 是否复购：近 30 日消费天数大于等于 2 为 

```yaml
metric: mp_is_repurchase_30d
aliases: []
domain: sitin
definition: 是否复购：近 30 日消费天数大于等于 2 为 1
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(is_repurchase_30d) AS mp_is_repurchase_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

是否复购：近 30 日消费天数大于等于 2 为 1。

#### 参考 SQL

```sql
select sum(is_repurchase_30d) AS mp_is_repurchase_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_call_amount_30d 近 30 日付费通话金额，美元

```yaml
metric: mp_call_amount_30d
aliases: []
domain: sitin
definition: 近 30 日付费通话金额，美元
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(call_amount_30d) AS mp_call_amount_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日付费通话金额，美元。

#### 参考 SQL

```sql
select sum(call_amount_30d) AS mp_call_amount_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_video_call_init_count_30d 近 30 日发起视频通话数

```yaml
metric: mp_video_call_init_count_30d
aliases: []
domain: sitin
definition: 近 30 日发起视频通话数
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_call_init_count_30d) AS mp_video_call_init_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日发起视频通话数。

#### 参考 SQL

```sql
select sum(video_call_init_count_30d) AS mp_video_call_init_count_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_swipe_count_30d 近 30 日划卡数

```yaml
metric: mp_swipe_count_30d
aliases: []
domain: sitin
definition: 近 30 日划卡数
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(swipe_count_30d) AS mp_swipe_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日划卡数。

#### 参考 SQL

```sql
select sum(swipe_count_30d) AS mp_swipe_count_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_match_count_30d 近 30 日匹配数，按 match_status

```yaml
metric: mp_match_count_30d
aliases: []
domain: sitin
definition: 近 30 日匹配数，按 match_status 统计
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(match_count_30d) AS mp_match_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日匹配数，按 match_status 统计。

#### 参考 SQL

```sql
select sum(match_count_30d) AS mp_match_count_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_msg_count_7d 近 7 日发消息数

```yaml
metric: mp_msg_count_7d
aliases: []
domain: sitin
definition: 近 7 日发消息数
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(msg_count_7d) AS mp_msg_count_7d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 7 日发消息数。

#### 参考 SQL

```sql
select sum(msg_count_7d) AS mp_msg_count_7d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### mp_msg_count_30d 近 30 日发消息数

```yaml
metric: mp_msg_count_30d
aliases: []
domain: sitin
definition: 近 30 日发消息数
source_table: sitindw.dws_male_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(msg_count_30d) AS mp_msg_count_30d
entity_columns:
- name: app_name
  desc: app_name
- name: platform
  desc: platform
- name: age
  desc: age
- name: race
  desc: race
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
rolling_window: true
```

#### 口径

近 30 日发消息数。

#### 参考 SQL

```sql
select sum(msg_count_30d) AS mp_msg_count_30d
from sitindw.dws_male_profile_df
where {partition}
```

#### 坑

- 滚动窗口（近 7/30 日）字段，相邻分区窗口重叠，跨天 `sum` 会重复计入；只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值


## 用户活跃标签 指标（dws_user_active_profile_df · ua 自动补充）

### ua_video_ring_exposure_count 近7日恋爱铃被曝光次数（女端）

```yaml
metric: ua_video_ring_exposure_count
aliases: []
domain: sitin
definition: 近7日恋爱铃被曝光次数（女端）
source_table: sitindw.dws_user_active_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_exposure_count) AS ua_video_ring_exposure_count
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日恋爱铃被曝光次数（女端）。

#### 参考 SQL

```sql
select sum(video_ring_exposure_count) AS ua_video_ring_exposure_count
from sitindw.dws_user_active_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### ua_video_ring_click_count 近7日恋爱铃被点击次数（女端）

```yaml
metric: ua_video_ring_click_count
aliases: []
domain: sitin
definition: 近7日恋爱铃被点击次数（女端）
source_table: sitindw.dws_user_active_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_ring_click_count) AS ua_video_ring_click_count
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日恋爱铃被点击次数（女端）。

#### 参考 SQL

```sql
select sum(video_ring_click_count) AS ua_video_ring_click_count
from sitindw.dws_user_active_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### ua_video_connect_recieve_cnt 近7日收到视频来电次数（女端）

```yaml
metric: ua_video_connect_recieve_cnt
aliases: []
domain: sitin
definition: 近7日收到视频来电次数（女端）
source_table: sitindw.dws_user_active_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_recieve_cnt) AS ua_video_connect_recieve_cnt
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日收到视频来电次数（女端）。

#### 参考 SQL

```sql
select sum(video_connect_recieve_cnt) AS ua_video_connect_recieve_cnt
from sitindw.dws_user_active_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### ua_video_connect_succ_cnt 近7日视频通话（接通）次数（女端）

```yaml
metric: ua_video_connect_succ_cnt
aliases: []
domain: sitin
definition: 近7日视频通话（接通）次数（女端）
source_table: sitindw.dws_user_active_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_succ_cnt) AS ua_video_connect_succ_cnt
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日视频通话（接通）次数（女端）。

#### 参考 SQL

```sql
select sum(video_connect_succ_cnt) AS ua_video_connect_succ_cnt
from sitindw.dws_user_active_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### ua_video_connect_call_duration 近7日视频通话总时长（秒）（女端）

```yaml
metric: ua_video_connect_call_duration
aliases: []
domain: sitin
definition: 近7日视频通话总时长（秒）（女端）
source_table: sitindw.dws_user_active_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(video_connect_call_duration) AS ua_video_connect_call_duration
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日视频通话总时长（秒）（女端）。

#### 参考 SQL

```sql
select sum(video_connect_call_duration) AS ua_video_connect_call_duration
from sitindw.dws_user_active_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值

### ua_avg_video_connect_call_duration 近7日平均视频通话总时长（秒）（女端）

```yaml
metric: ua_avg_video_connect_call_duration
aliases: []
domain: sitin
definition: 近7日平均视频通话总时长（秒）（女端）
source_table: sitindw.dws_user_active_profile_df
layer: DWS
partition:
  key: pt
  format: yyyymmdd
  timezone: America/New_York
compute:
  expression: sum(avg_video_connect_call_duration) AS ua_avg_video_connect_call_duration
entity_columns: []
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

近7日平均视频通话总时长（秒）（女端）。

#### 参考 SQL

```sql
select sum(avg_video_connect_call_duration) AS ua_avg_video_connect_call_duration
from sitindw.dws_user_active_profile_df
where {partition}
```

#### 坑

- 底表一行一用户快照；跨天直接 `sum` 会把同一用户重复计入，只能按单个分区看或按天分组看趋势
- 画像字段可能为 NULL/unknown，分组时不要当真实值
