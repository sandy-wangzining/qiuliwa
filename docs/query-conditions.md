# 查询条件与业务对账

网页的自然语言问题和条件编辑统一走 `/api/query`。知识库、Ossie 和 MaxCompute 本地模式分别读取各自定义，
各自在首次使用时加载，单表查询共用受限参数编译器。来源表、计算表达式、固定口径和分区约束由服务端决定。
已有 `/api/ask`、CLI 和调用方保持兼容。

## 修改条件

取数结果可以在输入框上方核对指标、时间、实体范围、维度和筛选。展开「修改条件」后可以调整以下字段。

- 指标、时间、限定对象和拆解维度。
- 明细筛选和汇总值筛选，分别编译成 `WHERE` 和 `HAVING`。
- 排序字段、排序方向和 Top N。

完成后点「按条件重新查询」。点「恢复原条件」可恢复本轮保存的条件。

确认的条件会随历史保存。条件复跑跳过意图解析和参数生成，仍重新检查指标定义、实体字典、
字段白名单、分区产出、固定口径和 SQL 护栏。自然语言追问未改变筛选、排序和 Top N 时，
复用已有参数；模型未明确确认复用时会重新解析参数。

打开历史会恢复当时的查询模式和条件。相对时间会按指标时区重新解析。需要复现原日期时，
请将时间改为结果中显示的绝对日期或日期范围。
多表指标的可用分组和关联由指标定义决定，当前不支持附加筛选或自定义排序。
旧历史缺少结构化参数时可重新查询，生成新的条件条。

投放花费（`ug_spend`）和 ROAS（`ug_roas`）固定查询广告计划层，`level_name` 表示广告计划名称，
计划层无币种值。原来使用账户层的会话可查看旧结果，复跑或延续原口径时会收到提示。
需查账户花费（含币种筛选）请新建查询并选择「账户级花费」（`ad_account_spend`）；
它使用广告明细表，与投放汇总表的口径可能不同。当前不提供账户层 ROAS。

## HTTP API

向 `POST /api/query` 发送 JSON。自然语言请求传 `question`，`query_mode`
可选 `knowledge`（默认）、`ossie` 或 `mcs`。服务开启认证时使用 `X-QIULIWA-Token` 请求头。
响应使用 SSE，`type: "step"` 是过程消息，`type: "result"` 是结果。

下面的请求查样例库中 2026-09-25 的新用户支付金额，按产品汇总并取金额最高的三项。

```json
{
  "question": "按条件查询新用户支付金额前 3 的产品",
  "query_mode": "ossie",
  "conditions": {
    "metric": "payment_amount",
    "time": "2026-09-25",
    "dimensions": ["app_name"],
    "plan": {
      "filters": [{"column": "is_new_user", "op": "=", "value": 1}],
      "having": [{"op": ">", "value": 0}],
      "order_by": "metric",
      "descending": true,
      "limit": 3
    }
  }
}
```

已有查询可以把响应中的 `query_conditions` 作为下一次的 `conditions`，再修改需要调整的字段。
`question` 仍必填，用于会话显示。希望保留在原会话时，加上返回的 `conversation_id` 并沿用 `query_mode`。
`GET /api/catalog?query_mode=ossie` 返回该模式下的 `dimension_options` 和 `filter_options`，
可用于构建条件选择器。来源表、指标表达式与实际分区由服务端解析。
JSON 布尔值用于数值字段时会按列类型写成 `1` / `0`；布尔表达式保留 `TRUE` / `FALSE`。
所选模式不可用时，该目录返回 503，其他模式可继续使用。已有会话固定使用首次保存的模式。

## 问题回放

用例在 `tests/cases/query_acceptance.json`。包含已实测问题、已有验收场景、连续追问和应当
拒绝的请求，每条成功用例都有独立对照 SQL。它是初始回归集，业务用户的真实问题还需持续补充。

CI 用已标注条件在 fixture 上真执行并对账。默认回放全部模式，MaxCompute 本地模式只跑已启用指标的用例。
可用 `--mode mcs --cases` 单独选择相应用例。各模式使用与网页相同的模型路径配置。

```powershell
# 真实模型 + 本地 fixture（不扫描生产数据）
.venv\Scripts\python.exe scripts\evaluate_queries.py

# 真实模型 + MaxCompute，指定已产出的日期和当天有交易、且字典认识的两个产品
.venv\Scripts\python.exe scripts\evaluate_queries.py --source odps --date 2026-11-16 --apps waffle_android blush_android

# 只回放指定问题
.venv\Scripts\python.exe scripts\evaluate_queries.py --mode all --cases new_users video_calls products_then_combine
.venv\Scripts\python.exe scripts\evaluate_queries.py --mode mcs --cases payment_total new_users video_calls
```

每条记录包含问题原文、确认条件、实际 SQL、参考 SQL、实际结果、参考结果和耗时。
输出 JSON 在 `output/evaluation-*.json`，也可用 `--report` 指定位置。
无命中结果与参考 SQL 一致时记为 `empty`；明确不支持的请求记为 `refused`；
错数、漏条件、意外拒绝或异常均记为失败，进程返回非零。

评估进程使用独立审计目录，并关闭飞书通知，不会把验收问题写进日常会话或推送给维护人。
