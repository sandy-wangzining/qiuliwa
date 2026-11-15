-- ads_pwa_coin_consume_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 口径说明：
-- 1. 数据来源：PWA-DH 金币消耗拆分日报，单日覆盖 ${bizdate} 分区。
--    金币消耗来自 dwd_currency_flow_di（源 PG dora 库表 user_coin_change_history，按源日历日分区）；
--    付款人性别与收款人属性取 dim_user_info_df 快照（pt = ${bizdate}）。
--    交易时间沿用源库落库值（仓库既有口径为美东时间），归日使用 dwd 分区的源日历日，不额外转时区。
-- 2. 消耗口径：仅统计男性付款方（付款人维表 gender = 'male'）的三类消耗流水 USER_MESSAGE_TEXT、
--    USER_MESSAGE_VIDEO、SEND_GIFT 的 coin_value 合计；收款人范围与其他 PWA 女端 ADS 一致：
--    app_name in ('haven_pwa', 'savvy', 'savvy_android', 'earningai_android')、gender = 'female'、deleted_at is null；
--    收款人须命中 ${bizdate} 维表快照。原「cai_user_type in ('user', 'digital_human')」条件保留为注释，
--    新范围下收款人均为 user 类型，DH 相关指标输出 0；分层对象是收款用户，不是男性付款人。
-- 3. 维度（与 ads_pwa_overview_di、ads_pwa_income_withdraw_di 一致）：face_score_type 小美（face_score >= 70）/
--    非小美（含 unknown、0）；register_type 按收款人注册日期（维表 created_at 已为美东时间，直接取日期）与业务日差值：
--    <= 0 当日新增、1 至 7 新增1-7天、大于 7 新增7天以上；金额与 TOP 用 group by ... with cube 生成两个维度各自及
--    共同的 ALL 汇总行，仅输出当日实际有收款的分组（与其他 ADS 日报一致）。
-- 4. TOP 口径：同组 PWA 收款用户（cai_user_type = user）按收到金币（文字 + 视频 + 送礼）降序独立排名，
--    取前 ceil(人数 × 5% / 10% / 20%) 集合；四个汇总层级（颜值 × 注册时长、颜值层、注册时长层、总体）各自独立排名，
--    TOP 人数、金币与占比均不能相加还原总体 TOP；占比分母为同组全部 PWA 金币。
--    实现：收款人级一次算出四套层级排名（face_register_rn / face_rn / register_rn / all_rn）与对应 PWA 收款人数（face_register_uv / face_uv / register_uv / all_uv），cube 汇总时按本行所在层级取对应口径；
--    TOP 人数 = ceil(同组 PWA 收款人数 × 比例)，与「排名集合人数」等价。
-- 5. 比率与取整：DH 占比 = DH 小计 ÷ 消耗合计，TOP 占比 = TOP 金币 ÷ PWA 小计，分母为 0 时输出 NULL，均保留 4 位比例。
-- 6. 边界：收款人属性为 ${bizdate} 快照，历史分区重跑反映重跑时快照，不还原历史时点状态；
--    dwd_currency_flow_di 单日覆盖对应源日期分区，晚到流水依赖该分区重跑补齐。

create table if not exists ads_pwa_coin_consume_di
(
    face_score_type   string         comment '颜值类型：小美、非小美、ALL 全部',
    register_type     string         comment '注册时长类型：当日新增、新增1-7天、新增7天以上、ALL 全部',
    pwa_text_coin     bigint         comment 'PWA 文字消息金币：男性付款方流向 PWA 收款用户（cai_user_type=user）的 USER_MESSAGE_TEXT 消耗金币合计',
    pwa_video_coin    bigint         comment 'PWA 视频通话金币：男性付款方流向 PWA 收款用户（cai_user_type=user）的 USER_MESSAGE_VIDEO 消耗金币合计',
    pwa_gift_coin     bigint         comment 'PWA 送礼金币：男性付款方流向 PWA 收款用户（cai_user_type=user）的 SEND_GIFT 消耗金币合计',
    pwa_coin          bigint         comment 'PWA 小计：同组文字消息、视频通话、送礼金币合计',
    dh_text_coin      bigint         comment 'DH 文字消息金币：男性付款方流向 DH 收款人（cai_user_type=digital_human）的 USER_MESSAGE_TEXT 消耗金币合计',
    dh_video_coin     bigint         comment 'DH 视频通话金币：男性付款方流向 DH 收款人（cai_user_type=digital_human）的 USER_MESSAGE_VIDEO 消耗金币合计',
    dh_gift_coin      bigint         comment 'DH 送礼金币：男性付款方流向 DH 收款人（cai_user_type=digital_human）的 SEND_GIFT 消耗金币合计',
    dh_coin           bigint         comment 'DH 小计：同组文字消息、视频通话、送礼金币合计',
    total_coin        bigint         comment '消耗合计：同组 PWA 小计与 DH 小计之和',
    dh_coin_rate      decimal(19,4)  comment 'DH 占比：同组 DH 小计除以消耗合计，分母为 0 时为 NULL，保留 4 位比例',
    pwa_receiver_uv   bigint         comment 'PWA 收款人数：同组 cai_user_type=user 的收款人去重数',
    top5_receiver_uv  bigint         comment 'TOP5% 人数：同组 PWA 收款用户按收到金币降序取前 ceil(人数×5%) 的人数，各层级独立排名，不能相加还原总体 TOP',
    top5_coin         bigint         comment 'TOP5% 金币：该排名集合的收到金币合计，各层级独立排名，不能相加还原总体 TOP',
    top5_coin_rate    decimal(19,4)  comment 'TOP5% 占比：该排名集合金币除以同组全部 PWA 金币，分母为 0 时为 NULL，保留 4 位比例',
    top10_receiver_uv bigint         comment 'TOP10% 人数：同组 PWA 收款用户按收到金币降序取前 ceil(人数×10%) 的人数，各层级独立排名，不能相加还原总体 TOP',
    top10_coin        bigint         comment 'TOP10% 金币：该排名集合的收到金币合计，各层级独立排名，不能相加还原总体 TOP',
    top10_coin_rate   decimal(19,4)  comment 'TOP10% 占比：该排名集合金币除以同组全部 PWA 金币，分母为 0 时为 NULL，保留 4 位比例',
    top20_receiver_uv bigint         comment 'TOP20% 人数：同组 PWA 收款用户按收到金币降序取前 ceil(人数×20%) 的人数，各层级独立排名，不能相加还原总体 TOP',
    top20_coin        bigint         comment 'TOP20% 金币：该排名集合的收到金币合计，各层级独立排名，不能相加还原总体 TOP',
    top20_coin_rate   decimal(19,4)  comment 'TOP20% 占比：该排名集合金币除以同组全部 PWA 金币，分母为 0 时为 NULL，保留 4 位比例'
)
comment 'PWA-DH 金币消耗拆分日报'
partitioned by (pt string comment '业务日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

-- 每日执行，覆盖 ${bizdate} 单分区；收款人级先算四套层级排名，金额与 TOP 用 group by ... with cube 汇总，仅输出当日实际有收款的分组。

insert overwrite table ads_pwa_coin_consume_di partition (pt = '${bizdate}')
select
    coalesce(face_score_type, 'ALL') as face_score_type,
    coalesce(register_type, 'ALL') as register_type,
    pwa_text_coin,
    pwa_video_coin,
    pwa_gift_coin,
    pwa_coin,
    dh_text_coin,
    dh_video_coin,
    dh_gift_coin,
    dh_coin,
    pwa_coin + dh_coin as total_coin,
    cast(round(cast(dh_coin as double) / nullif(pwa_coin + dh_coin, 0), 4) as decimal(19, 4)) as dh_coin_rate,
    pwa_receiver_uv,
    cast(ceil(pwa_receiver_uv * 0.05) as bigint) as top5_receiver_uv,
    coalesce(top5_coin, 0) as top5_coin,
    cast(round(cast(coalesce(top5_coin, 0) as double) / nullif(pwa_coin, 0), 4) as decimal(19, 4)) as top5_coin_rate,
    cast(ceil(pwa_receiver_uv * 0.10) as bigint) as top10_receiver_uv,
    coalesce(top10_coin, 0) as top10_coin,
    cast(round(cast(coalesce(top10_coin, 0) as double) / nullif(pwa_coin, 0), 4) as decimal(19, 4)) as top10_coin_rate,
    cast(ceil(pwa_receiver_uv * 0.20) as bigint) as top20_receiver_uv,
    coalesce(top20_coin, 0) as top20_coin,
    cast(round(cast(coalesce(top20_coin, 0) as double) / nullif(pwa_coin, 0), 4) as decimal(19, 4)) as top20_coin_rate
from (
    -- 金额与 TOP 汇总：group by ... with cube 出两个维度各自及共同的 ALL 汇总行，TOP 金币按本行所在层级取对应排名口径
    select
        face_score_type,
        register_type,
        sum(case when cai_user_type = 'user' then text_coin else 0 end) as pwa_text_coin,
        sum(case when cai_user_type = 'user' then video_coin else 0 end) as pwa_video_coin,
        sum(case when cai_user_type = 'user' then gift_coin else 0 end) as pwa_gift_coin,
        sum(case when cai_user_type = 'user' then text_coin + video_coin + gift_coin else 0 end) as pwa_coin,
        sum(case when cai_user_type = 'digital_human' then text_coin else 0 end) as dh_text_coin,
        sum(case when cai_user_type = 'digital_human' then video_coin else 0 end) as dh_video_coin,
        sum(case when cai_user_type = 'digital_human' then gift_coin else 0 end) as dh_gift_coin,
        sum(case when cai_user_type = 'digital_human' then text_coin + video_coin + gift_coin else 0 end) as dh_coin,
        count(case when cai_user_type = 'user' then to_user_id end) as pwa_receiver_uv,
        case
            when face_score_type is not null and register_type is not null then sum(case when cai_user_type = 'user' and face_register_rn <= ceil(face_register_uv * 0.05) then coins end)  -- 颜值 × 注册时长
            when face_score_type is not null and register_type is null then sum(case when cai_user_type = 'user' and face_rn <= ceil(face_uv * 0.05) then coins end)  -- 颜值层
            when face_score_type is null and register_type is not null then sum(case when cai_user_type = 'user' and register_rn <= ceil(register_uv * 0.05) then coins end)  -- 注册时长层
            else sum(case when cai_user_type = 'user' and all_rn <= ceil(all_uv * 0.05) then coins end)  -- 总体
        end as top5_coin,
        case
            when face_score_type is not null and register_type is not null then sum(case when cai_user_type = 'user' and face_register_rn <= ceil(face_register_uv * 0.10) then coins end)  -- 颜值 × 注册时长
            when face_score_type is not null and register_type is null then sum(case when cai_user_type = 'user' and face_rn <= ceil(face_uv * 0.10) then coins end)  -- 颜值层
            when face_score_type is null and register_type is not null then sum(case when cai_user_type = 'user' and register_rn <= ceil(register_uv * 0.10) then coins end)  -- 注册时长层
            else sum(case when cai_user_type = 'user' and all_rn <= ceil(all_uv * 0.10) then coins end)  -- 总体
        end as top10_coin,
        case
            when face_score_type is not null and register_type is not null then sum(case when cai_user_type = 'user' and face_register_rn <= ceil(face_register_uv * 0.20) then coins end)  -- 颜值 × 注册时长
            when face_score_type is not null and register_type is null then sum(case when cai_user_type = 'user' and face_rn <= ceil(face_uv * 0.20) then coins end)  -- 颜值层
            when face_score_type is null and register_type is not null then sum(case when cai_user_type = 'user' and register_rn <= ceil(register_uv * 0.20) then coins end)  -- 注册时长层
            else sum(case when cai_user_type = 'user' and all_rn <= ceil(all_uv * 0.20) then coins end)  -- 总体
        end as top20_coin
    from (
        -- 四套层级：face_register 颜值 × 注册时长（本组）、face 颜值层、register 注册时长层、all 总体；
        -- 四套 rn 均按 cai_user_type 分区：PWA 的名次不受 DH 影响（等价于只对 PWA 排名）；uv 只数 PWA 收款人，TOP 取数只认 cai_user_type = 'user'（DH 不进入 TOP）
        select
            to_user_id,
            cai_user_type,
            face_score_type,
            register_type,
            text_coin,
            video_coin,
            gift_coin,
            coins,
            row_number() over (partition by face_score_type, register_type, cai_user_type order by coins desc) as face_register_rn,  -- 颜值 × 注册时长
            count(case when cai_user_type = 'user' then to_user_id end) over (partition by face_score_type, register_type) as face_register_uv,
            row_number() over (partition by face_score_type, cai_user_type order by coins desc) as face_rn,  -- 颜值层
            count(case when cai_user_type = 'user' then to_user_id end) over (partition by face_score_type) as face_uv,
            row_number() over (partition by register_type, cai_user_type order by coins desc) as register_rn,  -- 注册时长层
            count(case when cai_user_type = 'user' then to_user_id end) over (partition by register_type) as register_uv,
            row_number() over (partition by cai_user_type order by coins desc) as all_rn,  -- 总体
            count(case when cai_user_type = 'user' then to_user_id end) over () as all_uv
        from (
            -- 收款人级：男性付款三类消耗按收款人汇总金币；分组按收款人与快照原始列（to_user_id、cai_user_type、face_score、created_at），颜值/注册时长在 select 里 case 折算
            select
                to_user_id,
                cai_user_type,
                face_score_type,
                register_type,
                text_coin,
                video_coin,
                gift_coin,
                text_coin + video_coin + gift_coin as coins
            from (
                select
                    t1.to_user_id,
                    t3.cai_user_type,
                    case when t3.face_score rlike '^[0-9]+$' and cast(t3.face_score as bigint) >= 70 then '小美' else '非小美' end as face_score_type,
                    case
                        when to_date(t3.created_at) is null then null
                        when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), to_date(t3.created_at), 'dd') <= 0 then '当日新增'
                        when datediff(cast(to_date('${bizdate}', 'yyyyMMdd') as date), to_date(t3.created_at), 'dd') between 1 and 7 then '新增1-7天'
                        else '新增7天以上'
                    end as register_type,
                    sum(case when t1.`type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_TEXT' then t1.coin_value else 0 end) as text_coin,
                    sum(case when t1.`type` = 'USER_COIN_CHANGE_TYPE_USER_MESSAGE_VIDEO' then t1.coin_value else 0 end) as video_coin,
                    sum(case when t1.`type` = 'USER_COIN_CHANGE_TYPE_SEND_GIFT' then t1.coin_value else 0 end) as gift_coin
                from sitindw.dwd_currency_flow_di t1
                inner join (
                    select
                        user_id
                    from sitindw.dim_user_info_df
                    where pt = '${bizdate}' and gender = 'male'
                    group by user_id
                ) t2 on t1.from_user_id = t2.user_id
                inner join (
                    select
                        user_id,
                        cai_user_type,
                        face_score,
                        created_at
                    from sitindw.dim_user_info_df
                    where pt = '${bizdate}'
                      -- and cai_user_type in ('user', 'digital_human')
                      and app_name in ('haven_pwa', 'savvy', 'savvy_android', 'earningai_android')
                      and gender = 'female'
                      and deleted_at is null
                    group by user_id, cai_user_type, face_score, created_at
                ) t3 on t1.to_user_id = t3.user_id
                where t1.pt = '${bizdate}'
                  and t1.`type` in (
                      'USER_COIN_CHANGE_TYPE_USER_MESSAGE_TEXT',
                      'USER_COIN_CHANGE_TYPE_USER_MESSAGE_VIDEO',
                      'USER_COIN_CHANGE_TYPE_SEND_GIFT'
                  )
                group by t1.to_user_id, t3.cai_user_type, t3.face_score, t3.created_at
            ) t
        ) t
    ) t
    group by face_score_type, register_type with cube
) t
;
