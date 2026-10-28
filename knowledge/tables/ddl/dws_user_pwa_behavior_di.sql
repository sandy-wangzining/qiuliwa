-- dws_user_pwa_behavior_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dws_user_pwa_behavior_di(
    record_id BIGINT COMMENT '源记录 ID，溯源 db_monitor.pwa_daily_data.id，全表唯一',
    user_id BIGINT COMMENT '用户 ID',
    receive_video_count BIGINT COMMENT '接收视频次数，含 mock',
    connected_video_count BIGINT COMMENT '接通视频次数',
    total_video_duration BIGINT COMMENT '总视频时长，单位秒',
    total_mock_video_count BIGINT COMMENT '总 mock 视频次数，含有收益与无收益',
    total_mock_video_duration BIGINT COMMENT '总 mock 视频时长，单位秒，含有收益与无收益',
    mock_video_income_count BIGINT COMMENT '有收益 mock 视频次数',
    mock_video_duration BIGINT COMMENT '有收益 mock 视频时长，单位秒',
    mock_video_income DECIMAL(19,4) COMMENT 'mock 视频收入，单位美元',
    total_video_call_count BIGINT COMMENT '非 mock 视频通话次数，含有收益与无收益',
    total_video_call_duration BIGINT COMMENT '非 mock 视频通话时长，单位秒，含有收益与无收益',
    video_call_count BIGINT COMMENT '非 mock 视频通话次数（有收益）',
    video_call_duration BIGINT COMMENT '非 mock 视频通话时长，单位秒（有收益）',
    video_call_income DECIMAL(19,4) COMMENT '非 mock 视频通话收入，单位美元',
    video_ring_exposure_count BIGINT COMMENT '恋爱铃曝光次数，记在被展示方（女端）行',
    video_ring_click_count BIGINT COMMENT '恋爱铃点击次数，记在被展示方（女端）行',
    online_duration BIGINT COMMENT '在线时长，单位秒',
    live_online_duration BIGINT COMMENT '直播在线时长，单位秒',
    remaining_user_count BIGINT COMMENT '留存用户标记，1 表示该用户前一日有付费通话记录',
    created_at STRING COMMENT '记录创建时间，美东 yyyy-MM-dd HH:mi:ss',
    updated_at STRING COMMENT '记录更新时间，美东 yyyy-MM-dd HH:mi:ss'
)
PARTITIONED BY (
    pt STRING COMMENT '业务日期，格式 yyyyMMdd'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='DWS 用户域用户日行为指标表（PWA 女端为主），一条用户业务日记录一行') LIFECYCLE 36500;
