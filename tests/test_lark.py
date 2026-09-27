"""飞书双向机器人的接线与失败姿态。

这块以前有个说大不大、说小不小的问题：README 把"飞书双向通道"列在"已经好了的"
里面，`docs/cross-platform.md` 却说"飞书通道还没启用"——**两份文档互相矛盾**，
而代码这边的事实是：没有任何地方调用 `lark.start()`，`lark-oapi` 也没装进 venv。

所以这里钉住两件事：
  1. 网页服务启动时真的会去拉这个长连接（不是只躺在 `src/lark.py` 里）
  2. 拉不起来只影响飞书通道本身：没凭证、没装 SDK、连不上，HTTP 照常服务，
     而且日志里要有一句能照着做的
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from types import SimpleNamespace
from typing import ClassVar

from src import lark, web


def _event(text: str, chat_id: str = "oc_test") -> SimpleNamespace:
    """造一个飞书消息事件。text 传什么就是飞书 content 里的 text。"""
    message = SimpleNamespace(
        chat_id=chat_id,
        message_id="om_test",
        content=json.dumps({"text": text}, ensure_ascii=False),
    )
    return SimpleNamespace(event=SimpleNamespace(message=message))


class _InlineThread:
    """把"起线程"变成"直接调用"，测试就不用等线程了。"""

    def __init__(self, target=None, args=(), daemon=None, name=None):
        self._target, self._args = target, args

    def start(self):
        if self._target:
            self._target(*self._args)


def test_没配凭证时不启动(monkeypatch):
    monkeypatch.setattr(lark, "is_configured", lambda: False)
    assert web.start_lark_bot() is None


def test_双向问答关着时网页不拉长连接(monkeypatch):
    """默认就是关的。这条钉住"网页服务启动时不该起后台线程"——
    排障表让人看 `keyword=lark_bot_started`，日志说起了其实没起是最坏的误导。"""
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(lark, "bot_enabled", lambda: False)

    assert web.start_lark_bot() is None


def test_启用了就放到后台线程里(monkeypatch):
    """长连接是阻塞的，必须和网页服务共处一个进程且不挡启动。"""
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(lark, "bot_enabled", lambda: True)
    entered = threading.Event()

    def fake_start(*, acquired=None, **kwargs):
        if acquired is not None:
            acquired.set()  # 模拟"抢到单实例锁"——抢到才该打 lark_bot_started
        entered.set()
        time.sleep(0.2)

    monkeypatch.setattr(lark, "start", fake_start)

    thread = web.start_lark_bot()

    assert thread is not None and thread.daemon, "必须是守护线程，否则 Ctrl+C 退不掉"
    assert thread.name == "lark-bot"
    assert entered.wait(2.0), "线程应该真的跑起来了"


def test_没装_sdk_时不抛异常(monkeypatch):
    """`lark-oapi` 是 pyproject 里声明的依赖，但 venv 里可能没装。

    这种情况只该让飞书通道不生效（并留下一句"怎么装"），不该让后台线程静默死掉
    ——"飞书里问了没人回"是最难排查的一类问题。
    """
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    # 开关必须是开着的：默认关的时候 start() 在 import 之前就返回了，
    # 这条测试就会变成"验了开关关闭的分支"，跟它要验的事完全无关
    monkeypatch.setattr(lark, "bot_enabled", lambda: True)
    # sys.modules 里放 None 会让 `import lark_oapi` 抛 ImportError，
    # 用它模拟"没装 SDK"，而且不受这台机器上装没装影响
    monkeypatch.setitem(sys.modules, "lark_oapi", None)

    lark.start()  # 不抛异常就算通过


def test_关掉开关时不拉长连接(monkeypatch, caplog):
    """双向问答默认关：连飞书之前就该返回，并留下一句能照着做的日志。

    排障表让人搜 `lark_bot_disabled`，所以那句日志本身就是契约的一部分。
    """
    reached: list[int] = []
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(lark, "bot_enabled", lambda: False)
    monkeypatch.setitem(sys.modules, "lark_oapi", None)  # 万一开关没拦住，也别真去连飞书
    monkeypatch.setattr(lark, "_acquire_single_instance", lambda *a, **k: reached.append(1))
    caplog.set_level(logging.INFO)

    lark.start()

    assert reached == [], "开关是关的，不该走到建连接那一步"
    assert "lark_bot_disabled" in caplog.text


def test_锁被占时网页不谎报已启动(monkeypatch, caplog):
    """单实例锁被别人占着（发新版时先起新进程、再停老进程，很常见）时，
    线程会立刻退出——这时候打 `lark_bot_started` 就是在说谎，
    而排障表恰恰让人看这个关键字。
    """
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(lark, "bot_enabled", lambda: True)
    monkeypatch.setattr(lark, "start", lambda **kw: None)  # 抢不到锁：直接返回，不 set
    caplog.set_level(logging.INFO, logger="src.web")

    thread = web.start_lark_bot()

    assert thread is not None
    assert "lark_bot_started" not in caplog.text
    assert "lark_bot_locked" in caplog.text


def test_关掉开关时网页不谎报已启动(monkeypatch, caplog):
    """`keyword=lark_bot_started` 是排障表指着的词，不能在没启动时打出来。

    之前这里会先打"已交给后台线程"，线程里的 start() 紧接着因开关退出——
    日志说启动了、其实没有，照排障表查的人会被带去查凭证和 lark-oapi。
    """
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(lark, "bot_enabled", lambda: False)
    caplog.set_level(logging.INFO)

    assert web.start_lark_bot() is None

    assert "lark_bot_started" not in caplog.text
    assert "lark_bot_disabled" in caplog.text


def test_处理消息失败也要回一条消息(monkeypatch):
    """`handle_question` 跑在裸线程里，异常没人接——必须自己兜住并回话。

    以前一条 LLM 网关超时就能让它静默死掉：用户发了消息、永远没有回应，
    而我们这边只有一段没人看的栈。
    """
    sent: list[dict] = []
    patched: list[dict] = []
    texts: list[str] = []
    flushed: list[int] = []

    monkeypatch.setattr(lark, "_resources", lambda: ("kb", "ds"))
    monkeypatch.setattr(lark, "send_card", lambda chat_id, card: sent.append(card) or "om_1")
    monkeypatch.setattr(lark, "update_card", lambda mid, card: patched.append(card) or True)
    monkeypatch.setattr(lark, "reply_text", lambda chat_id, text: texts.append(text))
    monkeypatch.setattr(lark.notify, "flush", lambda: flushed.append(1))

    def boom(*a, **k):
        raise RuntimeError("网关超时")

    monkeypatch.setattr(lark.pipeline, "run", boom)

    lark.handle_question("昨天的通话收入", "chat-1")

    assert len(sent) == 1, "第一步就要把「取数中」卡片发出去"
    assert len(patched) == 1 and not texts, "出错要把同一张卡片改成错误卡，不能静默"
    assert patched[0]["header"]["template"] == "red", "失败用红色表头，一眼能看出来"
    body = json.dumps(patched[0], ensure_ascii=False)
    assert "取数过程中出错" in body
    assert "网关超时" in body, "真实错因要留着"
    assert flushed == [1], "守护线程发的通知，不等一下就丢了"


def test_正常路径回结果(monkeypatch):
    sent: list[dict] = []
    patched: list[dict] = []
    texts: list[str] = []
    monkeypatch.setattr(lark, "_resources", lambda: ("kb", "ds"))
    monkeypatch.setattr(lark, "send_card", lambda chat_id, card: sent.append(card) or "om_1")
    monkeypatch.setattr(lark, "update_card", lambda mid, card: patched.append(card) or True)
    monkeypatch.setattr(lark, "reply_text", lambda chat_id, text: texts.append(text))
    monkeypatch.setattr(lark.notify, "flush", lambda: None)

    class FakeResult:
        ok = True
        message = "通话收入：42"
        card = None
        result = None
        sql = "SELECT 1"
        html_path = None

    monkeypatch.setattr(lark.pipeline, "run", lambda *a, **k: FakeResult())

    lark.handle_question("昨天通话收入", "chat-2")

    assert len(sent) == 1 and not texts, "正常路径应该走卡片，而不是纯文本"
    assert sent[0]["header"]["title"]["content"] == "取数中…", "先回信：让用户知道收到了"
    assert "昨天通话收入" in json.dumps(sent[0], ensure_ascii=False), "回信里带上问题"
    body = json.dumps(patched[-1], ensure_ascii=False)
    assert "通话收入：42" in body
    assert "SELECT 1" in body, "飞书里的数要能追溯到 SQL"


def test_查询过程会实时刷新到卡片上(monkeypatch):
    """用户要的"thinking 过程"：把流水线的每一步 patch 到同一张卡片上。"""
    sent: list[dict] = []
    patched: list[dict] = []
    monkeypatch.setattr(lark, "_resources", lambda: ("kb", "ds"))
    monkeypatch.setattr(lark, "send_card", lambda chat_id, card: sent.append(card) or "om_1")
    monkeypatch.setattr(lark, "update_card", lambda mid, card: patched.append(card) or True)
    monkeypatch.setattr(lark, "reply_text", lambda chat_id, text: None)
    monkeypatch.setattr(lark.notify, "flush", lambda: None)
    class _TickTime:
        """每次问都往前走 2 秒——节流（1 秒）就不生效，三步各刷一次。
        用假模块而不是 patch 全局 time.monotonic，免得影响 pytest 自己的计时。"""

        now = 0.0

        def monotonic(self) -> float:
            _TickTime.now += 2.0
            return _TickTime.now

    monkeypatch.setattr(lark, "time", _TickTime())

    class FakeResult:
        ok = True
        message = "通话收入：42"
        card = None
        result = None
        sql = "SELECT 1"
        html_path = None

    def fake_run(question, **kw):
        emit = kw.get("emit")
        emit("parse", "正在理解你的问题…")
        emit("retrieve", "命中指标卡片 sitin.call_revenue")
        emit("partition", "统计分区 pt = '20260925'")
        return FakeResult()

    monkeypatch.setattr(lark.pipeline, "run", fake_run)

    lark.handle_question("昨天通话收入", "chat-4")

    progress = [card for card in patched if card["header"]["title"]["content"] == "取数中…"]
    assert len(progress) == 3, "三步应该各刷一次"
    body = json.dumps(progress[-1], ensure_ascii=False)
    assert "命中指标卡片 sitin.call_revenue" in body
    assert "统计分区 pt = '20260925'" in body
    assert patched[-1]["header"]["template"] == "blue", "最后一次是结果卡片"


def test_卡片发不出去时退回纯文本(monkeypatch):
    """卡片结构被拒或权限不足时，不能让用户什么都看不到。"""
    texts: list[str] = []
    monkeypatch.setattr(lark, "_resources", lambda: ("kb", "ds"))
    monkeypatch.setattr(lark, "send_card", lambda chat_id, card: None)
    monkeypatch.setattr(lark, "update_card", lambda mid, card: False)
    monkeypatch.setattr(lark, "reply_text", lambda chat_id, text: texts.append(text))
    monkeypatch.setattr(lark.notify, "flush", lambda: None)

    class FakeResult:
        ok = True
        message = "通话收入：42"
        card = None
        result = None
        sql = "SELECT 1"
        html_path = None

    monkeypatch.setattr(lark.pipeline, "run", lambda *a, **k: FakeResult())

    lark.handle_question("昨天通话收入", "chat-3")

    assert len(texts) == 2, "回信和结果都要退成纯文本"
    assert "收到，正在查询" in texts[0]
    assert "通话收入：42" in texts[1]


# ---------------------------------------------------------------------------
# 进方向的第一步：事件进来之后怎么办
#
# 这一层以前一行日志都没有，于是"我在飞书里发了消息它没反应"完全没法自查——
# 事件到底有没有到、文本被解析成了什么，只能靠猜。
# ---------------------------------------------------------------------------


def test_收到消息会交给处理函数(monkeypatch):
    handled: list[tuple[str, str]] = []
    monkeypatch.setattr(lark.threading, "Thread", _InlineThread)
    monkeypatch.setattr(lark, "handle_question", lambda q, c: handled.append((q, c)))

    lark._on_message(_event("昨天各渠道的投放花费"))

    assert handled == [("昨天各渠道的投放花费", "oc_test")]


def test_群里艾特机器人时占位符要清掉(monkeypatch):
    """群里 @ 机器人时，文本里会留下 `@_user_1`，它不是问题的一部分。

    不清掉的话，问题会带着一串无意义的占位符进解析器——虽然多半也能答对，
    但查问题时会让人怀疑是它导致的。
    """
    handled: list[str] = []
    monkeypatch.setattr(lark.threading, "Thread", _InlineThread)
    monkeypatch.setattr(lark, "handle_question", lambda q, c: handled.append(q))

    lark._on_message(_event("@_user_1 昨天各渠道的投放花费"))

    assert handled == ["昨天各渠道的投放花费"]


def test_空消息和斜杠命令不处理(monkeypatch):
    handled: list[str] = []
    monkeypatch.setattr(lark.threading, "Thread", _InlineThread)
    monkeypatch.setattr(lark, "handle_question", lambda q, c: handled.append(q))

    lark._on_message(_event("   "))
    lark._on_message(_event("/new"))

    assert handled == [], "空文本和斜杠命令都不该去查数"


def test_事件格式变了也不能崩(monkeypatch):
    """飞书事件结构变化、或 content 不是合法 JSON 时，只该记一条日志。"""
    bad = SimpleNamespace(event=SimpleNamespace(message=SimpleNamespace(
        chat_id="oc", message_id="om", content="这不是 JSON"
    )))

    lark._on_message(bad)  # 不抛异常就算通过


def test_富文本消息也要能取到文本():
    """只认 `{"text": ...}` 的话，富文本（post）消息会得到空串 → 被当空消息丢掉，
    用户那边就是"发了没反应"。这个坑真踩过（日志里 `text=''`）。"""
    post = json.dumps(
        {
            "title": "",
            "content": [
                [
                    {"tag": "at", "user_id": "ou_x"},
                    {"tag": "text", "text": " 昨天各渠道的投放花费"},
                ]
            ],
        },
        ensure_ascii=False,
    )

    assert lark._extract_text(post, "post") == "昨天各渠道的投放花费"
    assert lark._extract_text(json.dumps({"text": "你好"}), "text") == "你好"
    assert lark._extract_text("不是 JSON", "text") == ""
    assert lark._extract_text("", "text") == ""


def test_富文本消息会被当成正常问题处理(monkeypatch):
    handled: list[str] = []
    monkeypatch.setattr(lark.threading, "Thread", _InlineThread)
    monkeypatch.setattr(lark, "handle_question", lambda q, c: handled.append(q))
    post = json.dumps(
        {"content": [[{"tag": "text", "text": "昨天各渠道的投放花费"}]]},
        ensure_ascii=False,
    )
    event = SimpleNamespace(event=SimpleNamespace(message=SimpleNamespace(
        chat_id="oc_test", message_id="om_9", content=post, msg_type="post"
    )))

    lark._on_message(event)

    assert handled == ["昨天各渠道的投放花费"]


def test_忽略机器人自己发的消息(monkeypatch):
    """不然就是自己回答自己，无限套娃。"""
    handled: list[str] = []
    monkeypatch.setattr(lark.threading, "Thread", _InlineThread)
    monkeypatch.setattr(lark, "handle_question", lambda q, c: handled.append(q))
    event = SimpleNamespace(
        event=SimpleNamespace(
            sender=SimpleNamespace(sender_type="app"),
            message=SimpleNamespace(
                chat_id="oc", message_id="om_10",
                content=json.dumps({"text": "取数中…"}), msg_type="interactive",
            ),
        )
    )

    lark._on_message(event)

    assert handled == []


def test_同时起两个机器人会被挡住():
    """两个长连接都在接消息 → 旧进程用旧代码回一条、新进程用新代码回一条，
    用户看到的是旧格式，结论是"改了没用"。这个坑真踩过。"""
    # 换一个端口来测：本机可能真的跑着一个机器人（它当然占着默认端口），
    # 这条测试要验的是"锁"这个机制，不是"现在有没有人在跑"
    test_port = 18097
    first = lark._acquire_single_instance(port=test_port)
    try:
        assert first is not None, "第一个应该拿到锁"
        assert lark._acquire_single_instance(port=test_port) is None, "第二个必须被挡住"
    finally:
        if first is not None:
            first.close()


def test_没配凭证时单独跑机器人会明确报错(monkeypatch, capsys):
    monkeypatch.setattr(lark, "is_configured", lambda: False)

    code = lark.main()

    captured = capsys.readouterr()
    assert code == 1
    assert "QIULIWA_LARK_APP_ID" in captured.err


def test_单独跑机器人时不被默认开关挡住(monkeypatch, caplog):
    """`python -m src.lark` 是显式启动：开关默认关着也得跑。

    挡下的话，用户敲完命令看到的是"启动中…"然后进程直接退出（退出码还是 0）——
    看起来就是机器人坏了。
    """
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(lark, "bot_enabled", lambda: False)
    monkeypatch.setitem(sys.modules, "lark_oapi", None)  # 没装 SDK，走到 import 就停住
    caplog.set_level(logging.INFO)

    assert lark.main() == 0

    assert "lark_bot_disabled" not in caplog.text, "显式启动不该被默认开关拦下"
    assert "lark-oapi" in caplog.text, "应该一路走到 import SDK 那一步"


# ---------------------------------------------------------------------------
# 卡片内容：分块、标色、数字要干净
#
# 这组 tests 对应一次真实的用户反馈：机器人回了，但那是**一条几百字的纯文本**，
# 数字还带浮点尾巴（`37424.339999999999`），SQL 一长就刷屏。
# ---------------------------------------------------------------------------


class _CardMeta:
    metric = "ug_spend"
    qualified = "sitin.ug_spend"
    aliases: ClassVar[list[str]] = ["投放花费", "广告花费"]
    definition = "当日广告投放花费（账户币种，一律为 USD）"
    tables: ClassVar[list[str]] = ["sitindw.dws_ug_level_stat_di"]
    upstream = "三渠道广告 API 明细按日汇总"
    refresh = "每日产出 T-1"
    owner = "待口径 owner 确认"
    caveats: ClassVar[list[str]] = []


class _CardData:
    columns: ClassVar[list[str]] = ["channel", "ug_spend"]
    # 真实的浮点尾巴：sum() 算出来就是这种数
    rows: ClassVar[list[list]] = [
        ["TikTok", 37424.339999999999],
        ["Facebook", 8549.03],
        ["Google", 1024.533009],
    ]
    row_count = 3
    partition = "pt = '20260925'"


def _ok_result(**kw):
    class Result:
        ok = True
        message = "当日广告投放花费：共 3 行，合计 46,997.90"
        card = _CardMeta()
        result = _CardData()
        sql = "SELECT channel, SUM(spend) AS ug_spend FROM sitindw.dws_ug_level_stat_di ..."
        partition_note = ""
        html_path = None

    for key, value in kw.items():
        setattr(Result, key, value)
    return Result()


def test_卡片里的数字不能带浮点尾巴():
    """`37424.339999999999` 是 sum() 的浮点误差，直接端给用户一眼就显得不专业。
    用和解读那个数字同一个格式化函数修掉。"""
    body = json.dumps(lark.answer_card(_ok_result()), ensure_ascii=False)

    assert "339999999999" not in body
    assert "37,424.34" in body
    assert "1,024.53" in body


def test_卡片要分块且带口径和_sql():
    card = lark.answer_card(_ok_result())
    body = json.dumps(card, ensure_ascii=False)

    assert card["schema"] == "2.0", "表格组件只有卡片 2.0 才有"
    assert card["config"]["update_multi"] is True, "不开启就无法 patch 更新"
    assert card["header"]["template"] == "blue"
    assert "ug_spend" in card["header"]["title"]["content"]
    assert "20260925" in card["header"]["title"]["content"], "分区要写在标题上"
    assert "当日广告投放花费" in body, "口径要带上"
    assert "SUM(spend)" in body, "SQL 要带上"
    kinds = [element["tag"] for element in card["body"]["elements"]]
    assert "hr" in kinds, "要分块"
    assert "table" in kinds, "数据要是真表格，不是等宽代码块"
    assert "column_set" in kinds, "指标/来源/分区/行数要两列排"
    assert "collapsible_panel" in kinds, "SQL 要折起来"


def test_数据表格的结构和格式化():
    table = lark._data_table(_CardData())

    assert table["tag"] == "table"
    assert [c["display_name"] for c in table["columns"]] == ["channel", "ug_spend"]
    assert len(table["rows"]) == 3
    # 数字列右对齐、格式化过（不能带浮点尾巴）
    assert table["columns"][1]["horizontal_align"] == "right"
    assert table["rows"][0]["c1"] == "37,424.34"


def test_图表图片会嵌进卡片():
    """有 img_key 就嵌图——和网页上一样：先看图，再看数。"""
    with_img = json.dumps(lark.answer_card(_ok_result(), img_key="img_v3_test"), ensure_ascii=False)
    without = json.dumps(lark.answer_card(_ok_result()), ensure_ascii=False)

    assert '"tag": "img"' in with_img and "img_v3_test" in with_img
    assert '"tag": "img"' not in without


def test_失败时发红卡片():
    class Bad:
        ok = False
        message = "「付费率」还没有录入知识库"
        card = None
        result = None
        sql = ""
        partition_note = ""
        html_path = None

    card = lark.answer_card(Bad())

    assert card["header"]["template"] == "red"
    assert "还没有录入知识库" in json.dumps(card, ensure_ascii=False)


def test_等宽表按显示宽度对齐():
    """中文按 2 个宽度算，否则表头和数据列会歪。飞书卡片不支持表格，
    所以用对齐的代码块。"""
    table = lark._mono_table(["渠道", "花费"], [["TikTok", 1234.5], ["Google", 6.7]])
    lines = table.splitlines()

    assert len(lines) == 3
    # 第二列的起始位置必须一致——这才是"看起来对齐"的精确条件
    # （行尾空格会被 rstrip 掉，所以不能比整行宽度）
    offsets = [
        lark._display_width(line[: line.rfind(cell)])
        for line, cell in zip(lines, ["花费", "1,234.50", "6.70"])
    ]
    assert len(set(offsets)) == 1, f"第二列没对齐：{offsets}"
    assert "1,234.50" in table, "表格里的数字也要格式化"
