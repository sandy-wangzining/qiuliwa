# MaxCompute 本地语义包

网页选择「MaxCompute 本地」即可使用仓库自带的示例。它有 6 个指标：支付金额、付费笔数、付费用户数、通话收入、投放花费和 ROAS。可以分组、筛选、查看时间趋势、编辑条件和打开历史。

语义包来自阿里云开源的 [MaxCompute Semantic CLI（mcs）](https://github.com/aliyun/maxcompute-semantic/tree/v0.18.3)。
qiuliwa 直接读取本地的 OSI YAML，按已确认条件编译并校验 SQL。运行查询时无需安装 mcs 或部署额外服务。
使用样例数据时在本地执行，切换到 `QIULIWA_DATASOURCE=odps` 后仍经 PyODPS 查询 MaxCompute，沿用已有的分区和扫描量限制。
自然语言提问仍使用 qiuliwa 配置的模型；有完整条件的复跑不会重新解析。
付费用户数按各分组分别去重。要看整个区间的去重人数，使用同一时间范围的汇总查询。

## 换成自己的语义包

1. 在 mcs 中准备 profile、标注字段并定义指标。维度标注为 `dimension`；参与度量或筛选的其他字段也需标注，使导出包含物理类型。日期分区标注为时间维度。
2. 用 mcs v0.18.3 导出：`mcs profile export <profile> --osi --output <目录>/model.osi.yaml`。
3. 在同目录创建 `rules.yaml`，参考 [仓库示例](../mcs/rules.yaml)。这里按表声明日期分区的键、格式和时区，按指标声明来源表和固定筛选。`required_filters: []` 表示审核过且没有固定筛选。可选业务别名、维度名称、不可用筛选、滚动窗口和比率提示。
4. 在 `.env` 设置 `QIULIWA_MCS_MODEL_PATH`。相对路径以仓库根目录为准。运行 `python -m src.mcs` 离线校验两份文件，再重启服务使路径设置生效；同一路径的文件更新后可直接重试。

`mcs/sitin.osi.yaml` 由 v0.18.3 的 `profile export --osi` 根据仓库已有的表结构和指标生成，只清理了行尾空格。
重新导出时使用 YAML 版本，`rules.yaml` 单独维护。不要把含凭据的 mcs profile 或完整语义包归档提交到 Git。
mcs v0.18.3 原生 Windows 写 profile 有兼容问题，可在 Linux 或 WSL 生成 YAML；qiuliwa 在 Windows 可直接读取。

## 支持范围

第一版支持 mcs v0.18.3 导出的单个 OSI 0.2.0.dev0 模型、同名物理字段、单表聚合和唯一的 `STRING` 日期分区（`yyyyMMdd`）。
只有在 `rules.yaml` 中明确启用的指标才出现在目录中。未标注物理类型的字段不可计算或筛选；关联声明目前不用来拼 JOIN，跨表指标与计算维度暂不支持。
这里读取的是 [mcs 的 OSI YAML](https://github.com/aliyun/maxcompute-semantic/blob/v0.18.3/src/maxcompute_semantic/osi/export.py)，
不调用控制台的 SemanticSpec 或 DataAgent API。
