# 知识库模式维护

本目录维护知识库模式的指标卡片、业务说明和表结构。业务字典位于共用的 `entities/`。
Ossie 和 MaxCompute 本地模式分别维护自己的模型。[Ossie 模型维护](../ossie/README.md) · [MaxCompute 本地接入](../docs/maxcompute-local.md)

| 目录 | 谁维护 | 怎么更新 |
|---|---|---|
| `metrics/` | 手工维护 | 知识库模式读取 Markdown + YAML。修改后运行 `python -m pytest tests/test_kb_integrity.py` |
| `sitin_指标 wiki.md` | ★ **你手工写** | 人读的口径文档，与 `metrics/` 保持一致 |
| `boundaries/` | ★ **你手工写** | 直接编辑 Markdown |
| [业务字典](../entities/README.md) | 脚本同步，三种模式共用 | `python -m src.sync_schema --source odps --entities` |
| `tables/` | 脚本同步 | `python -m src.sync_schema --source odps --ddl --etl` |

一句话：**口径和边界是你的事，表结构、ETL 和枚举值交给脚本。**

一次拉齐所有同步产物：

```bash
python -m src.sync_schema --source odps \
    --ddl --etl --entities \
    --markdown knowledge/tables/schema.md
```

## metrics/ —— 指标卡片（最值钱的一层）

全部指标在一个文件 `metrics/sitin.md` 里，按域分章节。
**加指标 = 在对应域下面追加一节**，不用新建文件、不用想文件名。照 `_模板.md` 改最快。

层级是 `## 域` → `### 指标` → `#### 散文`。域只影响阅读顺序，不进逻辑——
指标属于哪个域看它 yaml 里的 `domain` 字段，跨域指标不用硬挑一个。

```markdown
## 社交域

### call_revenue 通话收入

```yaml
metric: call_revenue                     # 英文标识，步骤[5]必须用这个名
aliases: [通话收入, 通话金额, 女方收入]     # ★ 别名越多，用户的口语说法越容易被认出来
domain: sitin
definition: 当日已接通并计费的通话中，女方获得的总收入   # ← 必须由口径 owner 确认
source_table: sitindw.dwd_social_call_di
layer: DWD                               # 只允许 DWD / DWS，护栏会校验
partition: {key: pt, format: yyyymmdd, timezone: America/New_York}
compute: {expression: "sum(amount) AS call_revenue"}
entity_columns:                          # "拆一下"的维度必须在表里真实存在
- {name: app_name, desc: 产品名称}
required_filters:                        # 口径要求的固定过滤，模型不得增删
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
```

**为什么分两段**：`yaml` 代码块里是**代码要读的**（别名匹配、护栏核对过滤条件、拼多表 SQL），
必须结构化；下面的 Markdown 是**给人读的**，引号括号随便用，没有转义问题。
散文小节标题认 `口径` / `参考 SQL` / `上游` / `坑` 这些关键字，认不出的内容会并进口径说明，不会丢。

**参考 SQL 用来核对口径，也用于旧知识库入口的 SQL 生成提示。** 分区用 `{partition}` 或 `{pt}` 占位。
网页结构化取数使用卡片的 `compute.expression`、`required_filters`、`partition` 和 `entity_columns` 编译 SQL，
修改参考 SQL 时也要核对对应声明。

**只写散文，让工具起草字段块：**

```bash
python -m src.card_draft knowledge/metrics/sitin.md --write
```

它从参考 SQL 里读表、表达式、过滤条件、分组维度（SQL 里本来就写明白了），
让模型补别名和维度说明，最后过一遍卡片校验。**口径对不对只有你知道**，
所以它只起草，落盘前自己核对。

几个必须记住的约定：

- **`aliases` 决定用户的口语说法能不能被认出来。** 实测：只给指标名，10 个口语问法命中 5 个；给出别名清单后命中 8 个。漏掉的「ROI」这种常见说法，补一个别名就解决了。
- **分区字段是 `pt`，不是 `dt`**。格式 `yyyyMMdd`。
- **时区默认美东**（`America/New_York`），只有投放域的卡片显式写 `Asia/Shanghai`。写错会在日期边界上整体偏一天，查出来的数看着完全正常。
- **`required_filters` 是防模型自作聪明的**。它看到 SQL 常会主动补一个 `status = 1`，而它不知道那会改变口径。
- **`caveats` 用来展示口径注意事项**，也用于旧入口的 SQL 生成提示。需要在查询中强制生效的条件应写入 `required_filters`。

新建卡片的流程：先在 `tables/schema.md` 里找到目标表和字段（确认字段名和注释），手算一条 SQL 跟口径 owner 核对数字，对得上再写卡片。

## boundaries/ —— 边界声明

哪些问题必须拒答。每条边界后面都对应一个代码或账号层的拦截，不靠模型自觉。

## tables/ —— 表结构与 ETL

- `ddl/*.sql` —— 每张表一个文件，真实的建表语句（`SHOW CREATE TABLE` 拉取后拆行便于阅读），含 `STORED AS ORC`、`TBLPROPERTIES`、`LIFECYCLE`。排查问题时看这个。
- `etl/*.sql` —— **从 DataWorks 拉的线上 ETL 脚本**（102 个节点）。这是口径的权威来源：表结构说字段怎么存，ETL 说字段怎么算出来的。很多节点的头部注释就写着口径和坑。
- `ddl_comments_pending.sql` —— 补齐 5 个缺失字段注释的 DDL，**待人工审查后执行**。
- `schema.md` —— 按层分组的人可读表结构文档，字段带中文注释。**找字段名看这个更快。**
- `schema_cache.json` —— 机器读的元数据，agent 生成 SQL 时的字段清单来源。不要手工改。

**ETL 脚本是写卡片时最该看的东西——而且要以 SQL 为准，不能只看字段注释。**

注释是人写的、可能滞后或不准。踩过的坑：`fee_amount` 的 DDL 注释写「ios 按营收减退款的 30%」，
看着像固定常量；实际 SQL 是逐笔 `amount × rate`，rate 按 channel 关联一张配置驱动的码表，
而且费率可能是 null（待定）或 0（不抽成）。**SQL 就是口径本身。**

另外注意：**看 ETL 是为了核对口径，不是把它的表加进知识库**。
ADS / AL 层仍然只走 DWD / DWS（见 `boundaries/README.md`）。

几个它救过场的例子： 举几个它救过场的例子：

- `dwd_social_call_di` 头部写着「amount = 0 的免费通话仍保留，收入口径由下游按 order_type/status/amount 筛选」——**底表不筛选，过滤条件必须取数侧自己加**
- `dws_ug_level_stat_di` 里四个层级是四次 `union all` 各聚合一份，`where nvl(spend,0) > 0` 意味着没花费的渠道**没有行**而不是 spend=0
- `dws_user_ug_profile_df` 的 `pt` 是产出批次日期，不是事件日期——实测 pt=20260925 的行里 `attr_time` 有 2026-07-08 的旧值

**字段注释是取数 agent 的能力上限。** 建表时把 `COMMENT` 写全的成本接近零，事后补要重新梳理全表：

```
os  string  -- 操作系统                          ← 模型得猜枚举值
os  string  -- 操作系统：1=iOS, 2=Android        ← 模型知道要过滤 os='2'
is_recharge int -- 是否充值                       ← 模棱两可
is_recharge int -- 是否充值：1=充值成功, 0=未充值  ← 精确
```

同步脚本会在有字段缺注释时告警，把缺的列出来。目前 1193 个字段里有 19 个缺。

## 更新之后

修改 `metrics/` 或同步表结构后，刷新网页目录即可加载新版本。首轮加载失败时只影响知识库模式。
运行中如果卡片写到一半、表缓存缺失或指标引用了未同步的表，服务保留上一份已验证版本并记录告警。
进行中的查询继续使用开始时的同一份指标与表结构。
验证旧知识库入口的 SQL 可使用 CLI 的 `--dry-run`。

```bash
python -m src.cli "你的问题" --dry-run   # 只看生成的 SQL，不执行
```

若同一指标也在其他模式启用，请核对各模式的定义，再用参考 SQL 逐一对账。[问题回放](../docs/query-conditions.md#问题回放)
