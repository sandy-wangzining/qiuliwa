# -*- coding: utf-8 -*-
"""否定/排除/括号/正向措辞的参数化回归矩阵（回修轮 6 起常驻）。

历轮收集的全部产品限定措辞合并成这一张矩阵：pipeline 与网页两个入口、
knowledge 与 ossie 两种模式、实体槽位漏填与已给两条分支，同一措辞各验一遍。

- 负向措辞（排除/除了/筛掉/裸「除」「非」紧贴/英文词根…）：澄清、零执行，
  不返回被排除产品的数，绝不反转成 `app_name = 'haven'` 正向过滤；
- 正向措辞（只看/只要/仅限/筛选 + 半角/全角括号）：按字典补回实体并在
  两侧 SQL 过滤，槽位已给同一产品时不误报两套限定；
- 中性语境（between 等、非常/除以/除法）：照常执行，不当产品点名。

无产品维度的多表卡（Ossie `refund_user_rate`）上点名产品是同一类事故：
正向点名走「无法按产品筛选」拒绝、负向点名走既有澄清，漏填/已给两分支零执行。
"""

from __future__ import annotations

import pytest

from src import pipeline
from src.datasource import FixtureDataSource
from src.kb import KnowledgeBase
from src.ossie import OssieKnowledgeBase
from src.tools.query_metric import _BARE_LOOKAHEAD_RE, _mention_polarity
from tests.test_pipeline import TODAY, StubLLM
from tests.test_query_conditions import _make_product_service, _result_event

# 中文负向措辞（构词语素/省略式/括号形态；历轮收集合并）。
_NEGATIVE_PHRASES = [
    "排除 haven",
    "除了 haven",
    "不含 haven",
    "剔除 haven",
    "筛选掉 haven",
    "筛掉 haven",
    "不包括 haven",
    "除去 haven",
    "刨除 haven",
    "删除 haven",
    "除了（haven）",
    "删掉 haven",
    "拿掉 haven",
    "除掉 haven",
    "除开 haven",
    "除 haven 外",
    "过滤掉 haven",
    "跳过 haven",
    "非 haven",
    "不想要 haven",
    "不需要 haven",
    "不考虑 haven",
    "移除 haven",
    "忽略 haven",
    "不要 haven",
    "不查 haven",
    "不包含 haven",
    "不算 haven",
    "清除 haven",
    "去掉 haven",
    "划掉 haven",
    "丢掉 haven",
    "刨掉 haven",
    "剔掉 haven",
    "移掉 haven",
    "haven 除外",
    "haven 之外",
    # 回修轮 6：无空格紧贴与全角括号形态（后行断言看不到产品首字符的那批）。
    "除haven外",
    "除haven",
    "非haven",
    "除（haven）外",
    "非（haven）",
]

# 回修轮 7：裸「除/非」与产品词之间的 Unicode 空白变体。轮 6 把旧断言
# 除(?=\s|[A-Za-z]) 的 \s 换成 [ \t]，U+3000/NBSP/细空格/行段分隔符/
# \f\v\r/零宽空格整类漏判成中性并静默执行，带「的」时还经兜底反转成
# app_name='haven' 正向过滤——整类常驻，不再只验个别码点。
_UNICODE_GAP_VARIANTS = [
    "\u3000", "\u00a0", "\u2002", "\u2003", "\u2007", "\u2009",
    "\u2028", "\u2029", "\u200b", "\f", "\v", "\r",
]
# 空白在裸「除/非」与产品词之间的四种省略式句式（带「的」/「外」尾缀）。
_UNICODE_GAP_FORMS = (
    "除{ws}haven的",
    "除{ws}haven外",
    "非{ws}haven",
    "非{ws}haven外",
)

NEGATIVE_QUESTIONS = [
    f"近7天各产品的退款率，{phrase}" for phrase in _NEGATIVE_PHRASES
] + [
    "refund rate for the last 7 days except haven",
    "refund rate for the last 7 days excluding haven",
    "refund rate for the last 7 days without haven",
    "refund rate for the last 7 days exclude haven",
    "refund rate for the last 7 days omit haven",
    "refund rate for the last 7 days skip haven",
    "refund rate for the last 7 days other than haven",
    "refund rate for the last 7 days apart from haven",
    "refund rate for the last 7 days excepting haven",
    "refund rate for the last 7 days not including haven",
    "refund rate for the last 7 days besides haven",
] + [
    f"近7天各产品的退款率，{form.format(ws=ws)}"
    for ws in _UNICODE_GAP_VARIANTS
    for form in _UNICODE_GAP_FORMS
]

POSITIVE_QUESTIONS = [
    "近7天只看 haven 的退款率",
    "近7天只要 haven 的退款率",
    "近7天仅限 haven 的退款率",
    "近7天只看（haven）退款率",
    "近7天只要（haven）退款率",
    "近7天仅限（haven）退款率",
    "近7天筛选（haven）退款率",
    "近7天筛选 haven 的退款率",
    "近7天单看 haven 的退款率",
    "近7天就看 haven 的退款率",
    "近7天只查 haven 的退款率",
    "近7天 haven 的退款率",
]

# Ossie refund_user_rate 没有产品维度：正向点名与负向点名都要在执行前拦下。
USER_RATE_QUESTIONS = [
    ("近7天只看 haven 的退款用户率", "无法按产品筛选"),
    ("近7天除了 haven 的退款用户率", "正向"),
    ("近7天除haven外的退款用户率", "正向"),
    ("近7天非haven的退款用户率", "正向"),
]


class CountingSource(FixtureDataSource):
    """记录真实执行次数：澄清/拒绝轮必须一次都不执行。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = 0

    def execute(self, sql, *args, **kwargs):
        self.calls += 1
        return super().execute(sql, *args, **kwargs)


@pytest.fixture(params=[None, {"type": "app", "value": "haven"}], ids=["槽位漏填", "槽位已给"])
def entity(request):
    """实体槽位两条分支：模型漏填，或模型已给 haven。"""
    return request.param


@pytest.fixture
def web_client(tmp_path, monkeypatch, entity):
    """网页入口：槽位桩按 entity 分支回填，问「各产品」才带产品分组。"""

    def slots(question):
        return {
            "metric": "退款率",
            "entity": entity,
            "time": {"expr": "近7天"},
            "dimensions": ["产品"] if "各产品" in question else [],
        }

    return _make_product_service(tmp_path, monkeypatch, slots=slots)


# ---------------------------------------------------------------------------
# 负向措辞：pipeline + 网页，两模式 × 槽位两条分支，澄清且零执行
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize("question", NEGATIVE_QUESTIONS)
def test_负向措辞_pipeline澄清零执行(kind, entity, question, tmp_path):
    datasource = CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent={
            "metric": "退款率", "entity": entity,
            "time": {"expr": "近7天"}, "dimensions": ["产品"], "filters": [],
        }),
        kb=kind(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and result.result is None, result.message
    assert "haven" in result.message and "正向" in result.message, result.message
    assert datasource.calls == 0, "负向限定必须零执行，绝不反转成正向过滤"


@pytest.mark.parametrize("mode", ["knowledge", "ossie"])
@pytest.mark.parametrize("question", NEGATIVE_QUESTIONS)
def test_负向措辞_网页澄清零执行(web_client, mode, question):
    result = _result_event(web_client.post("/api/query", json={
        "question": question, "query_mode": mode,
    }))
    assert not result["ok"], result["message"]
    assert result.get("data") is None, "澄清轮不执行 SQL"
    assert "haven" in result["message"] and "正向" in result["message"], result["message"]


# ---------------------------------------------------------------------------
# 正向措辞：pipeline + 网页，两模式 × 槽位两条分支，补回实体并双侧过滤
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [KnowledgeBase, OssieKnowledgeBase], ids=["knowledge", "ossie"])
@pytest.mark.parametrize("question", POSITIVE_QUESTIONS)
def test_正向措辞_pipeline补回实体双侧过滤(kind, entity, question, tmp_path):
    datasource = CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent={
            "metric": "退款率", "entity": entity,
            "time": {"expr": "近7天"}, "dimensions": [], "filters": [],
        }),
        kb=kind(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert result.result.row_count == 7, "只看 haven 的逐日结果是 7 天 7 行"
    assert result.sql.count("app_name = 'haven'") == 2, "两侧都要带产品筛选"
    assert datasource.calls == 1, "正向点名正常执行一次"


@pytest.mark.parametrize("mode", ["knowledge", "ossie"])
@pytest.mark.parametrize("question", POSITIVE_QUESTIONS)
def test_正向措辞_网页补回实体双侧过滤(web_client, mode, question):
    result = _result_event(web_client.post("/api/query", json={
        "question": question, "query_mode": mode,
    }))
    assert result["ok"], result["message"]
    assert result["query_conditions"]["entity"] == {"type": "app", "value": "haven"}
    assert result["sql"].count("app_name = 'haven'") == 2, "两侧都要带产品筛选"
    assert result["data"]["row_count"] == 7


# ---------------------------------------------------------------------------
# 无产品维度的多表卡（Ossie refund_user_rate）：点名即拒绝，零执行
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("question", "needle"), USER_RATE_QUESTIONS)
def test_退款用户率无产品维度_pipeline点名即澄清零执行(entity, question, needle, tmp_path):
    datasource = CountingSource()
    result = pipeline.run(
        question,
        llm=StubLLM(intent={
            "metric": "退款用户率", "entity": entity,
            "time": {"expr": "近7天"}, "dimensions": [], "filters": [],
        }),
        kb=OssieKnowledgeBase(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and result.result is None, result.message
    assert "haven" in result.message and needle in result.message, result.message
    assert datasource.calls == 0, "卡片无产品维度时点名产品必须零执行"


@pytest.fixture
def user_rate_client(tmp_path, monkeypatch, entity):
    def slots(question):
        return {
            "metric": "退款用户率", "entity": entity,
            "time": {"expr": "近7天"}, "dimensions": [],
        }

    return _make_product_service(tmp_path, monkeypatch, slots=slots)


@pytest.mark.parametrize(("question", "needle"), USER_RATE_QUESTIONS)
def test_退款用户率无产品维度_网页点名即澄清零执行(user_rate_client, question, needle):
    result = _result_event(user_rate_client.post("/api/query", json={
        "question": question, "query_mode": "ossie",
    }))
    assert not result["ok"], result["message"]
    assert result.get("data") is None, "澄清轮不执行 SQL"
    assert "haven" in result["message"] and needle in result["message"], result["message"]


# ---------------------------------------------------------------------------
# 极性层：紧贴/括号形态与不误伤对照（同一归一化 + token 扫描口径）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "term", "expected"),
    [
        ("除haven外", "haven", "negative"),
        ("除haven", "haven", "negative"),
        ("非haven", "haven", "negative"),
        ("除（haven）外", "haven", "negative"),
        ("非（haven）", "haven", "negative"),
        ("除 haven 外", "haven", "negative"),
        ("除了 haven", "haven", "negative"),
        ("排除 haven", "haven", "negative"),
        ("除非 haven", "haven", "negative"),
        ("非常 haven", "haven", ""),
        ("除以 haven", "haven", ""),
        ("除法 haven", "haven", ""),
        ("haven 除外", "haven", "negative"),
        ("haven 之外", "haven", "negative"),
        ("refund rate between apps", "between", ""),
        ("只看 haven", "haven", "positive"),
        ("只看（haven）", "haven", "positive"),
        ("筛选（haven）", "haven", "positive"),
    ],
)
def test_极性判定_紧贴括号形态与不误伤(text, term, expected):
    pos = text.find(term)
    assert pos >= 0
    assert _mention_polarity(text.lower(), pos, pos + len(term)) == expected


def test_极性判定_小句隔离不串():
    text = "排除 haven，只看 sitin"
    haven = text.find("haven")
    sitin = text.find("sitin")
    assert _mention_polarity(text, haven, haven + 5) == "negative"
    assert _mention_polarity(text, sitin, sitin + 5) == "positive"


# ---------------------------------------------------------------------------
# 回修轮 7 守卫：旧断言口径对**整类** Unicode 空白命中，不再只验个别码点
# ---------------------------------------------------------------------------


def test_旧断言口径_整类unicode空白命中():
    r"""轮 6 的覆盖回退点：旧断言 除(?=\s|[A-Za-z]) 对整类 Unicode 空白命中。

    任何一个 isspace 字符（U+3000/NBSP/细空格/行段分隔符/\f\v\r…）跟在裸
    「除/非」后面都必须算排除语境——换成 [ \t] 后这些分隔整类漏判。守卫按
    Unicode 全码位扫一遍，防止以后再把空白语义缩窄成个别码点；U+200B 不是
    isspace，单独并入同一判定。
    """
    for code in range(0x110000):
        char = chr(code)
        if char.isspace():
            assert _BARE_LOOKAHEAD_RE.search("除" + char), (
                f"U+{code:04X} 是 Unicode 空白，旧断言口径必须命中"
            )
    assert _BARE_LOOKAHEAD_RE.search("除\u200b"), "零宽空格与空白同一口径"


@pytest.mark.parametrize("ws", _UNICODE_GAP_VARIANTS)
def test_极性判定_unicode空白变体判负(ws):
    """裸「除/非」+ 任一变体空白 + 产品词：极性层必须判负，不能漏成中性。"""
    for head in ("除", "非"):
        text = head + ws + "haven"
        pos = len(text) - len("haven")
        assert _mention_polarity(text, pos, pos + 5) == "negative", (head, repr(ws))


# ---------------------------------------------------------------------------
# QW-05 平台否定：绝不反转成正向平台限定
# ---------------------------------------------------------------------------


def test_不要iOS_澄清零执行而不是反转成只看iOS(tmp_path):
    datasource = CountingSource()
    result = pipeline.run(
        "不要 iOS 的支付金额",
        llm=StubLLM(intent={
            "metric": "支付金额", "entity": {"type": "app", "value": "ios"},
            "time": {"expr": "2026-09-25"}, "dimensions": [], "filters": [],
        }),
        kb=KnowledgeBase(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert not result.ok and result.result is None, result.message
    assert "排除" in result.message and "ios" in result.message.lower()
    assert datasource.calls == 0, "否定的平台限定必须零执行，绝不反转成正向过滤"


def test_不要iOS_且模型已给否定筛选时保留(tmp_path):
    datasource = CountingSource()
    result = pipeline.run(
        "不要 iOS 的支付金额",
        llm=StubLLM(
            sql="SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925' AND platform <> 'ios'",
            intent={
                "metric": "支付金额", "entity": {"type": "app", "value": "ios"},
                "time": {"expr": "2026-09-25"}, "dimensions": [], "filters": ["平台不为ios"],
            },
        ),
        kb=KnowledgeBase(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert "platform <> 'ios'" in result.sql
    assert "平台限定为ios" not in result.sql
    assert datasource.calls == 1


def test_只看iOS_仍然转成正向平台筛选(tmp_path):
    datasource = CountingSource()
    result = pipeline.run(
        "只看 iOS 的支付金额",
        llm=StubLLM(
            sql="SELECT sum(amount) AS payment_amount FROM sitindw.dwd_trade_payment_di "
                "WHERE pt = '20260925' AND platform = 'ios'",
            intent={
                "metric": "支付金额", "entity": {"type": "app", "value": "ios"},
                "time": {"expr": "2026-09-25"}, "dimensions": [], "filters": [],
            },
        ),
        kb=KnowledgeBase(), datasource=datasource, today=TODAY, output_dir=tmp_path,
    )
    assert result.ok, result.message
    assert "platform = 'ios'" in result.sql
    assert datasource.calls == 1
