# 自助取数设计：退款用户率的去重边界与按产品取数

实现与验收基线为 `codex/qiuliwa-query-foundation` 的 `3e0198041f712e89e28b80e590ec30102e039ca6`。需求见 `output/paseo-query-foundation/brief.md`；脱敏问法见同目录 `reference-questions.md`。交付分两步：先消除跨日去重错数，再让知识库和 Ossie 的两张金额卡在普通网页中按产品查询和复跑。两步均可用本地数据独立验收。

## 1. 基线为什么会算错或拒答

| 链路 | 已有行为与证据 | 本轮要解决的问题 |
| --- | --- | --- |
| 卡片与来源 | `src/models.py` 的 `MetricComponent` 保存 key、table、value、filters；`JoinSpec` 保存关联方向、预聚合与键。`knowledge/metrics/sitin.md` 的 `payment_amount`、`refund_amount` 分别在两张 DWD 上 `sum(amount)`，两张组合卡各自再写一遍。 | 分量口径可漂移。两张表均有 app_name、platform、channel 等列，列名相同不足以开放共同维度。 |
| 去重粒度 | `ossie/extra.yaml` 的 `refund_user_rate` 在支付、退款两侧分别按 pt 计算 `count(distinct user_id)`，然后 FULL JOIN。它的 `pre_aggregate` 是 true。`src/multitable.py` 的 `_wrap_by_time_grain` 对每个分量套 sum，`unsupported_grain_reason` 用预聚合开关放行。 | 关联前按日去重合理，但换周、月后，同一用户可以被计多次。换成明细关联也会改变两个人群的定义。 |
| 摘要 | `src/tools/query_metric.py` 的 `_ratio_hint` 和 `_is_distinct_count_card` 都用关联阶段判别。`src/interpret.py` 的 `build_headline` 在比率分支先用分子分母列计算整体，正常解读与失败降级都调用它。 | 即使只查逐日，正文仍可能给出假的整体。`tests/test_multitable.py` 已验证明细关联去重卡和预聚合金额卡，缺预聚合去重卡。 |
| 分组与网页 | `output_dimensions` 和 `build_multi_context` 从 join.keys 派生输出列；`build_sql` 只接分区和可选时间粒度。`_run_impl` 拒绝业务维度和附加参数，`_entity_filter_error` 拒绝多表实体。网页 `POST /api/query` 已走 structured 查询，`GET /api/catalog` 对多表返回空 filter_options；`static/conditions.js` 统一追加时间选项。 | 只改 SQL 无法让首问、目录和复跑生效。直接把 app_name 加进旧 join.keys 则会把旧的每天一行拆碎。现题库还把「各产品的退款率」列作拒答。 |

本轮的「同日」按两个交易事实各自的业务发生日 pt（卡片时区 America/New_York）取数。净营收按美元毛支付减正数退款计算。两个 DWD 的 ETL 均产出映射后的 app_name，缺映射时为 `unknown`。这给出了本轮产品对齐的依据。ADS 参考 `knowledge/tables/etl/ads_core_index_di.sql` 的 PAYMENT/REFUND 合流和 `group by pt, app_name with cube`；其中 ALL 是小计。复算直接读两个 DWD，各产品行与全体小计分别比较，避免重复纳入 ALL。

## 2. 共享的聚合判定

在 `multitable.py` 提供一处纯函数，输入卡片和已验证的分量表达式，返回分量是否允许跨不相交分组求和及原因。关联时机仍完全由 join 控制。最小契约可直接从已有受限 AST 导出，无需给旧卡补字段：通过 `sql_expression.bare_measure / parse_expression` 识别普通顶层 `SUM(物理列)` 与无条件的 `COUNT(1)` / `COUNT(*)` 为可加；`COUNT(DISTINCT …)`、`SUM(DISTINCT …)`、`COUNT(物理列)`、平均值及未证实的形状均禁二次求和。明细关联和滚动窗口继续受原卡约束。能在原粒度执行的旧表达式，即使无法证明可加，也保留其原粒度读数。不得仅凭卡名、含有 sum 字样或预聚合开关放行。

- SQL 入口自身执行判定，包括直接调用 `build_sql`。原生 pt 粒度直接读分量；显式「每天」投影为 stat_date，保留原日值。向粗粒度折叠时，只有所有参与分量均可加才可合计分量并重算卡片公式。保持现有明细关联卡的完整 ON 键、左右顺序和已有粒度限制。
- `refund_user_rate` 支持单日及跨多日的日序列；周、月、季、年和明确要求整段去重的请求均在执行前说明「只能逐日查询，周期值需在原始明细按周期重新去重」。无分组的旧条件默认展示逐日。自然语言首问遇到「这段时间整体退款用户率」「合并成一个数」须识别为整段诉求并拒绝，不能在意图解析中把明确的整体请求抹成默认日序列。拒答时不得产生可按空维度一键复跑成日序列的成功条件；旧历史中的周/月条件重验后给同一理由。
- 摘要和 SQL 读取同一判定。对不可加分量的多行结果屏蔽跨行比率和总计，可输出日值、行数、最高/最低。最小做法是此类多行直接使用确定性逐行摘要，避免模型解读或降级分支又写出整体。单行呈现实际值。对金额卡保留净营收合计、`合计退款 / 合计支付`；分母为零时不给整体率，截断结果保留原有范围提示。自定义 Ossie 公式（例如比例乘常数）只有能按实际公式重算时才给整体，不能仅抽取两个列名改写公式。

## 3. 金额卡的最小实现

### 3.1 声明与校验

沿用 `MetricCatalog` 快照和 `MetricCard.components + join`。给 `MetricComponent` 增加可选 `metric_ref`，值为**本模式**下的规范单表指标 ID。两张金额卡的支付分量（退款率叫 payment，净营收叫 pay）引用 payment_amount，退款分量 refund 引用 refund_amount。保留内联 table/value/filters，供现有读写器、旧模型和 Ossie 标准表达式对照。两张组合卡显式在现有 entity_columns 写 `app_name`（产品、App）。日期继续使用 PartitionSpec。示例为退款率支付分量：

```yaml
key: payment
metric_ref: payment_amount
table: sitindw.dwd_trade_payment_di
value: sum(amount)
filters: []
```

由一个服务端校验入口解析引用。只接受指向本快照中唯一单表卡的精确 ID。核对来源物理全名、去掉输出别名的聚合 AST、固定过滤的有效 SQL 片段、分区键/格式/时区；拒绝引用环、复合分量、滚动口径和未落实的固定过滤。两个来源各自必须声明 app_name 为同定义的物理字符串维度，并通过各自 schema 和允许筛选范围检查。计算维度、仅一侧存在的列、同名异义/类型不匹配均拒绝。仅在两边校验成功且组合卡显式声明时启用产品；不要从两表列的并集、交集或 Ossie 的维度继承自动开放。沿用原分量别名、顺序和卡片公式。

结构校验仍走现有模型加载。对引用的跨卡语义核对使用同一快照，目录与实际查询共用结论；某个已声明引用失配时，该组合卡报出分量及差异，不执行或回退旧计算，其他可用单表仍可加载、热更新和执行。这保留了 `test_ossie_expression_is_authoritative_and_hot_reloads` 中修改独立支付表达式后的行为。对旧的无引用卡不反向猜测关联指标，只启用原查询能力与共享的可加性保护。

### 3.2 请求如何决定输出键

时间范围与分组独立。先解析日期与卡片能力，再生成本次规范化分组键；不改共享卡对象的 join.keys。两个金额指标遵循下表。

| 用户条件 | 每行代表什么 | 结果维度 |
| --- | --- | --- |
| 一个日期或一段日期，仅问退款率/净营收 | 原日口径，一天一行 | pt |
| 只看指定 App，未要求拆产品或时间 | 先筛两侧，再按原日口径返回 | pt |
| 近 7 天各产品 | 整个期间每个有交易的 App 一行 | app_name |
| 每日 / 每周 / 每月，各产品 | 同一时间桶、同一 App 一行 | stat_date / stat_week / stat_month，加 app_name |
| 仅按时间分组 | 使用现有时间桶及列别名 | 对可加金额保留旧 day/week/month/quarter/year；产品组合本轮开放日、周、月 |

最多一个时间粒度；同义项可去重，不同粒度并列应澄清。产品分组和产品限定可同时使用。按产品不拆商品类型。区间里仅在一侧出现过的键也要返回；两侧均无交易则沿用空结果说明。不给交易明细额外造零值日期或产品。

### 3.3 SQL、分区与护栏

1. 先用 `resolve_partition_multi` 核实两表完整共同区间，使用同一对实际端点。沿用早于共同历史起点时裁剪、缺末端时有限回退并说明、有效区间中间缺天时报错的规则。单日和显式单日区间按原契约区分。分区就绪描述表是否产出；某个 App 在就绪分区中没有退款是有效的业务事实。
2. 在启用产品的路径，支付与退款分别从各自源表按**本次目标键**聚合。每一侧 WHERE 都有相同的裸 pt 闭区间、该侧卡片固定过滤和经过字典解析的 App 限定。日期占位符沿用 `render_card_filters`。period × App 仅以 app_name 分组；周 × App 在每一侧以相同 ISO 周表达式及 app_name 分组，复用 `time_grain_sql`，不额外带裸 pt。仅筛选产品时把该条件推入两侧，仍按表中约定的粒度出行。
3. 两个各键唯一的派生表 FULL OUTER JOIN，ON 包含本次全部键，投影每个键均取左右 coalesce。外层输出原分量列与卡片度量。金额退款率等价于 `coalesce(refund, 0) / nullif(payment, 0)`，净营收等价于 `coalesce(pay, 0) - coalesce(refund, 0)`。两个来源一律以各自 pt 入组；不按订单回溯。已有非产品金额路径可保留按 pt 对齐后用可加分量折叠的实现。同一指标在知识库与 Ossie 均要验证分母缺失和显式零值。
4. 金额对外分量列延续旧 SELECT 的原始聚合值（没有这一侧为 NULL），补零只用于相应公式。支付独有时退款率为 0、净营收为支付额；退款独有时退款率为 NULL、净营收为负退款额；支付合计为 0 时退款率同样为 NULL。API 的 NULL 在展示中标「未定义（无支付金额或分母为零）」，整组存在与完全空集应可区分。
5. 继续先 `ensure_limit` 后对执行语句走 `check_sql(..., provenance="assembled")`。当前 `guard._check_required_expressions` 只认最外层 GROUP BY。针对目标粒度已下推的形状，把每个确定性分量 SELECT 的期望键、时间表达式、实际分区与该侧过滤分别校验，再校验最终组装语句的表、投影、完整连接键与范围；时间分组义务放在真正聚合的那层。保留原外层聚合路径的现有核对。可复用单表检查对分量验证，并以生成时的同一份有序键构造及核对 ON；禁止全局放宽护栏、清空待验项来让新形状通过。下游 `_missing_group_columns`、分量列校验与检索上下文都使用本轮输出键。周/月时间列与产品列都要出现在返回数据中。

## 4. 网页首问、编辑和旧数据

- `web._ask → agent.ask → tools/query_metric.py` 仍是首问与复跑入口。自然语言首问用现有意图与实体解析，先识别「各产品」和「只看 haven」分别对应分组与限定，再按卡片能力编译。模型只提供槽位或受限参数，多表 SQL 始终由代码生成。原话有无法承接的限定或分组时澄清。特别检查模型遗漏明确产品、排名或把平台识别为 App 的情形。
- 两种产品限定入口复用 `resolve_entity`、`entities/apps.yaml` 与 `entity.filter_fragments`。自然语言优先填 `entity={type: app,value: …}`；编辑器也可提交 QueryPlan 中单个 `app_name =` 或 `in` 条件。两者都解析成相同的规范产品集合，保存在 QueryConditions 的 entity 中；折叠已落实的重复明细筛选及其显示文字。两路同时指定时仅接受等价集合；冲突、不认识的值、空集合、未消费的 filters 或非空 plan.unsupported 均在执行前拒绝。复跑须核对原始 conditions，避免 `to_intent()` 重建筛选文字时吞掉不相干的限定。仅接受正向产品选择，拒绝渠道/平台、HAVING、Top N、用户排序、自由关联及其他复杂参数；旧单表照用已有编译器。
- 成功响应仍用 SSE result 的 data、sql、query_conditions、query_mode、conversation_id。以规范化后的 Intent 生成条件并保存；`conditions` 已提供时，显示用 question 不覆盖它。历史复跑重新查本模式目录和实体字典、重新验分区；相对时间按卡片时区重新解算，绝对日期可复现。自然语言追问沿用已有范围继承规则，明确替换/清空实体后不再带旧条件。复跑无需意图、参数或 SQL 生成模型；可保留呈现调用。
- `/api/catalog` 的现有 dimension_options/filter_options 展示经过双侧核对的 app_name。编辑器沿用指标、时间、对象、维度控件；多表按能力限制粒度、筛选字段和操作符，收起不支持的汇总筛选及排名。无业务分组时条件条应显示「按日」，避免旧空维度被显示成「汇总」。服务端对手工提交同样校验。旧的单表无可回放 plan 的历史继续给原提示；旧多表无 plan 的日口径可编辑复跑。查看历史保留当时答案，复跑按当前定义重新计算，不迁移历史 SQLite。
- 知识库 YAML、`ossie/sitin.yaml` 中对应两张卡的 QIULIWA 扩展和标准计算式同步；`ossie/extra.yaml` 的退款用户率可直接使用原定义验证去重判定。兼容 `normalize_document` 的 0.2.0.dev0 旧快照、0.3.0.dev0 标准格式、overlay 合并与 `export_model` 再加载。新字段缺省、严格字段校验继续生效。Ossie 从自身数据集与卡片读权威表达式，不运行时回读 Markdown；知识库不新增 Ossie 专属卡。MCS 继续提供配置的单表；坏模型、会话模式冲突沿用原错误处理。

## 5. 实施顺序与影响文件

| 次序 | 最小改动 | 完成条件 |
| --- | --- | --- |
| 1 | `src/multitable.py`、`src/tools/query_metric.py`、必要的 `src/interpret.py`；使用现有 `sql_expression.py` | 去重日表、直接编译、周/月/整段拒绝与正常/降级摘要同时过 A；金额旧月度回归仍过。 |
| 2 | `src/models.py`、组合卡定义与 `src/ossie.py` 的扩展读写/校验；复用 `MetricCatalog` 与现有草稿/卡片校验 | 带引用/无引用均可加载，错配组合不可执行；导出/加载与热更新过 F。 |
| 3 | `src/multitable.py` 的分量与键构造，`src/retrieve.py`、`src/tools/query_metric.py` 的检索、实体、生成及校验 | 按完整键对齐，金额、NULL、缺分区通过 B/C；保留单表和老明细关联的行为。 |
| 4 | `src/web.py`、`static/conditions.js`，按需要调整 `static/index.html` 与已有解析/追问路径；沿用历史存储和 SSE | 普通页面两种模式首问、条件编辑、追问、历史回放过 D/E。 |
| 5 | 在 `tests/test_multitable.py`、`test_ossie*.py`、`test_query_conditions.py`、`test_pipeline.py` 和现有题库补行为对账；前端控件走已有前端测试 | 执行下列聚焦与全量命令，交付候选 SHA 和可追溯结果。仅当 SQL 形状因实现改变时更新过时的字符串断言，同时保留独立执行断言。 |

## 6. 独立验收

固定测试时钟为 2026-09-26（业务日按卡片时区）。默认使用仓库 `tests/fixtures` 和临时 SQLite。定制反例在临时 fixture 目录提供两张同名 CSV 与 `partitions.json`，每个测试独立初始化 `FixtureDataSource(fixture_dir=…)`；拒绝用例记录执行计数。模型桩仅控制理解、呈现等外部响应，正式的 Web、检索、编译、护栏和 SQLite 均真实执行。断言完整键集合、每键一行、分量、公式列和 NULL 位置；金额按四位小数对账，比例按原始数值比较（如绝对误差 1e-9），不以摘要的显示舍入对账。

### A. 日去重与不可加摘要

两侧都声明 20260921、20260922 两个就绪分区。第一日支付用户为 u1（两笔），第二日为 u2、u3、u4。退款两天都是 u1，第一日可有两笔。以两张明细各自执行下列 SQL（将 TABLE 替换为各自实际表名），不要在两表 JOIN 后数人。

```sql
SELECT pt, count(DISTINCT user_id) AS n FROM TABLE
WHERE pt BETWEEN '20260921' AND '20260922' GROUP BY pt;

SELECT count(DISTINCT user_id) AS n FROM TABLE
WHERE pt BETWEEN '20260921' AND '20260922';
```

逐日返回的 (refund_uv, pay_uv, rate) 应为 (1,1,1) 和 (1,3,1/3)。独立整段分子/分母为 1/4，即 25%；日人数二次求和为 2/4，即 50%。二者均不应作为本轮日序列的「整体」。在 Ossie 测基线形态的预聚合卡、显式按天与默认逐日；断言列、行、确定性摘要，模拟解读不可用时也不给合计。对「这两天整体退款用户率」「按周」「按月」验证明确原因、无数据、execute 调用零次；低层绕开网页直接请求粗粒度也应失败。保留原有明细关联去重卡反例，并用金额卡作可汇总的对照。

### B. 金额按完整键对账

独立基准用合流聚合，避开被测实现的 JOIN 与公式渲染。以下 SQL 可在已加载两张 fixture 表的 SQLite 中直接执行；两个金额卡分别与同一基准比对，结果中支付列按卡片别名 payment 或 pay 取值。

```sql
SELECT app_name, sum(p) AS payment, sum(r) AS refund,
       1.0 * coalesce(sum(r),0) / nullif(sum(p),0) AS refund_rate,
       coalesce(sum(p),0) - coalesce(sum(r),0) AS net_revenue
FROM (
    SELECT app_name, amount AS p, NULL AS r FROM dwd_trade_payment_di
    WHERE pt BETWEEN '20260919' AND '20260925'
    UNION ALL
    SELECT app_name, NULL AS p, amount AS r FROM dwd_trade_refund_di
    WHERE pt BETWEEN '20260919' AND '20260925'
) events
GROUP BY app_name
ORDER BY app_name;
```

已用仓库 CSV 在独立内存 SQLite 核得 **9 个产品、每产品一行**。其中 haven 的支付为 3912.3700、退款为 52.8078、净营收为 3859.5622、退款率为 0.013497649762164622；sitin 分别为 3514.5100、43.4320、3471.0780、0.012357910491078416。验收比较全部 9 键。只看 haven 时用独立基准加相同产品条件；再选 haven 和 sitin 并拆产品时只出这两行。单日 20260925 的 haven 支付为 561.8000、无退款记录，可核验筛选两侧和零退款率。

对日/周/月 × App，在两个 UNION 分支投影 pt，参考侧按 (桶, app_name) 聚合。日取 pt，月取前六位；周用标准库 `date.isocalendar()` 从 pt 构造与接口一致的 ISO 年-W周号，再按完整键复算（可注册为测试 SQLite 函数）。另外去掉 app_name 分组对照旧日口径/时间小计。SQL 基准不要调用产品编译器、`time_grain_sql` 或摘要函数。

### C. 单侧行、零分母与分区

临时数据用 20260531（周日）、20260601（周一），两天两张表均声明就绪。表中 A、B、C、Z 是本测试的合成产品；金额单位为美元，括号内是各笔金额。

| 业务日 | 支付 | 退款 |
| --- | --- | --- |
| 05-31 | A(60,40)，B(50)，Z(0) | A(3,7)，C(5)，Z(2) |
| 06-01 | A(20)，B(10) | 无行 |

期间分产品应得 A(支付120，退款10，率1/12，净110)、B(60，NULL，0，60)、C(NULL，5，NULL，−5)、Z(0，2，NULL，−2)。逐日净营收为 133、30，全期间 163；金额整体退款率为 17/180。日/周/月 × App 分别比较两日、两个 ISO 周、两个月的完整键集合；第一天 A 只能有一行，第二天没有 C、Z。来源空行与分母为零均不能吞掉右侧独有的 C。补一组两侧均无匹配行，断言空集说明。用三日窗口另造中间一天仅退款表缺分区、两侧首末分区都在，断言准确缺失日期、无指标 SQL 执行。保留末端回退及实际范围说明回归。用既有含固定过滤和日期占位符的卡/临时同口径引用卡，分别核验每侧 SQL 的有效条件；缺任一侧的产品、固定条件、分区或 ON 中的产品键均应被校验或完整结果比对检出。

### D. 普通网页与条件复跑

1. 用 `tests/test_query_conditions.py` 的 TestClient、模型桩、临时会话库；分别在 knowledge、ossie 调用 `POST /api/query`，首包只给 question 和 query_mode。问「近7天各产品的退款率」，另起一轮问同一范围的净营收。解析 SSE result，将 data.columns/rows 与 B 的所有键和值比较，同时检查 query_conditions 中指标、时间、产品分组及当前模式。不要用预填 conditions 替代首问。
2. 在返回的条件中限定 haven，可同时改为「天 + 产品」；同会话用 `conditions` 重发。复跑桩让任何意图、计划或 SQL 生成调用即失败。按日按产品和 B 的限定版逐行比；然后恢复原条件，应恢复全部 9 行。无产品分组且只限定 haven 时应保留逐日输出。检查目录选项、编辑器回填、恢复以及送出的字段；页面控件需在现有前端测试中实际核对。
3. 打开 `GET /api/conversations/{id}` 核对 mode 和最后一轮 meta.query_conditions；重新送入这些条件得到同一结果。另测自然语言「那只看 haven 呢」保留上一轮时间，明确改日期时换窗口；更换 App 或清空范围能恢复相应数据。旧条件 plan 缺省时复跑原日口径。已有会话切换模式按现行契约返回 409。
4. 将 `tests/cases/query_acceptance.json` 中 `unsupported_multitable_dimension` 改成「各渠道的退款率」，保留拒答；另外增加产品成功题及独立 reference。用直接构造的条件和自然语言检验未知 App、单边维度、平台过滤、多个不同时间粒度、排名/自定义排序、附加 HAVING、自由关联。被拒请求不得静默变成全量，execute 调用为零。MCS 目录无这两张组合卡，原有单表对账正常。

### E. 来自知数的回归问法

`reference-questions.md` 汇总了 220 条已允许且非空的历史问句，此处仅使用脱敏改写与本地预期。产品拆分另用 B 的合成问题。

| 脱敏问法 | 数据与独立对照 |
| --- | --- |
| 「5 月 31 日到 6 月 1 日，每天的净营收分别是多少？」 | 明确年份为 2026；C 中按 pt 的合流 SQL 得 133、30，第二日只有支付。两模式从自然语言入口核对。 |
| 「昨天退款了多少钱？」 | 固定时钟查 20260925，退款单表按 pt 执行 sum(amount) = 2.1396，核验组合卡的上游分量。 |
| 「2026 年 9 月 21 日，只看 apple pay 渠道的退款金额。」 | 现有单表 refund_amount 的明细筛选 `channel = 'apple pay'`；该日 3 笔合计 20.0831，另有其他渠道。使用明细列筛选，保留多表渠道拒绝。 |
| 「昨天一共支付了多少钱？」 | 固定时钟，支付表 20260925 共 114 笔，独立 sum(amount) = 2617.86。可复用 payment_total 的 reference 并保留口语首问。 |

### F. 模型与发布前回归

- 在临时路径从知识库 `export_model`，用 `OssieKnowledgeBase` 重载并执行 B；另加载随库主模型及 overlay，验证 A 与 B。核对指标键、公式、分量别名、实体维度、固定过滤与结果。临时去掉新引用/产品声明后，旧模型应能加载，金额逐日及已支持的时间汇总能查、旧日去重卡跨日不能求和。用一侧缺 app_name、定义改为其他计算列、或引用单表的表达式/固定过滤漂移作负例。范围重验必须拒绝该组合查询，独立单表仍遵循自身模型。已有标准 Ossie 字段重命名、自由关系拒绝、坏模式隔离、热更新继续回归。
- 从当前 checkout 执行下列命令。brief 记录基线三个文件共 121 项通过；这是已有基线记录。上面的 CSV 核算是设计阶段取得的参考值。候选实现的测试、Ruff 和差异检查由实现和独立验收阶段实跑。

```powershell
& 'G:/presence/git/github/qiuliwa/.venv/Scripts/python.exe' -B -m pytest -q -p no:cacheprovider tests/test_multitable.py tests/test_ossie.py tests/test_query_acceptance.py
& 'G:/presence/git/github/qiuliwa/.venv/Scripts/python.exe' -B -m pytest -q -p no:cacheprovider tests/test_query_conditions.py tests/test_pipeline.py tests/test_interpret.py tests/test_ossie_standard.py tests/test_partition.py tests/test_frontend.py
& 'G:/presence/git/github/qiuliwa/.venv/Scripts/python.exe' -B -m pytest -q -p no:cacheprovider
& 'G:/presence/git/github/qiuliwa/.venv/Scripts/python.exe' -B -m ruff check src tests scripts run.py
git diff --check 3e01980
```

实现者每轮记录受影响的聚焦用例、命令与退出码。独立验收者记录 checkout、基线/候选 SHA、实际命令、退出码、通过/失败/跳过数及跳过原因；对 A–F 列出实际键/值或拒绝原因、对照值及差异，标明未验证项。全部关键路径须有真实 fixture 结果或零执行拒绝记录。此次结论覆盖本地执行器与模型桩，生产数据与线上模型表现不在验收范围。
