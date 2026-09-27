# 边界声明

这里写「哪些问题必须拒答」。边界是给业务看的约定，不只是给模型看的提示词——
每条边界后面都对应一个代码或账号层的拦截，不靠模型自觉。

## 硬边界（代码层强制，绕过提示词也拦得住）

| 边界 | 拦在哪 |
|---|---|
| 只允许单条语句（防多语句注入） | `src/guard.py` 的分号检查 |
| 只允许 SELECT，禁止 DDL/DML | `src/guard.py` 的语句类型检查 |
| **禁止 ADS / AL 层取数**（只走 DWD / DWS） | `src/guard.py` 的表名前缀检查 |
| 必须有分区字面量过滤 | `src/guard.py`；MC 按扫描量计费，这条直接关系到钱 |
| 分区区间必须和代码算出来的一致 | `src/guard.py`——只查"有没有 8 位数字"挡不住 `pt >= '20200101'` |
| 表名必须在知识库白名单内 | `src/guard.py` 的表名比对 |
| 禁止 `SELECT *`（含 `t.*`、`distinct a.*`） | `src/guard.py` |
| **禁止查询手机号 / 邮箱** | `src/guard.py` 的敏感字段检查 |
| **卡片声明的口径过滤不能漏** | `src/guard.py`——`level = 'account'`、`status = 'PAID'` 漏了数字就不对 |
| **代码算好的时间粒度必须原样出现** | `src/guard.py`——模型自己换个写法（`date_format`）分出来的粒度就不对，而 SQL 照样跑得通 |
| **多表时每张表都要有自己的分区过滤** | `src/guard.py`——JOIN 的第二张表漏了就是全分区扫描 |
| **没被引用的 CTE 不算数** | `src/guard.py`——把分区条件和口径过滤写在用不到的 CTE 里骗不过检查 |
| **多表指标的关联规则不可改** | `src/multitable.py`——左右表顺序、关联键、聚合时机都由代码执行 |
| 权限只给 Select | RAM 子账号策略（账号层兜底） |

## 为什么只走 DWD / DWS

ADS 和 AL 是**报表的最终产物**：

- 口径为单张报表定制，可能含**看不见的过滤条件**——取它等于隐式继承一套你没参与定的口径
- 报表下线，表就跟着没了，依赖它的取数全断
- 各人取各的 ADS，同一个指标会出现 N 个版本

**「看 ETL」和「可以取」是两件事。** 线上脚本（`knowledge/tables/etl/`）要拿来看、
用来核对口径——写卡片时照着它抄算法。但**知识库里不能出现 ADS 表**，
否则等于把某张报表的口径偷偷继承进自助取数体系，用户拿到一个"看着正常、
含义却是别人为某张报表定的"数。

落表在 `sitindw` 里的 ADS 表（`ads_core_index_di` / `ads_commercialization_di` /
`ads_pwa_user_index_di`）因此只作为**口径参照**，不作为取数来源。

## 多表指标：关联规则不交给模型

跨表的指标（比率的分母在另一张表里，或分子分母来自同一张表的不同事件）走另一条路：
卡片声明「分量 + 关联规则」，`src/multitable.py` 拼 SQL，模型一次都不碰。

判据是**错误的可见性**：

| 错法 | 单表指标 | 多表指标 |
|---|---|---|
| 过滤条件写错 | 数字常常一眼就不对 | — |
| 关联键漏一个 | — | 一对多匹配，人数虚高几倍，看着正常 |
| 左右表顺序反了 | — | 未点击的用户被过滤掉，CTR 变 100%，看着正常 |
| 求和类用明细关联 | — | 金额按匹配行数放大，看着正常 |
| 一边分区没产出 | — | 比率是「今天的分子比昨天的分母」，或者静默变成 0 |

右边这一列全都**跑得通、有数、图画得出来**。所以拼装规则写死在代码里，
卡片写得对不对由 `tests/test_kb_integrity.py` 和取数前的校验一起兜住。
写法见 [`docs/multi-table-cards.md`](../../docs/multi-table-cards.md)。

**比率类的聚合不能用合计。** 这是多表指标顺带暴露出来的一个坑：
「近 7 天退款率」把 7 天的比率加起来得到 0.0212，是个没有任何含义的数——
比率要按分母加权，正确算法是 `sum(退款)/sum(支付)`。
`src/interpret.py` 认得出比率类指标，多行时给整体值而不是合计。

## 口径以 SQL 为准，不以注释为准

**这是踩过的坑。** DDL 上 `fee_amount` 的注释写的是「ios 按营收减退款的 30%，
android 按 28%」，看起来是个固定常量。实际 SQL 的逻辑完全不是这样：

```sql
-- ads_commercialization_di 的真实算法
cast(coalesce(t1.amount, 0) * coalesce(t2.rate, 0) as decimal(19,4)) as fee_amount
from sitindw.dwd_trade_payment_di t1
left join (
    select channel, rate from sitindw.dim_trade_fee_rate_df
    where pt = max_pt('sitindw.dim_trade_fee_rate_df')
) t2 on t1.channel = t2.channel
```

真实逻辑是：**逐笔 `amount × rate`，rate 按 channel 关联一张码表**
（`dim_trade_fee_rate_df`，上游是 PG 配置表 `minerva_fee_rate_config`）。
而且：

- 费率是**配置驱动**的，随时可能变，不是写死的常量
- 配置缺键时才回落代码默认常量（ios 0.30、android 0.28、waffo 0.13、onerway 0.08、payermax 0.06、clink 0.07）
- 费率可能是 **null（待定）** 或 **0（不抽成）**，不是永远有值
- 键名有映射：`ios → apple pay`、`android → google pay`、`payermax → payer_max`

**结论：写卡片时必须读 ETL 的 SQL，不能只看字段注释。** 注释是人写的、可能滞后或不准；
SQL 是跑的、就是口径本身。这条对每一张卡片都适用。

## 口径边界（写进 prompt，同时由护栏兜底）

- **不自行添加过滤条件。** WHERE 里只能出现指标卡片 `required_filters` 声明的字段；
  模型自作聪明加一个 `status = 1` 就会改变口径。
- **不猜产品名、不猜枚举值。** 实体解析查 `knowledge/entities/`，查不到就报错。
- **分区为空不报 0。** 必须明确说"数据未产出"。静默报 0 是本系统最危险的失败方式。
- **不用自己的知识回答数据问题。** 看着像要数据的问题（带时间词或指标词），
  第一轮**强制调用工具**——模型连跳过工具的机会都没有。
- **知识库里没有的指标如实说"没录入"**，并推飞书给维护者补充，绝不推测它的算法。
