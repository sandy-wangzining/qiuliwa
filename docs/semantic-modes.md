# 四种查询模式：怎么让 Cube / dbt 真正跑起来

页面上的四个模式，数据来源分两类：

| 模式 | 谁算这个数 | 需要什么 |
|---|---|---|
| 知识库 | 本机编译 SQL，发到 MaxCompute | 已就绪 |
| Ossie | 本机编译 SQL，发到 MaxCompute | 已就绪 |
| Cube | **Cube 服务** | 一个可访问的 Cube + API token + 把模型部署进去 |
| dbt | **dbt Semantic Layer** | dbt Cloud 账号（SL 需 Team/Enterprise）+ service token + environmentId |

后两个模式**不在本地拼 SQL**：本机只负责把问题翻译成对方的语义查询（Cube 的
`measures/dimensions/timeDimensions/filters`，dbt 的 `createQuery`），数字由对方的
执行引擎出。没配置时发问会明确回"未配置"，不会退回本地编译。

## 一、先做连通性自检

拿到地址和令牌后，第一件事跑这个（不需要起服务）：

```bash
cd E:\presence\git\github\sandy-wangzining\qiuliwa
.venv\Scripts\python.exe -m src.remote --check
```

它会告诉你：两边是否连得上、Cube 上有多少 cube、**我们模型里的 cube 名在对方是否都存在**、
dbt 的 dialect 是什么。名字对不上时会直接列出缺哪些——否则查询只会回 `member not found`，
看不出是模型没部署。

## 二、Cube 侧

1. Cube 需要一个能访问的项目：Cube Cloud，或者自建 `cubejs-backend`（Docker 一条命令）。
2. 把 `knowledge/cube/cubes.yml` 放进 Cube 项目的 `model/cubes/` 下（Cube 认多文档 YAML，
   一个文件里 `cubes:` 数组是合法的）。
3. 部署后确认成员名：cube 名 = 表名，measure 名 = 指标名，例如
   `dwd_trade_payment_di.payment_amount`。`/cubejs-api/v1/meta` 返回的名字要和我们对上。
4. 令牌：Cube 的 `Authorization` 头要的是 **JWT**（用项目的 `CUBEJS_API_SECRET` 按 HS256
   签发），不是随便一个字符串。自建时常用：
   ```bash
   # 伪代码：payload 里带 {"iat":..., "exp":...}
   jwt.encode({"iat": now, "exp": now + 3600}, CUBEJS_API_SECRET, algorithm="HS256")
   ```
5. 写进 `.env`：
   ```
   QIULIWA_CUBE_API_URL=https://你的-cube-域名
   QIULIWA_CUBE_API_TOKEN=<JWT>
   ```

## 三、dbt 侧

1. dbt Semantic Layer 需要 **dbt Cloud**（Team 及以上）；本地 `dbt-core` 没有 SL 服务。
2. 把 `knowledge/dbt/semantic_models.yml` 拆到你的 dbt 项目的 `models/semantic_models/` 下
   （一个文件包含 `semantic_models:` 和 `metrics:` 两个列表是合法的），然后 `dbt parse`
   确认没有解析错误。
3. **确认时间维度**：我们的模型把 `pt`（`yyyyMMdd` 字符串）声明成 `time` 维度并作为
   `agg_time_dimension`。如果你们仓库要求 time 维度必须是 timestamp/date，把 `pt` 的
   `expr` 改成对应写法（例如 `to_date(pt, 'yyyymmdd')`）。查询里的分区过滤用的是
   `Dimension('pt')` 的字符串区间，所以不改也能过滤，只是按时间粒度分组时才需要真日期类型。
4. 令牌：dbt Cloud 的 service token（权限含 "Semantic Layer Only" + "Metadata Only"），
   走 `Authorization: Bearer <token>`；`environmentId` 是 dbt Cloud 里的环境 ID。
5. 写进 `.env`：
   ```
   QIULIWA_DBT_SL_URL=https://semantic-layer.cloud.getdbt.com/api/graphql   # 区域不同换域名
   QIULIWA_DBT_SL_TOKEN=<service token>
   QIULIWA_DBT_ENVIRONMENT_ID=12345
   ```

## 四、跑通的标准

```bash
curl -s "http://127.0.0.1:18050/api/catalog?query_mode=cube" | ...   # remote_ready 应该是 true
```

然后在页面上切到 Cube（或 dbt），问一句「昨天按app分查看营收」：

- 前端会在查询按钮那一行提示「当前模式还没配置…」——`remote_ready=false` 时就是这个原因；
- 真跑通时，结果里的 SQL 栏显示的是**发出去的语义查询 JSON**（那是这两个模式的"SQL"）。

## 五、当前限制

- 两个模式只覆盖**单表指标**（各 52 个）。多表指标（净营收、退款率、退款用户率）需要
  Cube 侧建 join、dbt 侧建派生度量，这三个仍走知识库 / Ossie。
- 本仓库生成的两个模型文件是**导出产物**，改了卡片要重跑 `python -m src.cube` /
  `python -m src.dbt`，否则测试会红（`tests/test_cube_dbt.py` 钉住了这一点）。
