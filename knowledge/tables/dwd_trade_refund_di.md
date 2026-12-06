---
name: dwd_trade_refund_di
layer: DWD
domain: 交易（商业化）
grain: 一行 = 一笔退款（三个来源各自去重后 union all）
pk: pt + pay_source + record_id（实测推断，非 ODPS 事务主键）
partition: pt（美东业务日，yyyyMMdd）
refresh: 动态分区，回刷最近 5 天（bizdate-4 ~ bizdate）
---

# dwd_trade_refund_di

## 业务含义

把三条链路的退款（iOS 内购退款、Android 内购退款、unified 网关退款）union all 成同构明细，供退款金额、退款笔数、退款率与净营收计算。

## 粒度与主键

- 一行 = 一笔退款；各来源内部已去重（iOS 按 `ios_transaction_id`、Android 按通知 `orderId`、unified 按 `provider_tx_id` 取最新一条）。
- **跨来源不去重**：同一订单的内购退款与网关退款是两行，这是口径不是脏数据。
- 严谨唯一键是 `pt + pay_source + record_id`；`record_id` 跨来源可能撞号。
- 金额恒为正数，不要叠加符号假设。

## 使用禁忌

- **不要跨天直接求和判断「退款总额」时混入重复窗口**：最新生产脚本是动态分区回刷近 5 天，同一业务日只落一个分区；跨天 sum 前先确认分区粒度。
- 与 `ads_core_index_di.refund_amount` 不同粒度：ADS 是 `pt × app_name` 汇总且已回刷，不要直接 join。
- 退款金额、支付金额分属两张表；退款率必须用同区间两侧金额重算，不能拿单侧数字估算。

## 与知识库卡片的关系

退款金额/笔数/退款率卡片均引用本表；`refund_amount` 是退款事实，`refund_rate` 需要同时引用支付表，按完整业务键对齐。
