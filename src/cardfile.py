"""指标卡片文件：一个 Markdown 文件装全部指标，按域分章节。

## 文件长什么样

    # sitindw 指标知识库             ← 一级标题：文件说明，不是指标

    ## 交易域                        ← 二级标题：分域，只是给人导航用的

    ### pay_count 付费笔数            ← 三级标题：一个指标

    ```yaml                          ← 代码块里是**机器读的字段**
    metric: pay_count
    aliases: [付费笔数, 交易笔数]
    source_table: sitindw.dwd_trade_payment_di
    compute: {expression: "count(1) AS pay_count"}
    ```

    #### 口径                        ← 四级标题：给人读的散文
    底表一条交易一行，count(1) 就是笔数。

    #### 参考 SQL
    ```sql
    select count(1) as pay_count from ... where {partition}
    ```

    #### 坑
    - **笔数 ≠ 人数**

## 为什么这么分

`yaml` 代码块里是**代码要拿去干活**的：精确匹配卡片、护栏核对口径过滤、拼多表 SQL。
让模型从散文里抽这些，等于把已经建立起来的三道保证全拆了。

散文部分用 Markdown：写的人不用管引号转义（在 YAML 里顺手打个英文双引号就会把
字符串截断，而症状是整个知识库加载失败），编辑器里还能预览。

域这一层**只影响阅读顺序**，不进任何逻辑——指标属于哪个域看它 yaml 里的 `domain` 字段。
这样跨域的指标（比如付费率同时涉及交易和用户）不用硬挑一个。

## 认不出怎么办

散文标题认 `口径` / `参考 SQL` / `上游` / `坑` 这些关键字。**认不出的内容一律并进
口径说明**——宁可位置不完美，也不能让写下的东西悄悄消失。

## 以后要做向量检索

按标题切出来的每个 `### ` 节就是一个天然 chunk：指标名是标签、yaml 是元数据、
散文是内容。文件数量不影响切法——切的是标题层级，不是文件边界。
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml

try:  # libyaml：同样的安全语义，实测快 13 倍
    from yaml import CSafeLoader as _SafeLoader
except ImportError:  # pragma: no cover - 没编译 libyaml 的环境
    from yaml import SafeLoader as _SafeLoader


def load_yaml(text: str):
    """解析 YAML。**走 CSafeLoader（libyaml）而不是 `yaml.safe_load`。**

    安全语义一模一样（都是 safe 那一档），但实测快 **13 倍**：15 张卡片解析
    109 ms → 8 ms。而卡片解析占 `KnowledgeBase()` 加载耗时的 **95%**，
    那个加载发生在**每个进程启动**和**每次热更新**上——启动慢一秒，
    服务重启、命令行起一次就多等一秒，而改卡片是每天都会做的事。
    """
    return yaml.load(text, Loader=_SafeLoader)

logger = logging.getLogger(__name__)

# 散文小节标题关键字 → 落到卡片的哪个字段。**顺序有意义**，先匹配到的赢。
# 标题里含关键字就算命中（"### 参考SQL" 和 "### 参考 SQL 写法" 都认），省得写字的人背格式。
_SECTION_TARGETS = (
    ("sql", "reference_sql"),
    ("SQL", "reference_sql"),
    ("参考", "reference_sql"),
    ("口径", "note"),
    ("说明", "note"),
    ("计算", "note"),
    ("上游", "upstream"),
    ("来源", "upstream"),
    ("坑", "caveats"),
    ("注意", "caveats"),
    ("边界", "caveats"),
)

_FENCE_START = ("```yaml", "```yml")


def _split_by_heading(text: str, prefix: str, level: int) -> list[tuple[str, str]]:
    """按某个层级的标题切块，返回 [(标题, 块内容)]。

    标题之前的内容不属于任何块，丢掉——它们是给人读的导语，
    不是任何指标的一部分。层级从 1 数：`## ` 是 level 2。
    """
    marker = "#" * level + " "
    blocks: list[list[str]] = []
    for line in text.splitlines():
        if line.startswith(marker):
            blocks.append([line[len(marker) :].strip(), ""])
        elif blocks:
            blocks[-1][1] += line + "\n"
    return [(title, content) for title, content in blocks]


def split_domains(text: str) -> list[tuple[str, str]]:
    """按二级标题切出域章节（只影响阅读顺序，不进逻辑）。"""
    return _split_by_heading(text, "## ", 2)


def split_metrics(text: str) -> list[tuple[str, str]]:
    """按三级标题切出一个个指标，返回 [(标题, 块内容)]。"""
    return _split_by_heading(text, "### ", 3)


def split_subsections(prose: str) -> list[tuple[str, str]]:
    """按四级标题切散文，返回 [(标题, 内容)]。"""
    sections: list[list[str]] = []
    for line in prose.splitlines():
        if line.startswith("#### "):
            sections.append([line[5:].strip(), ""])
        elif sections:
            sections[-1][1] += line + "\n"
    return [(title, content.strip()) for title, content in sections]


def extract_yaml_block(content: str, *, name: str, title: str) -> tuple[str, str]:
    """从一个指标块里切出 yaml 代码块和后面的散文。

    取**第一个** ```yaml 块当机器字段——后面 `### 参考 SQL` 里的 ```sql 块不受影响。
    """
    lines = content.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() in _FENCE_START:
            start = index
            break
    if start is None:
        raise ValueError(
            f"{name} 的「{title}」里没有 yaml 代码块。指标的字段要写在 "
            f"```yaml ... ``` 里，照 knowledge/metrics/_模板.md 写"
        )
    for end in range(start + 1, len(lines)):
        if lines[end].strip() == "```":
            return "\n".join(lines[start + 1 : end]), "\n".join(lines[end + 1 :])
    raise ValueError(f"{name} 的「{title}」里 yaml 代码块没有闭合（缺一个 ```）")


def classify(title: str) -> str:
    for keyword, target in _SECTION_TARGETS:
        if keyword in title:
            return target
    return "note"  # 认不出就并进口径说明，不要丢


def bullet_items(text: str) -> list[str]:
    """把 Markdown 列表拆成条目。

    非列表行当作上一条的续行——Markdown 里长条目换行是常事，
    当成新条目会把一句话切成两半。没有列表时整段作为一条。
    """
    items: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("- ", "* ")):
            items.append(stripped[2:].strip())
        elif items:
            items[-1] += " " + stripped
        else:
            items.append(stripped)
    return items


def _strip_sql_fence(text: str) -> str:
    """剥掉参考 SQL 外面的 ``` 围栏——卡片里存纯 SQL，进 prompt 时再自己包。"""
    lines = text.strip().splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def load_metric_block(title: str, content: str, *, name: str) -> dict:
    """一个指标块 → 可以直接交给 MetricCard 校验的字典。"""
    front, prose = extract_yaml_block(content, name=name, title=title)
    data = load_yaml(front)
    if not isinstance(data, dict):
        raise TypeError(f"{name} 的「{title}」yaml 块不是键值对")

    metric = str(data.get("metric") or "").strip()
    # 标题里第一个词通常就是指标名。对不上多半是复制粘贴改漏了——
    # 这里只提醒，因为标题是给人看的；测试里会当成错误拦下来
    head = title.split()[0] if title.split() else ""
    if metric and head and head != metric:
        logger.warning("卡片标题「%s」和 metric=%s 对不上，确认一下", title, metric)

    notes: list[str] = []
    for sub_title, sub_content in split_subsections(prose):
        target = classify(sub_title)
        if target == "note":
            notes.append(sub_content)
        elif target == "upstream":
            # **空小节不覆盖**：在 `#### 坑` 下留了空行、而 caveats 写在 yaml 里时，
            # 一个空字符串就能把 yaml 的值清掉——卡片还在、内容没了，界面上看不出差别。
            # 文件头的原则是"宁可位置不完美，也不能让写下的东西悄悄消失"。
            if sub_content:
                data["upstream"] = sub_content
        elif target == "reference_sql":
            sql_text = _strip_sql_fence(sub_content)
            if sql_text:
                data["reference_sql"] = sql_text
        elif target == "caveats":
            # 正文里写了坑，就以正文为准——那是人刚写的、最新的
            items = bullet_items(sub_content)
            if items:
                data["caveats"] = items

    # 没写小标题、直接在指标块里写散文的也算口径说明，别丢
    leftover = prose.split("#### ", 1)[0].strip()
    if leftover:
        notes.insert(0, leftover)

    if notes:
        compute = data.setdefault("compute", {})
        if not isinstance(compute, dict):
            raise TypeError(f"{name} 的「{title}」compute 不是键值对")
        existing = str(compute.get("note") or "").strip()
        data["compute"]["note"] = "\n\n".join([existing, *notes]) if existing else "\n\n".join(notes)

    return data


def _metric_file_sign(text: str) -> str:
    """文件里"有指标"的迹象，返回一句给错误信息用的话；看不出来返回空串。

    只认 `### ` 标题和 ```yaml 代码块——这两样是指标块的构成要件。
    不含它们的文件就是没有指标可加载（空文件、纯散文的说明文件），静默放过。
    """
    lines = text.splitlines()
    if any(line.startswith("### ") for line in lines):
        return "有「### 」标题"
    if any(line.strip() in _FENCE_START for line in lines):
        return "有 yaml 代码块"
    return ""


def _raise_if_silently_empty(path: Path, text: str, cards: list[dict]) -> None:
    """有指标的迹象却一张卡片都没解析出来 → 报错，不要静默返回空列表。

    为什么这是一条硬检查：`[]` 是个**成功**的返回值，上层只会认为"这个文件没有指标"。
    层级写错正是这么发生的——域写成 `# 交易域`、指标跟着写成 `## pay_count`（或干脆
    忘了写 `### `），`split_domains` 有结果时只遍历域的内容，于是文件里一个 `### `
    都不剩，整份内容被丢掉而没有一处报错：卡片文件还在、内容也在，用户问起来收到的
    却是「「X」还没有录入知识库」，两边都不知道发生了什么。旧格式 .yaml 有对称的保护
    （见 kb.load_metric_cards），这里补上。
    """
    if cards:
        return
    sign = _metric_file_sign(text)
    if not sign:
        return
    raise ValueError(
        f"{path} {sign}，却一张卡片都没解析出来——这些内容会被静默丢掉。"
        f"检查标题层级：域用「## 域名称」、指标用「### 指标名」"
        f"（`# ` 一级标题是文件说明，不是域），指标的字段写在指标名下面的 "
        f"```yaml 块里，照 knowledge/metrics/_模板.md 写"
    )


def _before_first_domain(text: str) -> str:
    """第一个 `## ` 标题**之前**的那段（文件说明 `# …` 也算）。

    没有域标题时返回空串——那种文件整份都是 scope，别重复扫。
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("## "):
            return "\n".join(lines[:index])
    return ""


def load_cards(path: Path) -> list[dict]:
    """读一个指标文件，返回里面所有指标的字典。

    域这一层只是阅读顺序，遍历时直接穿过去——指标属于哪个域看它自己的
    `domain` 字段，不看它在哪个章节下面（跨域指标不用硬挑一个域）。
    """
    text = path.read_text(encoding="utf-8")
    domains = split_domains(text)
    # 没分域、直接把指标写在文件里也认——别因为少了一层标题就一条都读不出来
    scopes = [content for _, content in domains] if domains else [text]
    # **分过域也要扫"第一个 `## ` 之前"那段**：指标写在文件说明（`# `）下面、
    # 域标题上面是常见的排版，那段以前会被**静默丢掉**（只丢掉一部分，
    # `_raise_if_silently_empty` 的判据是"一张都没解析出来"，照不到这种）。
    head = _before_first_domain(text)
    if head.strip():
        scopes.insert(0, head)

    cards: list[dict] = []
    for scope in scopes:
        for title, content in split_metrics(scope):
            if content.strip():
                cards.append(load_metric_block(title, content, name=path.name))
    _raise_if_silently_empty(path, text, cards)
    return cards
