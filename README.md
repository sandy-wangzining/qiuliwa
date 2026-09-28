# qiuliwa

自助取数 Agent：**自然语言 → SQL → 图表**。数据源阿里云 MaxCompute，生产库 `sitindw`（美国硅谷）。

用户问一句「拆一下 sitin 昨天各产品的通话收入」，系统给出四样东西：**数字、口径解释、实际执行的 SQL、数据来源（哪张表、哪个分区）**。

## 目录

想快速上手看 **[快速开始](#快速开始)**；想知道为什么这么设计看 **[三条设计原则](#三条设计原则)** 和 **[实现细节](#实现细节)**；
出问题了直接跳到 **[排障手册](#排障手册)**；要改东西看 **[常用操作手册](#常用操作手册)**；
想知道现在到底验到什么程度看 **[验收记录](#验收记录)**。

| 章节 | 一句话 |
|---|---|
| [三条设计原则](#三条设计原则) | 为什么主干是流水线、为什么模型只做四件事、为什么护栏在代码里 |
| [链路](#链路) · [架构](#架构两层能力与约束分开) | 一次提问走的 8 步，以及外层循环 / 内层固定路径的分界 |
| [快速开始](#快速开始) · [在 PyCharm 里跑](#在-pycharm-里跑) | 装依赖、配 .env、点绿三角 |
| [目录结构](#目录结构) | 每个文件干什么，哪些是手写的、哪些是脚本同步的 |
| [配置项速查](#配置项速查) | 全部环境变量：默认值、作用、什么时候动它 |
| [三个入口](#三个入口) · [现在能问什么](#现在能问什么) | 网页 / 命令行 / HTTP API，已录入的指标清单，以及「为什么会跌」怎么答 |
| [一次问答花几次调用、扫多少数据](#一次问答花几次调用扫多少数据) | 成本与时延画像（含实测数字） |
| [实现细节](#实现细节) | 8 步各自的坑：别名喂给模型、为什么不做向量检索、护栏四个易错点…… |
| [模块职责](#模块职责) · [测试怎么组织的](#测试怎么组织的) | 每个文件的职责与行数；502 个测试各钉住什么 |
| [知识库](#知识库) · [知识库怎么长大](#知识库怎么长大) | 卡片怎么写、缺口怎么变成需求 |
| [失败路径](#失败路径一半的代码在处理失败) · [防护三层](#防护三层) | 十几种失败各自的处置，以及绝不做什么 |
| [接 MaxCompute](#接-maxcompute) | 换数据源、AK 只读、先 fixture 再 odps |
| [排障手册](#排障手册) · [常用操作手册](#常用操作手册) | 症状 → 先看哪儿 → 怎么办 |
| [上线前 checklist](#上线前-checklist) | 从"能跑"到"给人用"还差哪几步 |
| [验收记录](#验收记录) | 真实跑出来的成绩（含日期和环境） |
| [还差什么](#还差什么) | 还没达标的几条（卡片口径待确认、鉴权、审计、成本护栏……） |

## 三条设计原则

**1. 主干是流水线，不是 agent 循环。**
取数的步骤是确定的——解析、检索、生成、校验、执行、呈现，顺序不变。让模型自由决定"下一步调什么工具"只会带来三个问题：可能跳步骤（不查 schema 直接编字段名）、可能乱调（浪费 token）、出了错难以定位。唯一的循环嵌在 SQL 生成环节：`生成 → 校验 → 失败带错误重来`，硬上限 3 次。

**2. LLM 只做四件事**：意图解析、SQL 生成、ECharts option、结果解读。其余全是普通 Python 代码。模型碰的地方越少，不可控的地方就越少。

**3. 信任放在代码上，不是提示词上。**
MaxCompute 按扫描量计费，一句没有分区过滤的 SQL 能扫掉整张历史表。护栏在 `src/guard.py` 里硬拦，不指望模型自觉。

## 链路

```
用户："拆一下 sitin 昨天各产品的通话收入"
  │
  ├─[1] 意图解析   src/parse.py       LLM → {指标, 实体, 时间, 拆解维度}
  ├─[2] 指标定位   src/retrieve.py    代码，按 name + aliases 精确匹配卡片
  ├─[3] 实体解析   src/entity.py      代码，只查字典，查不到就报错
  │
  │   ┌── 问「为什么」时在这里分岔（见下面「还能问『为什么』」）──┐
  │   └→ src/attribution.py  按卡片声明的维度逐期各跑一遍 [4]~[7]，
  │                          与对照期比较后由 LLM 写报告
  │
  ├─[4] 时间换算   src/partition.py   代码，日期运算 + 分区存在性检查
  ├─[5] SQL 生成   src/generate.py    LLM，prompt 由卡片 + 字段清单填出
  ├─[6] 护栏校验   src/guard.py       代码，十二类静态检查
  ├─[7] 执行       src/datasource.py  pyodps
  └─[8] 呈现       src/chart.py       LLM 出 option JSON，代码套 HTML 模板
                   src/interpret.py   LLM，禁止编造因果
```

前 5 步是取数，后 3 步是呈现。**SQL 不对，图画得再漂亮也是错的**，所以顺序不能颠倒。

第 [1] 步有上一轮时会走**槽位合并**而不是从零解析——见下面「多轮追问」一节。

归因**不是另一条链路**：它复用同一条 [4]~[7]（每次查询都过同一段护栏），
只是多跑几遍、换拆解维度，且拿模型写报告替代 [8] 的「数字由代码写」。

## 一次问答花几次调用、扫多少数据

要花钱的地方只有两处：**LLM 调用次数**和**MaxCompute 扫描量**。两边都能提前算出来。

### LLM 调用次数

| 问法 | 次数 | 花在哪 |
|---|---|---|
| 单表指标取值（例："昨天各产品的通话收入"） | **6** | 外层路由 1 + 意图解析 1 + 生成 SQL 1 + 解读 1 + 图表 1 + 收尾 1 |
| 多表指标（例："昨天的退款率"） | **5** | 少掉"生成 SQL"——SQL 由代码拼（`src/multitable.py`） |
| 问结构（"这张表有哪些字段""有哪些指标"） | **2** | 路由 + 收尾；**零 SQL、零扫描** |
| 闲聊（"你好"） | **1** | 不强制调工具 |

多出来的次数只在失败时发生：护栏拦下或执行报错会带着错误回灌再生成一次 SQL（上限
`QIULIWA_MAX_SQL_RETRY`，默认 3）；图表数据点数和结果行数对不上会再要一次 option（默认 3 次）。
**这两条重试都是有界的**，不会无限烧。

调小 `QIULIWA_MODEL_PARSE` / `QIULIWA_MODEL_INTERPRET` 到便宜模型是最直接的省钱办法——
只有 `MODEL_SQL` 必须用旗舰（便宜模型会编字段名）。

### 扫描量

护栏强制"分区必须是字面量"，所以：

- **单日问题**（"昨天"）= 精确 1 个分区
- **区间问题**（"近 7 天"）= 算出来的那个闭区间，7 个分区
- 分区列被函数包住（`date_sub(pt, 1)`）会被拦——那种写法分区裁剪失效，会扫全表
- `SELECT *` 也被拦，只扫显式列出的字段

一句话：**扫描量由问题本身决定，不由模型的心情决定**。这也是护栏里"必须有分区字面量"
那条存在的全部理由——MaxCompute 按扫描量计费。

### 本机实测（2026-09-27，DeepSeek + 生产库 sitindw）

| 场景 | 耗时 | 说明 |
|---|---|---|
| 10 个典型问题走完"解析 → 生成 SQL → fixture 执行" | 15 秒 | 平均一个问题 1.5 秒，prompt 都不长 |
| 完整 odps 端到端（意图 + SQL + 解读 + 图表 + 一次真实扫描） | 16 秒 | 含元数据与一次单分区聚合 |
| 指标定位探针（10 次解析调用） | 8.5 秒 | prompt 里带别名清单 |

本地开发全走 `fixture`，**零扫描成本**；命令行的 `--dry-run` 只花 LLM 的钱，不扫数据。

## 架构：两层，能力与约束分开

```
用户提问
  │
  ▼
harness/loop.py          外层：模型决定「调哪个能力」
  ├── query_metric       取数      → 内部是上面那 8 步固定流水线
  └── query_knowledge    查知识库  → 纯本地读表结构，零 SQL、零成本
```

**外层是循环，内层是固定路径。** 这条线画在「能力 vs 约束」上：

| | 谁决定 | 例子 |
|---|---|---|
| **能力** | 模型选 | 该查数还是该查表结构；以后还会加 DataWorks、文件分析 |
| **约束** | 代码强制 | 护栏、分区存在性检查、口径强制注入、实体字典查表、图表数据点数校验 |

护栏不能做成"模型可以选择的工具"——那等于把安全检查降级成建议。所以它留在
`query_metric` 内部，模型没有机会跳过。**想加一个新能力就加一个工具文件，主干一行不改**：

```python
# src/harness/registry.py 里加一行
ToolEntry(name=QueryDataWorksTool.name, tool=QueryDataWorksTool())
```

这是 siyu 的做法：`DataApprovalAgent` 也是 think-act 循环，但 system prompt 把路径锁死在 4 步上。用循环的框架，走固定的路。

**一个关键细节：最终回答用工具产出的原文，不让模型复述。**
模型看到 `37424.34` 转述成"约 3.7 万"是常见行为，而取数系统里每个数字都要经得起对账。
所以工具结果标了 `is_final`，循环直接把它当最终回答——模型那句"已完成"只是流程收尾，不进结果。
这条有测试钉住（`tests/test_harness.py::test_loop_returns_tool_output_not_model_paraphrase`）。

### harness 的健壮性

循环这一层管四件事，都是"给公司用"需要的东西：

| | 内容 |
|---|---|
| **四层预算** | 步数 / 单工具次数 / 时间 / token，各自独立触发 |
| **10 个终止原因** | `final_answer` / `step_budget_reached` / `tool_cap_reached` / `time_budget_reached` / `token_budget_reached` / `tool_parse_error` / `client_cancelled` / `provider_no_stop_event` / `tool_execution_disabled` / `unknown`。**每一个都有代码真的会产生它**——枚举里挂两个永远不会出现的值，排障时只会误导人 |
| **错误分桶** | `error_type@tool_name`，排障时一眼看到"哪类错在哪个工具上" |
| **收尾而非硬切** | 预算耗尽时告诉模型"基于已有信息给最终回答"，比抛异常给用户的体验好；客户端断开则直接停手（下一次 LLM 调用和扫描量都不花） |

没有这几样，线上出问题时你只知道"没给出结果"，不知道是预算耗尽、模型没按格式调工具、
还是工具本身报错。

## 快速开始

```bash
uv venv --python 3.12 && uv pip install -e ".[dev]"

# 一次拉齐所有同步产物：表结构 + 线上 ETL + 业务字典（需要 .env 里的 AK 和 MC 配置）
python -m src.sync_schema --source odps \
    --ddl --etl --entities \
    --markdown knowledge/tables/schema.md
```

## 目录结构

```
qiuliwa/
├── run.py                      启动网页服务（唯一的启动入口）
├── .env / .env.example         配置与键名模板（.env 不入库）
├── config.json                 ← 本地的密钥草稿，.gitignore 挡着，代码不读它
├── pyproject.toml              依赖声明 + ruff / pytest 配置
│
├── src/
│   ├── harness/                agent 循环这一层
│   │   ├── base.py             工具契约（ToolContext / ToolResult）
│   │   ├── registry.py         声明式工具注册表（加能力只改这里）
│   │   ├── loop.py             think → act → observe 主循环
│   │   ├── budget.py           四层预算：步数 / 单工具次数 / 时间 / token
│   │   └── metrics.py          终止原因 / 错误分桶 / 治理摘要
│   ├── tools/
│   │   ├── query_metric.py     【能力】取数（内部是 8 步固定流水线）
│   │   └── query_knowledge.py  【能力】查结构（零 SQL、零成本）
│   ├── parse.py  retrieve.py  entity.py  partition.py       [1]~[4]
│   ├── generate.py  guard.py  datasource.py                 [5]~[7]
│   ├── chart.py  interpret.py                               [8a][8b]
│   ├── multitable.py           多表指标的 SQL 拼装（模型不参与）
│   ├── kb.py  cardfile.py      知识库加载 / 匹配 / 热更新 / 卡片解析
│   ├── card_draft.py           从参考 SQL 起草卡片字段（维护者命令行工具）
│   ├── sync_schema.py          表结构 / ETL / 业务字典同步（维护者命令行工具）
│   ├── gaps.py  notify.py      缺口台账 / 飞书通知（出方向）
│   ├── lark.py                 飞书双向机器人（进方向，长连接）
│   ├── conversation.py  history.py   多轮会话状态 / 历史落 SQLite
│   ├── llm.py  config.py       LLM 通路 / 配置
│   ├── cli.py  web.py          命令行 / 网页入口
│   └── render.py               服务端出图（Playwright，可选依赖）
│
├── knowledge/                  ★ 改这里就能改它的行为
│   ├── metrics/sitin.md        ★ 手写：全部指标卡片（15 张）
│   ├── metrics/_模板.md        ★ 手写：新卡片照它写
│   ├── entities/*.yaml         脚本同步：业务字典（app / channel）
│   ├── tables/schema_cache.json 脚本同步：表结构缓存（21 张表）
│   ├── tables/ddl/  etl/       脚本同步：建表语句 / 线上 ETL（49 个）
│   ├── boundaries/README.md    ★ 手写：哪些问题必须拒答
│   └── sitin_指标 wiki.md       ★ 手写：人读的口径文档
│
├── static/                     网页前端（index.html + echarts.min.js）
├── tests/                      502 个测试 + 两个需要真模型的验收脚本
├── output/                     图表 HTML（gitignore，不自动清理）
└── data/                       历史对话 history.db / 缺口台账 gaps.db（gitignore）
```

一句话分界：**`knowledge/` 里的内容和 `src/` 里的代码是两件事**——加指标只动 `knowledge/metrics/`，
加能力才动 `src/`。

## 配置项速查

全部配置都走环境变量（或 `.env`），代码里不留默认密钥。带 `QIULIWA_` 前缀的由 `src/config.py` 读取，
不带的（`ALIYUN_*` / `MC_*`）是给 pyodps 这类第三方库直接读的。

### LLM

| 键 | 默认 | 作用 | 什么时候改 |
|---|---|---|---|
| `QIULIWA_LLM_PROVIDER` | `openai` | `openai`（兼容端点，含 DeepSeek/内网网关）或 `anthropic` | 换供应商 |
| `QIULIWA_LLM_BASE_URL` | 空 | 兼容端点的地址 | 内网网关；留空走官方 |
| `QIULIWA_LLM_API_KEY` | 空 | 密钥。**不填就跑不起来**（会明确告诉你缺它） | 必填 |
| `QIULIWA_MODEL_SQL` | 空 | 生成 SQL 的模型。**必须旗舰**——便宜模型会编字段名 | 换模型 |
| `QIULIWA_MODEL_PARSE` | 空 | 意图解析的模型（留空回落到 `MODEL_SQL`） | 想省钱 |
| `QIULIWA_MODEL_INTERPRET` | 空 | 解读的模型（同上） | 想省钱 |
| `QIULIWA_LLM_TIMEOUT_SECONDS` | `120` | 单次请求超时。**不传的话 SDK 默认 10 分钟**，网关卡住会占住工作线程 | 网关慢/想更快失败 |
| `QIULIWA_LLM_MAX_RETRIES` | `2` | SDK 层重试次数。最坏 ≈ (1+重试)×超时 = 6 分钟/次调用 | 同上 |

### MaxCompute

| 键 | 默认 | 作用 | 什么时候改 |
|---|---|---|---|
| `ALIYUN_AK_ID` / `ALIYUN_AK_SECRET` | 空 | RAM 子账号凭证，**权限只给 Select** | 必填（切 odps 时） |
| `MC_PROJECT` | 空 | 项目名（现为 `sitindw`） | 换库 |
| `MC_ENDPOINT` | 空 | 公网 `http://service.<region>.maxcompute.aliyun.com/api`，VPC 是 `-vpc` 那个 | 换网络环境 |
| `QIULIWA_DATASOURCE` | `fixture` | `fixture`（本地样例库，真跑 SQL）或 `odps`（生产） | 生产用 `odps` |
| `QIULIWA_FIXTURE_DIR` | `./tests/fixtures` | fixture 模式的 CSV 目录 | 换样例数据 |
| `QIULIWA_ODPS_QUERY_TIMEOUT_SECONDS` | `900` | 单次 MC 查询的墙钟上限；超时会 `instance.stop()` 掐掉实例 | 查询普遍快时调小，尽早失败 |
| `QIULIWA_ODPS_MAX_SCAN_BYTES` | `0`（不限） | 预估扫描量的硬门控（映射 `odps.sql.metering.value.max`），超了由 MC 直接拒绝执行 | 观察几天真实分布后再设，别一上来就卡紧 |

### 链路与预算

| 键 | 默认 | 作用 | 什么时候改 |
|---|---|---|---|
| `QIULIWA_MAX_SQL_RETRY` | `3` | 取数内部 `生成→护栏→执行` 的硬上限 | 想更省钱就调到 2 |
| `QIULIWA_MAX_AGENT_STEPS` | `8` | 模型的 think 轮数上限 | 复杂问题多时放宽 |
| `QIULIWA_MAX_TOOL_CALLS_PER_TOOL` | `4` | 同一个工具在一轮里最多被调几次 | 防"反复查同一张表" |
| `QIULIWA_MAX_AGENT_SECONDS` | `300` | 整轮墙钟上限 | 按机器和耐心调 |
| `QIULIWA_MAX_DIALOGUE_TOKENS` | `60000` | 整轮上下文估算上限（按字符数估） | 一般不用动 |
| `QIULIWA_MAX_CHART_RETRY` | `3` | 图表 option 解析失败重试 | 一般不用动 |
| `QIULIWA_ROW_LIMIT` | `10000` | 结果集行数上限（没有 LIMIT 时兜底补上） | 结果被截断时调大 |
| `QIULIWA_PARTITION_FALLBACK_DAYS` | `1` | 分区未产出时向后回退几天；`0` = 不回退，直接说"数据未产出" | 调度延迟大时调大 |
| `QIULIWA_ATTRIBUTION_MAX_QUERIES` | `20` | 一次归因最多查几条 SQL。正常卡片是 `2 + 2×可拆维度数`（最多 7 个维度 = 16 条） | 卡片维度多、想收紧成本时调小 |
| `QIULIWA_ATTRIBUTION_DEADLINE_SECONDS` | `180` | 一次归因的墙钟上限。**agent 循环那层拦不住它**（归因在一次工具调用内部跑完），所以必须自带 | 嫌慢就调小 |
| `QIULIWA_DDL_DIR` | 空 | 只有 `sync_schema --source ddl` 用 | 离线引导时 |

### 飞书

| 键 | 默认 | 作用 | 什么时候改 |
|---|---|---|---|
| `QIULIWA_LARK_WEBHOOK` | 空 | 自定义机器人 webhook，**只出不进** | 只要通知、不想建应用 |
| `QIULIWA_LARK_APP_ID` / `_SECRET` | 空 | 机器人应用凭证，**双向**（也能主动发） | 要用双向问答 |
| `QIULIWA_LARK_BOT_ENABLED` | `false` | 双向问答（在飞书里提问、机器人回卡片）总开关，只管"网页服务顺带拉起机器人" | 要在飞书里直接问就设 `true`；只想单独跑机器人则用 `python -m src.lark`（不看它） |
| `QIULIWA_LARK_NOTIFY_TO` | 空 | 通知收件人 ID（open_id 最稳；email 不需要通讯录权限） | 换收件人 |
| `QIULIWA_LARK_NOTIFY_ID_TYPE` | `open_id` | 收件人 ID 类型：`open_id` / `user_id` / `email` / `chat_id` | 跟着上面的 ID 改 |
| `QIULIWA_LARK_MODE` | `ws` | `ws` = 长连接（不需要公网回调地址）；`http` 未实现 | 一般不动 |

两个都配时优先走 webhook（少一次换 token 的往返）。只发通知**不需要装 lark-oapi**；
要用双向问答就得 `uv pip install -e .` **并且**把 `QIULIWA_LARK_BOT_ENABLED` 设成 `true`
（默认是关的：卡片里的数字不方便选中复制，日常在网页上复制更顺手）。

### 服务

| 键 | 默认 | 作用 |
|---|---|---|
| `QIULIWA_HOST` | `0.0.0.0` | 监听地址（绑 0.0.0.0 是为了局域网能连；浏览器要用打印出来的 `127.0.0.1` 地址） |
| `QIULIWA_PORT` | `18050` | 端口，`run.py --port` 可覆盖 |
| `QIULIWA_DATA_DIR` | `./data` | 历史对话 / 缺口台账放哪儿。跑冒烟或联调时指到临时目录，就不会往真实历史里写测试问答（留空 = 用默认） |
| `LOG_LEVEL` | `INFO` | 日志级别。排障时用它看 `keyword=` 那些行 |

## 在 PyCharm 里跑

打开项目后，**右上角运行配置下拉选「qiuliwa」，点绿色三角**就起来了。
（配置在 `.idea/runConfigurations/qiuliwa.xml`，已提交，同事打开就有。）

它跑的是 `run.py`，工作目录是项目根，输出走终端模拟器——这样 ANSI 颜色正常，
Ctrl+C 也能让在途的 SSE 跑完再退，不会被硬掐。

**如果点了报「缺少 pydantic_settings / pyodps」**，说明项目解释器指到了系统 Python 或
Anaconda，而依赖装在项目自带的 `.venv` 里。`run.py` 会直接把该用哪个解释器、去哪儿改打印出来：

```
跑不起来：当前解释器里缺少 pydantic_settings。
  当前解释器  G:\Anaconda\python.exe
  应该用它    G:\presence\qiuliwa\.venv\Scripts\python.exe

PyCharm 里改：Settings → Project: qiuliwa → Python Interpreter →
  Add Interpreter → Existing → 选上面那个路径
```

想省掉这几下点击，可以跑一次配解释器的脚本（**先关掉 PyCharm**，它退出时会覆盖配置）：

```bash
python scripts/setup_pycharm.py          # 配好
python scripts/setup_pycharm.py --check  # 只看状态
```

依赖的外部服务：**DeepSeek**（LLM）、**MaxCompute**（数据）、**DataWorks**（拉 ETL 脚本）。
飞书是可选通道。配置全在 `.env`（从 `.env.example` 复制），只有键名的占位没有真值。

## 三个入口

### 1. 网页（日常用这个）

```bash
python run.py                 # 默认 http://0.0.0.0:18050
python run.py --port 8080     # 换端口
```

浏览器打开先是**首页**：中间是问候语和数据概览（项目、表数、指标数、数据源），
下面把已录入的指标和几张表摆成可点的标签——点一下就直接帮你问，不用自己组织语言。
问过一句之后，输入框落到页面底部，内容变成**对话流**往上叠。

回答卡片里有：
- **工具调用集合**（可折叠）——实时显示系统在做什么：选了哪个工具、命中了哪张卡片、
  分区是多少、第几版 SQL、护栏拦了什么。这是把黑盒变透明盒的地方。
- **答案 + 数据口径引用**——数字旁边永远跟着口径，不用另开页面查
- **图表 / 代码两个页签**——看图和看 ECharts 配置切换
- **数据表直接显示在图表下面**——想核对/复制数字不用点开折叠；数字格式与飞书卡片一致
  （金额两位小数 + 千分位）。表格超过 200 行才截断，并写明"共 N 行，此处展示前 M 行"
- **明细折叠**——实现链路、实际 SQL、数据表、注意事项

**左边是历史对话**，按今天 / 昨天 / 年月分组，点一下打开、接着聊。
历史存在 `data/history.db`（SQLite），重启不丢，你可以直接拿 SQL 去查。
每条历史存的不只是问答，还有**意图槽位和图表配置**——所以重开旧对话
既能看到当时的图，问「那近7天呢」也仍然是在延续它，不是新会话。

### 2. 命令行

```bash
# 单次问一句
python -m src.cli "sitindw 昨天的通话收入"

# 交互模式：不给问题就进，可以连着问，/new 忘掉上文，/exit 退出
python -m src.cli

# 只看生成的 SQL，不执行（不花钱、不扫数据）
python -m src.cli "昨天各渠道的投放花费" --dry-run

# 跳过"先看 SQL 再执行"的人工确认
python -m src.cli "..." --yes
```

默认会**把生成的 SQL 打出来等你确认再执行**——自助取数场景没人盯着，早期保留这一步人工确认
用来建立对生成质量的信心。跑顺之后用 `--yes` 关掉。

### 3. HTTP API（给别的系统调）

```bash
curl -N -X POST http://127.0.0.1:18050/api/ask \
  -H "Content-Type: application/json" \
  -d '{"question":"昨天各渠道的投放花费"}'
```

SSE 流式返回，事件类型见 `src/web.py`。带 `conversation_id` 就能接着上一轮问
（响应里会回一个新的）。`GET /api/health` 是存活探针，只回 `{"ok": true}`
（**不暴露指标名和表数**——它不需要认证，局域网里谁都能调；要看数据源和知识库状态看启动日志）。

## 现在能问什么

指标卡片在 `knowledge/metrics/sitin.md` 里，按域分章节。**全部来自公共层（DWD / DWS / DIM），
没有一张 ADS**——ADS 是报表产物，口径会被单张报表绑死：

| 域 | 指标 | 来源表 |
|---|---|---|
| 交易 | 支付金额 / 付费笔数 / 付费用户数 | `dwd_trade_payment_di` |
| 交易 | 退款金额 / 退款笔数 | `dwd_trade_refund_di` |
| 交易 | **退款率**（多表） | refund + payment |
| 交易 | **净营收**（多表） | payment − refund |
| 社交 | 通话收入 / 通话订单数 / 通话付费用户数 | `dwd_social_call_di` |
| 用户 | **日活 DAU** | `dws_user_active_profile_df` |
| 用户 | 恋爱铃 CTR / 视频通话接通率 | `dws_user_active_profile_df` |
| 投放 | 投放花费 / 投放 ROAS | `dws_ug_level_stat_di` |

生成的 SQL 一律**带全限定表名**（`sitindw.xxx`）——模型常只写表名不写项目前缀，
在本项目里能跑通，但你拿它去 DataWorks 控制台复现就失败。代码统一补齐，不指望模型记得。

另外**问结构也能答**（走 `query_knowledge`，零 SQL、零成本）：

```
dwd_social_call_di 有哪些字段
有哪些指标可以用
call_revenue 的口径是什么
这张表怎么分区的
```

不在知识库里的指标会明确说「还没录入」，**不会挑一张表试**——这是设计如此，见下面「失败路径」。

### 还能问「为什么」

```
9月通话收入为什么跌
近7天支付金额怎么回事
分析下什么原因          ← 接着上一轮问也行
```

这不是让模型自由探索数仓——它和普通取数走**同一条链路**（卡片 + 十二类护栏），
只是多做几件事：

```
当期   = 你问的那一段（如「9月」→ 9/1~9/25，未结束的周期截到昨天）
对照期 = 紧邻的等长前一期（8/1~8/25 —— 25 天对 25 天，不是 25 天对 31 天）

查询计划 = 2 + 2×可拆维度数
    本期总计、对照总计，然后每个维度各查一次本期、一次对照期
拆解维度**只能来自卡片声明的 entity_columns**（模型无权新增）
```

三条不能破的约束：

- **对照期必须等长。** 拿 25 天的 9 月比 31 天的 8 月，比出来的"跌幅"里有 6 天是日历
  造成的、不是业务造成的——归因结论建立在这种差值上，比不给结论更糟。代码按已过天数裁剪。
- **总计由代码给模型，不让模型把维度值加起来。** 各维度去重之后相加 ≠ 整体去重，
  这对 `count(distinct user_id)` 这类指标是硬错误。
- **没有可拆维度的卡片不做归因**，如实说明并给趋势（多表卡片就是这种：它的 SQL 本来就是
  每天一行、指标是比率，"区间总计"不是一个能直接查出来的数）。不给一份看着完整的假归因。

报告正文由模型写（markdown，页面**渲染成标题和真表格**），照思语的形态：
标题带现象、**每个维度一小节且小节标题就是结论**（「新用户是冲高主因」，不是中性的
「按新老用户拆解」）、末尾 `✅ 综合结论` 加一张「工具调用明细」（类型 | 内容 | 影响）。

代码另外给一份**可核对的凭据**：「归因查询的 SQL」折叠块列出每次查询的原文；
其中**口径被悄悄改窄的会在折叠外直接报警**——十二类护栏只核"卡片声明的过滤有没有漏"、
不核"有没有多"，所以「SQL 多写了一句 `AND app_name = 'sitin'`」是唯一能静默换掉口径的通道，
而数字看着完全正常。

### 时间怎么写、按什么粒度看

时间有两种写法，**任意区间都支持**（端点可以是天、月、年，写法不限）：

| 写法 | 例子 | 落到 SQL |
|---|---|---|
| 相对 | 昨天 / 前天 / 近7天 / 上周 / 本月 / 上月 / 本季度 / 今年 / 去年 | `pt = '20260925'` 或闭区间 |
| 单日 | `2026-09-25` / `20260925` / `9月25日` / `2026年9月25日` | `pt = '20260925'` |
| **任意区间** | `9月1日到9月15日` / `2026-09-01~2026-09-15` / `2026年1月到3月` / `2025年到2026年9月` | `pt >= '20260901' AND pt <= '20260915'` |

两个约定：

- **未结束的周期，末端取昨天。** 数仓是 T-1，"本月/今年/本周"的末端不能取今天，
  否则必然查不到分区（回退一天也兜不住两天的滞后）。
- **起止点写反了会明确报错**，不会猜你要哪个方向。

**分组粒度**：按天 / 按周 / 按月 / 按季 / 按年都行（`2026 年每个月的总收入`、`近30天按天看趋势`）。
粒度**不需要在卡片里声明**——它作用在分区列上，表达式由代码算好交给模型照抄、
护栏再核对一遍：

| 粒度 | 表达式（`pt` 是分区列） |
|---|---|
| 天 | `pt` |
| 周 | `concat(substr(pt,1,4), '-W', cast(weekofyear(to_date(pt,'yyyymmdd')) as string))` |
| 月 | `substr(pt, 1, 6)` |
| 季度 | `concat(substr(pt,1,4), '-Q', cast(quarter(to_date(pt,'yyyymmdd')) as string))` |
| 年 | `substr(pt, 1, 4)` |

为什么不交给模型自由发挥：它容易写出 `date_format(pt,'yyyy-MM')` 这类写法，**而且可能在 WHERE 里
也套一层函数**——那样分区裁剪就失效了，等于全表扫描。代码只让它照抄一个"只碰分区列"的表达式。

**多表指标（退款率、净营收）也支持换粒度**：它们的 SQL 由代码拼，代码再在外面套一层汇总——
月度比率 = `sum(分子)/sum(分母)`（**不是**把每天的比率平均，那样会被小额行的极端比率带偏）。
所以「2026 年每月的退款率」拿到的是正确的月度口径。**去重计数类**（未来可能加的"角色 CTR"：
`count(distinct uid)`）不行——把每天的去重人数加总毫无意义，那种会明确说不支持。

---

# 实现细节

## 分工总表

| 步骤 | 谁做 | 输入 → 输出 | 失败了怎么办 |
|---|---|---|---|
| 1 意图解析 | LLM | 自然语言 → `{metric, entity, time, dimensions}` | 缺槽位就反问用户 |
| 2 指标定位 | 代码 | 指标名 → 卡片 | 匹配不到说"未录入"，不猜表 |
| 3 实体解析 | 代码 | "sitin" → `app_name='sitin'` | 查不到就报错让用户确认 |
| 4 时间换算 | 代码 | "昨天" → `pt='20260925'` | 分区未产出 → 回退或明确报错 |
| 5 SQL 生成 | LLM | 卡片+字段+槽位 → SQL 文本 | 走重试循环 |
| 6 护栏校验 | 代码 | SQL → 通过 / 拒绝+原因 | 拒绝原因回灌给模型重来 |
| 7 执行 | 代码 | SQL → DataFrame | 报错信息回灌给模型重来 |
| 8a 图表 | LLM+代码 | DataFrame → ECharts option | 校验不过重试，最终降级为只给数 |
| 8b 解读 | LLM | 数字 → 结论文字 | 同上 |

## [1] 意图解析：为什么用 LLM，以及别名为什么必须喂给它

自然语言的表达无穷——"拆一下""看下""最近""近七天""上周到今天"。规则枚举不完，这是 LLM 的强项。但输出必须是**严格的结构化 JSON**，好让下游代码处理。

**关键实现点：prompt 里要把每个指标的别名一起列出来。**

只给指标名时，模型看到「ROI」不知道它就是 `ug_roas`、看到「通话营收」不知道它就是 `call_revenue`，只好把用户原话原样返回，下游的确定性匹配就落空了。

实测（同一组 10 个口语化问法，脚本 `tests/probe_retrieval.py`，你可以自己复跑）：

| prompt 内容 | 命中且正确 | 误路由 | 未录入 |
|---|---|---|---|
| 只给指标名 | 9/10 | **1** | 0 |
| 给出「指标名（也叫：别名1、别名2）」 | **10/10** | **0** | 0 |

**误路由那一栏才是重点。** 只给指标名时，「昨天收入」被归一化成了 `net_revenue`——
用户问的是收入，拿到的是**净营收**（扣了退款、还减了渠道抽成的那个数）。这个数看着完全正常，
用户不会发现它回答了另一个问题，正是本系统最危险的那类失败。

而「收入」这个词明明白白写在 `payment_amount` 的别名里、不在 `net_revenue` 里。
**别名清单就是这份契约**——所以这个探针的判据是三档（命中且对 / 命中了但错 / 没命中）。
只判"命中了某张卡片"会把误路由算成通过，那个数字就没有意义了。

这条实测也回答了"要不要上向量库"：**语义泛化在 [1] 这一步就完成了**，而它由 LLM 负责。再加一层向量检索，是在两个已有的语义层中间再插一层，只会让定位结果更难解释（"为什么这个词命中了那张卡片"说不清）。等表涨到几千张、或口径文档变成非结构化的业务 wiki，再考虑。

`src/parse.py` 的 prompt 还有两条约束值得留意：库名/项目名不是实体（否则"sitindw 昨天…"会被当成产品名去查字典）；维度按用户原话填、不翻译成英文（字段映射归代码做，映射错了能查日志）。

## [2] 指标定位：为什么不用 LLM

指标名到卡片的映射是**查字典**，确定性的活。用代码有三个好处：快、便宜、**可审计**（日志里能明确打印"命中哪张卡片、匹配的是哪个别名"，`src/retrieve.py:53`）。

刻意**不做模糊/包含匹配**。包含匹配会把「付费率」命中到「付费金额」上，而付费率是派生指标（要 DAU 做分母），口径完全不同。宁可报"还没录入"，也不要返回一个看起来正常的错数。

维度映射做得宽一些，因为维度是用户原话（"按产品拆"）：先精确匹配字段名，再匹配中文描述，最后做包含匹配（"产品" ⊂ "产品名称"）。映射不到就报错并列出可用维度。

### 别名契约复核：给模型的选择加一道确定性兜底

模型偶尔会选错卡片，而**错的答案是看着正常的**。实测「查一下2026年每个月的总收入」**同一句跑两次
得到两个指标**：一次 `payment_amount`（对），一次 `net_revenue`（净营收，扣了退款和抽成）——
后者数字合理、界面无异常，用户分不出答错了。

所以 [2] 步之后加了一道复核（`_recheck_metric_by_alias`），只在**证据一边倒**时才纠正：

1. 模型选的那张卡片，在问句里**一个别名都没命中**
2. 问句里**没有**"净 / 扣 / 减 / 去掉"这类减法标记（有的话，模型选净类是合理的）
3. 另一张卡片**有**别名命中 → 按契约纠正到它

三条缺一条就不插手：宁可让用户看到模型的原选择，也不做半信半疑的改写。纠正会写进「工具调用集合」
那一栏（`模型选的是「net_revenue」，但问句里命中的别名属于「payment_amount」，按别名契约纠正`），
所以它是**看得见**的——这道兜底本身不是黑盒。

### 为什么没有向量数据库

这是整个项目里被问得最多的一个决定，值得单独写清楚。

**做法是两步，语义在第一步，匹配在第二步：**

```
用户原话：「昨天妹子们挣了多少」
   ↓ [1] 意图解析（LLM，输入是卡片里手写的别名清单）
标准指标名：call_revenue
   ↓ [2] 指标定位（纯代码，精确匹配 metric 名和 aliases）
命中的卡片
```

关键在第一步的输入是**封闭词表**：LLM 不自由发挥，只能从"call_revenue / 通话收入 / 妹子们挣的 / 通话营收 …"这份清单里挑一个。它做的不是"理解语义然后检索"，而是**把口语映射到清单里的一个词**。清单之外的说法，它就答不上来——这正是我们要的。

**优势：**

| | 说明 |
|---|---|
| 可解释 | 日志里能明确打印"命中哪张卡片、匹配的是哪个别名"。向量检索只能说"相似度 0.87"，而 0.87 和 0.91 之间没有语义差别 |
| 不会静默错配 | 精确匹配要么命中要么报"未录入"。向量检索的 top-1 可能是一张相近但不对的卡片，**而它会给出一整套看起来正常的数** |
| 零额外依赖 | 不需要 embedding 服务、不需要向量库、不需要索引同步。改完卡片立即生效，没有"索引还没重建"这种中间态 |
| 别名是人写的 | 「付费率」要不要等同于「付费金额」是**业务判断**，不是相似度能决定的。这一步留在人手里，等于把口径确认嵌进了知识库 |

实测：`tests/probe_retrieval.py` 用 10 个口语问法（"妹子们挣了多少""买量花了多少""ROI 怎么样"）跑真实模型，命中 10/10。

**代价：**

- **每个新指标必须手写别名。** 写漏了，用户换个说法就问不出来——但会推飞书通知，形成"缺什么补什么"的闭环，所以漏了是**可见的**，不是静默的。
- 别名清单会随指标数量线性增长，全塞进 prompt 迟早塞不下。当前 15 个指标完全没问题。
- 处理不了知识库之外的同义表述。但这里的取舍很明确：**宁可不认识，也不要认错。**

**什么时候该换向量库：**

- 指标涨到几百上千，别名清单塞不进 prompt
- 口径文档变成非结构化的业务 wiki（几千字一段的说明），需要按片段检索而不是按名字定位
- 需要跨文档的语义问答

在那之前，向量库是在**两个已有的语义层**（LLM 解析 → 代码查字典）中间再插一层，
只会让"为什么这个词命中了那张卡片"变得说不清。siyu 用向量库是因为它的知识库是
**非结构化 wiki 文档**、面向多个业务线；qiuliwa 的知识库是**一张张手写卡片**，
两者的检索需求不是一回事。

## [3] 实体解析：为什么绝不允许模型猜

字典里没有就明确报错。**绝不接受模型"推测"出一个产品名**——那种错误查出来的是别人的数据，比报错危险得多。

实体字典**不手写**，从维表 `dim_pub_app_df` 自动同步（68 个产品）：

```bash
python -m src.sync_schema --source odps --entities
```

手写的字典迟早和线上脱节，而脱节的字典会造成静默的错误——用户问 haven，字典里是旧的拼写，查出来 0 行，看起来像"没有数据"。

## [4] 时间换算：为什么它单独成一步

这是最容易出错、后果最严重的环节：分区错了要么查不到数，要么烧钱扫全表。它是纯日期计算，不需要 LLM。

**时区是卡片属性，不是全局配置。** sitindw 里投放表按北京时间切分区（投放账号挂在北京时区下），其余都是美东。写错会在日期边界上整体偏一天，而且查出来的数看着完全正常，只能靠约定防：

```yaml
partition: {key: pt, format: yyyymmdd, timezone: Asia/Shanghai}   # 投放表
partition: {key: pt, format: yyyymmdd, timezone: America/New_York} # 其他表（也是默认值）
```

它还兼职**分区存在性检查**：

```
请求 pt=20260925
  ├── 存在 → 用
  ├── 不存在 → 回退 T-2（可配置天数），并在输出里明确告知"已回退到 20260922"
  └── 回退也没有 → 抛 PartitionNotReady，如实说"数据未产出"
```

**绝不返回空结果当 0。** 用户看到"昨天通话收入为 0"会以为业务出了问题，而实际只是分区没跑完。宁可说"我查不到"，也不要给一个看起来正常的错数。这条有专门的测试钉住（`tests/test_partition.py::test_partition_missing_raises_never_returns_zero`）。

## [5] SQL 生成：prompt 是怎么"填"出来的

prompt 不是手写的，是从知识库填出来的。四个来源拼在一起：

```
【指标口径】  卡片 definition
【目标表】    卡片 source_table + layer + 分区字段与格式
【计算方式】  卡片 compute.expression
【固定过滤】  卡片 required_filters          ← 模型不得增删
【可用字段】  schema_cache 里这张表的完整字段清单（含中文注释）
【可拆维度】  卡片 entity_columns
【时间与实体】代码算出的分区字面量 + 实体过滤条件
【硬性约束】  五条
```

直接推论：**知识库的质量 = prompt 的质量 = SQL 的质量**。

字段注释的差别直接决定模型写不写得对：

```
os  string  -- 操作系统                          ← 模型得猜枚举值
os  string  -- 操作系统：1=iOS, 2=Android        ← 模型知道要过滤 os='2'
```

约束里有一条是从真实事故里长出来的（照抄 siyu）：**WHERE 里只能出现上面列出的字段，不要自己添加任何未声明的过滤条件**。模型看到 SQL 常会主动补一个 `status = 1`，而它不知道那会改变口径。

还有一条防的是另一种越界：**用户一次问了两个指标时，模型会"顺手"把没有卡片的那个也算出来**。
「昨天各渠道的支付金额和付费率」——付费率没有卡片，但 `count(distinct user_id)/count(1)`
对模型来说是常识，它会一起写进 SQL。表名合法、分区合法、口径过滤也都在，护栏拦不住，
而那一列的口径是模型当场发明的。两道防线：约束里明说只算一个度量，
执行后再检查结果列（`_invented_measures`），发现多出来的数值列就喂回去让它删掉。

## 多表指标：SQL 不交给模型

有一类指标天生跨表——比率的分母在另一张表里，或者分子分母各自来自同一张表的不同过滤条件。
这类指标的卡片**不写 `source_table`，改写 `components` + `join`**，SQL 由 `src/multitable.py` 拼，
模型一次都不参与：

```
单表指标：模型写 SQL  →  护栏核对        （灵活，靠 prompt + 检查兜住口径）
多表指标：代码拼 SQL  →  护栏同样核对    （死板，但关联规则一点都不能错）
```

区别在于**错误的可见性**。单表指标写错过滤条件，数字常常一眼就不对；
而多表指标关联键漏一个、左右表调个顺序、求和类用了明细关联——这三种都跑得通、有数、图画得出来，
界面上没有任何异常信号。所以拼装规则写死在代码里，卡片只声明「分量 + 关联规则」。

写法见 [`docs/multi-table-cards.md`](docs/multi-table-cards.md)。

## [5][6][7] 重试循环：错误回灌是它唯一的价值

```python
for attempt in range(MAX_RETRY):          # 默认 3
    sql = generate_sql(..., error_feedback=error_feedback)
    verdict = check_sql(sql, allowed_tables, partition_key)
    if not verdict.ok:
        error_feedback = f"SQL 校验未通过：{verdict.reason}"
        continue
    try:
        df = datasource.execute(sql)
        break
    except Exception as e:
        error_feedback = f"执行报错：{str(e)[:500]}"   # 原样喂回，不做摘要
```

三个特征：直线主干、有界重试、**错误信息回灌**。最后一条是循环真正产生价值的地方——数据库报错里的行号、字段名、类型不一致信息都是修复的线索，摘要会丢信息。

重试耗尽后**如实失败**，打印最后一版 SQL 和错误交人工，不假装成功。

## [6] 护栏：十二类检查，以及四个容易写错的地方

按 `check_sql` 里的执行顺序：

| # | 检查 | 拦的是什么 |
|---|---|---|
| 1 | 只允许单条语句 | 多语句注入（`;` 拼接） |
| 2 | 只允许 `SELECT` / `WITH` | DDL / DML（`insert`、`drop`…） |
| 3 | 禁止 `SELECT *` | 含 `t.*`、`distinct a.*`；扫无关列等于白花钱 |
| 4 | 必须有分区字面量 | 成本风险——MC 按扫描量计费，没有分区就是全表 |
| 5 | 分区区间必须和代码算出来的一致 | **两个方向都查**：写宽（`pt >= '20200101'`）= 多扫分区花钱；写窄（"近 7 天"写成 `pt = '20260925'`）= 数字小 7 倍而界面看不出来 |
| 6 | 卡片声明的口径过滤不能漏，**实体过滤也不能漏** | 漏了 `status = 'PAID'` / `level = 'account'` 数字会翻几倍；漏了用户指定的 app，拿到的是全平台的数——都看不出来 |
| 7 | **代码算好的时间粒度表达式必须原样出现** | 模型自己换个写法（`date_format` 之类）分出来的粒度就不是用户要的，而 SQL 照样跑得通、数字照样"看着正常" |
| 8 | 禁止查询隐私字段 | 手机号 / 邮箱；这条宁可误伤也不漏 |
| 9 | 表名必须在知识库白名单内 | 模型编表名，含**子查询里**和 `ON` 之后的逗号隐式 join（`FROM a, b`） |
| 10 | 禁止 ADS / AL 层 | 取数只走 DWD / DWS，理由见 `knowledge/boundaries/README.md` |
| 11 | 多表时每张表都要有分区过滤 | `WHERE a.pt='…'` 会把 JOIN 的第二张表放过去——那张表全分区扫描，按扫描量计费 |
| 12 | 没被引用的 CTE 不算数 | `WITH dummy AS (…合格条件…) SELECT … FROM 真表`：两道检查都能在 dummy 里找到条件，同时被绕过 |

**容易写错的地方一：字符串字面量要先抠掉再做关键字匹配。** 否则 `country = 'drop table'` 会被误判成 DDL。但分区检查必须用**保留字面量**的版本——字面量本身就是要检查的内容。所以 `src/guard.py` 里有两个函数：`_strip_comments`（只去注释，给分区检查用）和 `_strip_noise`（去注释+去字面量，给关键字和表名匹配用）。

**容易写错的地方二：CTE 名不是表名。** `WITH daily AS (...)` 里的 `daily` 会被朴素的正则当成表名，然后因为"不在白名单内"被误拦。要先解析出 CTE 名再排除。

**容易写错的地方三：分区列被函数包住。** `WHERE date_sub(pt, 1) = '20260924'` 语法合法但分区裁剪失效，会扫全表。这条也拦，并且报错信息会说清为什么。

**容易写错的地方四：按位置改 SQL 之前要先掩码。** `qualify_tables` 会给裸表名补 `sitindw.` 前缀，它是按匹配位置切片的。若直接对原 SQL 匹配，`remark = 'from haven'` 会被改成 `remark = 'from sitindw.haven'`——**过滤值被静默改掉，查出来的数直接不同**。所以匹配位置取自 `_mask_literals`（把字面量和注释换成等长空白，偏移不变），替换回原 SQL 上做。

拒绝原因要能直接回灌给模型当修复线索，所以每条拒绝都是一句完整的话而不是"校验不通过"。

## [7] 执行层：datasource 抽象

```python
class DataSource(Protocol):
    def execute(self, sql: str) -> pd.DataFrame: ...
    def partition_exists(self, table: str, partition_key: str, value: str) -> bool: ...
```

两种实现：

- **`FixtureDataSource`** —— 样例 CSV 灌进内存 SQLite，**真实执行**模型生成的 SQL。所以端到端测试验的是真行为，不是"我们以为它会生成什么"。SQLite 补了 `if` / `concat` / `to_date` / `weekofyear` / `quarter` 五个 MaxCompute 函数（时间粒度的表达式要用）——不补的话「按周」「按季」在本地直接执行失败，而且那两个表达式永远执行不到，等于零测试覆盖。
- **`OdpsDataSource`** —— pyodps。AK/SK 只从环境变量取，配置缺失时报错会直接告诉你缺哪几项。

**执行成本的两个闸（都只在 odps 这条路上生效）**：

- **查询超时 + 主动掐断**：`QIULIWA_ODPS_QUERY_TIMEOUT_SECONDS`（默认 900 秒）。超时后调 `instance.stop()` 停掉 MC 侧实例——按扫描量计费，客户端放手了它照样跑、照样计费，挂着的查询还会一直占着工作线程。
- **执行前的成本硬门控**：`QIULIWA_ODPS_MAX_SCAN_BYTES`（默认 0 = 不限）映射到 MC 的 `odps.sql.metering.value.max`，预估扫描量超阈值时**由 MC 直接拒绝执行**。先用 `COST SQL` 观察几天真实分布再定这个值，别一上来就卡紧。

**分区检查是三态，不是两态**：

| 情况 | 结果 | 为什么 |
|---|---|---|
| 分区存在 | `True` | —— |
| **确实不存在**（命中 MC/pyodps 的「找不到」特征） | `False` | 走回退；回退不到就说「数据未产出」 |
| **查不出来**（权限不够 / 网络不通 / 表名写错） | 抛 `PartitionCheckUnavailable` | 以前这些一律返回 `False`，于是三种完全不同的原因给的是同一句「分区还没有数据，请稍后再试」，用户会一直等一个永远不会来的数，而真实原因只在服务端日志里 |

「没产出」和「查不出来」给用户的是**两句话**：前者等一等就有，后者得去看权限、表名、网络。

表名改写只在 **FROM / JOIN 位置**做。对整条 SQL 做替换会把字符串字面量里的点号（`pkg_name = 'com.x.y'`）当成 `schema.table` 去加载，报一个和真正问题无关的错——这个坑我踩过一次。

## [8a] 图表：LLM 只出 option，代码校验数据一致性

比"让模型写整页 HTML"强的地方有两个：option 是 JSON，能 `json.loads` 直接检出错误并重试；模型写整页 HTML 经常漏标签。

**核心校验：`series[].data` 的元素个数必须等于结果行数。**

模型最危险的失败不是画得丑，是**画的数和查出来的数对不上**。这条校验专门拦它：编数、截断、多吐几个点都过不去，报错信息会带着「你的 data 有 3 个点，但查询结果有 5 行」回灌给模型重试。

`echarts.min.js` 引本地路径，不用 CDN——内网大概率不通，图会是一片空白。网页和飞书用**同一份 HTML 模板**渲染，两边的图必然一致。

画不出图不影响给数：数已经查到了，图是呈现层的加分项，失败只记日志并降级。

## [8b] 解读：唯一的硬要求是不编造

prompt 里明确写：**不要编造数据里没有的因果关系**，不要写"因为""这说明用户更喜欢"这类没有依据的推断；数据不足以下结论时直接说"数据不足以判断"。

实测有效：单日快照的解读会明确说"没有明显变化趋势"，而不是硬讲一个故事。

## 多轮追问：靠会话状态，不靠 agent 循环

用户会接着上一轮问，这是常态：

```
> 昨天各渠道的投放花费
  → GROUP BY channel，3 行
> 那只看 TikTok 呢
  → 继承指标和时间，加 channel = 'TikTok'，1 行
> 那近7天呢
  → 继承指标和实体，时间换成 7 天闭区间，出趋势
```

实现方式是把上一轮的**意图槽位**存下来，新问题做**槽位合并**而不是从零解析——"近7天呢"这种句子单独看没有指标，接上上一轮才有意义。是不是接着问交给 LLM 判断（判据：这句话能不能单独成立），代码不猜。

四个容易做错的地方：

**① 存时间"表达式"而不是算好的日期。** 存 `expr="昨天"` 而不是 `resolved="20260925"`。用户两天后再问"昨天"，指的是另一天——每次都用当前时间重新解析，才不会拿到过期的日期。这正是 `TimeSlot` 里 expr 和 resolved 分开的原因。

**② 判据是"有没有定位到指标"，不是"这一轮成没成功"。** SQL 跑失败、分区没产出、用户取消执行——这些都算"槽位是好的，可以继承"。用成功与否判断会让上下文永远传不下去（用户看到"查不到数据"接着说"那看近 7 天"，指的还是同一个指标）。

**③ 换指标时继承来的维度可能不存在。** 上一轮问"各产品的通话收入"（按 `app_name` 拆），这一句说"换成投放花费"——投放表里没有 `app_name`。这种情况**丢掉该维度并明确告知**，而不是报错把用户挡在门外；但如果维度是用户这次明确说的，仍然严格校验。

**④ 历史明细不进上下文。** 只留意图槽位和结论，不留上一轮查回来的几十行数据——下一轮会重新查，留着只会每轮重复计费。

会话落 SQLite（`data/history.db`）——**不是进程内存**，多实例看到的是同一份数据。
但要注意**同一个会话的并发请求要串行**：两个请求各自读一份、各自整轮写回，后写的
会把先写的盖掉（网页入口按会话加锁处理了这件事，见 `SqliteConversationStore.lock_for`）。
换成 Redis 也只是把"进程内"换成"跨进程"，这条约束本身不变。

## 一个真实问题的全链路

```
$ python -m src.cli "sitindw 昨天各产品的通话收入" --show-steps

[parse] 想查的指标：通话收入
[retrieve] 命中指标卡片 sitin.call_revenue，口径：当日已接通并计费的通话中，
           女方获得的总收入（美元），来源 sitindw.dwd_social_call_di
[partition] 统计分区 pt = '20260925'
[generate] 生成 SQL（第 1 次）…
[guard] 护栏校验通过
[execute] 查询完成，返回 20 行
[interpret] 解读完成
[chart] 图表已生成
```

生成的 SQL（一次就对，没走重试）：

```sql
SELECT app_name, SUM(amount) AS call_revenue
FROM dwd_social_call_di
WHERE pt = '20260925' AND status = 'PAID'
GROUP BY app_name
ORDER BY call_revenue DESC
LIMIT 10000
```

口径的三处约束都体现在里面：`status = 'PAID'` 来自卡片的 `required_filters`，`SUM(amount)` 来自 `compute.expression`，`app_name` 来自维度映射。

## 模块职责

| 文件 | 职责 | 行数 |
|---|---|---|
| `src/harness/base.py` | 工具契约（ToolContext / ToolResult） | 97 |
| `src/harness/registry.py` | 声明式工具注册表 | 85 |
| `src/harness/loop.py` | think → act → observe 主循环 | 417 |
| `src/harness/budget.py` | 四层预算：步数 / 单工具次数 / 时间 / token | 93 |
| `src/harness/metrics.py` | 终止原因 / 错误分桶 / 治理摘要 | 108 |
| `src/tools/query_metric.py` | 取数工具（单表模型写 SQL，多表代码拼）+ 归因分支 | 1319 |
| `src/tools/query_knowledge.py` | 查知识库（表结构 / 指标清单，零 SQL） | 251 |
| `src/attribution.py` | 归因：按卡片声明的维度逐期拆 + 对照期比较 + 报告 | 588 |
| `src/multitable.py` | 多表指标的 SQL 拼装、时间粒度外层聚合、关联规则校验 | 371 |
| `src/agent.py` | agent 入口（网页 / 命令行走它） | 116 |
| `src/pipeline.py` | 取数入口的薄兼容层 | 60 |
| `src/models.py` | 全链路数据契约（pydantic） | 307 |
| `src/config.py` | 配置，敏感项只走环境变量 | 121 |
| `src/cardfile.py` | 卡片文件解析（yaml 块 + Markdown 散文） | 233 |
| `src/card_draft.py` | 从参考 SQL 起草卡片字段（命令行工具） | 288 |
| `src/kb.py` | 知识库加载 + 确定性匹配 + 别名契约复核 + 热更新 | 355 |
| `src/gaps.py` | 缺口台账（未录入指标的计数与排行） | 189 |
| `src/notify.py` | 飞书通知（webhook / 应用两条通道） | 372 |
| `src/sync_schema.py` | 表结构 / ETL / 业务字典同步（含分页） | 745 |
| `src/parse.py` | [1] 意图解析 | 214 |
| `src/retrieve.py` | [2] 指标定位 + 维度/时间粒度解析 + 上下文组装 | 172 |
| `src/entity.py` | [3] 实体解析 | 52 |
| `src/partition.py` | [4] 时间解析（含任意区间）+ 时间粒度 + 分区检查 + 对照期 | 696 |
| `src/generate.py` | [5] SQL 生成 prompt | 177 |
| `src/guard.py` | [6] 护栏 + `extra_filters`（模型自加的过滤） | 806 |
| `src/datasource.py` | [7] 执行抽象（fixture / odps） | 289 |
| `src/chart.py` | [8a] 图表 + HTML 模板 | 259 |
| `src/interpret.py` | [8b] 解读 + 数字格式化 | 299 |
| `src/conversation.py` | 多轮会话状态（槽位继承） | 130 |
| `src/history.py` | 历史对话的持久化（SQLite） | 316 |
| `src/render.py` | 服务端出图（Playwright，可选） | 51 |
| `src/llm.py` | LLM 通路（Anthropic / OpenAI 兼容） | 413 |
| `src/cli.py` / `src/web.py` / `src/lark.py` / `run.py` | 三个入口 + 启动脚本（飞书长连接由 web 启动时拉起） | 1505 |

合计约 10000 行 Python（含 harness、工具层和卡片工具链），另外 6500 行在 `tests/`。

## 测试怎么组织的

```
pytest                          # 502 个（2026-09-28），不依赖网络和 LLM
python tests/acceptance_sql.py  # 10 个典型问题，用真实 LLM，验 SQL 正确率
python tests/probe_retrieval.py # 10 个口语问法，验指标定位命中率
python tests/web_smoke.py       # 网页端冒烟：真浏览器点一遍（需要起服务，见下）
```

502 个测试全部不依赖网络和 LLM。`pytest` 用桩 LLM 驱动整条链路，**fixture 数据源是 SQLite 真跑 SQL**，所以断言验的是真行为。重点覆盖失败路径——正常路径只有一条，失败方式有十几种：

| 测试 | 钉住的约定 |
|---|---|
| `test_guard.py` 参数化 | 坏 SQL 全部拦截，含 `t.*`、逗号 join、分区范围跑偏、口径过滤漏写、隐私字段；反过来，**语义一样就不许误拦**（口径过滤的空格 / 标点空格 / 表别名、`BETWEEN` 和单值 `IN` 分区、别的字段上的 8 位数字）；`extra_filters` 要认出**模型自己多写的过滤**（漏了就静默换了个口径），同时不能把分区裁剪 / 卡片口径 / 实体过滤 / 注释里的条件误报成"多写的" |
| `test_kb_integrity.py` | **知识库自身**：别名不冲突、维度在表里存在、口径过滤可满足；**改了文件不用重启**（卡片 / 业务字典都按 mtime 热更新，改坏了保留上一版） |
| `test_partition.py` | 分区缺失时明确失败，**绝不返回 0**；对照期必须是**紧邻的等长前一期**（9/1~9/25 对 8/1~8/25，不是对 8/1~8/31；「2026年1月到3月」是 90 天不是一个月） |
| `test_attribution.py` | 归因：对照期等长、`2+2×维度数` 条查询且类型齐全、每条 SQL 都带分区与口径过滤、**一条查询失败不带走其余维度**、对照期没产出时只给本期并说明、报告写不出来时数不能丢、总计返回多行时如实报错、用户假定的方向与实际不符要说出来、**没有可拆维度的卡片不做归因**、普通取数不产生归因记录 |
| `test_pipeline.py::test_guard_failure_feeds_error_back_and_retries` | 拒绝原因必须回灌给模型 |
| `test_pipeline.py::test_dimension_not_declared_on_card_is_rejected` | 模型不能发明维度名 |
| `test_pipeline.py::test_chart_data_mismatch_is_caught_by_validator` | 画的数必须等于查出的数 |
| `test_pipeline.py::test_default_timezone_is_us_eastern` | 时区默认美东 |
| `test_conversation.py` | 多轮：槽位继承、换话题不继承、失败不继承、换指标丢维度、时间表达式不冻结；**会话列表不截断**（截断等于丢历史） |
| `test_history.py` | 长对话的**最早几轮不能被覆盖**、坏 JSON 不让会话打不开；重开旧对话后槽位还在 |
| `test_harness.py` | 预算触发、终止原因枚举、错误分桶、工具选择、**最终回答用工具原文不复述**、后发生的失败不被早先的成功盖住、客户端断开即停、坏工具参数回灌、模型空回复与"自己决定不答"区分开；**「分析下什么原因」必须被认成数据问题**（改造前它不命中，模型于是自己编了句反问）；问"为什么"时**工具集收窄到取数工具**，别的问题一个不动 |
| `test_interpret.py` | **数字由代码给**（Decimal 精度、度量列识别、极值标签只取维度） |
| `test_tool_query_knowledge.py` | 表/字段/指标查询；**断言绝不碰数据源** |
| `test_multitable.py` | **多表拼装规则**：关联键一个不少、左右表顺序不变、列名都限定别名、生成的 SQL 能过护栏 |
| `test_cardfile.py` | 卡片解析：**写下的内容一条都不能丢**（认不出的标题并进口径而不是丢掉）、参考 SQL 没写死日期 |
| `test_notify.py` | 未知指标推飞书（卡片内容、节流、计数、两条推送通道、退出前 flush） |
| `test_agent.py` / `test_cli.py` | **入口边界**：`.env` 没配好、卡片写坏了、知识库读不出来时报一句人话，而不是甩 provider 的栈；dry-run 只打 SQL、失败走 stderr + 非零退出码 |
| `test_sync_schema.py` | 元数据同步：DDL 解析（`decimal(19,4)` / `map<string,int>` / 注释里的逗号）、解析不了的文件要留痕、`ads_` 表不进知识库、节点名带 `/` 不会毁掉整批落盘 |
| `test_lark.py` | 飞书**进方向**的接线：网页启动时真的去拉长连接、没装 SDK / 没配凭证只影响飞书通道本身、处理消息出错也要回一条而不是静默 |
| `test_frontend.py` | 网页内联脚本过 `node --check`（网页那部分没有 linter 兜底）；回答里必须有**直接可见的数据表**；分区号那种整数字符串不许被加千分位；归因的**查询明细要真的渲染出来**（它只躺在 payload 里等于没有）；**markdown 渲染器**真跑一遍——表格要出结构、分隔行不能当数据行、模型写的 HTML 必须被转义 |

另外三个**不进 pytest** 的脚本，因为它们依赖外部 LLM 或一个跑着的服务：

- `acceptance_sql.py`：用真实模型生成 SQL，再把 SQL 拿到 fixture 上执行（表名字段与生产一致），零生产开销地验证"模型写得对不对"。当前 **10/10**，验收标准是 ≥ 8。
- `probe_retrieval.py`：口语问法的指标定位命中率。当前 **10/10**。
- `web_smoke.py`：用真实浏览器把网页点一遍——**后端测试看不到的那些**都在这儿：
  图表出没出、数据表是不是直接可见、表里有没有浮点尾巴、连着问第二句按钮还灵不灵、
  失败之后能不能继续提问、「新会话」取消在途请求之后按钮恢不恢复、全程有没有 JS 报错。
  用法（**用 fixture 启服务，零扫描成本**）：

  ```bash
  QIULIWA_DATASOURCE=fixture QIULIWA_DATA_DIR=%TEMP%\qiuliwa_smoke python run.py --port 18052
  python tests/web_smoke.py --url http://127.0.0.1:18052     # 另一个终端
  ```

  `QIULIWA_DATA_DIR` 是为了**不往你的真实历史里写测试问答**；不加也能跑，但会在侧边栏留下几条。

---

## 知识库

知识库只手工维护**两样**东西，其余全部自动同步。

### 表结构：不要手工维护

`knowledge/tables/schema_cache.json` 由 `src/sync_schema.py` 生成。默认只收 `dim_` / `dwd_` / `dws_` 前缀——前缀过滤顺手就把 ADS / AL 排除在知识库外了。

```bash
python -m src.sync_schema --source odps                                    # 真实 MC（推荐）
python -m src.sync_schema --source odps --markdown ddl/sitindw_schema.md   # 同时出人可读文档
python -m src.sync_schema --source odps --entities                         # 同时同步业务字典
python -m src.sync_schema --source ddl --dir <hive ddl 目录>               # 离线引导，解析 Hive DDL
```

**字段注释的质量直接决定模型写得对不对**，这是取数 agent 的能力上限。同步脚本会在有字段缺注释时告警。

### 指标卡片：最有价值的一层

`knowledge/metrics/sitin.md` 里装全部指标，按域分章节。**加指标 = 在对应域下面追加一节**：

````markdown
## 社交域

### call_revenue 通话收入

```yaml
metric: call_revenue
aliases: [通话收入, 通话金额, 女方收入, 通话营收, 妹子挣的]   # 别名越多，步骤 1 归一化越准
domain: sitin                          # 业务域前缀，解决同名不同源
definition: 当日已接通并计费的通话中，女方获得的总收入   # ← 必须由口径 owner 确认
source_table: sitindw.dwd_social_call_di
layer: DWD                             # 必须是 DWD 或 DWS，护栏会校验
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(amount) AS call_revenue"}
entity_columns:                        # "拆一下"的维度必须是这里声明过的
- {name: app_name, desc: 产品名称}
required_filters:                      # 口径要求的固定过滤，模型不得增删
- "status = 'PAID'（只有已接通并计费的通话产生收入）"
```

#### 口径

兄弟表达：已接通通话数 = sum(if(status = 'PAID', 1, 0))。

#### 参考 SQL

```sql
select sum(amount) AS call_revenue
from sitindw.dwd_social_call_di
where {partition}
  and status = 'PAID'
```

#### 坑

- amount 是女方收入，不是男方支付金额，两者因抽成不同而不等
````

**层级是 `## 域` → `### 指标` → `#### 散文`。域只是导航，不进逻辑**——指标属于哪个域看它
yaml 里的 `domain` 字段，所以跨域的指标（比如付费率同时涉及交易和用户）不用硬挑一个域。

**为什么分两段。** `yaml` 代码块里是**代码要读的**——精确匹配卡片、护栏核对口径过滤、
拼多表 SQL，都靠它，必须是结构化的。下面那截是**写给人读的**——口径怎么来的、踩过哪些坑，
用 Markdown 写没有转义问题（在 YAML 里顺手打个英文双引号就会把字符串截断，整个知识库加载失败）。
散文标题认 `口径` / `参考 SQL` / `上游` / `坑` 这些关键字，**认不出的内容也不会丢**，会并进口径说明。

**参考 SQL 会进 prompt 当例子**，比用文字描述口径有用得多。分区必须写 `{partition}` 占位符
（或 `{pt}`）——写死日期的话模型会照抄一个过期日期，而那个日期恰好能跑通、恰好返回空结果，
看起来就像「那天没数据」。

**写 md 生成 yaml**：新开一节，只写 `### 口径` 和 `### 参考 SQL`，然后

```bash
python -m src.card_draft knowledge/metrics/sitin.md          # 起草并打印
python -m src.card_draft knowledge/metrics/sitin.md --write  # 起草并写回
```

工具从参考 SQL 里读表、表达式、过滤条件、分组维度（这些 SQL 里本来就写明白了），
再让模型补别名和维度说明，最后**过一遍卡片校验**——不合法的当场报出来，不会写进知识库。
口径对不对只有你知道，所以它只起草，落盘前你自己核对。

完整字段速查和写法见 `knowledge/metrics/_模板.md`；多表指标见
[docs/multi-table-cards.md](docs/multi-table-cards.md)。

**别贪多。** 只为确定要支持的问题写卡片，跑通后按需求频次排序继续扩。"先把知识库写全"是无底洞。

分区字段是 `pt` 不是 `dt`（sitindw 全库如此），格式 `yyyyMMdd`。

**时区**：`sitindw` 里除了投放表按北京时间，其余都是美东。所以默认值是 `America/New_York`，只有投放域的卡片显式写 `Asia/Shanghai`。写错会在日期边界上整体偏一天，而且查出来的数看着完全正常。

### 业务字典与边界

- `knowledge/entities/*.yaml`：从维表自动同步，**不要手工编辑**。
- `knowledge/boundaries/README.md`：哪些问题必须拒答。每条边界后面都有对应的代码或账号层拦截。

## 失败路径：一半的代码在处理失败

正常路径只有一条，失败方式有十几种，每一种都要有明确处置。**绝不能做的事**列在下面——这些边界比功能重要。

| 失败点 | 系统行为 | 绝不能做 |
|---|---|---|
| 意图缺槽位 | 反问用户（"哪个产品？"） | 自己脑补一个 |
| 指标未录入知识库 | 明确说"该指标还没录入" | 随便挑一张表试 |
| 实体查不到 | 报错，让用户确认名称 | 模糊匹配一个最像的 |
| 分区不存在 | 提示"数据未产出"或回退 T-2 | **静默返回 0** |
| SQL 校验不通过 | 带失败原因重试（≤3 次） | 跳过检查直接执行 |
| 执行报错 | 带报错信息重试（≤3 次） | 反复无上限重试 |
| 重试耗尽 | 打印最后一版 SQL + 错误，交人工 | 假装成功 |
| 结果为空 | 明确说"查不到数据" | 报 0 并画图 |
| 图表生成失败 | 照常给数，只记日志 | 因为画不出图就不给数 |

## 防护三层

| 层 | 位置 | 内容 |
|---|---|---|
| 生成期 | `src/generate.py` 的 prompt | 分区必须字面量、禁止 `SELECT *`、只允许知识库里的表、WHERE 只能用卡片声明的字段 |
| 提交期 | `src/guard.py` | 十二类，见「[6] 护栏](#6-护栏十二类检查以及四个容易写错的地方)」：多语句 / 非只读语句 / `SELECT *` / 缺分区字面量 / **分区区间与算出来的不符（写宽或写窄）** / **卡片声明的口径过滤漏写** / 隐私字段 / 表名不在白名单（含子查询与 `ON` 之后的逗号 join）/ 引用 ADS·AL / **多表时每张表都要有分区过滤** / **没被引用的 CTE 不算数** |
| 账号层 | RAM 子账号 | 只给 Select。SQL 被绕过也改不了数据 |

## 接 MaxCompute

当前接的是**生产库** `sitindw`（美国硅谷，endpoint `http://service.us-west-1.maxcompute.aliyun.com/api`），配置在 `.env` 里。

1. RAM 子账号权限**只给 Select**（不要用主账号 AK）
2. AK/SK 只走环境变量。`.env` 和 `config.json` 都已在 `.gitignore` 里
3. `python -m src.sync_schema --source odps` 同步表结构
4. 把 `QIULIWA_DATASOURCE` 从 `fixture` 改成 `odps`

`fixture` 模式用本地样例数据（SQLite 承载，真跑 SQL）走全链路，不依赖网络和 AK——开发和测试都走它。样例数据用 `python tests/fixtures/make_fixtures.py` 重新生成。

**生产库的注意事项**：MaxCompute 按扫描量计费，护栏里的分区字面量检查不是形式主义。先在 `fixture` 上把问题调对，再切 `odps`。

## 明确不做的事

- **不做向量检索。** 语义泛化由步骤 [1] 的 LLM 完成（实测：给出别名清单后口语问法命中 10/10）。理由、优劣势和"什么时候该换"见 [为什么没有向量数据库](#为什么没有向量数据库)。
- **不做细粒度的工具拆分。** 工具是粗粒度能力（取数、查知识库），不是单步动作。
  把 `check_sql` 做成模型可以跳过的工具，等于把安全检查降级成建议。
  约束必须在工具内部强制执行。
- **不碰 ADS / AL 层。** 那些表是报表的最终产物，口径为单张报表定制、可能含看不见的过滤，
  而且报表下线表就没了。**看 ETL 不等于可以取**——线上脚本拿来核对口径，
  但知识库里不能出现 ADS 表，否则等于把报表口径偷偷继承进自助取数体系。
  护栏代码里硬拦。
- **不让 LLM 生成口径。** 口径是组织问题，不是技术问题，内容必须由懂业务的人确认。
- **不手工维护表结构和业务字典。**

## 排障手册

### 先看哪儿

1. **网页**：回答卡片上的那句话（SSE 的 `result` 事件里的 `message`）——成功是数字+口径，失败就是原因
2. **命令行**：失败时走 stderr，退出码非零（`echo $LASTEXITCODE` / `echo $?`）
3. **日志**：`src.*` 的 INFO 行。排障专用的检索词都带 `keyword=`，见下表

| keyword | 什么时候打 | 带什么信息 |
|---|---|---|
| `service_started` | 服务起来 | 能点开的 url / 数据源 / 指标数 / 表数 |
| `kb_reloaded` | 知识库热更新 | 改完 `metrics/` 或 `entities/` 之后第一次请求会打 |
| `lark_bot_started` / `lark_bot_skipped` / `lark_bot_disabled` | 服务启动时 | 依次=长连接线程已拉起；没配凭证；双向问答关着（`QIULIWA_LARK_BOT_ENABLED=false`，默认） |
| `agent_governance_summary` | **每一轮问答结束** | 终止原因 / 轮数 / 工具调用数 / 错误分桶 / token / 耗时 |
| `missing_metric` | 问到没录入的指标 | 被问次数（没配通知通道时只记账） |
| `notify_missing_metric` | 通知已发出 | `via=webhook` 或 `via=app` |

```bash
python run.py > log.txt 2>&1        # 网页服务的日志
rg "keyword=" log.txt                # 排障入口
rg "keyword=agent_governance_summary" log.txt   # 复盘某一轮：为什么结束的
```

### 症状 → 怎么办

| 症状 | 先看哪里 | 常见原因 / 处置 |
|---|---|---|
| `跑不起来：当前解释器里缺少 pydantic_settings` | 终端 | 解释器指到了系统 Python / Anaconda。按提示改 PyCharm 解释器，或直接 `.venv\Scripts\python.exe run.py` |
| `跑不起来：没有配置 LLM key` | `.env` | 填 `QIULIWA_LLM_API_KEY`（和 `BASE_URL`、模型名） |
| `模型服务调用失败（APIConnectionError）` | `.env` + 网络 | base_url 写错 / 内网不通 / 网关挂了。日志里 `type=` 会区分超时、限流还是连接失败 |
| `模型没有返回任何内容` | provider 侧 | 网关截断或内容过滤。重试一次；一直这样就是上游问题 |
| `缺少口径要求的过滤条件：xxx` | 那张卡片 | 护栏拦的，会带着原因回灌重试；**反复失败**说明卡片的 `required_filters` 和真实字段对不上 |
| `SQL 里的分区值 … 和算出来的统计区间 … 对不上` | 卡片的 `partition.timezone` | 时区写错了（投放表 `Asia/Shanghai`，其余 `America/New_York`） |
| `表 xxx 不在知识库中` | `knowledge/tables/schema_cache.json` | 这张表没同步过，或表名拼错。跑 `sync_schema --source odps` |
| `分区 … 还没有数据` | 调度 | T-1 没产出。`QIULIWA_PARTITION_FALLBACK_DAYS` 控制回退几天；**这条绝不会返回 0** |
| `「X」还没有录入知识库` | `data/gaps.db` + 飞书 | 正常路径：补卡片。通知里的排行告诉你先补哪个 |
| `业务字典里没有「X」` | `knowledge/entities/` | 名称不在字典里。`sync_schema --entities` 重新同步，或核对拼写 |
| 有数没图 | 日志里的「图表生成失败」 | 设计如此：图是加分项，失败只记日志、照常给数 |
| 飞书里问了没反应 | `keyword=lark_bot_started` | 没装 `lark-oapi`（日志会写怎么装），或凭证 / 长连接订阅有问题。**只有 `lark_bot_disabled`** 说明双向问答是关着的，设 `QIULIWA_LARK_BOT_ENABLED=true` 再重启 |
| 通知收不到 | `src.notify.enabled()` | 两个通道至少配一个：`QIULIWA_LARK_WEBHOOK` 或 `QIULIWA_LARK_NOTIFY_TO` |
| 改了卡片没生效 | `keyword=kb_reloaded` | 现在按 mtime 热更新；没这行说明文件没变，或改坏了（日志会写"继续用上一版"） |

### 两个容易误判的"故障"

- **「近 7 天」查出来只有 6 天**：那是分区回退。末端分区还没产出时，区间从末端缩一天，
  并在回答里写明"统计区间已缩到 …"。宁可缩区间并告知，也不静默少算一天。
- **「昨天」的数是前天**：那是时区。`sitindw` 里只有投放表按北京时间切分区，其余是美东——
  上海早上问"昨天"，美东那边其实还是前一天。这是**卡片属性**，不是全局配置。

## 常用操作手册

| 想做什么 | 怎么做 | 要重启吗 |
|---|---|---|
| 加一个指标 | 在 `knowledge/metrics/sitin.md` 新开一节，先写「口径」和「参考 SQL」→ `python -m src.card_draft knowledge/metrics/sitin.md` 起草字段块 → 人工核对 → `pytest tests/test_kb_integrity.py` | 不用 |
| 改口径 | 直接改卡片的 yaml / 散文，下一次提问就生效 | 不用 |
| 加一张表 | `python -m src.sync_schema --source odps`（结构）+ `--ddl --etl`（建表语句 / 线上算法） | 不用 |
| 加多表指标 | 卡片写 `components` + `join`（不写 `source_table`），写法见 `docs/multi-table-cards.md` | 不用 |
| 换模型 | 改 `.env` 的 `MODEL_SQL` / `MODEL_PARSE` / `MODEL_INTERPRET` | **要** |
| 换数据源 | `QIULIWA_DATASOURCE=fixture` / `odps` | **要** |
| 启用飞书双向问答 | 装全依赖 `uv pip install -e .`（含 `lark-oapi`）→ `.env` 设 `QIULIWA_LARK_BOT_ENABLED=true` → 起服务 | **要** |
| 只跑飞书机器人（不启网页） | `python -m src.lark`（Ctrl+C 退出）。别和 `run.py` 同时起——两个长连接会让事件落到哪一边变得不确定。它不看 `QIULIWA_LARK_BOT_ENABLED`：显式启动就按要跑算 | — |
| 让飞书卡片能带图表图片 | `uv pip install playwright && playwright install chromium`（约 150MB 下载 / 700MB 落盘）。没装就只是卡片里没有图，不影响出数 | **要**（重启机器人） |
| 只留通知、关掉双向 | 双向问答默认就是关的（`QIULIWA_LARK_BOT_ENABLED=false`）；连应用凭证也想去掉就清空 `QIULIWA_LARK_APP_ID` / `_SECRET` | **要** |
| 清历史对话 | 删 `data/history.db`，或在网页左侧删单个会话 | 不用 |
| 清缺口台账 | 删 `data/gaps.db`（下次写入自动重建） | 不用 |
| 重新生成样例数据 | `python tests/fixtures/make_fixtures.py` | 不用 |
| 全套自检 | `ruff check src tests scripts run.py` → `pytest` →（改了前端或要发版时）起 fixture 服务跑 `python tests/web_smoke.py` →（要真模型时）`python tests/probe_retrieval.py`、`python tests/acceptance_sql.py` | — |
| 重建 venv | `uv venv --python 3.12 && uv pip install -e ".[dev]"` | **要** |

> **装依赖时的一个坑**（踩过）：`lark-oapi` 要求 `websockets<16`，而 `uvicorn[standard]`
> 装的是 17.x，所以安装过程要把 `websockets` **降级**——这要替换
> `websockets\speedups.cp312-win_amd64.pyd`。如果这时有服务在跑（uvicorn 已经加载了这个扩展），
> Windows 会拒绝写那个文件，报 `拒绝访问（os error 5）`，**包只装进去一半**。
> 处置：先停掉服务，再跑 `uv pip install -e .`。

## 上线前 checklist

从"能跑"到"给人用"，还差这些。前四条是必须的：

- [ ] **装全依赖**：`uv pip install -e ".[dev]"`（含 `lark-oapi`；出图另需 `playwright`）
- [ ] **AK 换成只读 RAM 子账号并轮换**，`.env` 不入库、不进截图
- [ ] **接鉴权**：现在谁能打开网页谁就能查全部数据（`auth-manager` + 按人/按业务线可见范围）
- [ ] **落查询审计**：谁、什么时候、查了什么 SQL、扫了多少（现在只有日志，没落库）
- [ ] 多实例部署前把"同会话并发"换成跨进程锁（`lock_for` 只在单进程内有效）
- [ ] 编排层保证 SIGTERM 后等待 ≥ `timeout_graceful_shutdown`（600 秒），否则在途 SSE 被硬掐
- [ ] 按机器能力调预算：`MAX_AGENT_SECONDS` / `MAX_DIALOGUE_TOKENS` / `MAX_TOOL_CALLS_PER_TOOL`
- [ ] 给 `output/` 加保留策略（现在不清理是有意为之）
- [ ] 15 张卡片的**口径由 owner 点头**（算法是从线上 ETL 抄的、数字在生产库跑通过，但业务确认没走完）
- [ ] 加成本护栏第二层：扫描量预估（`EXPLAIN` 或 MC 成本接口），现在只拦"没写分区字面量"

## 验收记录

真实跑出来的成绩单（**2026-09-27**，本机 Windows + DeepSeek + 生产库 `sitindw`）：

| 项 | 标准 | 实测 | 怎么跑的 |
|---|---|---|---|
| 单元测试 | 全绿 | **390 passed** | `pytest`（不依赖网络和 LLM） |
| 静态检查 | 无告警 | **干净** | `ruff check src tests scripts run.py` |
| 指标定位 | 口语问法落到正确的卡片 | **10/10，误路由 0** | `python tests/probe_retrieval.py`（真模型，10 次调用） |
| SQL 生成 | ≥ 8/10 | **10/10** | `python tests/acceptance_sql.py`（真模型 + fixture 执行） |
| 生产库端到端 | 无人工干预出数 | ✅ `pt='20260925'` 通话收入 **7,466.8 美元** | 真 odps 跑完整链路（该表共 595 个分区） |
| 分区存在性检查 | 未产出必须明确失败 | ✅ 真分区 True / 假分区 False | 同上 |
| 解读 | 不编造因果 | ✅ 单行数据时说"无法判断趋势" | 同上 |
| 元数据同步 | 结构 / ETL / 字典 | ✅ 21 表 583 字段；**49 个 ETL 节点 0 失败**，与仓库文件一致 | `sync_schema --source odps --etl` |
| 飞书通知（出） | 能收到卡片 | ✅ 真发成功（`via=app`） | 发了一张自检卡片 |
| 飞书双向（进） | 私聊发问到收到回复 | ✅ 长连接 `[Lark] connected to wss://…`；真发问题收到回复（口径 / 数据 / SQL 齐全） | `python -m src.lark` 常驻 + 飞书私聊实测 |
| 护栏 | 坏 SQL 全部拦截 | ✅ `t.*` / 逗号 join / 分区跑偏 / 口径漏写 / 隐私字段 | `tests/test_guard.py` |
| 多轮追问 | 改时间 / 换指标 / 加实体 | ✅ 真实库实测通过 | `tests/test_conversation.py` + 手工 |

两处**已知没验证**：`playwright` 出图（可选依赖，没装）、`lark-oapi` 的端到端（缺 SDK）。

## 知识库怎么长大

**该有哪些指标，是用户问出来的，不是坐在那儿猜的。**

每次有人问到没录入的指标，系统会推一条飞书卡片给维护者：

```
┌─ 取数：有指标没录入知识库 ─────────────┐
│ 用户问的指标：付费率                   │
│ 原始问题：昨天的付费率                  │
│ 时间：2026-09-26 23:02:32             │
│ 第 3 次被问到（首次 09-20，最近 09-26） │
├───────────────────────────────────────┤
│ 未录入指标排行（按被问次数）：          │
│ ▸ 1. 付费率 — 被问 3 次，首次 09-20    │
│   2. 留存率 — 被问 1 次                │
├───────────────────────────────────────┤
│ 要支持这个指标，在 knowledge/metrics/    │
│ sitin.md 里追加一节——先写「口径」和      │
│ 「参考 SQL」，再跑 card_draft 起草字段块 │
│ （加完不用重启）                       │
└───────────────────────────────────────┘
```

**排行是这张卡片真正的价值**：单看一条通知只知道"有人问了付费率"，
看到排行才知道先补哪个。补完卡片的名字（含别名）会自动从排行里消失。

### 飞书通道的两种方向，现在各是什么状态

容易混，而且混起来会白折腾半天：

| | 出（通知 / 回消息） | 进（在飞书里提问） |
|---|---|---|
| 代码 | `src/notify.py`，纯 urllib | `src/lark.py`，lark-oapi 长连接 |
| 现状 | **已验证**：真发过卡片（tenant_access_token → im/v1/messages） | **已验证端到端**：私聊发问 → 长连接收到 → 跑取数 → 回**交互卡片**。卡片是三段式的：先回一张「取数中」→ 过程实时刷新到同一张卡 → 最后换成结果卡（口径 / **原生表格** / **图表图片** / 折叠的 SQL），失败变红卡。卡片被拒时自动退回纯文本 |
| 要让它生效 | 配 `QIULIWA_LARK_NOTIFY_TO`（或 webhook），不用装任何东西 | `uv pip install -e .`（`lark-oapi`）+ `uv pip install playwright && playwright install chromium`（要图表图片才需要）。**网页服务要顺带拉起机器人，还得在 `.env` 里设 `QIULIWA_LARK_BOT_ENABLED=true`**（默认关，见上表）；`python -m src.lark` 单独跑机器人不看这个开关 |

双向机器人跟网页服务**同一个进程**：`client.start()` 是阻塞的长连接，跑在后台守护线程里。
起不来不影响 HTTP 服务——没凭证、没装 SDK、连不上，都只是飞书那条路不通。

**排障先看日志**：收到消息会打 `keyword=lark_message_received`（带 chat_id 和文本）。
如果发了消息但日志里没有这一行，说明事件根本没推过来——那是开放平台的事：
事件订阅里要有「接收消息 `im.message.receive_v1`」、权限要有 `im:message`，
改完还得**发布应用版本**才生效。

**同时只能有一个机器人在跑。** 两个长连接会让事件推给两边，于是旧进程用旧代码回一条、
新进程用新代码回一条——你看到的是旧格式，结论是"我改了怎么没用"。进程启动时会用一个
本机端口（18099）当单实例锁，第二个实例会明确报「已经有一个在跑了」。

### 两种推送方式，配一个就行

它们**不是一回事**，很容易混：

| | 自定义机器人 webhook | 机器人应用（App ID/Secret） |
|---|---|---|
| 能力 | 只出不进 | 双向（能收消息也能发） |
| 需要什么 | 群里加个自定义机器人，拿一个 URL | 开放平台建应用、开权限、发布 |
| 通知怎么发 | 直接 POST 卡片 | 换 tenant_access_token，再按收件人 ID 发 |
| 并发 | 每分钟有频率限制 | 更宽松 |

```bash
# 方式一：webhook（最省事，不需要 App 凭证）
QIULIWA_LARK_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/xxxxx

# 方式二：用机器人应用主动发（复用双向问答那套凭证）
QIULIWA_LARK_APP_ID=cli_xxxxx
QIULIWA_LARK_APP_SECRET=xxxxx
QIULIWA_LARK_NOTIFY_TO=ou_xxxxx        # 收件人
QIULIWA_LARK_NOTIFY_ID_TYPE=open_id    # open_id | user_id | email | chat_id
```

两个都配时优先走 webhook（少一次换 token 的往返）。

**收件人 ID 从哪儿来**：最稳的是 open_id（在开放平台或用 `im/v1/chats` 拿）；
用 `email` 则不需要通讯录权限，只要有发送消息的权限就能发。
应用**没有**通讯录权限时（qiuliwa 现在就是这样，查部门返回 403），
不能用"按姓名搜人"那种方式拿 ID，得手工填。

没配任何通道时只记账不推送，不影响用户拿到回答。
**同一指标一小时内只推一次，但每一次都会计数**——节流管的是别刷屏，计数管的是优先级。

## 还差什么

口径已经从「我推的」变成了「线上 ETL 证实的」——49 个 ETL 脚本在 `knowledge/tables/etl/`，
15 个指标的公式和坑都对着 ADS 脚本与 ETL 核过了（口径来源见 `knowledge/sitin_指标 wiki.md`）。
剩下的按优先级：

| 缺口 | 说明 |
|---|---|
| **卡片口径待 owner 确认** | 15 张卡片的算法是从线上 ETL 抄的、数字在生产库跑通过，但**业务口径本身要 owner 点头**才作数。这是唯一一条"功能都好了但流程没走完"的 |
| **抽成和预计到账做不了** | `fee_amount` = `sum(amount × rate)` 要按 channel 关联 `dim_trade_fee_rate_df` 取费率，**分量内部还要 join 一张维表**，而现在的分量只支持"一张表 + 一个聚合表达式"。要支持得给 `MetricComponent` 加 `joins` |
| **分区时区仍有一处没坐实** | 投放表的北京时间有硬证据（ETL 里有显式的 `Asia/Shanghai` 换算）；交易/社交表的美东是**推断**（依据是 AF 表和结算表的注释）。要坐实得看调度配置的 bizdate 偏移 |
| **没有用户维度和鉴权** | 现在谁能打开网页谁就能查全部数据。生产环境至少要接上 auth-manager，并按人/按业务线限制可见范围。（图表产物的文件名已经加了随机后缀，猜问题猜不到文件——但那只是遮掩，不是鉴权） |
| **没有查询审计** | 谁在什么时候查了什么，没落库。生产取数系统这条通常要求必备 |
| **成本护栏只有一层** | 现在只拦"没写分区字面量"。缺扫描量预估（`EXPLAIN` 或 MC 的成本接口），大查询拦不住 |
| **同一会话的并发没做跨进程协调** | 数据在 SQLite 里、单进程内按会话加了锁；多实例同时收到同一会话的两个请求时仍可能互相覆盖，要换 Redis 锁或做乐观并发 |
| **反馈闭环** | 用户说"数不对"只能靠人排查。缺一个"这条结论有问题"的按钮，把失败案例收集起来反哺知识库 |
| **图表产物不清理** | `output/` 下一次取数一个 HTML（文件名带随机后缀，防猜测），目前**没有**保留策略或定时清理。当前量级下是有意为之，攒多了再加 |
| **去重计数类的多表指标不能换时间粒度** | 退款率、净营收这类**求和类**多表指标现在支持按月/按季/按年（代码在关联结果外面再汇总一层，月度比率 = `sum(分子)/sum(分母)`，不是把每天的比率平均）。**去重计数类**（未来的角色 CTR：分子分母靠明细关联后 `count(distinct)`）不行——把每天的去重人数加总毫无意义，那种会明确说不支持 |
| **口径覆盖还薄** | 15 个指标，按需求频次扩到 20-30 个才算能用。**补哪些是算出来的**——`data/gaps.db` 里记着每个未录入指标被问了几次，飞书通知的排行就照它排的 |
| **归因报告里的数字不经过校验** | 归因**这一条路**是照思语的形态做的：查询结果交给模型，由它写报告（含数字）。这是明确选的，代价也是明确的——**模型转述的数字与查出来的数是否一致，代码不保证**（其余路径仍然是"数字由代码写、模型不复述"）。可对账的来源是：每张对照表里的两期原始值都在材料里，且页面上的「归因查询明细」能展开看到每次查询的 SQL |
| **归因不做时间维度的兜底** | 卡片没声明 `entity_columns`（多表卡片都是）就**不做归因**，如实说明并给趋势。想拆就得先给卡片加维度声明。不做"退回按天拆"：两期的"天"对不齐（本期 9/24 对对照期 8/24 没有可比性），多表卡片的"区间总计"又是个比率、不是一个能直接查出来的数 |

> **已经好了的**：飞书通知（出方向，真发过卡片）、多表指标、缺口台账、
> 卡片起草工具、参考 SQL 进 prompt。
>
> **飞书双向问答（进方向）**：接线（网页服务启动时拉长连接）、失败姿态、卡片渲染都做好了。
> 默认**关**着（理由见 `.env` 里的 `QIULIWA_LARK_BOT_ENABLED`）：要让网页服务顺带拉起它，
> 设 `QIULIWA_LARK_BOT_ENABLED=true`；也可以 `python -m src.lark` 单独跑，那条不看这个开关。

**那 5 个缺注释的字段**（3 个真实的 + 2 个 `pt` 分区字段）：`dwd_appsflyer_event_di.id`、`dwd_appsflyer_event_di.app_id`、`dim_ug_promotion_detail_df.promoted_app_id`。后两个尤其值得补——模型看到 `app_id` 会想当然地当普通 id 用，但它和 `promoted_app_id` 是不是同一个东西不问清楚就会关联错。
