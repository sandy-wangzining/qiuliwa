# qiuliwa 网页取数修复 PRD

以合并 PR #37 后的 `main@3cdbf4f` 为基线。本期做网页自助取数，先走通支付金额、退款笔数、退款金额和同日退款率。知识库与 Ossie 的等价口径用同一套用例，MCS 回归已启用的单表指标。目标是用户看得懂查了什么，结果可以独立复算。

## 已复现的缺陷

### B1 · P1 · 退款金额筛选丢条件或多加条件

固定业务日为 2026-09-26，分区 `20260925` 只有一笔退款，金额为 2.1396。下列三种情况在知识库、Ossie 的网页 `/api/query` 都执行了 1 次，返回 **0 笔**。按原话独立复算都应为 **1 笔**。 [阈值解析](https://github.com/sandy-wangzining/qiuliwa/blob/3cdbf4f6ad50794ac56b097acd4601bf4bbfbabb/src/tools/query_metric.py#L1070) · [条件合并](https://github.com/sandy-wangzining/qiuliwa/blob/3cdbf4f6ad50794ac56b097acd4601bf4bbfbabb/src/query_compile.py#L135)

| 复现 | 实际金额谓词 |
| --- | --- |
| 昨天退款金额大于 3 或退款金额小于 10 的退款笔数 | `amount > 3 AND amount < 10` |
| 昨天退款金额大于 3 或小于 10 的退款笔数 | `amount > 3` |
| 昨天退款金额大于 1 的退款笔数，模型额外给了「小于 2」 | `amount > 1 AND amount < 2` |

**修法与验收。** 本轮明确给出的整组金额谓词覆盖同一筛选槽，只改日期时继承上一轮确认的条件。当前计划只支持 `AND`，两个「或」的用例都先澄清，SQL 执行 0 次。「大于 1」只保留 `amount > 1` 并返回 1 笔。「大于 1 且小于 2」保留两项并返回 0 笔。另用等于阈值的样本验证严格比较和含等号的区别。 [网页条件测试](../tests/test_query_conditions.py)

### B2 · P1 · 组合指标整体摘要会失真或抛错

合成组合卡的公式为 `refund / NULLIF(3 * payment - refund, 0)`。两组支付为 0.06、0.04，退款为 0.12、0.18。整段分母应为 0，整体为 NULL。摘要用浮点输入计算得约 **5.4 × 10¹⁵**，用 `Decimal` 输入会在乘法处抛出类型错误。 [摘要公式求值](https://github.com/sandy-wangzining/qiuliwa/blob/3cdbf4f6ad50794ac56b097acd4601bf4bbfbabb/src/interpret.py#L250)

**修法与验收。** 用同一业务公式和数仓十进制精度，按已确认筛选重算整段。上例两组比率分别为 2 和 −3，整体标为未定义。过渡期可只显示分组值。Top N 或截断结果如展示样本合计，应标明覆盖范围。Power BI 的去重总计同样在总计范围重算，可作为以后开放跨天付费人数的依据。 [摘要测试](../tests/test_interpret.py) · [Power BI 去重总计](https://learn.microsoft.com/en-us/dax/distinctcount-function-dax#understanding-distinct-count-totals)

### B3 · P2 · 多表两种路径对空产品键的处理不一致

合成组合卡声明 `join.keys: [pt, app_name]`，通过卡片校验。同一天两侧 `app_name` 均为 NULL，支付 100、退款 30。默认路径返回 **两行**，一行分母缺失、一行退款率为 0%。显式产品分组返回 **一行 30%**。这是带上述产出键的卡片才能触发的边界，内置退款率卡默认按 `pt` 对齐。 [默认路径](https://github.com/sandy-wangzining/qiuliwa/blob/3cdbf4f6ad50794ac56b097acd4601bf4bbfbabb/src/multitable.py#L836) · [产品路径](https://github.com/sandy-wangzining/qiuliwa/blob/3cdbf4f6ad50794ac56b097acd4601bf4bbfbabb/src/multitable.py#L929)

**修法与验收。** 在卡片里声明空键口径。归入「未归属」的分组维度用同一种键编码，默认分组和显式分组都产出 1 行 30%。再加一组正常产品，验证它独立成组。用于匹配订单的空业务键保留未匹配状态。 [多表产品测试](../tests/test_multitable_products.py)

### B4 · P1 · 回放把 SQL 执行失败误判成拒答通过

在结构化取数链路注入数据源异常，实际调用 `execute` 1 次，返回 `ok=False` 且无结果，仍满足当前拒答的回放判定。 [回放判定](https://github.com/sandy-wangzining/qiuliwa/blob/3cdbf4f6ad50794ac56b097acd4601bf4bbfbabb/scripts/evaluate_queries.py#L140)

**修法与验收。** 在数据源入口累计业务 SQL 执行次数，参考 SQL 另计。期望澄清时同时断言澄清状态和执行 0 次。调用执行器后抛错时标为执行失败。成功取数检查实际分区、谓词、逐组结果和状态，预期空结果也检查 `ok`。 [回放测试](../tests/test_query_acceptance.py)

## 整体设计

### 1. 知识库先声明哪些维度能一起算

- **学 Tableau 和 Looker 的关联约束。** 组合卡复用 `metric_ref` 获取原子指标口径，再声明事实粒度、共同维度的字段映射、关联基数和空键处理。首版同日退款率在两侧分别按请求粒度聚合，再按完整键对齐。先验证「业务日 × 产品」及其汇总。唯一键和关联基数在发布样本上查证。 [Tableau 多事实关系](https://help.tableau.com/current/pro/desktop/en-us/datasource_mfr_build.htm) · [Looker 关联基数](https://docs.cloud.google.com/looker/docs/best-practices/how-to-use-the-relationship-parameter-correctly) · [现有多表编译](../src/multitable.py)
- **共用一份能力判断。** 现有目录和编译已共用产品能力检查。把这条路径扩展为按指标给出可筛选维度、可分组维度及筛选作用范围。两张表的 `is_new_user` 分别按支付日、退款日定义。问「按新用户拆退款率」先澄清人群归属。首批开放作用于两侧的产品筛选。后续要支持筛掉小额退款时，由卡片声明金额条件只作用于退款分量。 [网页目录](../src/web.py) · [支付表](../knowledge/tables/ddl/dwd_trade_payment_di.sql) · [退款表](../knowledge/tables/ddl/dwd_trade_refund_di.sql)
- **区分没有退款和数据未就绪。** 退款分区确认产出、该组无退款且有支付时，退款率为 0%。未就绪时提示具体来源和日期。两侧同一天且都为空的产品键按已声明的「未归属」策略合为一组。按原订单算退款率另立口径，等各支付渠道的原订单键、去重规则和观察窗口查证后再开放。 [多表分区解析](../src/partition.py) · [现有退款率卡](../knowledge/metrics/sitin.md#refund_rate-退款率)

### 2. 网页条件可见、可改、可复跑

借鉴 Metabase 用结构化条件驱动查询、能展开查看实际 SQL 的做法。复用 `QueryConditions` 和 `QueryPlan`，让首问、表单修改、历史重查都走同一套校验。结果上先展示**指标口径、实际日期、分组和筛选**，需要时展开 SQL。历史记录保存实际日期和口径版本。当前「昨天」跨天复跑会从分区 `20260924` 变成 `20260925`，网页可明确提供「按原日期重查」与「按今天更新」两个动作。业务口径等价性由发布时确认，执行时按已选定的目录与版本取数。 [Metabase 查询构建器](https://www.metabase.com/docs/latest/questions/query-builder/editor) · [条件模型](../src/models.py) · [历史存储](../src/history.py)

### 3. 卡片改动带着旧查询一起验

学习 Lightdash 发布前校验已有图表引用的方式。在现有 CI 里用候选卡片重编译少量代表性的已保存条件，优先检查指标 ID、字段、可用维度和筛选能力。移除仍有使用的维度时，报告受影响的查询样例与处理方式。借鉴 Databricks Genie，用经业务核对的常见问法辅助识别，独立验收题仅用于评测。命中相似问法时，仍需核对本轮的日期、分组和筛选。 [Lightdash 验证实现](https://github.com/lightdash/lightdash/blob/0a4dc9b7c5fb271952798716801048624778a2b4/packages/backend/src/services/ValidationService/ValidationService.ts#L1221-L1258) · [Genie 可信资产与基准](https://docs.databricks.com/aws/en/genie-agents/concepts#key-concepts)

通用关系图和对称聚合的收益主要在跨域、多路径查询。当前两张事实表先用显式关系和独立聚合。后续按真实回放中被澄清的高频问法，选择下一条值得增加的关系或聚合能力。

## 实施顺序与设计验收

1. **先合 B1、B2、B4。** 按各项验收值加回归，再跑网页已有的退款金额上界、区间与复合时间用例。
2. **再合 B3 和交易域样板。** 两笔不同订单各支付 100，支付总额为 200。「按新用户拆同日退款率」先确认口径，SQL 执行 0 次。有支付、退款分区已就绪且无事件时返回 0%，退款未就绪时标明日期和来源。
3. **验证条件重查与卡片发布。** 原日期重查保留旧分区，按今天更新使用新分区。候选卡片移除仍被使用的字段时，发布检查报告对应的保存条件。

复现依据为上轮本地 SQLite、模型桩和合成数据。上线验收用固定历史分区，在 MaxCompute 独立核对支付与退款分量、实际分区和逐组结果。
