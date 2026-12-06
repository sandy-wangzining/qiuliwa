-- dwd_message_enriched_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-09-28 20:15:37
--********************************************************************--

-- 单 SQL 消费限额（m_value = 读取量GB × 复杂度）；**批量回溯**要扫「bizdate-1 至今」的全部消息，
-- 比单日跑贵一个量级，所以提额到 550（与 dwd_message_enriched_di回溯.sql 一致）。
-- 提额只对「执行该语句的这个会话」生效，不改变项目默认值
SET odps.sql.metering.value.max=550;

-- ============ ★批量回溯改造（2026-10-12，参照 dwd_message_enriched_di回溯.sql） ============
-- 本文件 = 「批量回溯」版；日常按天跑的是 dwd_message_enriched_di.sql（静态分区、单日窗口）。
-- 回溯要解决的是「补历史」，做法与回溯脚本一致，共 4 处改动：
--   ① msg_detail：**去掉 created_at 上界**（只留 `>= bizdate-1`）→ 一趟扫「bizdate-1 至今」全部消息；
--   ② daily_msg：`chat_start_at = ${bizdate}` → `>= ${bizdate}`，并**产出 create_pt**；
--   ③ create_pt 一路透传（fill → lit → ⑨ → merged_msg_detail → message_enriched_detail）；
--   ④ 落表改**动态分区** `PARTITION (pt)`，create_pt 作 SELECT 最后一列 → 一行一个业务日。
--   另：llm_raw 的 pt 上界同样去掉（call_ts 与消息 created_at 不同轴，留着上界会让后段 trace 取不到正文）。
--
-- 🔴 create_pt 取的是「**会话起聊日**」（`TO_CHAR(chat_start_at,...)`），**不是本行自己的入库日**。
--   两个理由：①⑨ 的窗口按 chat_id 分区，同会话必须落在同一分区，否则跨零点的会话会被割断；
--   ② 生产口径本来就是「按起聊日归档整段会话」（daily 版把整段会话都写进 bizdate 分区，就是这个含义）。
--
-- ⚠️ 与日常版的**口径差异**（回溯前必须知悉）：
--   daily 版窗口 = [bizdate-1, bizdate+1]，所以分区 D 只含「起聊于 D 的会话在 D±1 天内的消息」；
--   本回溯版无上界 → 分区 D 含「起聊于 D 的会话的**全部**消息」。
--   即**回溯后的分区内容会多于/不同于当日跑出来的内容**（长会话尤其明显）。
--   这同时补上了 daily 版的一个**真实缺口**：起聊于 D 的长会话，其 D+1 之后的消息**任何一天都不会被写进去**
--   （那几天的 daily 跑只认「当天起聊」的会话）—— 回溯把这些尾部消息补回了 D 分区。
--
-- 用法：改 `SET` 的 `${bizdate}` 一次性调度即可（`>= bizdate` 语义，重复跑同一区间幂等）。
--   ⚠️ 只覆盖「本次 SELECT 实际产出的分区」；更早的历史分区不受影响（不是整表覆盖）。
--   ⚠️ 跨度越大扫得越多（源表非分区、约 15GB，每次全扫），建议按周/月分段推进。
--**********************************************************************

-- ============ CTE ① msg_detail：消息底表（★回溯版窗口是**开口**的：bizdate-1 至今） ============
WITH msg_detail as (                                  -- 最后一次性 INSERT OVERWRITE，按 create_pt **动态分区**
    SELECT                                            -- 挑选本链路要用的消息字段
        message_id                                    -- 消息主键；时间有序，是后续「继承/切段」的排序依据
        ,chat_id                                      -- 会话 ID；所有窗口函数的分区键（同会话数据必须同侧）
        ,sender_role                                  -- 发送方角色：dh=AI / female_host=真人女 / real_male=男真人 / unknown=缺失
        ,content_type                                 -- 内容类型：1文本 2图 3语音 4视频 5custom 6礼物 99其他
        ,sub_type                                     -- 自定义子类型：Gift / gif / phone_call_message 等
        ,content                                      -- 正文；富媒体正文不在这里（在 transcript）
        ,transcript                                   -- 富媒体转写文本（图片/语音/视频通话的描述）
        ,transcript_status                            -- 转写状态：1成功 2失败 3/4转写中（只有 1 有真值）
        ,sent_at                                      -- 发送时间（TIM MsgTime）；时序口径用它，created_at 是入库时间
        ,dedup_key                                    -- TIM MsgKey；与 checker.tim_msg_key 的关联桥键
        ,out_idem_key                                 -- 出站幂等键；仅 downlink 系统代发回填（真人手打恒 NULL）
        ,created_at                                   -- 入库时间；业务日归属以它为准
        ,TO_CHAR(created_at, 'yyyyMMdd', 'America/New_York') create_pt   -- 美东业务日 yyyyMMdd，与 ${bizdate} 同形
        ,biz_ext
        ,reply_to_message_id
        ,GET_JSON_OBJECT(biz_ext, '$.traceId')       AS trace_id
        ,GET_JSON_OBJECT(biz_ext, '$.isAiReply')     AS is_ai_reply
        ,GET_JSON_OBJECT(biz_ext, '$.fromMessageId') AS from_message_id
        ,GET_JSON_OBJECT(biz_ext, '$.source')        AS send_source
        ,GET_JSON_OBJECT(biz_ext, '$.from')          AS msg_from      -- ★消息类型:normal_reply/追发/舔狗/挽回
        ,GET_JSON_OBJECT(biz_ext, '$.replyMode')     AS reply_mode
        ,GET_JSON_OBJECT(biz_ext, '$.replyKind')     AS reply_kind
        ,GET_JSON_OBJECT(biz_ext, '$.isLastSegment') AS is_last_seg
    FROM sitindw.ods_prod_pg_aichat_message_center_public_rt   -- 消息中心贴源表（PG message 实时同步；非分区、41 列、约 15GB）
    WHERE TO_CHAR(created_at, 'yyyyMMdd', 'America/New_York') >= TO_CHAR(date_sub(to_date('${bizdate}', 'yyyyMMdd'), 1), 'yyyyMMdd')   -- 窗口下界 = bizdate-1（多取前一天，「当天新聊」判定需要）
    -- ★批量回溯：**去掉上界**（原为 bizdate+1），一趟扫「bizdate-1 至今」的全部消息，
    --   由下面的 create_pt + 末尾动态分区把它们各自落到业务日分区里。见文件头「批量回溯」说明。
    AND recalled = false                              -- 撤回的消息不进表（布尔字面量 MaxCompute 原生支持）
)                                                     -- msg_detail 结束

-- 「当天新聊」的会话 = 会话首条消息落在 ${bizdate}（★回溯版放宽为 `>= ${bizdate}`：起聊于该日**及之后**的会话全要）；取这些会话在窗口内的全部消息。
-- 这里用窗口 MIN + 子查询过滤，替掉原来的 daily_chat 独立 CTE（GROUP BY 之后再 JOIN 回来）：
-- 语义完全等价（MIN 不带 ORDER BY 时默认帧 = 整个分区，即会话内全局最小值），
-- 但少 1 个 JOIN、少 1 个 GROUP BY，只多 1 个窗口函数 —— SQL 复杂度是**跳档**的（≥20 → 4 档），
-- 这一步把关键字总数从 20 降到 19，复杂度 4 → 2，单次计算费用直接减半。
-- ⚠️ 改这里前先 `COST SQL` 估一次，确认 Complexity 真的下来了。
,daily_msg as (                                       -- CTE ②：起聊于 ${bizdate} 及之后各日的会话的全部消息（洗灯链路的真正输入）
    SELECT                                            -- 从子查询 t 中透传字段（这一层不做任何计算）
        message_id                                    -- 消息主键
        ,chat_id                                      -- 会话 ID
        ,sender_role                                  -- 发送方角色
        ,content_type                                 -- 内容类型
        ,sub_type                                     -- 自定义子类型
        ,content                                      -- 正文
        ,transcript                                   -- 富媒体转写文本
        ,transcript_status                            -- 转写状态
        ,sent_at                                      -- 发送时间
        ,dedup_key                                    -- TIM MsgKey 关联桥键
        ,out_idem_key                                 -- 出站幂等键
        ,biz_ext
        ,reply_to_message_id
        ,from_message_id                              -- ★回执：本条回复指向的上游消息；⑨.5 按它把拆成多段的回复并回一行
        -- ★落表分区值（批量回溯的关键）：取**会话起聊日**，不是本行自己的入库日。
        --   理由：会话的所有消息必须落在**同一个**分区里（⑨ 的窗口按 chat_id 分区，跨分区就会被割断），
        --   而生产口径本来就是「按起聊日归档整段会话」—— 与下面 WHERE 的过滤条件同源，天然自洽。
        ,TO_CHAR(chat_start_at, 'yyyyMMdd', 'America/New_York') create_pt
    FROM                                              -- 子查询开始：为每条消息补上「本会话起聊时间」
        (                                             -- 子查询 t
            SELECT                                    -- 取全字段 + 窗口算出的会话起聊时间
                m.*                                   -- 透传 msg_detail 的所有列（含 created_at / create_pt）
                ,MIN(m.created_at) OVER (PARTITION BY m.chat_id) AS chat_start_at   -- 会话内最早的 created_at = 该会话起聊时间
            FROM msg_detail m                         -- 输入：上一步的消息窗口
        ) t                                           -- 子查询 t 结束
    WHERE TO_CHAR(chat_start_at, 'yyyyMMdd', 'America/New_York') >= '${bizdate}'   -- ★批量回溯：`=` → `>=`，一趟取出 bizdate 及之后起聊的全部会话
)                                                     -- daily_msg 结束

-- ① 实判行：只认判官出分（verdict_source='model'，排人工回退留痕），双分必须齐
,evals AS (                                           -- CTE ③：判分实判行（模型出分且双分齐全）
    SELECT                                            -- 取会话、消息与两个分数
        risk_eval.chat_id chat_id                     -- 会话 ID（来自判分表）
        ,BIGINT(risk_eval.message_id) message_id      -- ODPS 侧为 STRING，转 BIGINT 才能与 message 对齐
        ,exposure_score                               -- 暴露分 0-100（模型像不像 AI）；决策表输入之一
        ,awareness_score                              -- 觉察分 0-100（用户起疑程度）；决策表输入之二
        ,direct_doubt_short_circuit AS dd             -- 直接质疑短路标记（正则判定结果已落库，离线不重放）
        ,risk_eval.level level
    FROM                                              -- 左表 = 判分表；右表 = 当天新聊会话的消息（见下）
        sitindw.ods_prod_pg_aichat_checker_checker_risk_eval_rt risk_eval   -- 判官打分贴源表（PG checker.risk_eval 实时同步；非分区、约 0.34GB）

        INNER JOIN                                    -- 内连接：只保留「当天新聊会话」范围内的判分，缩小参与计算的数据量

        daily_msg msg                                 -- 右表：当天新聊会话的全部消息
        ON risk_eval.chat_id = msg.chat_id            -- 同会话
        and BIGINT(risk_eval.message_id) = msg.message_id   -- 同一条消息（两侧统一为 BIGINT）
    WHERE verdict_source = 'model'                    -- 排除 human_rollback 留痕行（其分数为空）
    AND exposure_score IS NOT NULL                    -- 暴露分必须存在
    AND awareness_score IS NOT NULL                   -- 觉察分必须存在
    -- ⚠️ 上面两行会把「直接质疑短路」的行全部挡掉（实测 3869 条 dd=true 的双分 100% 为 NULL），
    --    导致下方 lights 里 `WHEN dd THEN 'R'` 永远不命中 —— 即在最该亮红的场景落成 N（未判）。
    --    要救活需放宽为： (双分齐) OR dd
)                                                     -- evals 结束

-- ② 灯 = decision_table 有序首命中（行序即优先级，不可调换）
,lights AS (                                          -- CTE ④：把双分折算成三色灯 G/Y/R
    SELECT                                            -- 输出：会话、消息、双分、短路标记、灯
        chat_id                                       -- 会话 ID
        ,message_id                                   -- 消息 ID
        ,exposure_score                               -- 暴露分（原样带出，供下游继承）
        ,awareness_score                              -- 觉察分（原样带出，供下游继承）
        ,dd                                           -- 直接质疑短路标记（原样带出，供下游继承）
        ,level                                        -- 判分等级（原样带出，供下游继承）
        ,CASE                                         -- 决策表：CASE 分支顺序 = 优先级，自上而下首个命中即生效
            WHEN dd                                             THEN 'R'  -- 直接质疑一票红
            WHEN exposure_score >= 10 AND awareness_score >= 90 THEN 'R'  -- 高暴露+强觉察
            WHEN exposure_score >= 60 AND awareness_score >= 20 THEN 'R'  -- 明显暴露且用户起疑
            WHEN exposure_score >= 60 AND awareness_score <  20 THEN 'Y'  -- 明显暴露但用户没起疑
            WHEN exposure_score >= 40 AND exposure_score <  60  THEN 'Y'  -- 灰区暴露
            WHEN awareness_score >= 50                          THEN 'Y'  -- 用户强烈起疑
            ELSE 'G'                                                      -- 兜底绿（保证永不返回 NULL）
        END AS real_light                             -- 真实灯：R/Y/G
    FROM evals                                        -- 输入：实判行
)                                                     -- lights 结束

-- ③ 前向继承：每条消息对到"它之前最近的判分点"（MAX 跳 NULL；未判 = N）
,fill AS (                                            -- CTE ⑤：把每条消息对到「它之前最近的判分点」
    SELECT                                            -- 透传消息字段 + 算 light_src_msg_id
        m.message_id                                  -- 消息主键
        ,m.chat_id                                    -- 会话 ID
        ,m.sender_role                                -- 发送方角色
        ,m.content_type                               -- 内容类型
        ,m.sub_type                                   -- 自定义子类型
        ,m.content                                    -- 正文
        ,m.transcript                                 -- 富媒体转写文本
        ,m.transcript_status                          -- 转写状态
        ,m.sent_at                                    -- 发送时间
        ,m.dedup_key                                  -- TIM MsgKey 关联桥键
        ,m.out_idem_key                               -- 出站幂等键
        ,l.level                                      -- 判分等级
        ,MAX(l.message_id) OVER (                     -- 消息之前最近的判分点（跳过 NULL = 继承）
            PARTITION BY m.chat_id ORDER BY m.message_id   -- 按会话分区、按消息序号升序
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW   -- 帧 = 分区头到当前行（只看"之前"，不看之后）
        ) AS light_src_msg_id                         -- 该灯的来源判分点；非判分点为 NULL（后续 COALESCE 成 N）
        ,m.biz_ext
        ,m.reply_to_message_id
        ,m.from_message_id                            -- ★透传：⑨.5 合并分组要用
        ,m.create_pt                                  -- ★透传：落表分区值（批量回溯），一路带到最终 SELECT
    FROM                                              -- 左表 = 当天新聊会话的全部消息；右表 = 判分点
        daily_msg m                                   -- 左表：当天新聊会话的全部消息

        LEFT JOIN                                     -- 左连接：非判分点消息也要保留

        lights l                                      -- 右表：判分点
        ON l.chat_id = m.chat_id                      -- 同会话
        AND l.message_id = m.message_id               -- 且这一行自己就是判分点（否则 l.message_id 为 NULL → 被 MAX 跳过）
)                                                     -- fill 结束

,lit AS (                                             -- CTE ⑥：把继承到的灯/分数「拷贝」到每一行
    SELECT                                            -- 逐列透传 fill + 从 lights 取回载荷（不用 *，显式列名）
        f.message_id                                  -- 消息主键
        ,f.chat_id                                    -- 会话 ID
        ,f.sender_role                                -- 发送方角色
        ,f.content_type                               -- 内容类型
        ,f.sub_type                                   -- 自定义子类型
        ,f.content                                    -- 正文
        ,f.transcript                                 -- 富媒体转写文本
        ,f.transcript_status                          -- 转写状态
        ,f.sent_at                                    -- 发送时间
        ,f.dedup_key                                  -- TIM MsgKey 关联桥键
        ,f.out_idem_key                               -- 出站幂等键
        ,l.level                                      -- 判分等级
        ,f.light_src_msg_id                           -- 该灯的来源判分点（fill 里算出的窗口结果）
        ,COALESCE(l.real_light, 'N') AS real_light    -- N=未判（冷启/无实判），不参与绿段
        ,l.exposure_score                             -- 继承来的暴露分（非判分点为 NULL）
        ,l.awareness_score                            -- 继承来的觉察分（非判分点为 NULL）
        ,l.dd                                         -- 判分随灯一起继承
        ,f.biz_ext
        ,f.reply_to_message_id
        ,f.from_message_id                            -- ★透传：⑨.5 合并分组要用
        ,f.create_pt                                  -- ★透传：落表分区值（批量回溯）
    FROM                                              -- 左表 = 带 light_src_msg_id 的消息；右表 = 判分点（提供载荷）
        fill f                                        -- 左表：带 light_src_msg_id 的消息

        LEFT JOIN                                     -- 左连接：未判行为 N，不能丢

        lights l                                      -- 右表：判分点（提供载荷）
        ON l.message_id = f.light_src_msg_id          -- 按「来源判分点」回连（本 CTE 只按 message_id 关联）
)                                                     -- lit 结束

-- ④ 绿段编号（非 G 断段）+ 黄灯触发点（G→Y/R 首条）
,marked AS (                                          -- CTE ⑦：编号绿段 + 标记黄灯触发点
    SELECT                                            -- 透传 + 两个窗口结果
        *                                             -- 透传 lit 的全部列
        ,SUM(CASE WHEN real_light <> 'G' THEN 1 ELSE 0 END)   -- 非绿行 +1，同段绿行共享编号
            OVER (                                    -- 窗口：累计「非绿行计数」= 段号
                PARTITION BY                          -- 按会话切分
                    chat_id                           -- 分区键
                ORDER BY message_id                   -- 按消息序号升序累计
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW   -- 帧 = 到当前行
            ) AS run_break,                           -- 段号：同一段绿行共享同一值
        CASE                                          -- 求「黄灯触发点」
            WHEN real_light IN ('Y','R')              -- 当前行是黄/红
                AND LAG(real_light) OVER (PARTITION BY chat_id ORDER BY message_id) = 'G'   -- 且上一行是绿
            THEN message_id                           -- 则本行 message_id 即触发点
        END AS trig_msg                               -- 绿→黄/红的跨越点（人工置绿不产生假触发）
    FROM lit                                          -- 输入：带继承灯的消息
)                                                     -- marked 结束

-- ⑤ 黄灯触发归属前向填充：触发点 → 下一触发点/会话末
,trig AS (                                            -- CTE ⑧：把触发点向后铺满，供「黄灯后第几轮」使用
    SELECT                                            -- 透传 + yellow_trigger_id
        *                                             -- 透传 marked 的全部列
        ,MAX(trig_msg) OVER (                         -- 最近一次触发点（跳过 NULL = 前向填充）
            PARTITION BY chat_id ORDER BY message_id   -- 按会话分区、按消息序号升序
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW   -- 帧 = 到当前行
        ) AS yellow_trigger_id                        -- 本行归属的触发点；触发点之前的行为 NULL
    FROM marked                                       -- 输入：标记过触发点的数据
)                                                     -- trig 结束

,enriched_msg_detail as (                             -- CTE ⑨：整理最终要落表的字段 + 算出绿段/触发相关指标
    SELECT                                            -- 输出：消息字段 + 灯 + 段指标
        message_id                                    -- 消息主键
        ,chat_id                                      -- 会话 ID
        ,sender_role                                  -- 发送方角色
        ,content_type                                 -- 内容类型
        ,sub_type                                     -- 自定义子类型
        ,content                                      -- 正文
        ,transcript                                   -- 富媒体转写文本
        ,transcript_status                            -- 转写状态
        ,sent_at                                      -- 发送时间
        ,dedup_key                                    -- TIM MsgKey 关联桥键
        ,out_idem_key                                 -- 出站幂等键
        ,exposure_score                               -- 继承来的暴露分
        ,awareness_score                              -- 继承来的觉察分
        ,dd AS direct_doubt_short_circuit             -- 短路标记改回原名，与目标表列名一致
        ,real_light                                   -- 真实灯 G/Y/R/N
        ,light_src_msg_id                             -- 灯的来源判分点（溯源：谁把灯染黄的）
        ,CASE                                         -- 绿段编号
            WHEN real_light = 'G' THEN chat_id || '-g' || CAST(run_break AS STRING)   -- 仅绿行有值：会话ID-g段号
        END AS green_run_id,                          -- 非绿行为 NULL
        CASE                                          -- 绿段内轮数
            WHEN real_light = 'G' THEN COUNT(*) FILTER (WHERE sender_role = 'real_male' AND real_light = 'G')   -- 数段内「男真人」消息
                OVER (PARTITION BY chat_id, run_break)   -- 按(会话,段号)分组 = 段内计数
        END            AS green_run_rounds,           -- 段内轮数=用户消息数；≥50 即「长绿段」
        -- 段内轮数=用户消息数；FILTER 带 real_light='G' 防断段行混入多计
        yellow_trigger_id,                            -- 归属的触发点
        CASE                                          -- 黄灯后第几轮（运行计数）
            WHEN yellow_trigger_id IS NOT NULL THEN    -- 触发点之前的行为 NULL
                COUNT(*) FILTER (WHERE sender_role = 'real_male'   -- 只数男真人消息
                                    AND message_id > yellow_trigger_id)  -- 触发轮本身不计
                OVER (PARTITION BY chat_id, yellow_trigger_id   -- 按(会话,触发点)分组
                    ORDER BY message_id                   -- 按消息序号升序
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) END   -- 帧 = 到当前行 = 运行计数
        AS rounds_after_trigger                       -- 用于 BETWEEN 裁「黄灯后 N 轮」的窗口
        ,COALESCE(level, 'G') level                   -- 判分等级
        ,biz_ext
        ,reply_to_message_id
        ,from_message_id                              -- ★回执：⑨.5 合并分组用
        ,create_pt                                    -- ★透传：落表分区值（批量回溯）；marked/trig 是 SELECT * 所以自动带出来
    FROM trig                                         -- 输入：填好触发点的数据
)                                                     -- enriched_msg_detail 结束

-- ============ ⑨.5 ★把「同一次回复被拆成的多段」并回一行（2026-10-12 加） ============
-- 背景：一次回复常被拆成多条 message 连续发出（实测最多 6 段），它们靠 biz_ext.fromMessageId
--       指回**同一条上游用户消息**。下游要的是「一条回复一行」，否则同一条回复会被当成
--       多条独立样本（而 content 只是半句话）。
-- 规则（用户 2026-10-12 定）：
--   ① 只对 from_message_id 不为空的行分组；用户消息（real_male）fromMessageId 恒为空
--      （实测 279,313 行里 0 条有值）→ 用户消息**永不参与合并**；
--   ② content = 组内各段 content 按 sent_at 升序拼接，**分隔符按「前一段结尾」逐处决定**（2026-10-12 用户定）：
--        前一段以句号结尾 → 只补一个**空格**（避免出现「..」）
--        前一段不是句号结尾 → 补「**英文句号 + 空格**」('. ')
--      实现方式：分隔符「下放」到每一段自己身上（piece 带上它与前一段之间的分隔符），
--      ARRAY_JOIN 按空串拼 —— 所以分隔符能逐处不同，不再是 join 的单一常量。
--      ✅ 已实测（pt=20261009）：与「一律 '. ' 直拼」逐组比对，差异**恰好**落在 48,315 组
--         （= 非末段以句号结尾的组数），diff_miss = 0 —— 只在该用的地方生效、不误伤其余组。
--         另：合并后仍含 4 连点的组 1,446 个，与「源文本自带 .... 的组」数**完全相等**，
--         即 4 连点全部来自正文本身，不是分隔符叠加出来的。
--      ⚠️ 只认**句号**：前一段以 `?` / `!` 结尾时按规则仍补 '. ' → 会得到 `?. ` / `!. `
--         （实测这类「非末段以 ?/! 结尾」的组 19,540 个，占 n≥2 组的 19.1%）。
--         若要把 ?/! 一并视为句末标点，把判据改成 RLIKE '[.!?]$' 即可。
--      ⚠️ 段内本就含 '. ' 的段 2,211 个 → 拼好后**无法按 '. ' 反解回段**（分隔符与正文同形）。
--   ③ 其余字段**一律取「组内最早发送」那一行**的值（含 message_id / sent_at / 灯 / 判分 / 段编号）。
-- 实测（pt=20261009，896,404 条消息；已按 message_id 去重核对，与原始行数完全一致）：
--   334,072 条带 from_message_id → 其中 102,092 组是 n≥2（最大 6 段、共 219,697 条）；
--   合并后整分区 896,404 → 778,799 行（-117,605 行，-13.1%）。
--   0 组跨会话、0 组混角色（dh / female_host 各自成组）；跨内容类型的组 166 个（0.16%）；
--   组内灯不同的 76 组、判分等级不同的 4 组 → 这几十处会留下 run_break 段号跳号（见下 ⚠️）。
-- ⚠️ 组的 key 里带 chat_id 是**兜底**（实测 0 个 from_message_id 跨会话）；真正必须的是下面的前缀。
-- 🔴 陷阱：from_message_id 为空的行**不能**用 COALESCE(from_message_id, message_id) 当 key ——
--   上游那条用户消息的 message_id 正好等于回复组的 from_message_id，那样会把
--   「用户消息本身」并进「它自己的回复组」。所以合成 key 必须带 'S|' / 'F|' 前缀把两个命名空间分开。
-- ⚠️ 排序键 = 定长「epoch + message_id」拼串后排序（同秒时用 message_id 定序，保证确定性），
--   排完再用 regexp_replace 只剥「31 位定长键 + CHR(1)」，正文一个字符都不动。
--   不用 WM_CONCAT：它的拼接顺序无保证；不用 lambda/TRANSFORM：本集群未验证。
-- ⚠️ 边界（如实交代，未收窄）：102,092 组里 41,892 组**没有任何尾标记**（有尾标记的 60,200 组），
--   且尾标记**不保证是组内最晚那条**（实测有链在第 4 段就打尾标记、第 5 段在它之后）；
--   另有 14 组的组内 content 完全重复。按现规则一律照发送时间拼接 → 这些组会出现
--   「重复句」或「尾标记之后的段」。若要与 dwd_reply_candidate_di 的「宁缺毋滥」口径对齐
--   （只并 false…true 的完整链），需在此加尾标记过滤；2026-10-12 先按「全并」落地。
-- ⚠️ 灯/判分/段编号**不再重算**，保留行照抄 ⑨ 的（按用户规则「其余字段取最早那条」）：
--   real_male 从不参与合并（实测 279,313 行 0 条有回执）→ 数用户消息的
--   green_run_rounds / rounds_after_trigger 不受影响；run_break 是「到当前行」的累计值，
--   删掉更晚的行不会改变保留行的值，只在上面那 76 处留下段号跳号。
-- 🔴 下游影响（改这里务必知悉）：dwd_reply_candidate_di 用「同 anchor 多行 + 尾标记」判段，
--   合并后每个 anchor 只剩**最早那条**，而它的 is_last_seg 通常是 'false' →
--   下游会算出 is_last_segment=FALSE、segment_index=0（其「歧义组整组排除」判据同时失效）。
,merged_key as (                                     -- 每组一行：合并后的正文 + 要保留那一行
    SELECT
        grp_key
        ,MAX(IF(rn = 1, message_id, NULL)) AS keep_message_id   -- rn=1 即「最早发送」那行 → 保留它
        ,REGEXP_REPLACE(                              -- 剥掉排序键，只留正文
            ARRAY_JOIN(
                SORT_ARRAY(                           -- 按定长排序键升序 = 段按发送时间排好
                    COLLECT_LIST(
                        CONCAT(
                            LPAD(CAST(UNIX_TIMESTAMP(sent_at) AS STRING), 11, '0')   -- 秒级 epoch，定长 11
                            ,LPAD(CAST(message_id AS STRING), 20, '0')               -- 同秒时按消息号定序
                            ,CHR(1)                                                 -- 排序键与正文的分隔符
                            ,piece                                                  -- ★正文（已自带它与前一段之间的分隔符）
                        )
                    )
                )
                ,''                                   -- 分隔符已「下放」到每一段的 piece 里，这里按空串拼
            )
            ,CONCAT('[0-9]{31}', CHR(1))              -- 只剥「31 位定长键 + CHR(1)」，不碰正文
            ,''
        ) AS merged_content
    FROM (
        SELECT
            grp_key
            ,message_id
            ,sent_at
            ,rn                                       -- ★要带到聚合层：keep_message_id 靠它挑「最早那条」
            ,IF(rn = 1, COALESCE(content, ''),          -- 第一段前面没有东西可接，直接用正文
                CONCAT(
                    IF(TRIM(COALESCE(prev_content, '')) RLIKE '[.]$'   -- ★前一段**以句号结尾**（含 "..." 这类）
                        ,' '                                            -- → 只用空格接（避免「..」）
                        ,'. ')                                          -- → 否则用「句号 + 空格」接
                    ,COALESCE(content, '')                  -- 本段正文（NULL 当空串，防整段落空）
                )) AS piece
        FROM (
            SELECT
                grp_key
                ,message_id
                ,sent_at
                ,content
                ,ROW_NUMBER() OVER (PARTITION BY grp_key ORDER BY UNIX_TIMESTAMP(sent_at), message_id) AS rn
                ,LAG(content)   OVER (PARTITION BY grp_key ORDER BY UNIX_TIMESTAMP(sent_at), message_id) AS prev_content
                -- ⚠️ 这里的 ORDER BY 必须与上面排序键(epoch秒 + message_id)**逐字一致**：
                --    否则 rn=1（被保留的那行）理论上可能不是合并文本的第一段。同秒时两边都退到 message_id 定序。
            FROM (
                SELECT
                    IF(from_message_id IS NOT NULL               -- 有回执 → 按「会话 + 上游消息」成组
                        ,CONCAT('F|', chat_id, '|', from_message_id)
                        ,CONCAT('S|', CAST(message_id AS STRING)))   -- 无回执 → 自成一组（合成 key，见上面红线）
                        AS grp_key
                    ,message_id
                    ,sent_at
                    ,content
                FROM enriched_msg_detail
            ) g
        ) k
    ) p
    GROUP BY grp_key
)

,merged_msg_detail as (                               -- 保留行的全部字段 + 合并后的 content
    SELECT
        e.message_id                                  -- 保留行 = 组内最早发送那条，其 message_id 即行的身份
        ,e.chat_id
        ,e.sender_role
        ,e.content_type
        ,e.sub_type
        ,a.merged_content AS content                  -- ★唯一被替换的列：整段回复正文
        ,e.transcript
        ,e.transcript_status
        ,e.sent_at
        ,e.dedup_key
        ,e.out_idem_key
        ,e.exposure_score
        ,e.awareness_score
        ,e.direct_doubt_short_circuit
        ,e.real_light
        ,e.light_src_msg_id
        ,e.green_run_id
        ,e.green_run_rounds
        ,e.yellow_trigger_id
        ,e.rounds_after_trigger
        ,e.level
        ,e.biz_ext
        ,e.reply_to_message_id
        ,e.from_message_id
        ,e.create_pt                                  -- ★透传：落表分区值（批量回溯）
    FROM enriched_msg_detail e

    INNER JOIN                                        -- keep_message_id 组内唯一 → 行数不放大，一条组一行

    merged_key a
    ON e.message_id = a.keep_message_id
)

,chat_detail as (
    SELECT
        chat_id
        ,if(msg_cnt = no_light_cnt, 'no_light', 'has_light') chat_light_status
    from
        (
            SELECT
                chat_id
                ,sum(1) msg_cnt
                ,sum(if(real_light = 'N', 1, 0)) no_light_cnt
            FROM merged_msg_detail                        -- ★按「合并后的行」算：与最终落表的行集保持一致
            group by
                chat_id
        ) raw_chat_detail
)

,related_trace_id_detail as (                         -- CTE ⑩：消息 → trace 的对应关系（含去重）
    SELECT
        message_id
        ,max(trace_id) trace_id
    from
        (
            SELECT                                            -- 输出：trace_id + message_id
                raw_trace_id_detail.trace_id                  -- 链路 ID（关联 llm_calls / llm_raw 的键）
                ,raw_trace_id_detail.message_id               -- 消息 ID
            from                                              -- 左表 = 从 agent_runs 解析出的 (trace_id, message_id)；右表 = 消息集合
                (                                             -- 子查询：从 agent_runs 里解析出 upstreamMessageId
                    SELECT                                    -- 取 trace_id 与解析出的消息 ID
                        trace_id                              -- 链路 ID
                        ,bigint(get_json_object(extra, '$.msg.upstreamMessageId')) message_id   -- 从 extra JSON 里取上游消息 ID 并转 BIGINT
                    FROM sitindw.ods_prod_pg_obs_observability_agent_runs_rt   -- 可观测性 agent run 贴源表（非分区、约 3.2GB）
                    where extra rlike 'upstreamMessageId'     -- 先粗筛（rlike 有索引能力，减少 JSON 解析开销）
                    and get_json_object(extra, '$.msg.upstreamMessageId') is not null   -- 再精筛，排除解析不出的
                ) raw_trace_id_detail                         -- 子查询结束

                INNER JOIN                                    -- 内连接：只保留落在本次消息集合里的 trace

                merged_msg_detail                             -- 右表：合并后要落表的行（只取保留行，段被并掉的不再需要 trace）
                ON raw_trace_id_detail.message_id = merged_msg_detail.message_id   -- 按消息 ID 关联
            group by                                          -- 去重：agent_runs 里少量 (trace_id, message_id) 有完全重复的 2 行
                raw_trace_id_detail.trace_id                  -- 分组键 1
                ,raw_trace_id_detail.message_id               -- 分组键 2（等价于 DISTINCT，实测全表仅 80 对重复）
        ) raw_related_trace_id_detail
    group by
        message_id
    having
        sum(1) = 1 -- 剔除对应多个trace_id的message_id
)                                                     -- related_trace_id_detail 结束

,msg_req_and_res_detail as (                          -- CTE ⑪：取出每条消息「主回复」那一次的 request/response
    SELECT                                            -- 输出：trace_id、message_id、正文
        llm_raw.trace_id                              -- 链路 ID
        ,related_trace_id_detail.message_id           -- 消息 ID
        ,llm_raw.request                              -- LLM 请求体（大文本）
        ,llm_raw.response                             -- LLM 响应体（大文本）
    FROM                                              -- 左表 = 已定位主回复的正文；右表 = 消息→trace 映射
        (                                             -- 子查询：只取 phase='main' 的那一次调用
            SELECT                                    -- 取 trace_id 与正文
                raw.trace_id trace_id                 -- 链路 ID
                ,request                              -- 请求体
                ,response                             -- 响应体
            FROM                                      -- 左表 = 按天分区的 llm_raw 副本；右表 = 调用元数据（提供 phase）
                sitindw.dwd_llm_raw_di raw            -- 按天分区的 llm_raw 副本（列裁剪 + 分区裁剪才能跑进成本限）

                JOIN                                  -- 内连接：借 llm_calls 的 phase 字段定位主回复

                sitindw.ods_prod_pg_obs_observability_llm_calls_rt c   -- LLM 调用元数据表（非分区、含 phase/ok，约 5.45GB）
                ON  c.trace_id = raw.trace_id         -- 同一链路
                AND c.span_id  = raw.span_id          -- 实测两表 span_id 完全一致，是精确关联键
            WHERE c.phase = 'main'                    -- 只认主回复；其余 pre_hook/post_hook 是钩子调用，不是要交付的回复
            AND raw.pt >= TO_CHAR(date_sub(to_date('${bizdate}', 'yyyyMMdd'), 1), 'yyyyMMdd')   -- pt 下界 = bizdate-1
            -- ★批量回溯：**去掉上界**（原为 bizdate+1）。llm_raw 的 pt 与消息 created_at 不同轴
            --   （call_ts 比入库晚），上界会砍掉回溯窗口后段的 trace → request/response 大面积为空。
            -- 每 trace 只留一条
            QUALIFY ROW_NUMBER() OVER (PARTITION BY c.trace_id   -- 按 trace 去重：一个 trace 可能有多次 main（取消重跑/二次生成）
                                    ORDER BY c.ok DESC, c.call_ts DESC) = 1   -- 先要成功的，再要最后一次
        ) llm_raw                                     -- 子查询结束

        INNER JOIN                                    -- 内连接：把正文挂到消息上

        related_trace_id_detail                       -- 右表：消息 → trace 的对应关系
        ON llm_raw.trace_id = related_trace_id_detail.trace_id   -- 按 trace 关联
)                                                     -- msg_req_and_res_detail 结束

,message_enriched_detail as (
    SELECT                                                -- 最终落表列（列序必须与目标表 DDL 逐列一致，OVERWRITE 不吃列清单）
        merged_msg_detail.message_id message_id           -- 1 消息主键（= 组内最早那条的 id）
        ,merged_msg_detail.chat_id chat_id                -- 2 会话 ID
        ,sender_role                                      -- 3 发送方角色
        ,content_type                                     -- 4 内容类型
        ,sub_type                                         -- 5 自定义子类型
        ,content                                          -- 6 正文
        ,transcript                                       -- 7 富媒体转写文本
        ,transcript_status                                -- 8 转写状态
        ,sent_at                                          -- 9 发送时间
        ,dedup_key                                        -- 10 TIM MsgKey 关联桥键
        ,out_idem_key                                     -- 11 出站幂等键
        ,exposure_score                                   -- 12 暴露分（继承而来）
        ,awareness_score                                  -- 13 觉察分（继承而来）
        ,direct_doubt_short_circuit                       -- 14 直接质疑短路标记
        ,real_light                                       -- 15 真实灯 G/Y/R/N
        ,light_src_msg_id                                 -- 16 灯的来源判分点
        ,green_run_id                                     -- 17 绿段编号（仅绿行）
        ,green_run_rounds                                 -- 18 绿段内轮数
        ,yellow_trigger_id                                -- 19 归属的触发点
        ,rounds_after_trigger                             -- 20 黄灯后第几轮
        ,request                                          -- 21 主回复的 LLM 请求体
        ,response                                         -- 22 主回复的 LLM 响应体
        ,level                                            -- 23 判分等级
        ,chat_light_status                                -- 24 会话亮灯状态 no_light/has_light
        ,LAG(real_light) over (                       -- ★在「合并后的行集」上算：段被并掉后行序变了，
            partition by merged_msg_detail.chat_id    --   这两个 LAG 必须跟着一起重算，否则下面两个
            order by sent_at                          --   group_id 会用到错位的前一行
        ) prev_real_light
        ,LAG(level) over (
            partition by merged_msg_detail.chat_id
            order by sent_at
        ) prev_level
        ,biz_ext
        ,reply_to_message_id
        ,from_message_id                              -- ★新增 7 列要用（⑨.5 已透传出来，避免再从 biz_ext 重解析）
        ,create_pt                                    -- ★落表分区值（批量回溯）：最终 SELECT 的**最后一列**，喂给动态分区
        ,msg_req_and_res_detail.trace_id
    from                                                  -- 左表 = 消息主体（保证一条消息一行）
        merged_msg_detail                                 -- 左表：⑨.5 合并后的消息主体（一条回复一行）

        LEFT JOIN                                         -- 左连接：没有主回复的消息也要保留（实测约 2.97% 的消息其 run 整体失败）

        msg_req_and_res_detail                            -- 右表：主回复正文
        ON merged_msg_detail.message_id = msg_req_and_res_detail.message_id   -- 按消息 ID 关联

        LEFT JOIN

        chat_detail
        ON merged_msg_detail.chat_id = chat_detail.chat_id
)

-- ★批量回溯：**动态分区**（原为 `PARTITION (pt = '${bizdate}')` 静态分区）。
--   每行按 create_pt 落到自己的业务日分区；一条语句即可回刷「bizdate 起聊」的全部日期。
--   ⚠️ 动态分区列必须排在 SELECT 的**最后**，且与 PARTITION 子句的列一一对应 —— 见 SELECT 末尾的 create_pt。
--   ⚠️ 只写「本次 SELECT 实际产出的分区」，其余历史分区原样保留（不是整表覆盖）。
INSERT OVERWRITE TABLE dwd_message_enriched_di PARTITION (pt)
SELECT
    message_id                                     -- 1 消息主键
    ,chat_id                                        -- 2 会话 ID
    ,sender_role                                    -- 3 发送方角色
    ,content_type                                   -- 4 内容类型
    ,sub_type                                       -- 5 自定义子类型
    ,content                                        -- 6 正文
    ,transcript                                     -- 7 富媒体转写文本
    ,transcript_status                              -- 8 转写状态
    ,sent_at                                        -- 9 发送时间
    ,dedup_key                                      -- 10 TIM MsgKey 关联桥键
    ,out_idem_key                                   -- 11 出站幂等键
    ,exposure_score                                 -- 12 暴露分（继承而来）
    ,awareness_score                                -- 13 觉察分（继承而来）
    ,direct_doubt_short_circuit                     -- 14 直接质疑短路标记
    ,real_light                                     -- 15 真实灯 G/Y/R/N
    ,light_src_msg_id                               -- 16 灯的来源判分点
    ,green_run_id                                   -- 17 绿段编号（仅绿行）
    ,green_run_rounds                               -- 18 绿段内轮数
    ,yellow_trigger_id                              -- 19 归属的触发点
    ,rounds_after_trigger                           -- 20 黄灯后第几轮
    ,request                                        -- 21 主回复的 LLM 请求体
    ,response                                       -- 22 主回复的 LLM 响应体
    ,level                                          -- 23 判分等级
    ,chat_light_status                              -- 24 会话亮灯状态 no_light/has_light
    ,sum(if(prev_real_light != real_light,1,0)) over(
        partition by chat_id
        order by sent_at
        rows between unbounded preceding and current row
    ) real_light_group_id
    ,sum(if(prev_level != level,1,0)) over(
        partition by chat_id
        order by sent_at
        rows between unbounded preceding and current row
    ) level_group_id
    ,biz_ext
    ,reply_to_message_id
    ,trace_id
    -- ===== ★新增 7 列（物理位置 30-36）：由 biz_ext 展开；列序必须与 dwd_work/ddl_dwd_message_enriched_di.sql 逐位对齐 =====
    ,GET_JSON_OBJECT(biz_ext, '$.isAiReply')     AS is_ai_reply         -- 30 是否 AI 回复（原文 true/false；保持 STRING 勿转 BOOLEAN）
    ,CAST(from_message_id AS BIGINT)             AS from_message_id     -- 31 回执：本行回复针对的上游用户消息 id（⑨ 已透传，非重解析）
    ,GET_JSON_OBJECT(biz_ext, '$.source')        AS send_source         -- 32 发送来源
    ,GET_JSON_OBJECT(biz_ext, '$.from')          AS msg_from            -- 33 消息类型
    ,GET_JSON_OBJECT(biz_ext, '$.replyMode')     AS reply_mode          -- 34 回复方式
    ,GET_JSON_OBJECT(biz_ext, '$.replyKind')     AS reply_kind          -- 35 回复子类型
    ,GET_JSON_OBJECT(biz_ext, '$.isLastSegment') AS is_last_seg         -- 36 分段链尾标记（原文 true/false；保持 STRING 勿转 BOOLEAN）
    ,GET_JSON_OBJECT(GET_JSON_OBJECT(response,'$.choices[0].message.tool_calls[0].function.arguments'),'$.text') draft_text -- 37 草稿文本
    ,create_pt                                     -- 38 ★动态分区值（必须是最后一列）：会话起聊日 yyyyMMdd
FROM message_enriched_detail
;                                                     -- 语句结束
