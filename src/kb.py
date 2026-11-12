"""知识库加载与检索。

知识库只手工维护两样东西：指标口径（knowledge/metrics/*.yaml）和业务字典（knowledge/entities/*.yaml）。
表结构是 sync_schema.py 从元数据同步生成的，不手工维护。

检索用关键词 + 别名匹配，不用向量检索——表名有分层前缀、字段有中文注释、
卡片有名有别名，这些强结构化信号下关键词匹配更准且零依赖（设计文档坑 #7）。
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path

import yaml

from src import cardfile
from src.cardfile import load_yaml
from src.config import KB_DIR
from src.models import EntityEntry, MetricCard, TableSchema
from src.sync_schema import SCHEMA_CACHE, load_cache
import contextlib

logger = logging.getLogger(__name__)

METRICS_DIR = KB_DIR / "metrics"
ENTITIES_DIR = KB_DIR / "entities"

_WHITESPACE_RE = re.compile(r"\s+", re.UNICODE)


def normalize_name(text: str) -> str:
    """指标名/别名比对用的归一化：小写 + 去掉全部空白（含全角空格）。

    为什么要去空白：中文问法里的空格是随手加的——「PWA 视频收入」「AI 成本」
    「XMP 花费」都很常见，而卡片别名里没有空格。不归一化的话，具体的长别名匹配
    不上，用户要么被判「还没录入」，要么落到更短更宽泛的别名上：实测
    「PWA 视频收入」会命中 payment_amount 的别名「收入」——一个看着正常的错数。

    只做空白归一，**不做模糊/包含放宽**，理由见 `match_metric` 的 docstring。
    """
    return _WHITESPACE_RE.sub("", (text or "").lower())

# 业务字典很小（几十到几百条），但每次实体解析都要重读一遍 YAML。
# 按 (文件, mtime) 缓存。**改文件立即生效**——改完业务字典还得重启服务，
# 那"知识库随时可改"这句话就是假的。
_ENTITIES_CACHE: dict[tuple[str, int], tuple[str, list[EntityEntry]]] = {}
# **这把锁是必须的**：`load_entities` 在每个"带实体的取数"里都会走（README 的第一个
# 例子就有实体），两个请求同时未命中时，一边在遍历这个 dict 清旧版本、另一边在往里写
# → `RuntimeError: dictionary changed size during iteration`。它**不是**
# `KnowledgeBaseError`，`_run_impl` 的分类捕不到，会一路落到最外层兜底，
# 用户看到"取数过程中出错"——一次本来能成的取数直接报销，而日志里只像一次抖动。
_ENTITIES_CACHE_LOCK = threading.Lock()


class KnowledgeBaseError(LookupError):
    """知识库里查不到——必须明确报错，不允许猜。"""


class MetricNotRecorded(KnowledgeBaseError):
    """指标没录入知识库。

    单独成一个类型（而不是靠匹配错误文案）是为了让调用方能**精确地**知道
    "这是缺指标"，从而推一条通知给维护者——知识库里该有哪些指标是用户问出来的，
    不问不知道。
    """

    def __init__(self, metric: str, known: list[str]) -> None:
        self.metric = metric
        self.known = known
        known_text = "、".join(known) or "（知识库为空）"
        super().__init__(
            f"「{metric}」还没有录入知识库。已知指标：{known_text}。"
            f"如果要查的是派生指标（如付费率、留存率），需要口径 owner 先确认它的计算方式"
        )


def load_metric_cards(metrics_dir: Path = METRICS_DIR) -> list[MetricCard]:
    # 旧格式还留在目录里就明确报错，而不是跳过它——跳过等于那张卡片连同它的
    # 口径一起消失了，用户问的时候只会看到"未录入"，没人知道文件其实还在
    stale = sorted(p.name for p in metrics_dir.glob("*.yaml"))
    if stale:
        raise KnowledgeBaseError(
            f"这些卡片还是旧的纯 YAML 格式：{'、'.join(stale)}。"
            f"现在的卡片是 front-matter + Markdown 正文，照 "
            f"knowledge/metrics/_模板.md 改一下：机器读的字段留在 --- 之间，"
            f"口径说明和坑用 Markdown 写在下面"
        )

    cards: list[MetricCard] = []
    for path in sorted(metrics_dir.glob("*.md")):
        if path.name.startswith("_"):
            continue  # _模板.md 这类下划线开头的是给人看的说明，不是卡片
        try:
            blocks = cardfile.load_cards(path)
        except Exception as e:
            raise KnowledgeBaseError(f"卡片文件 {path.name} 读不出来：{e}") from e
        for raw in blocks:
            try:
                cards.append(MetricCard.model_validate(raw))
            except Exception as e:  # 卡片写错就明确报出来，不要静默跳过
                raise KnowledgeBaseError(
                    f"{path.name} 里的指标「{raw.get('metric') or '（没写 metric）'}」"
                    f"格式不合法：{e}"
                ) from e
    return cards


def load_entities(
    kind: str, entities_dir: Path = ENTITIES_DIR, use_cache: bool = True
) -> tuple[str, list[EntityEntry]]:
    """返回 (落到 SQL 的列名, 条目列表)。

    **必须把文件头的 `column:` 带出来**——它才是该往哪个列上过滤。丢掉它去用
    「实体类型」当列名，会生成 `app = 'haven'` 这种不存在的列，
    SQL 报 no such column，重试三次后用户只看到一句「重试仍未成功」。
    """
    path = _entities_path(kind, entities_dir)
    if path is None:
        return ("", [])
    # mtime 进 cache key：以前注释写着"mtime 变了才重读"，代码里却没有这个判断，
    # 于是改完业务字典必须重启服务才生效，而文档写的是改完就能用。
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:  # 正好被删/改名，当成未命中
        stamp = 0
    cache_key = (str(path), stamp)
    if use_cache:
        with _ENTITIES_CACHE_LOCK:
            cached = _ENTITIES_CACHE.get(cache_key)
        if cached is not None:
            return cached

    # 解析失败要包成 KnowledgeBaseError：YAMLError 不是 ValueError，
    # 以前会一路落到最外层的兜底，用户看到的是"取数过程中出错：…"，
    # 而真正要改的是那个 yaml 文件——错误信息里得写出文件名
    try:
        raw = load_yaml(path.read_text(encoding="utf-8")) or {}
        entries = [EntityEntry.model_validate(item) for item in raw.get("entries", [])]
    except yaml.YAMLError as e:
        raise KnowledgeBaseError(f"业务字典 {path.name} 不是合法 YAML：{e}") from e
    except ValueError as e:  # pydantic 的 ValidationError 是 ValueError
        raise KnowledgeBaseError(f"业务字典 {path.name} 里有条目写错了：{e}") from e
    result: tuple[str, list[EntityEntry]] = (str(raw.get("column") or "").strip(), entries)
    if use_cache:
        with _ENTITIES_CACHE_LOCK:
            # 顺手清掉这个文件的旧版本，别让缓存随改文件一直涨。
            # 整段在锁内：遍历期间被别的线程写入就是这个模块最开始的注释说的那个
            # `RuntimeError`。
            for stale in [key for key in _ENTITIES_CACHE if key[0] == str(path)]:
                _ENTITIES_CACHE.pop(stale, None)
            _ENTITIES_CACHE[cache_key] = result
    return result


def _entities_path(kind: str, entities_dir: Path) -> Path | None:
    """业务字典文件的路径。`kind` 自己归一成小写再找。

    `kind` 来自模型返回的槽位类型（`slot.type`），大小写不可控。而 macOS 的文件系统
    **不区分大小写**——`APPS.yaml` 能命中 `apps.yaml`，Linux 上不能。于是同一份代码
    在开发机上一路正常、上了生产就报"没听出是哪个 App"，而两边的代码和知识库完全一样。
    这种"只在某一端复现"的差异最难查，所以在这一层就把它抹平。
    """
    normalized = (kind or "").strip().lower()
    if not normalized:
        return None
    for candidate in (f"{normalized}.yaml", f"{normalized}s.yaml"):
        path = entities_dir / candidate
        if path.exists():
            return path
    return None


def load_schema_cache() -> dict[str, TableSchema]:
    cache = load_cache()
    if not cache:
        logger.warning("knowledge/tables/schema_cache.json 为空，先跑 src.sync_schema")
    return cache


def name_boundary_re(name: str) -> re.Pattern[str]:
    """匹配「一个名字」的正则，按**名字字符边界**卡住，而不是裸子串。

    为什么必须有它：字典和卡片里的名字都很短（`af`、`os`、`id`），裸子串匹配会让
    `afterpay` 命中 `af`、`cost` 命中 `os` —— 命中之后查的是**另一个** app / 另一个
    维度的数据，而界面上完全看不出来。这是"绝不猜"要防的第一类错。

    **`_` 和 `-` 也算名字字符，不算边界。** 这套命名里下划线是名字分隔符
    （字典里真实存在 `beth_android` / `haven_pwa` / `doni_ios` / `calai_usa` … 25 个）。
    把它们当边界的话，`beth_ios` 这种**字典里根本没有**的写法会静默命中 `beth`，
    同样查错数据 —— 而它看起来"像是自动补全成功了"，用户不会察觉。
    空格、中文、标点才是真边界，所以 `haven 昨天`、`看下 sitin` 照样命中。

    **这是唯一实现。** 以前实体侧（`resolve_entity`）与维度侧
    （`retrieve._normalize_dimension`）各写了一遍，其中实体侧漏掉了 `_`，
    而两边的注释都声称"写法与对方同款"—— 于是这个洞在四个审查轮次里都没被看出来。
    现在两边共用这一份，并有一条扫描断言（`tests/test_invariants.py`）钉住
    "不许再出现别的词边界写法"。
    """
    return re.compile(rf"(?<![a-z0-9_-]){re.escape((name or '').lower())}(?![a-z0-9_-])")


class KnowledgeBase:
    """一次加载、多次查询。流水线每一步都从这里取上下文。

    卡片和表结构是**热更新**的：`refresh_if_changed()` 比对文件的 mtime，变了就重载。
    所以"加了指标不用重启"这句话是真的——以前它只对命令行成立（命令行每次新建
    一个实例），网页那边持有的是导入时的那一份，改了文件得重启才生效，
    而 README 和 knowledge/README 都写着不用重启。
    """

    def __init__(
        self,
        cards: list[MetricCard] | None = None,
        schema: dict[str, TableSchema] | None = None,
        metrics_dir: Path | None = None,
    ) -> None:
        self._metrics_dir = Path(metrics_dir or METRICS_DIR)
        # 显式传进来的部分不参与自动刷新——测试里的桩数据被"刷新"掉就是灾难
        self._reload_cards = cards is None
        self._reload_schema = schema is None
        # **成对存**：`cards` 和 `schema` 必须同时换掉（见 `refresh_if_changed`）。
        # 拆成两个属性分别赋值的话，热更新时另一个线程可能读到"新卡片 + 旧 schema"
        # 的中间态——而 `refresh_if_changed` 在**每个请求**里都被调用，护栏会在这个
        # 窗口里随机拦或放。单次属性赋值是原子的，读到的永远是一对。
        # **先取指纹、再加载**（`refresh_if_changed` 里就是这个顺序）：
        # 反过来的话，加载窗口（十几张卡片约 100ms）内被改动的那份文件，
        # 指纹记下的是**新** mtime、内容却是**旧**的——此后 `refresh_if_changed`
        # 永远判"没变"，服务一直拿旧口径回答，而对外宣称的是"改了卡片不用重启"。
        self._stamp = self._snapshot()
        self._pair: tuple[list[MetricCard], dict[str, TableSchema]] = (
            cards if cards is not None else load_metric_cards(self._metrics_dir),
            schema if schema is not None else load_schema_cache(),
        )
        self.reloads = 0
        # 连续加载失败次数：一次是手滑，连续三次就是"服务在用旧口径回答"
        self.reload_failures = 0

    @property
    def cards(self) -> list[MetricCard]:
        """指标卡片。与 `schema` 成对替换，读到的永远是一致的那一份。"""
        return self._pair[0]

    @property
    def schema(self) -> dict[str, TableSchema]:
        """表结构。与 `cards` 成对替换，读到的永远是一致的那一份。"""
        return self._pair[1]

    # ---- 热更新 ----

    def _snapshot(self) -> tuple[tuple[str, int], ...]:
        """知识库文件的"版本"：卡片文件的 mtime + 表结构缓存的 mtime。

        用 mtime 而不是内容哈希：这里只需要判断"变没变"，读一遍文件属性就够，
        每次都哈希一遍全部卡片是白花的开销。代价是同一纳秒内改两次看不出来——
        手写文档快不到那个程度。
        """
        stamp: list[tuple[str, int]] = []
        if self._reload_cards:
            with contextlib.suppress(OSError):
                stamp += [
                    (path.name, path.stat().st_mtime_ns)
                    for path in sorted(self._metrics_dir.glob("*.md"))
                ]
        if self._reload_schema:
            with contextlib.suppress(OSError):
                stamp.append(("schema_cache", SCHEMA_CACHE.stat().st_mtime_ns))
        return tuple(stamp)

    def refresh_if_changed(self) -> bool:
        """文件变了就重载，返回是否真的重载了。

        加载失败（正在编辑、YAML 只写了一半）时**保留上一版**并告警：知识库是
        整条链路的核心，不该因为一次手滑让所有取数都开始报错——用户宁可拿到
        一分钟前的口径，也不要拿到"知识库加载失败"。
        """
        if not (self._reload_cards or self._reload_schema):
            return False
        current = self._snapshot()
        if current == self._stamp:
            return False
        try:
            cards = load_metric_cards(self._metrics_dir) if self._reload_cards else self.cards
            schema = load_schema_cache() if self._reload_schema else self.schema
        except Exception as e:  # noqa: BLE001 — 半截文件不该让服务不可用
            self.reload_failures += 1
            if self.reload_failures < 3:
                # 第一次失败多半是"文件正写了一半"，保留上一版是对的
                logger.warning(
                    "知识库文件有变动但加载失败，继续用上一版（第 %d 次）：%s "
                    "keyword=kb_reload_failed",
                    self.reload_failures,
                    e,
                )
            else:
                # 连续失败就不是手滑了：服务在拿旧口径回答，而没人知道
                logger.error(
                    "知识库连续 %d 次加载失败，**一直在用旧口径**，请立刻检查 "
                    "knowledge/ 下的文件：%s keyword=kb_reload_failed",
                    self.reload_failures,
                    e,
                )
            return False
        # 一次赋值换掉两个：另一个线程读到的永远是一致的一对，
        # 不会撞见"新卡片 + 旧 schema"（见 `__init__` 里 `_pair` 的说明）
        self._pair = (cards, schema)
        self._stamp = current
        self.reloads += 1
        self.reload_failures = 0
        logger.info(
            "知识库已热更新 指标=%d 表=%d reloads=%d keyword=kb_reloaded",
            len(self.cards),
            len(self.schema),
            self.reloads,
        )
        return True

    # ---- [2] 指标定位：确定性匹配，不用 LLM ----

    def match_metric(self, name: str) -> MetricCard:
        """按 metric 名 + aliases 精确匹配卡片。

        刻意不做模糊/包含匹配：包含匹配会把「付费率」命中到「付费金额」上，
        而付费率是派生指标（要 DAU 做分母），口径完全不同。宁可报"还没录入"，
        也不要返回一个看起来正常的错数——这是本系统最容易犯也最贵的错误。

        先用 LLM 做这件事同样不可取：日志里说不清"命中哪张卡片、匹配的是哪个别名"。
        """
        if not name or not name.strip():
            raise KnowledgeBaseError("没听出你要查哪个指标，请说明指标名（如 DAU、充值金额）")
        needle = normalize_name(name)

        for card in self.cards:
            if normalize_name(card.metric) == needle:
                return card
        for card in self.cards:
            if any(normalize_name(alias) == needle for alias in card.aliases):
                return card

        raise MetricNotRecorded(name.strip(), sorted({c.metric for c in self.cards}))

    def match_metric_for_dimensions(self, card: MetricCard, dimensions: list[str]) -> list[str]:
        """校验"拆"的维度必须是卡片声明过的字段——模型不能自己发明维度名。"""
        allowed = {c.name.lower(): c.name for c in card.entity_columns}
        rejected = [d for d in dimensions if d.lower() not in allowed]
        if rejected:
            options = "、".join(c.name for c in card.entity_columns) or "（这张卡片没有可拆维度）"
            raise KnowledgeBaseError(
                f"指标「{card.metric}」不支持按 {'、'.join(rejected)} 拆分。可拆维度：{options}"
            )
        return [allowed[d.lower()] for d in dimensions]

    # ---- 别名契约复核：给 LLM 的指标选择做一道确定性兜底 ----
    #
    # 为什么需要：别名清单是"契约"（[1] 步把别名喂给模型就是为了让它归一化到指标名），
    # 但模型偶尔会选错，而且**错的答案是看着正常的**——实测「2026年每个月的总收入」
    # 两次跑出两个指标：一次 payment_amount（对），一次 net_revenue（净营收，扣了退款）。
    # 用户分不出后者答错了。

    def matches_any_alias(self, card: MetricCard, text: str) -> bool:
        """这张卡片的指标名或任一别名，有没有出现在这段话里（忽略空白差异）。"""
        haystack = normalize_name(text)
        return any(
            alias and normalize_name(alias) in haystack for alias in [card.metric, *card.aliases]
        )

    def match_by_alias_in_text(self, text: str) -> MetricCard | None:
        """在这段话里找**最长**的别名命中（长别名更具体：「总收入」优先于「收入」）。

        比长度比的是**归一化之后**的别名：带空格的写法（「PWA 视频收入」）也应该
        按「PWA视频收入」的长度参与竞争，否则它会输给更短的裸别名。
        """
        haystack = normalize_name(text)
        best: tuple[int, MetricCard] | None = None
        for card in self.cards:
            for alias in [card.metric, *card.aliases]:
                needle = normalize_name(alias)
                if needle and needle in haystack and (best is None or len(needle) > best[0]):
                    best = (len(needle), card)
        return best[1] if best else None

    def table(self, name: str) -> TableSchema:
        candidates = [name, name.split(".")[-1]]
        for key in candidates:
            for table_name, schema in self.schema.items():
                if table_name == key or table_name.split(".")[-1] == key:
                    return schema
        raise KnowledgeBaseError(f"表 {name} 不在知识库缓存里，先跑 src.sync_schema 同步")

    def allowed_table_names(self) -> set[str]:
        """护栏用的白名单：只认知识库里的表，防模型编表名。"""
        return {name.split(".")[-1].lower() for name in self.schema}

    # ---- [3] 实体解析：只能查字典 ----

    def resolve_entity(self, kind: str, value: str) -> EntityEntry:
        """实体解析只查字典。查不到就报错让用户确认，绝不接受模型推测。

        只允许"用户输入里包含条目名"这一个方向（"omigo 主应用" → omigo），
        反过来（"omi" → omigo）是危险的：猜出来的包名查的是别人的数据。
        """
        column, entries = load_entities(kind)
        needle = (value or "").strip().lower()
        if not needle:
            raise KnowledgeBaseError(f"没听出是哪个 {kind}，请说明")

        for entry in entries:
            if entry.key.lower() == needle:
                return entry.model_copy(update={"column": entry.column or column})

        # 包含方向要按**词边界**，不能是裸子串：字典里的 `af` 是 "afterpay" 的子串，
        # 裸子串会让"afterpay"静默查成 af 那个 app 的数据——而界面上完全看不出来。
        # 边界写法见 `name_boundary_re`（**唯一实现**，维度映射那边共用同一份）。
        contained = [e for e in entries if name_boundary_re(e.key).search(needle)]
        if len(contained) > 1:
            # 取**最长**的那个键，而不是文件里的第一条：字典里 22 条是另一条的子串
            # （beth ⊂ beth_android、haven ⊂ haven_pwa），按顺序取会静默命中错的应用——
            # "afterpay" 曾经匹配到 "af"，查出来的是另一个 app 的数据，
            # 而界面上完全看不出来。这是"绝不猜"要防的第一类错。
            longest = max(len(e.key) for e in contained)
            winners = [e for e in contained if len(e.key) == longest]
            if len(winners) > 1:
                names = "、".join(e.key for e in winners)
                raise KnowledgeBaseError(f"「{value}」同时匹配到 {names}，请说明是哪一个")
            return winners[0].model_copy(update={"column": winners[0].column or column})
        if len(contained) == 1:
            # 文件头声明的列名回填到条目上，实体解析才知道该过滤哪一列
            return contained[0].model_copy(update={"column": contained[0].column or column})

        raise KnowledgeBaseError(
            f"业务字典里没有「{value}」（{kind}）。请确认名称，"
            f"或让口径 owner 把它加进 knowledge/entities/{kind}s.yaml"
        )
