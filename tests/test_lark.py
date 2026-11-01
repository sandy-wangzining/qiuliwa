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

import pytest

from src import lark, web


@pytest.fixture(autouse=True)
def _跨用例的模块级状态清干净():
    """去重表和单实例锁登记表都是**跨用例活着**的模块级状态。

    不清的话：前一条用例处理过的 message_id 会让后一条用例的消息被当成重推丢掉
    （测试之间串味，而且是"少跑一轮"这种不显眼的坏法）；锁登记表里留着别人的锁，
    "异常退出要释放干净"这种断言就会误报。
    """
    lark._RECENT_MESSAGE_IDS.clear()
    yield
    lark._RECENT_MESSAGE_IDS.clear()
    lark._release_single_instance()


def _event(text: str, chat_id: str = "oc_test", message_id: str = "om_test") -> SimpleNamespace:
    """造一个飞书消息事件。text 传什么就是飞书 content 里的 text。"""
    message = SimpleNamespace(
        chat_id=chat_id,
        message_id=message_id,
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


def _fake_lark_sdk(on_start):
    """假 lark_oapi：刚够 `start()` 走完「建 handler → 起长连接」几步。

    venv 里没装真的 lark-oapi（也不该为了跑测试去连飞书），但"长连接抛异常之后
    锁有没有放掉"这件事必须能本地验，所以只实现被用到的那几个入口。
    """

    class _Builder:
        def register_p2_im_message_receive_v1(self, handler):
            return self

        def register_p2_im_message_message_read_v1(self, handler):
            return self

        def build(self):
            return object()

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            on_start()

    return SimpleNamespace(
        LogLevel=SimpleNamespace(INFO=20),
        ws=SimpleNamespace(Client=_Client),
        EventDispatcherHandler=SimpleNamespace(builder=lambda *a, **k: _Builder()),
    )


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


def test_同一条消息重推不会重复取数(monkeypatch, caplog):
    """飞书的**事件投递是 at-least-once**：长连接抖动重连时，同一条消息会被重推。

    放过去不是"多打一行日志"那么便宜——每一条都是一轮**完整取数**（好几次 LLM
    调用 + 至少一次 MaxCompute 扫描，真金白银），同一张卡片还会回两遍。
    """
    handled: list[str] = []
    monkeypatch.setattr(lark.threading, "Thread", _InlineThread)
    monkeypatch.setattr(lark, "handle_question", lambda q, c: handled.append(q))
    caplog.set_level(logging.DEBUG, logger="src.lark")

    event = _event("昨天各渠道的投放花费", message_id="om_replay")
    lark._on_message(event)
    lark._on_message(event)
    lark._on_message(event)

    assert handled == ["昨天各渠道的投放花费"], "同一条消息只该跑一轮取数"
    assert "lark_message_duplicate" in caplog.text, "跳过要留痕，不然查不到'为什么没回'"


def test_去重不会误伤没见过的消息(monkeypatch):
    """去重只认 message_id 相同的那一条。挡住一条**真实提问**的代价是
    "发了没反应"，比多跑一轮取数严重得多。"""
    handled: list[str] = []
    monkeypatch.setattr(lark.threading, "Thread", _InlineThread)
    monkeypatch.setattr(lark, "handle_question", lambda q, c: handled.append(q))

    lark._on_message(_event("第一个问题", message_id="om_1"))
    lark._on_message(_event("第二个问题", message_id="om_2"))
    # 没有 message_id 的事件（结构变了、或老版本事件）也要照常处理
    lark._on_message(_event("第三个问题", message_id=""))

    assert handled == ["第一个问题", "第二个问题", "第三个问题"]


def test_去重表不会无限增长():
    """机器人是常驻进程，几个月不重启很正常——只增不减的 set 就是慢性内存泄漏。

    重推只发生在重连前后那一小段时间，记最近几百条足够，超了淘汰最旧的。
    """
    for index in range(lark._RECENT_MESSAGE_IDS_MAX + 50):
        lark._is_duplicate_message(f"om_{index}")

    assert len(lark._RECENT_MESSAGE_IDS) <= lark._RECENT_MESSAGE_IDS_MAX
    assert lark._is_duplicate_message("om_0") is False, "最旧的该被淘汰，不能'记不下就不干活'"
    newest = f"om_{lark._RECENT_MESSAGE_IDS_MAX + 49}"
    assert lark._is_duplicate_message(newest) is True, "最近的一条仍然算重推"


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


def test_长连接异常退出要放掉单实例锁(monkeypatch, caplog):
    """机器人已经死了，锁不能还占着。

    `client.start()` 抛异常之后线程就结束了，而锁要是一直留着，下次启动会被
    "已经有一个在跑了……要换新版：先停掉那个进程再起这个"挡在门外——那个进程
    **根本不存在**（`_release_single_instance` 此前全仓没有调用方）。
    """
    # 换个端口：本机可能真跑着一个机器人（它当然占着默认端口），
    # 这条测试要验的是"异常退出有没有放锁"，不是"现在有没有人在跑"
    port = 18096
    real_acquire = lark._acquire_single_instance
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(
        lark,
        "get_settings",
        lambda: SimpleNamespace(lark_app_id="cli_x", lark_app_secret="secret", lark_mode="ws"),
    )
    monkeypatch.setattr(lark, "_acquire_single_instance", lambda *a, **k: real_acquire(port=port))

    held: list[bool] = []

    def on_start():
        # 长连接跑着的时候锁**必须**占着——它挡住第二个连接就靠这个
        probe = real_acquire(port=port)
        held.append(probe is None)
        if probe is not None:  # 真抢到了说明锁没占住（断言会红），别把 fd 也漏了
            probe.close()
        raise RuntimeError("长连接断了")

    monkeypatch.setitem(sys.modules, "lark_oapi", _fake_lark_sdk(on_start))
    caplog.set_level(logging.ERROR, logger="src.lark")

    acquired = threading.Event()
    lark.start(force=True, acquired=acquired)

    assert acquired.is_set(), "先确认锁真抢到了——否则这条测试什么都验不到"
    assert held == [True], "长连接跑着的时候锁就该占着"
    assert lark._INSTANCE_GUARD == [], "异常退出后锁要放掉，不能留给下一个进程当路障"
    assert "飞书长连接异常退出" in caplog.text, "异常本身还是要留痕"

    probe = real_acquire(port=port)
    assert probe is not None, "端口还被自己占着：下次启动会被一个不存在的进程挡住"
    probe.close()


def test_没配凭证时单独跑机器人会明确报错(monkeypatch, capsys):
    monkeypatch.setattr(lark, "is_configured", lambda: False)

    code = lark.main()

    captured = capsys.readouterr()
    assert code == 1
    assert "QIULIWA_LARK_APP_ID" in captured.err


def test_单独跑机器人时不被默认开关挡住(monkeypatch, caplog, capsys):
    """`python -m src.lark` 是显式启动：开关默认关着也得跑。

    挡下的话，用户敲完命令看到的是"启动中…"然后进程直接退出（退出码还是 0）——
    看起来就是机器人坏了。
    """
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(lark, "bot_enabled", lambda: False)
    monkeypatch.setitem(sys.modules, "lark_oapi", None)  # 没装 SDK，走到 import 就停住
    caplog.set_level(logging.INFO)

    assert lark.main() == 1, "没装 SDK 就是没起来，退出码不能还是 0"

    assert "lark_bot_disabled" not in caplog.text, "显式启动不该被默认开关拦下"
    assert "lark-oapi" in caplog.text, "应该一路走到 import SDK 那一步"
    assert "没有起来" in capsys.readouterr().err, "退出原因要写在 stderr 上，别让人猜"


def test_锁被占时单独跑机器人要报失败(monkeypatch, caplog, capsys):
    """锁被占（发新版时先起新进程、再停老进程，很常见）时 `start()` 立刻返回、
    进程随即退出。

    以前这里照样打「启动中…」、退出码还是 0——放进 supervisor 就是"反复起来又
    秒退、退出码还是成功"，没有一处说明原因。网页那边已经是这套写法
    （`web.start_lark_bot` 也在等 `acquired`）。
    """
    port = 18095
    real_acquire = lark._acquire_single_instance
    holder = real_acquire(port=port)
    assert holder is not None, f"端口 {port} 该是空的；本机有别的东西占着就没法验这条"

    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(
        lark,
        "get_settings",
        lambda: SimpleNamespace(lark_app_id="cli_x", lark_app_secret="secret", lark_mode="ws"),
    )
    monkeypatch.setattr(lark, "_acquire_single_instance", lambda *a, **k: real_acquire(port=port))
    monkeypatch.setitem(sys.modules, "lark_oapi", _fake_lark_sdk(lambda: None))
    caplog.set_level(logging.ERROR, logger="src.lark")

    try:
        code = lark.main()
    finally:
        holder.close()

    assert code == 1, "没起来必须是非零退出码"
    assert "已经有一个飞书机器人在跑了" in caplog.text, "原地那句 error 要保留（它说了怎么办）"
    assert "没有起来" in capsys.readouterr().err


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
        for line, cell in zip(lines, ["花费", "1,234.50", "6.70"], strict=False)
    ]
    assert len(set(offsets)) == 1, f"第二列没对齐：{offsets}"
    assert "1,234.50" in table, "表格里的数字也要格式化"


def _share_payload(**data) -> dict:
    """一份够 `share_card` 用的网页 payload（`web._result_payload` 的产物形状）。"""
    payload = {
        "ok": True,
        "message": "通话收入：42",
        "metric": {
            "name": "sitin.call_revenue",
            "definition": "通话收入 = 支付 - 退款",
            "table": "",
        },
        "data": {"columns": ["channel", "revenue"], "rows": [["TikTok", 42]], "row_count": 1},
    }
    payload["data"].update(data)
    return payload


def test_多表指标的来源表要出现在分享卡片上():
    """多表指标的 `metric["table"]`（`source_table`）**恒为空串**——表名在
    `components` 里，由 `MetricCard.tables` 汇总。

    只认 `table` 的话，多表指标的分享卡片会整行来源表都不见，而"这个数从哪来"
    正是用户判断能不能用的第一条依据（`answer_card` 那条路一直是对的，这处漏了）。
    """
    payload = _share_payload()
    payload["metric"]["tables"] = [
        "sitindw.dwd_trade_pay_di",
        "sitindw.dwd_trade_refund_di",
    ]

    body = json.dumps(lark.share_card(payload), ensure_ascii=False)

    assert "sitindw.dwd_trade_pay_di" in body
    assert "sitindw.dwd_trade_refund_di" in body, "多表指标两张表都要写出来"


def test_分享卡片的来源表能回落单表字段():
    """没有 `tables` 的 payload（老前端、手工拼的）至少要把单表指标那张表写出来。"""
    payload = _share_payload()
    payload["metric"]["table"] = "sitindw.dws_call_daily_di"
    payload["metric"]["tables"] = []  # 空清单也要回落，不能让来源表整行消失

    body = json.dumps(lark.share_card(payload), ensure_ascii=False)

    assert "sitindw.dws_call_daily_di" in body


def test_分享卡片的总行数要用真实行数():
    """网页 payload 里的 rows 被截断到 500 条（`web.py::_result_payload`），
    而同一张卡片上还写着真实的 `row_count`——拿 `len(rows)` 当总数，两处对不上，
    用户会以为数少了。

    飞书那条路还有第二重截断：`_mono_table` 自己只展示前 20 行，
    所以"展示前几行"也得按实际给出来的算。
    """
    payload = _share_payload(rows=[["TikTok", 42], ["Facebook", 7]], row_count=800)

    body = json.dumps(lark.share_card(payload), ensure_ascii=False)

    assert "**结果行数**：800" in body
    assert "共 800 行" in body, "同屏的两处行数必须一致"
    assert "共 2 行" not in body
    assert "展示前 2 行" in body, "实际只给了 2 行，别写'展示前 20 行'"


def test_等宽表不传总数时就按给出的行算():
    """默认行为（total=None）：rows 就是全量，沿用 `len(rows)`。"""
    rows = [[index] for index in range(30)]

    table = lark._mono_table(["n"], rows)

    assert "共 30 行" in table
    assert "展示前 20 行" in table, "只展示 max_rows 行"


def test_多表指标的表名一路传到分享卡片():
    """把两处接起来验：`web._result_payload` 送出的 payload 里得带着 `tables`，
    `share_card` 才能把多表指标的来源表写全。

    这条链以前两头都堵着：`_result_payload` 只给 `table`（多表指标恒为空串），
    `share_card` 也只认 `table`——于是多表指标的分享卡片干脆没有来源表。
    """
    from src.harness.loop import AgentResult
    from src.models import ComputeSpec, JoinSpec, MetricCard, MetricComponent, QueryResult
    from src.tools.query_metric import PipelineResult

    card = MetricCard(
        metric="call_revenue",
        domain="sitin",
        definition="通话收入 = 支付 - 退款",
        components=[
            MetricComponent(key="pay", table="sitindw.dwd_trade_pay_di", value="sum(amount)"),
            MetricComponent(
                key="refund", table="sitindw.dwd_trade_refund_di", value="sum(amount)"
            ),
        ],
        join=JoinSpec(keys=["pt"]),
        layer="DWS",
        compute=ComputeSpec(expression="pay - refund"),
    )
    result = PipelineResult(
        ok=True,
        question="昨天的通话收入",
        message="通话收入：42",
        sql="SELECT 42",
        card=card,
        result=QueryResult(
            sql="SELECT 42",
            table="sitindw.dwd_trade_pay_di",
            partition="pt = '20260925'",
            columns=["revenue"],
            rows=[[42]],
            row_count=1,
        ),
    )

    payload = web._result_payload(AgentResult(ok=True, message=result.message, raw=result))

    assert payload["metric"]["table"] == "", "多表指标的 source_table 就是空串"
    assert payload["metric"]["tables"] == [
        "sitindw.dwd_trade_pay_di",
        "sitindw.dwd_trade_refund_di",
    ], "只加字段，但必须真的带上（`MetricCard.tables` 去重保序）"

    body = json.dumps(lark.share_card(payload), ensure_ascii=False)
    assert "sitindw.dwd_trade_pay_di" in body and "sitindw.dwd_trade_refund_di" in body


def test_投递失败不能说成取数失败(monkeypatch):
    """飞书那条通道是**公网往返**，投递随时可能超时或连接重置。

    投递抛异常落到最外层兜底的话，卡片会被换成红色「取数出错」——而数其实**已经
    查到、扫描量已经计过费了**。用户看到"查询失败"会重问一次，再花一次扫描量；
    排障方向也被带偏（去看取数为什么失败，而它没失败）。
    """
    texts: list[str] = []
    monkeypatch.setattr(lark, "_resources", lambda: ("kb", "ds"))
    monkeypatch.setattr(lark, "send_card", lambda chat_id, card: "om_1")
    monkeypatch.setattr(lark, "reply_text", lambda chat_id, text: texts.append(text))
    monkeypatch.setattr(lark.notify, "flush", lambda: None)

    def _boom(mid, card):
        raise RuntimeError("HTTPSConnectionPool(host='open.feishu.cn', port=443): Read timed out")

    monkeypatch.setattr(lark, "update_card", _boom)  # 投递那一刻炸

    class FakeResult:
        ok = True
        message = "通话收入：42"
        card = None
        result = None
        sql = "SELECT 1"
        html_path = None

    monkeypatch.setattr(lark.pipeline, "run", lambda *a, **k: FakeResult())

    lark.handle_question("昨天通话收入", "chat-9")

    joined = " ".join(texts)
    assert "通话收入：42" in joined, "数已经查到了，必须发出去（退成纯文本也行）"
    assert "取数出错" not in joined, "把投递失败说成了取数失败"


def test_取数出错时不能把原始异常发进群(monkeypatch):
    """飞书那条路本身就是**群**，而 provider / 驱动的异常常带内网 endpoint、key 片段。

    `src/web.py` 里同样的兜底路径已经过 `public_error_text`，这里是漏掉的一处。
    """
    texts: list[str] = []
    monkeypatch.setattr(lark, "_resources", lambda: ("kb", "ds"))
    monkeypatch.setattr(lark, "send_card", lambda chat_id, card: None)
    monkeypatch.setattr(lark, "update_card", lambda mid, card: False)
    monkeypatch.setattr(lark, "reply_card", lambda chat_id, card: False)
    monkeypatch.setattr(lark, "reply_text", lambda chat_id, text: texts.append(text))
    monkeypatch.setattr(lark.notify, "flush", lambda: None)

    def _boom(*a, **k):
        raise RuntimeError(
            "连接失败 https://internal.gateway.corp/v1 key=sk-abcdef1234567890"
        )

    monkeypatch.setattr(lark.pipeline, "run", _boom)

    lark.handle_question("昨天通话收入", "chat-10")

    joined = " ".join(texts)
    assert "取数过程中出错" in joined, "出错了要如实回一条"
    # `public_error_text` 的职责是**抹密钥形态的片段**，错误原因本身是有意保留的
    # （用户要能判断"是网络问题还是我写错了"），所以这里只断言密钥那一条
    assert "sk-abcdef1234567890" not in joined, "密钥形态的片段漏进群了"


def test_http_模式不算启动成功_而且要把锁还回去(monkeypatch, caplog):
    """`lark_mode=http` 分支什么都没起（只有一行"未实现"的告警）。

    两件事都要对：① 不报"已启动"（`acquired` 不 set，否则网页服务会打一行假的
    「飞书双向机器人已启动」）；② 锁要还回去——不还的话这一进程此后任何一次
    `start()` 都会被「已经有一个在跑了」挡住，而那个"它"就是它自己。
    """
    import threading
    from types import SimpleNamespace

    port = 18095  # 本机可能真跑着机器人（它占默认端口），换一个只给测试用
    real_acquire = lark._acquire_single_instance
    monkeypatch.setattr(lark, "is_configured", lambda: True)
    monkeypatch.setattr(
        lark,
        "get_settings",
        lambda: SimpleNamespace(lark_app_id="cli_x", lark_app_secret="secret", lark_mode="http"),
    )
    monkeypatch.setattr(lark, "_acquire_single_instance", lambda *a, **k: real_acquire(port=port))
    monkeypatch.setitem(sys.modules, "lark_oapi", _fake_lark_sdk(on_start=None))
    caplog.set_level(logging.WARNING, logger="src.lark")

    acquired = threading.Event()
    lark.start(force=True, acquired=acquired)

    assert not acquired.is_set(), "http 模式什么都没起，不能报成启动成功"
    assert "未实现" in caplog.text
    assert lark._INSTANCE_GUARD == [], "这条路径没起任何连接，锁要还回去"

    probe = real_acquire(port=port)
    assert probe is not None, "锁没还：同进程里再也起不了机器人"
    probe.close()


def test_飞书也要带会话上下文(monkeypatch):
    """飞书里接着问「近7天呢」必须能接上上一轮。

    以前这条通道调 `pipeline.run` **没传 conversation**，于是追问必然得到
    「没听出你要查哪个指标」——而网页和命令行两条路都带上下文，模块开头还写着
    "和网页调同一个 pipeline，差别只在呈现"。这条测试钉住"真的传了"。
    """
    seen: list[object] = []
    monkeypatch.setattr(lark, "_resources", lambda: ("kb", "ds"))
    monkeypatch.setattr(lark, "send_card", lambda chat_id, card: "om_card")
    monkeypatch.setattr(lark, "update_card", lambda mid, card: True)
    monkeypatch.setattr(lark.notify, "flush", lambda: None)

    class FakeResult:
        ok = True
        message = "通话收入：42"
        card = None
        result = None
        sql = "SELECT 1"
        html_path = None

    def fake_run(question, **kw):
        seen.append(kw.get("conversation"))
        return FakeResult()

    monkeypatch.setattr(lark.pipeline, "run", fake_run)

    lark.handle_question("昨天通话收入", "chat-ctx")

    assert seen and seen[0] is not None, "飞书通道没传会话上下文，追问接不上"
    # 落库也走同一个 store：重开（新进程）时这条会话要能读回来
    store = lark._history_store()
    conversation_id = lark._chat_conversation_id("chat-ctx")
    assert store.load(conversation_id, owner_id=conversation_id) is not None, "飞书会话没落库"
