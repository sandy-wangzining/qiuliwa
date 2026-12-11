"""知识库自身的完整性检查。

指标卡片是**手写**的，而手写的东西会错：别名撞车、引用的表不存在、维度写了表里没有的字段、
口径过滤条件写得永远匹配不上。这些错误不会让程序崩，只会让某张卡片**静默失效**——
用户问它的时候查不出来，或者更糟：查出来了但数字不对。

所以卡片要像代码一样有测试。
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from pathlib import Path

import pytest

from src import multitable
from src.guard import check_sql, required_filter_fragments
from src.kb import (
    KnowledgeBase,
    KnowledgeBaseError,
    MetricNotRecorded,
    load_entities,
    load_metric_cards,
    load_schema_cache,
)
from src.sync_schema import ALLOWED_PREFIXES, SCHEMA_CACHE


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase()


def test_每个指标卡片都能加载(kb):
    assert kb.cards, "一张卡片都没有？"


def test_别名不冲突(kb):
    """两个指标共用一个别名，用户问那个词时命中的是谁就说不清了。"""
    owner: dict[str, list[str]] = defaultdict(list)
    for card in kb.cards:
        for alias in [card.metric, *card.aliases]:
            owner[alias.lower()].append(card.metric)
    dup = {k: v for k, v in owner.items() if len(v) > 1}
    assert not dup, f"这些别名被多个指标占用：{dup}"


def test_指标名是合法的英文标识(kb):
    for card in kb.cards:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", card.metric), f"{card.metric} 不是 snake_case"


def test_来源表在知识库里(kb):
    """卡片引用的表必须真的同步进来了，否则取数时才发现。

    多表卡片要检查**每一张**分量表——漏一张的症状是关联的那一侧查不到数，
    报错信息指向的表名还跟你以为的那张不一样。
    """
    for card in kb.cards:
        for table in card.tables:
            assert table.split(".")[-1] in kb.schema, (
                f"{card.metric} 引用的表 {table} 不在 schema 缓存里，先跑 sync_schema 同步"
            )


def test_运行时缓存不含ADS报表表(kb):
    """ADS / AL 是报表层，不是指标来源：同步器不收，运行时加载层也不认。

    历史缓存里混进过 18 张 ads_*：它们会进白名单和 prompt 字段清单，
    模型于是有机会去查报表口径；护栏本来就禁止 ADS，加载层必须同口径。
    """
    rejected = ("ads_", "al_", "mid_al_")
    raw = json.loads(SCHEMA_CACHE.read_text(encoding="utf-8"))
    raw.pop("_meta", None)
    assert raw, "schema 缓存不能为空"
    assert not [name for name in raw if name.lower().startswith(rejected)], (
        "schema 缓存里混进了报表层表："
        + "、".join(name for name in raw if name.lower().startswith(rejected))
    )
    unexpected = [name for name in raw if not name.startswith(ALLOWED_PREFIXES)]
    assert not unexpected, "schema 缓存里混进了数仓模型表以外的表：" + "、".join(unexpected)
    assert not [
        name for name in kb.allowed_table_names() if name.startswith(rejected)
    ]
    # 过滤只去掉报表层，卡片来源表必须一张不少。
    for card in kb.cards:
        for table in card.tables:
            assert table.split(".")[-1] in kb.schema, f"{card.metric} 的来源表被误删：{table}"


def test_加载层过滤旧缓存里的ADS表(tmp_path):
    """旧缓存文件没重新同步时，加载层也必须把 ADS 挡在运行时目录之外。"""
    raw = json.loads(SCHEMA_CACHE.read_text(encoding="utf-8"))
    raw.pop("_meta", None)
    dwd = next(name for name in raw if name.startswith("dwd_"))
    raw["ads_legacy_report_di"] = {**raw[dwd], "name": "ads_legacy_report_di"}
    path = tmp_path / "schema_cache.json"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    loaded = load_schema_cache(path)
    assert dwd in loaded
    assert "ads_legacy_report_di" not in loaded
    # key 是 ads_、body 的 name 是 dwd_ 的不一致缓存也要挡（按 key 再判一次）。
    raw["ads_key_only_di"] = dict(raw[dwd])
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    loaded = load_schema_cache(path)
    assert "ads_key_only_di" not in loaded


def test_多表卡片关联规则自洽(kb):
    """分量引用、关联键、表名、口径区分——都交给 multitable 的校验器判定。"""
    for card in kb.cards:
        problems = multitable.validate_card(card, kb)
        assert not problems, f"{card.metric} 的关联规则有问题：\n" + "\n".join(problems)


def test_可拆维度在表里真实存在(kb):
    """卡片写了一个表里没有的字段，模型会照着写进 GROUP BY，然后执行报错。

    多表卡片的维度要在**每一张**分量表里都有——只在一张表里有的字段没法当
    产出维度，关联时另一边根本没这个列。
    """
    for card in kb.cards:
        for table in card.tables:
            schema = kb.table(table)
            columns = {c.name.lower() for c in schema.columns}
            for column in card.entity_columns:
                assert column.name.lower() in columns, (
                    f"{card.metric} 的维度 {column.name} 在 {schema.bare_name} 里不存在"
                )


def test_口径过滤条件是可满足的(kb):
    """required_filters 写的必须是一段**合法 SQL 片段**。

    踩过的坑：一个 YAML 处理脚本把过滤条件里的单引号删了，
    `status = 'PAID'` 变成 `status = PAID`——护栏于是永远匹配不上，
    所有带过滤条件的指标全部查不出结果。这条测试就是钉住这个。
    """
    allowed = kb.allowed_table_names()
    broken: list[str] = []
    for card in kb.cards:
        fragments = required_filter_fragments(card.required_filters)
        if not fragments:
            continue
        sql = (
            f"SELECT 1 FROM {card.source_table} "
            f"WHERE pt = '20260925' AND " + " AND ".join(fragments)
        )
        verdict = check_sql(
            sql,
            allowed,
            partition_key="pt",
            required_filters=card.required_filters,
            partition_range=("20260925", "20260925"),
        )
        if not verdict.ok:
            broken.append(f"{card.metric}: {verdict.reason}")
    assert not broken, "这些卡片的过滤条件永远匹配不上：\n" + "\n".join(broken)


def test_口径过滤的括号说明必须能被剥掉(kb):
    """`required_filters` 里 `（…）` 的说明必须真的被剥掉。

    `guard._NOTE` 是 `[（(](?=[^)）]*[\\s一-鿿])[^)）'",]*[)）]`——**说明里不能出现
    单引号或英文逗号**，出了就匹配不上，整段说明会被当成要核对的 SQL 片段。

    踩过的坑（2026-11-17 发现）：`withdraw_auto_approve_rate` 的说明里写了
    ``dry_run = 'false'`` 这个反例，于是片段变成
    `dry_run = FALSE（true 是 … 写 dry_run = 'false' 会报 …）`。生成 SQL 里明明带了
    `dry_run = FALSE`，护栏仍判"缺少口径要求的过滤条件"，重试 3 次全败——**这个指标
    两种查询模式都查不出数**，而报错指向口径，看不出是说明文字的问题。

    判据用全角括号：能剥掉的话片段里不会再有 `（`/`）`。这不是在限制说明的内容，
    而是在要求"说明要么能剥掉，要么别写进 required_filters"（正文里随便写）。
    """
    bad: list[str] = []
    for card in kb.cards:
        for item in card.required_filters:
            for fragment in required_filter_fragments([item]):
                if "（" in fragment or "）" in fragment:
                    bad.append(f"{card.metric}: {fragment[:60]}…")
    assert not bad, (
        "这些卡片的括号说明剥不掉，护栏会永远判「缺少口径过滤」：\n"
        + "\n".join(bad)
        + "\n说明里不能有单引号或英文逗号；长解释请写进正文。"
    )


def test_过滤条件里不能用只会渲染在参考_sql_里的占位符(kb):
    """`required_filters` / 分量的 `filters` 只认 `{date}` 和 `{date_compact}`。

    `{pt}` / `{partition}` 是**参考 SQL 专用**的占位符，只有 `render_reference_sql`
    会替换它们。写进过滤条件里的话永远不会被渲染，护栏每次都会判"缺少口径过滤"，
    那张卡片从此查不出任何数——而错误信息指向口径，看不出是占位符的事。
    """
    bad: list[str] = []
    for card in kb.cards:
        items = list(card.required_filters)
        for component in card.components:
            items.extend(component.filters)
        for item in items:
            if "{pt}" in item or "{partition}" in item:
                bad.append(f"{card.metric}: {item}")
    assert not bad, (
        "这些过滤条件用了参考 SQL 专用的占位符，永远不会被渲染（换成 {date} 或写死日期）：\n"
        + "\n".join(bad)
    )


def test_多表卡片生成的_sql_能过护栏(kb):
    """多表 SQL 是代码拼的，但一样要过护栏。

    护栏除了拦截（ADS 层、敏感字段、非只读语句），还是**成本防线**——
    分区字面量检查在上面。代码拼的 SQL 漏了分区一样是全表扫描，
    一样按扫描量计费，不能因为「反正不会写错」就免检。
    """
    checked = 0
    for card in kb.cards:
        if not card.is_multi_table:
            continue
        sql = multitable.build_sql(card, "pt = '20260925'", kb)
        verdict = check_sql(
            sql,
            kb.allowed_table_names(),
            partition_key=card.partition.key,
            required_filters=multitable.declared_filters(card),
            partition_range=("20260925", "20260925"),
        )
        assert verdict.ok, f"{card.metric} 生成的 SQL 没过护栏：{verdict.reason}\n{sql}"
        checked += 1
    assert checked, "一张多表卡片都没有？那这条测试没在保护任何东西"


def test_单表卡片的参考_sql_通过本卡护栏(kb):
    """参考 SQL 是给模型的「验证过的写法」，它必须过得了本卡的护栏。

    踩过的坑：3 张通话卡缺 `status = 'PAID'`、2 张 ug 卡缺 `level = 'campaign'`——
    模型照抄参考 SQL 会被护栏拒绝并重试，白烧 LLM 与查询预算；补上过滤后
    参考 SQL 就不再教模型一条过不了的 SQL。
    """
    from src.partition import render_card_filters, render_reference_sql

    clause = "pt >= '20261101' AND pt <= '20261130'"
    failures: list[str] = []
    checked = 0
    for card in kb.cards:
        if card.is_multi_table or not card.reference_sql.strip():
            continue
        sql = render_reference_sql(card.reference_sql, clause)
        verdict = check_sql(
            sql,
            kb.allowed_table_names(),
            partition_key=card.partition.key,
            required_filters=render_card_filters(card.required_filters, clause),
            partition_range=("20261101", "20261130"),
            required_measure=card.compute.expression,
            provenance="model",
        )
        checked += 1
        if not verdict.ok:
            failures.append(f"{card.metric}: {verdict.reason}")
    assert checked, "一张单表卡片都没有？那这条测试没在保护任何东西"
    assert not failures, "这些卡片的参考 SQL 过不了自己的护栏：\n" + "\n".join(failures)


def test_固定过滤写进了定义(kb):
    """回答正文只展示 definition，不展示 caveats。

    `status = 'PAID'` / `level = 'campaign'` 不写进 definition 的话，用户
    看不出这个数是「已结算通话」或「广告计划层」的——数字正确但口径不可见。
    """
    expectations = {
        "call_duration_total": "PAID",
        "call_duration_avg": "PAID",
        "call_free_duration_total": "PAID",
        "ug_installs": "campaign",
        "ug_purchase_value": "campaign",
    }
    for metric, keyword in expectations.items():
        card = kb.match_metric(metric)
        assert keyword in card.definition, f"{metric} 的 definition 没写明固定过滤 {keyword}"


def test_每张卡片有口径和注意事项(kb):
    """口径是卡片存在的意义；注意事项是踩过的坑，写卡片时顺手记下来。"""
    for card in kb.cards:
        assert card.definition.strip(), f"{card.metric} 没有定义"
        assert card.compute.expression.strip(), f"{card.metric} 没有计算表达式"
        assert card.owner.strip(), f"{card.metric} 没有写 owner"
        assert card.caveats, f"{card.metric} 没有注意事项——哪怕写一条也好"


def test_分区字段和时区是显式写死的(kb):
    """sitindw 全是 pt；时区逐表不同（投放北京、其余美东），不能靠默认值蒙。"""
    for card in kb.cards:
        assert card.partition.key == "pt", f"{card.metric} 的分区字段应为 pt"
        assert card.partition.timezone in ("Asia/Shanghai", "America/New_York"), (
            f"{card.metric} 的时区写成了 {card.partition.timezone}"
        )


def test_指标名能被别名唯一命中(kb):
    """抽查：用户常说的那些词，都要能落到一张确定的卡片上。"""
    for word, expected in [
        ("支付金额", "payment_amount"),
        ("退款", "refund_amount"),
        ("收入", "payment_amount"),
        ("通话收入", "call_revenue"),
        ("通话订单数", "call_orders"),
        # 不带「通话」的付费用户数是支付口径；通话口径要带限定词，别混
        ("付费用户数", "pay_uv"),
        ("通话付费用户数", "call_payers"),
        ("投放花费", "ug_spend"),
        ("付费笔数", "pay_count"),
        ("退款笔数", "refund_count"),
        ("净营收", "net_revenue"),
        ("日活", "dau"),
        ("恋爱铃CTR", "video_ring_ctr"),
        ("视频接通率", "video_connect_rate"),
        ("ROAS", "ug_roas"),
    ]:
        assert kb.match_metric(word).metric == expected


def test_问法里带空格也要命中同一张卡片(kb):
    """空格是随手加的，不该改变命中结果。

    踩过的坑：用户写「PWA 视频收入」「XMP 花费」这种带空格的说法时，长别名匹配不上
    （别名里没空格），于是落到更短、更宽泛的别名上——payment_amount 的「收入」。
    错的答案是看着正常的，用户分不出来。
    """
    for word, expected in [
        ("投放 花费", "ug_spend"),
        ("投放　花费", "ug_spend"),  # 全角空格
        ("通话 收入", "call_revenue"),
        ("视频 接通率", "video_connect_rate"),
        ("恋爱铃 CTR", "video_ring_ctr"),
        ("付费 用户数", "pay_uv"),
        ("  退款  ", "refund_amount"),
    ]:
        assert kb.match_metric(word).metric == expected


def test_去掉空白不等于放宽匹配(kb):
    """归一化只吸收空白，**不做包含/模糊**——「付费率」仍然不能命中「付费金额」。

    这条是上一条的边界：把「忽略空白」写成「忽略字符」就会退化成包含匹配，
    而那正是 `match_metric` 刻意拒绝的东西（派生指标的分母完全不同）。
    """
    with pytest.raises(MetricNotRecorded):
        kb.match_metric("付费 率")
    with pytest.raises(MetricNotRecorded):
        kb.match_metric("付 费 率")


def test_长别名带空格时仍然优先于短别名(kb):
    """「通话 收入」要落到 call_revenue，不能因为空格输给 payment_amount 的「收入」。"""
    card = kb.match_by_alias_in_text("昨天通话 收入多少")
    assert card is not None and card.metric == "call_revenue"


# ---------------------------------------------------------------------------
# 热更新：改了文件不用重启服务
#
# 这几条盯的是一类"文档承诺 vs 实际行为"的落差：README 和 knowledge/README 都写着
# "加完指标不用重启"，而网页持有的是导入时的那一份 KnowledgeBase；业务字典的缓存
# 更是永远不失效（注释里写着 mtime 判断，代码里并没有）。承诺不成立的时候
# 用户会以为"我加的东西没生效"，然后去查一个根本不存在的问题。
# ---------------------------------------------------------------------------


def _write_card(path: Path, metric: str) -> None:
    path.write_text(
        f"""### {metric}

```yaml
metric: {metric}
aliases: [别名{metric}]
domain: sitin
definition: 测试用口径
source_table: sitindw.dwd_social_call_di
layer: DWD
partition: {{key: pt, format: yyyymmdd, timezone: America/New_York}}
compute: {{expression: "sum(amount) AS {metric}"}}
required_filters: [status = 'PAID']
```

#### 口径

测试用。
""",
        encoding="utf-8",
    )


def _stamp(path: Path, when: float) -> None:
    """把 mtime 设成一个确定的值。

    不靠 sleep：文件系统的时间戳精度不一定够，靠"写两次"来制造 mtime 差异
    在快的机器上会偶发失败。
    """
    os.utime(path, (when, when))


def test_改了卡片文件不用重启就能生效(tmp_path):
    metrics = tmp_path / "metrics"
    metrics.mkdir()
    card = metrics / "sitin.md"
    _write_card(card, "call_revenue")
    _stamp(card, 1_000)

    kb = KnowledgeBase(schema={}, metrics_dir=metrics)
    assert [c.metric for c in kb.cards] == ["call_revenue"]
    assert kb.refresh_if_changed() is False, "文件没变就不该重载"

    _write_card(card, "payment_amount")
    _stamp(card, 2_000)
    assert kb.refresh_if_changed() is True
    assert [c.metric for c in kb.cards] == ["payment_amount"]
    assert kb.match_metric("别名payment_amount").metric == "payment_amount"


def test_加载窗口里改的卡片不会被指纹漏掉(tmp_path, monkeypatch):
    """`__init__` 必须**先取指纹、再加载**。

    反过来的话：加载那 100ms 里保存的卡片，指纹记的是**新** mtime、内容却是**旧**的，
    于是 `refresh_if_changed` 此后永远返回 False——服务一直拿旧口径回答，
    而对外宣称的是"改了卡片不用重启"（README 与 `knowledge/README` 都这么写）。
    窗口靠 monkeypatch 造：真用并发写文件是随机的，测不稳。
    """
    metrics = tmp_path / "metrics"
    metrics.mkdir()
    card = metrics / "sitin.md"
    _write_card(card, "call_revenue")
    _stamp(card, 1_000)

    from src import kb as kb_module

    real_load = kb_module.load_metric_cards

    def load_then_someone_saves(directory):
        cards = real_load(directory)
        # 就在"内容读完了、还没记指纹"的这一刻，有人把卡片保存了
        _write_card(card, "payment_amount")
        _stamp(card, 2_000)
        return cards

    monkeypatch.setattr(kb_module, "load_metric_cards", load_then_someone_saves)
    hot = KnowledgeBase(schema={}, metrics_dir=metrics)
    assert [c.metric for c in hot.cards] == ["call_revenue"], "构造时读到的是改动前那一版"

    assert hot.refresh_if_changed() is True, "加载窗口里的改动被指纹吃掉了"
    assert [c.metric for c in hot.cards] == ["payment_amount"]


def test_半截卡片不会让知识库变得不可用(tmp_path):
    """正在编辑（YAML 只写了一半）时继续用上一版，而不是让所有取数开始报错。"""
    metrics = tmp_path / "metrics"
    metrics.mkdir()
    card = metrics / "sitin.md"
    _write_card(card, "call_revenue")
    _stamp(card, 1_000)
    kb = KnowledgeBase(schema={}, metrics_dir=metrics)

    card.write_text("### 写了一半\n\n```yaml\nmetric: x\n", encoding="utf-8")
    _stamp(card, 2_000)
    assert kb.refresh_if_changed() is False
    assert [c.metric for c in kb.cards] == ["call_revenue"], "坏文件不该把好的那份顶掉"

    _write_card(card, "payment_amount")
    _stamp(card, 3_000)
    assert kb.refresh_if_changed() is True, "改好之后应当能恢复刷新"
    assert [c.metric for c in kb.cards] == ["payment_amount"]


def test_missing_or_incomplete_schema_retains_snapshot_until_repaired(tmp_path):
    import json

    from src.kb import SCHEMA_CACHE

    schema_path = tmp_path / SCHEMA_CACHE.name
    original = json.loads(SCHEMA_CACHE.read_text(encoding="utf-8"))
    schema_path.write_text(json.dumps(original), encoding="utf-8")
    kb = KnowledgeBase(schema_path=schema_path)
    previous = kb.snapshot()
    table = previous.match_metric("payment_amount").source_table
    bare = table.split(".")[-1]
    old_comment = previous.table(table).comment

    schema_path.unlink()
    assert not kb.refresh_if_changed()
    assert kb.table(table).comment == old_comment
    schema_path.write_text(json.dumps({key: value for key, value in original.items() if key != bare}),
                           encoding="utf-8")
    assert not kb.refresh_if_changed()
    assert kb.table(table).comment == old_comment

    original[bare]["comment"] = "更新后的测试说明"
    schema_path.write_text(json.dumps(original), encoding="utf-8")
    assert kb.refresh_if_changed()
    assert kb.snapshot().table(table).comment == "更新后的测试说明"
    assert previous.table(table).comment == old_comment


def _write_entities(path: Path, keys: list[str]) -> None:
    body = "\n".join(f"  - key: {key}\n    value: {key}" for key in keys)
    path.write_text(f"column: app_name\nentries:\n{body}\n", encoding="utf-8")


def test_层级写错的卡片文件明确报错而不是悄悄零卡片(tmp_path):
    """域和指标写反了层级时，那个文件贡献 0 张卡片——静默的话没人知道。

    `load_metric_cards` 是唯一读 .md 卡片的地方，报错要能照着改：
    说清文件、说清正确的标题层级。旧格式 .yaml 早有对称的保护，这里补齐 .md 这一半。
    """
    metrics = tmp_path / "metrics"
    metrics.mkdir()
    (metrics / "wrong_level.md").write_text(
        "# 交易域\n\n## call_revenue 通话收入\n\n```yaml\nmetric: call_revenue\n```\n",
        encoding="utf-8",
    )
    with pytest.raises(KnowledgeBaseError, match="标题层级"):
        load_metric_cards(metrics)


def test_下划线开头的文件不参与加载(tmp_path):
    """`_模板.md` 里有 `### ` 标题和 yaml 块，但它是给人看的说明，不是卡片。

    跳过归跳过：既不该被当卡片加载，也不该被"有指标的迹象却零卡片"那条检查拦下。
    """
    metrics = tmp_path / "metrics"
    metrics.mkdir()
    (metrics / "_模板.md").write_text(
        "# 卡片怎么写\n\n### my_metric 示例\n\n```yaml\nmetric: my_metric\n```\n",
        encoding="utf-8",
    )
    assert load_metric_cards(metrics) == []


def test_改了业务字典立即生效(tmp_path):
    """业务字典的缓存以前永远不失效——改完必须重启，而注释里写着会看 mtime。"""
    path = tmp_path / "apps.yaml"
    _write_entities(path, ["haven"])
    _stamp(path, 1_000)
    _, entries = load_entities("app", entities_dir=tmp_path)
    assert [e.key for e in entries] == ["haven"]

    _write_entities(path, ["haven", "omigo"])
    _stamp(path, 2_000)
    _, entries = load_entities("app", entities_dir=tmp_path)
    assert [e.key for e in entries] == ["haven", "omigo"], "改了文件就该看到新条目"


def test_业务字典缓存并发载入不抛异常():
    """并发载入不同文件的业务字典（冒烟）。

    **这个用例并不去复现那个具体竞态**：`dictionary changed size during iteration`
    的窗口只有几微秒，在新版 CPython 上把切换间隔调到 1e-6、跑几百轮也撞不上
    （试过，一次没触发）。所以那把锁是**结构性**的防护——它保证"遍历 + 写入"
    这一对操作不会交错，而不是等测试撞出来才修。

    它的作用只是冒烟：将来真有人把锁拆了、又引入了更宽的窗口时，这里有机会抓到。
    别把它当成"这条路径已经验过了"。
    """
    import threading

    from src import catalog

    errors: list[BaseException] = []

    def worker(kind: str) -> None:
        try:
            for _ in range(80):
                # 清空缓存，逼出「未命中 → 遍历清理 → 写入」这条完整路径
                with catalog._ENTITIES_CACHE_LOCK:
                    catalog._ENTITIES_CACHE.clear()
                load_entities(kind)
        except BaseException as e:  # noqa: BLE001 — 要抓住任何异常，包括 RuntimeError
            errors.append(e)

    threads = [
        threading.Thread(target=worker, args=(kind,))
        for kind in ("app", "channel", "app", "channel")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, f"并发载入业务字典炸了：{errors[:3]}"


def test_业务字典的类型大小写不敏感():
    """`kind` 来自模型返回的槽位类型（`slot.type`），大小写不可控。

    而 macOS 的文件系统**不区分大小写**——`APPS.yaml` 能命中 `apps.yaml`，Linux 上
    不能。于是同一份代码在开发机上一路正常、上了生产就报"没听出是哪个 App"，
    两边的代码和知识库还完全一样，这种差异最难查。
    """
    from src.kb import ENTITIES_DIR, _entities_path

    for kind in ("app", "App", "APP", "apps", "APPS", "  App  "):
        path = _entities_path(kind, ENTITIES_DIR)
        assert path is not None, f"{kind!r} 没找到业务字典"
        assert path.name == "apps.yaml", f"{kind!r} 找到的是 {path.name}"

    assert _entities_path("", ENTITIES_DIR) is None
    assert _entities_path("no_such_kind", ENTITIES_DIR) is None


# ---------------------------------------------------------------------------
# 实体解析的词边界：字典里没有的名字**不许**被静默解析成别的 app
#
# 下划线在这套命名里是**名字分隔符**，不是词边界——字典里真实存在
# `beth_android` / `haven_pwa` / `doni_ios` / `calai_usa` … 二十多个下划线变体。
# 边界写成 `[a-z0-9]`（漏掉 `_`）时，`beth_ios` 这种**字典里没有**的写法会静默命中
# `beth` —— 查出来的是另一个 app 的数据，而界面上完全看不出来。
# 这是 `resolve_entity` docstring 里"绝不猜"要防的第一类错。
# 边界现在只有一份实现（`src/catalog.py::name_boundary_re`），实体与维度共用。
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "beth_ios",         # 字典里只有 beth / beth_android
        "beth_web",
        "haven_ios",        # 字典里只有 haven / haven_pwa
        "haven_android",
        "sitin_ios",
        "aura_tv",
        "doni_web",         # 这条本来就对（没有裸 doni），留着防回归
        "facebook_app",
        "afterpay",         # `af` ⊂ afterpay，最早踩到的那个
    ],
)
def test_字典里没有的名字不能静默解析成别的_app(kb, value: str):
    with pytest.raises(KnowledgeBaseError):
        kb.resolve_entity("app", value)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("beth", "beth"),
        ("beth_android", "beth_android"),   # 带下划线的真条目必须精确命中自己
        ("haven_pwa", "haven_pwa"),
        ("doni_ios", "doni_ios"),
        ("haven 昨天", "haven"),             # 自然语言里嵌着名字，空格是边界
        ("看下 sitin", "sitin"),
        ("beth_android 的收入", "beth_android"),  # 不能退化成 beth
    ],
)
def test_真实条目和自然语言写法都要命中(kb, value: str, expected: str):
    assert kb.resolve_entity("app", value).value == expected


def test_渠道过滤按小写比较_否则换张表就查不到():
    """UG 表写 `Facebook`，XMP 表写 `facebook`——同一个渠道，两种写法。

    实体过滤如果按原样比较大小写，「Facebook 的 XMP 花费」会查出 0 行，
    而回答只会说"分区里没有数据"，看不出是大小写。
    """
    from src.entity import filter_fragments

    fragment = filter_fragments({"channel": "Facebook"})
    assert fragment == ["lower(channel) = lower('Facebook')"]
    # app 字典的取值全是小写 slug，和表里一致，不需要多包一层 lower()
    assert filter_fragments({"app_name": "haven"}) == ["app_name = 'haven'"]

    verdict = check_sql(
        "SELECT sum(spend) AS xmp_spend FROM sitindw.dwd_traffic_xmp_ad_di "
        "WHERE pt = '20260925' AND lower(channel) = lower('Facebook')",
        {"dwd_traffic_xmp_ad_di"},
        required_filters=fragment,
    )
    assert verdict.ok, verdict.reason


# ---------------------------------------------------------------------------
# A4 实体条目只填 pkg_name 时不能被文件头的 app_name 覆盖
# ---------------------------------------------------------------------------


def test_只填_pkg_name_的实体条目按包名过滤(monkeypatch):
    """表头是 app_name、条目只写 pkg_name 时，以前会生成 `app_name = 包名`：
    查不到数，而错误信息只会说"没有数据"，不说过滤列选错了。
    """
    from src import catalog
    from src.models import EntityEntry

    entry = EntityEntry(key="probe", pkg_name="org.demo")
    monkeypatch.setattr(
        catalog, "load_entities", lambda kind: ("app_name", [entry])
    )
    kb = catalog.MetricCatalog([], {})
    resolved = kb.resolve_entity("app", "probe")
    assert resolved.as_filter(default_column="app") == {"pkg_name": "org.demo"}


def test_显式列和普通表头列仍然各按各的(monkeypatch):
    from src import catalog
    from src.models import EntityEntry

    explicit = EntityEntry(key="probe", column="package", value="org.demo")
    plain = EntityEntry(key="haven")
    monkeypatch.setattr(
        catalog, "load_entities", lambda kind: ("app_name", [explicit, plain])
    )
    kb = catalog.MetricCatalog([], {})
    assert kb.resolve_entity("app", "probe").as_filter("app_name") == {
        "package": "org.demo"
    }
    assert kb.resolve_entity("app", "haven").as_filter("app_name") == {
        "app_name": "haven"
    }


# ---------------------------------------------------------------------------
# QW-07 / QW-08 语义层快照与比率分母
# ---------------------------------------------------------------------------


def test_ossie_别名不冲突():
    """Ossie 快照 + 增量文件里的别名不能指向两张卡。"""
    from src.ossie import OssieKnowledgeBase

    owner: dict[str, list[str]] = defaultdict(list)
    for card in OssieKnowledgeBase().cards:
        for alias in [card.metric, *card.aliases]:
            owner[alias.lower()].append(card.metric)
    # 卡片把自己的指标名也列进 synonyms（ARPPU）不算冲突，只看跨卡片重名。
    dup = {
        key: sorted(set(value)) for key, value in owner.items() if len(set(value)) > 1
    }
    assert not dup, f"这些别名被多个指标占用：{dup}"


def test_比率分母为聚合金额时必须_nullif():
    """MaxCompute 的 DECIMAL 除以 0 会报 Data overflow，NULL 语义必须靠 nullif。

    分母是对金额/退款分量的 sum()（或引用 sum 分量）时，0 分母在生产上并不罕见
    （某天没支付、某产品只有退款）；没有 nullif 的比率会在那一天直接执行失败。
    """
    from src.ossie import OssieKnowledgeBase

    missing: list[str] = []
    for mode, cards in (
        ("knowledge", KnowledgeBase().cards),
        ("ossie", OssieKnowledgeBase().cards),
    ):
        for card in cards:
            expression = card.compute.expression
            if "/" not in expression:
                continue
            denominator = re.split(r"\s+as\s+", expression, flags=re.IGNORECASE)[0]
            denominator = denominator.rsplit("/", 1)[1].strip().lower()
            components = {component.key.lower() for component in card.components}
            decimal_denominator = (
                denominator.startswith("sum(")
                or denominator.startswith("count(distinct")
                or denominator in components
            )
            if decimal_denominator and "nullif(" not in denominator:
                missing.append(f"{mode}:{card.metric} → {expression}")
    assert not missing, "这些比率的分母没有 nullif 保护：\n" + "\n".join(missing)


def test_共享卡片的_alias_blockers_不能被增量文件覆盖丢失():
    """Ossie 增量覆盖同名指标时必须保留知识库的 blocker。"""
    from src.ossie import OssieKnowledgeBase

    knowledge = KnowledgeBase()
    ossie = OssieKnowledgeBase()
    lost: list[str] = []
    for card in knowledge.cards:
        try:
            snapshot = ossie.match_metric(card.metric)
        except KnowledgeBaseError:
            continue
        missing = set(card.alias_blockers) - set(snapshot.alias_blockers)
        if missing:
            lost.append(f"{card.metric}: {'、'.join(sorted(missing))}")
    assert not lost, "Ossie 覆盖后丢了这些 blocker：\n" + "\n".join(lost)


def test_通话卡统一_status与order_type过滤():
    """同属 dwd_social_call_di 的卡片必须用同一套口径过滤。"""
    kb = KnowledgeBase()
    missing: list[str] = []
    for metric in (
        "call_orders", "call_payers", "call_revenue",
        "call_duration_total", "call_duration_avg", "call_free_duration_total",
    ):
        card = kb.match_metric(metric)
        text = " ".join(card.required_filters)
        if "status = 'PAID'" not in text or "order_type IN" not in text:
            missing.append(metric)
    assert not missing, f"这些通话卡缺少统一过滤：{missing}"
