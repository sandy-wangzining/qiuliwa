"""查询模式共用的指标查找、表结构与业务字典。"""

from __future__ import annotations

import difflib
import re
import threading
from pathlib import Path
from typing import Literal

import yaml

from src.config import ENTITIES_DIR
from src.models import EntityEntry, MetricCard, TableSchema

QueryMode = Literal["knowledge", "ossie", "mcs"]
MODE_LABELS: dict[QueryMode, str] = {
    "knowledge": "知识库", "ossie": "Ossie 模型", "mcs": "MaxCompute 本地语义包",
}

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

    def __init__(
        self, metric: str, known: list[str], mode: QueryMode = "knowledge",
        suggestions: list[str] | None = None,
    ) -> None:
        self.metric = metric
        self.known = known
        self.suggestions = list(suggestions or [])
        label = MODE_LABELS[mode]
        if self.suggestions:
            hint = "相近的已录入指标：" + "、".join(self.suggestions) + "。"
        else:
            hint = "没有找到相近的已录入指标。"
        super().__init__(
            f"「{metric}」还没有录入{label}。{hint}"
            f"完整指标目录见网页「指标目录」；"
            f"如果要查的是派生指标（如付费率、留存率），需要口径 owner 先确认它的计算方式"
        )


def metric_suggestions(
    cards: list[MetricCard], phrase: str, limit: int = 5,
) -> list[str]:
    """按字面相近度给出 3～5 个已录入指标，不把全量内部指标名倒给用户。"""
    needle = normalize_name(phrase)
    if not needle:
        return []
    scored: list[tuple[float, MetricCard]] = []
    for card in cards:
        best = 0.0
        for alias in [card.metric, *card.aliases]:
            text = normalize_name(alias)
            if not text:
                continue
            if needle == text:
                best = 1.0
            elif needle in text or text in needle:
                best = max(best, 0.8)
            else:
                score = difflib.SequenceMatcher(None, needle, text).ratio()
                # 「付费率」与「付费用户数」共享前缀「付费」，比只共享「费率」的
                # 「退款率」更相关；SequenceMatcher 只看字符集合时会把后者排前面。
                prefix = 0
                for left, right in zip(needle, text, strict=False):
                    if left != right:
                        break
                    prefix += 1
                # 英文短前缀（`abc` vs `ab_experiment_*`）不算语义相关。
                if prefix >= 2 and (not needle.isascii() or prefix >= 3):
                    score = max(score, 0.6 + 0.05 * prefix)
                best = max(best, score)
        if best >= 0.45:
            scored.append((best, card))
    scored.sort(key=lambda item: (-item[0], item[1].metric))
    suggestions: list[str] = []
    for _score, card in scored:
        label = card.aliases[0] if card.aliases else card.metric
        suggestions.append(f"{label}（{card.metric}）")
        if len(suggestions) >= limit:
            break
    return suggestions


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
    normalized = (kind or "").strip().lower()
    overlay = entities_dir / "app_aliases.yaml" if normalized in ("app", "apps") else None
    if overlay is not None and not overlay.exists():
        overlay = None
    # mtime 进 cache key：以前注释写着"mtime 变了才重读"，代码里却没有这个判断，
    # 于是改完业务字典必须重启服务才生效，而文档写的是改完就能用。
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:  # 正好被删/改名，当成未命中
        stamp = 0
    try:
        overlay_stamp = overlay.stat().st_mtime_ns if overlay is not None else 0
    except OSError:
        overlay_stamp = 0
    cache_key = (str(path), stamp, str(overlay), overlay_stamp)
    if use_cache:
        with _ENTITIES_CACHE_LOCK:
            cached = _ENTITIES_CACHE.get(cache_key)
        if cached is not None:
            return cached

    # 解析失败要包成 KnowledgeBaseError：YAMLError 不是 ValueError，
    # 以前会一路落到最外层的兜底，用户看到的是"取数过程中出错：…"，
    # 而真正要改的是那个 yaml 文件——错误信息里得写出文件名
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
            raise ValueError("顶层必须是对象，entries 必须是列表")
        entries = [EntityEntry.model_validate(item) for item in raw["entries"]]
    except yaml.YAMLError as e:
        raise KnowledgeBaseError(f"业务字典 {path.name} 不是合法 YAML：{e}") from e
    except (OSError, ValueError) as e:
        raise KnowledgeBaseError(f"业务字典 {path.name} 里有条目写错了：{e}") from e
    column = str(raw.get("column") or "").strip()
    # 自动生成的 apps.yaml 每次同步都会覆盖；人工别名放在覆盖层里，冲突时以
    # 自动生成的为准，只补它没有的 key（例如 KVIO -> jovia_android）。
    if overlay is not None:
        try:
            overlay_raw = yaml.safe_load(overlay.read_text(encoding="utf-8"))
            if not isinstance(overlay_raw, dict) or not isinstance(
                overlay_raw.get("entries"), list
            ):
                raise ValueError("顶层必须是对象，entries 必须是列表")
            overlay_column = str(overlay_raw.get("column") or "").strip()
            if overlay_column and column and overlay_column != column:
                raise ValueError(
                    f"column 必须与 {path.name} 一致（{column}），收到 {overlay_column}"
                )
            aliases = [EntityEntry.model_validate(item) for item in overlay_raw["entries"]]
        except yaml.YAMLError as e:
            raise KnowledgeBaseError(f"业务字典 {overlay.name} 不是合法 YAML：{e}") from e
        except (OSError, ValueError) as e:
            raise KnowledgeBaseError(f"业务字典 {overlay.name} 里有条目写错了：{e}") from e
        existing = {entry.key.lower() for entry in entries}
        entries.extend(entry for entry in aliases if entry.key.lower() not in existing)
    result: tuple[str, list[EntityEntry]] = (column, entries)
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
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", normalized):
        return None
    for candidate in (f"{normalized}.yaml", f"{normalized}s.yaml"):
        path = entities_dir / candidate
        if path.exists():
            return path
    return None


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


def _with_entity_column(entry: EntityEntry, header_column: str) -> EntityEntry:
    """把字典文件头声明的列名回填到条目上，**但保留显式的 pkg_name 语义**。

    以前一律回填 `column = entry.column or 文件头`：条目只填了 `pkg_name`
    （表头是 `app_name`）时，`EntityEntry.as_filter` 会走 `column='app_name'`，
    把包名当成 app 名去查——`app_name = 'org.demo'` 查不到数，而错误信息
    指向的是"没有数据"，不是"过滤列选错了"。

    条目自己带 `column` 时用它；只带 `pkg_name` 时**不回填**，让 `as_filter`
    按包名选 `pkg_name`；两者都没有才用文件头的列名。
    """
    if entry.column or entry.pkg_name:
        return entry
    return entry.model_copy(update={"column": header_column})


class MetricCatalog:
    def __init__(
        self, cards: list[MetricCard], schema: dict[str, TableSchema], *, mode: QueryMode = "knowledge",
    ) -> None:
        self._pair = (cards, schema)
        self.mode = mode

    @property
    def cards(self) -> list[MetricCard]:
        return self._pair[0]

    @property
    def schema(self) -> dict[str, TableSchema]:
        return self._pair[1]

    def refresh_if_changed(self) -> bool:
        return False

    def snapshot(self) -> MetricCatalog:
        """同一轮查询固定使用同一份指标和表结构。"""
        self.refresh_if_changed()
        return MetricCatalog(*self._pair, mode=self.mode)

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

        raise MetricNotRecorded(
            name.strip(), sorted({c.metric for c in self.cards}), self.mode,
            suggestions=metric_suggestions(self.cards, name),
        )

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

    def _blocked_spans(self, card: MetricCard, haystack: str) -> list[tuple[int, int]]:
        """`alias_blockers` 在归一化文本里占用的区间。"""
        spans: list[tuple[int, int]] = []
        for blocker in card.alias_blockers:
            needle = normalize_name(blocker)
            if not needle:
                continue
            start = haystack.find(needle)
            while start >= 0:
                spans.append((start, start + len(needle)))
                start = haystack.find(needle, start + 1)
        return spans

    def alias_occurrences(
        self, card: MetricCard, text: str, *, boundary: bool = False,
    ) -> list[tuple[int, int, str]]:
        """卡片在文本里**未被 alias_blockers 遮住**的别名出现 `(start, end, 别名)`。

        `boundary=True` 按名字字符边界匹配（与 `name_boundary_re` 同款），
        避免 `af` 命中 `afterpay`；`match_by_alias_in_text` 历史行为是裸子串，
        保持 `boundary=False`。两边共用这一份 blocker 判断，不再各写一套。
        """
        haystack = normalize_name(text)
        blocked = self._blocked_spans(card, haystack)
        found: list[tuple[int, int, str]] = []
        for alias in [card.metric, *card.aliases]:
            needle = normalize_name(alias)
            if not needle:
                continue
            if boundary:
                positions = [match.start() for match in name_boundary_re(needle).finditer(haystack)]
            else:
                positions = []
                start = 0
                while True:
                    index = haystack.find(needle, start)
                    if index < 0:
                        break
                    positions.append(index)
                    start = index + 1
            for index in positions:
                if any(
                    start <= index and index + len(needle) <= end
                    for start, end in blocked
                ):
                    continue
                found.append((index, index + len(needle), needle))
        found.sort()
        return found

    def has_unblocked_alias(self, card: MetricCard, text: str) -> bool:
        """问句里有没有这张卡片的别名命中（被 blocker 遮住的不算）。"""
        return bool(self.alias_occurrences(card, text))

    def blocker_hits_in_text(self, text: str) -> list[tuple[int, int, str]]:
        """任意卡片的 `alias_blockers` 词组在文本里的出现（最长优先、互不重叠）。

        「业务利润率」同时命中「业务利润率」和「利润率」时只保留外层那条；
        「业务利润和利润率」两条都保留。返回的是卡片里写的词组，可直接给用户看。
        """
        haystack = normalize_name(text)
        raw: list[tuple[int, int, str]] = []
        for card in self.cards:
            for blocker in card.alias_blockers:
                needle = normalize_name(blocker)
                if not needle:
                    continue
                start = haystack.find(needle)
                while start >= 0:
                    raw.append((start, start + len(needle), blocker))
                    start = haystack.find(needle, start + 1)
        raw.sort(key=lambda item: (item[0], -(item[1] - item[0])))
        chosen: list[tuple[int, int, str]] = []
        for start, end, phrase in raw:
            if any(start < other_end and end > other_start for other_start, other_end, _ in chosen):
                continue
            chosen.append((start, end, phrase))
        return chosen

    def match_by_alias_in_text(self, text: str) -> MetricCard | None:
        """在这段话里找**最长**的别名命中（长别名更具体：「总收入」优先于「收入」）。

        比长度比的是**归一化之后**的别名：带空格的写法（「PWA 视频收入」）也应该
        按「PWA视频收入」的长度参与竞争，否则它会输给更短的裸别名。

        `alias_blockers` 里的词组会遮住落在其中的别名命中：「业务利润」里的
        「利润」不能把 business_profit 的问题路由到 daily_profit；同一段话里
        如果另外还有一个独立的「利润」，它仍然可以命中。遮罩判断统一走
        `alias_occurrences`，避免模型路径和确定性路径各写一套。
        """
        best: tuple[int, MetricCard] | None = None
        for card in self.cards:
            for _start, _end, needle in self.alias_occurrences(card, text):
                if best is None or len(needle) > best[0]:
                    best = (len(needle), card)
        return best[1] if best else None

    def table(self, name: str) -> TableSchema:
        candidates = [name, name.split(".")[-1]]
        for key in candidates:
            for table_name, schema in self.schema.items():
                if table_name == key or table_name.split(".")[-1] == key:
                    return schema
        if self.mode != "knowledge":
            raise KnowledgeBaseError(f"表 {name} 未在 {MODE_LABELS[self.mode]}中声明")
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
        if not entries:
            raise KnowledgeBaseError(
                f"当前指标体系没有「{kind}」这类筛选维度，本次没有执行取数；"
                f"请去掉这个条件，或换一个支持该维度的指标。"
            )

        for entry in entries:
            if entry.key.lower() == needle:
                return _with_entity_column(entry, column)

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
            return _with_entity_column(winners[0], column)
        if len(contained) == 1:
            # 文件头声明的列名回填到条目上，实体解析才知道该过滤哪一列
            return _with_entity_column(contained[0], column)

        raise KnowledgeBaseError(
            f"业务字典里没有「{value}」（{kind}）。请确认名称，"
            f"或让口径 owner 把它加进 entities/{kind}s.yaml"
        )
