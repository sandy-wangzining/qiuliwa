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
- Android 通知源的 user_id 可能为空，所以 count(distinct user_id) 会少于实际退款笔数
- 这是毛退款额，没有考虑它冲减了哪笔收入的渠道抽成——要净额得跟结算表关联
- 分区时区按美东推断，待 owner 确认

### refund_count 退款笔数

```yaml
metric: refund_count
aliases: [退款笔数, 退款次数, 退单数, 退款订单数]
domain: sitin
definition: 当日发生的退款笔数（按退款明细行计数）
source_table: sitindw.dwd_trade_refund_di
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
  table: sitindw.dwd_trade_refund_di
  value: sum(amount)
  filters: []
- key: payment
  table: sitindw.dwd_trade_payment_di
  value: sum(amount)
  filters: []
join:
  type: full
  pre_aggregate: true
  keys: [pt]
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'coalesce(refund, 0) / payment'}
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
       coalesce(t1.refund, 0) / t2.payment AS refund_rate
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
- 按天/月/维度汇总时，退款率要用 `sum(refund) / sum(payment)` 重算，不能把每天的退款率平均；卡片的多表拼装已经按这个规则做
- 分母（当日支付金额）为 0 时结果是 null，不是 0——没有支付就没有退款率可言。
  **这里和 ads_commercialization_di 不一致**：那张报表的兜底策略是「营收为 0 就给 0」，本卡片给 null。
  0% 是个看着完全合理的值，而「那天没支付」和「退款率 0%」是两件事
- `required_filters` 为空不是漏写：两张表都是全量明细，没有需要锁定的口径过滤
- 退款金额是正数，所以退款率一般是正数；如果看到负数说明上游口径变了

### net_revenue 净营收

```yaml
metric: net_revenue
aliases: [净营收, 净收入, 净流水, 净收款, 扣除退款后的收入]
domain: sitin
definition: 当日支付金额减去当日退款金额（美元），不扣渠道抽成
components:
- key: pay
  table: sitindw.dwd_trade_payment_di
  value: sum(amount)
  filters: []
- key: refund
  table: sitindw.dwd_trade_refund_di
  value: sum(amount)
  filters: []
join:
  type: full
  pre_aggregate: true
  keys: [pt]
layer: DWD
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: 'coalesce(pay, 0) - coalesce(refund, 0)'}
required_filters: []
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

**两侧都要 coalesce**：某天没有支付时，支付那一侧的子查询不产出行，FULL JOIN 后 `pay` 是 NULL；只给 `refund` 套 coalesce 会得到 `NULL - 数字 = NULL`。正确写法是 `coalesce(pay, 0) - coalesce(refund, 0)`。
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
- 与 ads_commercialization_di 的 net_amount 不同：那边还减了抽成（营收 - 抽成 - 退款），本卡片只减退款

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
definition: 当日活跃的去重用户数（末次活跃日期 = 当天的用户）
source_table: sitindw.dws_user_active_profile_df
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: count(distinct user_id) AS dau}
required_filters: ['last_visit_date = ''{date}''（必须锁当天。不加这个条件统计的是所有有档案的用户，不是活跃用户）']
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

底表是**用户粒度的每日快照**（每个用户一行），带 last_visit_time / last_visit_date 两个字段。
所以「当天活跃」= last_visit_date = 当天，再对 user_id 去重。
用 count(distinct user_id) 而不是 count(1)：底表按 user_id 关联多个来源， 万一上游出现重复行，count(1) 会把同一个人算两次。
required_filters 里的 {date} 是日期占位符，取数时由代码换成 '2026-09-25' 这种格式 （pt 是紧凑的 20260925，last_visit_date 是带横线的，两者格式不同）。

#### 上游

以 dim_user_info_df（pt = 业务日期）的全量用户为基准，左关联近 7 日的恋爱铃曝光点击 和视频通话接通情况。
所以这张表**每个用户一行，活跃与否看 last_visit_date**。

#### 参考 SQL

```sql
select count(distinct user_id) AS dau
from sitindw.dws_user_active_profile_df
where {partition}
  and last_visit_date = '{date}'
```

#### 坑

- **last_visit_date 是美东日期、格式带横线**（2026-09-25），和分区 pt（20260925）不是同一种写法。
  卡片里的 {date} 占位符由代码渲染，不要手写成固定日期
- 活跃的定义是「有末次活跃时间」，口径由 dim_user_info_df 决定——具体什么行为算活跃，要问 owner 确认
- 这是**末次活跃**，不是当天的行为明细。
  要问「当天做了什么」得用埋点表（dwd_byteplus_event_hi / dwd_appsflyer_event_di）
- **只能问单天**。`{date}` 只能锚一天，跨天问会被直接拒绝（不会拿起始日糊弄）；要看一段时间请一天一天地问，不要指望按天分组把区间展开——每一期仍是同一个日期的值
- 用户量级的表，别按 user_id 拆维度看明细
- 本表没有 `app_name` / 渠道 / 性别等业务维度，只能看整体；时间粒度由 `pt` 自动算，不要把 `last_visit_date` 当维度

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

## 投放域

买量花费与回报。**时区是北京时间**（投放账号挂在北京时区下），和其他域不一样。

### ug_spend 投放花费

```yaml
metric: ug_spend
aliases: [投放花费, 买量花费, 广告花费, 广告消耗, 投放消耗, 投放费用, 买量花的钱, 广告花了多少, 媒体花费, 渠道花费, 投放成本]
domain: sitin
definition: 当日广告投放花费（账户币种，一般为 USD，未做汇率换算）
source_table: sitindw.dws_ug_level_stat_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: sum(spend) AS ug_spend}
entity_columns:
- {name: channel, desc: 广告渠道：Facebook / Google / TikTok}
- {name: level_name, desc: 本层对象名称，如账户名、计划名}
- {name: status_name, desc: 本层对象状态含义}
required_filters: [level = 'account'（必须锁单层。同一批花费在 account / campaign / adset / ad 四层各存一份，不锁层直接求和会翻几倍）]
refresh: 每日产出 T-1
owner: 待口径 owner 确认
```

#### 口径

同一张卡片上的兄弟表达：曝光 = sum(impressions)，点击 = sum(clicks)， 安装 = sum(installs)，平台转化 = sum(conversions)，平台付费次数 = sum(purchase_cnt)。
按天看趋势时把 pt 加进 GROUP BY。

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
  and level = 'account'
```

#### 坑

- 必须带 level 过滤，这是本表最容易算错的地方。按渠道看总量用 level = 'account'，看某个计划用 level = campaign
- 表里的行是 **`spend > 0` 或 `revenue > 0`**（ETL 结尾 `where nvl(spend,0) > 0 or nvl(purchase_stat.revenue,0) > 0`）。所以 `spend = 0` 的行可能存在（如 Google 有归因收入但无消耗）；某渠道今天没花费也可能**没有行**，不要用行数判断有没有花费
- spend 是账户币种原始值未做汇率换算；跨币种相加前先确认 currency 一致（currency 仅账户层有值）
- installs 和 conversions 不要相加（安装口径 vs 平台主转化口径，会重复计数）
- 分区按北京时间（投放账号挂在北京时区下，ETL 里有显式的 Asia/Shanghai 换算）

### ug_roas ROAS

```yaml
metric: ug_roas
aliases: [ROAS, 投放ROI, 广告ROI, 投放回报, 投放回报率, 投放产出比, 投入产出比]
domain: sitin
definition: 投放回报率 = 归因付费金额 / 投放花费
source_table: sitindw.dws_ug_level_stat_di
layer: DWS
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}
compute: {expression: 'sum(revenue) / nullif(sum(spend), 0) AS ug_roas'}
entity_columns:
- {name: channel, desc: 广告渠道：Facebook / Google / TikTok}
- {name: level_name, desc: 本层对象名称}
required_filters: [level = 'account'（必须锁单层。分子分母都会跨层重复计算，不锁层结果完全失真）]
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
  and level = 'account'
```

#### 坑

- 禁止 sum(roas) 或 avg(roas)。ROAS 是比值，只能 sum(分子) / sum(分母)
- 表里可能存在 `spend = 0` 但 `revenue > 0` 的行（如 Google）；`sum(revenue) / sum(spend)` 会把这类收入算进总 ROAS，抬高整体。看总 ROAS 时是否排除 `spend = 0` 需业务确认，按渠道看更稳妥
- 必须带 level 过滤，理由同 ug_spend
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

`dwd_traffic_xmp_ad_di` 是广告粒度明细，一行 = 广告日期 × 账户 × 系列 × 广告组 × 广告 × 产品 × 平台 × 包名；同一维度组合可能有多行（接口分页的完全重复行已按整行 JSON 去重，不是按业务键去重），`sum(spend)` 就是总消耗，不需要像 `dws_ug_level_stat_di` 那样锁 `level = 'account'`。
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
