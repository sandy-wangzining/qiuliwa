# 多表指标的卡片怎么写

单表指标声明一张来源表。网页通过已确认的查询参数编译 SQL，旧知识库入口继续使用模型生成 SQL。
多表指标声明**分量 + 关联规则**，两种网页查询模式都由 `src/multitable.py` 按声明拼 SQL。

将下面的 YAML 片段放进指标卡片的 `yaml` 代码块，口径和注意事项写在后面的 Markdown 正文。
完整骨架见
[`knowledge/metrics/_模板.md`](../knowledge/metrics/_模板.md)。

Ossie 模型使用 `QIULIWA` 扩展保存多表分量与关联规则。对外查询的分组和过滤仍受这些规则约束。
[Ossie 接入范围](ossie-integration.md)

这不是为了省事，是因为关联错误的表现形式太隐蔽：

| 错法 | 结果 |
|---|---|
| 关联键漏一个（如 `dt + agent_id + uid` 里漏了 `uid`） | 一对多匹配，人数虚高几倍 |
| 左右表顺序反了 | 未点击的用户被过滤掉，CTR 直接变 100% |
| 求和类用明细关联 | 一笔支付对上三笔退款，金额翻三倍 |
| 一边分区没产出 | 比率是「今天的分子比昨天的分母」，或者静默变成 0 |
| **某天只有一边有数据**（另一边当天没产出，或那天确实是零值） | 那天的度量掉进 NULL 分组：按天看是多一行怪数据，**按时段汇总时那一行直接消失**，比率静默算错 |

这几种都**跑得通、有数、图也画得出来**，界面上没有任何异常信号。所以拼装规则写死在代码里。

## 两种关联方式，先选对

关键问题是：**聚合发生在 JOIN 之前还是之后**。

**`pre_aggregate: true`（先各自聚合，再关联）——求和类走这条。**

```yaml
components:
  - {key: refund,  table: sitindw.dwd_trade_refund_di,  value: "sum(amount)"}
  - {key: payment, table: sitindw.dwd_trade_payment_di, value: "sum(amount)"}
join: {type: full, pre_aggregate: true, keys: [pt]}
compute: {expression: "refund / payment"}
```

拼出来：

```sql
SELECT coalesce(t1.pt, t2.pt) AS pt, t1.refund, t2.payment,
       t1.refund / t2.payment AS refund_rate
FROM (SELECT pt, sum(amount) AS refund  FROM ... WHERE pt = '20260925' GROUP BY pt) t1
FULL OUTER JOIN
     (SELECT pt, sum(amount) AS payment FROM ... WHERE pt = '20260925' GROUP BY pt) t2
ON t1.pt = t2.pt
```

**关联键为什么要 `coalesce`**：`full` 关联两边都可能缺——某天只有支付、没有退款时，`t2.pt` 是 NULL，而 `t1.pt` 在相反的情况下是 NULL。写死 `t1.pt` 会让缺的那一边整天掉进 NULL 分组，按时段汇总时**那一行直接消失**（实测：某天只有支付时，月度退款率从 0.033 变成 0.1，差 3 倍而界面看不出异常）。`left` / `inner` 不需要——左表恒定有值（左表是第一个分量）。

**`pre_aggregate: false`（明细关联后聚合）——去重计数类走这条。**

```yaml
components:
  - key: exposure
    table: sitindw.dwd_event_client_inc
    value: "count(distinct uid)"
    filters: ["bus = 'character'", "event_name = 'character_show'"]
  - key: chat_entry
    table: sitindw.dwd_event_client_inc
    value: "count(distinct uid)"
    filters: ["bus = 'chat'", "event_name = 'chat_page_show'"]
join: {type: left, pre_aggregate: false, keys: [pt, agent_id], extra_keys: [uid]}
compute: {expression: "chat_entry / exposure"}
```

拼出来：

```sql
SELECT t1.pt, t1.agent_id,
       count(distinct t1.uid) AS exposure,
       count(distinct t2.uid) AS chat_entry,
       (count(distinct t2.uid)) / (count(distinct t1.uid)) AS character_ctr
FROM (SELECT pt, agent_id, uid FROM ... WHERE pt = '...' AND bus = 'character'
      AND event_name = 'character_show') t1
LEFT JOIN
     (SELECT pt, agent_id, uid FROM ... WHERE pt = '...' AND bus = 'chat'
      AND event_name = 'chat_page_show') t2
ON t1.pt = t2.pt AND t1.agent_id = t2.agent_id AND t1.uid = t2.uid
GROUP BY t1.pt, t1.agent_id
```

**为什么去重计数不能先聚合**：`count(distinct uid)` 要在**用户级对齐之后**才算得对。
先把两边各自聚合，再按角色关联，得到的是「曝光用户数」和「进入页面用户数」两个独立计数，
它们的比不是 CTR——分母里那些没进入页面的用户已经在聚合时丢掉了。

**为什么不把 `uid` 放进 `keys`**：它是关联键，但按用户分组出来的结果没人要看，
那不是指标的口径。`extra_keys` 就是"参与对齐、不出现在结果里"的字段。

## 字段速查

| 字段 | 说明 |
|---|---|
| `components[].key` | 分量标识，snake_case。要出现在 `compute.expression` 里 |
| `components[].table` | 分量表，全限定名 |
| `components[].value` | 聚合表达式，如 `sum(amount)`、`count(distinct uid)` |
| `components[].filters` | 该分量的过滤条件。**同一张表出两个分量时必须写，否则两者算出同一个值，比值恒等于 1** |
| `components[].missing` | 该分量表缺分区时怎么处理：`fail`（默认，按数据未产出拒绝）或 `zero`（按 0 计）。`zero` 只用于「某天确实可能没有发生」的分量（如退款），且 `compute.expression` 里它的每次出现都要写成 `coalesce(分量, 0)`；至少要留一张 `fail` 的分量表判断数据是否已产出。缺分区可能真的是当天 0 笔，也可能是 ETL 没跑完；只有卡片口径能判断，回答必须注明按 0 计的日期 |
| `join.type` | `left` / `inner` / `full`。`full` 支持三个及以上分量，但必须 `pre_aggregate: true`；第 3 个及以后 JOIN 的 ON 用已对齐键的链式 coalesce（`coalesce(t1.pt, t2.pt) = t3.pt`），否则只在后两表出现的日期会被拆成两行 |
| `join.pre_aggregate` | 见上一节 |
| `join.keys` | 关联键。`pre_aggregate: true` 时它同时也是产出维度 |
| `join.extra_keys` | 只参与对齐、不产出的键（明细关联用） |
| `compute.expression` | 用分量 key 写的算式，如 `refund / payment`。除以 `nullif(x, 0)` 这类函数调用也可以 |

产出维度 = `join.keys` 去掉 `extra_keys`。**第一版不支持用户在提问时指定维度**——
关联必须按 keys 对齐，少一个维度就跟另一边对不上了。要换个粒度就换张卡片。

## 从指标 wiki 搬过来的对应关系

wiki 里通常写成表格 + SQL 参考模板，对应关系是：

| wiki 里 | 卡片里 |
|---|---|
| 「分子/分母分别怎么算」那张表 | `components` |
| 「计算方式 / 关联条件」那张表 | `join` |
| 「强制约束：不得改变左右表顺序」 | `join.type` + 分量顺序（左表恒为第一个分量） |
| 「SQL 参考模板」 | 不用抄，代码会拼 |

拿角色CTR 举例，wiki 写的是：

> **计算方式**：角色曝光UV 为左表，进入角色对话页面的用户数 为右表，使用 `LEFT JOIN` 关联
> **关联条件**：`dt`、`agent_id`、`uid` 三个字段相等
> ⚠️ 此为强制规则，优先级高于其他推导逻辑。

翻成卡片就是上面那段 YAML：左表 = 第一个分量（`exposure`），`type: left`，
`keys: [pt, agent_id]` + `extra_keys: [uid]`。

## 写完之后

```bash
python -m pytest tests/test_kb_integrity.py -q
```

这一组测试会检查每张多表卡片：分量引用是否自洽、关联键在不在表里、
同一张表相同过滤的两个分量、以及**拼出来的 SQL 能不能过护栏**。
线上也会在取数前再校验一次（`src/tools/query_metric.py`），
写错了会直接说"卡片哪里有问题"，而不是等 SQL 报一个看不懂的语法错。

## 验算

比率类指标第一次上线时，**拿分子分母单独查一遍再相除**，和卡片跑出来的对一下。
不是不信任拼装逻辑，是因为这类错误的形态就是「数字看着正常」——
0.0025 和 0.25% 在界面上长得一模一样，只有独立算一遍才能确认口径没搞错。
