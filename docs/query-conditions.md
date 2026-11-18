# 查询条件与业务对账

网页的自然语言问题和条件编辑统一走 `/api/query`。知识库、Ossie 仍分别读取各自定义，
单表查询共用受限参数编译器；来源表、计算表达式、固定口径和分区约束由服务端决定。
已有 `/api/ask`、CLI 和调用方保持兼容。

## 修改条件

查询后，输入框上方显示已识别的指标、时间、产品范围、分组和筛选。展开“修改条件”可：

- 修改时间、产品或渠道，以及拆解维度；
- 增删明细筛选和汇总值筛选，分别编译成 WHERE 和 HAVING；
- 修改排序方向和 Top N，点击“按条件重新查询”。

确认的条件会随历史保存。条件复跑跳过意图解析和参数生成，仍重新检查指标定义、实体字典、
字段白名单、分区产出、固定口径和 SQL 护栏。自然语言追问未改变筛选、排序和 Top N 时，
复用已有参数；模型未明确确认复用时会重新解析参数。

知识库和 Ossie 都支持这条路径。多表指标继续遵守原有限制：不支持的业务分组、附加筛选或
自定义排序会明确拒绝，不会省掉条件。旧历史没有结构化参数时，重新查询后生成条件条。

## 问题回放

用例在 `tests/cases/query_acceptance.json`。包含已实测问题、已有验收场景、连续追问和应当
拒绝的请求，每条成功用例都有独立对照 SQL。它是初始回归集，业务用户的真实问题还需持续补充。

CI 用已标注条件在 fixture 上真执行并对账；真实模型的理解能力用下面的命令单独验收。

```powershell
# 真实模型 + 本地 fixture（不扫描生产数据）
.venv\Scripts\python.exe scripts\evaluate_queries.py

# 真实模型 + MaxCompute；指定已产出的日期和当天有交易、且字典认识的两个产品
.venv\Scripts\python.exe scripts\evaluate_queries.py --source odps --date 2026-11-16 --apps waffle_android blush_android

# 只回放指定问题，支持 knowledge、ossie、all（默认）
.venv\Scripts\python.exe scripts\evaluate_queries.py --mode all --cases new_users video_calls products_then_combine
```

每条记录包含问题原文、确认条件、实际 SQL、参考 SQL、实际结果、参考结果和耗时。
输出 JSON 在 `output/evaluation-*.json`，也可用 `--report` 指定位置。
无命中结果与参考 SQL 一致时记为 `empty`；明确不支持的请求记为 `refused`；
错数、漏条件、意外拒绝或异常均记为失败，进程返回非零。

评估进程使用独立审计目录，并关闭飞书通知，不会把验收问题写进日常会话或推送给维护人。
