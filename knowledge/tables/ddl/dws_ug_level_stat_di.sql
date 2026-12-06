-- dws_ug_level_stat_di
-- 由 src.sync_schema.py --ddl 从 sitindw 拉取，**不要手工编辑**。
-- 改表结构请改数仓再重新同步；字段注释是取数 agent 的能力上限，值得写全。
-- 下面只是把单行 DDL 拆成一行一个字段便于阅读，内容与 SHOW CREATE TABLE 一致。

CREATE TABLE IF NOT EXISTS sitindw.dws_ug_level_stat_di(
    channel STRING COMMENT '广告渠道',
    level STRING COMMENT '层级',
    level_id STRING COMMENT '本层对象官方 ID',
    level_name STRING COMMENT '本层对象官方名称',
    currency STRING COMMENT '消耗币种，一般为 USD',
    `status` STRING COMMENT '本层对象状态原值',
    status_name STRING COMMENT '本层对象状态含义，按渠道、层级各自枚举映射',
    spend DOUBLE COMMENT '买量花费，账户币种（一般为 USD，未做汇率换算）；对账和 ROI 用这个',
    impressions BIGINT COMMENT '展示次数（曝光）',
    clicks BIGINT COMMENT '点击次数',
    ctr DOUBLE COMMENT '点击率（%）',
    cpc DOUBLE COMMENT '单次点击成本',
    cpm DOUBLE COMMENT '千次展示成本',
    installs BIGINT COMMENT '安装数，脚本按渠道挑一个：Facebook 优先 mobile_app_install 否则 omni；TikTok 优先 app_install 否则 skan；Google 为 DOWNLOAD 类别转化。insights 为 null 时为 0。不要和 conversions 相加',
    conversions DOUBLE COMMENT '平台主转化次数，不一定是安装。TikTok：insights.conversion；Google：insights.conversions（可能带小数）；Facebook 无对应字段为空。不要和 installs 相加',
    purchase_cnt BIGINT COMMENT '付费次数，不是金额。Facebook：App 付费 fb_mobile_purchase；TikTok：insights.purchase；Google 无单独付费次数为空',
    purchase_value DOUBLE COMMENT '付费金额',
    revenue DOUBLE COMMENT '基于af付费归因事件关联统计得到的 付费金额',
    roas DOUBLE COMMENT 'ROAS = revenue/spend',
    new_revenue DOUBLE COMMENT '基于af付费归因事件关联统计得到的 新用户付费金额'
)
PARTITIONED BY (
    pt STRING COMMENT '分区日期，yyyyMMdd，北京时间（因为投放账号都是挂在北京时区下）'
)
STORED AS aliorc TBLPROPERTIES ('columnar.nested.type'='true', 'comment'='投放转化统计') LIFECYCLE 36500;
