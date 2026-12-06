---
name: dws_female_profile_wide_df
layer: DWS
domain: 女端画像（PWA）
grain: 一行 = 一个 PWA 女用户（日快照）
pk: pt + user_id
partition: pt（美东统计日期，yyyyMMdd）
refresh: 每日快照
---

# dws_female_profile_wide_df

## 业务含义

PWA 女用户画像宽表，覆盖基础画像、供给质量、活跃、收益提现、视频接单与消息履约。是女端活跃、收入、视频/消息履约类指标的主要来源。

## 粒度与主键

- 一行 = 一个 PWA 女用户（haven_pwa、savvy、savvy_android、earningai_android 四个包），`pt + user_id` 唯一。
- 快照表：每个分区覆盖全部女用户，不是当日增量事件。

## 可加性（重要）

- **`_1d` 字段**（当日在线时长、当日收入、当日提现申请、当日恋爱铃曝光/点击、当日视频接听/拒接、当日收到/已回复消息等）：按日分区内可按用户求和；跨天可以相加得到区间合计。
- **`_7d` / `_30d` 字段**（近 7/30 日窗口）：**滚动窗口，跨天不能相加**，只能单分区看或按天分组看趋势。
- **累计/快照字段**：`cum_withdraw_amount_usd`（截至 bizdate 的历史累计提现）、`is_chengcai`（是否成材）、`red_conv_cnt` / `yellow_conv_cnt` / `dist_stopped_conv_cnt`（当前会话状态）——只能单分区使用；`sum(is_chengcai)` 是满足条件的人数。
- **比率/均值/分位字段**（`_rate`、`_ratio`、`_avg`、`_p50` 等）：不能 sum，必须用分子/分母重算或单分区取平均。

## 使用禁忌

- 画像字段（age / race / face_score 等）可能为 NULL/unknown，分组时不要当真实值。
- 女端收入、提现与交易域支付/退款是不同账本：`total_income_usd` 是余额流水创收口径，不是支付金额。
- `video_accept_cnt` 与 `video_connect_succ_cnt` 同口径（被叫分发且 call_duration > 0），不要重复相加。
- 消息履约指标（receive/replied_msg）是黄红探针加社交卡口径，不是全部消息明细。

## 与知识库卡片的关系

自动补充的 `fw_*` 指标均以本表字段为来源，卡片坑已按上面三类可加性标注；涉及比率或分位的字段未做成 sum 指标。
