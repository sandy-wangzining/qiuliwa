-- dwd_reply_candidate_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。


-- 临时抬高本次额度（Session 级，不用求 Project Owner）
-- 官方给的 Session 级写法，和 SQL 一起提交、只对本次有效：
SET odps.sql.metering.value.max=250;

-- ════════════════════════════════════════════════════════════════════════════
-- 【dev 手动执行】候选表重跑（含 P1 六列 + P2 自省三列）—— bizdate = 20261010
-- 由 dwd_reply_candidate_di_opt_v2.sql 生成（只替换 bizdate，其余逐字未改）
--
-- 🔴 **前置条件：先执行 `p2_review_signal_ddl.sql` 的 A 段加列**，
--    否则「目标表 61 列 / SELECT 输出 64 列」直接报错（好事，不会静默丢列）。
--
-- 读：pt >= '${bizdate}'（源表 dwd_message_enriched_di，约 630 万行 / 11 个分区）
--     额外全表扫 obs 两张贴源表（events 27.5GB / agent_runs 5.0GB），实测 +85s 左右
-- 写：INSERT OVERWRITE 动态分区，重写 20261010 ~ 20261020 共 11 个分区
--
-- 🔁 换重跑范围：本文件里有 **2 处** `WHERE pt >= '${bizdate}'`（约第 264 / 351 行），
--    要一起改。全量重刷 = 两处都改 `'20260924'`（候选表共 27 个分区、3100 万行，
--    耗时显著更长）。⚠️ 只改一处会让内外两层窗口错位，别这么干。
--
-- ✅ 三列口径已只读验证（pt=20261020 末段行，2026-10-20）：
--      dh           2,930 行 → app/model 72.0% / injected 6.6% / on_track 51.2%
--      female_host  7,662 行 → app/model 13.7% / injected 0.0% / on_track  0.1%
--      model 里 `ep-` 残留 0 条
--
-- ⚠️ `on_track` 是**近似值**：它实际表示「评审跑完且未注入」，
--    包含「判合格」和「判不合格但没注入」两种。判「是否被纠偏」可靠，判「质量是否合格」偏乐观。
--
-- 🔴 本文件是 DML，只能人工执行；会覆写 11 个分区。
-- ════════════════════════════════════════════════════════════════════════════

-- ════════════════════════════════════════════════════════════════════════════
-- P1 版本：在 _opt 基础上追加 6 列沉默/参与度信号（2026-10-20）
--
--   55 silence_sec / 56 effective_silence_sec / 57 tz / 58 night_rule_version
--   59 len_ratio   / 60 short_reply_streak
--
-- P2 版本：再追加 3 列自省信号（2026-10-20 晚）
--
--   61 app / 62 model / 63 review_verdict        （64 = pt）
--
--   🆕 **2026-10-21 起再补 2 列**（64 review_guidance / 65 review_extra，pt = 66）：
--      61 app / 62 model / 63 review_verdict / 64 review_guidance / 65 review_extra
--
--   🔴 **上一版「上游没写 guidance/details，所以只加 3 列」的结论已作废（2026-10-21 更正）**：
--      那句话只扫了 `CompassApplyHook` 一个事件就下了「全量 0 命中」的结论，是**范围错**。
--      实测上游 2026-10-20 16:58（北京）起 `details` 开始灰度、20:00 起 **inject 行 100% 覆盖**；
--      而 rubric / steer / turn 这三个 key 根本不在 ApplyHook，在**另一个事件 `CompassHook`** 里
--      （详见下面 ⑩ 的分工表）。
--      ⇒ 教训：需求点名的字段在某个事件里查不到时，**必须全域扫 key**（不预设 name），
--        才能报「上游没写」。探针 SQL 见 `knowledge/tables/ods_prod_pg_obs_observability_events_rt.md`。
--
--   ✅ 2026-10-20 实测量（pt=20261020 末段行，只读验证跑过）：
--        role          n     app/model   injected  on_track
--        dh        2,930       72.0%       6.6%     51.2%
--        female_host 7,662     13.7%       0.0%      0.1%
--      `model` 里 `ep-` 残留 **0 条**（端点映射已覆盖全部）。
--      女号低是预期的：那些消息是脚本/人工发的，没有 agent run → 三列天然 NULL。
--
-- 🔴 **挂载点：dh / female_host 的全部行（回复 + 主动消息）**（2026-10-20 用户两次改定，
--    最终版**不排除主动消息**）。`real_male` 行这 6 列**一律 NULL**。
--    第一版曾把 silence 挂在 real_male（用户消息）行上，是**口径错误**：
--    需求文档原话是「回复实发文本用 anchor_msg_id 关联触发消息行；is_last_segment 判末段；
--    「下一条用户消息」取 sender_role=real_male 的下一条」「silence_sec（下一条用户消息 −
--    **回复时间**）」——「回复时间」是回复，不是用户消息。
--
-- 🟠 **同一列里混了两类语义，训练侧必须知情**（这是选中「不排除」的直接后果）：
--     · 回复行（`anchor_msg_id IS NOT NULL`）：「我回了话，他多久再开口」= 回复质量
--     · 主动消息（`anchor_msg_id IS NULL`）：「我主动搭话，他多久才回」= 搭讪/追发效果
--     实测 pt=20261011（见下方分布表）：reply avg **2,139s**、active avg **18,920s**。
--     ⇒ 若训练侧要的是「回复质量」，必须用 `anchor_msg_id IS NOT NULL` 筛。
--        混在一起算均值毫无意义（一类主体在 1 分钟内，一类 76.5% 根本没有下次）。
--        要细分主动类型用已落表的 `msg_from`（`nearby_surround` / `timed_followup_*`…）。
--
-- ✅ 已在真集群验证（sitindw_dev，2026-10-20）：
--   · **试写验收通过**：`p1_test_write.sql` 写入 `dwd_reply_candidate_di_t` 的 pt=20261011，
--     实际写入 **824,101 行 = 源表 `dwd_message_enriched_di` 同分区行数（1:1，零放大）**。
--     🔴 源表在该分区**当天被重跑过**（548,597 → 824,101 行），所以任何「绝对行数」都会漂；
--        **判定口径只信不变量，不要信某个时刻的绝对数**。当天两次实测都满足下列全部不变量。
--   · 不变量（全部 0 例外）：负 silence / silence=0 / eff > silence / 负 eff /
--     **real_male 行有 silence** / **主动消息行有 len_ratio** /
--     tz 有值而 silence 为空 / silence 有值而 tz 为空 /
--     **同一 (chat, anchor) 组内 distinct silence > 1**（多段必须共享末段时刻）。
--   · 手算对拍（真集群抽样，逐条比较）：回复行 silence 6/6 一致、主动消息 9/9 一致、
--     夜间扣减（nd=0/1/2/3、日间/夜间/跨日各形状）10/10 一致 —— 差集全 0。
--   · pt=20261011 实测分布（源 824,101；分母 = dh/female_host 行）：
--
--       kind                      n     NULL      均值    ≤1m   1-10m  10m-1h  1h-1d   >1d
--       reply（有 anchor）   242,424   12,968   2,139s  48.6%  37.8%   4.6%   3.1%  0.5%
--       active（无 anchor）  278,499  212,970  18,920s   6.9%   8.4%   2.8%   4.0%  1.4%
--
--       ⇒ silence 非空合计 **294,985 = 35.8%**（reply 覆盖 94.6% / active 仅 23.5%）。
--       ⇒ `active` 有 **76.5% 是 NULL**：主动消息发出后用户在窗口内根本没回 ——
--          这不是缺失，而是「搭讪没人理」这个信号本身，训练侧要单独处理，别当脏数据删。
--       ⇒ `reply` 主体在 **1 分钟内**（48.6%），>1 天仅 0.5% —— 回复后的正常节奏很短。
--       ⇒ 长尾真实存在（max 772,534s ≈ 8.9 天），训练侧自行截断/分桶，本层不裁。
--       len_ratio 非空 229,516 ｜ short_reply_streak 非空 240,192。
--     ⚠️ **单分区口径会低估长尾**（跨天的那条用户消息看不到），读窗口越宽均值越大；
--        定「沉默多久算久」的阈值时必须以业务实际读窗口为准，别拿单日数字拍板。
--   · 全量 19 分区只读等价体：行数与源表 1:1（该次实测 24,924,710 = 当时源快照），
--     耗时 31s。两个新 CTE 相对 `_opt` 约 +10s，仍快于原版 68.1s。
--
-- 🔴 训练池侧（`tmp_training_message_pool_v2.sql`）是**纯透传**：
--    三个分支都写 `b.silence_sec` … `b.short_reply_streak`，WHERE 条件不含 sender_role。
--    所以候选表挂在哪类行，训练池就落在哪类行 —— 不需要再改训练池 SQL。
--    ✅ 已实测（把训练池脚本源表临时指向 `_t`、只读跑）：
--       long_green       115,519 行 → silence 51,872（44.9%）｜ len_ratio 47,348
--       long_tail_yellow   8,122 行 → silence  3,853（47.4%）｜ len_ratio  3,359
--       human_reply        5,841 行 → silence  2,144（36.7%）｜ **len_ratio 0**
--       三个池子的 `real_male` 行 silence 全为 0（符合设计）。
--    ⚠️ **`human_reply` 池的 len_ratio / streak 恒 NULL**：人工回复（`manual-reply:%`）
--       没带回执 → 拿不到触发消息。silence 仍能算（起点退回自己的 sent_at）。
--       这是已知缺口，不是 bug。同理全部主动消息也没有 len_ratio / streak。
--
-- ⚠️ 口径边界：
--   · 夜间窗口固定 00:00–08:00 America/New_York（需求文档写「24:00–08:00」，同一个窗口）。
--     完整日实测约 28% 的沉默会被**整段**扣成 0 —— 这是规则的预期语义（夜里不说话不算沉默），
--     但也意味着「深夜那批会话」丢掉了沉默信号。若模型侧更想要「扣掉夜间但仍保留位置」，
--     应改用别的变换（如给 0 单独一个标记），**不要**悄悄改窗口。
--   · DST 切日（美东 3 月/11 月各一次）当天，墙钟法会与真实流逝时间差 1 小时；
--     已有 GREATEST(0, ...) 兜底不会出负值，但当天样本建议在训练侧剔除或单独打标。
--   · 若将来换时区，只改 57 的常量 + night_rule_version 递增（v1 → v2），算法不动。
--
-- 🔴 实现踩坑记录（别再踩）：
--   · 本集群 `TO_CHAR(ts, 'yyyy-MM-dd HH:mm:ss', tz)` 会把 `mm` 当**月份**（Oracle 格式符），
--     `HH24` 会被拼成字面量（输出 "0424"）⇒ 只能**分开取** HH / mi / ss 再拼整数。
--   · `LEAD(...) IGNORE NULLS` 不支持 ⇒ 用 `MIN(CASE WHEN ... END) OVER (ROWS 1 FOLLOWING ...)`。
--   · `TRANS_ARRAY` 只接受字符串参数，没法按列展开天数 ⇒ 夜间重叠改用**闭式解**。
--   · `UNIX_TIMESTAMP(bigint, string)` 不支持 ⇒ silence 用 `UNIX_TIMESTAMP(ts1)-UNIX_TIMESTAMP(ts2)`。
--   · `IF(<int 表达式>, 1, 0)` 在 ODPS 上报 `expect BOOLEAN` ⇒ 自检里要写 CASE WHEN。
--   · **参与度 join 必须用 `a.anchor_msg_id`，不是 `a.message_id`**：`user_engagement` 的键
--     是用户消息 id，回复行的 `message_id` 与它永不相等 → 写成 `a.message_id` 会让这两列
--     **恒 NULL**，且不报任何错（静默失败）。
--   · `tz` / `night_rule_version` 必须判 `sg.silence_sec IS NOT NULL`，**不能**判
--     `sg.message_id IS NOT NULL`：后者会让「有 tz 但 silence 为空」的行出现
--     （首版实测 25,317 行），下游按 tz 分组时会把无 silence 的行也算进去。
--   · **读源表的裸表名要确认 project**：本 SQL 的 `dwd_message_enriched_di` 解析到默认
--     project 的 dev 表（`sitindw.dwd_message_enriched_di` 不存在）。对拍时别找错表。
-- ════════════════════════════════════════════════════════════════════════════

-- dwd_reply_candidate_di 性能优化版（口径与 dw_work/dwd_reply_candidate_di.sql 对齐）
-- 一条 MaxCompute SQL：WITH + INSERT OVERWRITE，按原文件同样的方式提交。
--
-- ✅ 2026-10-15 在真集群上验过（sitindw_dev）：可提交、逐列口径不变。
--   对齐基准 = `dw_work/dwd_reply_candidate_di.sql`
--     md5 84648263eab8340cf3b7ecf6c5a9a800 / mtime 2026-10-15 17:10
--     🔴 该文件当天被改过两次；本文件是照 17:10 这版对齐的，改基准后必须重跑对拍。
--   · 编译：整条语句能过语义分析。⚠️ 早期版本 `win` 最外层漏选 `rounds_in_green_run`，
--     提交就报 `column w.rounds_in_green_run cannot be resolved`（已修，就是下面标 ★ 的那列）。
--   · 列位：输出 54 列 + `pt`，与 `sitindw_dev.dwd_reply_candidate_di` 的列名/类型/顺序**逐位一致**
--     （INSERT OVERWRITE 是按位置写的，这条必须成立）。
--   · 数据：**同一条 SQL 内**逐列对拍（54 列 + pt 全部参与比较，按 message_id 一对一）——
--       pt=20261012  71,396 行 → 整行差异 **0**
--       pt=20261011 619,993 行 → 整行差异 **0**
--       pt=20261007 3,552,206 行（最大分区）→ 整行差异 **0**
--     另在 20261011 / 20261012 上做过两侧 multiset 指纹（54 列全进 MD5），两边相同。
--   · 耗时（同一层只读 wrapper、含提交开销、同分区对比）：
--       全量 19 分区（pt >= '20260924'，5.26 GB / 24,924,710 行） 68.1s → **20.7s**
--       最大单分区 pt=20261007（355 万行）                        23.0s → **12.2s**
--       pt=20261011（62 万行）                                     12.2s →  **7.5s**
--   ⚠️ 对拍用的是「去掉 INSERT、只跑 SELECT」的等价体，**没有写任何表**。
--
-- 相对原文件改了这些（输出列顺序、取值规则不变）：
--   1. route_result 不再对 anchored 做 4 次相关 EXISTS。
--      前三个等值判断收成按 anchor_msg_id 的一次聚合；
--      「30 分钟内有没有后续女主播/数字人消息」改成同会话的后续窗口 MIN，
--      与原来的 NOT EXISTS（message_id 更大且 sent_at 差 <= 1800 秒）等价，避免非等值自连接。
--   2. 会话窗口（run_break / trigger_light / 轮次 / 后续消息时间）只在窄列上排序，
--      request、response、content、biz_ext 不进这趟 shuffle，算完再按消息接回。
--   3. biz_ext / args 只解析一次；LAG(real_light) 只算一次。
--   4. context_json 仍用 50 行滑动窗口（不要改回自连接）。拼字符串只对 real_male 做。
--   5. draft_sent_diff 的三个判据（INSTR / str_similarity / lev_similarity）各只算一次：
--      原文两个 WHEN 各把三件事写一遍（最坏 2 倍），这里按同一顺序短路，
--      lev_similarity 只在「不包含且 str_similarity < 0.8」时才调用。
--
-- 故意没改的两处：
--   · 分区仍是读 pt >= 20261010、动态分区写回。★这是剩下最大的一块成本（见文末「还能再省」）：
--     无界窗口（run_break / trigger_light / 会话轮次）要看到扫描范围内更早的消息，
--     直接收成「只写当天」会让这些累计值从当天重新起算，所以没动 —— 要动得先定回溯口径。
--   · draft 仍是一锚点对多回复。LEFT JOIN 后锚点行会按回复条数展开，这是原交付粒度。

WITH
-- 窄列窗口，分三层是因为后一层要用前一层的结果，不能写在同一个 SELECT 里：
--   k  只取键：message_id / chat_id / 灯色 / sent_at。request、response、content 不进排序。
--   w1 同会话按 message_id：绿灯段号 run_break、上一行灯色、上一行角色、之后女主播/数字人的最早时间。
--   中层 用上一行灯色标出「绿灯结束」那一行，并在该绿灯段内数男方轮次。
--   外层 把触发灯色往后带，并数会话轮次（角色一切换加 1）。
win AS (
    SELECT
        message_id
        ,chat_key
        ,pt
        ,sent_ts
        ,next_host_sent_ts
        -- ★这一列必须带出来：anchored 要用 w.rounds_in_green_run。
        --   只在绿灯行上有值（本绿灯段内、到本行为止的男方消息数），其余为 NULL。
        ,rounds_in_green_run
        -- 触发灯（Y/R）从出现那一行起，一直带到同会话后面的消息上
        ,MAX(trig_light) OVER (
            PARTITION BY chat_id
            ORDER BY message_id
            ROWS UNBOUNDED PRECEDING
        ) AS trigger_light
        -- 会话轮次：相邻两条发送角色不同才加 1。会话第一条 prev 为空，计为第 1 轮。
        ,SUM(IF(prev_sender_role = sender_role, 0, 1)) OVER (
            PARTITION BY chat_id
            ORDER BY message_id
            ROWS UNBOUNDED PRECEDING
        ) AS rounds_in_chat_round
    FROM (
        SELECT
            message_id
            ,chat_id
            ,chat_key
            ,pt
            ,sender_role
            ,sent_ts
            ,run_break
            ,prev_sender_role
            ,next_host_sent_ts
            -- 绿灯段结束的那一行：上一行是 G，本行变成 Y 或 R。取值就是这一行的灯色。
            ,CASE
                WHEN real_light IN ('Y', 'R') AND prev_light = 'G' THEN real_light
            END AS trig_light
            -- 只在绿灯行上有值：本绿灯段内、到本行为止的男方消息数
            ,CASE
                WHEN real_light = 'G' THEN
                    COUNT(*) FILTER (WHERE sender_role = 'real_male' AND real_light = 'G')
                        OVER (
                            PARTITION BY chat_id, run_break
                            ORDER BY message_id
                            ROWS UNBOUNDED PRECEDING
                        )
            END AS rounds_in_green_run
        FROM (
            SELECT
                message_id
                ,chat_id
                ,chat_key
                ,pt
                ,sender_role
                ,real_light
                ,sent_ts
                -- 非绿灯累加，得到「当前落在第几段绿灯里」。同一段的 run_break 相同。
                ,SUM(CASE WHEN real_light <> 'G' THEN 1 ELSE 0 END) OVER (
                    PARTITION BY chat_id
                    ORDER BY message_id
                    ROWS UNBOUNDED PRECEDING
                ) AS run_break
                ,LAG(real_light) OVER (
                    PARTITION BY chat_id
                    ORDER BY message_id
                ) AS prev_light
                ,LAG(sender_role) OVER (
                    PARTITION BY chat_id
                    ORDER BY message_id
                ) AS prev_sender_role
                -- route_result 的 silence 用。本行之后、同会话女主播/数字人 sent_at 的最小值（秒）。
                -- 没有后续就是 NULL。MIN 会跳过 sent_at 为空的行，和原来 EXISTS 里「时间差比不出结果就不算命中」一致。
                ,MIN(CASE WHEN sender_role IN ('dh', 'female_host') THEN sent_ts END) OVER (
                    PARTITION BY chat_id
                    ORDER BY message_id
                    ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING
                ) AS next_host_sent_ts
            FROM (
                SELECT
                    message_id
                    ,chat_id
                    -- 只用于和宽列对齐。窗口仍按 chat_id 分组，避免把空 chat_id 并进 chat_id 为空字符串的会话。
                    ,COALESCE(chat_id, '') AS chat_key
                    ,pt
                    ,sender_role
                    ,real_light
                    ,UNIX_TIMESTAMP(sent_at) AS sent_ts
                FROM sitindw_dev.dwd_message_enriched_di
                WHERE pt >= '${bizdate}'
            ) k
        ) w1
    ) w2
),

-- 宽列：同一分区范围再读一次，只解析 JSON，不再做会话排序。
-- biz_ext、response 里的 arguments 各拆一次，后面的锚点 / 草稿臂直接用列。
src AS (
    SELECT
        message_id
        ,chat_id
        ,COALESCE(chat_id, '') AS chat_key
        ,sender_role
        ,content_type
        ,sub_type
        ,content
        ,transcript
        ,transcript_status
        ,sent_at
        ,dedup_key
        ,out_idem_key
        ,exposure_score
        ,awareness_score
        ,direct_doubt_short_circuit
        ,real_light
        ,light_src_msg_id
        ,green_run_id
        ,green_run_rounds
        ,yellow_trigger_id
        ,rounds_after_trigger
        ,request
        ,response
        ,level
        ,chat_light_status
        ,real_light_group_id
        ,level_group_id
        ,reply_to_message_id
        ,biz_ext
        ,GET_JSON_OBJECT(biz_ext, '$.traceId')       AS trace_id
        ,GET_JSON_OBJECT(biz_ext, '$.isAiReply')     AS is_ai_reply
        ,GET_JSON_OBJECT(biz_ext, '$.fromMessageId') AS from_message_id
        ,GET_JSON_OBJECT(biz_ext, '$.source')        AS send_source
        ,GET_JSON_OBJECT(biz_ext, '$.from')          AS msg_from
        ,GET_JSON_OBJECT(biz_ext, '$.replyMode')     AS reply_mode
        ,GET_JSON_OBJECT(biz_ext, '$.replyKind')     AS reply_kind
        ,GET_JSON_OBJECT(biz_ext, '$.isLastSegment') AS is_last_seg
        ,draft_text
        ,GET_JSON_OBJECT(args, '$.candidates[0]') AS cand0
        ,GET_JSON_OBJECT(args, '$.candidates[1]') AS cand1
        ,GET_JSON_OBJECT(args, '$.candidates[2]') AS cand2
        ,GET_JSON_OBJECT(args, '$.text')          AS arg_text
        ,pt
    FROM (
        SELECT
            message_id
            ,chat_id
            ,sender_role
            ,content_type
            ,sub_type
            ,content
            ,transcript
            ,transcript_status
            ,sent_at
            ,dedup_key
            ,out_idem_key
            ,exposure_score
            ,awareness_score
            ,direct_doubt_short_circuit
            ,real_light
            ,light_src_msg_id
            ,green_run_id
            ,green_run_rounds
            ,yellow_trigger_id
            ,rounds_after_trigger
            ,request
            ,response
            ,level
            ,chat_light_status
            ,real_light_group_id
            ,level_group_id
            ,reply_to_message_id
            ,biz_ext
            ,draft_text
            ,GET_JSON_OBJECT(response, '$.choices[0].message.tool_calls[0].function.arguments') AS args
            ,pt
        FROM sitindw_dev.dwd_message_enriched_di
        WHERE pt >= '${bizdate}'
    ) parsed
),

-- 宽列接上窗口结果。锚点、发送通道、草稿臂都在这里算完，后面不再解析 JSON。
anchored AS (
    SELECT
        s.message_id
        ,s.chat_id
        ,s.sender_role
        ,s.content_type
        ,s.sub_type
        ,s.content
        ,s.transcript
        ,s.transcript_status
        ,s.sent_at
        ,s.dedup_key
        ,s.out_idem_key
        ,s.exposure_score
        ,s.awareness_score
        ,s.direct_doubt_short_circuit
        ,s.real_light
        ,s.light_src_msg_id
        ,s.green_run_id
        ,s.green_run_rounds
        ,s.yellow_trigger_id
        ,s.rounds_after_trigger
        ,s.request
        ,s.response
        ,s.level                                                    -- 判分等级
        ,s.chat_light_status                                        -- 会话亮灯状态 no_light/has_light
        ,s.real_light_group_id                                      -- real_light 分组 ID
        ,s.level_group_id                                           -- level 分组 ID
        -- 锚点归组：只认确凿证据，对不上就不归。
        -- 曾用「往前找最近一条男方消息」兜底，和回执对过 946 条，准确率 97.6%，
        -- 错的全是「男方连发两条、人工回了前一条」。兜底已弃用。
        ,CASE
            WHEN s.sender_role NOT IN ('dh', 'female_host') THEN NULL                              -- 用户行自己就是锚点，系统行不归组
            WHEN s.msg_from IS NOT NULL AND s.msg_from <> 'normal_reply' THEN NULL                 -- 追发/舔狗/挽回等主动消息不归组
            WHEN s.from_message_id RLIKE '^[0-9]+$' THEN CAST(s.from_message_id AS BIGINT)        -- 回执 fromMessageId，最准
            WHEN s.reply_to_message_id IS NOT NULL THEN s.reply_to_message_id                      -- 引用，次准
            ELSE NULL                                                                              -- 没有证据就不猜
        END AS anchor_msg_id
        ,CASE
            WHEN s.sender_role NOT IN ('dh', 'female_host') THEN 'none_self'
            WHEN s.msg_from IS NOT NULL AND s.msg_from <> 'normal_reply' THEN 'none_proactive'
            WHEN s.from_message_id RLIKE '^[0-9]+$' THEN 'fromMessageId'
            WHEN s.reply_to_message_id IS NOT NULL THEN 'reply_to'
            ELSE 'none_no_evidence'
        END AS anchor_src
        ,s.trace_id
        ,s.biz_ext
        ,s.is_ai_reply
        ,s.from_message_id
        ,s.send_source
        ,s.msg_from                                                 -- normal_reply / 追发 / 舔狗 / 挽回
        ,s.reply_mode
        ,s.reply_kind
        ,s.is_last_seg
        ,s.draft_text
        -- 发送通道，来自 out_idem_key 前缀
        ,CASE
            WHEN s.out_idem_key LIKE 'manual-reply:%'  THEN 'manual-reply'
            WHEN s.out_idem_key LIKE 'auto-send:%'     THEN 'auto-send'
            WHEN s.out_idem_key LIKE 'task-reply:%'    THEN 'task-reply'
            WHEN s.out_idem_key LIKE 'male-dh-reply:%' THEN 'male-dh-reply'
            ELSE 'none'
        END AS send_path
        -- 人工发出：手动回复，或任务回复里 reply_mode 仍是 manual 的
        ,CASE
            WHEN s.out_idem_key LIKE 'manual-reply:%'
                OR (s.reply_mode = 'manual' AND s.out_idem_key LIKE 'task-reply:%')
                THEN 1
            ELSE 0
        END AS is_human
        -- AI 草稿形态：arguments 里有 candidates[0] 视为多候选，否则看有没有 text
        ,CASE
            WHEN s.cand0 IS NOT NULL THEN 'candidates'
            WHEN s.arg_text IS NOT NULL THEN 'text'
            ELSE 'unparsed'
        END AS draft_arm
        ,CASE
            WHEN s.cand0 IS NOT NULL THEN ARRAY(s.cand0, s.cand1, s.cand2)
        END AS draft_candidates
        ,w.rounds_in_green_run
        ,w.trigger_light
        ,w.rounds_in_chat_round
        ,w.next_host_sent_ts
        ,w.sent_ts
        ,s.pt
    FROM src s
    JOIN win w
        ON s.message_id = w.message_id
        AND s.chat_key = w.chat_key
        AND s.pt = w.pt
),

-- 有锚点的回复行。后面按 a.message_id = anchor_msg_id 挂回被回复的那条消息。
-- 一个锚点多条回复时保留多行，锚点上的 request/response 会跟着展开，这是原交付粒度。
-- is_ai_reply / reply_mode / reply_kind 用 src 里已经解析好的列。
draft AS (
    SELECT
        anchor_msg_id
        ,content AS reply_content
        ,is_ai_reply
        ,reply_mode
        ,reply_kind
    FROM anchored
    WHERE anchor_msg_id IS NOT NULL
),

-- 每个锚点被哪些回复指到过，压成一行，代替原来的三个等值 EXISTS。
-- 没有回复指向该 message_id 时这里没有行，LEFT JOIN 之后 has_human/has_auto 为空。
-- 优先级和原来的 CASE 一样：先看有没有人工，再看有没有自动/AI，最后才是「有回复但两种都不是」。
route AS (
    SELECT
        anchor_msg_id
        ,MAX(IF(reply_mode = 'manual' OR send_path = 'manual-reply', 1, 0)) AS has_human
        ,MAX(IF(send_path = 'auto-send' OR is_ai_reply = 'true', 1, 0)) AS has_auto
    FROM anchored
    WHERE anchor_msg_id IS NOT NULL
    GROUP BY anchor_msg_id
),

-- 锚点前文：每条消息往前看 50 条（不含自己），拼成有序 JSON。
-- 窗口必须在全量消息上算，前文里包含女主播/数字人。拼字符串放在过滤之后，只对 real_male 做。
-- 会话第一条没有前文，collect_list 为空，拼出来是 NULL，和旧的 LEFT JOIN 对不上行时一样。
-- 不要改回「anchored 自连接 + ROW_NUMBER」：那是 chat_id 等值再加 message_id < 的非等值连接，
-- 单日最大会话约 4,860 条、跨分区约 17,991 条，中间结果是 O(n²)，会把 worker 内存打满。
ctx AS (
    SELECT
        chat_id
        ,message_id AS anchor_msg_id
        ,CONCAT('[', array_join(sort_array(ctx_frame), ','), ']') AS context_json
    FROM (
        SELECT
            chat_id
            ,message_id
            ,sender_role
            ,collect_list(row_json) OVER (
                PARTITION BY chat_id
                ORDER BY message_id
                ROWS BETWEEN 50 PRECEDING AND 1 PRECEDING
            ) AS ctx_frame
        FROM (
            SELECT
                chat_id
                ,message_id
                ,sender_role
                ,TO_JSON(NAMED_STRUCT(
                    'seq',      LPAD(CAST(message_id AS STRING), 20, '0'),
                    'role',     sender_role,
                    'type',     COALESCE(content_type, 0),
                    'sub_type', COALESCE(sub_type, ''),
                    'text',     content,
                    'sent_at',  sent_at,
                    'light',    COALESCE(real_light, 'N')
                )) AS row_json
            FROM anchored
        ) m
    ) framed
    WHERE sender_role = 'real_male'   -- 过滤必须在窗口外面：先在全量行上取前文，再只留男方锚点行
)

-- ══════════════════════════════════════════════════════════════════════════
-- P1：沉默与参与度信号（2026-10-20 新增，6 列，物理位置 55-60，pt 之前）
--   silence_sec / effective_silence_sec / tz / night_rule_version
--   len_ratio / short_reply_streak
--
-- 🔴 **挂载点是「AI 回复行」(`dh` / `female_host`)，不是用户消息行**（2026-10-20 用户定）。
--    依据需求文档原话：「锚点：回复实发文本用 anchor_msg_id 关联触发消息行；
--    is_last_segment 判末段；「下一条用户消息」取 sender_role=real_male 的下一条」
--    「silence_sec（下一条用户消息 − **回复时间**）」——「回复时间」不是「用户消息时间」。
--    第一版曾错挂在 real_male 行上（值 = 锚点最后一条回复 − 下一条用户消息），已纠正。
--
-- 口径（与《模型训练负向信号采集加工数仓侧需求》对齐，并补齐文档没写的边界）：
--   · silence_sec = 下一条 real_male 消息 − **本轮回复的末段时刻**
--     （`reply_tail.last_reply_at`；无 anchor 的回复行退回用它自己的 sent_at）。
--     🔴 没有下一条用户消息 = NULL（删失/未观测），**绝不填 0 或大数** —— 会话结束时
--        本来就观测不到沉默，填大数会把「样本到此为止」污染成「用户跑了很久」。
--     🔴 多段回复（is_last_segment=false）**同组共享同一个值**：起点统一取末段时刻，
--        所以中间段不会把「段间发送间隔」算进沉默。改成各段自己的 sent_at 会引入
--        几秒~几十秒的假沉默，别改。
--   · **主动消息也算**（2026-10-20 用户改定，详见下方「混合语义」警告）。判据只按
--     `sender_role IN ('dh','female_host')`，不再按 `msg_from` 排除。
--     主动消息没有 `anchor_msg_id` ⇒ 起点退回它自己的 `sent_at`（它本来就是「主动开口时刻」）。
--     `len_ratio` / `short_reply_streak` 对这批行**恒 NULL**（拿不到触发消息，见下）。
--
--   🔴 **混合语义警告（务必读）**：这两类行放在同一个 `silence_sec` 列里，含义**不同**：
--     · 回复行（有 anchor）：「我对他的消息回了话，他多久才再开口」—— 衡量回复质量。
--     · 主动消息（无 anchor）：「我主动搭话，他多久才回」—— 衡量搭讪/追发效果。
--     实测 pt=20261011：回复行 avg 396~681s、覆盖 87~96%；主动消息 avg 3,541~4,476s、
--     覆盖仅 19~37%（大量主动消息发出后用户根本没回 → NULL）。
--     ⇒ **训练侧若把两类混在一起算均值/分桶，主动消息会把分布整体拉长**。
--     需要区分时**不用另加列**：`anchor_msg_id IS NOT NULL` = 回复、`IS NULL` = 主动，
--     `msg_from` 也已落表（可细分 `nearby_surround` / `timed_followup_*` 等）。
--     ⚠️ 消费侧若要「只算回复」，请用 `anchor_msg_id IS NOT NULL` 筛，别按 `msg_from` 白名单
--        反推（新增主动类型会自动漏掉）。
--   · effective_silence_sec = silence_sec 扣掉「本地 00:00–08:00」与该区间的重叠
--     （需求文档写「24:00–08:00」，即 00:00–08:00，同一个窗口）。
--     🔴 时间轴用「纽约墙钟秒」（TO_CHAR(...,'America/New_York') → 拼整数），
--        不依赖会话默认时区（生产会话时区未必是纽约）。
--     ⚠️ 夏令时切换当天会差 1 小时；已用 GREATEST(0, ...) 兜底，不会出现负数。
--   · tz / night_rule_version **只在有 silence 的行上有值**（即回复行），
--     它是「这条 silence 是按什么规则算的」。改规则（夜间窗口、时区）必须递增
--     night_rule_version，别静默改口径。
--   · len_ratio / short_reply_streak 也挂在**回复行**上，取的是「触发这条回复的
--     那条用户消息」的特征（按 `a.anchor_msg_id` 关联），这样一条训练样本自包含。
--     len_ratio = 触发消息长度 ÷ 同会话前 5 条文本用户消息长度的中位数
--       （前 5 轮不足 1 条 = NULL；语音/图片/空正文不参与分母）。
--     short_reply_streak = 触发消息在「连续短回复」里的第几条（0 = 它不短）。
--       短 = 字符数 ≤ 4 **或** 分词数 ≤ 2（含 k / sure / whatever；中文按字符数走）。
--       消费侧自己判 >= 3；这里给计数而不是布尔，便于回溯阈值。
--     ⚠️ **无 anchor 的行拿不到触发消息**（`manual-reply` 人工回复没带回执；全部主动消息
--       也没有 anchor）→ 这些行的 len_ratio / short_reply_streak 为 **NULL**。
--       这是**已知缺口**，不是 bug。按 `sender_role` 分，两列的非空行数会明显少于
--       silence_sec —— 因为它们只对有 anchor 的那批有定义（见文件头实测数字）。
-- ══════════════════════════════════════════════════════════════════════════

-- ① 全量行上的「下一条 real_male 消息」。必须是全量行（不能先筛角色），
--    否则中间夹着的 AI/女主播回复会让窗口看不到下一条用户消息。
,msg_seq AS (
    SELECT
        chat_id
        ,message_id
        ,sender_role
        ,content
        ,content_type
        ,sent_at
        ,anchor_msg_id
        ,MIN(CASE WHEN sender_role = 'real_male' THEN sent_at END) OVER (
            PARTITION BY chat_id
            ORDER BY message_id
            ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING
        ) AS next_user_sent_at
    FROM anchored
)

-- ② 每个锚点的「最后一条回复时刻」。多段回复按 MAX(sent_at) 取尾段；
--    这是「本轮回复时间」的唯一来源（同组各段共享）。
,reply_tail AS (
    SELECT
        chat_id
        ,anchor_msg_id
        ,MAX(sent_at) AS last_reply_at
    FROM anchored
    WHERE anchor_msg_id IS NOT NULL
      AND sent_at IS NOT NULL
    GROUP BY chat_id, anchor_msg_id
)

-- ③ 回复行 = 要挂 silence 的那批行：dh / female_host **全部行**（含主动消息，2026-10-20 用户定）。
--    起点 reply_at 取「本轮末段时刻」；无 anchor（主动消息 / manual-reply）退回自己的 sent_at。
,reply_time AS (
    SELECT
        m.chat_id
        ,m.message_id
        ,m.next_user_sent_at
        ,COALESCE(rt.last_reply_at, m.sent_at) AS reply_at
    FROM msg_seq m
    LEFT JOIN reply_tail rt
        ON rt.chat_id = m.chat_id
        AND rt.anchor_msg_id = m.anchor_msg_id
    WHERE m.sender_role IN ('female_host', 'dh')
      AND m.sent_at IS NOT NULL
)

-- ④ 两个时刻的 UTC 秒（给 silence_sec）+ 纽约**墙钟**的「日 / 时 / 分 / 秒」（给夜间扣减）
--
-- 🔴 为什么不直接对墙钟做 UNIX_TIMESTAMP：本集群实测 `TO_CHAR(ts, 'yyyy-MM-dd HH:mm:ss', tz)`
--    会把 `mm` 当**月份**（Oracle 格式符），`HH24` 会被拼成字面量（输出 "0424"）。
--    ⇒ 只能**分开取** HH / mi / ss 再拼整数，别写组合格式。
--    另：`TO_CHAR(ts, fmt)` 与 `TO_CHAR(ts, fmt, 'America/New_York')` 实测同值
--    （会话默认时区就是 -4），所以**必须显式带时区**，不能靠默认。
,anchor_wall AS (
    SELECT
        chat_id
        ,message_id
        ,UNIX_TIMESTAMP(next_user_sent_at) AS e_utc
        ,UNIX_TIMESTAMP(reply_at)          AS r_utc
        ,TO_CHAR(reply_at, 'yyyyMMdd', 'America/New_York') AS r_day
        ,CAST(TO_CHAR(reply_at, 'HH', 'America/New_York') AS BIGINT) * 3600
       + CAST(TO_CHAR(reply_at, 'mi', 'America/New_York') AS BIGINT) * 60
       + CAST(TO_CHAR(reply_at, 'ss', 'America/New_York') AS BIGINT) AS r_sec
        ,TO_CHAR(next_user_sent_at, 'yyyyMMdd', 'America/New_York') AS e_day
        ,CAST(TO_CHAR(next_user_sent_at, 'HH', 'America/New_York') AS BIGINT) * 3600
       + CAST(TO_CHAR(next_user_sent_at, 'mi', 'America/New_York') AS BIGINT) * 60
       + CAST(TO_CHAR(next_user_sent_at, 'ss', 'America/New_York') AS BIGINT) AS e_sec
    FROM reply_time
)

-- ⑤ nd = 下一条用户消息比回复晚几个**纽约本地日**（0 = 同一天）
,anchor_calc AS (
    SELECT
        chat_id
        ,message_id
        ,e_utc
        ,r_utc
        ,r_sec
        ,e_sec
        ,DATEDIFF(TO_DATE(e_day, 'yyyyMMdd'), TO_DATE(r_day, 'yyyyMMdd'), 'dd') AS nd
    FROM anchor_wall
)

-- ⑥ 夜间重叠闭式解（**不展开天数** —— 实测 TRANS_ARRAY 参数只吃字符串，扩不了列）：
--     night = 当天剩余夜间 + (nd-1) 个完整夜间日 + 末个不完整日
--     区间端点都按「本地墙钟秒」表达；nd=0 时末项不参与，当天项自然只覆盖到 e_sec。
,anchor_signal AS (
    SELECT
        chat_id
        ,message_id
        ,CASE
            WHEN r_utc IS NULL OR e_utc IS NULL OR e_utc <= r_utc THEN NULL
            ELSE e_utc - r_utc
         END AS silence_sec
        ,CASE
            WHEN r_utc IS NULL OR e_utc IS NULL OR e_utc <= r_utc THEN NULL
            ELSE GREATEST(0,
                     (e_utc - r_utc)
                     - (   GREATEST(0, LEAST(IF(nd = 0, e_sec, 28800), 28800) - r_sec)
                         + GREATEST(0, nd - 1) * 28800
                         + IF(nd >= 1, GREATEST(0, LEAST(e_sec, 28800)), 0)
                       )
                 )
         END AS effective_silence_sec
    FROM anchor_calc
)

-- ⑦ 参与度：只留 real_male 的**文本**消息（语音/图片/空正文不参与分母，也不计 streak）
,user_text AS (
    SELECT
        chat_id
        ,message_id
        ,LENGTH(TRIM(content)) AS content_len
        ,IF(LENGTH(TRIM(content)) <= 4
            OR SIZE(SPLIT(TRIM(content), '\\s+')) <= 2, 1, 0) AS is_short
    FROM anchored
    WHERE sender_role = 'real_male'
      AND content IS NOT NULL
      AND TRIM(content) <> ''
      AND COALESCE(content_type, 1) NOT IN (2, 3, 4)
)

-- ⑧ 前 5 轮中位数 + 「连续段」分组（连续段用累计的「非短回复」数切分，经典 gaps-and-islands）
,user_rank AS (
    SELECT
        chat_id
        ,message_id
        ,content_len
        ,is_short
        ,MEDIAN(content_len) OVER (
            PARTITION BY chat_id
            ORDER BY message_id
            ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING
        ) AS prev5_median_len
        ,SUM(IF(is_short = 0, 1, 0)) OVER (
            PARTITION BY chat_id
            ORDER BY message_id
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS streak_grp
    FROM user_text
)

-- ⑨ 落列：len_ratio / short_reply_streak
,user_engagement AS (
    SELECT
        chat_id
        ,message_id
        ,IF(prev5_median_len > 0, CAST(content_len AS DOUBLE) / prev5_median_len, NULL) AS len_ratio
        ,SUM(IF(is_short = 1, 1, 0)) OVER (
            PARTITION BY chat_id, streak_grp
            ORDER BY message_id
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS short_reply_streak
    FROM user_rank
)

-- ⑩ 自省信号（61-65）：app / model / review_verdict / review_guidance / review_extra
--   来源：obs 可观测平台的两张 PG 贴源表，按 **trace_id** 关联（候选表的 trace_id 来自
--   `biz_ext.$.traceId`，是回复行上的链路 ID；real_male 行没有 trace_id → 天然 NULL）。
--
--   🔴 **上游是「两个事件」，不是 one hook（2026-10-21 更正，上一版只扫了①）**：
--
--     | 事件 | 语义 | details 内容 |
--     |------|------|--------------|
--     | `CompassApplyHook` | 评审**结果应用** | `{reason, applied}` / `{applied:"true", drift:"", guidance:"..."}` / `{reason:"no_deferred"}` |
--     | `CompassHook`      | 评审**发起**     | `{turn:"12", rubric:"v1", steer:"false"}` |
--
--     同一 trace 上两者配对率 **98.7%**（逐小时 98.2~98.9%，不是窗口边界效应）；
--     1.3% 只有 CompassHook、没有 ApplyHook = **评审发出去了但结果没回来**的真缺口，
--     这部分只能记 NULL，**不要**当成「没评审」（它与真·skip 是两回事）。
--     ⚠️ 全域扫 key 时按事件名过滤是**错的** —— `turn`/`rubric`/`steer` 全在②里，
--        只查①会得出「上游没写」的错误结论（这次就是这么错的，见文件头）。
--
--   🔴 **review_verdict 的判据不是「outcome 等于什么」，必须带 duration_ms**：
--      `CompassApplyHook` 在 **pre_hook** 阶段跑（回复生成之前），review 是异步发起、
--      apply 侧同步等结果，**4 秒硬超时后 fail-open 放行**（实测证据见下）。
--      超时那批的 outcome 也是 `pass`，但它**根本没审完** → 必须记 NULL，不能记 on_track。
--        · `duration_ms` 在 3990–4003ms 区间堆积 **13,380 条 pass**，而同区间 inject 只有 23 条
--          （33 倍尖峰，max 恰好 4003）→ 这是超时阈值，不是自然长尾。
--        · 紧邻的 3900–3989ms 区间 pass 402 / inject 243（比例正常）→ 那些是跑完了的。
--        ⇒ 阈值取 3990。改这个数之前先重跑上面的尖峰探查，别凭感觉调。
--
--   ⚠️ **`pass` ≠ 没发起 review**：98.4% 的 trace 只有 1 条 CompassApplyHook，1.6% 有 2 条以上；
--      多条的按「任一条 inject 即 injected」合并（注入了就是注入了），否则看有没有跑完的 pass。
--   ⚠️ **`skip`（全部 duration_ms=0）与「无事件」都是 NULL**：前者是未启动 review，后者是没日志。
--
--   🔴 **`on_track` 是近似值，别当成"评审判定合格"**（很重要，写进文档时别写丢）：
--      `pass` 的准确含义是「评审跑完了、且**没有注入**」，它包含两种情况：
--        ① 评审判定合格（真正的 on_track）
--        ② 评审判定不合格、但出于某种原因**没注入**（如低严重度、或 apply 侧放弃）
--      缺 `reason` 字段就区分不了 ① 和 ②，只能把它们都记成 `on_track`。
--      ⇒ 训练侧若要用它判「这一轮是否被纠偏」，它是**可靠的**（injected 是硬信号）；
--        若要用它判「回复质量是否合格」，它是**偏乐观**的（把②算成了合格）。
--      🆕 2026-10-21 复核：`$.details.reason` 已上线（取值 on_track / timeout / no_deferred），
--        理论上能消掉 3990 这个魔数。**但本轮刻意不改判据**：reason 只覆盖 2026-10-20 20:00
--        之后，改成按 reason 判会让之前所有分区**集体变 NULL**。两种判据实测分歧
--        55 / 173,714（0.03%），价值不足以抵消「历史全变空」的代价。
--        真要改：①明确口径版本（建议加列或在文档钉住切换日）②整段回刷 ③别只改新分区。
--
--   🔴 **model 的端点映射**（2026-10-20 实测，全库只有 2 个端点）：
--      `agent_runs.model` 有 96.9% 写的是火山方舟的**部署端点 ID**（`ep-xxx`），不是模型名。
--      真模型名在 `llm_raw` 的 `response.model` 里（`request.model` 仍是端点，别取错）。
--      已按天核过 8 天 / 280 万条调用，映射 100% 稳定、0 例外。
--      新增端点会**原样透传**（不静默置 NULL）→ 用下面这条 SQL 发现：
--        SELECT DISTINCT model FROM <候选表> WHERE model LIKE 'ep-%';
--      第二个端点在 2026-09-17~09-18 用过 31,747 次后就停了，`llm_raw` 只留 8 天够不到，
--      查不出背后是哪个模型 → 映射成 NULL（不猜）。
--
--   ⚠️ `app` 直接取 `agent_runs.app_source`，**实测 38 个取值**（Buzzme / Kira / Luma /
--      Ruby_android / Romi / …）。里面有 `unknown` 与数字脏值（`69` / `68` / `65`）
--      —— **原样保留**，不在这一层洗：这是上游写入问题，洗掉就看不出它存在了。
--
--   ⚠️ 两张源表**都没有分区**（事务表），这里是**全表扫**（events 27.5GB / agent_runs 5.0GB，
--      实测约 +85s）。不要为了省这点时间给 events 加 `ts >=` 过滤 —— 它是事务表，
--      时间条件**不剪枝**，白写；而且收窄窗口会让「重写历史分区」时把老分区的
--      review 信号洗成 NULL（静默丢数据）。
--   ⚠️ 两张表只保留 **33 天**（2026-09-17 起）。候选表若有更早分区，那部分永远补不上。
,review_ev AS (
    -- 🔴 **两个事件都要扫，缺一个就少一半信号**（2026-10-21 修）。分工实测：
    --    · `CompassApplyHook`（评审**结果应用**）→ review_verdict / review_guidance / drift
    --      三种 details 形状：`{"reason":"on_track","applied":"false"}`（pass）
    --                        `{"drift":"","applied":"true","guidance":"..."}`（inject）
    --                        `{"reason":"no_deferred"}`（skip）
    --    · `CompassHook`（评审**发起**）→ `{"turn":"12","rubric":"v1","steer":"false"}`
    -- 同一 trace 上两者配对率 **98.7%**（逐小时 98.2~98.9%，不是窗口边界效应）；
    -- 1.3% 只有 CompassHook 没有 ApplyHook = **评审发出去了但结果没回来**的真缺口，
    -- 这部分 review_verdict 只能是 NULL（别当成「没评审」）。
    -- ⚠️ **合成一个 CTE 扫一次是刻意的**：events 是**非分区事务表**（27.5GB），
    --    拆成两个 CTE 会再全表扫一遍（+85s 左右）。用 `IF(name = ..., ...)` 条件聚合即可。
    SELECT
        NULLIF(trace_id, '') AS trace_id
        -- 口径**未变**：inject 优先；pass 且没超时算 on_track；超时 / skip / 无事件 → NULL。
        -- ⚠️ `details.reason` 现在也有 on_track / timeout / no_deferred，但**不要**改按 reason 判：
        --    reason 是 2026-10-20 20:00（北京）才上线的，改判据会让之前所有分区**集体变 NULL**
        --    （静默丢信号）。两种判据实测分歧只有 55 / 173,714（0.03%），不值得为它重写历史。
        ,CASE
            WHEN MAX(IF(name = 'CompassApplyHook' AND outcome = 'inject', 1, 0)) = 1 THEN 'injected'
            WHEN MAX(IF(name = 'CompassApplyHook' AND outcome = 'pass' AND duration_ms < 3990, 1, 0)) = 1 THEN 'on_track'
            ELSE NULL
        END AS review_verdict
        -- 纠偏原文。实测 inject 行 **100% 有值**（26,860 / 26,860），pass / skip 恒无。
        -- 文本特征：平均 97 字符（18~362）、全英文、**34% 是重复模板**（27,121 条里 17,915 个不同值）。
        ,MAX(IF(name = 'CompassApplyHook' AND outcome = 'inject'
                ,GET_JSON_OBJECT(attributes, '$.details.guidance'), NULL)) AS review_guidance
        -- review_extra 的原料（需求要 7 个 key，上游实际只有下面这些）：
        --   turn   ✅ 155 个不同值、2~203，**唯一有信息量的**
        --   rubric ⚠️ 恒为 'v1'（只有 1 个值）
        --   steer  🔴 全库 2,783 万条**从未出现过 'true'**（只有 'false'）
        --   drift  ⚠️ 有 key 但**值恒为空串**（必须 NULLIF，否则会被当成"有值"）
        --   latency / version / ab ❌ 全库 0 命中（version 只在 PromptRouterHook，且是提示词路由名）
        ,MAX(IF(name = 'CompassHook', GET_JSON_OBJECT(attributes, '$.details.turn'),   NULL)) AS review_turn
        ,MAX(IF(name = 'CompassHook', GET_JSON_OBJECT(attributes, '$.details.rubric'), NULL)) AS review_rubric
        ,MAX(IF(name = 'CompassHook', GET_JSON_OBJECT(attributes, '$.details.steer'),  NULL)) AS review_steer
        ,MAX(IF(name = 'CompassApplyHook'
                ,NULLIF(GET_JSON_OBJECT(attributes, '$.details.drift'), ''), NULL)) AS review_drift
    FROM sitindw.ods_prod_pg_obs_observability_events_rt
    WHERE name IN ('CompassApplyHook', 'CompassHook')
      -- 防御性过滤：空串 trace_id 会在源表里聚成一个「假组」，join 到候选表的空串行
      -- 就会给一批无关消息套上同一个 review_verdict（静默错，不报错）。
      -- 2026-10-20 实测两侧空串都是 0 条，这一行是防未来。
      -- 🔴 不要写 `AND trace_id IS NOT NULL AND trace_id <> ''`（2026-10-20 实测踩到）：
      --    ODPS 优化器会把这个「非空」谓词**越过 LEFT JOIN 推到左表**，导致整份 ETL
      --    只写出带 trace 的行（629 万 → 189 万，且不报错）。改用下面 GROUP BY 里的
      --    `NULLIF(trace_id, '')` 处理空串：空串变 NULL，join 时永不匹配，语义等价。
    GROUP BY NULLIF(trace_id, '')
)

,review_ar AS (
    SELECT
        NULLIF(trace_id, '') AS trace_id
        ,MAX(app_source) AS app
        -- 端点 → 真模型名。非端点值原样带出；认不出的端点也原样带出（便于发现新端点）。
        ,MAX(
            CASE model
                WHEN 'ep-20260921201824-kk2pt' THEN 'deepseek-v4-pro-260425'
                WHEN 'ep-20260911165145-t45pr' THEN NULL
                ELSE model
            END
        ) AS model
    FROM sitindw.ods_prod_pg_obs_observability_agent_runs_rt
      -- 🔴 不要写 `AND trace_id IS NOT NULL AND trace_id <> ''`（2026-10-20 实测踩到）：
      --    ODPS 优化器会把这个「非空」谓词**越过 LEFT JOIN 推到左表**，导致整份 ETL
      --    只写出带 trace 的行（629 万 → 189 万，且不报错）。改用下面 GROUP BY 里的
      --    `NULLIF(trace_id, '')` 处理空串：空串变 NULL，join 时永不匹配，语义等价。
    GROUP BY NULLIF(trace_id, '')
)

-- 两张源表都已按 trace_id 压平（agent_runs 有 2.7% 的 trace 多行），LEFT JOIN 到 anchored
-- **不会放大行数**。若哪天改成按 trace 聚合别的列，务必先确认唯一性。


-- 输出列顺序与 dwd_reply_candidate_di.sql 一致，INSERT 按位置写入。
-- msg_from / reply_mode / reply_kind 只在这里出现一次。以前曾在尾部再写过一份，不要再复制。
-- 动态分区：SELECT 末列 pt 决定写回哪些分区，读的是 pt >= 20261010 的全部消息。
INSERT OVERWRITE TABLE sitindw_dev.dwd_reply_candidate_di PARTITION (pt)
SELECT
    message_id
    ,chat_id
    ,sender_role
    ,content_type
    ,sub_type
    ,content
    ,transcript
    ,transcript_status
    ,sent_at
    ,dedup_key
    ,out_idem_key
    ,exposure_score
    ,awareness_score
    ,direct_doubt_short_circuit
    ,real_light
    ,light_src_msg_id
    ,green_run_id
    ,green_run_rounds
    ,yellow_trigger_id
    ,rounds_after_trigger
    ,request
    ,response
    ,level
    ,chat_light_status
    ,real_light_group_id
    ,level_group_id
    ,anchor_msg_id
    ,anchor_src
    ,source
    ,msg_from
    ,reply_mode
    ,reply_kind
    ,is_last_segment
    ,segment_index
    ,route_result
    ,context_json
    -- TRUE：实发和 AI 草稿对不上（既不包含，两种相似度也都低于 0.8）。
    -- FALSE：包含，或任一相似度 >= 0.8。没有回复内容、或缺草稿 → NULL。
    -- ★ 条件与原文逐条同序，只是把重复调用收成一次：
    --   原文两个 WHEN 各写一遍 INSTR + str_similarity + lev_similarity（最坏 2 倍开销），
    --   这里 INSTR 与 str_similarity 在下层算好，lev_similarity 只在前面都没命中时才算一次。
    --   ⚠️ 刻意不写 `WHEN draft_sim IS NULL THEN NULL`：实测两个 UDF 对非 NULL 入参
    --     从不返回 NULL（空串也返回 0.0 / 1.0），而 guard 已保证此处两者非空。
    ,CASE
        WHEN reply_content IS NULL OR draft_text IS NULL THEN NULL
        WHEN draft_contained THEN FALSE
        WHEN draft_sim >= 0.8 THEN FALSE
        WHEN lev_similarity(draft_text, reply_content) >= 0.8 THEN FALSE
        ELSE TRUE
    END AS draft_sent_diff
    ,text_fingerprint
    ,trace_id
    ,draft_text
    ,biz_ext
    ,is_ai_reply
    ,from_message_id
    ,send_source
    ,is_last_seg
    ,send_path
    ,draft_arm
    ,draft_candidates
    ,content_vs_control_arm
    ,rounds_in_green_run
    ,trigger_light
    ,score_is_own
    ,rounds_in_chat_round
    ,reply_content
    -- ===== P1：沉默与参与度（55-60），顺序必须与内层 SELECT / DDL 逐位一致 =====
    ,silence_sec
    ,effective_silence_sec
    ,tz
    ,night_rule_version
    ,len_ratio
    ,short_reply_streak
    -- ===== 自省信号（61-65），同样必须与内层 SELECT / DDL 逐位一致 =====
    ,app
    ,model
    ,review_verdict
    ,review_guidance
    ,review_extra
    ,pt
FROM (
    SELECT
        a.message_id
        ,a.chat_id
        ,a.sender_role
        ,a.content_type
        ,a.sub_type
        ,a.content
        ,a.transcript
        ,a.transcript_status
        ,a.sent_at
        ,a.dedup_key
        ,a.out_idem_key
        ,a.exposure_score
        ,a.awareness_score
        ,a.direct_doubt_short_circuit
        ,a.real_light
        ,a.light_src_msg_id
        ,a.green_run_id
        ,a.green_run_rounds
        ,a.yellow_trigger_id
        ,a.rounds_after_trigger
        ,a.request
        ,a.response
        ,a.level
        ,a.chat_light_status
        ,a.real_light_group_id
        ,a.level_group_id
        ,a.anchor_msg_id
        ,a.anchor_src
        -- source 只表示「谁发出去的」。probe 分支已去掉：那些行全是 reply_mode=manual 的人工回复。
        -- 人工/AI 分支看的是挂上来的回复行 d，不是本行 a。
        ,CASE
            WHEN a.sender_role = 'real_male' THEN 'user'
            WHEN a.msg_from IS NOT NULL AND a.msg_from <> 'normal_reply' THEN 'proactive'   -- 追发/舔狗/挽回
            WHEN a.send_path = 'auto-send' THEN 'auto_send'
            WHEN a.is_human = 1 THEN 'human_typed'
            WHEN d.reply_mode = 'manual' THEN 'human_typed'
            WHEN d.reply_mode = 'ai' AND a.is_ai_reply = 'true' THEN 'llm_online'           -- 线上模型直接发出
            WHEN d.reply_mode = 'ai' THEN 'llm_adopted'                                     -- 采纳了模型草稿
            WHEN d.is_ai_reply = 'true' THEN 'llm_online'
            ELSE 'unknown'                                                                  -- 原始值看 send_source，不再单列 system_fallback
        END AS source
        ,a.msg_from
        ,d.reply_mode                                               -- 来自回复行，不是本行
        ,d.reply_kind
        ,CASE
            WHEN a.is_last_seg = 'true' THEN TRUE
            WHEN a.is_last_seg = 'false' THEN FALSE
            ELSE NULL
        END AS is_last_segment
        -- 同一锚点、同一种 is_ai_reply 下，按 message_id 从 0 编号。没锚点或没有段标记则为 NULL。
        ,CASE
            WHEN a.anchor_msg_id IS NOT NULL AND a.is_last_seg IS NOT NULL
                THEN ROW_NUMBER() OVER (
                    PARTITION BY a.chat_id, a.anchor_msg_id, d.is_ai_reply
                    ORDER BY a.message_id
                ) - 1
        END AS segment_index
        -- 只对「自己是锚点、且身上挂着 AI 草稿（response）」的行。回复行这里是 NULL。
        -- draft_to_human：有人工回复指过来
        -- auto_sent：有自动发送或 isAiReply=true 指过来
        -- unknown：有回复指过来，但上面两类都不是
        -- silence：30 分钟内没有后续女主播/数字人消息（sent_at 为空也算，因为时间差比不出来）
        ,CASE
            WHEN a.anchor_msg_id IS NULL AND a.response IS NOT NULL THEN
                CASE
                    WHEN r.has_human = 1 THEN 'draft_to_human'
                    WHEN r.has_auto = 1 THEN 'auto_sent'
                    WHEN r.anchor_msg_id IS NOT NULL THEN 'unknown'
                    WHEN a.sent_ts IS NULL
                        OR a.next_host_sent_ts IS NULL
                        OR a.next_host_sent_ts - a.sent_ts > 1800 THEN 'silence'
                END
        END AS route_result
        ,ctx.context_json
        -- ① 包含判断：与原文同一句 INSTR。⚠️ 回复内容是空串时 INSTR 返回 1（实测）→ 算「包含」。
        ,INSTR(TRIM(LOWER(a.draft_text)), TRIM(LOWER(d.reply_content))) > 0 AS draft_contained
        -- ② 字符串相似度：与原文同一道 guard（草稿与回复都非空才算）。
        --    原文在两个 WHEN 里各调一遍；这里只调一次，外层按同一顺序判。
        ,CASE
            WHEN a.draft_text IS NOT NULL AND d.reply_content IS NOT NULL
                THEN str_similarity(a.draft_text, d.reply_content)
        END AS draft_sim
        ,MD5(LOWER(REGEXP_REPLACE(a.content, '[[:punct:][:space:]]', ''))) AS text_fingerprint   -- 去掉标点和空白后的正文指纹
        ,a.trace_id
        ,a.draft_text
        ,a.biz_ext
        ,d.is_ai_reply                                              -- 回复行上的标记，不是本行
        -- 与 anchor_msg_id 同一道判据：不是纯数字就留 NULL，不要 CAST 成 0
        ,CASE
            WHEN a.from_message_id RLIKE '^[0-9]+$' THEN CAST(a.from_message_id AS BIGINT)
        END AS from_message_id
        ,a.send_source
        ,a.is_last_seg
        ,a.send_path
        ,a.draft_arm
        ,a.draft_candidates
        -- 本行正文和本行草稿是否逐字相同。没有草稿时不比较。
        ,CASE
            WHEN a.anchor_msg_id IS NULL OR a.draft_text IS NULL THEN 'no_control_arm'
            WHEN a.content = a.draft_text THEN 'same'
            ELSE 'differs'
        END AS content_vs_control_arm
        ,a.rounds_in_green_run
        ,a.trigger_light
        -- 曝光分是不是打在本条消息上。没有分就是 NULL，不是 FALSE。
        ,CASE
            WHEN a.exposure_score IS NULL THEN NULL
            WHEN a.light_src_msg_id = a.message_id THEN TRUE
            ELSE FALSE
        END AS score_is_own
        ,CAST(a.rounds_in_chat_round AS INT) AS rounds_in_chat_round   -- 会话轮次
        ,d.reply_content                                            -- 指到本行的回复正文。一锚点多回复时本行会展开成多行
        -- ===== P1：沉默与参与度（物理位置 55-60，必须与 DDL 顺序逐位一致）=====
        -- 🔴 这 6 列**只在 AI 回复行（dh / female_host）上有值**，用户消息行一律 NULL。
        ,sg.silence_sec                                             -- 55 原始沉默秒数（回复末段 → 下一条用户消息；未观测 = NULL）
        ,sg.effective_silence_sec                                   -- 56 扣夜间后的有效沉默（无前缀 = NULL）
        ,CASE WHEN sg.silence_sec IS NOT NULL THEN 'America/New_York' END AS tz   -- 57 夜间规则的时区
        ,CASE WHEN sg.silence_sec IS NOT NULL THEN 'v1' END AS night_rule_version -- 58 口径版本，改规则必须递增
        ,ue.len_ratio                                               -- 59 触发消息长度 / 其前 5 条文本用户消息中位数
        ,ue.short_reply_streak                                      -- 60 触发消息所在连续短回复段的第几条（0=不短）
        -- ===== 自省信号（物理位置 61-65）=====
        -- 只在**回复行**有值（trace_id 只在回复行上）；real_male 行 / 无 run 的行一律 NULL。
        ,ra.app                                                     -- 61 客户端应用维度（agent_runs.app_source）
        ,ra.model                                                   -- 62 本轮真模型名（端点已换算；认不出的端点原样保留）
        ,re.review_verdict                                          -- 63 injected / on_track / NULL（超时与 skip 都是 NULL）
        -- 64 纠偏原文。只在 injected 行有值（实测 inject 行 100% 覆盖），pass/skip 恒 NULL。
        -- ⚠️ 文本是**模板 + 改写**（34% 重复），训练时按内容去重，否则同一句会被过度加权。
        ,re.review_guidance
        -- 65 可选 JSON。**只装有值的 key**（TO_JSON 会自动丢掉 NULL，全空时这里是 NULL 不是 '{}'）。
        -- 🔴 需求要 7 个 key，上游实际只有 4 个，其中 rubric 恒 'v1'、steer 全库从未为 true、
        --    drift 恒空串 → 真正带信息的是 **turn**。latency/version/ab 上游从未写过。
        --    别拿它当"评审细节全集"，它只是「评审轮次 + 两个恒值标记」。
        ,CASE
            WHEN re.review_turn IS NULL AND re.review_rubric IS NULL
                 AND re.review_steer IS NULL AND re.review_drift IS NULL THEN NULL
            ELSE TO_JSON(NAMED_STRUCT(
                 'turn',   re.review_turn
                ,'rubric', re.review_rubric
                ,'steer',  re.review_steer
                ,'drift',  re.review_drift))
        END AS review_extra
        ,a.pt
    FROM anchored a
    LEFT JOIN draft d
        ON a.message_id = d.anchor_msg_id          -- 回复挂到被回复的消息上
    LEFT JOIN route r
        ON a.message_id = r.anchor_msg_id          -- 这条消息作为锚点时，回复落在哪一类
    LEFT JOIN ctx
        ON ctx.chat_id = a.chat_id
        AND ctx.anchor_msg_id = a.anchor_msg_id    -- 回复行带上它所回复的那条男方消息的前文
    -- P1：两个 join 都是「(chat_id, message_id) 唯一」的小表，**不会放大行数**。
    --     若哪天改成按 anchor 聚合，务必确认唯一性，否则一锚点多回复会再乘一次。
    LEFT JOIN anchor_signal sg
        ON sg.chat_id = a.chat_id
        AND sg.message_id = a.message_id
    -- 参与度挂在**回复行**上，取的是「触发这条回复的那条用户消息」的特征：
    -- 回复行 a 的 anchor_msg_id 就是被回复的用户消息 id，所以这里 join 到 anchor_msg_id，
    -- **不是 a.message_id**。写成 a.message_id 会让所有回复行的 len_ratio / streak 恒 NULL
    -- （ue 的键是用户消息 id，两者永不相等）—— 是静默失败，不会有报错。
    LEFT JOIN user_engagement ue
        ON ue.chat_id = a.chat_id
        AND ue.message_id = a.anchor_msg_id
    -- 自省信号：两个 CTE 都已按 trace_id 压平（见 ⑩ 的注释），**不会放大行数**。
    -- 用 a.trace_id（回复行的链路 ID）关联；用户消息行 trace_id 为空 → 天然 NULL，不需要额外判据。
    LEFT JOIN review_ev re
        ON re.trace_id = a.trace_id
    LEFT JOIN review_ar ra
        ON ra.trace_id = a.trace_id
) joined
;

-- ══════════════════════════════════════════════════════════════════════════
-- 还能再省（本次**没做**，因为它会改口径，需要先拍板）
--
-- 现在这条 SQL 每天会把 `pt >= '${bizdate}'` 的所有分区**读一遍、再整分区覆写回去**。
-- 日跑时 20261010 若落在回溯起点上，等于天天重算全量（实测 19 个分区 / 5.26 GB / 2492 万行）。
-- 文件里原注释写的「静态分区覆盖：只重写当天分区」与代码**不符**（代码是动态分区），
-- 这里保留原行为，不悄悄改。
--
-- 要真的收成「多读一点、只写当天」，得先定两件事：
--   ① 写：改成 `INSERT OVERWRITE TABLE ... PARTITION (pt = '20261010')`
--      （静态分区，只覆盖当天；历史分区一个字都不动）。
--   ② 读：`pt >= '${bizdate}'` 收窄成 `pt >= 回溯起点`。但 run_break / trigger_light /
--      rounds_in_chat_round 都是**无界窗口**，从回溯起点算起会得到比现在小（甚至从 1 起）的值。
--      所以回溯起点不能随便定：
--        · 保守（不改口径）：维持 pt >= 最早分区，只改①的写入范围 —— 省的是写，不是读；
--        · 激进（改口径）：按「会话静默超 N 天即断段」定回溯窗口，写法要在窗口外层加
--          「只输出 pt = 当天」的过滤（窗口仍对全量行算，只是不回写）。
--     第二种才是真正把成本降到「1 天」的做法，但 run_break / 轮次的语义会变，
--     下游若按这些列做累计，必须先确认。
-- ══════════════════════════════════════════════════════════════════════════

-- 注：① request/response 是挂在用户行上的 AI 草稿，不是实发文本。实发是回复行的 content，
--     两者差在 draft_sent_diff（包含，或相似度 >= 0.8，视为没改）。
--   ② 段合并只认带尾标记的链（false … true）。同一锚点多行但没有尾标记，是歧义组，整组不进训练。
--     单行且没有段标记，当作一条完整回复，可以用。
--   ③ 同一个锚点的回复可能落在相邻分区，消费时按 anchor_msg_id 跨分区合并。
