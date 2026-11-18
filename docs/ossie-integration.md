# Apache Ossie 接入与边界

本项目接入 Ossie 的模型定义格式与受限查询执行。它使用官方 schema，不是官方查询引擎，
也没有声明通过完整 Layer 2 / Layer 3 一致性认证。

## 核对的上游版本

2026-11-18 核对了官方仓库提交
[`e4f545a4fd6aef1a98a8438c22e550d67a992e06`](https://github.com/apache/ossie/tree/e4f545a4fd6aef1a98a8438c22e550d67a992e06)。
当前开发规范是 **`0.3.0.dev0`，尚未发布且可能继续变化**；官方已说明不会发布 `0.2.0`。

主要依据：

- [模型规范](https://github.com/apache/ossie/blob/e4f545a4fd6aef1a98a8438c22e550d67a992e06/core-spec/spec.md)：字段、指标作用域、名称解析、扩展与 AI 上下文。
- [规范变更](https://github.com/apache/ossie/blob/e4f545a4fd6aef1a98a8438c22e550d67a992e06/docs/spec_changes.md)：`expression.sql`、数据集指标、`nonportable_extensions` 等迁移要求。
- [分层说明](https://github.com/apache/ossie/blob/e4f545a4fd6aef1a98a8438c22e550d67a992e06/core-spec/spec_layers.md)：模型格式、关系查询接口、宽表查询接口分别负责什么。
- [表达式规范](https://github.com/apache/ossie/blob/e4f545a4fd6aef1a98a8438c22e550d67a992e06/core-spec/expression_language.md)：尤其是 `FILTER` 与 `WHERE` 对分组的不同影响。
- 官方 `examples/renamed_fields.yaml`、Python 加载器、验证器和 `compliance/` 测试说明。

官方 Python SDK 要求 Python 3.11；项目仍支持 3.10，因此固定引用官方 JSON schema 和安全加载器，
通过 `jsonschema` 校验格式、通过 `sqlglot` 解析字段引用。原文件、提交号和许可证保存在
`src/vendor/apache_ossie/`。升级时应同时升级这些文件与回归测试，不能只改版本字符串。

## 已应用的标准语义

- `expression.sql` 是便携表达式；存在重复 `OSSIE_SQL_2026` 变体时，前者优先。
  执行器有明确 `MAXCOMPUTE` 变体时选择该变体；其他未知方言可以被保留，但不会猜着执行。
- 同时读取模型级 `metrics` 和 `datasets[].metrics`。前者引用 `dataset.field`；后者引用本数据集的
  `field`，或用 `source.column` 明确读取源列。多个数据集的同名指标保留限定名称，不会覆盖。
- `fields[].expression` 真正参与 SQL 编译。逻辑字段可以改名，也可以计算；源列与语义字段不再
  被当成同一个名字。替换基于 SQL AST，字符串常量和函数名不会被误替换。
- 维度名称、`label`、`datatype`、`ai_context.synonyms` 从标准字段读取；模型、数据集、指标的
  `ai_context.instructions/examples` 进入指标上下文。说明文字辅助模型理解，不替代可执行口径约束。
- `dimension.is_time` 决定声明字段的时间排序角色，缺省时遵循标准时间类型；明确为 `false` 时不按时间字段处理。
- 原生 `SUM/COUNT/AVG/MIN/MAX ... FILTER (WHERE ...)` 编译成条件聚合，保留未命中筛选条件的分组。
  它不会被挪到查询 `WHERE`，例如只计算 iOS 金额时，原有 Android 分组仍可返回 NULL 或 0。
- 导出使用 `nonportable_extensions` 和对象类型 `data`；旧的 `custom_extensions` / JSON 字符串
  只在旧版兼容入口转换。新导出不再使用旧结构。
- 指标扩展里的 `blocked_filters` 可声明不适用于该指标的筛选字段及原因，例如计划层无值的币种字段。
- schema 之外还检查名称冲突、主键/唯一键引用、关系两侧字段及数量，以及当前执行器的能力边界。
  YAML 重复键、循环别名、NaN、隐式日期对象和未知属性会明确报错。

旧模型中数据集扩展里的维度会转换成标准 `fields`。枚举取值、可查询维度范围、分区时区等
标准核心没有承载的执行约束继续放在 QIULIWA 扩展；原始知识库文件不会被自动改写。

## 原生模型示例

下面的数据集指标使用逻辑字段名；`income` 读取物理 `amount` 列。固定的分区与时区是本项目执行
MaxCompute 查询所需的服务约束，因此显式放在扩展中。

```yaml
version: 0.3.0.dev0
name: payment_example
datasets:
  - name: payments
    source: sitindw.dwd_trade_payment_di
    fields:
      - name: day
        expression: {sql: pt}
        datatype: String
        dimension: {is_time: true}
      - name: product
        expression: {sql: app_name}
        ai_context: {synonyms: [产品, 应用]}
      - name: income
        expression: {sql: amount}
        datatype: Decimal
    metrics:
      - name: revenue
        expression: {sql: SUM(income)}
        ai_context:
          synonyms: [示例收入]
          instructions: 金额单位是美元
    nonportable_extensions:
      - vendor_name: QIULIWA
        data:
          partition:
            key: pt
            format: yyyymmdd
            timezone: America/New_York
```

同名指标来自不同数据集时，可用 `payments.revenue` 等限定名称选择。内部查询结果列会使用
不冲突的名称，例如 `payments__revenue`，避免同名指标被覆盖。

## 验证与迁移

```powershell
# 检查当前主模型和增量；同时检查格式、引用和本项目执行约束
.venv\Scripts\python.exe -m src.ossie --validate

# 检查另一份完整模型
.venv\Scripts\python.exe -m src.ossie --validate --model path\to\model.yaml

# 将当前模型与增量合并为标准文件，保留独立维护的指标和维度
.venv\Scripts\python.exe -m src.ossie --dump output\ossie-model-0.3.yaml

# 仅当确实要从 Markdown 卡片重建主模型时使用；这不是迁移独立模型的命令
.venv\Scripts\python.exe -m src.ossie --export output\ossie-from-cards.yaml

# 官方字段改名示例、标准字段语义与真实 SQL 对账
.venv\Scripts\python.exe -m pytest tests\test_ossie_standard.py tests\test_ossie.py
```

`--dump` 不覆盖原始文件。旧 `0.2.0.dev0` 主模型与增量可以继续读取，在内存中转换后按当前规范
校验。语义模型仍是运行时计算来源，不会回读 Markdown 来替换它独立维护的计算表达式。

自然语言和已确认条件的对账工具见 [查询条件与业务对账](query-conditions.md)。
默认模型在 `ossie/sitin.yaml`，主模型路径可配置，增量与主模型位于同目录。
模型加载失败时仅 Ossie 模式报告错误，文件修复后下次请求自动恢复。
要给现有数据集扩展计算字段，可参考 [Ossie 增量示例](../ossie/README.md#定义计算字段)。

## 仍然属于项目执行契约的部分

现有卡片的固定行过滤、预聚合分量、关联顺序、滚动窗口及部分比率信息仍在 QIULIWA 扩展中。
**schema 通过不代表把文件交给任意其他引擎就能得到同一数字。** 不理解这些扩展的消费者不能
直接宣称已完整迁移业务口径。尤其不能把既有 `WHERE` 行过滤机械地改成指标内 `FILTER`：
两者对分组是否存在的影响不同，需要按业务意图建模。

关系图的名称和字段引用会被校验，但执行器仍拒绝任意 `relationships` 查询、自由跨表关联、
跨指标 `AGG()`、窗口表达式和复杂 source SQL。多表取数继续走已验证的 `components + join`，
不会因为文件符合 Ossie 格式就放开关联，也不声称具有官方 Layer 2 的完整防重复聚合保证。

业务 owner 仍需要确认指标定义、币种/单位、枚举、粒度和可加性。这些不能从字段名或官方格式中自动推导。
