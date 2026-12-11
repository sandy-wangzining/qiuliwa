"""Markdown 知识库的指标卡片及表结构加载。"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from src import cardfile
from src.catalog import KnowledgeBaseError, MetricCatalog
from src.catalog import MetricNotRecorded as MetricNotRecorded
from src.catalog import _entities_path as _entities_path
from src.catalog import load_entities as load_entities
from src.config import ENTITIES_DIR as ENTITIES_DIR
from src.config import KB_DIR
from src.models import MetricCard, TableSchema
from src.sync_schema import ALLOWED_PREFIXES, SCHEMA_CACHE, load_cache

logger = logging.getLogger(__name__)
METRICS_DIR = KB_DIR / "metrics"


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


def load_schema_cache(path: Path = SCHEMA_CACHE) -> dict[str, TableSchema]:
    cache = load_cache(path)
    if not cache:
        raise KnowledgeBaseError("表结构缓存缺失或为空，请运行 src.sync_schema 同步")
    # 运行时目录只收数仓模型表（dim_/dwd_/dws_），和同步器的收表范围保持同一口径。
    # 历史缓存里混进过 18 张 ADS 报表表：它们会进白名单和 prompt 字段清单，
    # 模型于是有机会去查报表口径；护栏本来也禁止 ADS，这里在加载层再挡一道，
    # 旧缓存没有重新同步时也不会把 ADS 带回运行时。
    return {
        name: schema for name, schema in cache.items()
        # key 与 body 的 name 都要过：历史上出现过 key 是 ads_、body 指向
        # dwd_ 的不一致缓存，只看其中一个会把它放进运行时目录。
        if name.startswith(ALLOWED_PREFIXES)
        and schema.bare_name.startswith(ALLOWED_PREFIXES)
    }


class KnowledgeBase(MetricCatalog):
    def __init__(
        self,
        cards: list[MetricCard] | None = None,
        schema: dict[str, TableSchema] | None = None,
        metrics_dir: Path | None = None,
        *,
        schema_path: Path | None = None,
    ) -> None:
        self._metrics_dir = Path(metrics_dir or METRICS_DIR)
        self._schema_path = Path(schema_path or SCHEMA_CACHE)
        self._reload_cards = cards is None
        self._reload_schema = schema is None
        self._reload_lock = threading.Lock()
        try:
            self._stamp = self._snapshot()
            cards, schema = self._load(cards, schema)
        except (OSError, TypeError, ValueError) as error:
            raise KnowledgeBaseError(f"知识库无法加载：{error}") from error
        super().__init__(cards, schema)
        self.reloads = 0
        self.reload_failures = 0

    def _load(
        self, cards: list[MetricCard] | None, schema: dict[str, TableSchema] | None,
    ) -> tuple[list[MetricCard], dict[str, TableSchema]]:
        if cards is None:
            cards = load_metric_cards(self._metrics_dir)
            if not cards:
                raise KnowledgeBaseError("知识库中没有指标卡片，请检查 knowledge/metrics")
        if schema is None:
            schema = load_schema_cache(self._schema_path)
        if self._reload_cards and self._reload_schema:
            sources = {source for card in cards for source in card.tables}
            known = {key.split(".")[-1] for key in schema}
            if missing := sorted(source for source in sources if source.split(".")[-1] not in known):
                raise KnowledgeBaseError("指标来源表缺少结构：" + "、".join(missing))
        return cards, schema

    def _snapshot(self) -> tuple[tuple[Path, int, int], ...]:
        paths = []
        if self._reload_cards:
            paths.extend(sorted(
                p for p in self._metrics_dir.glob("*")
                if p.suffix == ".yaml" or (p.suffix == ".md" and not p.name.startswith("_"))
            ))
        if self._reload_schema:
            paths.append(self._schema_path)
        result = []
        for path in paths:
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            result.append((path, info.st_mtime_ns, info.st_size))
        return tuple(result)

    def refresh_if_changed(self) -> bool:
        with self._reload_lock:
            try:
                current = self._snapshot()
                if current == self._stamp:
                    return False
                candidate = self._load(
                    None if self._reload_cards else self.cards,
                    None if self._reload_schema else self.schema,
                )
                if self._snapshot() != current:
                    return False
            except (KnowledgeBaseError, OSError, TypeError, ValueError) as error:
                self.reload_failures += 1
                level = logging.WARNING if self.reload_failures < 3 else logging.ERROR
                logger.log(
                    level, "知识库更新失败，继续使用已验证版本（第 %d 次）：%s keyword=kb_reload_failed",
                    self.reload_failures, error,
                )
                return False
            self._pair = candidate
            self._stamp = current
            self.reloads += 1
            self.reload_failures = 0
            logger.info("知识库已热更新 指标=%d 表=%d keyword=kb_reloaded", len(self.cards), len(self.schema))
            return True
