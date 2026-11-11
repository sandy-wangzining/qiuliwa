-- dws_female_feature_df
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
-- 女端用户画像  dws_female_feature_df
-- 版本：v2  编制 2026-10-26  节点 node_id=10000552006
-- 2026-11-04 融合 profile 欢迎度，改为天级覆盖 pt='${bizdate}'
--********************************************************************--
-- 欢迎度口径与 dw_work/profile_welcome_7d.sql 相同：
--   右滑指数 = (划卡点击人·天 + 50 * 右滑率先验) / (划卡曝光人·天 + 50)
--   招呼指数 = (列表点击人·天 + 50 * 招呼率先验) / (列表曝光人·天 + 50)
--   profile 欢迎度 = 0.5 * 右滑指数 + 0.5 * 招呼指数
-- 窗口是含 ${bizdate} 在内往前 7 个美东日。埋点 pt 已是美东小时。
--
-- 天级：节点时区 America/Los_Angeles，建议 cron 0 30 2 * * ?
-- 调度参数必须写成 bizdate=$[yyyymmdd-1]。
-- $[yyyymmdd] 是这次定时时间的美西日期，减 1 天后才是要覆盖的分区。
-- 美西 2026-11-05 02:30 触发时，bizdate=20261104。
-- 现有小时节点配的是 $[yyyymmdd]（当天）。换成日调度后把小时调度停掉，
-- 否则这 7 天埋点每小时重扫一遍。
--
-- 新列加在物理末尾（现在最后一列是 avg_reply_interval_sec）。下面只作说明，本文件不执行：
-- ALTER TABLE sitindw.dws_female_feature_df ADD COLUMNS (
--     card_show_pd    BIGINT COMMENT '近7个美东日划卡曝光人·天',
--     card_click_pd   BIGINT COMMENT '近7个美东日划卡点击人·天',
--     list_show_pd    BIGINT COMMENT '近7个美东日列表曝光人·天',
--     list_click_pd   BIGINT COMMENT '近7个美东日列表点击人·天',
--     card_prior      DOUBLE COMMENT '右滑率先验，全体女端共用',
--     list_prior      DOUBLE COMMENT '招呼率先验，全体女端共用',
--     swipe_index     DOUBLE COMMENT '右滑指数',
--     greet_index     DOUBLE COMMENT '招呼指数',
--     profile_welcome DOUBLE COMMENT '0.5*右滑指数+0.5*招呼指数'
-- );
--
-- 本次只改「消息类指标」这一段（原 task / male_send_msg_detail /
-- raw_female_manule_msg_detail / female_manual_reply_msg_detail /
-- msg_relat_detail / female_reply_msg_feature 共 6 个 CTE）
-- 前面 female_profile / msg_base / numbered / female_active_feature **原样未动**。
--
-- 【口径】recieve_msg_cnt = 近 7 天女端收到的 黄/红/探针/社交 消息数
--         replied_msg_cnt = 上述消息中「已回复」的条数（同一 message_id 多次回复算 1）
--         🔴 **已回复的判据（用户 2026-10-26 定）**：
--            已回复 = 文字回复 / 红黄回复 / 探针回复 三者之一
--            未回复 = **探针任务超时未处理** —— 即使她后来打了字，也算未回复
--            （block 用户同样算未回复，但数仓无 user_block 表，**本版未实现**，见文末遗留）
--         该口径下回复率含义 = 「她没让探针超时的比例」，**不是**「她回没回消息」
--
-- 【修正清单】（每条都有 2026-10-26 实测依据）
--  FIX-1 🔴 删掉回复侧 `coalesce(t.status,'') <> 'GREEN'`
--        探针 86% 是 GREEN，原写法把它们全丢了：一周 92,423 条；
--        回复率 66.3% 被算成 26.0%（少 40 个百分点）
--  FIX-2 🔴 删掉 `chat_mode = 'MY_PICKS'`
--        ① 不在本口径内；② 归档表**没有 chat_mode 列** ⇒ 任务归档后同一条消息
--        不再被认出，同一个 pt 每小时重算会往下掉数
--        【实证 1】用户报「6 次只查到 5 次」
--        【实证 2】2026-10-26 17:00 用户报 9202144 的 recieve_msg_cnt 从 10 掉到 9，
--          实测定位：消息 107952712141775936（男方 2026-10-25 17:25:32 发给 9202144）
--          对应 task 44808440（pending + GREEN），美东 2026-10-26 05:15:42
--          （= 北京 17:15:42）以 DISCARD_STALE_NO_SUGGESTIONS 归档。
--          归档前它在活动表，因 chat_mode='MY_PICKS' 被计入（10）；
--          归档后 pending+GREEN 不满足归档分支条件、且 chat_mode 无从判断 ⇒ 掉出（9）。
--          ⇒ 只要任务以「pending + GREEN」形态归档，这条消息就会从计数里消失。
--            这不是偶发，是所有 MY_PICKS 绿灯任务的必经路径。
--  FIX-3 🔴 回复侧**不加** `biz_ext.isAiReply` 过滤
--        report-reply 里 isAiReply=true 占 39.4%（159,632/404,936），
--        它表示「任务回复走自动化发送」的**正常路径**，不是「AI 代聊」，不能排除
--  FIX-4 🟡 归档表补 task_created_at 上下界（原逻辑无任何时间谓词，每小时全扫 4,300 万行）
--  FIX-5 🟡 消息表补 pt 上界（原逻辑只有 `>=`，会吃进 bizdate 之后的分区）
--  FIX-6 🟡 男/女两侧消息合并成**一次**扫描（原逻辑扫两遍，单表 14.9GB）
--  FIX-7 🟡 窗口 8 天 → 真 7 天（原 `pt >= bizdate-7` 含当天实际是 8 天）
--  FIX-8 🆕 社交（social_auth）按**任务数**计入：独立算，不混进消息表
--        实测 1 个 social_auth 任务 ≡ 1 条男方 freeExchangeRequest 卡片（689/689 一一对应），
--        故「任务数」与「消息数」数值等价；且该类任务两列关联键 100% 为空，只能用任务表算
--  FIX-9 🟡 轮次特征（msg_base）换源：`ods_prod_pg_aichat_message_center_public_rt` → `dwd_sitin_message_hi`
--        原写法在**非分区表**上用 `TO_CHAR(sent_at,...)` 过滤 ⇒ 无法分区裁剪，
--        为取 4 天 390 万行（占全表 1.8%）每次全表扫 2.2 亿行 / 16.7GB。
--        换成分区表后按 pt 裁剪，约 1GB 量级（≈16 倍）。
--        ⚠️ pt = created_at 小时、窗口按 sent_at，实测最大差 3.05 天（恒 >= 0）
--           ⇒ 下界不放宽、上界放宽 3 天（详见 ② 的注释）
--        ⚠️ 同时删掉 `recalled = FALSE`：该列全历史 0 个 TRUE、0 个 NULL（空操作）
--
-- 【实测对账】本文件**整段已真实跑通**（2026-10-26，把 insert 换成 select 计数验证）：
--   窗口 pt∈[20261020,20261026]（7 天），bizdate=20261026
--   女端用户总数 970,773；其中有消息的 1,563
--   recieve_msg_cnt 合计 189,610（黄红探针 189,437 + 社交 173）
--   replied_msg_cnt 合计  32,216（新口径：探针超时算未回复）
--   ├ 旧口径（有回复即算）122,185 → 回复率 64.50%
--   └ 新口径           32,216 → 回复率 17.01%（扣掉探针超时但那 89,969 条）
--   探针超时构成（口径内 189,437 条消息）：97,562 挂 probe 且超时
--     ├ 92.2%（89,957）她其实打了字 ← 新口径下全部算未回复
--     ├ 7.8%（7,593）完全没回
--     └ 0.01%（12）发了语音/自拍但已超时
--   单用户 9202144：recieve 9 / replied 5（新旧口径**都是 5** —— 他那 5 条回复的消息都没探针超时）
--   探针拆分实测（口径内 189,437 条）：挂 probe 任务 153,748
--     ├ probe_timeout_cnt 97,564（超时 → 算未回复）
--     └ probe_done_cnt    56,184（未超时 → 可算已回复）
--     恒等式 97,564 + 56,184 = 153,748 ✅；其余 35,689 条未挂探针任务
--   ⚠️ 与"裸指标"版（走全量用户，recieve 187,355 / 1,952 人）差 457 条 / 389 人，
--      原因是本 ETL 以 female_profile（cai_user_type='user' 且未注销）为准做的 LEFT JOIN，
--      不在画像池里的用户被正确排除 —— 这是原有设计，不是丢数。
--   ⚠️ 96.9 万女端里只有 1,563 人有消息 ⇒ 其余落 NULL（见下方遗留 ①）
--
-- 【已知遗留，需业务拍板，本版未擅自改】
--   ① 没收到任何消息的女端：落 NULL（沿用现行为）。改 0 会影响下游求和/取均值。
--   ② avg_reply_interval_sec 跨天回复会把均值拉爆（实测单人 42,618 秒 ≈ 11.8 小时）。
--      如要封顶，见文末注释掉的 MAX_REPLY_INTERVAL_SEC 写法。
--   ③ chat_round_cnt 等活跃特征的窗口是「当天+过去3天」（msg_base），
--      与本段「近7天」不一致 —— 本次**未动**，避免改动其他 6 个列的口径。
--********************************************************************--

-- 成本提示：本语句全表扫一列多的 15.8GB，项目 CostLimit 可能拦。
-- 需提额时在语句最前面加（只对当前会话生效，`scripts/query_odps.py` 不放行 SET，得人工执行）：
--   SET odps.sql.metering.value.max=150;

-- ① 女端用户池（画像字段，供最后输出；同时充当「只保留女端用户」的过滤集）
WITH female_profile as (
    SELECT
        user_id                          -- 用户ID（= ES 文档 _id）
        ,longitude                       -- 经度
        ,latitude                        -- 纬度
        ,video_ring_exposure_count       -- 近7日恋爱铃被曝光次数（女端）
        ,video_ring_click_count          -- 近7日恋爱铃被点击次数（女端）
        ,video_ring_ctr                  -- 近7日恋爱铃CTR（女端）
        ,video_connect_recieve_cnt       -- 近7日收到视频来电次数（女端）
        ,video_connect_succ_cnt          -- 近7日视频通话（接通）次数（女端）
        ,video_connect_call_duration     -- 近7日视频通话总时长（秒）（女端）
        ,avg_video_connect_call_duration -- 近7日平均视频通话总时长（秒）（女端）
        ,last_visit_time                 -- 最近访问时间，美东
        ,last_visit_date                 -- 末次活跃日期，美东
    FROM sitindw.dws_user_profile_df
    WHERE pt = MAX_PT('sitindw.dws_user_profile_df')
    AND gender = 'female'
    AND cai_user_type = 'user'      -- ← 关键，只加 gender 不够：不加会混入数字人/机器账号
    AND deleted_at IS NULL          -- 视需求；去掉则含 23 万已注销女号
)


-- ② 只留「参与轮次判定」的两侧消息：真人女 + 男真人，并打上 side 标记
--    🔄 2026-10-26 换源：`ods_..._public_rt` → `dwd_sitin_message_hi`
--       原因：ods 是**非分区表**（221,415,341 行 / 16.7GB），原写法
--       `TO_CHAR(sent_at,...)` 是函数过滤、**无法分区裁剪** ⇒ 为了取 4 天 390 万行
--       （占全表 1.8%）每次都要全表扫 2.2 亿行。
--       dwd 按美东小时分区（14.9GB / 2,161 分区 ≈ 6.9MB/分区），分区裁剪后约 1GB 量级。
--    ⚠️ pt = **created_at** 的美东小时，而业务窗口按 **sent_at**，两者不等（实测 4 天窗口
--       3,919,510 行：不同日 3,150 行 0.08%、不同小时 4,010 行 0.10%，最大差 3.05 天）。
--       实测延迟分布（created_at - sent_at，**恒 >= 0、无负数**）：
--         同秒 86.5% / 1 分钟内 13.5% / 1 小时内 0.015% / 1 小时~1 天 0.062%
--         / 1~3 天 0.035% / >3 天 0.0001%（4 行）
--       ⇒ 下界不需要放宽（created_at >= sent_at ⇒ pt >= bizdate-3 已覆盖）
--       ⇒ 上界必须放宽 3 天，否则**回刷历史分区**时会漏掉「晚入库、pt 落在 bizdate 之后」的消息
--         （日常跑 bizdate=当天时未来分区不存在，此放宽不产生额外扫描）
--       ⇒ 真正的业务窗口仍由 sent_at 精确卡，pt 只负责圈分区
,msg_base AS (
    -- dh / unknown 一律不进入序列（用户口径：女端只算真人女）——
    -- 所以夹在中间的一条 dh 消息既不算「女方发言」，也不会把一次回复切成两段。
    SELECT
        chat_id
        ,from_user_id
        ,to_user_id
        ,message_id                  -- 参与定序：sent_at 同秒时用它保证顺序确定
        ,sent_at
        ,CASE
            WHEN sender_role = 'female_host' THEN 'F'
            WHEN sender_role = 'real_male' THEN 'M'
            ELSE NULL                -- 其余角色（dh / unknown…）side 为 NULL，不进序列
        END AS side
    FROM sitindw.dwd_sitin_message_hi
    -- pt 只圈分区（可用裁剪）：下界 = 业务下界，上界 = 业务上界 +3 天兜 created_at 延迟
    WHERE pt >= TO_CHAR(date_sub(to_date('${bizdate}', 'yyyyMMdd'), 3), 'yyyyMMdd00')
        AND pt <= CONCAT(TO_CHAR(date_add(to_date('${bizdate}', 'yyyyMMdd'), 3), 'yyyyMMdd'), '23')
        -- 真正的业务窗口（美东业务日，bizdate-3 ~ bizdate）
        AND TO_CHAR(sent_at, 'yyyyMMdd', 'America/New_York')
                >= TO_CHAR(date_sub(to_date('${bizdate}', 'yyyyMMdd'), 3), 'yyyyMMdd')
        AND TO_CHAR(sent_at, 'yyyyMMdd', 'America/New_York')
                <= TO_CHAR(date_add(to_date('${bizdate}', 'yyyyMMdd'), 0), 'yyyyMMdd')
)

-- ③ 会话内切「发言段」：同侧连续消息共享一个段号 run_seq（首段 = 0）
--    run_seq 的含义 = 「本次发言**被对方接上了**」的次数，等价于「有效被回复的轮数」：
--      · 下一条消息换边（F→M 或 M→F）⇒ 本段被回复，计数 +1
--      · 下一条同边（F→F / M→M）或本段是会话最后一段 ⇒ 不加
--    例：F1,F2,M1 → 只有 F 段后面紧跟 M 段，故该 F 段 run_seq = 1，M 段 = 0（末尾无下一条）
--        F1,M1,F2,M2 → 2 轮；F1,F2（男方没回）→ 0 轮
,numbered AS (
    SELECT
        chat_id
        ,from_user_id
        ,to_user_id
        ,max(run_seq) run_seq -- 该会话的「轮数」= 段号的最大值（段号从 0 起，故 max 即被回复段数）
    FROM
        (
            SELECT
                chat_id
                ,from_user_id
                ,to_user_id
                ,side
                -- 前缀和：遇到「换边」（next_side 存在且与 side 不同）就 +1，同边或末尾 +0。
                -- ⚠️ `next_side IS NULL`（本段是最后一条）也 +0 —— 末尾那段没人回，不算一轮。
                ,SUM(CASE WHEN next_side IS NULL OR next_side = side THEN 0 ELSE 1 END)
                    OVER (
                        PARTITION BY chat_id
                        ORDER BY sent_at, message_id            -- 同秒用 message_id 定序，保证确定性
                        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                ) AS run_seq -- 有效被回复的轮数
            FROM
                (
                    SELECT
                        chat_id
                        ,from_user_id
                        ,to_user_id
                        ,side
                        ,message_id
                        ,sent_at
                        ,LEAD(side) OVER (PARTITION BY chat_id ORDER BY sent_at, message_id) AS next_side -- 下一条消息的角色
                    FROM msg_base
                ) t

                inner join

                female_profile
                on t.from_user_id = female_profile.user_id -- 只看女端用户：非女端发出的消息整条丢弃
        ) u
    GROUP BY
        chat_id
        ,from_user_id
        ,to_user_id
)

-- ④ 女端活跃特征 + 排名分位值
,female_active_feature as (
    select
        female_user_id
        ,chat_round_cnt
        ,chat_uv
        ,reply_uv
        ,reply_rate -- 被回复率（见上方口径 ⑥）
        ,reply_10_rounds_uv
        ,reply_50_rounds_uv
        -- ↓ 排名分位值（0~1 的比例，**越小越靠前**）。放在这一层算：子查询已按
        --    female_user_id 聚合，窗口函数跑在**全量女端用户**上；最外层再 `LIMIT 100`
        --    也不影响它（窗口函数先算完、再截断）。⚠️ 反过来「先 LIMIT 再算」= 分母被砍 = 全错。
        -- 公式 = `percent_rank() over (order by reply_rate desc)`
        --        = 「严格比你强的人」/ (参与排名人数 - 1)
        --        ≈ 「你排在『前 X%』」的百分位（X = 该值 × 100）；**0 = 最顶**。
        --    并列者拿**同一个**值；实测 20261012（n=5,966）：reply_rate=1.0（675 人并列）
        --    → 0.0；reply_rate=0（3,066 人并列）→ 0.4862，取值区间 ≈ [0, 0.486]。
        ,percent_rank() over (order by reply_rate desc) as reply_rate_percentile
    from
        (
            -- 先按女端用户聚合出「窗口内」的会话级特征（窗口函数必须在这一层之后跑）
            SELECT
                from_user_id AS female_user_id
                ,sum(run_seq) AS chat_round_cnt -- 总对话轮数（该用户所有会话的轮数之和）
                ,count(distinct chat_id) AS chat_uv -- 总对话人数 = 窗口内聊过天的会话数
                ,count(distinct if(run_seq>0,chat_id,null)) AS reply_uv -- 有效回复人数 = 至少被回复过 1 轮的会话数
                -- 被回复率 = 有效回复会话数 / 全部会话数（分母至少 1，不会除零：本层来自 numbered，聊天才有行）
                ,count(distinct if(run_seq>0,chat_id,null)) / count(distinct chat_id) AS reply_rate

                ,count(distinct if(run_seq>=10,chat_id,null)) AS reply_10_rounds_uv -- 回复10轮以上pair数
                ,count(distinct if(run_seq>=50,chat_id,null)) AS reply_50_rounds_uv -- 回复50轮以上pair数
            FROM numbered
            GROUP BY
                from_user_id
        ) female_active_detail
)

--********************************************************************--
-- 以下⑤~⑫ = 本次改造段（替换原 task / male_send_msg_detail /
--             raw_female_manule_msg_detail / female_manual_reply_msg_detail /
--             msg_relat_detail / female_reply_msg_feature）
--********************************************************************--

-- ⑤ 任务集合：黄/红 pending + probe，活动表与归档表拼一起
--    ⚠️ 两张表**互斥**（任务完成是「移动」不是复制，task_id 交集恒为 0）⇒ 只能 UNION ALL
--    ⚠️ 时间界只用来圈数据（-9 天兜时区边界），**真正的 7 天窗口由 ⑦ 的消息侧决定**
, task_scope AS (
    SELECT
        bigint(msgcenter_message_id) AS male_msg_id
        ,task_type
        ,status
        ,CAST(NULL AS STRING) AS completion_reason     -- 活动表：任务还没归档，没有完成原因
    FROM sitindw.ods_prod_pg_dora_archat_anomaly_task_rt
    WHERE msgcenter_message_id IS NOT NULL
      AND created_at >= CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -9, 'dd') AS TIMESTAMP)
      AND created_at <  CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'),  1, 'dd') AS TIMESTAMP)
      AND ( (task_type = 'pending' AND status IN ('YELLOW','RED'))
         OR task_type = 'probe' )

    UNION ALL

    SELECT
        bigint(msgcenter_message_id)
        ,task_type
        ,status
        ,completion_reason                             -- 归档表：TIMEOUT 才代表探针超时
    FROM sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt
    WHERE msgcenter_message_id IS NOT NULL
      AND task_created_at >= CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -9, 'dd') AS TIMESTAMP)
      AND task_created_at <  CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'),  1, 'dd') AS TIMESTAMP)
      AND ( (task_type = 'pending' AND status IN ('YELLOW','RED'))
         OR task_type = 'probe' )
)

-- ⑤-b 任务标记聚合到「消息」级（一条男方消息可同时挂 pending + probe，不能按任务行计数）
--    probe_timeout = 1 ⟺ 该消息的 probe 任务以 TIMEOUT 归档
--    ⚠️ 只有归档表才有 completion_reason；活动表的 probe 尚未超时（探针超时会立刻归档，
--       见 knowledge/tables/ods_prod_pg_dora_archat_completed_anomaly_task_rt.md「TIMEOUT」）
--    实测 probe 归档原因分布（近 7 天 174,343 个）：TIMEOUT 109,582 / AUTO_SENT 30,381
--          / ESCALATED 22,649 / COMPLETED 11,928 / TRANSFERRED_TO_MY_PICKS 15 / USER_DELETED 8
, task_flag AS (
    SELECT
        male_msg_id
        ,MAX(CASE WHEN task_type = 'probe' THEN 1 ELSE 0 END) AS probe_task
        ,MAX(CASE WHEN task_type = 'probe' AND completion_reason = 'TIMEOUT'
                  THEN 1 ELSE 0 END)                          AS probe_timeout
    FROM task_scope
    GROUP BY male_msg_id
)

-- ⑥ 消息：**一次**扫描同时取出「男方入站消息」和「她的任务回复」
--    · 男方侧：real_male，剔除 Status / av_call / IncreaseChatRound 三种信令
--    · 女方侧：female_host + dh，只要 source_tag='report-reply' 且带 fromMessageId
--    · 窗口：pt ∈ [bizdate-6 00时, bizdate 23时] = 美东 7 天（含当天）
--    ⚠️ 不加 isAiReply 过滤（FIX-3）：report-reply 的 39.4% 是 isAiReply=true，那是正常路径
, msg_scan AS (
    SELECT
        message_id
        ,chat_id
        ,from_user_id
        ,to_user_id
        ,sender_role
        ,sent_at
        ,source_tag
        ,GET_JSON_OBJECT(biz_ext, '$.fromMessageId') AS reply_to_msg_id
    FROM sitindw.dwd_sitin_message_hi
    WHERE pt >= TO_CHAR(date_sub(to_date('${bizdate}', 'yyyyMMdd'), 6), 'yyyyMMdd00')
      AND pt <= CONCAT('${bizdate}', '23')
      AND recalled = false
      AND (
            ( sender_role = 'real_male'
              AND COALESCE(sub_type, '') NOT IN ('Status', 'av_call', 'IncreaseChatRound') )
         OR ( sender_role IN ('female_host', 'dh')
              AND source_tag = 'report-reply'
              AND GET_JSON_OBJECT(biz_ext, '$.fromMessageId') IS NOT NULL )
          )
)

-- ⑦ 口径内男方消息：按 **message_id** 去重
--    ⚠️ 一条男方消息可同时挂 pending + probe 两个任务（实测 1~2 个），
--       所以必须按 message_id 聚合，不能按 (message_id, task_id) 计数
, male_recv AS (
    SELECT
        m.message_id  AS male_msg_id
        ,m.to_user_id AS female_uid
        ,MAX(m.chat_id) AS chat_id
        ,MAX(m.sent_at) AS sent_at
        ,MAX(f.probe_task)    AS probe_task      -- 1 = 该消息挂过探针任务
        ,MAX(f.probe_timeout) AS probe_timeout   -- 1 = 探针任务超时
    FROM msg_scan m
    JOIN task_flag f
      ON f.male_msg_id = m.message_id
    WHERE m.sender_role = 'real_male'
    GROUP BY m.message_id, m.to_user_id
)

-- ⑧ 她的回复：直接按 biz_ext.fromMessageId 反查触发消息
--    ★ 这是 FIX-1 的关键 —— 不再回连任务表看 status，
--      所以「绿灯探针」的回复天然被包含（旧写法 `coalesce(t.status,'')<>'GREEN'` 会全丢）
--    多气泡：一次回复会拆成 1~3 条消息，只取最早一条算「已回复」+ 算间隔
, reply AS (
    SELECT
        reply_to_msg_id AS male_msg_id   -- STRING（JSON 取出的原样），join 时对侧 CAST 成 STRING
        ,MIN(sent_at)   AS first_reply_at
    FROM msg_scan
    WHERE sender_role IN ('female_host', 'dh')
      AND source_tag = 'report-reply'
      AND reply_to_msg_id IS NOT NULL
    GROUP BY reply_to_msg_id
)

-- ⑨ 社交（social_auth）：按任务数，两张任务表 UNION ALL
--    ⚠️ 必须两张都读：近 7 天 190 个还在活动表 + 524 个已归档 = 714，只读归档表会漏 190
--    ⚠️ 为什么不走消息表：这类任务的 msgcenter_message_id / trigger_message_id
--       **100% 为空**（全表 10,426 行、近 7 天 524 行都是 0 非空）
, social_task AS (
    SELECT
        user_id                                                        AS female_uid
        ,COUNT(DISTINCT task_id)                                       AS social_msg_cnt
        ,COUNT(DISTINCT IF(status IN ('YELLOW','RED'), task_id, NULL)) AS social_risk_task_cnt
    FROM (
        SELECT id AS task_id, user_id, status
        FROM sitindw.ods_prod_pg_dora_archat_anomaly_task_rt
        WHERE task_type = 'social_auth'
          AND user_id IS NOT NULL
          AND created_at >= CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -6, 'dd') AS TIMESTAMP)
          AND created_at <  CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'),  1, 'dd') AS TIMESTAMP)

        UNION ALL

        SELECT task_id, user_id, status
        FROM sitindw.ods_prod_pg_dora_archat_completed_anomaly_task_rt
        WHERE task_type = 'social_auth'
          AND user_id IS NOT NULL
          AND task_created_at >= CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'), -6, 'dd') AS TIMESTAMP)
          AND task_created_at <  CAST(DATEADD(TO_DATE('${bizdate}', 'yyyyMMdd'),  1, 'dd') AS TIMESTAMP)
    ) u
    GROUP BY user_id
)

-- ⑩ 黄/红/探针 侧的收发统计
-- 🔴 已回复口径（用户 2026-10-26 定）：
--      已回复 = 文字回复 / 红黄回复 / 探针回复 三种途径之一
--      未回复 = 探针任务超时未处理（**即使她后来打了字，也算未回复**）
--    ⇒ 判据 = 有 report-reply（first_reply_at 非空）**且** 该消息探针未超时
--    ⚠️ 这一条会把回复率从 64.50% 拉到 ~17.0%（实测近 7 天 89,969 条被扣掉），
--       因为 probe 任务 62.8% 都超时，而其中 92.2% 她其实打了字。
--       指标含义随之变成「她没让探针超时的比例」，不是「她回没回消息」。
, msg_stat AS (
    SELECT
        r.female_uid
        ,COUNT(DISTINCT r.male_msg_id)                                          AS msg_recv_cnt
        -- 已回复：有回复动作 且 探针没超时
        ,COUNT(DISTINCT IF(p.first_reply_at IS NOT NULL
                           AND r.probe_timeout = 0, r.male_msg_id, NULL))       AS msg_replied_cnt
        -- 拆解：探针超时消息数 / 探针未超时消息数（两者相加 = 挂过探针任务的消息数）
        ,COUNT(DISTINCT IF(r.probe_timeout = 1, r.male_msg_id, NULL))           AS probe_timeout_cnt
        ,COUNT(DISTINCT IF(r.probe_task = 1
                           AND r.probe_timeout = 0, r.male_msg_id, NULL))       AS probe_done_cnt
        -- 间隔只对「回复时间 >= 消息时间 且 探针未超时」的算（防时钟回拨出负数），分母同口径
        ,COUNT(DISTINCT IF(p.first_reply_at >= r.sent_at
                           AND r.probe_timeout = 0, r.male_msg_id, NULL))       AS msg_replied_valid_cnt
        ,SUM(IF(p.first_reply_at >= r.sent_at
                AND r.probe_timeout = 0
                ,DATEDIFF(p.first_reply_at, r.sent_at, 'ss'), 0))               AS reply_interval_sum
    FROM male_recv r
    LEFT JOIN reply p
      ON p.male_msg_id = CAST(r.male_msg_id AS STRING)
    GROUP BY r.female_uid
)

-- ⑪ 用户键：黄红探针 ∪ 社交
--    必须并集，否则「只拿到社交卡、没有黄红探针」的女端会整行丢掉（recieve 应为社交数）
, feature_key AS (
    SELECT female_uid FROM msg_stat
    UNION
    SELECT female_uid FROM social_task
)

-- ⑫ 女方回复消息特征（对外口径）
, female_reply_msg_feature AS (
    SELECT
        k.female_uid
        -- 收到消息数 = 黄/红/探针消息 + 社交卡片
        ,COALESCE(ms.msg_recv_cnt, 0) + COALESCE(st.social_msg_cnt, 0) AS recieve_msg_cnt
        -- 回复消息数（社交卡片天然不产生 report-reply，只进分母）
        -- 🔴 新口径：探针超时的消息**不算**已回复（见 ⑩ 注释）
        ,COALESCE(ms.msg_replied_cnt, 0)                               AS replied_msg_cnt
        -- 拆解列（供审计；未落表，见文末可选 DDL）
        ,COALESCE(ms.probe_timeout_cnt, 0)                             AS probe_timeout_cnt
        ,COALESCE(ms.probe_done_cnt, 0)                                AS probe_done_cnt
        ,COALESCE(ms.msg_recv_cnt, 0)                                  AS pending_probe_msg_cnt
        ,COALESCE(st.social_msg_cnt, 0)                                AS social_msg_cnt
        -- 回复率
        ,IF(COALESCE(ms.msg_recv_cnt, 0) + COALESCE(st.social_msg_cnt, 0) > 0
            ,CAST(COALESCE(ms.msg_replied_cnt, 0) AS DOUBLE)
             / (COALESCE(ms.msg_recv_cnt, 0) + COALESCE(st.social_msg_cnt, 0))
            ,NULL)                                                     AS replied_msg_rate
        -- 平均回复间隔（秒）：只算黄红探针，社交不参与
        ,IF(COALESCE(ms.msg_replied_valid_cnt, 0) > 0
            ,CAST(ms.reply_interval_sum AS DOUBLE) / ms.msg_replied_valid_cnt
            ,NULL)                                                     AS avg_reply_interval_sec
    FROM feature_key k
    LEFT JOIN msg_stat    ms ON ms.female_uid = k.female_uid
    LEFT JOIN social_task st ON st.female_uid = k.female_uid
)

-- ⑬ profile 欢迎度。事件归类与 profile_welcome_7d.sql 相同。
-- 窗口：含 ${bizdate} 在内的 7 个美东日。pt 已是美东小时。
-- 没有可用观察的女用户不进这张汇总；外层用先验补指数。
,pw_evt AS (
    SELECT
        e.ssid
        ,SUBSTR(e.pt, 1, 8) AS day
        ,GET_JSON_OBJECT(e.params, '$.target_id') AS female_id
        ,GET_JSON_OBJECT(e.params, '$.source') AS source
        ,e.app_name
        ,e.event
    FROM sitindw.dwd_byteplus_event_hi e
    WHERE e.pt >= TO_CHAR(date_sub(to_date('${bizdate}', 'yyyyMMdd'), 6), 'yyyyMMdd00')
      AND e.pt <  TO_CHAR(date_add(to_date('${bizdate}', 'yyyyMMdd'), 1), 'yyyyMMdd00')
      AND e.ssid IS NOT NULL
      AND e.ssid <> ''
      AND e.event NOT RLIKE 'edit_profile_show$|guide_profile_show$'
      AND (
            e.event RLIKE 'matchpage_card_show$'
         OR e.event RLIKE 'matchtab_target_show_card$'
         OR e.event RLIKE 'matchtab_target_show_list$'
         OR e.event RLIKE 'matchpage_like_card$'
         OR e.event RLIKE 'matchpage_like_clicked$'
         OR e.event RLIKE 'matchpage_like_list$'
         OR e.event RLIKE 'like_clicked_list$'
         OR e.event RLIKE 'send_wave_to_user$'
         OR e.event RLIKE 'profile_show$'
         OR e.event RLIKE 'matchpage_click_profile$'
      )
)
,pw_flag AS (
    SELECT
        ssid
        ,day
        ,female_id
        ,app_name
        ,MAX(CASE
            WHEN event RLIKE 'matchpage_card_show$'
              OR event RLIKE 'matchtab_target_show_card$'
            THEN 1 ELSE 0 END) AS card_show
        ,MAX(CASE
            WHEN event RLIKE 'matchpage_like_clicked$'
              OR (event RLIKE 'matchpage_like_card$'
                  AND app_name <> 'rangers_1952_waffle_android')
              OR (event RLIKE 'profile_show$' AND source = 'match_card')
              OR event RLIKE 'matchpage_click_profile$'
            THEN 1 ELSE 0 END) AS card_click
        ,MAX(CASE
            WHEN event RLIKE 'matchtab_target_show_list$'
            THEN 1 ELSE 0 END) AS list_show
        ,MAX(CASE
            WHEN event RLIKE 'matchpage_like_list$'
              OR event RLIKE 'like_clicked_list$'
              OR event RLIKE 'send_wave_to_user$'
              OR (event RLIKE 'profile_show$' AND source = 'match_list')
              OR (app_name = 'rangers_1952_blok' AND event RLIKE 'profile_show$')
              OR (app_name = 'rangers_1952_waffle_android'
                  AND event RLIKE 'matchpage_like_card$')
            THEN 1 ELSE 0 END) AS list_click
    FROM pw_evt
    WHERE female_id IS NOT NULL
      AND female_id <> ''
    GROUP BY ssid, day, female_id, app_name
)
,pw_app_side AS (
    SELECT
        app_name
        ,SUM(card_show)  AS card_show_n
        ,SUM(card_click) AS card_click_n
        ,SUM(list_show)  AS list_show_n
        ,SUM(list_click) AS list_click_n
    FROM pw_flag
    GROUP BY app_name
)
,pw_used AS (
    SELECT /*+ MAPJOIN(a) */
        f.ssid
        ,f.day
        ,f.female_id
        ,CASE
            WHEN a.card_show_n >= 1
             AND a.card_click_n >= 1
             AND a.card_show_n * 5 >= a.card_click_n
            THEN f.card_show ELSE 0
        END AS card_show
        ,CASE
            WHEN a.card_show_n >= 1
             AND a.card_click_n >= 1
             AND a.card_show_n * 5 >= a.card_click_n
            THEN f.card_click ELSE 0
        END AS card_click
        ,CASE
            WHEN a.list_show_n >= 1
             AND a.list_click_n >= 1
             AND a.list_show_n * 5 >= a.list_click_n
            THEN f.list_show ELSE 0
        END AS list_show
        ,CASE
            WHEN a.list_show_n >= 1
             AND a.list_click_n >= 1
             AND a.list_show_n * 5 >= a.list_click_n
            THEN f.list_click ELSE 0
        END AS list_click
    FROM pw_flag f
    JOIN pw_app_side a
      ON f.app_name = a.app_name
)
,pw_person AS (
    SELECT
        ssid
        ,day
        ,female_id
        ,MAX(card_show)  AS card_show
        ,MAX(card_click) AS card_click
        ,MAX(list_show)  AS list_show
        ,MAX(list_click) AS list_click
    FROM pw_used
    GROUP BY ssid, day, female_id
)
,pw_female AS (
    SELECT
        female_id
        ,SUM(card_show)  AS card_show_pd
        ,SUM(card_click) AS card_click_pd
        ,SUM(list_show)  AS list_show_pd
        ,SUM(list_click) AS list_click_pd
    FROM pw_person
    GROUP BY female_id
    HAVING SUM(card_show) + SUM(card_click) + SUM(list_show) + SUM(list_click) > 0
)
,pw_prior AS (
    SELECT
        SUM(card_click_pd) * 1.0 / NULLIF(SUM(card_show_pd), 0) AS card_prior
        ,SUM(list_click_pd) * 1.0 / NULLIF(SUM(list_show_pd), 0) AS list_prior
    FROM pw_female
)
insert overwrite table dws_female_feature_df partition (pt = '${bizdate}')
SELECT /*+ MAPJOIN(pr) */
    female_profile.user_id user_id                                                   -- 用户ID（一女端用户一行；来自 ① female_profile）
    ,female_profile.longitude longitude                                              -- 经度（源表实测大面积 NULL：pt=20261011 女端非空仅 2.29%）
    ,female_profile.latitude latitude                                               -- 纬度（同 longitude，实测同样大面积 NULL）
    ,female_profile.video_ring_exposure_count video_ring_exposure_count             -- 近7日恋爱铃被曝光次数（女端）
    ,female_profile.video_ring_click_count video_ring_click_count                   -- 近7日恋爱铃被点击次数（女端）
    ,female_profile.video_ring_ctr video_ring_ctr                                   -- 近7日恋爱铃CTR（女端）= 点击 / 曝光
    ,female_profile.video_connect_recieve_cnt video_connect_recieve_cnt             -- 近7日收到视频来电次数（女端）
    ,female_profile.video_connect_succ_cnt video_connect_succ_cnt                   -- 近7日视频通话（接通）次数（女端）
    ,female_profile.video_connect_call_duration video_connect_call_duration         -- 近7日视频通话总时长（秒）（女端）
    ,female_profile.avg_video_connect_call_duration avg_video_connect_call_duration  -- 近7日平均视频通话时长（秒）（女端）
    ,female_profile.last_visit_time last_visit_time                                  -- 最近访问时间，美东（源表实测非空仅 13.98%）
    ,female_profile.last_visit_date last_visit_date                                  -- 末次活跃日期，美东（同上）
    ,female_active_feature.chat_round_cnt chat_round_cnt                             -- 窗口内总对话轮数（该用户所有会话 run_seq 之和）
    ,female_active_feature.chat_uv chat_uv                                           -- 总对话人数 = 窗口内聊过天的会话数（distinct chat_id）
    ,female_active_feature.reply_uv reply_uv                                         -- 有效回复人数 = 至少被回复过 1 轮的会话数
    ,female_active_feature.reply_rate reply_rate                                     -- 被回复率 = reply_uv / chat_uv；NULL = 窗口内没聊过天
    ,female_active_feature.reply_10_rounds_uv reply_10_rounds_uv                     -- 回复 ≥10 轮的会话数（distinct chat_id）
    ,female_active_feature.reply_50_rounds_uv reply_50_rounds_uv                    -- 回复 ≥50 轮的会话数（distinct chat_id）
    -- ↓ 人群中排名分位值（0~1 的比例，**越小越靠前 / 越好**；用全量女端用户算，
    --   **不是「第几名」**）= percent_rank() over (order by reply_rate desc)
    --   ≈ 「你排在『前 X%』」（X = 该值 × 100）；并列者同值
    --   NULL = 该用户窗口内没聊过天（不在分位体系里）
    ,female_active_feature.reply_rate_percentile reply_rate_percentile              -- 被回复率分位值（0~1 的比例，**越小越靠前 / 越好**）

    -- ★ 本次口径修正的三列
    ,female_reply_msg_feature.recieve_msg_cnt recieve_msg_cnt -- 近7日收到消息数（黄/红/探针/社交）
    ,female_reply_msg_feature.replied_msg_cnt replied_msg_cnt -- 近7日已回复条数（有回复且探针未超时）
    ,female_reply_msg_feature.avg_reply_interval_sec avg_reply_interval_sec -- 近7日平均回复间隔（秒，仅黄红探针，已排除探针超时）

    -- profile 欢迎度。target_id 是女用户 id，对 user_id。没有观察时人·天为 0，指数等于先验。
    ,COALESCE(pw.card_show_pd, 0) card_show_pd -- 近7个美东日划卡曝光人·天
    ,COALESCE(pw.card_click_pd, 0) card_click_pd -- 近7个美东日划卡点击人·天
    ,COALESCE(pw.list_show_pd, 0) list_show_pd -- 近7个美东日列表曝光人·天
    ,COALESCE(pw.list_click_pd, 0) list_click_pd -- 近7个美东日列表点击人·天
    ,pr.card_prior card_prior -- 右滑率先验，全体女端共用
    ,pr.list_prior list_prior -- 招呼率先验，全体女端共用
    ,(COALESCE(pw.card_click_pd, 0) + 50 * pr.card_prior)
        / (COALESCE(pw.card_show_pd, 0) + 50) swipe_index -- 右滑指数
    ,(COALESCE(pw.list_click_pd, 0) + 50 * pr.list_prior)
        / (COALESCE(pw.list_show_pd, 0) + 50) greet_index -- 招呼指数
    ,0.5 * (COALESCE(pw.card_click_pd, 0) + 50 * pr.card_prior)
        / (COALESCE(pw.card_show_pd, 0) + 50)
        + 0.5 * (COALESCE(pw.list_click_pd, 0) + 50 * pr.list_prior)
        / (COALESCE(pw.list_show_pd, 0) + 50) profile_welcome -- 0.5*右滑指数+0.5*招呼指数

    -- ───────────────────────────────────────────────────────────────
    -- 以下 5 列**目标表暂无此列**，默认注释掉；批准 DDL 后取消注释即可
    -- DDL（只能人工在 ODPS 侧执行，agent 不代跑）：
    --   ALTER TABLE sitindw.dws_female_feature_df ADD COLUMNS (
    --       replied_msg_rate       DOUBLE COMMENT '近7日回复率=replied_msg_cnt/recieve_msg_cnt（口径：探针超时算未回复）'
    --      ,pending_probe_msg_cnt  BIGINT COMMENT '近7日收到的黄/红/探针消息数（不含社交）'
    --      ,social_msg_cnt         BIGINT COMMENT '近7日社交授权任务数（1任务≡1条freeExchangeRequest卡片）'
    --      ,probe_timeout_cnt      BIGINT COMMENT '近7日探针任务超时的男方消息数（按口径算未回复）'
    --      ,probe_done_cnt         BIGINT COMMENT '近7日探针任务未超时的男方消息数（含 AUTO_SENT/ESCALATED/COMPLETED）'
    --   );
    -- 注意：ODPS ADD COLUMNS 只能**追加到末尾**，追加后列序变成
    --   ..., avg_reply_interval_sec, replied_msg_rate, pending_probe_msg_cnt,
    --   social_msg_cnt, probe_timeout_cnt, probe_done_cnt
    -- 若把下面几行插在中间，会与物理列序错位！正确做法见文末「DDL 后如何改 select」。
-- 欢迎度 9 列加完之后，物理末尾是 profile_welcome，这 5 列要再追加到它后面。
    -- ,female_reply_msg_feature.replied_msg_rate replied_msg_rate
    -- ,female_reply_msg_feature.pending_probe_msg_cnt pending_probe_msg_cnt
    -- ,female_reply_msg_feature.social_msg_cnt social_msg_cnt
    -- ,female_reply_msg_feature.probe_timeout_cnt probe_timeout_cnt
    -- ,female_reply_msg_feature.probe_done_cnt probe_done_cnt
    -- ───────────────────────────────────────────────────────────────
from
    female_profile

    left join

    female_active_feature
    on female_profile.user_id = female_active_feature.female_user_id

    left join

    female_reply_msg_feature
    on female_profile.user_id = female_reply_msg_feature.female_uid

    left join pw_female pw
    on CAST(female_profile.user_id AS STRING) = pw.female_id

    left join pw_prior pr
    on 1 = 1
;

--********************************************************************--
-- 【DDL 追加 5 列后，select 应改成】
--   把上面 5 行注释打开，并**移到 `,female_reply_msg_feature.avg_reply_interval_sec ...` 之后**
--   （即紧跟 avg_reply_interval_sec，落到物理末尾），顺序必须是：
--     recieve_msg_cnt → replied_msg_cnt → avg_reply_interval_sec
--     → replied_msg_rate → pending_probe_msg_cnt → social_msg_cnt
--     → probe_timeout_cnt → probe_done_cnt
--   因为 ODPS 的 INSERT ... SELECT 是**按位置**对齐的，不看列名。
--   欢迎度 9 列已经排在 avg_reply_interval_sec 后面。
--   这 5 列如果以后要加，追加到 profile_welcome 之后，不要插回中间。
--
-- 【可选：回复间隔封顶】若业务认为跨天回复把均值拉爆（实测单人可达 11.8 小时），
--   把 ⑩ 的两处 `IF(p.first_reply_at >= r.sent_at` 改成
--     IF(p.first_reply_at >= r.sent_at
--        AND DATEDIFF(p.first_reply_at, r.sent_at, 'ss') <= 86400        -- 只算 24 小时内回
--   两处要同时改（分子分母口径必须一致），否则 avg 会算错。
--
-- 【上线自检】实测基线（2026-10-26，窗口 pt ∈ [20261020, 20261026]）：
--   1) recieve_msg_cnt 合计            ≈ 189,610（黄红探针 189,437 + 社交 173）
--   2) replied_msg_cnt 合计            ≈ 32,216（**新口径**；探针超时的那 89,969 条已扣掉）
--   3) 全局回复率                       ≈ 17.0%
--      ⚠️ 若跑出 64.5% 说明「探针超时算未回复」没生效；
--         若跑出 26% 说明还在用线上旧逻辑（探针绿灯被丢）
--   4) probe_timeout_cnt + probe_done_cnt = 挂过探针任务的消息数（实测 97,564 + 56,184 = 153,748）
--      ⚠️ 两者相加 ≠ recieve_msg_cnt，差额是「没挂探针任务」的黄红消息（实测 35,689）
--   5) ⚠️ 同一 pt 每小时重跑会覆盖，数值**必须稳定**；若逐小时下降，
--      说明又混进了依赖实时状态的口径（如 chat_mode / status 过滤）
--********************************************************************--
