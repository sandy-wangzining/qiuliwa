-- dws_pair_chat_feature_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- ══════════════════════════════════════════════════════════════════════════════
-- 会话级（pair）基础特征 01｜`dws_pair_chat_feature_df`（日更·全量·累计）节点 SQL
--
-- 调度：每天一次；参数 `${bizdate}`（yyyyMMdd）⇒ 只用来命名分区与判停更，不影响数值。
-- 🔴 先跑 `dws_pair_chat_feature_00_DDL_df.sql` 建表，再发布本 SQL。
--    INSERT OVERWRITE 按位置写入，列顺序必须与 DDL 逐列对齐。
--
-- ── 这一版的口径（2026-11-13 定，之前那版近 7 日窗口已作废）────────────────
--   会话范围：**全量**（消息表全历史 ∪ conversation_state ∪ 金币账本的男→女付费对）
--   时间口径：**累计**，起点 = `2026-07-22`（数仓消息表/轮数表/任务中心表的最早数据日）
--   为什么是累计：PRD 第六节通篇没写窗口；「最近聊天」若套 7 天窗，会把
--     「三个月没聊过」变成「从没聊过」，而这正是画像要区分的东西。
--   ⚠️ 诚实的边界：`累计` 实为「自 2026-07-22 起累计」，不是业务全生命周期 ——
--     消息表与任务中心表都从这一天开始同步，再往前没有数据可查。
--
--   六项来源（逐项对齐 PRD 第六节）：
--     ① 轮数           ← `conversation_round_daily_rt` 逐日相加（aichat-msgcenter 的
--                        `ChatRoundRule` 权威口径，**不要**自己按消息序列重算）
--     ② 最近聊天       ← `dwd_sitin_message_hi` 的 `MAX(sent_at)`
--     ③ 付费消息数     ← `user_coin_change_history_rt` 金币账本
--     ④ 回复速度       ← 🔴 `completed_anomaly_task_rt` 任务中心：
--                        `completed_at − task_created_at`，WHERE
--                        `completion_reason='COMPLETED'（人回）AND task_type='pending'`，
--                        取 p50/p90（PRD 原文「avg 被超时迟回污染」）
--     ⑤ 红黄绿         ← `conversation_state_rt.status`
--     ⑥ AI 接管        ← `conversation_state_rt.chat_mode`
--
-- ── 2026-11-13 二版修复（首版在 `sitindw_dev` 试运行后验证出来的三处问题）──
--   [F1] `chat_id` 有**两种 id 顺序**（实测 12,010,116 个 chat 里 214 个是反序，
--        如 `chat:1674032:183045` 与 `chat:183045:1674032` 并存）⇒ 同一对男女变成
--        两行、`session_key` 重复 119 个。现在**统一规范化成 `chat:{minId}:{maxId}`**
--        并按规范化键聚合，反序 chat 自动合并。⚠️ 因此本表的 `chat_id` 是**规范键**，
--        与消息表原始 `chat_id` 在 214 个反序 chat 上不同。
--   [F2] **付费丢失 30.4M 条**：首版 universe 只取「消息表 ∪ conversation_state」，
--        而金币账本里 174 万个「男→女」付费对（约 30.4M 条）从没在消息表出现过
--        （其中 116 万对其实有消息，只是方向定向失败被丢）。现在 universe 增加
--        **付费对来源**，并给「维表兜底失败」的 chat 增加**付费方向兜底**。
--   [F3] 女方可能是**数字人**（`cai_user_type='digital_human'`）：实测表内付费
--        约 33.4M 条是「男方付费给女数字人」。这类行**保留**（本表是会话事实层，
--        不做业务裁剪），但下游做**女端画像**时必须
--        `JOIN dim_user_info_df` 过滤 `cai_user_type='user'`，否则会把数字人算成女方。
-- ══════════════════════════════════════════════════════════════════════════════

WITH clock AS (
    SELECT '${bizdate}' AS et_date
)

-- ① 消息底表：全历史（自 2026-07-22）到**分区日结束**，并算出**规范化** chat_key
--   🔴 **必须有上界 `sent_at < 当日+1天 00:00`（2026-11-13 实测踩到）**：df 是**日快照**，
--      快照的内容必须严格对应「截至 pt 日 23:59:59」。没有上界时它会把「跑批那一刻」的数据
--      也算进来（实测 pt=20261112 跑了之后 `MAX(last_chat_time)` = `2026-11-13T18:00:59`，
--      34,240 个 pair 已带上 11/13 的数据）⇒ 下游 hf 再叠「当日增量」就会**重复计算**。
--   ⚠️ **不做 message_id 去重**：全历史实测 255,944,558 行 / 255,941,761 个 message_id，
--      重复 **2,797 条 = 0.0011%**。为这点误差付一次 2.56 亿行窗口排序不值得。
,msg_base AS (
    SELECT /*+ MAPJOIN(ck) */
        CONCAT('chat:'
              ,CAST(LEAST(CAST(SPLIT(x.chat_id, ':')[1] AS BIGINT)
                         ,CAST(SPLIT(x.chat_id, ':')[2] AS BIGINT)) AS STRING)
              ,':'
              ,CAST(GREATEST(CAST(SPLIT(x.chat_id, ':')[1] AS BIGINT)
                            ,CAST(SPLIT(x.chat_id, ':')[2] AS BIGINT)) AS STRING)) AS chat_key
        ,x.from_user_id
        ,x.to_user_id
        ,x.sender_role
        ,x.content_type
        ,x.strategy
        ,x.sent_at
    FROM sitindw.dwd_sitin_message_hi x
    JOIN clock ck
      ON 1 = 1
    -- 下界：`pt` 从 2026072205 起连续；上界：**pt 日结束**（不是跑批时刻）
    WHERE x.pt >= '2026072200'
      AND x.sent_at <  CAST(DATEADD(TO_DATE(ck.et_date, 'yyyyMMdd'), 1, 'dd') AS TIMESTAMP)
)

-- ② 每会话方向 + 消息量 + 最近时间（按规范化 chat_key 聚合，反序 chat 自动合并）
--   🔴 方向用 `sender_role='real_male'` 的 (from, to) 反推，不用 chat_id 里的 min/max 猜性别
--      （`chat:{小ID}:{大ID}` 只按 id 大小拼，两个位置都可能是男）。
--   ⚠️ 这样只能拿到「男方说过话」的会话；实测 1,200 万 chat 里只有 557 万（46.4%）
--      能这样定向，剩下 644 万（53.6%）靠后面的两级兜底 —— **不能省**。
,pair_agg AS (
    SELECT
        a.chat_key AS chat_id
        ,MAX(IF(a.sender_role = 'real_male', a.from_user_id, CAST(NULL AS BIGINT))) AS male_id
        ,MAX(IF(a.sender_role = 'real_male', a.to_user_id,   CAST(NULL AS BIGINT))) AS female_id
        -- 消息量：剔除 content_type=99 控制信令（Status / IncreaseChatRound / CallOrder）
        ,SUM(IF(a.content_type <> 99 AND a.sender_role = 'real_male',   1, 0)) AS msg_cnt_male
        ,SUM(IF(a.content_type <> 99 AND a.sender_role = 'female_host', 1, 0)) AS msg_cnt_female
        ,SUM(IF(a.content_type <> 99 AND a.sender_role = 'dh',          1, 0)) AS msg_cnt_dh
        ,SUM(IF(a.content_type = 1  AND a.sender_role = 'real_male',    1, 0)) AS text_msg_cnt_male
        ,SUM(IF(a.strategy = 'chase_followup', 1, 0)) AS chase_msg_cnt
        -- 最近时间：控制信令不是「聊天」，不能算进 last_chat_time
        ,MAX(IF(a.content_type <> 99, a.sent_at, CAST(NULL AS TIMESTAMP))) AS last_chat_time
        ,MAX(IF(a.sender_role = 'real_male', a.sent_at, CAST(NULL AS TIMESTAMP))) AS last_male_msg_time
        ,MAX(IF(a.sender_role IN ('female_host', 'dh'), a.sent_at, CAST(NULL AS TIMESTAMP))) AS last_female_msg_time
        ,MAX(IF(a.strategy = 'chase_followup', a.sent_at, CAST(NULL AS TIMESTAMP))) AS last_chase_time
    FROM msg_base a
    GROUP BY a.chat_key
)

-- ③ 兜底第一级：方向拿不到的 chat，从 chat_key 的两个 id + 性别维表定向
--   ⚠️ 只认 `cai_user_type='user'`：数字人 / 系统账号不是「一女」，收进女端画像会污染。
,fb_ids AS (
    SELECT DISTINCT
        pa.chat_id
        ,CAST(SPLIT(pa.chat_id, ':')[1] AS BIGINT) AS id_a
        ,CAST(SPLIT(pa.chat_id, ':')[2] AS BIGINT) AS id_b
    FROM pair_agg pa
    WHERE pa.male_id IS NULL
)

-- ④ 金币账本：男→女付费对（累计）
--   🔴 **方向实测（2026-11-13，依据比首版可靠）**：付费行的 `from_user_id` 是**付款方**、
--      `to_user_id` 是收款方，而付款方**不一定是男方** —— 首版说「from=男、反向 0 条」
--      是拿 `conversation_state`（只覆盖 505 万 AI 管理会话）比出来的**选择偏差**。
--      全量按性别维表拆开：男→女 96.3M 条 / 女→女 193,046 条 / 女→男 35 条 /
--      自付(同一人) 3.4 万条 / 维表查不到 141 万条。
--   ⇒ 本列只取「付款方性别=male 且 收款方性别=female」，其余方向**不计入**
--      （女方给别人付费不是「男方的付费消息数」）。
--   ⚠️ 不限制 `cai_user_type`：女方是数字人也照样记账（见头注释 [F3]）。
,paid_raw AS (
    SELECT /*+ MAPJOIN(ck) */
        c.from_user_id AS payer
        ,c.to_user_id  AS payee
        ,COUNT(1)          AS cnt
        ,SUM(c.coin_value) AS coin
    FROM sitindw.ods_prod_pg_dora_archat_user_coin_change_history_rt c
    JOIN clock ck
      ON 1 = 1
    WHERE c.created_at >= CAST('2026-07-22 00:00:00' AS TIMESTAMP)
      -- 🔴 上界 = **pt 日结束**，否则会把跑批那一刻的付费也算进日快照（与消息同理）
      AND c.created_at <  CAST(DATEADD(TO_DATE(ck.et_date, 'yyyyMMdd'), 1, 'dd') AS TIMESTAMP)
      AND c.type IN (
           'USER_COIN_CHANGE_TYPE_USER_MESSAGE_TEXT'
          ,'USER_COIN_CHANGE_TYPE_USER_MESSAGE_VIDEO'
          ,'USER_COIN_CHANGE_TYPE_USER_MESSAGE_AUDIO'
      )
      -- PRD 第七节：`from_user_id > 0` 才算真人消费（排除 -1 系统奖励类）
      AND c.from_user_id > 0
      AND c.to_user_id   > 0
    GROUP BY c.from_user_id, c.to_user_id
)

-- ⑤ 维表一次性取齐（兜底定向 + 付费方向校验共用，避免扫两遍维表）
,need_ids AS (
    SELECT id_a AS user_id FROM fb_ids
    UNION
    SELECT id_b FROM fb_ids
    UNION
    SELECT payer FROM paid_raw
    UNION
    SELECT payee FROM paid_raw
)

,gender_dim AS (
    SELECT /*+ MAPJOIN(i) */
        d.user_id
        ,d.gender
        ,d.cai_user_type
    FROM sitindw.dim_user_info_df d
    JOIN need_ids i
      ON d.user_id = i.user_id
    WHERE d.pt = MAX_PT('sitindw.dim_user_info_df')
      AND d.deleted_at IS NULL
      AND NOT d.pending
)

-- ⑥ 兜底第一级结果：维表定向成功的那批
,fb_dir AS (
    SELECT
        f.chat_id
        ,IF(ga.cai_user_type = 'user' AND ga.gender = 'male', f.id_a, f.id_b)  AS male_id
        ,IF(ga.cai_user_type = 'user' AND ga.gender = 'male', f.id_b, f.id_a)  AS female_id
    FROM fb_ids f
    JOIN gender_dim ga ON f.id_a = ga.user_id
    JOIN gender_dim gb ON f.id_b = gb.user_id
    WHERE ga.cai_user_type = 'user' AND gb.cai_user_type = 'user'
      AND (
            (ga.gender = 'male'   AND gb.gender = 'female')
         OR (ga.gender = 'female' AND gb.gender = 'male')
      )
)

-- ⑦ 兜底第二级：维表也定不了向的 chat（实测 69.8 万个），用**付费方向**定向
--   为什么需要这一级：这批 chat 里有 116 万个「男→女」付费对，只靠维表会整批丢掉
--   （首版就是这么丢的 30.4M 条付费）。付费行的方向 + 维表性别一起判，双重校验。
,fb_failed AS (
    SELECT f.chat_id, f.id_a, f.id_b
    FROM fb_ids f
    LEFT JOIN fb_dir d ON f.chat_id = d.chat_id
    WHERE d.chat_id IS NULL
)

-- ⑧ 付费对（男→女）—— 同时用于「填付费列」与「补 universe / 兜底定向」
,pair_paid AS (
    SELECT
        p.payer  AS male_id
        ,p.payee AS female_id
        ,p.cnt   AS paid_msg_cnt
        ,p.coin  AS paid_coin_cost
        ,CONCAT(CAST(LEAST(p.payer, p.payee) AS STRING), '_'
               ,CAST(GREATEST(p.payer, p.payee) AS STRING)) AS pair_key
    FROM paid_raw p
    JOIN gender_dim gmp ON p.payer = gmp.user_id
    JOIN gender_dim gpf ON p.payee = gpf.user_id
    WHERE gmp.gender = 'male' AND gpf.gender = 'female'
)

,fb_paid_dir AS (
    SELECT /*+ MAPJOIN(q) */
        f.chat_id
        ,q.male_id
        ,q.female_id
    FROM fb_failed f
    JOIN pair_paid q
      ON CONCAT(CAST(LEAST(f.id_a, f.id_b) AS STRING), '_'
               ,CAST(GREATEST(f.id_a, f.id_b) AS STRING)) = q.pair_key
)

-- ⑨ 消息侧能定向的会话（三路合并）
,pair_dir AS (
    SELECT pa.chat_id, pa.male_id, pa.female_id
    FROM pair_agg pa
    WHERE pa.male_id IS NOT NULL
    UNION ALL
    SELECT fb.chat_id, fb.male_id, fb.female_id
    FROM fb_dir fb
    UNION ALL
    SELECT fp.chat_id, fp.male_id, fp.female_id
    FROM fb_paid_dir fp
)

-- ⑩ 会话全集补全 A：只存在于 `conversation_state_rt`、消息表里一条都没有的 pair
--   `conversation_state` 的 `user_id` = 女方、`target_user_id` = 男方（DDL 原文注释）。
--   ⚠️ 这部分行 6 项里只有 ⑤⑥（状态）有值，其余为 0/NULL —— 它们的意义是
--      「这个女生确有这么一条会话」，不参与任何加总。
,state_pairs AS (
    SELECT
        CONCAT('chat:', CAST(LEAST(st.target_user_id, st.user_id) AS STRING), ':'
                     , CAST(GREATEST(st.target_user_id, st.user_id) AS STRING)) AS chat_id
        ,st.target_user_id AS male_id
        ,st.user_id        AS female_id
    FROM sitindw.ods_prod_pg_dora_archat_conversation_state_rt st
    GROUP BY st.target_user_id, st.user_id
)

,state_only AS (
    SELECT /*+ MAPJOIN(d) */
        sp.chat_id
        ,sp.male_id
        ,sp.female_id
    FROM state_pairs sp
    LEFT JOIN (SELECT DISTINCT pa.chat_id FROM pair_dir pa) d
      ON sp.chat_id = d.chat_id
    WHERE d.chat_id IS NULL
)

-- ⑪ 会话全集补全 B：只在金币账本里出现的男女对（消息表与 state 都没有）
--   实测这种 pair 有 57.5 万个，若不补进来，它们的付费会被整批丢掉。
,paid_only AS (
    SELECT /*+ MAPJOIN(d) */
        CONCAT('chat:', CAST(LEAST(q.male_id, q.female_id) AS STRING), ':'
                     , CAST(GREATEST(q.male_id, q.female_id) AS STRING)) AS chat_id
        ,q.male_id
        ,q.female_id
    FROM pair_paid q
    LEFT JOIN (SELECT DISTINCT pa.chat_id FROM pair_dir pa) d
      ON CONCAT('chat:', CAST(LEAST(q.male_id, q.female_id) AS STRING), ':'
                      , CAST(GREATEST(q.male_id, q.female_id) AS STRING)) = d.chat_id
    LEFT JOIN (SELECT DISTINCT sp.chat_id FROM state_pairs sp) s
      ON CONCAT('chat:', CAST(LEAST(q.male_id, q.female_id) AS STRING), ':'
                      , CAST(GREATEST(q.male_id, q.female_id) AS STRING)) = s.chat_id
    WHERE d.chat_id IS NULL
      AND s.chat_id IS NULL
)

,universe AS (
    SELECT pd.chat_id, pd.male_id, pd.female_id FROM pair_dir pd
    UNION ALL
    SELECT so.chat_id, so.male_id, so.female_id FROM state_only so
    UNION ALL
    SELECT po.chat_id, po.male_id, po.female_id FROM paid_only po
)

-- ⑫ 轮数（累计：7-22 起逐日相加，**不是**取最后一行 —— 日值是增量不是累计值）
--   ⚠️ `chat_max_date` 是停更护栏的信号，顺手在同一个聚合里取到，**不额外扫一遍日表**。
,pair_round AS (
    SELECT /*+ MAPJOIN(ck) */
        CONCAT('chat:', CAST(LEAST(CAST(SPLIT(rd.chat_id, ':')[1] AS BIGINT)
                                  ,CAST(SPLIT(rd.chat_id, ':')[2] AS BIGINT)) AS STRING)
                     ,':'
                     ,CAST(GREATEST(CAST(SPLIT(rd.chat_id, ':')[1] AS BIGINT)
                                   ,CAST(SPLIT(rd.chat_id, ':')[2] AS BIGINT)) AS STRING)) AS chat_id
        ,SUM(rd.rounds) AS chat_round_cnt
        ,COUNT(1)       AS round_active_days
        ,MAX(TO_CHAR(rd.stat_date, 'yyyyMMdd')) AS chat_max_date
    FROM sitindw.ods_prod_pg_aichat_message_center_conversation_round_daily_rt rd
    JOIN clock ck
      ON 1 = 1
    -- `stat_date` 本身就是美东日历日 ⇒ 直接和字符串比，不要再做时区换算
    WHERE TO_CHAR(rd.stat_date, 'yyyyMMdd') >= '20260722'
      AND TO_CHAR(rd.stat_date, 'yyyyMMdd') <= ck.et_date
    GROUP BY CONCAT('chat:', CAST(LEAST(CAST(SPLIT(rd.chat_id, ':')[1] AS BIGINT)
                                     ,CAST(SPLIT(rd.chat_id, ':')[2] AS BIGINT)) AS STRING)
                          ,':'
                          ,CAST(GREATEST(CAST(SPLIT(rd.chat_id, ':')[1] AS BIGINT)
                                        ,CAST(SPLIT(rd.chat_id, ':')[2] AS BIGINT)) AS STRING))
)

-- ⑬ 回复速度（PRD 第六节指定：任务中心口径）
--   `user_id` = 女方、`target_user_id` = 男方（实测 1,398,403 / 1,408,306 = 99.3% 能与
--   conversation_state 的方向对上，反向 **0** 条 ⇒ 方向确证）。
--   ⚠️ 必须剔掉 `completed_at < task_created_at` 的行（实测 91 条，最负 -3,590 秒，
--      是补偿/改时间留下的脏行），否则 p50 不受影响但 avg 会被拉低。
--   ⚠️ 最大耗时 9,128,745 秒（≈105 天）是真存在的历史长尾 ⇒ PRD 才要求用 p50/p90。
,pair_task AS (
    SELECT /*+ MAPJOIN(ck) */
        t.user_id        AS female_id
        ,t.target_user_id AS male_id
        ,COUNT(1)             AS reply_task_cnt
        ,AVG(DATEDIFF(t.completed_at, t.task_created_at, 'ss')) AS reply_speed_avg_sec
        ,PERCENTILE(CAST(DATEDIFF(t.completed_at, t.task_created_at, 'ss') AS BIGINT), 0.5) AS reply_speed_p50_sec
        ,PERCENTILE(CAST(DATEDIFF(t.completed_at, t.task_created_at, 'ss') AS BIGINT), 0.9) AS reply_speed_p90_sec
    FROM sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt t
    JOIN clock ck
      ON 1 = 1
    WHERE t.task_type = 'pending'
      AND t.completion_reason = 'COMPLETED'
      AND t.user_id        > 0
      AND t.target_user_id > 0
      AND DATEDIFF(t.completed_at, t.task_created_at, 'ss') >= 0
      -- 🔴 上界 = **pt 日结束**（与消息、付费同一条日快照纪律）
      AND t.completed_at < CAST(DATEADD(TO_DATE(ck.et_date, 'yyyyMMdd'), 1, 'dd') AS TIMESTAMP)
    GROUP BY t.user_id, t.target_user_id
)

-- ⑭ 会话状态 / AI 接管（当前态镜像：本身没有历史回溯能力，所以「累计」对它无意义）
--   一个 (男,女) 可能有多条 conversation：取「最严」RED > YELLOW > GREEN；任一 MY_PICKS ⇒ MY_PICKS。
,pair_state AS (
    SELECT
        st.target_user_id AS male_id
        ,st.user_id       AS female_id
        ,MAX(CASE WHEN st.status = 'RED'    THEN 3
                  WHEN st.status = 'YELLOW' THEN 2
                  WHEN st.status = 'GREEN'  THEN 1
                  ELSE 0 END) AS risk_rank
        ,MAX(IF(st.chat_mode = 'MY_PICKS', 1, 0))                AS any_my_picks
        ,MAX(IF(st.auto_reply_paused    = TRUE, 1, 0))           AS any_auto_paused
        ,MAX(IF(st.earnings_paused      = TRUE, 1, 0))           AS any_earnings_paused
        ,MAX(IF(st.distribution_stopped = TRUE, 1, 0))           AS any_dist_stopped
        ,MAX(st.updated_at)                                      AS conv_updated_at
    FROM sitindw.ods_prod_pg_dora_archat_conversation_state_rt st
    GROUP BY st.target_user_id, st.user_id
)

INSERT OVERWRITE TABLE dws_pair_chat_feature_df PARTITION (pt)
SELECT /*+ MAPJOIN(c) */
    -- ── 身份 ───────────────────────────────────────────────────────────
    u.male_id
    ,u.female_id
    ,CONCAT(CAST(LEAST(u.male_id, u.female_id) AS STRING), '_'
           ,CAST(GREATEST(u.male_id, u.female_id) AS STRING)) AS session_key
    ,u.chat_id

    -- ── ① 轮数 ─────────────────────────────────────────────────────────
    -- 🔴 停更护栏：轮数源表一旦不写，输出 **NULL 而不是 0**。
    --    0 是合法业务值（大量 pair 真是 0 轮），NULL 才是「这列没数据」的诚实信号；
    --    下游 SUM/COUNT 会自然漏掉 NULL ⇒ 看得见。MaxCompute 没有 ASSERT_TRUE、
    --    `1/0` 也只返回 NULL，纯 SQL 无法条件性抛错，所以只能这样结构性表达。
    -- ⚠️ 容差 1 天：日表按美东日推进，新的一天要有第一条文本消息才出行。
    -- 🔴 两行判据必须完全一致（改一处必须改另一处；MaxCompute 不许在 SELECT 里定义变量）。
    ,IF(MAX(pr.chat_max_date) OVER ()
            >= TO_CHAR(DATEADD(TO_DATE(c.et_date, 'yyyyMMdd'), -1, 'dd'), 'yyyyMMdd')
        ,COALESCE(pr.chat_round_cnt, 0), CAST(NULL AS BIGINT))    AS chat_round_cnt
    ,IF(MAX(pr.chat_max_date) OVER ()
            >= TO_CHAR(DATEADD(TO_DATE(c.et_date, 'yyyyMMdd'), -1, 'dd'), 'yyyyMMdd')
        ,COALESCE(pr.round_active_days, 0), CAST(NULL AS BIGINT)) AS round_active_days

    -- ── ①b 消息量 ──────────────────────────────────────────────────────
    ,COALESCE(pa.msg_cnt_male, 0)       AS msg_cnt_male
    ,COALESCE(pa.msg_cnt_female, 0)     AS msg_cnt_female
    ,COALESCE(pa.msg_cnt_dh, 0)         AS msg_cnt_dh
    ,COALESCE(pa.text_msg_cnt_male, 0)  AS text_msg_cnt_male

    -- ── ② 最近聊天 ─────────────────────────────────────────────────────
    ,pa.last_chat_time
    ,pa.last_male_msg_time
    ,pa.last_female_msg_time

    -- ── ③ 追发 ─────────────────────────────────────────────────────────
    ,COALESCE(pa.chase_msg_cnt, 0)      AS chase_msg_cnt
    ,pa.last_chase_time

    -- ── ④ 回复速度（任务中心口径）──────────────────────────────────────
    -- ⚠️ 没有任务时给 NULL 而不是 0：0 秒 =「秒回」，与「没回过」是两件事
    ,COALESCE(pt.reply_task_cnt, 0)     AS reply_task_cnt
    ,pt.reply_speed_avg_sec
    ,pt.reply_speed_p50_sec
    ,pt.reply_speed_p90_sec

    -- ── ⑤ 付费消息 ─────────────────────────────────────────────────────
    ,COALESCE(pp.paid_msg_cnt, 0)       AS paid_msg_cnt
    ,COALESCE(pp.paid_coin_cost, 0)     AS paid_coin_cost

    -- ── ⑥ 会话状态 / AI 接管 ───────────────────────────────────────────
    -- NULL = 该 pair 不在 conversation_state 覆盖范围，**不等于 GREEN**，别 COALESCE
    ,CASE ps.risk_rank WHEN 3 THEN 'RED'
                       WHEN 2 THEN 'YELLOW'
                       WHEN 1 THEN 'GREEN'
                       ELSE NULL END   AS risk_status
    ,IF(ps.any_my_picks = 1, 'MY_PICKS', IF(ps.any_my_picks = 0, 'AI_MANAGED', CAST(NULL AS STRING))) AS chat_mode
    ,IF(ps.any_auto_paused      = 1, TRUE, IF(ps.any_auto_paused      = 0, FALSE, CAST(NULL AS BOOLEAN))) AS auto_reply_paused
    ,IF(ps.any_earnings_paused  = 1, TRUE, IF(ps.any_earnings_paused  = 0, FALSE, CAST(NULL AS BOOLEAN))) AS earnings_paused
    ,IF(ps.any_dist_stopped     = 1, TRUE, IF(ps.any_dist_stopped     = 0, FALSE, CAST(NULL AS BOOLEAN))) AS distribution_stopped
    ,ps.conv_updated_at

    -- ── 分区 ───────────────────────────────────────────────────────────
    ,c.et_date AS pt
FROM universe u
LEFT JOIN pair_agg   pa  ON u.chat_id   = pa.chat_id
LEFT JOIN pair_round pr  ON u.chat_id   = pr.chat_id
LEFT JOIN pair_task  pt  ON u.female_id = pt.female_id AND u.male_id = pt.male_id
LEFT JOIN pair_paid  pp  ON u.male_id   = pp.male_id   AND u.female_id = pp.female_id
LEFT JOIN pair_state ps  ON u.male_id   = ps.male_id   AND u.female_id = ps.female_id
JOIN clock c
  ON 1 = 1
;
