"""卡片文件解析：一个文件按域分章节，每个指标 = yaml 代码块 + Markdown 散文。

这个解析器的失败方式很隐蔽——**内容悄悄丢了**。写卡片的人写了一段口径，
解析器认不出标题、又没归到兜底位置，那段话就消失了：卡片还在、指标还能查，
但口径说明少了一块，没人会发现。

所以这里盯的不是"能不能解析"，而是**写下的东西一个都不能少**。
"""

from __future__ import annotations

import pytest

from src import cardfile
from src.cardfile import split_domains
from src.kb import KnowledgeBase


def _block(title: str, yaml_body: str, prose: str = "") -> dict:
    content = f"```yaml\n{yaml_body}\n```\n\n{prose}"
    return cardfile.load_metric_block(title, content, name="test.md")


# ---------------------------------------------------------------------------
# 切分
# ---------------------------------------------------------------------------


def test_按三级标题切出多个指标():
    text = (
        "# 文件说明\n\n## 交易域\n\n"
        "### a 甲\n\n```yaml\nmetric: a\n```\n\n"
        "### b 乙\n\n```yaml\nmetric: b\n```\n"
    )
    blocks = cardfile.split_metrics(text)
    assert [title for title, _ in blocks] == ["a 甲", "b 乙"]


def test_域章节只是导航不进口径():
    """指标属于哪个域看它 yaml 里的 domain，不看它在哪个章节下面。"""
    text = "## 甲域\n\n### a 甲\n\n```yaml\nmetric: a\ndomain: 乙域\n```\n"
    blocks = cardfile.split_metrics(split_domains(text)[0][1])
    assert [title for title, _ in blocks] == ["a 甲"]


def test_没分域的文件也认():
    """别因为少了一层标题就一条指标都读不出来。"""
    text = "### a 甲\n\n```yaml\nmetric: a\n```\n"
    assert [title for title, _ in cardfile.split_metrics(text)] == ["a 甲"]


def test_文件头说明不算指标():
    """一级标题下面是文件级介绍，不是卡片。"""
    assert cardfile.split_metrics("# 说明\n\n这段话不是指标\n") == []


def test_取第一个_yaml_块当字段():
    """后面 `#### 参考 SQL` 里的 ```sql 块不能被当成字段块。"""
    content = "```yaml\nmetric: a\n```\n\n#### 参考 SQL\n\n```sql\nselect 1\n```\n"
    front, prose = cardfile.extract_yaml_block(content, name="t.md", title="a")
    assert "metric: a" in front
    assert "select 1" in prose


def test_没有_yaml_块是明确的错误():
    with pytest.raises(ValueError, match="没有 yaml 代码块"):
        cardfile.extract_yaml_block("#### 口径\n\n忘了写字段块\n", name="t.md", title="a")


def test_yaml_块没闭合也报错():
    with pytest.raises(ValueError, match="没有闭合"):
        cardfile.extract_yaml_block("```yaml\nmetric: a\n", name="t.md", title="a")


# ---------------------------------------------------------------------------
# 文件级加载：有指标的迹象却读不出卡片
#
# 这一段的失败方式和"丢一段散文"不同——它丢的是**整个文件**：返回空列表是"成功"，
# 上层只当这个文件没有指标，用户问起来收到的是「还没有录入知识库」。
# ---------------------------------------------------------------------------


def test_标题层级写错时报错而不是悄悄零卡片(tmp_path):
    """域写成 `#`、指标跟着写成 `##` 时，文件里一个指标都读不出来。

    `## pay_count` 会被当成域、而域的内容里没有 `### `，于是 0 张卡片，
    整份内容静默丢掉。报错要能照着改：说清文件路径和正确的标题层级。
    """
    path = tmp_path / "wrong_level.md"
    path.write_text(
        "# 交易域\n\n## pay_count 付费笔数\n\n```yaml\nmetric: pay_count\n```\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="标题层级") as err:
        cardfile.load_cards(path)
    assert str(path) in str(err.value), "报错要指出是哪个文件"


def test_忘了写指标标题但有_yaml_块也报错(tmp_path):
    """只写了域和 yaml 块、忘了 `### 指标名`，同样一张卡片都读不出来。"""
    path = tmp_path / "no_heading.md"
    path.write_text("## 交易域\n\n```yaml\nmetric: pay_count\n```\n", encoding="utf-8")
    with pytest.raises(ValueError, match="标题层级"):
        cardfile.load_cards(path)


def test_没有指标的文件不该被这条拦下(tmp_path):
    """空文件和纯说明文件本来就该返回空列表——报错会把它们误伤成"坏文件"。"""
    empty = tmp_path / "empty.md"
    empty.write_text("", encoding="utf-8")
    assert cardfile.load_cards(empty) == []

    prose = tmp_path / "readme.md"
    prose.write_text("# 说明\n\n这个文件只是给人看的，没有指标。\n", encoding="utf-8")
    assert cardfile.load_cards(prose) == []


def test_层级正确的文件照常加载(tmp_path):
    """这条检查不能把正常的文件也拦下——域 + 指标都在时，卡片照出。"""
    path = tmp_path / "ok.md"
    path.write_text(
        "# 文件说明\n\n## 交易域\n\n### a 甲\n\n```yaml\nmetric: a\n```\n",
        encoding="utf-8",
    )
    assert [c["metric"] for c in cardfile.load_cards(path)] == ["a"]


# ---------------------------------------------------------------------------
# 章节归类
# ---------------------------------------------------------------------------


def test_口径进_note():
    data = _block("a", "metric: a", "#### 口径\n\n当日退款除以支付。\n")
    assert "当日退款除以支付" in data["compute"]["note"]


def test_坑进_caveats():
    data = _block("a", "metric: a", "#### 坑\n\n- 第一件事\n- 第二件事\n")
    assert data["caveats"] == ["第一件事", "第二件事"]


def test_参考_sql_进_reference_sql_并剥掉围栏():
    data = _block("a", "metric: a", "#### 参考 SQL\n\n```sql\nselect 1 from t where {partition}\n```\n")
    assert data["reference_sql"] == "select 1 from t where {partition}"


def test_上游进_upstream():
    data = _block("a", "metric: a", "#### 上游\n\n三张表 union all。\n")
    assert data["upstream"] == "三张表 union all。"


def test_标题含关键字就命中():
    """写的人不该背格式——"口径说明"、"注意事项"、"参考SQL"都该认。"""
    data = _block("a", "metric: a",
                  "#### 口径说明\n\nA\n\n#### 注意事项\n\n- B\n\n#### 参考SQL\n\n```sql\nC\n```\n")
    assert "A" in data["compute"]["note"]
    assert data["caveats"] == ["B"]
    assert data["reference_sql"] == "C"


def test_认不出的标题不丢内容():
    """最危险的失败方式：写下的口径悄悄地没了。宁可位置不完美，也不能丢。"""
    data = _block("a", "metric: a", "#### 一些杂七杂八的备注\n\n这段不能被丢掉。\n")
    assert "这段不能被丢掉" in data["compute"]["note"]


def test_没写三级标题的散文也算口径():
    data = _block("a", "metric: a", "直接写了一句说明。\n")
    assert "直接写了一句说明" in data["compute"]["note"]


def test_正文口径接在短口径后面():
    """definition 要短（它进 prompt 的【指标口径】），正文负责展开，是拼接不是覆盖。"""
    data = _block("a", "metric: a\ncompute: {expression: y, note: 短口径}",
                  "#### 口径\n\n展开的说明\n")
    assert data["compute"]["note"].startswith("短口径")
    assert "展开的说明" in data["compute"]["note"]


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------


def test_列表续行归到上一条():
    """Markdown 里长条目换行是常事，当成新条目会把一句话切成两半。"""
    data = _block("a", "metric: a", "#### 坑\n\n- 第一件事开头\n  接着写\n- 第二件事\n")
    assert data["caveats"] == ["第一件事开头 接着写", "第二件事"]


def test_坑章节没写成列表时整段算一条():
    data = _block("a", "metric: a", "#### 坑\n\n就一句话，忘了写横线。\n")
    assert data["caveats"] == ["就一句话，忘了写横线。"]


def test_正文的坑覆盖_yaml_里的():
    """正文是人刚写的、最新的，以它为准。"""
    data = _block("a", "metric: a\ncaveats: [旧的坑]", "#### 坑\n\n- 新的坑\n")
    assert data["caveats"] == ["新的坑"]


def test_空的小节不覆盖_yaml_里的字段():
    """小节标题写了、内容还空着时，不能拿空值去覆盖 yaml 里已经写好的字段。

    这正是文件头那条原则说的场景："宁可位置不完美，也不能让写下的东西悄悄消失"——
    覆盖之后卡片还在、指标还查得到，只是 caveats / upstream 空了，界面上看不出差别。
    """
    data = _block(
        "a",
        "metric: a\nupstream: yaml 里的上游\ncaveats: [yaml 里的坑]",
        "#### 坑\n\n#### 上游\n\n#### 参考 SQL\n\n",
    )
    assert data["caveats"] == ["yaml 里的坑"]
    assert data["upstream"] == "yaml 里的上游"
    assert "reference_sql" not in data

    # yaml 里本来就没写的字段，也别凭空多出一个空值
    assert "caveats" not in _block("b", "metric: b", "#### 坑\n\n")


# ---------------------------------------------------------------------------
# 真实知识库
# ---------------------------------------------------------------------------


def test_域文件里的指标都加载出来了():
    kb = KnowledgeBase()
    assert len(kb.cards) >= 15
    assert {c.metric for c in kb.cards} >= {
        "payment_amount", "refund_rate", "net_revenue", "dau",
        "call_revenue", "ug_roas", "video_ring_ctr",
    }


def test_每张卡片都有正文里的坑():
    """迁移过来的卡片，散文里的坑一条都不能少。"""
    for card in KnowledgeBase().cards:
        assert card.definition.strip(), f"{card.metric} 没有定义"
        assert card.caveats, f"{card.metric} 的坑全丢了？"
        assert card.compute.expression.strip(), f"{card.metric} 没有计算式"


def test_每张卡片都有参考_sql():
    """参考 SQL 会进 prompt 当例子，缺了模型就只剩文字描述可依靠。"""
    for card in KnowledgeBase().cards:
        assert card.reference_sql.strip(), f"{card.metric} 没有参考 SQL"
        assert "{partition}" in card.reference_sql or "{pt}" in card.reference_sql, (
            f"{card.metric} 的参考 SQL 里没有分区占位符——写死日期的话，"
            f"模型会照抄一个过期日期，而那个日期恰好能跑通、恰好返回空结果"
        )


def test_参考_sql_里不能有写死的日期():
    """同样的道理，用一条测试钉死：占位符之外不许出现 8 位日期字面量。"""
    import re

    for card in KnowledgeBase().cards:
        stripped = card.reference_sql.replace("{partition}", "").replace("{pt}", "")
        found = re.findall(r"'(20\d{6})'", stripped)
        assert not found, f"{card.metric} 的参考 SQL 里写死了日期 {found}"


def test_卡片里拼错的字段要在加载时报错():
    """拼错的键**不能静默丢弃**——那正是这个项目最怕的那类错数。

    实跑过：`MetricCard(..., totally_typo_field=123)` 默认配置下通过、字段被丢。
    而 `join.pre_aggregate` 写成 `preaggregate` 会回落默认值 → 求和类指标按明细
    关联 → **金额按匹配行数翻倍**，加载卡片时一声不吭、跑出来的数看着正常。

    `Intent` 故意**不在**这条规则里：它是从会话库读回来的，老记录里可能带着已经
    删掉的字段，加严会让那些历史打不开——那是数据丢失，不是防错。
    """
    import pydantic
    import pytest as _pytest

    from src.models import Intent, JoinSpec, MetricCard

    with _pytest.raises(pydantic.ValidationError):
        MetricCard(
            metric="x", definition="d", layer="DWD",
            compute={"expression": "sum(a) AS a"}, totally_typo_field=1,
        )

    with _pytest.raises(pydantic.ValidationError):
        # 正确的键是 `pre_aggregate`
        JoinSpec(on=[{"left": "a", "right": "b"}], preaggregate=True)

    # 老会话记录里的已删字段不该让历史打不开
    assert Intent.model_validate({"metric": "x", "premise": "down"}).metric == "x"


def test_域标题之前写的指标也要加载(tmp_path):
    """文件说明下面直接写指标、域标题在它下面，是常见排版。

    那段以前被**静默丢掉**——`split_domains` 有结果时只遍历域的内容。而
    `_raise_if_silently_empty` 的判据是"一张都没解析出来"，只丢一部分照不到：
    卡片文件里明明写着，用户问起来收到的却是「还没有录入知识库」。
    """
    path = tmp_path / "sitin.md"
    path.write_text(
        "# 说明：本文件的指标\n"
        "\n"
        "### 写在域前面\n"
        "\n"
        "```yaml\n"
        "metric: before_domain\n"
        "definition: 一句话口径\n"
        "layer: DWD\n"
        "compute:\n"
        "  expression: sum(amount)\n"
        "```\n"
        "\n"
        "## 交易域\n"
        "\n"
        "### 写在域里面\n"
        "\n"
        "```yaml\n"
        "metric: inside_domain\n"
        "definition: 一句话口径\n"
        "layer: DWD\n"
        "compute:\n"
        "  expression: sum(amount)\n"
        "```\n",
        encoding="utf-8",
    )
    metrics = [card["metric"] for card in cardfile.load_cards(path)]
    assert metrics == ["before_domain", "inside_domain"], metrics
