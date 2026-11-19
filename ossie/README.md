# Ossie 查询模式

当前适配固定版本的官方 `0.3.0.dev0` 规范，兼容现存 `0.2.0.dev0` 文件。
版本依据、模型规范、校验和迁移见 [Apache Ossie 接入](../docs/ossie-integration.md)。

网页查询框旁可在「知识库」「Ossie」和「MaxCompute 本地」之间切换。切换时新建查询并保留输入草稿，
打开历史会自动恢复原模式，服务端也会拒绝使用另一模式续问同一个会话。

## 模型组成

- `sitin.yaml` 是从 Markdown 指标卡片导出的主模型。指标计算使用模型级或数据集级的 `metrics[].expression`。
- `extra.yaml` 是单独维护的增量，与主模型合并后供 Ossie 查询。计算字段、额外指标和枚举可以放在这里。
- 主模型与增量在首次使用时加载，更新后一起校验。校验失败时仅 Ossie 暂不可用，修正后可直接重试。
- 默认读取仓库根目录的 `ossie/sitin.yaml`。可用 `QIULIWA_OSSIE_MODEL_PATH` 指定另一份主模型，
  相对路径以仓库根目录为准，增量仍读取主模型同目录的 `extra.yaml`。
- 产品、渠道的实体解析使用 [三种模式共用的业务字典](../entities/README.md)。

## 定义计算字段

新模型用 `fields` 声明逻辑字段，`expression.sql` 写计算表达式，`ai_context.synonyms` 写业务叫法。
针对本项目的枚举和可查询范围放在 `QIULIWA` 扩展。以下示例是 `extra.yaml` 里的一个数据集增量。

```yaml
version: 0.3.0.dev0
name: sitin
datasets:
  - name: dwd_trade_payment_di
    fields:
      - name: amount_band
        label: 支付金额档位
        datatype: String
        expression:
          sql: >-
            CASE WHEN amount >= 50 THEN 'high'
            WHEN amount >= 10 THEN 'mid' ELSE 'low' END
        ai_context:
          synonyms: [金额档位, 价格带]
        nonportable_extensions:
          - vendor_name: QIULIWA
            data:
              values: [high, mid, low]
    nonportable_extensions:
      - vendor_name: QIULIWA
        data:
          query_dimensions: [amount_band]
```

筛选时会按声明归一枚举取值，例如 `iOS` 转为 `ios`。超出枚举的值会报错。
单表指标继承所在数据集的可查询维度，多表指标的产出维度由关联规则确定。
加载时会检查字段引用、计算表达式、分区和多表规则。已有文件中的 `dimensions` 扩展会在加载时转换。

## 当前接入的能力与边界

支持物理表字段、计算维度（表达式分组/筛选）、单表的受限筛选、HAVING、排序和 Top N，
以及现有的预聚合多表指标。模型仅填写筛选、排序、Top N 等 JSON 参数，SQL 由代码编译，
复用现有的分区检查、口径护栏、只读执行、出图、CSV 和会话隔离。

`extra.yaml` 目前补充了知识库没有的能力：

- 派生指标：客单价、ARPPU、每付费用户支付笔数、新用户支付占比、退款用户数、
  平均退款金额、退款用户率（跨表）、通话 ARPPU、通话结算成功率、平均通话时长。
- 计算维度：支付/退款/通话金额档位、支付小时、退款小时、通话时长档位。

「支付金额超过 200」这类条件编译成 `HAVING`；要筛选单笔明细（`amount > 200`）需在原话里
写明「单笔 / 每笔 / 明细」，否则会拒绝，避免把 `SUM` 的范围悄悄缩小。
任意关系图、跨表自由 join 和跨字段 OR 尚未接入；不支持的请求会要求明确条件。
多表与归因查询继续遵守现有能力边界，不能静默丢弃额外筛选。

修改模型后校验当前主模型和增量。需要完整交换文档时将合并结果导出到 `output/`。

```bash
python -m src.ossie --validate
python -m src.ossie --dump output/ossie-model-0.3.yaml
```

从卡片更新主模型时，用 `python -m src.ossie --export output/ossie-from-cards.yaml`
生成候选文件。校验、核对差异，确认后同步正式定义。[知识库维护](../knowledge/README.md)

规范来源：[Apache Ossie](https://github.com/apache/ossie)。
