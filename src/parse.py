"""[1] 意图解析：自然语言 → 结构化槽位。

为什么这一步用 LLM：自然语言的表达无穷——"拆一下""看下""最近""近七天""上周到今天""上个月同期"，
规则枚举不完。但输出必须是严格的结构化 JSON，好让下游代码处理。

注意：这里只解析出**时间表达式**，不换算成日期——换算归 src/partition.py，那是纯计算。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from src.catalog import KnowledgeBaseError, load_entities, normalize_name
from src.llm import LLMClient, complete_json
from src.models import EntitySlot, Intent, TimeSlot
from src.partition import resolve_time, today_in

logger = logging.getLogger(__name__)

#: 首步理解要分流的四类请求。`knowledge` 走知识工具，`attribution` 进归因 harness，
#: `other` 只回一句话；只有 `data` 需要真实取数。
REQUEST_TYPES = ("data", "knowledge", "attribution", "other")
#: 时间状态：本轮显式给出 / 从上一轮继承 / 确实没提 / 需要澄清。
TIME_STATUSES = ("explicit", "inherited", "absent", "clarify")
#: 知识工具支持的查询类型（与 `src/tools/query_knowledge.py` 保持一致）。
KNOWLEDGE_KINDS = (
    "tables", "table_fields", "metric_list", "metric_detail", "catalog", "app_list",
)
#: 首步理解调用在系统提示末尾的标记。首步与工具内部的解析共用同一份提示词，
#: 测试桩靠它区分"这是首步"和"这是首个工具调用的解析"，避免把同一条问句的
#: 意图队列消耗两次；真实模型不受影响。
ENTRY_SYSTEM_SUFFIX = "\n\n【首步理解】"

#: 飞书表格/文档链接：内容不在数据库里，先明确说读不了，别让下游当时间/指标去猜。
_EXTERNAL_SHEET_LINK = re.compile(
    r"https?://[^\s]*feishu\.cn/(?:sheets|wiki|docx)/", re.IGNORECASE,
)


class UnderstandingError(ValueError):
    """首步理解的**模型输出可用但语义不成立**。

    和 `LLMError`（JSON 都解析不出来）分开：这里能给出比"模型坏了"更具体的
    提示——类型不认识、时间没读懂、槽位自相矛盾。上层把它原样交给用户，
    并保证**一次取数 SQL 都不执行**。
    """


@dataclass
class Understanding:
    """Web/CLI 自然语言首步的产物：请求类型 + 现有 Intent 槽位 + 追问标记。"""

    request_type: str
    intent: Intent
    is_followup: bool = False
    time_status: str = "absent"
    time_fragment: str = ""
    knowledge_kind: str = ""
    knowledge_target: str = ""
    reply: str = ""
    raw: dict = field(default_factory=dict)


def _flatten(text: str) -> str:
    """去掉空白，用于"模型给的原话片段是否真的出现在问句里"的比对。"""
    return re.sub(r"\s+", "", text or "")


def _time_key(text: str) -> str:
    """时间表达式的比较键：空白与句读不改变口径。"""
    return re.sub(r"[\s，。,.；;、!?！？：:…⋯]+", "", text or "")

#: 首问和追问共用的时间写法。两处 prompt 必须引用同一份，否则一边要求"原样抄"、
#: 另一边要求"归一化"，模型只能猜该听哪一条。
_TIME_GUIDANCE = """时间写法的统一要求（time.expr 都按它处理）：
- 代码支持的相对时间：今天、昨天、前天、本周、上周、本月、上月（也写作上个月、上一个月）、
  本季度、上季度、今年、去年、近N天（近/最近/过去N天，也写作近N日 / 近N周）、
  近N个月、近N年、近半年。
- 用户的口语相对时间要归一成上面的写法，并**保持单位语义**（说月就归一成「近N个月」，不要折成天）：
  「最近一个月」「近一月」→「近1个月」；「往前数俩月」「过去两个月」「过去2月」
  「过去 2 月」→「近2个月」；「最近半年」「近半年」→「近6个月」；
  「最近一年」「近一年」→「近12个月」；「过去30天」「近30天」「过去三十天」→「近30天」。
- 「前2月」有歧义（前两个月 / 前面的 2 月），保留原话，不要改写成「近2个月」。
- 单独写「2月」是点名的那个自然月（完整月），不要折算成滚动月；年份由代码按基准日补。
- 具体日期和写明起止的区间**保留原话**（如 2026-09-20、9月1日到9月15日、2026年1月到3月、
  上月7日），不要自行补年份，也不要换算成绝对日期。区间只写一端（如「从3月到」）时也保留
  原话，由服务提示补全，不要替用户猜另一端。
- 「9月1日以来」「9月1日起」「9月1日开始」「9月1日至今」是**明确的开口区间**
  （从起点到已产出的最后一天），保留原话，不要改写成单日、也不要补上另一端。
- 数量本身非法的相对时间（如「近-2日」「近1.5月」「过去一月半」）保留原话，
  不要替用户改成别的日期或窗口。
- 用户没说时间时留空；说了但看不出明确口径的时间（如「最近」「那次大促」）保留原话，让服务提示澄清。"""

SYSTEM = """你是一个数据取数请求的解析器。把用户的问题拆成结构化槽位。

只输出一个 JSON 对象，字段如下：
{
  "request_type": "data|knowledge|attribution|other",
  "metric": "指标名，用最通用的叫法（如 dau、充值金额、订阅金额）",
  "entity": {"type": "app|channel|country|none", "value": "用户提到的实体名，没有就空字符串"},
  "time": {
    "expr": "时间表达式：相对时间按「时间写法」归一化，具体日期和区间保留原话",
    "status": "explicit|inherited|absent|clarify",
    "fragment": "用户原话里的时间片段，逐字抄写；没有时间就空字符串"
  },
  "dimensions": ["要拆解的维度，按用户原话填，如 产品 / 国家 / 操作系统"],
  "filters": ["新用户、仅ios、平台为ios或安卓、支付小时为8点等额外筛选原话；没有则空数组"],
  "attribution": false,
  "knowledge": {"kind": "tables|table_fields|metric_list|metric_detail|catalog", "target": "表名或指标名"},
  "reply": "request_type=other 时给用户的一句简短回复；其他类型留空"
}

request_type 的判定：
- "data"：要一个具体数值、趋势或按维度拆开的数。例如「昨天各产品通话收入」「最近一个月各app的收入」。
  只问「某个字段按天/按月的量」也是 data，即使问句里带「字段」两个字。
- "knowledge"：问指标口径/定义、表结构/字段、有哪些指标、数据字典。例如
  「通话收入怎么算」「这张表有哪些字段」「有哪些指标可以用」。问知识时 metric 可以是提到的指标。
- "attribution"：问某个指标**为什么**涨跌、什么原因、怎么回事。只要用户在问原因就是这一类。
- "other"：寒暄、与取数无关、明确不支持的请求。

time.status 的判定：
- "explicit"：这一句自己说了时间。fragment 必须逐字抄用户原话里的时间片段（含括号注记，
  如「2023年12月到2月（含2月）」），expr 写归一化后的表达式。
- "inherited"：这一句没说时间、是同会话的追问，沿用上一轮的时间。expr 留空，fragment 留空。
- "absent"：确实没提时间，也不是追问。expr 与 fragment 都留空，默认值由代码决定。
- "clarify"：提了时间但说不完整/有歧义/数量非法（如「最近」「9月1日-」「近0天」「截止9月25日」）。
  expr 保留原话，fragment 抄原话；不要替用户补一个合法区间。
- 代码会以 fragment 为准重新解析时间。**不要把用户没说过的时间写进 expr**：
  原话有明确日期/区间/注记时必须逐字保留，不要自行补年份或换算成绝对日期。
- 追问这一句明确给了新时间时 status 必须是 explicit（新时间优先）；只有确定没改时间才 inherited。

规则：
1. metric 只填指标本身，不要把时间和维度混进去。"昨天各产品通话收入" 的 metric 是 "通话收入"，
   dimensions 是 ["产品"]。
2. 用户没说时间时，time.expr 留空字符串——不要自己假设。默认值由代码决定。
3. dimensions 只在用户明确要求"拆""按…分""分组"时才填，否则给空数组。
   **按用户的原话填，不要翻译成英文，也不要猜库里的字段名**——字段名由代码查卡片映射。
   **时间粒度也算拆解**：用户说「按月汇总」「按天看」「按年拆」时，把「月」「天」「年」
   原样填进 dimensions。代码认这些词（日/周/月/季/年）并自己算分组表达式，
   不需要知识库里的卡片声明过——所以别把它们丢掉，也别自己翻译成 SQL 函数。
4. 库名、项目名、表名不是实体（如 sitindw），不要填进 entity。
   **entity 是"具体的某一个"有名字的对象**（haven、Facebook、美国），
   而 **"各渠道""所有产品""各app""按国家"这类泛指是拆解维度，填 dimensions 不填 entity**。
   判断方法：能不能换成"=某个值"？能 → entity；是"每个都列出来" → dimension。
6. 用户问的是派生指标（付费率、留存率、转化率），metric 就照填——代码会判断知识库里有没有。
7. 不确定的字段留空，不要编。
   具体日期必须保留原话，包括中文数字日期，不能自行补年份或换算成具体日期；
   相对时间按「时间写法」归一化。
   「8点」「下午3点」这类小时不是日期，不要写进 time；它是筛选（如「支付小时为8点」），放 filters。
   例如「昨天下午3点的支付金额」→ time={"expr":"昨天","status":"explicit","fragment":"昨天"}、
   filters=["支付小时为15点"]。
   例如「按支付拆」只填 dimensions=["支付"]，不能替用户选择支付方式、支付渠道或支付来源。
   平台（苹果端、安卓）、新老用户等是 filters，不是具名 app 实体。
   明确列举某维度的值时，必须限定在这些值。例如「ios和安卓分别充值多少」应同时填
   dimensions=["平台"]、filters=["平台为ios或安卓"]，不能把 unknown 等其他平台也查出来。
   指定多个产品或渠道时，entity.value 用数组完整保留，不能只取其中一个；
   「haven和sitin分别充值多少」应填 entity={"type":"app","value":["haven","sitin"]}，
   dimensions=["产品"]。单个对象仍用字符串。
   数值比较也必须放 filters，等于不能漏掉；保留「单笔/每笔」限定，不能改写成汇总筛选。
   「单笔支付金额等于12.34的金额合计」→ filters=["单笔支付金额等于12.34"]；
   「各产品支付金额等于200」→ dimensions=["产品"]、filters=["支付金额等于200"]。
8. attribution 填 true 当用户问的是**某个指标为什么变**："为什么跌/涨""是什么原因"
   "怎么回事""是谁导致的""分析一下为什么"。只是要一个数（"9月收入多少"）不填。
   注意：问"有哪些表""某个字段是什么意思"是**查结构**，不是归因，不填。
9. knowledge.kind 只在 request_type=knowledge 时填：有哪些表 → tables；某张表的字段 →
   table_fields（target 填表名）；有哪些指标 → metric_list；某个指标的口径 → metric_detail
   （target 填指标名）；都要 → catalog。target 不确定就留空，由代码提示用户补充。

""" + _TIME_GUIDANCE + """


只输出 JSON，不要解释文字，不要 markdown 代码块。"""


FOLLOWUP_SYSTEM = """你是一个数据取数请求的解析器。用户在同一个会话里连续提问，
你要判断这一句是**接着上一轮问**，还是**换了新话题**。

只输出一个 JSON 对象：
{
  "is_followup": true 或 false,
  "request_type": "data|knowledge|attribution|other",
  "metric": "...",
  "entity": {"type": "app|channel|country|none", "value": "..."},
  "time": {
    "expr": "时间表达式：相对时间按「时间写法」归一化；这一句没说时间才继承上一轮",
    "status": "explicit|inherited|absent|clarify",
    "fragment": "用户这一句里的时间原话，逐字抄写；没有就空字符串"
  },
  "dimensions": [...],
  "filters": null 或 ["合并后的额外筛选原话"],
  "query_options_changed": true 或 false,
  "attribution": false,
  "knowledge": {"kind": "tables|table_fields|metric_list|metric_detail|catalog", "target": "表名或指标名"},
  "reply": "request_type=other 时给用户的一句简短回复；其他类型留空"
}

request_type 的判定：
- "data"：要具体数值、趋势或按维度拆开的数。
- "knowledge"：问指标口径/定义、表结构/字段、有哪些指标、数据字典。
- "attribution"：问某个指标为什么涨跌/什么原因/怎么回事。
- "other"：寒暄、无关或不支持的请求。

time.status 的判定：
- "explicit"：这一句自己说了时间；fragment 逐字抄用户原话里的时间片段（含括号注记）。
- "inherited"：这一句没说时间、接着上一轮问，沿用上一轮时间；expr 与 fragment 留空。
- "absent"：确实没提时间，也不是追问。
- "clarify"：提了时间但说不完整/有歧义/数量非法；保留原话，不要补一个合法区间。
- 代码会以 fragment 为准重新解析。**不要补用户没说过的时间**；原话有明确日期/区间/注记时逐字保留。

规则：
1. 接着问 → is_followup=true，输出**合并后的完整槽位**：四个字段都要填，
   用户没改的从上一轮继承。
2. 换话题 → is_followup=false，当作全新问题解析，不要继承上一轮任何东西。
3. 判断标准是**这句话能不能单独成立**：
   - "近7天呢" 单独看没说指标 → 接上上一轮
   - "只看 sitin" 没说指标和时间 → 接上上一轮，只覆盖实体
   - "换成投放花费" 说了指标但没说时间 → 接上上一轮的时间
   - "昨天投放花费多少" 指标和时间都齐 → 新话题
4. **这一句明确说了时间时，以这一句为准**，不要继承上一轮的时间表达式——用户两天后再问
   "昨天"，指的是另一天；说了时间就按「时间写法」归一化，status=explicit。这一句没说时间，
   才继承上一轮已经归一化的表达式（status=inherited，expr 留空）。
5. metric 必须填【已录入的指标】里的英文指标名，不要填别名。
6. **dimensions 按用户原话填，不要增加没要求的分组。** 同一指标未改变分组时填 null；
   "换成投放花费"只换指标、没要求拆解，dimensions 填空数组，
   不要因为换了指标就顺手补上几个看起来合理的维度。
   **时间粒度（按月/按天/按周/按季/按年）也算拆解**，按原话填进 dimensions。
7. **"各渠道""各产品""各app"这类泛指是 dimensions，不是 entity。**
   entity 是"具体的某一个"（haven、Facebook）；"每个都列出来"是 dimension。
8. **用户说"总的""整体的""全部的""所有产品加起来""全平台""全渠道"时，必须清掉上一轮的
   entity 和 dimensions。**
   这是最容易出错的地方：上一轮问了「haven 的支付金额」，这一句说「那总的呢」，
   如果不把 entity 清成 null，用户拿到的还是 haven 的数，他会以为系统答错了。
   同理"不分产品""不要拆"也要清 dimensions。
9. **时间可以是一段区间**：用户写「9月1日到9月15日」「2026-09-01~2026-09-15」
   「2026年1月到3月」时，time.expr 原样抄下来——不要自己换算成"近N天"之类的说法，
   代码认区间端点（天/月/年都能当端点）。
10. **attribution 接着上一轮**：上一轮在归因、这一句只是换了时间或实体
    （「那8月呢」「只看 haven」），attribution 继续填 true、request_type=attribution；
    这一句换了指标或换了话题，填 false。
11. **filters 是额外筛选，与 entity 和 dimensions 独立。** 没改筛选时填 null，代码继承；
    修改筛选时输出完整列表，明确去掉筛选才填 []。例如上一轮 filters=["新用户"]，
    「近7天呢」「按天看看」都填 null；「那老用户呢」改为 ["老用户"]；
    「把新老用户都算上」改为 []，但仍保留 haven 等产品实体、时间和分组。
    不要把 entity、时间或分组重复写进 filters；多个值的或条件放在一条里，如「平台为ios或安卓」。
12. 同一指标只换时间、实体或筛选时，未改变的 dimensions 填 null，代码继承；
    「合起来」「不拆分」才清为 []；「合起来」保留已选产品或渠道，明确要求全平台才清实体。
    「不分系统，按产品汇总」填 ["产品"]。
13. 一句已经包含新指标和明确时间时，即使以「换成」开头也视为新话题，
    不继承旧筛选或实体。例如从 Facebook 的投放回报换成「昨天的充值总额」，
    应查全平台昨天的支付金额，不能继承 Facebook 广告渠道。
14. 具体日期和区间保留原话，不要补年份；相对时间按「时间写法」归一化。
    「8点」「下午3点」这类小时是筛选，不是日期，不要放进 time。
    「昨天下午3点」→ time 只留「昨天」，小时放 filters（如「支付小时为15点」）。
    系统、手机系统等维度保留原话；「按支付拆」不能猜成支付方式。
    多个产品或渠道用 entity.value 数组，逐个保留。
15. 只改时间、产品或分组时 query_options_changed=false；修改额外筛选、排序、Top N
    或聚合值条件时填 true。这个标志决定是否复用已经确认的查询参数。
16. knowledge.kind 只在 request_type=knowledge 时填；target 不确定就留空，由代码提示补充。

""" + _TIME_GUIDANCE + "\n"


def _followup_user(question: str, previous: Intent, cards, today: date | None) -> str:
    """追问（含首步理解）共用的 user prompt：上一轮槽位 + 这一句 + 指标别名。"""
    import json as _json

    prev_summary = {
        "metric": previous.metric,
        "entity": previous.entity.model_dump() if previous.entity else None,
        "time": {"expr": previous.time.expr},
        "dimensions": previous.dimensions,
        "filters": previous.filters,
        "query_plan": previous.plan.model_dump() if previous.plan else None,
        # 上一轮是不是在问原因。`FOLLOWUP_SYSTEM` 要求"接着上一轮的归因"，
        # 但上一轮的 attribution **从来没喂给它**——模型只能猜。不带上它的话，
        # 「那9月12到9月20呢」这种既没有归因词、又看不出上一轮在问什么的追问，
        # 会被判成普通取数（工具回一个数字，而不是接着分析）。
        "attribution": previous.attribution,
    }
    return (
        _date_hint(today)
        + f"【上一轮的槽位】\n{_json.dumps(prev_summary, ensure_ascii=False)}\n\n"
        f"【用户这一句】\n{question}"
        + _metric_hint(cards)
        + "\n\n只输出 JSON，不要解释文字，不要 markdown 代码块。"
    )


def _apply_followup_slots(
    intent: Intent, data: dict, previous: Intent, is_followup: bool
) -> None:
    """追问槽位兜底：模型漏填的字段从上一轮继承。`parse_followup` 与首步理解共用。"""
    if not is_followup or intent.metric != previous.metric:
        return
    if data.get("filters") is None:
        intent.filters = list(previous.filters)
    if data.get("dimensions") is None:
        intent.dimensions = list(previous.dimensions)
    if (
        data.get("query_options_changed") is False and previous.plan is not None
        and intent.filters == previous.filters
    ):
        intent.plan = previous.plan.model_copy(deep=True)
        if data.get("dimensions") is not None and intent.dimensions != previous.dimensions:
            from src.partition import normalize_time_grain

            intent.plan.order_by = "time" if any(
                normalize_time_grain(dimension) for dimension in intent.dimensions
            ) else "metric"
            intent.plan.descending = None


def parse_followup(
    question: str,
    previous: Intent,
    llm: LLMClient,
    model: str,
    cards,
    today: date | None = None,
) -> tuple[Intent, bool]:
    """把这一句和上一轮的槽位合并。返回 (合并后的意图, 是否是追问)。"""
    user = _followup_user(question, previous, cards, today)
    data = complete_json(llm, system=FOLLOWUP_SYSTEM, user=user, model=model, max_tokens=800)
    # 模型把布尔写成字符串时 `bool("false")` 是 True —— 会被强制继承上一轮的
    # 指标/实体/时间，而用户明明换话题了。走 `_truthy` 读对。
    is_followup = _truthy(data.get("is_followup", True))
    # **三个槽位都要有兜底，不能只有 metric。** 模型把"用户没改的槽位"漏掉不填是常事
    # （提示词里的规则 1 说了要继承，它没照做），而漏填的下场是**静默换口径**：
    # `time.expr` 空串被 `resolve_time("")` 当成"没指定"默认到昨天，entity 为空则
    # 不加任何过滤——用户以为还在看 haven 的近 7 天，拿到的却是全平台、昨天的数，
    # 而返回的消息里没有任何提示。`_entity_filter_error` 那条硬拦截只覆盖
    # "实体落不到卡片上"，覆盖不到这里。
    intent = _to_intent(
        data,
        fallback_metric=previous.metric if is_followup else "",
        fallback_entity=_entity_to_inherit(question, previous) if is_followup else None,
        fallback_time=previous.time if is_followup else None,
    )
    _validate_entity_evidence(
        intent, question,
        _entity_to_inherit(question, previous) if is_followup else None,
        cards, is_followup=is_followup,
    )
    # 归因意图跟着上一轮走（"9月为什么跌" → "那8月呢" 还是要归因）
    intent.attribution = _truthy(
        data.get("attribution", previous.attribution if is_followup else False)
    )
    _apply_followup_slots(intent, data, previous, is_followup)
    _normalize_platform_entity(intent, question, previous if is_followup else None)
    _normalize_platform_filters(intent, question)
    return intent, is_followup


#: 平台词的**名字边界**匹配：`iOSX` 不能命中 `ios`（否则「iOSX 的支付金额」会被
#: 当成只查 iOS，静默丢掉 X 后缀那批数据）。
_PLATFORM_MENTION = re.compile(
    r"(?<![a-z])(?:ios|android|苹果(?:端)?|安卓(?:端)?)(?![a-z])", re.IGNORECASE,
)
#: 平台词前面同一小句内的否定语素（「不要 iOS」「排除安卓」「除了（iOS）」）。
#: 「别」不能单列：它会把「特别想看 iOS」「格外关注 iOS」误判成排除。
_PLATFORM_NEGATION_BEFORE = re.compile(
    r"(?:不要|不想|不看|不查|不算|不想要|不需要|不考虑|排除|除了?|不含|不包括|剔除|去掉|移除|非)"
    r"[^。，,；;？！!?\n]{0,10}$"
)
_PLATFORM_NEGATION_AFTER = re.compile(r"^\s*(?:除外|之外|以外|以外的)")
_PLATFORM_NEGATIVE_FILTER = re.compile(
    r"<>|!=|\bnot\s+in\b|\bnot\s+like\b|不为|不是|不在|排除|不含|不要",
    re.IGNORECASE,
)


def _platform_negated(question: str, value: str) -> bool:
    """原话里这个平台词是不是被否定了（「不要 iOS」「安卓除外」）。"""
    for match in _PLATFORM_MENTION.finditer(question):
        token = match.group(0).lower()
        normalized = {"苹果": "ios", "苹果端": "ios", "安卓": "android", "安卓端": "android"}.get(
            token, token,
        )
        if normalized != value:
            continue
        before = re.split(r"[。，,；;？！!?\n]", question[: match.start()])[-1]
        if _PLATFORM_NEGATION_BEFORE.search(before):
            return True
        if _PLATFORM_NEGATION_AFTER.match(question[match.end():]):
            return True
    return False


def _normalize_platform_entity(intent: Intent, question: str, previous: Intent | None = None) -> None:
    """模型偶尔把 iOS/Android 填成产品；原话明确提到时归回平台筛选。

    **否定平台绝不能反转成正向。** 「不要 iOS 的支付金额」曾经被确定性地改写成
    「平台限定为 ios」——用户排除的正是这个平台，结果却只看它，而界面完全正常。
    模型已经给出否定筛选（`<>` / `not in`）时保留；没有否定筛选就澄清、零执行，
    不能静默查全平台（那会把被排除项也算进去）。
    """
    entity = intent.entity
    if entity is None or entity.type.lower() not in ("app", "platform", "os"):
        return
    values = entity.value if isinstance(entity.value, list) else [entity.value]
    platforms = [value.strip().lower() for value in values]
    aliases = {
        "ios": ("ios", "苹果", "苹果端"),
        "android": ("android", "安卓", "安卓端"),
    }
    if not platforms or any(
        value not in aliases
        or not any(
            re.search(rf"(?<![a-z]){alias}(?![a-z])", question, re.IGNORECASE)
            for alias in aliases[value]
        )
        for value in platforms
    ):
        return
    negated = [value for value in platforms if _platform_negated(question, value)]
    if negated:
        # 否定平台：只保留模型自己写出的否定筛选，绝不补正向限定。
        intent.entity = None
        intent.plan = None
        if any(_PLATFORM_NEGATIVE_FILTER.search(str(item)) for item in intent.filters):
            return
        raise UnderstandingError(
            f"你在排除平台「{'、'.join(negated)}」，但没有说明排除后要查哪些平台；"
            f"本次没有执行取数。请明确改成「排除 iOS，只看安卓」这样的条件，"
            f"或去掉平台限定后重试。"
        )
    intent.entity = previous.entity.model_copy(deep=True) if previous and previous.entity else None
    intent.filters.append("平台限定为" + "或".join(platforms))
    intent.plan = None


_PLATFORM_VALUE = {
    "ios": "ios", "android": "android", "苹果": "ios", "苹果端": "ios",
    "安卓": "android", "安卓端": "android",
}
_PLATFORM_POSITIVE_FILTER = re.compile(
    r"限定为|限定在|只看|仅看|只要|平台为|平台是|平台="
)
#: 原话里的正向平台焦点（「只看/仅限/只要」）。用于判断「除了 iOS，只看安卓」
#: 是否已经给出了明确的正向目标。
_PLATFORM_POSITIVE_FOCUS = re.compile(
    r"只看|仅看|只要|只统计|仅统计|只查|仅查|只留|仅留|只限|仅限|限定(?:为|在|于)?",
    re.IGNORECASE,
)


def _normalize_platform_filters(intent: Intent, question: str) -> None:
    """模型把平台限定写进 `filters` 时也要检查否定语义。

    `_normalize_platform_entity` 只处理 entity 槽位；真实模型常把「除了 iOS」
    写成 `filters=['平台限定为ios']`——方向完全反了，而 SQL 会照常执行。
    有否定、却没有否定筛选时澄清（0 执行）；有正向筛选则先移除再由调用方
    决定是否能从原话里得到明确的正向焦点。
    """
    tokens = [match.group(0).lower() for match in _PLATFORM_MENTION.finditer(question)]
    if not tokens:
        return
    values = list(dict.fromkeys(_PLATFORM_VALUE.get(token, token) for token in tokens))
    negated = [value for value in values if _platform_negated(question, value)]
    if not negated:
        return
    filters = [str(item) for item in intent.filters]
    if any(
        _PLATFORM_NEGATIVE_FILTER.search(item)
        and any(token in normalize_name(item) for token in negated)
        for item in filters
    ):
        return
    # 去掉与否定相反的正向平台筛选（「除了 iOS」最怕被写成「平台限定为 ios」）。
    intent.filters = [
        item for item in filters
        if not (
            _PLATFORM_POSITIVE_FILTER.search(item)
            and any(token in normalize_name(item) for token in negated)
        )
    ]
    # 「除了 iOS，只看安卓」这类原话已经给出正向焦点，允许继续。
    if _PLATFORM_POSITIVE_FOCUS.search(question) and any(
        _PLATFORM_VALUE.get(token, token) not in negated for token in tokens
    ):
        return
    raise UnderstandingError(
        f"你在排除平台「{'、'.join(negated)}」，但没有给出否定筛选；"
        f"本次没有执行取数。请明确说「排除 iOS，只看安卓」或「platform 不为 iOS」，"
        f"不要用正向的「平台限定为」表达排除。"
    )


#: 用户明确"不要实体"的说法。命中时**不继承**上一轮的实体。
#:
#: 为什么需要这串词：用户说「那总的呢」时模型会把 entity 清成 null，而模型漏填
#: （没照规则 1 继承）时**也是 null**——JSON 里长得一模一样，只能靠原话把
#: "这一句压根不想要实体"和"这一句没提实体"分开（FOLLOWUP_SYSTEM 规则 8 说的
#: 就是前一种情形）。混起来的后果是静默错数：用户要全平台总数，拿到的却是上一轮
#: 那个 app 的数，而消息里看不出区别。
#: 只在模型**没给出**实体时才查这串词，所以误伤面很小。
#: 「全平台」「全渠道」这类也要收：它们和「总的」是同一件事的另一种说法，
#: 漏掉的话用户要全平台、拿到的还是上一轮那个 app 的数。
#:
#: **「不分」「不拆」不属于这里**：它们说的是"不要分组"，不是"不要实体"。
#: 「那不分产品了」只该清掉 dimensions，上一轮的 haven 必须保留——否则用户从
#: "haven 各产品"退到"haven 合计"，拿到的却是全平台合计，而界面看不出区别。
_NO_ENTITY_MARKERS = (
    "总的", "整体", "全部", "所有", "都算", "总共", "一共",
    "全平台", "全渠道", "全量", "全网", "全地区",
)


def _entity_to_inherit(question: str, previous: Intent) -> EntitySlot | None:
    """追问时可以从上一轮继承的实体；没有可继承的、或用户明确不要实体时返回 None。"""
    if previous.entity is None:
        return None
    scope = re.sub(
        r"(?:新老用户|新老客)(?:都算上|一起看)?|(?:所有|全部)(?:用户|客户)|不分(?:系统|平台)",
        "", question,
    )
    if any(marker in scope for marker in _NO_ENTITY_MARKERS):
        return None
    return previous.entity


def _entity_in_dictionary(kind: str, value: str) -> bool:
    """这个值是不是业务字典里的 key/value（大小写与空白归一后比较）。"""
    try:
        _column, entries = load_entities(kind)
    except KnowledgeBaseError:
        return False
    needle = normalize_name(value)
    return any(
        normalize_name(str(entry.key)) == needle or normalize_name(str(entry.value)) == needle
        for entry in entries
    )


#: 会被模型误填进实体槽位的裸指标词。只收**整词**，不做子串匹配：
#: `ROI` 是 `android` 的子串、`女端` 是 `女端收入` 的子串，按子串判断会把
#: Android 平台实体和「女端用户」限定词一起丢掉——那会让查询静默变成全平台。
_METRIC_ENTITY_STEMS = frozenset({
    "活跃", "收入", "营收", "流水", "利润", "花费", "退款", "支付", "订阅", "充值",
    "投放", "成本", "消耗", "客单价", "留存", "转化",
})


def _metric_word(value: str, cards) -> bool:
    """这个值是不是指标名/别名（整词）——「活跃」不是 app。"""
    needle = normalize_name(value)
    if not needle:
        return False
    if needle in _METRIC_ENTITY_STEMS:
        return True
    for card in cards:
        for alias in [card.metric, *card.aliases]:
            if needle == normalize_name(alias):
                return True
    return False


def _validate_entity_evidence(
    intent: Intent, question: str, fallback_entity: EntitySlot | None, cards, *,
    is_followup: bool,
) -> None:
    """模型给的实体必须有原话证据，否则丢弃（追问退回上一轮或 None）。

    真实事故：上一轮没有任何实体，用户问「那这个呢」，模型返回
    `entity={app: haven}`，代码原样接受后，之后连着三轮「换成上周」「只看安卓」
    「收入」都带着 haven 过滤——每个数字都少了一批用户，而界面完全正常。
    另一类：问「活跃」时模型把指标词填进实体，用户看到「业务字典里没有『活跃』」。

    证据只有三种：原话里出现这个值、原话里出现字典 key、或它就是上一轮继承来的
    实体。指标词/别名而字典里没有的值一律不算实体（「活跃」）。
    追问里没有证据的实体一律丢弃（退回 fallback 或 None）；首问保留模型给出的
    字典实体（首步理解可能带了用户在此前语境里确认过的产品），首问里**字典里
    也没有**的值也留给下游实体解析明确报错——两者都不会静默执行全量。
    """
    entity = intent.entity
    if entity is None:
        return
    haystack = normalize_name(question)
    values = entity.value if isinstance(entity.value, list) else [entity.value]
    kept: list[str] = []
    for value in values:
        text = _clean_slot(value)
        needle = normalize_name(str(text))
        if not needle:
            continue
        in_dictionary = _entity_in_dictionary(entity.type, text)
        if _metric_word(text, cards) and not in_dictionary:
            continue
        grounded = needle in haystack
        if not grounded and needle in ("ios", "android"):
            # 「换成安卓」里的平台值是中文，不能按英文 needle 判成无证据。
            grounded = any(
                alias in haystack
                for alias in (("ios", "苹果", "苹果端") if needle == "ios"
                              else ("android", "安卓", "安卓端"))
            )
        if grounded or (fallback_entity is not None and _same_entity_value(
            fallback_entity, text,
        )):
            kept.append(text)
        elif is_followup:
            # 追问里凭空出现的实体一律不继承；退回上一轮（fallback）或 None。
            continue
        else:
            kept.append(text)
    if kept:
        intent.entity = entity.model_copy(
            update={"value": kept if isinstance(entity.value, list) else kept[0]}
        )
    else:
        # 追问：退回可继承的上一轮实体（"那这个呢"）；首问：没有就是没有。
        intent.entity = fallback_entity.model_copy() if fallback_entity is not None else None


def _same_entity_value(entity: EntitySlot, value: str) -> bool:
    others = entity.value if isinstance(entity.value, list) else [entity.value]
    needle = normalize_name(str(value))
    return any(normalize_name(str(other)) == needle for other in others)


def _metric_hint(cards) -> str:
    lines = []
    for card in cards:
        if card.aliases:
            lines.append(f"- {card.metric}（也叫：{'、'.join(card.aliases)}）")
        else:
            lines.append(f"- {card.metric}")
    return "\n\n【已录入的指标】\n" + "\n".join(lines)


def _date_hint(today: date | None) -> str:
    from src.partition import today_in

    return f"【本次基准日期】{today or today_in('')}。未指定年份的日期由代码按此基准解析。\n\n"


def _clean_slot(value: object) -> str:
    """槽位值的归一化：`None` / 空串 / "null" 都算没填。

    **`str(None)` 是 `"None"`**——直接对它 `.strip()` 判断真值的话，"没填实体"会变成
    一个名叫「None」的实体，下游拿去查字典，用户收到的是
    「业务字典里没有「None」（none）」。模型在追问里把没有的字段写成 `"value": null`
    是很自然的写法，所以这条必须挡住。
    """
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in ("none", "null") else text


def _truthy(value: object) -> bool:
    """把模型给的"布尔"读对。

    `bool(data.get("is_followup", True))` 在模型把布尔写成**字符串**时会读反：
    `bool("false") is True`。两个后果都是实打实的：

    - `is_followup` 被强制成真 → 继承上一轮的指标 / 实体 / 时间，**用户明明换话题了**；
    - `attribution` 被误开 → 走归因分支，多跑若干条真金白银的 SQL。

    这里只认真正为真的形状；"false"/"0"/"no"/空串一律为假。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "y", "是")
    return bool(value)


def _to_intent(
    data: dict,
    fallback_metric: str = "",
    fallback_entity: EntitySlot | None = None,
    fallback_time: TimeSlot | None = None,
) -> Intent:
    """`fallback_*` 是追问的槽位兜底：模型没给出这个槽位时继承上一轮。

    只在模型**确实没给出**时才兜（`_clean_slot` 把 None / 空串 / "null" 归一成
    "没给"）——用户这一句明说了"昨天"，就不能被上一轮的"近7天"盖掉。
    `parse_intent` 不传这三个参数，行为与以前完全一致。
    """
    entity_raw = data.get("entity") or {}
    entity = None
    if isinstance(entity_raw, dict):
        raw_value = entity_raw.get("value")
        value = (
            [_clean_slot(item) for item in raw_value if _clean_slot(item)]
            if isinstance(raw_value, list) else _clean_slot(raw_value)
        )
        if value:
            entity = EntitySlot(
                type=_clean_slot(entity_raw.get("type")) or "app", value=value
            )
    else:
        value = _clean_slot(entity_raw)
        if value:
            entity = EntitySlot(type="app", value=value)
    if entity is None and fallback_entity is not None:
        # copy 一份：两个 Intent 共享同一个槽位对象的话，下游谁改了都会串到另一轮
        entity = fallback_entity.model_copy()

    time_raw = data.get("time") or {}
    expr = _clean_slot(time_raw.get("expr") if isinstance(time_raw, dict) else time_raw)
    if not expr and fallback_time is not None:
        # **只继承表达式，不带上一轮算好的 resolved 日期**——"昨天"是相对当天的，
        # 每一次都要按当前时间重新解析，继承了日期就等于把时间冻在上一轮（见
        # conversation.py 开头的第 1 条）。
        expr = fallback_time.expr
    time_slot = TimeSlot(expr=expr)

    # 模型偶尔把 metric 填成数组（「净收入和投放花费…盈利」会返回
    # [net_revenue, ug_spend, daily_profit]）。直接 str() 会变成
    # "['net_revenue', ...]" 这种不存在的指标名。复合利润问法优先取
    # daily_profit；其余多指标交给并列守卫澄清，至少保留第一个可解析项。
    raw_metric = data.get("metric")
    metric_value = _clean_slot(raw_metric)
    if isinstance(raw_metric, list):
        names = [name for name in (_clean_slot(item) for item in raw_metric) if name]
        metric_value = (
            "daily_profit" if "daily_profit" in names
            else (names[0] if names else "")
        )
    intent = Intent(
        metric=metric_value or fallback_metric,
        entity=entity,
        time=time_slot,
        dimensions=data.get("dimensions") or [],
        filters=data.get("filters") or [],
        attribution=_truthy(data.get("attribution")),
    )
    if not intent.metric:
        intent.missing.append("metric")
    return intent


def _metric_contract(cards) -> str:
    """首问和首步理解共用的指标约束：别名 + "必须填英文指标名"。"""
    return (
        _metric_hint(cards)
        + "\n\nmetric 字段**必须填上面某个指标名**（用英文名，不是别名）。"
        "\n例如用户说「ROI 怎么样」应填 ug_roas；说「妹子们挣了多少」应填 call_revenue。"
        "\n如果用户问的确实不在上面，metric 照实填它的名字，不要往上靠。"
    )


def parse_intent(question: str, llm: LLMClient, model: str, cards, today: date | None = None) -> Intent:
    """cards 是知识库里的指标卡片列表。

    把**别名**一起喂给模型，是这一步准确率的关键：只给指标名时，模型看到
    「ROI」不知道它就是 ug_roas、看到「通话营收」不知道它就是 call_revenue，
    只好把用户原话原样返回，下游的确定性匹配就落空了。给了别名，模型才有
    归一化的依据——语义泛化本来就该在这一步完成，不该留给检索。
    """
    data = complete_json(
        llm, system=SYSTEM, user=_date_hint(today) + question + _metric_contract(cards),
        model=model, max_tokens=800,
    )
    # 槽位缺失由代码判定（在 _to_intent 里），不交给模型自述——模型倾向说"齐了"
    intent = _to_intent(data)
    _validate_entity_evidence(intent, question, None, cards, is_followup=False)
    _normalize_platform_entity(intent, question)
    _normalize_platform_filters(intent, question)
    return intent


# ---------------------------------------------------------------------------
# 首步理解（Web/CLI）：请求类型 + 槽位 + 时间状态
# ---------------------------------------------------------------------------


#: 问结构/口径的粗判据。只在模型**没给** request_type 时兜底用。
#: 列/列数/表数量也是目录问题（「支付金额有几列」「这张表有多少列」「有多少张表」），
#: 不能因为缺了「字段」两个字就被「多少 / 几」判成取数执行 SUM（Pi B1-R）。
#: 只收明确的计数/清单写法，不收裸「列」——「列出」「列一下」是取数动作。
_KNOWLEDGE_QUESTION = re.compile(
    r"(有哪些表|哪些表|表结构|表清单|有多少张表|多少张表|几张表|表数量|表的数量|表总数|"
    r"有哪些字段|哪些字段|字段名|字段含义|字段是什么|字段|"
    r"列数|列名|列的?数量|列有多少|列有几个|多少\s*(?:个)?\s*列|几\s*(?:个)?\s*列|"
    r"哪些列|哪几列|列清单|"
    r"什么意思|是什么意思|什么是|是什么含义|含义|定义|口径|怎么算|怎么计算|怎么实现|"
    r"怎么来的|有哪些指标|哪些指标|指标清单|指标列表|有哪些维度|什么时候产出|产出时间|"
    r"更新频率|多久更新|血缘|上游|文档|数据字典|按什么拆|怎么拆|能按什么)",
    re.IGNORECASE,
)
#: 问原因的粗判据：和 `loop._ATTRIBUTION` 保持一致，但这里不能 import loop（循环依赖）。
_ATTRIBUTION_QUESTION = re.compile(r"为什么|为何|原因|归因|怎么回事|导致", re.IGNORECASE)
#: 要数字的粗判据：模型没给类型、也没有指标时兜底。
_DATA_HINT = re.compile(
    r"(多少|金额|收入|花费|数量|人数|用户数|率|趋势|排名|同比|环比|涨|跌|"
    r"\d+\s*(?:天|日|周|月|年|个))",
    re.IGNORECASE,
)
#: 明确在要一个**数值**的说法。用来和"结构性短语"分优先级：模型漏报 request_type 时，
#: 「支付金额怎么算」是口径问题，而「这个字段按天的金额是多少」仍然是取数。
#:
#: 这里只收**强数值诉求**：数量词（多少 / 几笔 …）和明确的取数动作（查一下 / 给我 …）。
#: 「分别是」「按天/按日/按月/按周/按年」「趋势」「排名」只是结构性/分布性说法，
#: 和「字段」「口径」这类知识短语连用时并不代表要取数：
#: 「支付金额的字段分别是什么」「支付金额按天的口径是什么」都是口径/字段问题，
#: 不能被它们改判成 data。真正带数量词的混合问法仍由「是多少」等托住。
_VALUE_ASK = re.compile(
    r"(是多少|有多少|多少|几[个条笔人]?|量是多少|查一下|查下|看下|看看|给我|"
    r"告诉我|给我看|先看|看一下|看一眼|先说|先给我|报一下|"
    r"列出|显示|合计|总计|总和|分组|拆开|同比|环比|\d{4}\s*[-/年])"
)
#: 明确在问**知识对象本身的数量**（有多少个字段 / 几列 / 几张表 / 字段数量）。
#: 这类问法里也有「多少 / 几」，但问的是目录，不是业务指标的数值，不能按取数执行。
_KNOWLEDGE_COUNT = re.compile(
    r"(?:多少|几)\s*(?:个|列|张|条)?\s*(?:字段|列|表)|"
    r"(?:字段|列|表)(?:的)?\s*(?:数量|个数|数目|数|清单|有多少|有几个)"
)
#: 纯寒暄/收尾。这类句子即使继承了上一轮的指标也不能取数。
#: 「谢谢你，先这样」是真实会话的收尾句：谢谢/先这样各自都是寒暄词，
#: 整句没有任何取数依据——模型误判成指标查询时也必须零执行。
_PLEASANTRY = re.compile(
    r"^(?:(?:你好|您好|嗨|hi|hello|hey|在吗|在不在|好的?|好|谢谢(?:你|您|啦)?|"
    r"多谢|感谢(?:你|您)?|嗯+|ok|okay|收到|明白了?|知道了?|辛苦了?|不错|棒|厉害|"
    r"再见|拜拜|晚安|早安?|哈+|呵+|先这样|就这样|先到这|🙏|😀)"
    r"[\s，。.！!？?~～、…吧啦呀呢嘛哦]*)+$",
    re.IGNORECASE,
)
#: 能力/范围类问题：没有指标，也不该按取数执行。
_CAPABILITY_QUESTION = re.compile(
    r"有什么模块|有什么功能|有哪些功能|能做什么|你能做什么|你能干嘛|你是谁|"
    r"怎么用|支持哪些|能查什么",
    re.IGNORECASE,
)
#: 明确在问定义/结构（不是「字段按天的量」这种取数）。
_DEFINITION_QUESTION = re.compile(
    r"口径|怎么算|怎么计算|怎么用|怎么使用|定义|含义|是什么意思|什么是|怎么来的|怎么实现|"
    r"按什么拆|怎么拆|能按什么|有哪些指标|哪些指标|指标清单|指标列表|"
    r"表结构|有哪些字段|字段名|字段含义|字段是什么|列名|列清单|"
    r"数据字典|血缘|上游|产出时间|更新频率|多久更新",
    re.IGNORECASE,
)
#: 模糊质量评价：没有指标名，不能把 30 个指标清单当答案。
_VAGUE_QUALITY_QUESTION = re.compile(
    r"用户质量|质量怎么样|数据好看吗|表现怎么样|情况怎么样",
    re.IGNORECASE,
)
#: 原始明细/导出/SQL：在时间解析**之前**拦下，避免长订单号被当成日期窗口。
_SQL_STATEMENT = re.compile(r"\bselect\b[\s\S]{0,400}\bfrom\b", re.IGNORECASE)
_DETAIL_REQUEST = re.compile(
    r"(?:导出|下载|导一份|导成|导为|拉取|拉一份|拉出来)[^。；;！!？?\n]{0,20}?"
    r"(?:明细|记录|订单|订单数据|字段|全部信息|全部字段|全部数据|所有信息|所有字段|所有数据|"
    r"原始|表格|excel|csv|数据)"
    r"|(?:输出为?|生成|转成?)[^。；;！!？?\n]{0,20}?"
    r"(?:明细|记录|订单|订单数据|字段|全部信息|全部字段|全部数据|所有信息|所有字段|所有数据|"
    r"原始|表格|excel|csv)"
    r"|(?:订单号|order_[a-z0-9]+|\b\d{12,}\b|D20\d{10,}|RA20\d{10,}|CBA-)"
    r"|(?:提现审批|审批明细|订单明细|提现明细|明细数据)"
    r"|(?:订单数据|订单信息)[^。；;！!？?\n]{0,10}(?:拉出来|导出|给我)",
    re.IGNORECASE,
)
#: 问的是业务字典里的 app 清单（不是指标清单）。
_APP_LIST_QUESTION = re.compile(
    r"(?:有哪些|哪些|列出|清单|列表)[^。；;！!？?\n]{0,10}(?:app|应用|产品名)|"
    r"(?:app|应用)[^。；;！!？?\n]{0,10}(?:有哪些|清单|列表)|\bappid\b",
    re.IGNORECASE,
)
#: 原始表名（含知识库外的业务表）：用于把「这张表有什么字段」路由到表结构，
#: 而不是把整张指标目录当答案。
_ANY_TABLE_TOKEN = re.compile(
    # 中文也是 \w，不能用 \b（「在unified_...」里没有词边界）。用消费式前缀边界，
    # 不另写一份 name_boundary_re 的 lookaround。
    r"(?:^|[^a-z0-9_])(?:dwd|dws|dim|ods|ads|unified|payhub|luncharity)_[a-z0-9_]+",
    re.IGNORECASE,
)
_LINEAGE_QUESTION = re.compile(
    r"(取自哪张表|记录在.{0,10}表|哪个表|哪张表|表里记录|数据表里)", re.IGNORECASE,
)
_ENTITY_MAPPING_QUESTION = re.compile(
    r"(公司主体|所属公司|哪个公司|开发者账号|哪个开发者|开发者主体)", re.IGNORECASE,
)
#: 「数据对比」是取数，不是口径解释。
_COMPARISON_DATA_QUESTION = re.compile(
    r"(?:数据|数值|多少)[^。；;！!？?\n]{0,10}(?:对比|相比|比较)|"
    r"(?:对比|相比|比较)[^。；;！!？?\n]{0,10}(?:数据|数值|多少)",
    re.IGNORECASE,
)
#: 省略式追问里的取数信号（「那按渠道拆一下」「近7天呢」）。用于模型漏报
#: request_type 时，把「继承了指标的真实追问」和「好的谢谢」区分开。
_FOLLOWUP_DATA_SIGNAL = re.compile(
    r"(按|看|查|拆|分|换|呢|每个|各|汇总|趋势|排名|对比|多少|数|量|率|金额|收入|花费)"
)

#: 粗粒度时间提示，只用来**定位原话片段**。真正的口径仍由 `resolve_time` 决定。
#: 相对基准词、区间、括号注记和外层修饰都由 `_find_time_span` 的逐字扩展覆盖。
#: 这里允许比 `resolve_time` 宽（「明天」「下周」也进来，找不到片段就澄清）；
#: 但 `resolve_time` 支持的写法**不能漏**——漏了的话模型把时间标成 absent 时，
#: 代码会把「2026年」「近半年」「前3天」这类明确口径静默当成"没提时间"。
_ENTRY_TIME_HINT = re.compile(
    r"(?:"
    r"今天|今日|昨天|昨日|前天|明天|本周|这周|上周|本月|这个月|当月|上月|上个月|上一个月|"
    r"本季度|本季|上季度|上季|今年|去年|前年|明年|"
    r"(?:近|最近|过去|往前数)\s*(?:半年|(?:[一二两俩三四五六七八九十百]+|\d+(?:[.．]\d+)?|[.．]\d+)"
    r"\s*(?:个\s*)?(?:月|天|日|周|星期|礼拜|年|季度|季|半年))|"
    r"前\s*(?:[一二两俩三四五六七八九十百]+|\d+)\s*(?:天|日|周|星期|礼拜)|"
    r"(?:上|本|这|下|去|今|明)\s*(?:一\s*个|个)?\s*月(?:\s*\d{1,2}\s*[日号])?|"
    r"(?:前年|去年|今年|明年|上一年|上一年度|上个月|上一个月|上月|本月|当月)"
    r"\s*(?:\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?|\d{1,2}\s*[日号])?|"
    r"\d{4}\s*年度?|"
    r"\d{4}\s*[-/.年]\s*\d{1,2}(?:\s*[-/.月]\s*\d{1,2})?|"
    r"\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?|"
    r"\d{1,2}\s*[日号]|"
    r"\d{8}"
    r")"
)
#: 时间表达式可能的起始字符。`resolve_time` 能解析的表达式只可能以数字（含中文
#: 数字：「三月」「一号」会先被归一成阿拉伯数字）或下列相对时间词的首字开头
#: （见 `partition._PATTERNS` / `_DATE_TOKEN` / `_arabic_date_numbers`）。提示词
#: 正则没覆盖到的写法由这里逐字兜底，保证「问句里有没有服务端能解析的时间」的
#: 判断不只依赖一份容易漏项的关键词表。
_TIME_START_ANCHOR = re.compile(
    r"[0-9零〇一二两俩三四五六七八九十今明昨前本这下当近最过往去上]"
)
#: 只有时间词、没有数量和单位的说法（「最近」「过去」「往前数」）：模型若把它们
#: 标成 absent，代码也要拦下——默认成昨天等于替用户猜了一个完全不同的窗口。
_BARE_TIME_WORD = re.compile(r"(最近|过去|往前数|近期)")
#: 明确表达了时间、但 `resolve_time` 没有确定口径的说法：节日 / 季度 / 旬 /
#: 上（下）半年、未来周期，以及「上周末」「大前天」这类需要再指定具体日期的
#: 相邻写法、「这几天 / 这两年」这类口语化区间。模型把它们标成 absent 时不能
#: 默认昨天、标成 inherited 时不能沿用上一轮；标成 explicit 但片段只摘了旁边
#: 能解析的部分（「九月上旬」→「九月」、「上周末」→「上周」、「大前天」→
#: 「前天」）时同样会静默换窗口。这些日期口径以项目既有定义为准，本轮只补
#: **时间存在性**的校验：命中就请用户写明确日期，不替用户猜节假日或季度边界。
_UNRESOLVED_TIME_WORD = re.compile(
    r"(?:"
    r"上周末|本周末|这周末|下周末|周末|"
    r"大前天|大后天|"
    r"元旦|春节|除夕|清明|劳动节|五一|端午|中秋|国庆|元宵节?|"
    r"双十一|双11|双十二|双12|"
    r"(?<![A-Za-z])[Qq][1-4](?![0-9A-Za-z])|"
    r"[一二三四]\s*季度?|[1-4]\s*季度|"
    r"上旬|中旬|下旬|月初|月底|月末|"
    # 「每周三次」是重复次数，不是「周三」：后面紧跟次数/量词时不算星期几。
    r"(?:周|星期|礼拜)[一二三四五六日天](?![次单个份天])|"
    r"上半年|下半年|"
    r"下周|下星期|下礼拜|下月|下个月|下季度|下个季度|下一年|下一年度|"
    r"这\s*(?:几|两|些|\d+)\s*个?\s*(?:天|日|年|月|周|星期)|"
    r"后年(?![度份])"
    r")"
)
#: 多窗口扫描最多看多少个起点：`_ENTRY_TIME_HINT` 命中的按出现顺序先收，
#: 再用起始字符兜底补齐。够覆盖一句话里的两三个窗口，也避免长问句里
#: 每个数字都做一次逐字扩展。
_WINDOW_START_LIMIT = 12
#: 两个可解析时间片段之间只有区间连接词（「昨天到前天」）时，
#: 整句表达的是一段区间而不是两个独立窗口。
_WINDOW_CONNECTIVE_GAP = re.compile(
    r"^[\s，,。.；;：:、]*(?:到|至|~|～|—|–|－|−|-)[\s，,。.；;：:、]*$"
)
#: 中英文括号注记（与 `partition` 的隔离规则一致）：内容是对端点的说明或排除条件，
#: 由 `resolve_time` 按端点语义判断，不能当成第二个时间窗口。
_ENTRY_BRACKET_PAIR = re.compile(r"[（(][^（）()]*[）)]")
#: 「含 / 不含当天」这类注记里的「当天」不是独立窗口。
_WINDOW_ANNOTATION_GAP = re.compile(r"^[\s，,。.；;：:、含不的及]*$")
#: 时间片段结尾的噪声字符（标点/空白/「的」）：「过去2月的通话收入」里
#: 「2月的」只是「过去2月」加了一个「的」——做「谁包含谁」的比较时结尾噪声
#: 不算长度，否则它会被当成第二个时间窗口而误拒。
_TIME_TRAIL_NOISE = re.compile(r"[\s，。,.；;、!?！？：:…⋯\"'“”‘’「」『』（）()的]+$")
#: 时间片段前面的不确定/只有上界限定：服务端没把它算进片段时，不能从片段直接放行。
_ENTRY_PREFIX_GUARD = re.compile(
    r"(?:截止(?:到|日期|时间|日)?(?:是|为|：|:)?|截至|大概|大约|约|约莫|差不多)"
    r"\s*(?:在|于|从|自)?\s*$"
)
_ENTRY_BRACKET_START = re.compile(r"^\s*[，,。；;：:]?\s*[（(]")
#: 时间片段后面的限定。分三类给不同提示，保持与 `resolve_time` 的既有文案一致。
_ENTRY_SUFFIX_GUARD = re.compile(
    r"^\s*[，,。；;：:]?\s*"
    r"(?:之前|以前|前|以后|之后|左右|前后|以来|起|开始|至今|为止|截止|止|"
    r"下午|上午|晚上|凌晨|中午|不含|含|到|至|~|～|—|–|-)"
)
_ENTRY_UPPER_ONLY = re.compile(r"(?:之前|以前|前|为止|截止|止)")
_ENTRY_OPEN_SUFFIX = re.compile(r"(?:以来|起|开始|至今)")
_ENTRY_CONNECTIVE = re.compile(r"(?:到|至|~|～|—|–|-)")
#: 紧跟在时间窗口后的 Top N 排名限定（「近7天前十名」「昨天前5类产品」）。
#: 这里的「前」属于排名而不是截止日。按整类正向确认，不枚举时间单位：
#: 「名 / 位」本身就是明确的排名量词；「个 / 类」这类普通量词只有紧跟
#: 清楚的业务对象（产品、应用、渠道、国家、用户）才算排名。量词接时间单位
#: （「前3个工作日」「前2个自然月」「前3个实际工作日」）是时间子集，不是排名。
_ENTRY_TOP_N = re.compile(
    r"^\s*[，,。；;：:]?\s*前\s*(?:\d+|[一二两俩三四五六七八九十百]+)\s*"
    r"(?:[名位]|(?:个|款|条|种|项|大|强|家|只|张|支|部|台|套|件|笔|单|类)"
    r"(?=\s*(?:产品|应用|渠道|国家|平台|系统|地区|用户|app)))"
)

#: 明确的名次说法（`前2名`、`Top 2`、`前两名`、`前2个产品/平台/渠道`）。
#: 数量词后面必须是**名/位**或紧跟清楚的业务对象，这样「前2个工作日」「前2个自然月」
#: 这类时间子集不会被当成排名。`(?<![目之以当])` 挡掉「目前/之前/当前」里的「前」。
#: 量词和排名对象之间允许「的」或空白（「前2名的产品」「前2名 产品」
#: 「前2款的产品」「Top 2的产品」）：不允许时 `rank_dimension_word` 只拿到空串，
#: [2.5] 的排名对象一致性核对整段跳过，模型误填的「渠道」会变成组合分组，
#: 或者整句干脆认不出排名、退回全量行数（Pi O5-R / O5-R2）。
_RANK_NUMBER_TEXT = r"\d+|[零〇一二两俩三四五六七八九十百千]+"
_RANK_OBJECT_TEXT = (
    r"产品名称|产品|app名称|app|应用|渠道|国家|地区|平台|系统|用户"
)
_EXPLICIT_RANK = re.compile(
    rf"(?<![目之以当])(?:排名)?前\s*(?P<pre>{_RANK_NUMBER_TEXT})\s*"
    rf"(?:(?:名|位)(?:\s*(?:的)?\s*(?P<post_name>{_RANK_OBJECT_TEXT}))?"
    rf"|(?:个|款|条|种|项|大|强|家|只|张|支|部|台|套|件|笔|单|类)"
    rf"\s*(?:的)?\s*(?P<post_unit>{_RANK_OBJECT_TEXT}))"
    rf"|(?<![a-z])top\s*(?P<top>\d+)"
    rf"(?:\s*(?:的)?\s*(?P<post_top>{_RANK_OBJECT_TEXT}))?",
    re.IGNORECASE,
)
#: 用户明确表达"不要排名/去掉前N"的说法。用于清掉追问继承来的 limit。
_RANK_CLEAR = re.compile(
    r"(?:不要|去掉|取消|不用|清除|清掉|删除|去除|别用|不再?要|不必|别|不)(?:再)?(?:要|用)?"
    r"\s*(?:排名|排序|前\s*(?:\d+|[一二两俩三四五六七八九十百千]+)\s*[名位]|top\s*\d+)",
    re.IGNORECASE,
)
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "俩": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def _chinese_number(text: str) -> int | None:
    """把 `前两名` 里的中文数字读成整数。读不出来返回 None。"""
    if text.isdigit():
        return int(text)
    total = 0
    current: int | None = None
    for char in text:
        if char in _CN_DIGITS:
            current = _CN_DIGITS[char]
        elif char in _CN_UNITS:
            total += (1 if current is None else current) * _CN_UNITS[char]
            current = None
        else:
            return None
    return total + (0 if current is None else current)


def explicit_rank(question: str) -> int | None:
    """问题里明确要求的前 N 名（`前2名` / `Top 2` / `前两名` / `前2个平台`）。

    只认**明确的排名**：没有「名/位」时，数量词后面必须紧跟业务对象（产品、平台、
    渠道…）。时间子集（`前2个工作日`、`前2个自然月`）返回 None，仍交给时间澄清。
    """
    match = _EXPLICIT_RANK.search(question or "")
    if not match:
        return None
    number = _chinese_number(match.group("pre") or match.group("top") or "")
    if number is None or number < 1:
        return None
    return number


def rank_dimension_word(question: str) -> str:
    """排名限定里点名的业务对象（「前2名**产品**」「前2个**平台**」），没点名返回空串。"""
    match = _EXPLICIT_RANK.search(question or "")
    if not match:
        return ""
    word = match.group("post_name") or match.group("post_unit") or match.group("post_top") or ""
    if word.lower() in ("产品名称", "app名称", "app", "应用"):
        return "产品"
    return word


#: 明确的排序方向。升序/降序这类词可以在同一句的任何位置；「最低/最高」这类弱词
#: 只在排名短语**紧前面**才算（「昨天支付金额最低的前两名」），避免把「最低充值档位
#: 的前2名产品」误读成按金额升序。
_RANK_ASC_STRONG = re.compile(r"(升序|从低到高|由低到高)")
_RANK_DESC_STRONG = re.compile(r"(降序|从高到低|由高到低)")
_RANK_ASC_WEAK = ("最低", "最小", "最少", "倒数")
_RANK_DESC_WEAK = ("最高", "最大", "最多")


def rank_direction(question: str) -> str:
    """排名的排序方向：``asc`` / ``desc`` / ``conflict`` / ``""``（未明确，沿用默认降序）。

    「昨天各产品支付金额升序排名前2名」和「昨天支付金额最低的前两名产品」都
    必须按指标升序；普通「前2名」没有方向词，沿用既有的按指标降序。
    """
    text = question or ""
    match = _EXPLICIT_RANK.search(text)
    if match is None:
        return ""
    directions: set[str] = set()
    if _RANK_ASC_STRONG.search(text):
        directions.add("asc")
    if _RANK_DESC_STRONG.search(text):
        directions.add("desc")
    before = text[: match.start()]
    window = re.sub(r"[\s，,。；;：:、的按排名是为靠]+$", "", before)
    if window.endswith(_RANK_ASC_WEAK):
        directions.add("asc")
    if window.endswith(_RANK_DESC_WEAK):
        directions.add("desc")
    if len(directions) > 1:
        return "conflict"
    return directions.pop() if directions else ""


def clears_rank(question: str) -> bool:
    """这句话是否明确要求去掉排名（「不要排名了」「取消前2名」）。"""
    return bool(_RANK_CLEAR.search(question or ""))
#: 相对基准词被标点/空格拆开，不能静默当普通日期。
_SPLIT_RELATIVE_BASE = re.compile(
    r"(?:本|上|下|去|今|明|当|这)\s*[，,。．.；;：:、]\s*(?:个\s*)?(?:月|年|周|季|日)"
)


def _parse_time_silently(text: str, today: date) -> bool:
    try:
        resolve_time(text, today=today)
        return True
    except ValueError:
        return False


def _longest_parseable(question: str, start: int, today: date) -> tuple[int, int] | None:
    """从 `start` 起逐字扩展，返回**最长**能完整解析的片段位置。"""
    limit = min(len(question), start + 160)
    best: tuple[int, int] | None = None
    for end in range(start + 1, limit + 1):
        if _parse_time_silently(question[start:end], today):
            best = (start, end)
    return best


def _find_time_span(question: str, today: date) -> tuple[str, int, int] | None:
    """从用户原话里定位时间片段。返回 (片段, 起, 止)。

    **只认服务端能解析的最长片段**：模型把 9 月读成一段、或用户写了半截时，
    后面那句"从里面挑一个日期"的补全会静默换口径，所以这里找不到就交给
    `UnderstandingError` 让用户补全。
    """
    starts: list[int] = []
    for match in _ENTRY_TIME_HINT.finditer(question or ""):
        if match.start() not in starts:
            starts.append(match.start())
        if len(starts) >= 8:
            break
    best: tuple[int, int] | None = None
    for start in starts:
        candidate = _longest_parseable(question, start, today)
        if candidate is None:
            continue
        if best is None or (candidate[1] - candidate[0], -candidate[0]) > (
            best[1] - best[0], -best[0]
        ):
            best = candidate
    if best is None:
        return None
    return question[best[0] : best[1]], best[0], best[1]


def _scan_time_span(question: str, today: date) -> tuple[str, int, int] | None:
    """按时间表达式可能的起始字符逐字扫描，返回第一段能解析的时间。"""
    for match in _TIME_START_ANCHOR.finditer(question or ""):
        candidate = _longest_parseable(question, match.start(), today)
        if candidate is not None:
            return question[candidate[0] : candidate[1]], candidate[0], candidate[1]
    return None


def _server_time_span(question: str, today: date) -> tuple[str, int, int] | None:
    """问句里服务端能确认的时间片段：提示词定位不到时按起始字符兜底扫描。

    「有没有提时间」不能只看 `_ENTRY_TIME_HINT`：`2026年`、`近半年`、`前3天`、
    `前两周`、`近俩月` 都是 `resolve_time` 能解析的明确口径，正则漏掉它们时，
    模型把时间标成 absent / inherited 就会被静默执行成昨天或上一轮窗口。
    """
    span = _find_time_span(question, today)
    if span is not None:
        return span
    return _scan_time_span(question, today)


def _time_windows(question: str, today: date) -> list[tuple[str, int, int]]:
    """问句里所有互不包含、可被服务端独立解析的时间片段（按出现顺序）。

    「上周和近7天」「昨天和前天」会得到两段——一次查询只能按一个窗口执行，
    模型只摘到其中一段时也不能静默丢掉另一段；「2023年12月到2024年2月」
    只有整段，内层片段都被更长的那段包含。

    **括号注记先整体遮掉**：`9月1日到9月25日（含去年9月25日）` 里的第二个日期
    是对端点的说明/冲突，不是第二个窗口；括号不闭合或嵌套时交给既有的括号
    澄清路径，这里不做多窗口判断。
    """
    masked = _ENTRY_BRACKET_PAIR.sub(
        lambda match: " " * len(match.group(0)), question or ""
    )
    if re.search(r"[（）()]", masked):
        return []
    starts: list[int] = []
    for match in _ENTRY_TIME_HINT.finditer(masked):
        if match.start() not in starts:
            starts.append(match.start())
    for match in _TIME_START_ANCHOR.finditer(masked):
        if len(starts) >= _WINDOW_START_LIMIT:
            break
        if match.start() not in starts:
            starts.append(match.start())
    spans: list[tuple[str, int, int]] = []
    for start in starts:
        found = _longest_parseable(masked, start, today)
        if found is not None:
            spans.append((masked[found[0] : found[1]], found[0], found[1]))

    def _noise_trimmed(span: tuple[str, int, int]) -> tuple[int, int]:
        """片段结尾的噪声字符不算进「谁包含谁」的比较（见 `_TIME_TRAIL_NOISE`）。"""
        match = _TIME_TRAIL_NOISE.search(span[0])
        if match:
            return span[1], span[1] + match.start()
        return span[1], span[2]

    trimmed = {id(span): _noise_trimmed(span) for span in spans}
    windows = [
        span
        for span in sorted(spans, key=lambda item: item[1])
        if not any(
            other is not span
            and trimmed[id(other)][0] <= trimmed[id(span)][0]
            and trimmed[id(other)][1] >= trimmed[id(span)][1]
            and (trimmed[id(other)][1] - trimmed[id(other)][0])
            > (trimmed[id(span)][1] - trimmed[id(span)][0])
            for other in spans
        )
    ]
    result: list[tuple[str, int, int]] = []
    for span in windows:
        # 「9月1日不含当天起」的「当天」只是对端点当日的说明，不是独立窗口；
        # 它和「当天和昨天」的区别在于前面只隔着含/不含这类限定词。
        if (
            result
            and _flatten(span[0]) in ("当天", "当日")
            and _WINDOW_ANNOTATION_GAP.fullmatch(
                masked[result[-1][2] : span[1]]
            )
        ):
            continue
        result.append(span)
    return result


def _windows_detail(question: str, windows: list[tuple[str, int, int]]) -> str:
    """多窗口 / 残缺区间的澄清文案：说清看到了哪些窗口，并给出可操作的下一步。"""
    labels = "、".join(f"「{span[0]}」" for span in windows)
    gap = question[windows[0][2] : windows[1][1]]
    if _WINDOW_CONNECTIVE_GAP.fullmatch(gap):
        return (
            f"这句话的时间像一段区间（{labels}），但没能整体读懂；"
            f"请写明起止日期（如 2026-09-01 到 2026-09-25），或只保留一个时间口径。"
        )
    return (
        f"这句话里有多个时间窗口（{labels}），一次只能按一个窗口取数；"
        f"请选择其中一个窗口，或分开提问。"
    )


def _widen_span(
    candidate: tuple[str, int, int], span: tuple[str, int, int] | None
) -> tuple[str, int, int]:
    """模型只抄了原话区间的一段时，用服务端找到的更长片段复核。

    「2023年12月到2024年2月」配 fragment「2024年2月」：片段能逐字定位，但只覆盖
    区间末段，直接采用会把窗口静默收窄；片段落在更长的可解析片段内时以整段为准。
    """
    if span is None:
        return candidate
    _, start, end = candidate
    _, span_start, span_end = span
    if span_start <= start and span_end >= end and span_end - span_start > end - start:
        return span
    return candidate


def _locate_flattened(question: str, fragment: str) -> tuple[int, int] | None:
    """在 question 里定位 fragment（忽略空白），返回原话里的位置。"""
    target = _flatten(fragment)
    if not target:
        return None
    mapping = [index for index, char in enumerate(question) if not char.isspace()]
    flat = "".join(question[index] for index in mapping)
    found = flat.find(target)
    if found < 0:
        return None
    return mapping[found], mapping[found + len(target) - 1] + 1


def _guard_span_context(
    question: str, start: int, end: int, today: date, *, skip_open_suffix: bool = False
) -> None:
    """时间片段前后还有没读懂的限定/尾部时，不能拿片段直接执行。"""
    span = question[start:end]
    before, after = question[:start], question[end:]
    prefix = _ENTRY_PREFIX_GUARD.search(before)
    if prefix:
        if any(word in prefix.group(0) for word in ("截止", "截至")):
            raise UnderstandingError(
                f"时间「{span}」只识别到一个端点（只有结束日、缺少起点）；"
                f"请写明起始日期，或改用完整区间（如 2026-09-01 到 2026-09-25）"
            )
        raise UnderstandingError(
            f"时间「{span}」前面还有「{prefix.group(0).strip()}」这类不确定的限定；"
            f"请补全时间口径（如 2026-09-01 到 2026-09-25），或只写明确的日期"
        )
    bracket = _ENTRY_BRACKET_START.match(after)
    if bracket:
        rest = after[bracket.end() - 1 :]
        closing = rest.find("）")
        content = rest[1:closing] if closing >= 0 else rest[1:]
        following = rest[closing + 1 :] if closing >= 0 else ""
        if closing >= 0 and any(
            word in content for word in ("不含", "不包含", "除外", "除了", "扣除", "剔除")
        ) and _ENTRY_UPPER_ONLY.search(following):
            raise UnderstandingError(
                f"时间「{span}」只识别到一个端点（只有结束日、缺少起点）；"
                f"请写明起始日期，或改用完整区间（如 2026-09-01 到 2026-09-25）"
            )
        raise UnderstandingError(
            f"时间「{span}」的括号注记与查询区间不一致（没能确认为对端点的说明）；"
            f"请写出实际要包含的起止日期（如 2026-09-01 到 2026-09-25）"
        )
    suffix = _ENTRY_SUFFIX_GUARD.search(after)
    if not suffix:
        return
    token = suffix.group(0).strip()
    if _ENTRY_OPEN_SUFFIX.search(after[:16]) or _ENTRY_OPEN_SUFFIX.search(token):
        # **开放区间优先**：`9月1日下午起` 的第一个匹配词是「下午」，但整条尾巴
        # 表达的是「从起点到昨天」；先按完整尾巴判，别把开口区间说成单日修饰。
        #
        # 区间片段后面的开口后缀（「今年以来」「最近一个月以来」）不改变可执行
        # 窗口——数据只到昨天，区间本身已经覆盖；只有**单日**片段被开口后缀
        # 扩展时（「今天以来」）才无法确定窗口，仍要拒绝。
        if skip_open_suffix:
            return
        raise UnderstandingError(
            f"时间「{span}」像是以某天为起点的开口区间，但没能完整读懂；"
            f"请写成「2026-09-01 以来」这样的完整表达，或写明起止日期"
        )
    if _ENTRY_UPPER_ONLY.search(token):
        # 「近7天前十名」「昨天前十名」的「前」是排名限定，不是「9月25日前」
        # 那种单端截止：窗口能解析成单日或区间都按排名放行，Top N 由查询参数处理。
        if token == "前" and _ENTRY_TOP_N.match(after):
            try:
                resolve_time(span, today=today)
                return
            except ValueError:
                pass
        raise UnderstandingError(
            f"时间「{span}」只识别到一个端点（只有结束日、缺少起点）；"
            f"请写明起始日期，或改用完整区间（如 2026-09-01 到 2026-09-25）"
        )
    if _ENTRY_CONNECTIVE.search(token):
        raise UnderstandingError(
            f"时间「{span}」像一段区间，但只识别到一个端点；请写明起止日期"
            f"（如 2026-03-01 到 2026-03-15），或只写单个日期/月份"
        )
    raise UnderstandingError(
        f"时间「{span}」后面还有「{token}」这类没读懂的限定；"
        f"请补全时间口径（如 2026-09-01 到 2026-09-25），或只写明确的日期"
    )


def _clarify_detail(
    question: str, candidate: str, today: date, span: tuple[str, int, int] | None
) -> str:
    """`status=clarify` 时尽量给服务端的具体原因，而不是一句万能提示。"""
    for piece in (candidate, span[0] if span else ""):
        if not piece:
            continue
        try:
            resolve_time(piece, today=today)
        except ValueError as error:
            return str(error)
    return (
        "没看懂这句话的时间口径。请写成「近7天」「2026-09-01 到 2026-09-25」"
        "这样的完整表达，或告诉我要查哪一天。"
    )


def _prepare_entry_today(today: date | None, kb, intent: Intent) -> date:
    """首步时间校验的基准日：优先用调用方给的固定日；否则按指标卡片时区取今天。

    真正的日期换算在取数工具里还会按卡片时区再做一次；这里只做结构校验，
    但用同一时区基准能避免跨日边界上把合法区间误判成"起点在未来"。
    """
    if today is not None:
        return today
    timezone = ""
    if kb is not None and intent.metric:
        try:
            timezone = kb.match_metric(intent.metric).partition.timezone
        except Exception:  # noqa: BLE001 — 指标没录入时后面会给出明确提示
            timezone = ""
    return today_in(timezone)


def _infer_request_type(question: str, intent: Intent, *, metric_explicit: bool = True) -> str:
    """模型漏报 request_type 时的结构兜底。

    **只在原话有结构性短语时才判 knowledge**：模型只给 metric 时，「支付金额怎么算」
    是口径问题，不能按取数执行 SUM；但「这个字段按天的金额是多少」仍是取数，
    所以带明确数值诉求的混合问法优先按 data。寒暄即使继承了上一轮指标也只回一句，
    零取数。「有多少个字段 / 几列 / 几张表」问的是目录数量，仍算 knowledge。
    """
    if _ATTRIBUTION_QUESTION.search(question or ""):
        return "attribution"
    if _KNOWLEDGE_QUESTION.search(question or "") and (
        not _VALUE_ASK.search(question or "")
        or _KNOWLEDGE_COUNT.search(question or "")
    ):
        return "knowledge"
    if intent.attribution:
        return "attribution"
    if _PLEASANTRY.fullmatch((question or "").strip()):
        return "other"
    if _CAPABILITY_QUESTION.search(question or "") and not intent.metric:
        return "other"
    if metric_explicit and intent.metric:
        return "data"
    if intent.metric and _FOLLOWUP_DATA_SIGNAL.search(question or ""):
        return "data"
    if _DATA_HINT.search(question or ""):
        return "data"
    return "other"


def _infer_knowledge_kind(question: str, intent: Intent) -> str:
    text = question or ""
    if _APP_LIST_QUESTION.search(text):
        return "app_list"
    if _ANY_TABLE_TOKEN.search(text) and re.search(
        r"字段|含义|区别|哪张表|记录在|取自|表结构|列|provider|status|"
        r"看到|包含|有没有|是否存在|时间|UTC|时区",
        text, re.IGNORECASE,
    ):
        return "table_fields"
    if re.search(
        r"(有哪些表|哪些表|表清单|数据字典|血缘|上游|文档|"
        r"多少\s*(?:张|个)?\s*表|几\s*(?:张|个)?\s*表|表数量|表的数量|表总数)",
        text,
    ):
        return "tables"
    if re.search(
        r"(字段|表结构|列数|列名|列的?数量|多少\s*(?:个)?\s*列|几\s*(?:个)?\s*列|"
        r"哪些列|哪几列|列清单)",
        text,
    ):
        return "table_fields"
    if re.search(r"(有哪些指标|哪些指标|指标清单|指标列表)", text):
        return "metric_list"
    if intent.metric or re.search(
        r"(口径|怎么算|定义|怎么来的|含义|是什么意思|按什么拆|怎么拆|能按什么)", text
    ):
        return "metric_detail"
    return "catalog"


#: 原话里的物理表名。**不能用 `\b`**：中文是 `\w`，`查dwd_trade_refund_di有哪些字段`
#: 里汉字和 `d` 之间没有词边界，带 `\b` 的正则会静默漏掉这种最常见的写法。
#: 前后边界在 `_table_name_matches` 里手工判，避免再写一份名字边界正则
#: （`tests/test_invariants.py` 钉住边界判据只有 `catalog.name_boundary_re` 一份）。
_TABLE_NAME_IN_TEXT = re.compile(r"(?:dwd|dws|dim|ods)_[a-z0-9_]+", re.IGNORECASE)
_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")


def _table_name_matches(text: str):
    """原话里的表名候选（前后不能紧挨 ASCII 名字字符，中文紧邻是允许的）。"""
    for match in _TABLE_NAME_IN_TEXT.finditer(text or ""):
        before = text[match.start() - 1].lower() if match.start() > 0 else ""
        after = text[match.end()].lower() if match.end() < len(text) else ""
        if before in _NAME_CHARS or after in _NAME_CHARS:
            continue
        yield match


def _table_target_in_question(question: str, kb) -> str:
    """原话点名的表，且在当前目录里能**唯一**确定时返回表名。

    按目录里的裸表名做包含匹配，这样 `查dwd_trade_refund_di有哪些字段`（中文紧挨表名）
    也能找到；原话里出现多个表名时不猜，返回空串交给知识工具做定向澄清。
    """
    text = (question or "").lower()
    if not text:
        return ""
    candidates: list[str] = []
    seen: set[str] = set()
    for schema in getattr(kb, "schema", {}).values():
        name = schema.bare_name
        if name and name.lower() in text and name.lower() not in seen:
            seen.add(name.lower())
            candidates.append(name)
    for match in _table_name_matches(question or ""):
        name = match.group(0)
        if name.lower() not in seen:
            seen.add(name.lower())
            candidates.append(name)
    if len(candidates) == 1:
        return candidates[0]
    catalog_hits = {
        schema.bare_name.lower()
        for schema in getattr(kb, "schema", {}).values()
        if schema.bare_name.lower() in seen
    }
    if len(catalog_hits) == 1:
        return next(name for name in candidates if name.lower() in catalog_hits)
    return ""


def _table_target_from_model(target: str, kb) -> str:
    """模型给的 target 只有在目录里确实是一张表时才采用（防止把指标名当表名）。"""
    value = (target or "").strip()
    if not value:
        return ""
    names = {
        schema.bare_name.lower() for schema in getattr(kb, "schema", {}).values()
    }
    lowered = value.lower()
    if lowered in names:
        return value
    hits = [name for name in names if lowered.endswith(name) or name.endswith(lowered)]
    return value if len(hits) == 1 else ""


def _infer_knowledge_target(
    question: str,
    intent: Intent,
    kb,
    *,
    kind: str = "",
    model_target: str = "",
) -> str:
    """按 kind 从**原话**里确定知识工具的目标，再退回模型/上一轮。

    表目标和指标目标都用当前模式的目录核对，不猜物理表、也不把上一轮的指标
    当成表名。`table_fields` 尤其要这样：「dwd_trade_refund_di有哪些字段」在
    从支付金额追问过来时，旧实现会先把继承来的 payment_amount 当表名。
    """
    if kind in ("tables", "metric_list", "catalog"):
        return model_target if kind == "catalog" else ""
    if kind == "table_fields":
        table = _table_target_in_question(question, kb)
        if table:
            return table
        return _table_target_from_model(model_target, kb)
    # metric_detail：原话点名的指标优先；没有才沿用模型给的/上一轮的指标
    if kb is not None:
        try:
            hit = kb.match_by_alias_in_text(question)
        except Exception:  # noqa: BLE001 — 别名匹配失败不阻断这条路径
            hit = None
        if hit is not None:
            return hit.metric
    if model_target:
        return model_target
    if intent.metric:
        return intent.metric
    matches = list(_table_name_matches(question or ""))
    return matches[0].group(0) if matches else ""


def _knowledge_slots(question: str, data: dict, intent: Intent, kb) -> tuple[str, str]:
    raw = data.get("knowledge") if isinstance(data.get("knowledge"), dict) else {}
    kind = _clean_slot(raw.get("kind")).lower()
    target = _clean_slot(raw.get("target"))
    if kind not in KNOWLEDGE_KINDS or _APP_LIST_QUESTION.search(question or ""):
        kind = _infer_knowledge_kind(question, intent)
    # 原话里点名的表和指标优先于模型给的 target；只有原话没点名时才用模型给的。
    # table_fields 绝不把模型给的指标名当表名（见 `_table_target_from_model`）。
    target = _infer_knowledge_target(
        question, intent, kb, kind=kind, model_target=target
    )
    return kind, target


def _validate_entry_time(
    question: str,
    data: dict,
    intent: Intent,
    previous: Intent | None,
    is_followup: bool,
    today: date,
) -> tuple[str, str, str]:
    """校验首步时间：返回 (状态, 最终表达式, 原话片段)。

    代码以**用户原话片段**为准重新解析，模型给的合法区间不能替用户补时间。
    不完整/非法/矛盾一律抛 `UnderstandingError`，由上层给提示且不执行 SQL。
    """
    time_raw = data.get("time") if isinstance(data.get("time"), dict) else {}
    raw_status = _clean_slot(time_raw.get("status")).lower()
    fragment = _clean_slot(time_raw.get("fragment"))
    expr = intent.time.expr

    if raw_status and raw_status not in TIME_STATUSES:
        raise UnderstandingError(
            f"没看懂这句话的时间状态（识别成「{raw_status}」）；请重新说一遍时间口径。"
        )

    # **未知时间词先拦**：模型标成 absent 时默认昨天、标成 inherited 时沿用上一轮，
    # 或者标成 explicit 但只摘了旁边能解析的部分（「九月上旬」→「九月」），都会
    # 静默换成另一个窗口。这类日期口径以项目既有定义为准，本轮只校验“时间存在”，
    # 不新增节假日/季度/旬的换算。
    unknown = _UNRESOLVED_TIME_WORD.search(question or "")
    if unknown:
        raise UnderstandingError(
            f"没看懂时间「{unknown.group(0)}」：这类说法还没有确定的取值口径，"
            f"无法可靠落到具体分区；请写明具体日期或滚动窗口"
            f"（如「2026-10-01 到 2026-10-07」、「近7天」）。"
        )
    # **一次只查一个窗口**：两个互不包含的可解析时间片段（「上周和近7天」
    # 「昨天到前天」）在既有一问一次的执行链路上无法同时取数；模型只摘了其中
    # 一个片段时也一样，不能静默丢掉另一个窗口。
    # 相对基准词被标点拆开（`本，月25日`）时优先走下面已有的定向提示：
    # 那里能说清是**同一个**时间表达没读完整，而不是两个窗口。
    if not _SPLIT_RELATIVE_BASE.search(question or ""):
        windows = _time_windows(question, today)
        if len(windows) >= 2:
            raise UnderstandingError(_windows_detail(question, windows))

    span = _server_time_span(question, today)
    if not raw_status:
        if (
            expr and is_followup and previous is not None
            and _time_key(expr) == _time_key(previous.time.expr) and span is None
        ):
            raw_status = "inherited"
        elif expr and span is None:
            # **旧契约兼容**：模型没声明 status、也没说"用户说过这个时间"，但给了
            # 一个默认窗口。这不是"把没读懂的时间补成合法区间"（那种情况模型会
            # 显式给 status=explicit/clarify）；仍由服务端 `resolve_time` 复核，
            # 非法窗口一样拒绝。新提示词要求模型给 status，正常路径不会走到这里。
            try:
                resolve_time(expr, today=today)
            except ValueError as error:
                raise UnderstandingError(str(error)) from error
            return "explicit", expr, ""
        elif expr or span is not None:
            raw_status = "explicit"
        else:
            raw_status = "absent"

    if raw_status == "clarify":
        raise UnderstandingError(_clarify_detail(question, fragment or expr, today, span))

    if raw_status == "absent":
        if expr:
            raise UnderstandingError(
                f"模型把时间理解成了「{expr}」，但这句话里没有对应的时间表达；"
                f"请重说时间口径，或明确要查哪一天。"
            )
        if span is not None or _ENTRY_TIME_HINT.search(question or "") or _BARE_TIME_WORD.search(
            question or ""
        ):
            raise UnderstandingError(
                "这句话里有时间表达，但没能确定按哪个口径查询；"
                "请写清具体日期或滚动窗口（如「近7天」「2026-09-01 到 2026-09-25」）。"
            )
        return "absent", "", ""

    if raw_status == "inherited":
        if not is_followup or previous is None or not previous.time.expr:
            raise UnderstandingError(
                "这是新问题，没有可继承的时间口径；请补充时间（如「近7天」）。"
            )
        if span is not None and _time_key(span[0]) != _time_key(previous.time.expr):
            raw_status = "explicit"  # 追问里显式给出的新时间优先
        elif span is None and (
            _ENTRY_TIME_HINT.search(question or "") or _BARE_TIME_WORD.search(question or "")
        ):
            # 追问里出现了时间字样（如「那明天呢」），但服务端没能确认口径：
            # 这时沿用上一轮会把用户明确改过的时间静默换回旧窗口，只能请他说清。
            raise UnderstandingError(
                "追问里像是有新的时间表达，但没能确定口径；"
                "请写清具体日期或滚动窗口（如「近7天」「2026-09-01 到 2026-09-25」）。"
            )
        else:
            if expr and _time_key(expr) != _time_key(previous.time.expr):
                raise UnderstandingError(
                    "追问里的时间口径前后不一致；请明确要查哪一段时间。"
                )
            try:
                resolve_time(previous.time.expr, today=today)
            except ValueError as error:
                raise UnderstandingError(str(error)) from error
            return "inherited", previous.time.expr, ""

    # explicit
    candidate: tuple[str, int, int] | None = None
    if fragment:
        located = _locate_flattened(question, fragment)
        if located is not None:
            candidate = (question[located[0] : located[1]], located[0], located[1])
            candidate = _widen_span(candidate, span)
    if candidate is None:
        candidate = span
    if candidate is None:
        if expr:
            raise UnderstandingError(
                "没能从原话里确认时间片段，不能按模型补出来的区间执行；"
                "请直接写明时间（如「近7天」「2026-09-01 到 2026-09-25」）。"
            )
        raise UnderstandingError(
            "没看懂这句话的时间口径；请写成「近7天」「2026-09-01 到 2026-09-25」这样的完整表达。"
        )
    text, start, end = candidate
    if _SPLIT_RELATIVE_BASE.search(question or ""):
        raise UnderstandingError(
            "时间里的相对基准词被标点拆开了（如「本，月」）；"
            "请写成「本月」「上个月」这样连续的写法，或直接写明确的日期。"
        )
    _guard_span_context(question, start, end, today)
    try:
        resolve_time(text, today=today)
    except ValueError as error:
        raise UnderstandingError(str(error)) from error
    return "explicit", text, text


def reconcile_direct_time(question: str, intent: Intent, kb, today: date | None = None) -> Intent:
    """直接入口（`pipeline.run`，无 conditions / pre_intent）的问句时间权威复核。

    网页/CLI 首步由 `_validate_entry_time` 以原话时间片段为准、覆盖模型槽位；
    直接入口（飞书 legacy 等）只有 `parse_intent` / `parse_followup` 的槽位——
    模型把「近7天」填成「昨天」时会静默按过期槽位执行单日。这里只做与首步
    explicit 分支一致的**权威覆盖**：原话里有服务端能解析的时间片段就以原话
    为准；原话没有可解析片段时槽位怎么来的就怎么用（默认/继承/下游澄清）。
    """
    anchor = _prepare_entry_today(today, kb, intent)
    # 与首步同判的护栏：多窗口问句（「上周和近7天」）不能只摘一个可解析片段
    # 静默执行另一个窗口——首步对这类是澄清 0 执行，直接入口不能比首步更宽。
    if not _SPLIT_RELATIVE_BASE.search(question or ""):
        windows = _time_windows(question, anchor)
        if len(windows) >= 2:
            raise UnderstandingError(_windows_detail(question, windows))
    span = _server_time_span(question, anchor)
    if span is None:
        return intent
    # 未定义口径的时间词（节日/上周末/大前天…）与可解析片段**同时出现**时，
    # 必须像首步一样整句拒绝：首步对「中秋和上周末」在「中秋」处就拦下，
    # 直接入口过去只拒「上周末」这类与片段重叠的词，漏掉了与片段并列的
    # 「中秋」——把「上周末」摘成「上周」静默执行等于只答了半句时间诉求。
    # 只要原话里有未定义时间词，就不能从旁边摘可解析片段覆盖槽位。
    # （「这两天」没有可解析片段，仍沿用模型槽位。）
    unknown = _UNRESOLVED_TIME_WORD.search(question or "")
    if unknown is not None:
        raise UnderstandingError(
            f"没看懂时间「{unknown.group(0)}」：这类说法还没有确定的取值口径，"
            f"无法可靠落到具体分区；请写明具体日期或滚动窗口"
            f"（如「2026-10-01 到 2026-10-07」、「近7天」）。"
        )
    text = span[0]
    slot = resolve_time(text, today=anchor)
    # 片段前后的限定与首步一致地拒绝：只摘到旁边能解析的一部分就覆盖槽位，
    # 等于把另一个口径静默塞回执行。区间片段后的开口后缀（「今年以来」）只有
    # 在该区间确实覆盖到昨天（range_end == T-1：近7天/本周/本月/今年）时才
    # 跳过——「以来」对这类窗口不改变任何一天；上周/上个月/上季度/去年 的
    # 末端在昨天之前，「以来」要的是起点到昨天，跳过后缀等于把它们静默收窄
    # 成过去的封闭区间（上周以来 → 上周），必须像首步一样拒绝。
    _guard_span_context(
        question, span[1], span[2], anchor,
        skip_open_suffix=bool(
            slot.is_range and slot.range_end == (anchor - timedelta(days=1)).isoformat()
        ),
    )
    if _time_key(text) == _time_key(intent.time.expr):
        return intent
    # 以原话为准：覆盖模型的槽位，禁止按过期/缺省槽位静默降级成另一个窗口。
    intent.time = TimeSlot(expr=text, status="explicit", fragment=text)
    return intent


def _build_understanding(
    question: str,
    data: dict,
    previous: Intent | None,
    is_followup: bool,
    kb,
    today: date | None = None,
) -> Understanding:
    if not isinstance(data, dict) or not data:
        raise UnderstandingError(
            "没能读懂这个问题。请说清要查什么（指标、时间、分组），或问某个指标的口径。"
        )
    # 模型这一句**自己给出的**指标。和 followup 的上一轮兜底分开：「好的谢谢」的
    # 兜底指标是模型从上一轮抄来的，不能拿它把闲聊升级成取数。
    model_metric = _clean_slot(data.get("metric"))
    intent = _to_intent(
        data,
        fallback_metric=previous.metric if (is_followup and previous) else "",
        fallback_entity=_entity_to_inherit(question, previous) if (is_followup and previous) else None,
        fallback_time=previous.time if (is_followup and previous) else None,
    )
    _validate_entity_evidence(
        intent, question,
        _entity_to_inherit(question, previous) if (is_followup and previous) else None,
        kb.cards, is_followup=is_followup,
    )
    intent.attribution = _truthy(
        data.get("attribution", previous.attribution if (is_followup and previous) else False)
    )
    if is_followup and previous is not None:
        _apply_followup_slots(intent, data, previous, is_followup)
    _normalize_platform_entity(intent, question, previous if is_followup else None)
    _normalize_platform_filters(intent, question)

    raw_type = _clean_slot(data.get("request_type")).lower()
    if raw_type and raw_type not in REQUEST_TYPES:
        raise UnderstandingError(
            f"没看懂这是一个取数、查口径还是别的问题（识别成「{raw_type}」）；"
            f"请换一种说法，或写明要查的指标。"
        )
    request_type = raw_type or _infer_request_type(
        question, intent, metric_explicit=bool(model_metric)
    )
    # **能力/口径问题不执行 SQL。** 模型偶尔把「营收怎么算的」判成 data，
    # 把「现在有什么模块」判成 metric_list；用户问的不是某条 SQL 的结果。
    if (
        _CAPABILITY_QUESTION.search(question or "")
        and not model_metric
        and "指标" not in (question or "")
    ):
        request_type = "other"
    if (
        _VAGUE_QUALITY_QUESTION.search(question or "")
        and (kb is None or kb.match_by_alias_in_text(question or "") is None)
    ):
        # 模型可能硬猜一个指标（user_total/dau）；问句里没有任何别名证据时不执行。
        request_type = "other"
        intent.metric = ""
    if (
        request_type == "data"
        and _DEFINITION_QUESTION.search(question or "")
        and not _VALUE_ASK.search(question or "")
    ):
        request_type = "knowledge"
    # 原始明细/导出/SQL 在时间解析之前拦下：订单号里的长数字曾被当成
    # 多个日期窗口，用户看到的却是「一次只能按一个窗口取数」。
    if _SQL_STATEMENT.search(question or "") or _DETAIL_REQUEST.search(question or ""):
        request_type = "other"
        intent.metric = ""
    if (
        request_type == "knowledge"
        and _COMPARISON_DATA_QUESTION.search(question or "")
        and kb is not None
        and kb.match_by_alias_in_text(question or "") is not None
    ):
        request_type = "data"
    if _ENTITY_MAPPING_QUESTION.search(question or "") and not model_metric:
        request_type = "other"
        intent.metric = ""
    if _LINEAGE_QUESTION.search(question or "") and not _ANY_TABLE_TOKEN.search(question or ""):
        request_type = "other"
        intent.metric = ""
    if raw_type != "other" and intent.attribution and request_type == "data":
        request_type = "attribution"
    if request_type == "attribution":
        intent.attribution = True
    # **显式 other 不升级成 data**：模型已经说这是寒暄/不支持的请求时，即使它顺手
    # 带上了上一轮的指标，也只能回一句轻量答复——「好的谢谢」执行一条 SQL 是最坏的
    # 那种"看起来正常"的错误。
    if request_type == "data" and _PLEASANTRY.fullmatch((question or "").strip()):
        # 反过来也不行：模型把「谢谢你，先这样」判成 data、还给了指标槽位时，
        # 原话整句都是寒暄词，没有任何取数依据——强制按 other 只回一句，
        # 指标槽位是模型自造的，不能拿它执行 SQL。
        request_type = "other"

    # 时间状态只对取数/归因有意义；查口径和闲聊不参与日期换算。
    time_status, final_expr, time_fragment = "absent", "", ""
    no_metric_evidence = (
        not is_followup and (kb is None or kb.match_by_alias_in_text(question or "") is None)
    )
    if request_type in ("data", "attribution") and (not intent.metric or no_metric_evidence):
        # 没指标/没别名证据时先问指标，不要让「最近」的时间错抢先——用户还
        # 不知道要查什么，「没看懂时间最近」会把真正缺的东西藏起来。
        time_status, final_expr, time_fragment = "absent", "", ""
    elif request_type in ("data", "attribution"):
        anchor = _prepare_entry_today(today, kb, intent)
        time_status, final_expr, time_fragment = _validate_entry_time(
            question, data, intent, previous, is_followup, anchor
        )
        intent.time = TimeSlot(
            expr=final_expr, status=time_status, fragment=time_fragment
        )

    knowledge_kind, knowledge_target = "", ""
    if request_type == "knowledge":
        knowledge_kind, knowledge_target = _knowledge_slots(question, data, intent, kb)

    reply = _clean_slot(data.get("reply"))
    if request_type == "other" and _SQL_STATEMENT.search(question or ""):
        reply = (
            "你发来的是一段 SQL 查询语句，不是取数问题；本项目不能直接执行任意 SQL。"
            "可以告诉我指标名和时间范围，我会按指标卡片生成受限查询。"
        )
    elif request_type == "other" and _DETAIL_REQUEST.search(question or ""):
        reply = (
            "按订单号/原始明细导出这类请求不在取数范围；本项目只能按指标卡片做聚合查询，"
            "结果页可以导出本次查询的 CSV。请改用指标问法，例如「昨天支付金额是多少」。"
        )
    elif request_type == "other" and _ENTITY_MAPPING_QUESTION.search(question or ""):
        reply = (
            "知识库没有公司主体/开发者账号的映射；我只能查 app 的业务指标、指标口径和"
            "已同步表的结构。请换成指标问法，或提供具体表名。"
        )
    elif (
        request_type == "other"
        and _LINEAGE_QUESTION.search(question or "")
        and not _ANY_TABLE_TOKEN.search(question or "")
    ):
        reply = (
            "知识库只覆盖已同步表的表结构，没有看板/字段到表的血缘映射；"
            "请提供具体表名或指标名，我再帮你查。"
        )
    if request_type == "other" and _VAGUE_QUALITY_QUESTION.search(question or "") and not reply:
        reply = (
            "「用户质量」不是一个已录入的指标。可以看 DAU、女端消息回复率"
            "（female_reply_rate）、视频接通率（video_connect_rate）、退款率"
            "（refund_rate）等；请说明要看哪个指标和时间范围。"
        )
    if request_type == "other" and not reply and not _ENTRY_TIME_HINT.search(question or ""):
        # 纯空响应/没有可回答的内容：给用户一个能照着说的下一步。
        reply = ""

    return Understanding(
        request_type=request_type,
        intent=intent,
        is_followup=is_followup,
        time_status=time_status,
        time_fragment=time_fragment,
        knowledge_kind=knowledge_kind,
        knowledge_target=knowledge_target,
        reply=reply,
        raw=data,
    )


def understand(
    question: str,
    *,
    llm: LLMClient,
    model: str,
    kb,
    previous: Intent | None = None,
    today: date | None = None,
) -> Understanding:
    """Web/CLI 自然语言首步：一次模型调用完成请求分流与槽位解析。

    `kb` 是当前模式的 `MetricCatalog`：卡片摘要进 prompt，目录/时区用于校验。
    `previous` 必须是**同模式**最近一轮可用槽位（不同模式不继承）。
    模型输出不合法、类型未知或时间口径不完整时抛 `UnderstandingError`；
    调用方据此给提示且不执行任何取数 SQL。JSON 解析失败仍由 `LLMError` 表达，
    与"语义不成立"分开，便于上层决定是否回落到旧路由。
    """
    if _EXTERNAL_SHEET_LINK.search(question or ""):
        return Understanding(
            request_type="other",
            intent=Intent(),
            reply=(
                "我读不了飞书表格/文档链接里的内容，也不能按外部表格逐用户查询。"
                "请把要查的指标、时间范围和筛选条件直接写出来（例如「昨天支付金额」），"
                "或把表格里的关键条件整理成文字。"
            ),
        )
    cards = getattr(kb, "cards", []) if kb is not None else []
    if previous is not None:
        user = _followup_user(question, previous, cards, today)
        data = complete_json(
            llm, system=FOLLOWUP_SYSTEM + ENTRY_SYSTEM_SUFFIX, user=user,
            model=model, max_tokens=800,
        )
        is_followup = _truthy(data.get("is_followup", True))
    else:
        user = _date_hint(today) + question + _metric_contract(cards)
        data = complete_json(
            llm, system=SYSTEM + ENTRY_SYSTEM_SUFFIX, user=user,
            model=model, max_tokens=800,
        )
        is_followup = False
    # 固定基准日通过参数传进来；模型输出里没有这个字段。
    understanding = _build_understanding(
        question, data, previous, is_followup, kb, today=today
    )
    return understanding
