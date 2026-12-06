---
name: dws_male_profile_wide_df
layer: DWS
domain: 男端画像
grain: 一行 = 一个男用户（日快照）
pk: pt + user_id
partition: pt（美东统计日期，yyyyMMdd）
refresh: 每日快照
---

# dws_male_profile_wide_df

## 业务含义

男用户画像宽表，覆盖基础画像与近 1/7/30 日消费、通话、视频、划卡、匹配、消息指标。是男端付费、消费与互动类指标的主要来源。

## 粒度与主键

- 一行 = 一个男用户（`userinfo gender=1` 且未删除），`pt + user_id` 唯一。
- 快照表：每个分区覆盖全部男用户。

## 可加性（重要）

- **`_1d` 字段**（当日消费金币/笔数/天数、当日付费通话金额、当日视频发起、当日真实付费视频数/金额、当日划卡/匹配、当日消息条数）：可按日求和；跨天可相加得到区间合计。
- **`_7d` / `_30d` 字段**（近 7/30 日窗口）：**滚动窗口，跨天不能相加**；只能单分区看或按天分组看趋势。
- **`is_*` 标记**（`is_paid`、`is_repurchase_1d/7d/30d`、`is_new_user`）：`sum` 是满足条件的人数，不是金额。
- **均值/标准差/变异系数**（`consume_avg_coin_*`、`consume_std_coin_*`、`consume_coin_cv_*`）：不能 sum，也不能简单平均；需要按原始分量重算。
- **`consume_recency_days` / `offline_days`**：用户级快照值，只能取平均或分位，不能 sum。

## 使用禁忌

- 与事件明细表（`dwd_trade_payment_di`、`dwd_currency_flow_di`、`dwd_social_call_di`）口径不同：这里是画像快照的滚动值，事件表是逐笔明细，不能互相校验。
- 男端画像的 `pay_amount`/消费金币与支付表的现金金额是不同账本，不要混加。
- 画像字段（age / race / profession 等）可能 unknown，分组时不要当真实值。

## 与知识库卡片的关系

自动补充的 `mw_*` 指标均以本表字段为来源；卡片坑按日期窗口与可加性标注。比率与分位字段未做成 sum 指标。
