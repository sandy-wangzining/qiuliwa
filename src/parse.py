"""[1] 意图解析：自然语言 → 结构化槽位。

为什么这一步用 LLM：自然语言的表达无穷——"拆一下""看下""最近""近七天""上周到今天""上个月同期"，
规则枚举不完。但输出必须是严格的结构化 JSON，好让下游代码处理。

注意：这里只解析出**时间表达式**，不换算成日期——换算归 src/partition.py，那是纯计算。
"""

from __future__ import annotations

import logging
import re
from datetime import date

from src.llm import LLMClient, complete_json
from src.models import EntitySlot, Intent, TimeSlot

logger = logging.getLogger(__name__)

SYSTEM = """你是一个数据取数请求的解析器。把用户的问题拆成结构化槽位。

只输出一个 JSON 对象，字段如下：
{
  "metric": "指标名，用最通用的叫法（如 dau、充值金额、订阅金额）",
  "entity": {"type": "app|channel|country|none", "value": "用户提到的实体名，没有就空字符串"},
  "time": {"expr": "时间表达原样抄下来，如 昨天 / 近7天 / 上周 / 2026-09-20"},
  "dimensions": ["要拆解的维度，按用户原话填，如 产品 / 国家 / 操作系统"],
  "filters": ["新用户、仅ios、平台为ios或安卓、支付小时为8点等额外筛选原话；没有则空数组"],
  "attribution": false
}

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
   而 **"各渠道""所有产品""按国家"这类泛指是拆解维度，填 dimensions 不填 entity**。
   判断方法：能不能换成"=某个值"？能 → entity；是"每个都列出来" → dimension。
6. 用户问的是派生指标（付费率、留存率、转化率），metric 就照填——代码会判断知识库里有没有。
7. 不确定的字段留空，不要编。
   时间必须保留原话，包括中文数字日期，不能自行补年份或换算成具体日期。
   「8点」「下午3点」这类小时不是日期，不要写进 time；它是筛选（如「支付小时为8点」），放 filters。
   例如「昨天下午3点的支付金额」→ time={"expr":"昨天"}、filters=["支付小时为15点"]。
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


只输出 JSON，不要解释文字，不要 markdown 代码块。"""


FOLLOWUP_SYSTEM = """你是一个数据取数请求的解析器。用户在同一个会话里连续提问，
你要判断这一句是**接着上一轮问**，还是**换了新话题**。

只输出一个 JSON 对象：
{
  "is_followup": true 或 false,
  "metric": "...",
  "entity": {"type": "app|channel|country|none", "value": "..."},
  "time": {"expr": "..."},
  "dimensions": [...],
  "filters": null 或 ["合并后的额外筛选原话"],
  "query_options_changed": true 或 false,
  "attribution": false
}

规则：
1. 接着问 → is_followup=true，输出**合并后的完整槽位**：四个字段都要填，
   用户没改的从上一轮继承。
2. 换话题 → is_followup=false，当作全新问题解析，不要继承上一轮任何东西。
3. 判断标准是**这句话能不能单独成立**：
   - "近7天呢" 单独看没说指标 → 接上上一轮
   - "只看 sitin" 没说指标和时间 → 接上上一轮，只覆盖实体
   - "换成投放花费" 说了指标但没说时间 → 接上上一轮的时间
   - "昨天投放花费多少" 指标和时间都齐 → 新话题
4. **时间必须用这一句的原话**，不要继承上一轮的时间表达式——用户两天后再问"昨天"，
   指的是另一天。上一轮是"昨天"、这一句没说时间，才原样继承 "昨天"。
5. metric 必须填【已录入的指标】里的英文指标名，不要填别名。
6. **dimensions 按用户原话填，不要增加没要求的分组。** 同一指标未改变分组时填 null；
   "换成投放花费"只换指标、没要求拆解，dimensions 填空数组，
   不要因为换了指标就顺手补上几个看起来合理的维度。
   **时间粒度（按月/按天/按周/按季/按年）也算拆解**，按原话填进 dimensions。
7. **"各渠道""各产品"这类泛指是 dimensions，不是 entity。**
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
    （「那8月呢」「只看 haven」），attribution 继续填 true；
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
14. 时间保留原话，不要补年份；「8点」「下午3点」这类小时是筛选，不是日期，不要放进 time。
    「昨天下午3点」→ time 只留「昨天」，小时放 filters（如「支付小时为15点」）。
    系统、手机系统等维度保留原话；「按支付拆」不能猜成支付方式。
    多个产品或渠道用 entity.value 数组，逐个保留。
15. 只改时间、产品或分组时 query_options_changed=false；修改额外筛选、排序、Top N
    或聚合值条件时填 true。这个标志决定是否复用已经确认的查询参数。
"""


def parse_followup(
    question: str,
    previous: Intent,
    llm: LLMClient,
    model: str,
    cards,
    today: date | None = None,
) -> tuple[Intent, bool]:
    """把这一句和上一轮的槽位合并。返回 (合并后的意图, 是否是追问)。"""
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
    import json as _json

    user = (
        _date_hint(today)
        + f"【上一轮的槽位】\n{_json.dumps(prev_summary, ensure_ascii=False)}\n\n"
        f"【用户这一句】\n{question}"
        + _metric_hint(cards)
        + "\n\n只输出 JSON，不要解释文字，不要 markdown 代码块。"
    )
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
    # 归因意图跟着上一轮走（"9月为什么跌" → "那8月呢" 还是要归因）
    intent.attribution = _truthy(
        data.get("attribution", previous.attribution if is_followup else False)
    )
    if is_followup and intent.metric == previous.metric:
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
    _normalize_platform_entity(intent, question, previous if is_followup else None)
    return intent, is_followup


def _normalize_platform_entity(intent: Intent, question: str, previous: Intent | None = None) -> None:
    """模型偶尔把 iOS/Android 填成产品；原话明确提到时归回平台筛选。"""
    entity = intent.entity
    if entity is None or entity.type.lower() not in ("app", "platform", "os"):
        return
    values = entity.value if isinstance(entity.value, list) else [entity.value]
    platforms = [value.strip().lower() for value in values]
    if not platforms or any(
        value not in ("ios", "android")
        or not re.search(rf"(?<![a-z]){value}(?![a-z])", question, re.IGNORECASE)
        for value in platforms
    ):
        return
    intent.entity = previous.entity.model_copy(deep=True) if previous and previous.entity else None
    intent.filters.append("平台限定为" + "或".join(platforms))
    intent.plan = None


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
_NO_ENTITY_MARKERS = (
    "总的", "整体", "全部", "所有", "不分", "不拆", "都算", "总共", "一共",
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

    intent = Intent(
        metric=_clean_slot(data.get("metric")) or fallback_metric,
        entity=entity,
        time=time_slot,
        dimensions=data.get("dimensions") or [],
        filters=data.get("filters") or [],
        attribution=_truthy(data.get("attribution")),
    )
    if not intent.metric:
        intent.missing.append("metric")
    return intent


def parse_intent(question: str, llm: LLMClient, model: str, cards, today: date | None = None) -> Intent:
    """cards 是知识库里的指标卡片列表。

    把**别名**一起喂给模型，是这一步准确率的关键：只给指标名时，模型看到
    「ROI」不知道它就是 ug_roas、看到「通话营收」不知道它就是 call_revenue，
    只好把用户原话原样返回，下游的确定性匹配就落空了。给了别名，模型才有
    归一化的依据——语义泛化本来就该在这一步完成，不该留给检索。
    """
    hint = (
        _metric_hint(cards)
        + "\n\nmetric 字段**必须填上面某个指标名**（用英文名，不是别名）。"
        "\n例如用户说「ROI 怎么样」应填 ug_roas；说「妹子们挣了多少」应填 call_revenue。"
        "\n如果用户问的确实不在上面，metric 照实填它的名字，不要往上靠。"
    )
    data = complete_json(
        llm, system=SYSTEM, user=_date_hint(today) + question + hint, model=model, max_tokens=800
    )
    # 槽位缺失由代码判定（在 _to_intent 里），不交给模型自述——模型倾向说"齐了"
    intent = _to_intent(data)
    _normalize_platform_entity(intent, question)
    return intent
