-- dwd_trade_aliyun_bill_di
-- 由 src.sync_schema.py --etl 从 DataWorks 拉取（项目 sitindw），**不要手工编辑**。
-- 这是口径的权威来源：表结构说字段怎么存，这里说字段怎么算出来的。

-- 阿里云实例账单明细：每日更新（发布生产后自动指向 sitindw，开发环境可测试）
-- 回滚刷新最近 15 天（与 ODS 的 15 天窗口一致：当月账单每天在变、近半月会被退款/调账回溯），动态分区写入。
-- 加工内容：清洗 product_name 中的特殊空格（U+00A0 -> 普通空格）；字段名按数仓规范统一（类型 _type / 时间 _time / 金额 _amount）。
-- 多账号：透传 source_account 标识账号归属；表已存在时需先执行一次：alter table dwd_trade_aliyun_bill_di add columns (source_account string comment '来源账号（配置里的 name，多账号时区分归属）');
-- 归属过滤：只保留我司花费 —— alibabacloud1 / alibabacloud2 全量；alibabacloud3（对方账号）只保留 API Key 5886370（我司在使用）的部分。5886370 不再是唯一 Key 时，改下面过滤条件。

create table if not exists dwd_trade_aliyun_bill_di
(
    billing_cycle           string        comment '账期，yyyy-MM',
    billing_time            string        comment '账单日期，yyyy-MM-dd',
    product_code            string        comment '产品代码',
    product_name            string        comment '产品名称（已清洗特殊空格）',
    product_detail          string        comment '产品明细',
    product_type            string        comment '产品类型',
    commodity_code          string        comment '商品代码',
    pip_code                string        comment '计费产品代码',
    subscription_type       string        comment '订阅类型：Subscription/PayAsYouGo',
    item_type               string        comment '账单类型：SubscriptionOrder/PayAsYouGoBill/Refund/Adjustment/WipeZero',
    billing_item            string        comment '计费项',
    billing_type            string        comment '计费类型',
    instance_id             string        comment '实例ID',
    instance_spec           string        comment '实例规格',
    instance_config         string        comment '实例配置',
    instance_nick_name      string        comment '实例昵称',
    region                  string        comment '地域',
    zone                    string        comment '可用区',
    internet_ip             string        comment '公网IP',
    intranet_ip             string        comment '私网IP',
    resource_group          string        comment '资源组',
    cost_unit               string        comment '财务单元（未分配时为 Not Allocated）',
    tag                     string        comment '标签',
    account_id              string        comment '账号ID',
    currency                string        comment '币种',
    list_price              decimal(19,4) comment '单价',
    list_price_unit         string        comment '单价单位',
    pretax_gross_amount     decimal(19,4) comment '官网价',
    discount_amount         decimal(19,4) comment '优惠金额',
    coupon_amount           decimal(19,4) comment '优惠券抵扣金额',
    resource_package_amount decimal(19,4) comment '资源包抵扣金额',
    pretax_amount           decimal(19,4) comment '应付金额',
    usage                   string        comment '用量',
    usage_unit              string        comment '用量单位',
    service_period          string        comment '服务周期',
    service_period_unit     string        comment '服务周期单位',
    source_account          string        comment '来源账号（配置里的 name，多账号时区分归属）'
)
comment '阿里云实例账单明细'
partitioned by (pt string comment '数据日期，yyyyMMdd')
stored as aliorc
tblproperties ('columnar.nested.type' = 'true')
lifecycle 36500;

insert overwrite table dwd_trade_aliyun_bill_di partition (pt)
select
    billing_cycle,
    billing_date as billing_time,
    product_code,
    replace(product_name, chr(160), ' ') as product_name,
    product_detail,
    product_type,
    commodity_code,
    pip_code,
    subscription_type,
    item as item_type,
    billing_item,
    billing_type,
    instance_id,
    instance_spec,
    instance_config,
    nick_name as instance_nick_name,
    region,
    zone,
    internet_ip,
    intranet_ip,
    resource_group,
    cost_unit,
    tag,
    owner_id as account_id,
    currency,
    list_price,
    list_price_unit,
    pretax_gross_amount,
    invoice_discount as discount_amount,
    deducted_by_coupons as coupon_amount,
    deducted_by_resource_package as resource_package_amount,
    pretax_amount,
    usage,
    usage_unit,
    service_period,
    service_period_unit,
    source_account,
    pt
from sitindw.ods_trade_aliyun_bill_di
where pt between date_format(dateadd(to_timestamp('${bizdate}', 'yyyyMMdd'), -14, 'dd'), 'yyyyMMdd') and '${bizdate}'
  and (source_account in ('alibabacloud1', 'alibabacloud2') or (source_account = 'alibabacloud3' and split_part(instance_id, ';', 1) = '5886370'))
;
