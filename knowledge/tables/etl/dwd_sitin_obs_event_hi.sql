-- dwd_sitin_obs_event_hi
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

--MaxCompute SQL
--********************************************************************--
--author: 王钊
--create time: 2026-10-21 11:21:01
--********************************************************************--

--MaxCompute SQL
--********************************************************************--
-- dwd_sitin_obs_event_hi 小时增量（DataWorks ODPS_SQL）
--
--   源  ：sitindw.ods_obs_observability_events_changelog_rt   分区 pt = ingested_at 的**美西**小时
--   目标：sitindw.dwd_sitin_obs_event_hi                      分区 pt = ts 的**美东**小时
--   参数：${lookback}（唯一参数）
--
--   做法：读源最近 N 个分区 → 按 span_id 取最新态 → 与目标"读窗口"里的现有行合并
--        （现有行 ∖ 本次变更的键）∪（本次变更后的当前态）→ INSERT OVERWRITE 动态分区写回。
--
--   🔴 读窗口恒比写窗口宽 2 小时（写进同一条表达式），"读 ⊇ 写"由构造成立。
--      读比写窄 ⇒ 没读过的分区被覆盖成"只剩本次几行" = **静默毁数**。推导见 `_详解.sql` §二。
--   🔴 本文件只含文本。DDL/DML 必须人工在 DataWorks / ODPS 执行（不得经 agent / 飞书触发）。
--********************************************************************--

-- 节点参数（记 A = MAX_PT(源)；写 = [A-lookback+4, A+6]，读 = 写两头各宽 2 小时）
--   小时增量 : lookback=6    每小时 :15
--   日兜底   : lookback=29   每天一次，挂在小时节点**下游**（无表锁，不能并发）⇒ 补 25 小时的漏跑
--   追平     : lookback=落后小时数+4   首次上线 / 长期停摆后，手工
--
--   ⚠️ **只有一个参数**：本表实测 offset（tgt_pt - src_pt）只取 **2 / 3**
--      （近 6 分区 425 万行：offset=3 占 99.99%、offset=2 仅 225 行=跨小时边界），晚到最大 **64 秒**。
--      下沿的 `+4` = 最坏 offset 3 + 1 小时余量，**已覆盖晚到** ⇒ 不需要 `keep_late`。
--      （`dwd_sitin_message_hi` 有第二个参数，是因为它实测晚到达 **2.82 小时**；别照搬。）
--      🔴 若上游日后出现"小时级晚到"（详解 §四·4.2 会报），按 §二 把 `keep_late` 加回来。

WITH
-- ① 源窗口内每个 span_id 的最新一次变更（changelog 追加型，必须跨分区去重）
cur AS (
    SELECT * FROM (
        SELECT
            ts
            ,trace_id
            ,span_id
            ,parent_span_id
            ,ingested_at
            ,event_version
            ,service
            ,env
            ,kind
            ,name
            ,phase
            ,outcome
            ,duration_ms
            ,error_class
            ,error_msg
            ,attributes
            ,_operation_type_                        AS op
            ,TO_CHAR(ts, 'yyyyMMddHH', 'America/New_York') AS tgt_pt
            ,ROW_NUMBER() OVER (
                PARTITION BY span_id
                ORDER BY _sequence_id_ DESC, _execute_time_ DESC
            )                                        AS rn
        FROM sitindw.ods_obs_observability_events_changelog_rt
        WHERE pt >= TO_CHAR(                         -- 源窗口下沿 = A - lookback + 1
                        DATEADD(
                            TO_DATE(MAX_PT('sitindw.ods_obs_observability_events_changelog_rt'), 'yyyyMMddHH'),
                            -(${lookback}) + 1,
                            'hh'
                        ),
                        'yyyyMMddHH'
                    )
          AND _operation_type_ IN ('I', 'U', 'D')    -- 排除 DDL 事件；D 要留着剔键
          AND (_operation_type_ = 'D' OR _after_image_ = 'Y')   -- 只取变更后镜像（防上游改落 before 行）
          AND ts IS NOT NULL                         -- 目标 pt 由它换算
    ) w
    WHERE rn = 1
)
-- ② 本次要交付的变更 = cur ∩ 写入护栏（**护栏只在这里定义一次**，读/写两侧共用）
,delta AS (
    SELECT * FROM cur
    WHERE tgt_pt >= TO_CHAR(                         -- 写下沿 = A - lookback + 4
                       DATEADD(
                           TO_DATE(MAX_PT('sitindw.ods_obs_observability_events_changelog_rt'), 'yyyyMMddHH'),
                           -(${lookback}) + 4,
                           'hh'
                       ),
                       'yyyyMMddHH'
                   )
      AND tgt_pt <= TO_CHAR(                         -- 写上限 = A + 6（松：结构上 tgt_pt <= A+3）
                       DATEADD(
                           TO_DATE(MAX_PT('sitindw.ods_obs_observability_events_changelog_rt'), 'yyyyMMddHH'),
                           6,
                           'hh'
                       ),
                       'yyyyMMddHH'
                   )
)

INSERT OVERWRITE TABLE dwd_sitin_obs_event_hi PARTITION (pt)
SELECT * FROM (
    -- ②-a 保留：读窗口里、本次**没有变更**的现有行（一行都不许少）
    --    t.* = 目标自己的列序（16 业务列 + pt），与下面 ②-b 天然对齐
    --    ⚠️ 表加列时**这里自动跟、②-b 的显式清单不跟** ⇒ UNION 列数不齐会**编译报错**
    --       （响亮失败，不是静默写错）；此时给 ②-b 补上那一列即可
    SELECT t.*
    FROM sitindw.dwd_sitin_obs_event_hi t
    WHERE t.pt >= TO_CHAR(                           -- 读下沿 = 写下沿 - 2
                     DATEADD(
                         TO_DATE(MAX_PT('sitindw.ods_obs_observability_events_changelog_rt'), 'yyyyMMddHH'),
                         -(${lookback}) + 4 - 2,
                         'hh'
                     ),
                     'yyyyMMddHH'
                 )
      AND t.pt <= TO_CHAR(                           -- 读上限 = 写上限 + 2
                     DATEADD(
                         TO_DATE(MAX_PT('sitindw.ods_obs_observability_events_changelog_rt'), 'yyyyMMddHH'),
                         6 + 2,
                         'hh'
                     ),
                     'yyyyMMddHH'
                 )
      -- 用整个 delta（含 op='D'）：I/U 的键由 ②-b 重写，D 的键彻底剔除
      AND NOT EXISTS (SELECT 1 FROM delta d WHERE d.span_id = t.span_id)

    UNION ALL

    -- ②-b 覆盖：本次变更后的当前态（D = 已删除 ⇒ 不写）
    SELECT
        ts
        ,trace_id
        ,span_id
        ,parent_span_id
        ,ingested_at
        ,event_version
        ,service
        ,env
        ,kind
        ,name
        ,phase
        ,outcome
        ,duration_ms
        ,error_class
        ,error_msg
        ,attributes
        ,tgt_pt AS pt
    FROM delta
    WHERE op IN ('I', 'U')
) u
;


-- ============================================================
-- 体检（只读；完整推导、探针、成本、上线步骤、风险见 `dwd_sitin_obs_event_hi小时增量_详解.sql`）
-- ============================================================
-- ① 改过参数必跑（纯表达式、0 成本）：读下沿必须 <= 写下沿、读上限必须 >= 写上限
--    SELECT TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.ods_obs_observability_events_changelog_rt'),'yyyyMMddHH'), -(6)+4,   'hh'),'yyyyMMddHH') AS write_lo,
--           TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.ods_obs_observability_events_changelog_rt'),'yyyyMMddHH'), -(6)+4-2, 'hh'),'yyyyMMddHH') AS read_lo,
--           TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.ods_obs_observability_events_changelog_rt'),'yyyyMMddHH'), 6,         'hh'),'yyyyMMddHH') AS write_hi,
--           TO_CHAR(DATEADD(TO_DATE(MAX_PT('sitindw.ods_obs_observability_events_changelog_rt'),'yyyyMMddHH'), 6+2,       'hh'),'yyyyMMddHH') AS read_hi
--    FROM (SELECT 1 AS dummy) x;
--
-- ② 最便宜的健康信号：源美西、目标美东 ⇒ 正常目标比源**大 2~3**；**目标 - 源 < 2** = 落后
--    SELECT MAX_PT('sitindw.ods_obs_observability_events_changelog_rt') AS src_max_pt,
--           MAX_PT('sitindw.dwd_sitin_obs_event_hi')                    AS tgt_max_pt;
