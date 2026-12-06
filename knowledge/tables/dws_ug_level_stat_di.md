---
name: dws_ug_level_stat_di
layer: DWS
domain: 投放（买量）
grain: 一行 = pt × channel × level × level_id（广告层级明细）
pk: pt + channel + level + level_id（业务键，曾出现重复）
partition: pt（北京时间账户口径，yyyyMMdd）
refresh: 日调度
---

# dws_ug_level_stat_di

## 业务含义

按投放层级（account / campaign / adset / ad）汇总花费、展示、点击、安装、转化、购买与收入，供投放花费、ROAS 与投放明细指标使用。

## 粒度与主键

- 业务键 `(pt, channel, level, level_id)`；**这是常态而不是硬保证**，2026-11-19 与 2026-12-02 都出现过同一键重复（同一 Facebook 计划投多个 App）。
- 节点改造方向：写入前按 `(pt, channel, level, level_id)` 收敛，重复行合并；改造完成前查询需要自行去重。

## 可加性（重要）

- **可加列**：`spend`、`impressions`、`clicks`、`installs`、`conversions`、`purchase_cnt`、`purchase_value` —— 重复键行可求和合并。
- **不可加列**：`revenue`、`new_revenue` 按 `level_id` 关联购买归因得到，重复键行值相同，**求和会翻倍**；需要时按 `level_id` 去重后取 `max`。
- **比率列**：`ctr`、`cpc`、`cpm`、`roas` 不能直接 sum，必须用聚合后的分量重算。

## 使用禁忌

- 查询某个层级时必须锁定 `level`（例如 `level = 'campaign'`），否则 account/campaign/adset/ad 四层混加会重复统计。
- `revenue` 与 `purchase_value` 不是一回事：前者是 AppsFlyer 归因口径，后者是平台回传购买金额。
- `new_revenue` 是安装日 D+1 内滚动补齐的完整 24h 窗口，补跑会变大，不是漂移。
- 分区按投放账号时区（北京时间）切，不要按美东日期解释。

## 与知识库卡片的关系

`ug_spend` 固定 `level='campaign'`；新增的 `ug_installs`、`ug_purchase_value` 同样锁 campaign 层且只对可加列求和。投放明细类指标不要用 `revenue`/`new_revenue` 做 sum。
