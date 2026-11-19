# qiuliwa

用自然语言查询业务指标，查看计算口径、SQL、数据表和图表。网页可调整查询条件、复跑和打开历史记录。

- **知识库模式**使用 Markdown 指标卡片和同步的表结构。[知识库维护](knowledge/README.md)
- **Ossie 模式**使用独立的 Apache Ossie 语义模型，支持计算维度和独立维护的指标。[模型维护](ossie/README.md)
- **MaxCompute 本地模式**直接读取阿里云 mcs 语义包，无需另起语义服务。[接入说明](docs/maxcompute-local.md)

## 快速开始

在仓库根目录安装依赖。推荐 Python 3.12。

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
```

将 `.env.example` 复制为 `.env`，保留 `QIULIWA_DATASOURCE=fixture`。浏览指标目录无需配置模型。要实际提问，填写
`QIULIWA_LLM_API_KEY`、`QIULIWA_MODEL_SQL` 和模型服务地址。

```powershell
# Windows
.\.venv\Scripts\python.exe run.py
```

macOS / Linux 使用 `.venv/bin/python run.py`。打开 [本地网页](http://127.0.0.1:18050)，选择模式后试问
「2026-09-25 各产品的通话收入」。查询完成后可展开「修改条件」复跑。

投放花费和 ROAS 使用广告计划层；查账户花费请选「账户级花费」。打开历史时，目录加载失败可在输入框旁重试。

## 文档

- [项目手册](docs/project-guide.md)涵盖架构、配置、命令行、MaxCompute、部署与排障。
- [查询条件与 HTTP API](docs/query-conditions.md)包含条件复跑和业务对账示例。
- [Apache Ossie 接入](docs/ossie-integration.md)说明标准版本、支持范围与迁移方式。
- [跨平台安装](docs/cross-platform.md)说明解释器配置及常见问题。
