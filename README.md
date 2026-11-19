# qiuliwa

用自然语言查询业务指标，查看计算口径、SQL、数据表和图表。网页可调整查询条件、复跑和打开历史记录。

## 三种查询模式

网页上的模式决定指标口径从哪里来。每种模式有自己的指标目录，产品和渠道等名称共用业务字典。

### 知识库（`knowledge`）

在 `knowledge/metrics/` 的 Markdown 指标卡片中维护计算表达式、来源表、固定筛选、分区和可拆维度。
服务加载卡片，使用 `knowledge/tables/schema_cache.json` 提供的表和字段清单。网页单表查询由代码编译，
退款率等多表指标按卡片声明的分量和关联规则拼装。CLI 和旧 `/api/ask` 直接用自然语言查知识库单表时，
由模型根据卡片生成 SQL，再经过同一套校验。[知识库维护](knowledge/README.md)

### Ossie（`ossie`）

默认读取从卡片导出的 `ossie/sitin.yaml`，再合并单独维护的 `ossie/extra.yaml`。服务按 Apache Ossie
`0.3.0.dev0` 规范校验 YAML，支持已有 `0.2.0.dev0` 文件。编译时将逻辑字段展开为源表字段或计算表达式。
增量模型可添加 ARPPU 等指标和金额档位等计算维度，多表查询使用模型声明的分量和关联规则。
可用 `QIULIWA_OSSIE_MODEL_PATH` 更换主模型。[Ossie 模型维护](ossie/README.md)

### MaxCompute 本地（`mcs`）

阿里云 MaxCompute Semantic CLI（mcs）v0.18.3 用于导出 OSI `0.2.0.dev0` YAML，示例文件是 `mcs/sitin.osi.yaml`。
服务读取其中的物理表、字段和聚合表达式，再按同目录 `rules.yaml` 启用指标、确定来源表、日期分区、时区和固定筛选。
qiuliwa 在本地加载并编译 SQL，仓库示例支持六个单表指标，可按时间和物理维度分组。
可用 `QIULIWA_MCS_MODEL_PATH` 更换语义包。[MaxCompute 本地接入](docs/maxcompute-local.md)

## 网页查询怎么执行

1. 自然语言提问时，模型识别指标、时间和维度，并为单表查询补充筛选、排序和 Top N 等结构化参数。
   复跑已保存的完整条件时直接使用这些参数。
2. 服务按当前模式的定义确定来源表、计算表达式和固定筛选，解析时间并检查分区产出。
   代码编译 SQL，再检查口径和读取范围。编译后的 SQL 执行失败时直接返回原因。
3. 三种模式共用执行层。`QIULIWA_DATASOURCE=fixture` 用 SQLite 执行样例查询，`odps` 通过 PyODPS 查真实 MaxCompute，
   并使用配置的扫描量上限。网页显示结果、图表和 SQL，支持下载 CSV，历史会恢复原模式和查询条件。

## 快速开始

在仓库根目录安装依赖。推荐 Python 3.12。

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
```

将 `.env.example` 复制为 `.env`，保留 `QIULIWA_DATASOURCE=fixture`。浏览指标目录无需配置模型。要实际提问，填写
`QIULIWA_LLM_API_KEY` 和 `QIULIWA_MODEL_SQL`。使用自定义模型网关时，设置 `QIULIWA_LLM_BASE_URL`。

```powershell
# Windows
.\.venv\Scripts\python.exe run.py
```

macOS / Linux 使用 `.venv/bin/python run.py`。打开 [本地网页](http://127.0.0.1:18050)，选择模式后试问
「2026-09-25 各产品的支付金额」。三种模式的内置定义都会按 `app_name` 分组，限定 `pt = '20260925'`，并计算 `SUM(amount)`。
查询完成后可展开「修改条件」复跑。

投放花费和 ROAS 使用广告计划层。查账户花费可在「知识库」或「Ossie」中选择「账户级花费」。打开历史时，目录加载失败可在输入框旁重试。

## 文档

- [项目手册](docs/project-guide.md)涵盖架构、配置、命令行、MaxCompute、部署与排障。
- [查询条件与 HTTP API](docs/query-conditions.md)包含条件复跑和业务对账示例。
- [Apache Ossie 接入](docs/ossie-integration.md)说明标准版本、支持范围与迁移方式。
- [跨平台安装](docs/cross-platform.md)说明解释器配置及常见问题。
