-- dws_sitin_message_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--********************************************************************--
-- dws_sitin_message_di 每日 ETL（多气泡合并 + 关联 checker 判灯 raw / level / real_light）
--
-- 上游：sitindw.dwd_sitin_message_hi（美东小时分区，pt = 10 位 yyyyMMddHH）
--       sitindw.dwd_llm_raw_hi（LLM 原文；美东小时分区，pt = call_ts 的美东小时）
--       sitindw.dwd_llm_calls_hi（LLM 阶段标签；同 940 个美东小时分区，phase 只在这里）
--       sitindw.ods_prod_pg_aichat_checker_checker_risk_eval_rt（判灯；非分区事务表，实时同步）
-- 目标：sitindw.dws_sitin_message_di（美东业务日分区，pt = 8 位 yyyyMMdd）
-- 建表：dw_work/dws_sitin_message_di_ddl.sql（非分区列 66 列，顺序必须与本文件 SELECT 一致）
--
-- 🗂 **2026-10-26 合并**：小时分区版 `dws_sitin_message_hi` 已废弃、并入本表
--    （两张表同一粒度——一行 = 一个消息单元，只是分区粒度不同（小时 / 业务日），
--      同时维护必然漂）；已移除 `dws_sitin_message_hi` 的 DDL/ETL（本目录不再有
--      `dws_sitin_message_hi_*.sql`）。本文件的「判灯」段与 b 层的 biz_ext 派生
--      就是原 `_hi` 的那一套，唯一区别：
--        ① 关联键用本表列名 `message_id`（原 `_hi` 叫 `message_id_first`，同一列）；
--        ② 分区与 `<RISK_TS_MIN>` 全按**业务日**算（见下文「分区与时间下界」），不再用 10 位小时字面量。
--    ⚠️ 刻意**没有**搬过来的重复列（不是漏了，共 6 个）：
--      · `send_source`：与 `biz_source` 同取 `GET_JSON_OBJECT(biz_ext, '$.source')`、逐行等值
--        （2026-10-26 实测），用户决定只保留 `biz_source` ⇒ 本文件**不产出** send_source
--        （它原本注释里那组取值占比已移到 DDL 的 `biz_source` 列注释）。
--      · `biz_ext_first` / `message_id_first` / `out_idem_key_first` / `sent_at_first` /
--        `created_at_first` 在本表分别叫 `biz_ext` / `message_id` / `out_idem_key` /
--        `sent_at` / `created_at`，**保留本表列名不动**（改名会破下游），语义完全相同。
--
-- 口径（2026-10-23 实测确认，窗口 pt 2026101600~2026102223）：
--   ① 归组：out_idem_key 形如 <前缀>:<组id>[:<气泡序号>]，
--      前缀 ∈ {task-reply, auto-send, male-dh-reply} → 同一组；
--      manual-reply:{id}:{uuid} 的末段是 uuid 不是序号，**不归组**（1:1 透传）；
--      入站消息（out_idem_key 为 NULL）→ 1:1 透传，组键 = msg:{message_id}
--   ② content / transcript：组内按 (气泡序号, sent_at, message_id) 排序后用**单个空格**连接；
--      组内全为空 → 保持 NULL（不产出空串）
--   ③ 其余字段：取**首条气泡**。实测组内 chat_id / 收发方 / dh / sender_role / gender /
--      source_app / content_type / msg_type / sub_type / source_tag / source_platform /
--      channel / biz_ext.fromMessageId / strategy **0 组不一致**，所以取首条不会丢信息
--      ⚠️ 「取首条」≠「只有首条有值」：组内每一行这些字段都有值且完全相同。
--      🔴 **例外：`dedup_key` 是组内每条都不同的值**（近 7 天 228,190/228,190 组全不同，
--      且每条都有值），性质同 message_id / out_idem_key ⇒ 除首条值外另出 `dedup_key_list`，
--      否则用 msgkey 反查 :1/:2 气泡会查不到。同理已有 message_id_list / out_idem_key_list。
--      🔴 **第二个例外：`is_last_seg`** 不取首条，见 b 层注释（取组内最后一条气泡）。
--   ③' **刻意不收录的 5 个源列**（源表 0 信息量，合并与否都一样）：
--      A. 100% 为 NULL（4 列）：reason_type / recalled_at / delivery_status / delivered_at
--         —— 实测（2026-10-23，pt 2026101600~2026102223，6,796,202 行）非空数全 0。
--      B. 有值但恒定（1 列）：`recalled` —— ODS 贴源**全历史 221,415,341 行 recalled=TRUE 为 0**
--         （2026-10-23 实测）。🔴 根因是**后端从未回写撤回状态**（预留字段），不是「没人撤回」。
--         原来这里的 `MAX(CASE WHEN b.recalled ...)` 恒等于 FALSE，留着会让人误以为
--         「撤回已经处理过」，故连同列一起删除。
--      🔴 将来要收回来，先在源表跑 COUNT(该列) > 0（recalled 用 SUM(IF(recalled,1,0)) > 0）
--         证明真的有值，别只因「源表有这个字段」就加。
--      ⚠️ **例外中的例外**：`reply_to_message_id` 原本也按「100% NULL」删过，
--         2026-10-26 合并时按列清单加回来了 —— 但实测仍 0 行非空，是**纯占位列**
--         （DDL 的 COMMENT 已直写「纯占位列」）。加回≠有值，别拿它做过滤/关联。
--   ④ 目标 pt = 首条气泡 created_at 的**美东业务日**
--   ⑤ earned_cents 只取首条气泡的值（源表口径：收益只记在 :0），🔴 不要按气泡数乘
--   ⑥ content_type_set = 组内 content_type 去重升序：`NULLIF(CONCAT_WS(',', SORT_ARRAY(
--      COLLECT_SET(CAST(content_type AS STRING)))), '')`。
--      ⚠️ 不能用 `WM_CONCAT(',', CAST(content_type AS STRING))`：组内有重复值会产出 '1,1,1'，
--      且行序不定。排序/去重只能靠 COLLECT_SET + SORT_ARRAY。
--
-- 跨日：多气泡首末间隔实测 ≤30 秒，但仍有 37/228,190 组跨美东日 ⇒ 读源**两端各留 1 天余量**
--       （下界 = 最老目标日 − 1 天、上界 = 最新目标日 + 1 天），写完再按 tgt_pt 过滤，
--       保证跨日组只落在「首条气泡那一天」这一个分区里（不重复写）
--
-- 调度：每日，建议在源侧「次日凌晨小时分区」产出之后再跑（美西 04:00 之后，
--       见 knowledge/dataworks/nodes/dwd_sitin_message_hi.md 的 cron `00 01 00-23/1 * * ?`）。
--       ${bizdate} = **本批的「最新目标日」** yyyyMMdd（DataWorks 调度参数，默认昨天）。
--
-- 🔴 每次要重算**最近 4 天** ⇒ 本文件**单段一次算完**（TGT_LO=-3 / TGT_HI=0 ⇒ 目标 D−3、D−2、D−1、D，
--    一个 INSERT OVERWRITE 写 4 个动态分区，4 ≪ 512 单进程硬限，**不触碰 §5.1 分段闸门**）。
--    单段 4 天**实测** ≈ **14.06 GB = 30 GB 单 SQL 成本上限的 46.9%**（余量 15.94 GB）。
--    数据来源：2026-10-26 21:46 的作业 `20261027044624528g8tvqcx1i9f` 的 inputs 段
--    （抄的是**原始 bytes**，不是估算；明细见【滚动窗口与唯一参数区】）。
--    ⚠️ 备用方案「两段各 2 天」（段 B = D−1/D、段 A = D−3/D−2）**只在**下列任一成立时才启用：
--       ① 单段实测 Input > **24 GB**（30 GB 的 80%，留 20% 余量 —— 老锚点曾经高估 1.79 倍，
--          不敢再贴近硬限）；
--       ② `dwd_llm_raw_hi` 单小时分区从 **0.10932 GB** 涨到 **> 0.1896 GB**（+73%，与 ① 等价）；
--       ③ 增长到实测基线 **14.06 GB 的 2 倍（28.1 GB）**：说明数据量翻倍、锚点已腐烂，
--          锚点与窗口策略都要重估（③ 会与 ① 同时报出，不会单独触发）。
--       退回改法见【B】段 —— **不要提前拆**：拆了每天要多扫 2.90 GB（+20.7%），见
--       dw_work/dws_di_rolling4_analysis.md 的扫描量对比。
--
-- 🔴 本文件只含 DML 文本。agent 不执行；由有权限的人在 Data Studio / ODPS 执行。
--********************************************************************--

--********************************************************************--
-- 【判灯】关联 risk_eval —— 每条都是实测判据，不要「优化」
--
--   1) 关联键：代表行 `g.message_id` LEFT JOIN CAST(r.message_id AS BIGINT)
--      · risk_eval.message_id 是 STRING（只有 17/18 位、100% 纯数字、无 NULL），
--        dwd.message_id 是 BIGINT ⇒ 必须一侧 CAST（转 risk 侧，当前零风险）
--      · **不用** message_id_list + FIND_IN_SET：气泡组命中判分实测为 0 ⇒ 收益 0（判据是 C5）
--      · **不用**时间窗（abs(ts - created_at) < 60s）：判分侧 message_id 命中率 99.999%，
--        没有缺口要补；时间窗只会引入误配
--   2) model 侧严格「1 消息 1 行」⇒ 过滤后**直接 join**，
--      🔴 禁止 ROW_NUMBER() OVER (PARTITION BY message_id ORDER BY ts DESC)：
--      实测有回退的消息（6,272 条）**最后一行恒为 human_rollback**（raw=NULL、level='G'），
--      取最新会把黄/红判分静默洗成 NULL —— 不报错、只能靠人发现。
--   3) human_rollback 先 GROUP BY message_id 压成 1 行（COUNT(*) / MAX(ts)）再 left join，
--      否则 join 会放大（全表 +6,309 行 / 0.175%）。
--   4) **必须 MAPJOIN(e, rb)**：risk_eval 是非分区表（约 360 万行 / 450 MB），单段一次算 4 天
--      ⇒ **一个作业只全表 shuffle 一次**；退回两段方案时会变成两次（见【B】段）。
--   5) mapjoin 侧加 ts 下界把 map 表压小；**正确性由 C6 兜底**，不靠推理。
--      🔴 下界 = **最老目标日 − 4 天**（单段 4 天 = D−7，见【滚动窗口与唯一参数区】）：
--      每个业务日分区只在**当天**被算一次 ⇒ 判分 / 人工回退的迟到窗口按「天」算，留窄了会静默丢判分
--      （「事后才发生的回退」改不了，要靠重跑该日，见本节第 6 条）。
--      ⚠️ 窗口一扩**必须跟着最老目标日一起往左扩**：只算 1 天时 −4 就够，算 4 天时
--      最老那天（D−3）的迟到窗口同样是 −4 ⇒ 下界要落到 D−7，否则老分区的 raw/level 变 NULL。
--   6) ⚠️ 人工回退是**事后**事件：某个业务日分区跑完之后才发生的回退，本表不会自动更新
--      （rollback_cnt / last_rollback_ts 会停在旧值）。要最新回退信息就**重跑该业务日分区**
--      （INSERT OVERWRITE + 动态分区，只覆盖这一天，安全）。这是口径限制，不是 bug。
--
--   命中事实（2026-10-26 实测，窗口 pt 2026101800~2026102423，7 天）：
--     · 判分 **100% 落在入站男方真人消息**（out_idem_key IS NULL 且 sender_role = 'real_male'）
--     · 气泡组 920,964 行命中 **0**；664,556 个气泡组里 sender_role = real_male **恒为 0**
--       （female_host + dh），组内混角色 / 混会话 / bubble_seq > 1 命中也都是 0
--     ⇒ 「代表行 message_id 够用」是**实测结论、不是结构保证**（一旦 checker 把判分范围扩到
--       出站 / 代聊消息，只留代表行就会**静默丢判分**）⇒ 每次改归并逻辑后必须跑 C5，C5 = 0 才许继续。
--     ⚠️ 气泡行的 is_judged 恒 FALSE、raw/level 恒 NULL，是**源上就没有判分**，不是本表丢了。
--********************************************************************--

--********************************************************************--
-- 【滚动窗口与唯一参数区】（2026-10-27：单日 → 单段一次重算 4 个目标分区 = 最近 4 天）
--
-- 🔴 本文件**没有**自定义变量：ODPS SQL 没有调度期标量变量（`SET` 只管会话 flag）。
--    所以「窗口」全部由「目标日区间」的两个偏移量派生 ⇒ **改窗口只改下面这两个数**，
--    绝不要手改正文里的 DATEADD（改了 TGT_LO 却漏改 risk 下界 = 静默漏判分）。
--
--   ┌ 参数 ────────────────┬ 当前值（默认：单段 4 天）┬ 代码里的锚点
--   │ TGT_LO 目标下界偏移    │ -3                       │ `WHERE g.tgt_pt >=`
--   │ TGT_HI 目标上界偏移    │  0                       │ `AND g.tgt_pt <=`
--   └──────────────────────┴──────────────────────────┴────────────────────
--
--   派生式（改 TGT_LO / TGT_HI 后下面 5 组派生必须同步：消息源 2 处 + risk 2 处 + LLM 4 处 = 8 处代码；
--   第 21 条按**锚点文本**逐个反推核对，不看行号）：
--
--   ┌ 位置 ────────────────┬ 派生式 ─────────────┬ 当前值 ┬ 代码锚点（不写行号，防漂）
--   │ 目标 pt 下界           │ TGT_LO              │ -3     │ WHERE g.tgt_pt >=
--   │ 目标 pt 上界           │ TGT_HI              │  0     │ AND g.tgt_pt <=
--   │ 消息源 pt 下界         │ TGT_LO - 1 拼 '00'  │ -4     │ WHERE m.pt >=（消息 CTE）
--   │ 消息源 pt 上界         │ TGT_HI + 1 拼 '23'  │ +1     │ AND m.pt <=
--   │ <RISK_TS_MIN>          │ TGT_LO - 4          │ -7     │ AND ts >=（model / rollback 两处同值）
--   │ LLM 源 pt 下界         │ TGT_LO - 1 拼 '00'  │ -4     │ WHERE pt >= / WHERE r.pt >=
--   │ LLM 源 pt 上界         │ TGT_HI    拼 '23'   │  0     │ AND pt <= / AND r.pt <=
--   └──────────────────────┴─────────────────────┴────────┴────────────────────────────
--
--   · **为什么单段能一次写 4 天**：LLM 窗口必须覆盖「每个目标日」，一个目标日要
--     [目标日−1, 目标日] 共 2 天；4 天一段 ⇒ 5 天 = **120 个 `dwd_llm_raw_hi` 小时分区**。
--     🔴 **唯一权威值 = 2026-10-26 21:46 作业 `20261027044624528g8tvqcx1i9f` 的 inputs 段**
--     （bizdate = 20261025，正好就是这个 5 天 / 144 分区窗口；抄原始 bytes，不是估算）：
--       llm_raw_hi       120 分区 10,366,978 行  13,118,288,848 B = 13.118 GB（单分区 0.10932）
--       llm_calls_hi     120 分区 10,366,978 行     412,666,713 B =  0.413 GB（单分区 0.00344）
--       sitin_message_hi 144 分区  6,852,526 行     500,423,623 B =  0.500 GB（单分区 0.00348）
--       risk_eval_rt      非分区      490,560 行      31,342,607 B =  0.031 GB
--       ⇒ **合计 14,062,721,791 B = 14.06 GB = 30 GB 上限的 46.9%**。
--     ⚠️ 这个数**只在一个业务日（20261025）上验证过**，表在长 ⇒ 必须定期重测（analysis §5）。
--     逐档算账（含单段 vs 两段的每日总扫描）见 dw_work/dws_di_rolling4_analysis.md。
--   · 🔴 **目标日一旦超出 LLM 窗口就必然擦数据**：那些分区 join 不上 ⇒ llm_* 写成 NULL，
--     而 INSERT OVERWRITE 会把**原来正确的值一起覆盖掉** —— 不报错，只能靠 C8/C11 发现。
--     所以「一次算几天」与「LLM 窗口几天」是同一个数，5 组派生必须一起改。
--   · 一次写 4 个目标分区，远低于单进程 512 / 单作业 60,000 的硬限 ⇒ **不拆段**。
--     🔴 拆段在这里本身是错的（AGENTS §5.1）：`tgt_pt` 不是源 `pt` 的纯函数（一个组可跨日），
--     任何段边界都可能落在某个目标分区中间，第二段会把该分区覆盖成残片（且不报错）。
--   · `<RISK_TS_MIN>` 跟**最老目标日**走（−4 天）：单段 4 天 ⇒ D−7。
--     risk_eval 是非分区表（逻辑全表 ≈450 MB，但**单次 Input 实测只有 31.3 MB** —— 列存只读
--     用到的列、且带 ts 过滤），放宽下界**不增加扫描量**，只多命中约 25k 行/天
--     进 MAPJOIN（4 天→7 天 ≈ +75k 行 ≈ +9 MB）。
--   · 跨日组：`tgt_pt` = 组内第 1 条气泡 `created_at` 的美东日期 ⇒ 源窗口两端各留 1 天余量。
--     例（目标含 D−3）：某组首条气泡 `D−3 00:05`、末条 `D−3 23:58` ⇒ tgt_pt = D−3，
--     源窗口 `[D−4 00, D+1 23]` 完整覆盖（首条 > 下界、末条 < 上界）⇒ **只写 D−3 一个分区**；
--     即便末条跨到 `D−2 23:59` 也仍被覆盖，且仍只写 D−3（不会在两个分区各出现一次）。
--     ⚠️ 消息源上界 `TGT_HI + 1` 这 1 天余量**不许砍**（别因为「窗口已经变大」就省掉）：
--     砍成 `TGT_HI` 会让「首条在 23:5x、末条在次日 00:0x」的组少一段气泡，
--     bubble_cnt / content / 三个 *_list 全部静默偏小（自检变异 40 专门钉这条）。
--********************************************************************--

-- =====================================================================
-- 【A】例行：重算最近 4 个美东业务日 [TGT_LO, TGT_HI]（一次写 4 个动态分区；少写一行就是半截作业）
-- =====================================================================
INSERT OVERWRITE TABLE dws_sitin_message_di PARTITION (pt)
SELECT /*+ MAPJOIN(e,rb) */
  g.reply_group_id
  ,g.bubble_cnt
  ,g.bubble_cnt >= 2 AS is_multi_bubble
  ,g.task_id

  ,g.message_id
  ,g.message_id_list
  ,g.out_idem_key
  ,g.out_idem_key_list

  ,g.chat_id
  ,g.channel
  ,g.dedup_key
  ,g.dedup_key_list
  ,g.from_user_id
  ,g.to_user_id
  ,g.dh_user_id
  ,g.sender_role
  ,g.gender
  ,g.source_app

  ,g.content_type
  ,g.content_type_set
  ,g.msg_type
  ,g.sub_type
  ,g.content
  ,g.transcript
  ,g.transcript_status

  ,g.source_tag
  ,g.reply_kind
  ,g.reply_mode
  ,g.biz_source
  ,g.strategy
  ,g.biz_ext
  ,g.earned_cents
  ,g.from_message_id
  ,g.reply_to_message_id               -- 源列直取；实测 7 天 100% NULL ⇒ 纯占位列
  ,g.trace_id
  ,g.is_ai_reply
  ,g.msg_from                          -- biz_ext.from；实测是英文枚举，不是中文类
  ,g.is_last_seg                       -- 🔴 唯一「不取代表行」的列，取组内最后一条气泡，见 b 层注释

  ,g.client_ip
  ,g.source_platform

  ,g.sent_at
  ,g.sent_at_last
  ,g.created_at

  -- ── 判灯 11 列（顺序必须与 DDL 一致）──
  -- 命中 model 行才算「进过判分」；未命中 ≠ 判绿。
  -- 写 CASE 而不是 `e.mid IS NOT NULL AS ...`：后者在本仓没有已跑通的先例，
  -- 而 SELECT 列表里紧跟 `IS NOT NULL` 的布尔表达式解析优先级各方言不同 —— 不值得为省 5 个词冒解析风险
  ,CASE WHEN e.mid IS NOT NULL THEN TRUE ELSE FALSE END AS is_judged
  ,e.eval_id
  ,e.raw                               -- 本次判分结果（模型原始判分）

  -- ── real_light：决策表折算出的三色灯（≠ raw，不一致是预期行为，别当错误去修）──
  -- 🔴 分支顺序 = 优先级，自上而下首个命中生效，**不是加权打分**。
  -- 🔴 `WHEN e.dd` 必须排在所有阈值之前，且**不许先过滤双分**：
  --    dd = 直接质疑硬规则短路标记，这类行的 exposure_score / awareness_score **恒为 NULL**
  --    （2026-10-26 实测，窗口 pt 2026101800~2026102423：model 命中 175,479 行，
  --      dd=TRUE 154 行、双分 100% NULL；dd=FALSE 且双分全 NULL 另有 5,781 行）。
  --    老节点 dwd_message_enriched_di 在 evals CTE 里先要求「双分 IS NOT NULL」，
  --    于是 dd 行全被挡掉、`WHEN dd THEN 'R'` 永不命中（该节点注释记 3,869 条 dd=true 双分全 NULL），
  --    最该亮红的场景落成「未判」。本表**不预先过滤双分**，先判 dd —— 这是相对老节点的实质修复。
  --    ⚠️ 不预过滤不会让非 dd 行误判：阈值分支遇到 NULL 比较即为 UNKNOWN（不命中），
  --       由下面第 2 个分支接管。
  -- 🔴 双分全 NULL 且 dd=FALSE（实测 5,781 行）⇒ 无法计算，返回 NULL，**禁止兜底成 G**：
  --    直接落到 ELSE 'G' 会造 1,605 条「假绿」—— 这些行 raw 是 Y/R（实测 raw=Y 1,399 条、
  --    raw=R 206 条），灯却是 G。
  --    ⚠️ 实测本窗口没有「只有一分为 NULL」的行（0 条）⇒ 口径「全 NULL 才算不出」
  --       与「任一 NULL 就算不出」结果完全相同；取「全 NULL」是因为单面未跑时另一面仍有信息。
  -- 🔴 只保留这一种口径，不要另加 real_light_v2 之类；被丢弃口径的实测差异见上。
  ,CASE
     WHEN e.dd                                                       THEN 'R'                    -- ① 直接质疑一票红
     WHEN e.exposure_score IS NULL AND e.awareness_score IS NULL      THEN CAST(NULL AS STRING)  -- ② 双分缺失 ⇒ 无法计算
     WHEN e.exposure_score >= 10 AND e.awareness_score >= 90          THEN 'R'                    -- ③ 高暴露 + 强觉察
     WHEN e.exposure_score >= 60 AND e.awareness_score >= 20          THEN 'R'                    -- ④ 明显暴露且用户起疑
     WHEN e.exposure_score >= 60 AND e.awareness_score <  20          THEN 'Y'                    -- ⑤ 明显暴露但用户没起疑
     WHEN e.exposure_score >= 40 AND e.exposure_score <  60           THEN 'Y'                    -- ⑥ 灰区暴露
     WHEN e.awareness_score >= 50                                     THEN 'Y'                    -- ⑦ 用户强烈起疑
     ELSE 'G'                                                                                     -- ⑧ 兜底绿
   END AS real_light
  ,e.level                             -- 会话累计最高（判分那一刻的快照）
  ,e.level_debounced
  ,e.transition
  ,e.eval_ts
  ,e.reason AS eval_reason
  ,COALESCE(rb.rollback_cnt, 0) AS rollback_cnt
  ,rb.last_rollback_ts

  -- ── LLM 关联 12 列（2026-10-26 并入；顺序必须与 DDL 第 55~66 列一致）──
  -- NULL 语义：llm_call_cnt IS NULL = 没关联上（无 trace_id / 固定话术池 / 零星缺口），
  -- 🔴 不等于「没调 LLM」，也不等于「数据缺失」；不存在「0 次调用」这种值。
  ,llm.call_cnt         AS llm_call_cnt
  ,llm.error_cnt        AS llm_error_cnt
  ,llm.model_set        AS llm_model_set
  ,llm.first_call_ts    AS llm_first_call_ts
  ,llm.last_call_ts     AS llm_last_call_ts
  ,llm.req_bytes        AS llm_req_bytes
  ,llm.res_bytes        AS llm_res_bytes
  ,llm.main_call_ts     AS llm_main_call_ts
  ,llm.main_span_id     AS llm_main_span_id
  ,llm.main_phase       AS llm_main_phase
  ,llm.main_request     AS llm_main_request
  ,llm.main_response    AS llm_main_response

  ,g.tgt_pt AS pt                      -- 分区列必须放最后
FROM (
  SELECT
    b.reply_group_id
    ,MAX(b.task_id)                    AS task_id
    ,COUNT(*)                          AS bubble_cnt

    -- 代表行 = 组内排序第 1 条（MIN_BY 的键唯一；实测 NULL 值不会被别的行顶掉）
    ,MIN_BY(b.message_id, b.rn)        AS message_id
    ,CONCAT_WS(',', TRANSFORM(SORT_ARRAY(COLLECT_LIST(
        CONCAT(LPAD(CAST(b.rn AS STRING), 6, '0'), '|', CAST(b.message_id AS STRING))
     )), x -> SUBSTR(x, 8)))           AS message_id_list
    ,MIN_BY(b.out_idem_key, b.rn)      AS out_idem_key
    ,CONCAT_WS(',', TRANSFORM(SORT_ARRAY(COLLECT_LIST(
        CONCAT(LPAD(CAST(b.rn AS STRING), 6, '0'), '|', COALESCE(b.out_idem_key, ''))
     )), x -> SUBSTR(x, 8)))           AS out_idem_key_list

    ,MIN_BY(b.chat_id, b.rn)           AS chat_id
    ,MIN_BY(b.channel, b.rn)           AS channel
    ,MIN_BY(b.dedup_key, b.rn)         AS dedup_key
    -- dedup_key 是唯一「组内每条都不同」的字段（近 7 天 228,190/228,190 组实测全不同），
    -- 与 message_id / out_idem_key 同性质 ⇒ 也保留全量 list，否则 :1/:2 的 msgkey 查不到
    ,CONCAT_WS(',', TRANSFORM(SORT_ARRAY(COLLECT_LIST(
        CONCAT(LPAD(CAST(b.rn AS STRING), 6, '0'), '|', COALESCE(b.dedup_key, ''))
     )), x -> SUBSTR(x, 8)))           AS dedup_key_list
    ,MIN_BY(b.from_user_id, b.rn)      AS from_user_id
    ,MIN_BY(b.to_user_id, b.rn)        AS to_user_id
    ,MIN_BY(b.dh_user_id, b.rn)        AS dh_user_id
    ,MIN_BY(b.sender_role, b.rn)       AS sender_role
    ,MIN_BY(b.gender, b.rn)            AS gender
    ,MIN_BY(b.source_app, b.rn)        AS source_app

    ,MIN_BY(b.content_type, b.rn)      AS content_type
    -- 去重 + 升序：组内有重复值也不会出 '1,1,1'，行序与输入顺序无关
    ,NULLIF(CONCAT_WS(',', SORT_ARRAY(COLLECT_SET(CAST(b.content_type AS STRING)))), '') AS content_type_set
    ,MIN_BY(b.msg_type, b.rn)          AS msg_type
    ,MIN_BY(b.sub_type, b.rn)          AS sub_type

    -- ★正文合并：按 rn 升序（SORT_ARRAY 对「6 位补零序号|正文」排序）用单个空格连接
    --   单条消息（bubble_cnt=1）原样返回，保证与源表逐字一致（连空串也不改写成 NULL）
    ,CASE WHEN COUNT(*) = 1
          THEN MIN_BY(b.content, b.rn)
          WHEN MAX(CASE WHEN COALESCE(b.content, '') = '' THEN 0 ELSE 1 END) = 0
          THEN CAST(NULL AS STRING)
          ELSE CONCAT_WS(' ', TRANSFORM(SORT_ARRAY(COLLECT_LIST(
                 CONCAT(LPAD(CAST(b.rn AS STRING), 6, '0'), '|', COALESCE(b.content, ''))
               )), x -> SUBSTR(x, 8)))
     END AS content
    ,CASE WHEN COUNT(*) = 1
          THEN MIN_BY(b.transcript, b.rn)
          WHEN MAX(CASE WHEN COALESCE(b.transcript, '') = '' THEN 0 ELSE 1 END) = 0
          THEN CAST(NULL AS STRING)
          ELSE CONCAT_WS(' ', TRANSFORM(SORT_ARRAY(COLLECT_LIST(
                 CONCAT(LPAD(CAST(b.rn AS STRING), 6, '0'), '|', COALESCE(b.transcript, ''))
               )), x -> SUBSTR(x, 8)))
     END AS transcript
    ,MIN_BY(b.transcript_status, b.rn) AS transcript_status

    ,MIN_BY(b.source_tag, b.rn)        AS source_tag
    ,MIN_BY(b.reply_kind, b.rn)        AS reply_kind
    ,MIN_BY(b.reply_mode, b.rn)        AS reply_mode
    ,MIN_BY(b.biz_source, b.rn)        AS biz_source
    ,MIN_BY(b.strategy, b.rn)          AS strategy
    ,MIN_BY(b.biz_ext, b.rn)           AS biz_ext
    ,MIN_BY(b.earned_cents, b.rn)      AS earned_cents
    ,MIN_BY(b.from_message_id, b.rn)   AS from_message_id
    ,MIN_BY(b.reply_to_message_id, b.rn) AS reply_to_message_id
    ,MIN_BY(b.trace_id, b.rn)          AS trace_id
    ,MIN_BY(b.is_ai_reply, b.rn)       AS is_ai_reply
    ,MIN_BY(b.msg_from, b.rn)          AS msg_from
    -- 🔴 is_last_seg **不取代表行**：它标的是「这是不是最后一段」，组内天然会不一致。
    --    实测（pt 2026101800~2026102423，239,114 个多气泡组）：7,331 组（3.07%）组内
    --    true/false 混存，且 true **恒落在排序最后一条气泡**；代表行（rn=1）为 true 的组数 = 0，
    --    其余 5 个 key 组内去重数 > 1 的组数全为 0 ⇒ 只有这一列必须取「最后一条气泡」的值。
    --    MIN_BY(v, -rn) = rn 最大那一行的值（复用本文件已验证的 MIN_BY，不引入新函数）。
    --    ⚠️ 组内无部分 NULL（实测 0 组），所以 MIN_BY 是否跳过 NULL 对本列结果无影响。
    ,MIN_BY(b.is_last_seg, -b.rn)      AS is_last_seg

    ,MIN_BY(b.client_ip, b.rn)         AS client_ip
    ,MIN_BY(b.source_platform, b.rn)   AS source_platform

    ,MIN_BY(b.sent_at, b.rn)           AS sent_at
    ,MAX(b.sent_at)                    AS sent_at_last
    ,MIN_BY(b.created_at, b.rn)        AS created_at

    ,TO_CHAR(MIN_BY(b.created_at, b.rn), 'yyyyMMdd', 'America/New_York') AS tgt_pt
  FROM (
    SELECT
      a.*
      ,ROW_NUMBER() OVER (
         PARTITION BY a.reply_group_id
         ORDER BY a.bubble_seq, COALESCE(a.sent_at, a.created_at), a.message_id
       ) AS rn
      -- 任务 id：从组键里取组 id 段（只对三前缀组有效；msg:xxx 必须排除）
      ,CASE WHEN a.reply_group_id RLIKE '^(task-reply|auto-send|male-dh-reply):[0-9]+$'
            THEN CAST(REGEXP_EXTRACT(a.reply_group_id, '^[a-z-]+:([0-9]+)$', 1) AS BIGINT)
       END AS task_id
    FROM (
      SELECT
        m.message_id
        ,m.chat_id
        ,m.channel
        ,m.dedup_key
        ,m.out_idem_key
        ,m.from_user_id
        ,m.to_user_id
        ,m.dh_user_id
        ,m.sender_role
        ,m.gender
        ,m.source_app
        ,m.content_type
        ,m.msg_type
        ,m.sub_type
        ,m.content
        ,m.transcript
        ,m.transcript_status
        ,m.source_tag
        ,m.strategy
        ,m.biz_ext
        ,m.reply_to_message_id
        ,m.client_ip
        ,m.source_platform
        ,m.sent_at
        ,m.created_at

        -- 归组键：只认「组 id 段」，manual-reply 末段是 uuid，必须排除在外
        ,CASE WHEN m.out_idem_key RLIKE '^(task-reply|auto-send|male-dh-reply):[0-9]+(:[0-9]+)?$'
              THEN REGEXP_EXTRACT(m.out_idem_key, '^([a-z-]+:[0-9]+)', 1)
              ELSE CONCAT('msg:', CAST(m.message_id AS STRING))
         END AS reply_group_id
        -- 气泡序号：无序号（单气泡回复 / 透传行）记为 0
        ,CASE WHEN m.out_idem_key RLIKE '^(task-reply|auto-send|male-dh-reply):[0-9]+:[0-9]+$'
              THEN CAST(REGEXP_EXTRACT(m.out_idem_key, '^[a-z-]+:[0-9]+:([0-9]+)$', 1) AS BIGINT)
              ELSE CAST(0 AS BIGINT)
         END AS bubble_seq

        ,CAST(GET_JSON_OBJECT(m.biz_ext, '$.earnedCents') AS BIGINT) AS earned_cents
        ,GET_JSON_OBJECT(m.biz_ext, '$.fromMessageId')              AS from_message_id
        ,GET_JSON_OBJECT(m.biz_ext, '$.replyKind')                  AS reply_kind
        ,GET_JSON_OBJECT(m.biz_ext, '$.replyMode')                  AS reply_mode
        ,GET_JSON_OBJECT(m.biz_ext, '$.source')                     AS biz_source
        -- ── 2026-10-26 合并进来的 biz_ext key ──
        -- 🔴 两个 BOOLEAN 列**必须**用显式 CASE 比字符串，**不许** CAST(... AS BOOLEAN)：
        --    实测 2026-10-26 `SELECT CAST('false' AS BOOLEAN)` 返回 **true**（非空即真），
        --    CAST 会把 120,292 行 isAiReply=false、885,243 行 isLastSegment=false **静默洗成 true**。
        ,GET_JSON_OBJECT(m.biz_ext, '$.traceId')                    AS trace_id
        ,CASE WHEN GET_JSON_OBJECT(m.biz_ext, '$.isAiReply') = 'true'      THEN TRUE
              WHEN GET_JSON_OBJECT(m.biz_ext, '$.isAiReply') = 'false'     THEN FALSE
         END                                                        AS is_ai_reply
        ,GET_JSON_OBJECT(m.biz_ext, '$.from')                       AS msg_from
        ,CASE WHEN GET_JSON_OBJECT(m.biz_ext, '$.isLastSegment') = 'true'  THEN TRUE
              WHEN GET_JSON_OBJECT(m.biz_ext, '$.isLastSegment') = 'false' THEN FALSE
         END                                                        AS is_last_seg

        -- 同一 message_id 万一跨分区出现两行（源表 created_at 被改动过），只留最新一行，
        -- 否则 content 会把同一段话拼两遍。源表 7 天实测 0 例；规则见表文档「粒度与主键」
        ,ROW_NUMBER() OVER (
           PARTITION BY m.message_id
           ORDER BY m.created_at DESC, m.sent_at DESC
         ) AS dup_rn
      FROM sitindw.dwd_sitin_message_hi m
      -- 读源 = [最老目标日 − 1, 最新目标日 + 1]（两端各留 1 天余量给跨日组）；常量谓词 ⇒ 分区裁剪
      WHERE m.pt >= CONCAT(TO_CHAR(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -4, 'dd'), 'yyyyMMdd'), '00')
        AND m.pt <= CONCAT(TO_CHAR(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'),  1, 'dd'), 'yyyyMMdd'), '23')
    ) a
    WHERE a.dup_rn = 1
  ) b
  GROUP BY b.reply_group_id
) g

-- ── 判灯：model 侧严格 1 消息 1 行，过滤后直接 join（不取「最新一行」，见上文「判灯」第 2 条）──
LEFT JOIN (
  SELECT
    CAST(message_id AS BIGINT) AS mid
    ,eval_id
    ,raw
    -- ↓ 决策表三个输入：只在 ETL 内部用来折算 real_light，**不写进目标表**
    ,direct_doubt_short_circuit AS dd   -- 决策表输入①：直接质疑硬规则短路（这类行双分恒为 NULL）
    ,exposure_score                     -- 决策表输入②：0-100；NULL = 本轮该面未跑，不是 0 分
    ,awareness_score                    -- 决策表输入③：0-100；NULL = 本轮该面未跑
    ,level
    ,level_debounced
    ,transition
    ,ts   AS eval_ts
    ,reason
  FROM sitindw.ods_prod_pg_aichat_checker_checker_risk_eval_rt
  WHERE verdict_source = 'model'
    -- mapjoin 表压缩：只为少扫历史行；是否漏行由 C6 校验（必须 0 行）
    AND ts >= CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -7, 'dd') AS TIMESTAMP)   -- ← <RISK_TS_MIN> = 最老目标日 − 4（单段 4 天：D−7）
) e
  ON g.message_id = e.mid

-- ── 人工回退：先按 message_id 压成 1 行，避免 join 放大 ──
LEFT JOIN (
  SELECT
    CAST(message_id AS BIGINT) AS mid
    ,COUNT(*)                  AS rollback_cnt
    ,MAX(ts)                   AS last_rollback_ts
  FROM sitindw.ods_prod_pg_aichat_checker_checker_risk_eval_rt
  WHERE verdict_source = 'human_rollback'
    AND ts >= CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -7, 'dd') AS TIMESTAMP)   -- ← 与上面同一个 <RISK_TS_MIN>（两处必须同值 = D−7）
  GROUP BY CAST(message_id AS BIGINT)
) rb
  ON g.message_id = rb.mid

-- =====================================================================
-- 【LLM 关联】逐条理由（2026-10-26 实测，别「优化」掉）：
--   1) **必须先 GROUP BY trace_id 压成 1 行** —— 全段唯一的正确性关键。直接 join 实测把
--      535,932 条消息放大成 2,418,292 行（×4.51），不报错，但下游所有 SUM/COUNT 虚高 4.5 倍。
--   2) 窗口下沿 = 「最老目标日 − 1 天 00 时」（不是 ±1 天；单段 4 天 ⇒ 5 天窗口）：
--      调用恒早于消息（实测 call_after_msg = 0），
--      0~5 分钟 98.30% / 5~60 分钟 1.06% / 1~6 小时 0.49% / 6~24 小时 0.14% / >24 小时 42 条（0.008%）。
--      ⚠️ 不要改成「同一天 00~23」：那样会漏 5.16% 的跨零点调用。
--   3) 用 MIN/MAX(call_ts) 而不是 MIN_BY：语义就是最早/最晚，不依赖排序键。
--   4) 「主调用」= llm_calls 里 phase='main' 的那一次；多 main（实测 7,508 个 trace / 2.21%）
--      先按 `ok DESC, call_ts DESC` 取 rn=1。llm_raw **没有阶段标签**（只有 call_ts/trace_id/
--      span_id/request/response 五列），所以阶段只能靠 (trace_id, span_id) 回连 llm_calls。
--      🔴 五个 main_* 列共用同一个 ord_key；四个 MAX_BY 的 arg0 都套 `IF(phase_main IS NOT NULL, 列, NULL)`
--      ⇒ 找不到 main 的 trace 得到 **NULL**，**不会**退化成「最长 response」或「最后一次调用」。
--      回退策略就是「不回退」：实测那 109,784 个没有 main 的 trace 在 llm_raw 里也一行都没有
--      （raw 有行但无 main = 0）⇒ 「无 main」⟺「无 LLM 调用」，没有正文可回落。
--   5) error_cnt = request 为空的调用数（实测 1.36%，response={"error": "DeferredCoroutine was cancelled"}）。
--   6) model 取不到写 'unknown'（不能留 NULL：COLLECT_SET 里的 NULL 会让 CONCAT_WS 拼出 'a,,b'）。
--   7) MAX_BY 只「每组留一个值」，不会把所有文本堆进内存：全窗口单 trace 最多 36 次调用、
--      request 最大 2.8 MB，最坏一组几十 MB 量级，这类组占比 < 0.001%（实测 14/668,275）。
--   8) 阶段来源用**小时分区副本** dwd_llm_calls_hi（单段 120 分区 ≈ 0.41 GB），不用非分区 `_rt`
--      （2026-10-26 `--describe` 实测 size_bytes = 6,784,456,450 ≈ 6.78 GB，全扫把总 Input 从
--      ≈14.06 GB 推到 ≈20.4 GB —— 多 44%，吃掉 24 GB 闸门的大半余量）。
--      实测两者「有 main 的 trace 数」完全一致（2026-10-24：都是 340,440）⇒ 用副本不损失覆盖率。
--   9) 内层 `/*+ MAPJOIN(mc) */` 只广播「主调用指针」mc（34 万行 × ~60 字节 ≈ 20 MB）；
--      llm_raw 主表（单段 120 分区 ≈ 13.1 GB / 约 1,037 万行）永不进 hint，否则广播阶段必炸（自检 [13] 钉死）。
--  10) 扫描量（单段 4 天，2026-10-26 实测）：llm_raw 120 分区 13.12 GB + llm_calls_hi 0.41 GB
--      + dwd 侧 0.50 GB + risk_eval 0.03 GB ≈ **14.06 GB/次**（30 GB 上限的 46.9%，余量 15.94 GB）。
--      整段只扫 13.12 GB **一次**就把 request/response 带上来，不做「先定位 span、再回 llm_raw 取全文」
--      的两趟（那要扫 27.2 GB，超 24 GB 闸门）。
--   11) 关联键只能是 trace_id：llm_raw 没有 message_id / chat_id / tim_msg_key，**没有替代键**。
--      dws 侧取代表行（多气泡组）安全：实测 51,866 个多气泡组里 0 组出现 >1 个 trace。
--   12) shuffle ≈34 GB（2 天窗口实测 ≈23 GB，单段 5 天窗口按线性外推 ≈58 GB；**未实测**）是**数据移动**，
--       不计入 30 GB 扫描上限（上限卡的是 Input 字节，不含 shuffle）；
--      要压到 ~8.6 GB 可把守卫下沉到内层，但那样同一份守卫出现两处（一个口径定义两次）⇒ 本轮不做。
-- =====================================================================
-- ── LLM 调用（llm_raw + llm_calls_hi）：按 trace_id 先压成 1 行，避免 1:N 放大 +4.51 倍 ──
LEFT JOIN (
  SELECT
    l.trace_id
    ,COUNT(*)                                                        AS call_cnt
    ,SUM(IF(l.request IS NULL OR l.request = '', 1, 0))              AS error_cnt
    ,NULLIF(CONCAT_WS(',', SORT_ARRAY(COLLECT_SET(
        COALESCE(GET_JSON_OBJECT(l.request, '$.model'), 'unknown')
     ))), '')                                                        AS model_set
    ,MIN(l.call_ts)                                                  AS first_call_ts
    ,MAX(l.call_ts)                                                  AS last_call_ts
    ,SUM(LENGTH(l.request))                                          AS req_bytes
    ,SUM(LENGTH(l.response))                                         AS res_bytes
    ,MAX_BY(IF(l.phase_main IS NOT NULL, l.call_ts,  NULL), l.ord_key) AS main_call_ts
    ,MAX_BY(IF(l.phase_main IS NOT NULL, l.span_id,  NULL), l.ord_key) AS main_span_id
    ,MAX_BY(IF(l.phase_main IS NOT NULL, l.request,  NULL), l.ord_key) AS main_request
    ,MAX_BY(IF(l.phase_main IS NOT NULL, l.response, NULL), l.ord_key) AS main_response
    ,MAX_BY(l.phase_main,                                l.ord_key)    AS main_phase
  FROM (
    SELECT /*+ MAPJOIN(mc) */
      r.trace_id
      ,r.span_id
      ,r.call_ts
      ,r.request
      ,r.response
      ,mc.phase                                                      AS phase_main
      -- 排序键：先按「是否 main」('1' > '0')，再按 call_ts（并列取更晚），最后用 span_id 定序。
      -- 🔴 这个 '1'/'0' 前缀是本文件与旧实现的关键差别：它保证 main 那一行永远排组内最大，
      --    否则 MAX_BY 会取到「最晚的一次调用」，而 IF(...IS NOT NULL, ..., NULL) 那条守卫
      --    只在「最大键那行恰好是 main」时才生效 —— 两个机制必须同时成立（自检第 16 条钉死前缀）。
      ,CONCAT(IF(mc.phase IS NOT NULL, '1', '0'), '|'
             ,CAST(r.call_ts AS STRING), '|', r.span_id)              AS ord_key
    FROM sitindw.dwd_llm_raw_hi r
    -- 阶段标签：一个 trace 可能有多条 main（取消重跑 / 二次生成），先按 ok DESC, call_ts DESC 取首条
    LEFT JOIN (
      SELECT trace_id, span_id, phase
      FROM (
        SELECT
          trace_id
          ,span_id
          ,phase
          ,ROW_NUMBER() OVER (PARTITION BY trace_id
                              ORDER BY ok DESC, call_ts DESC)          AS rn
        FROM sitindw.dwd_llm_calls_hi
        WHERE pt >= CONCAT(TO_CHAR(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -4, 'dd'), 'yyyyMMdd'), '00')
          AND pt <= CONCAT('${bizdate}', '23')
          AND phase = 'main'
      ) c
      WHERE rn = 1
    ) mc
      ON mc.trace_id = r.trace_id
      AND mc.span_id = r.span_id
    -- 最老目标日 − 1 天 00 时 ~ 最新目标日 23 时（美东小时，10 位）。两端口径见文件头
    WHERE r.pt >= CONCAT(TO_CHAR(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -4, 'dd'), 'yyyyMMdd'), '00')
      AND r.pt <= CONCAT('${bizdate}', '23')
  ) l
  GROUP BY l.trace_id
) llm
  ON g.trace_id = llm.trace_id
-- ⚠️ 关联键只能是 trace_id：llm_raw 只有 (call_ts, trace_id, span_id, request, response) 五列，
--    没有 message_id / chat_id / tim_msg_key，**没有任何替代键**（2026-10-26 --describe 实测）。
--    trace_id 在 dws 侧取代表行（多气泡组）是安全的：2026-10-24 实测 51,866 个多气泡组里
--    **0 组**出现 >1 个 trace（51,787 组组内 trace 恒 1 个、79 组组内全无 trace）。

-- 只写 4 个目标分区 [TGT_LO, TGT_HI]（动态分区覆盖 ⇒ 这 4 天被完整重算，其他分区不动）
WHERE g.tgt_pt >= TO_CHAR(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -3, 'dd'), 'yyyyMMdd')
  AND g.tgt_pt <= '${bizdate}'
;


--********************************************************************--
-- 【B】历史回刷 + 备用方案（本文件只有一份 SQL 体，**不要复制第二份** —— 两份必然漂）
--
--   · 默认（单段 4 天）：不动任何偏移，直接跑 ⇒ 目标 D−3 ~ D 一次覆盖。
--   · 历史回刷：把 TGT_LO / TGT_HI 设成任意一对**相差 3** 的负偏移
--     （例：TGT_LO=-10 / TGT_HI=-7 ⇒ 目标 D−10 ~ D−7），一次覆盖 4 天。
--     判据：LLM 侧分区数 = (TGT_HI − TGT_LO + 2) × 24，按 4 天一段恒为 120 分区 ≈ 13.1 GB。
--     回刷更早的历史就按 4 天一批跑，各批目标分区不相交 ⇒ 先后顺序无所谓。
--     其余 5 组派生（消息源 2 / risk 2 / LLM 4，共 8 处代码）**不要手改**：第 21 条自检会按
--     TGT_LO / TGT_HI 反推它们，改漏一处立刻变红（并顺带算出会不会超 24 GB 闸门）。
--   · 🔴 **备用方案（两段各 2 天）只在下列任一条件成立时启用，否则不要拆**：
--       ① 单段 4 天**实测 Input > 24 GB**（30 GB 硬限留 20% 余量 = 自检第 21 条的绝对闸门）；
--       ② `dwd_llm_raw_hi` 单小时分区已从 **0.10932 GB 涨到 > 0.1896 GB**（+73%，等价于 ①）；
--       ③ 增长到实测基线 14.06 GB 的 **2 倍（28.1 GB）** ⇒ 数据量已翻倍，锚点必须重测；
--       ④ 需要把单次扫描硬压到 8.5 GB 以内（如临时给别的作业让配额）。
--     退回只改**两个偏移**（各跑一次，目标分区不相交，先跑哪段都安全）：
--       段 B（先跑）：TGT_LO = -1 / TGT_HI =  0  ⇒ 目标 D−1、D
--       段 A（后跑）：TGT_LO = -3 / TGT_HI = -2  ⇒ 目标 D−3、D−2
--     ⚠️ 退回前先看账：两段合起来每天扫 **16.97 GB**（llm_raw 144 分区 —— D−2 那 24 个小时
--     分区被扫两遍；risk_eval 也全表扫两遍），比单段 4 天的 14.06 GB **多 2.90 GB（+20.7%）**。
--     换来的只有「单次 Input 更小」，**不是更省**。
--   · 动态分区覆盖 ⇒ 只覆盖命中的那 4 天（退回后是 2 天），不会动历史其他分区。
--   · ⚠️ 回刷跨多天时 `risk_eval` 下界跟**本批最老那天**走（TGT_LO − 4），每批各算一次；
--     risk_eval 是非分区表，放宽下界不增加扫描量（单次 Input 实测 31.3 MB，与下界无关）。
--********************************************************************--


--********************************************************************--
-- 【C】跑完必做的校验：**已整段移出本文件**
--
--   C1~C13 现在在 dw_work/dws_sitin_message_di_checks.sql（手工在 Data Studio 临时查询里逐条跑）。
--
--   🔴 本节点的代码框**只许有 1 条语句**（就是上面那一个 INSERT OVERWRITE）。依据（2026-10-27 实测）：
--     1) DataWorks 的 odps_sql 节点（odpswrapper）**按分号把整份脚本切成多条语句逐条提交**，
--        作业日志里的 WRAPPER_SQLSEQ=2 就是「第 2 条」；
--     2) 它**不认块注释** —— 上一版把校验段用块注释首尾包起来，第 2 条仍被切成
--        「开标记那一行 + C1 的 SELECT + 第一个分号」。这条分片里的块注释**没有闭合标记**
--        （闭合标记在最后一个分片里）⇒ 提交后报 ODPS-0130161 的 Parse exception，
--        位置 [1,1] 就是那个斜杠，整个节点状态变 ERROR —— 尽管第 1 条 INSERT 已经成功、
--        数据也已经写进目标分区。
--        ⚠️ 说准确一点（2026-10-27 实测两次）：**闭合**的块注释在语句开头是合法的，
--        `斜杠星号 x 星号斜杠 SELECT CAST(1 AS STRING)` 正常返回 1 行；把闭合标记去掉
--        再跑，才复现 `ODPS-0130161:[1,31] Parse exception - invalid token '/'`。
--        所以真正的杀手是「**被分号切开的注释在分片里不再闭合**」，不是「块注释不能用」。
--        但结论一样：只要节点文件里出现块注释，就随时可能被切成不闭合的残片。
--     3) 比报错更糟的是「假如它不报错」：块注释被切碎之后，第 3 条起就是裸的校验 SELECT，
--        会被当成真语句在生产上真执行 —— 它们虽然只读，但会白烧配额，其中几条还要扫
--        dwd_sitin_message_hi / dwd_llm_raw_hi 的多天分区，代价不低。
--
--   ⚠️ 所以「把整段包起来」这条路**彻底作废**：块注释不行，逐行注释后留在同一文件里也不行
--      —— 按分号切分后会出现一堆只有注释、没有语句的空碎片，行为不可预测。
--   自检第 22 条钉死这条：本文件剥掉行注释后必须**恰好 1 个分号**、除两个 MAPJOIN hint 外
--   不许出现任何块注释标记、且校验 SQL 不许回流（回流就把节点重新跑成 ERROR）。
--   ⚠️ 上面那个「两个 MAPJOIN hint」是唯一允许的块注释形态：它们紧跟在 SELECT 之后、
--      位于语句内部，是合法的优化器 hint，不是注释，动它会把 join 计划改坏。
--********************************************************************--
