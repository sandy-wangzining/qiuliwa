"""未知指标要推飞书给维护者，并且**记下被问了几次**。

知识库里该有哪些指标，**是用户问出来的**——不推的话只能坐在那儿猜。
但没有台账时每次"未录入"都是孤立的：同一个指标被问 5 次和被问 1 次看起来一样，
"先补哪个"只能拍脑袋。所以这条链路有两件事要钉住：
推送（别刷屏）和计数（决定优先级）。

用本地 HTTP 服务当接收端，不依赖真实飞书。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from src import gaps, notify
from src.config import get_settings


class _Receiver:
    """收 webhook 的小服务。"""

    def __init__(self, reply: bytes = b'{"code":0}') -> None:
        self.received: list[dict] = []
        # 飞书即使业务失败也回 200，所以"成没成"要看 body 里的 code——
        # 这一项可配置，是为了能造出"HTTP 200 + code=19001"这种最常见的失败形态
        self.reply = reply
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                receiver.received.append(json.loads(self.rfile.read(length).decode("utf-8")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(receiver.reply)

            def log_message(self, *args):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/hook"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        # 只 shutdown 不 close：监听 socket 还开着，内核会把新连接收进 backlog
        # 而没人 accept，于是一条没发完的 POST 会**卡满 notify 的 8 秒超时**。
        # 这段时间里该指标一直挂在 `_in_flight` 上，同一个指标的下一个用例
        # 就被静默跳过了——偶发的一条红，原因却在八秒之前。
        self._server.server_close()

    # `count` 是**等几条**消息，不是秒数（`wait(1)` = 等 1 条，超时仍是默认值）。
    # 超时给 5 秒：本机往返正常是毫秒级，但全量测试/CI 跑在忙的机器上时，
    # 3 秒偶发不够——而偶发变红的用例等于没有用例。
    def wait(self, count: int, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        while len(self.received) < count and time.time() < deadline:
            time.sleep(0.05)

    def text(self, index: int = 0) -> str:
        card = self.received[index]["card"]
        return " ".join(
            element["text"]["content"] for element in card["elements"] if element.get("tag") == "div"
        )


@pytest.fixture(autouse=True)
def _reset_in_flight():
    """`notify._in_flight` 是**进程级**集合，不按用例隔离。

    它记的是"这个指标的推送还在路上"。上一个用例的发送线程如果还没收尾
    （接收端已关、POST 在超时里挂着），同一个指标名在下一个用例里就会被
    当成"还在推"直接 return —— 断言收到 0 条，看起来像推送坏了，实际是
    上一条没发完。生产环境不需要清（进程里只有一份真实状态），测试需要。
    """
    from src import notify

    with notify._in_flight_lock:
        notify._in_flight.clear()
    yield
    with notify._in_flight_lock:
        notify._in_flight.clear()


@pytest.fixture
def ledger(_isolate_gap_ledger):
    """别名：用 conftest 里那个全局隔离的临时台账。"""
    return _isolate_gap_ledger


_LARK_KEYS = (
    "QIULIWA_LARK_APP_ID",
    "QIULIWA_LARK_APP_SECRET",
    "QIULIWA_LARK_WEBHOOK",
    "QIULIWA_LARK_NOTIFY_TO",
    "QIULIWA_LARK_NOTIFY_ID_TYPE",
)


@pytest.fixture
def lark(monkeypatch, ledger):
    """配置飞书通道，并**把开发机 .env 里的值全部清掉**。

    踩过的坑：本地 .env 配好 NOTIFY_TO 之后，几个"没配通道"的用例全挂了——
    它们测的是"我这台机器现在什么配置"，不是"代码在这个配置下怎么表现"。

    环境变量优先级高于 dotenv 文件，所以置空就能盖掉。
    （`Settings(_env_file=None)` 这条路走不通——实测这个版本仍会读文件。）
    """
    def configure(**overrides) -> None:
        for key in _LARK_KEYS:
            monkeypatch.setenv(key, "")
        for key, value in overrides.items():
            monkeypatch.setenv(f"QIULIWA_{key.upper()}", value)
        get_settings.cache_clear()

    configure()
    yield configure
    get_settings.cache_clear()


@pytest.fixture
def receiver(lark):
    r = _Receiver()
    lark(lark_webhook=r.url)
    yield r
    r.stop()


def _wait(predicate, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while not predicate() and time.time() < deadline:
        time.sleep(0.05)


# ---------------------------------------------------------------------------
# webhook 通道
# ---------------------------------------------------------------------------


def test_missing_metric_pushes_a_feishu_card(receiver):
    notify.notify_missing_metric("付费率", "昨天的付费率")
    receiver.wait(1)

    assert len(receiver.received) == 1
    card = receiver.received[0]["card"]
    assert receiver.received[0]["msg_type"] == "interactive"
    assert "没录入" in card["header"]["title"]["content"]

    text = receiver.text()
    assert "付费率" in text, "要让维护者知道是哪个指标"
    assert "昨天的付费率" in text, "原始问题要带上——语境比指标名有用"
    assert "knowledge/metrics/" in text, "要告诉他去哪儿补"


def test_same_metric_is_throttled(receiver):
    """一个人反复问同一个不存在的指标，不该刷屏。"""
    for _ in range(5):
        notify.notify_missing_metric("付费率", "昨天的付费率")
    receiver.wait(1)
    assert len(receiver.received) == 1


def test_different_metrics_each_push(receiver):
    notify.notify_missing_metric("付费率", "昨天的付费率")
    notify.notify_missing_metric("留存率", "昨天的留存率")
    receiver.wait(2)
    assert len(receiver.received) == 2


def test_no_webhook_configured_is_silent(lark, ledger):
    """没配通道时只记账，不能报错——通知是辅助手段。"""
    lark()  # 全部为空
    assert not notify.enabled()
    notify.notify_missing_metric("付费率", "昨天的付费率")  # 不该抛
    assert ledger.entry("付费率").hits == 1, "没配通道也要记账"


# ---------------------------------------------------------------------------
# 计数与排行
# ---------------------------------------------------------------------------


def test_刷屏被挡但计数照记(receiver, ledger):
    """节流管的是别刷屏，计数管的是优先级——两件事不能混。"""
    for _ in range(5):
        notify.notify_missing_metric("付费率", "昨天的付费率")
    receiver.wait(1)

    assert len(receiver.received) == 1, "只推一条"
    assert ledger.entry("付费率").hits == 5, "但五次都要记账"


def test_重复问的指标在卡片上标出次数(receiver, ledger):
    """「第 2 次被问」和「第一次被问」是两种优先级，卡片上要看得出来。

    卡片是推送那一刻的快照，所以要点在**隔了一段又问**的那次能看出来——
    这正是节流的那个窗口过去之后会发生的事。
    """
    notify.notify_missing_metric("付费率", "昨天的付费率")
    receiver.wait(1)
    assert "第一次被问到" in receiver.text(0)

    # 把推送时间拨回两小时前，模拟隔了一阵子又被问到
    ledger.mark_notified("付费率", at=time.time() - 7200)
    notify.notify_missing_metric("付费率", "各渠道付费率")
    receiver.wait(2)

    assert len(receiver.received) == 2, "过了节流窗口就要再推一次"
    assert "第 2 次被问到" in receiver.text(1)


def test_补完卡片就从排行里消失(receiver, ledger):
    """补上之后旧记录不能永远挂着，否则台账越积越多，该补的反而看不见。"""
    notify.notify_missing_metric("付费率", "昨天的付费率")
    notify.notify_missing_metric("留存率", "昨天的留存率")
    receiver.wait(2)

    assert {e.metric for e in ledger.backlog()} == {"付费率", "留存率"}
    assert [e.metric for e in ledger.backlog(resolved={"付费率"})] == ["留存率"]


def test_排行按被问次数排序(receiver, ledger):
    for _ in range(3):
        notify.notify_missing_metric("留存率", "留存")
    notify.notify_missing_metric("付费率", "付费率")
    receiver.wait(2)

    assert [e.metric for e in ledger.backlog()] == ["留存率", "付费率"]


def test_台账重启不丢(tmp_path):
    """「被问过几次」是跨天累积的判断，进程重启就归零的话这个数字没有意义。"""
    path = tmp_path / "gaps.db"
    first = gaps.GapLedger(path)
    first.record("付费率", "q1")
    first.record("付费率", "q2")
    first.close()

    second = gaps.GapLedger(path)
    assert second.entry("付费率").hits == 2
    second.close()


def test_指标名的空白和大小写算同一个(receiver, ledger):
    """用户多打个空格不该变成两个缺口。"""
    notify.notify_missing_metric("付费率", "q")
    notify.notify_missing_metric(" 付费率 ", "q")
    notify.notify_missing_metric("付费率", "q")
    assert len(ledger.backlog()) == 1
    assert ledger.backlog()[0].hits == 3


# ---------------------------------------------------------------------------
# 机器人应用主动推送（区别于 webhook）
# ---------------------------------------------------------------------------


def test_只配应用凭证也算通道可用(lark):
    """webhook 和应用是两种方式，配了任一种就能推。"""
    lark(lark_app_id="cli_test", lark_app_secret="secret")
    assert not notify.enabled(), "只有凭证、没给收件人，还是推不出去"

    lark(lark_app_id="cli_test", lark_app_secret="secret", lark_notify_to="ou_test")
    assert notify.enabled(), "有凭证 + 有收件人就能推"


def test_配了_webhook_就走_webhook(receiver, lark):
    """两个都配时优先 webhook——少一次换 token 的往返。"""
    lark(
        lark_webhook=receiver.url,
        lark_app_id="cli_test",
        lark_app_secret="secret",
        lark_notify_to="ou_test",
    )
    notify.notify_missing_metric("付费率", "昨天的付费率")
    receiver.wait(1)
    assert len(receiver.received) == 1


def test_应用推送的报文格式(lark, monkeypatch):
    """应用接口和 webhook 的报文不一样，搞混了两边都发不出去。

    应用：POST /im/v1/messages?receive_id_type=X，带 Authorization，
          卡片 JSON **序列化成字符串**放进 content（不是套 {"card": ...} 信封）。
    """
    lark(
        lark_app_id="cli_test",
        lark_app_secret="secret",
        lark_notify_to="ou_recipient",
        lark_notify_id_type="open_id",
    )

    sent: list[tuple] = []
    monkeypatch.setattr(notify, "_tenant_token", lambda: "t-test-token")
    monkeypatch.setattr(
        notify,
        "_post_json",
        lambda url, payload, headers=None: sent.append((url, payload, headers)) or {"code": 0},
    )

    notify.notify_missing_metric("付费率", "昨天的付费率")
    _wait(lambda: len(sent) == 1)

    url, payload, headers = sent[0]
    assert url.endswith("/im/v1/messages?receive_id_type=open_id")
    assert headers["Authorization"] == "Bearer t-test-token"
    assert payload["receive_id"] == "ou_recipient"
    assert payload["msg_type"] == "interactive"
    card = json.loads(payload["content"])
    assert "header" in card and "elements" in card, "content 里是卡片本身，没有信封"
    assert "付费率" in json.dumps(card, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 端到端
# ---------------------------------------------------------------------------


def test_pipeline_pushes_when_metric_unknown(receiver, tmp_path):
    """端到端：走一遍取数链路，问到没录入的指标要真的推出去。"""
    from src import pipeline
    from src.datasource import FixtureDataSource
    from src.kb import KnowledgeBase
    from tests.test_pipeline import StubLLM

    llm = StubLLM(
        intent={"metric": "付费率", "entity": None, "time": {"expr": "昨天"},
                "dimensions": []}
    )
    result = pipeline.run(
        "昨天的付费率",
        llm=llm,
        kb=KnowledgeBase(),
        datasource=FixtureDataSource(),
        output_dir=tmp_path,
    )

    assert not result.ok
    assert "还没有录入知识库" in result.message
    receiver.wait(1)
    assert len(receiver.received) == 1, "没录入的指标要推给维护者"
    assert "付费率" in receiver.text()


def test_清空台账(tmp_path):
    led = gaps.GapLedger(tmp_path / "gaps.db")
    led.record("付费率", "q1")
    led.record("留存率", "q2")
    assert led.reset() == 2
    assert led.backlog() == []
    assert led.entry("付费率") is None
    led.close()


# ---------------------------------------------------------------------------
# 退出前把通知发完
# ---------------------------------------------------------------------------


def test_退出前会把没发完的通知等完(lark, monkeypatch):
    """进程一退，守护线程就被杀——不等的话通知静默丢失。

    网页和服务端是长驻进程，无所谓；命令行跑完一条就退出，
    不显式等一等就会出现"怎么没收到通知"，而且不报错。
    """
    lark(lark_webhook="http://127.0.0.1:1/hook")  # 地址无所谓，POST 已经被替换掉
    sent: list[dict] = []

    def slow_post(url, payload, headers=None):
        time.sleep(0.3)  # 假装网络很慢，慢到进程如果立刻退出就发不完
        sent.append(payload)
        return {"code": 0}

    monkeypatch.setattr(notify, "_post_json", slow_post)
    notify.notify_missing_metric("付费率", "昨天的付费率")

    notify.flush(timeout=5)
    assert len(sent) == 1, "flush 要把还在线程里的那条等完"


def test_没有待发通知时_flush_立刻返回():
    """没东西可等时不能卡住——每条命令都白等 15 秒就没人用了。"""
    start = time.time()
    notify.flush()
    assert time.time() - start < 0.5


def test_发送失败不消耗节流窗口(lark, ledger, monkeypatch):
    """发失败还标记"已推"，一次网络抖动就白吃掉整整一小时的通知。

    维护者收不到"该补这张卡片"，而这恰恰是这个模块存在的理由。
    失败时不该标记，下次有人再问还得能推出去。
    """
    lark(lark_webhook="http://127.0.0.1:1/hook")  # 打不通的地址，必然失败

    def boom(*args, **kwargs):
        raise TimeoutError("连接超时")

    monkeypatch.setattr(notify, "_post_json", boom)
    notify.notify_missing_metric("付费率", "昨天的付费率")
    notify.flush(timeout=3)

    assert ledger.should_notify("付费率"), "没发出去就不该标记成已推"

    # 下一次问它还得能推——把发送换成真的接收端
    received: list[dict] = []
    monkeypatch.setattr(
        notify, "_post_json", lambda url, payload, headers=None: received.append(payload) or {"code": 0}
    )
    notify.notify_missing_metric("付费率", "昨天的付费率")
    notify.flush(timeout=3)

    assert received, "上次失败过，这次必须重新尝试推送"
    assert not ledger.should_notify("付费率"), "真发出去了才标记已推"


def test_推送还在路上时不重复推(lark, ledger, monkeypatch):
    """节流判断是同步的、标记已推是异步的——中间那段空档不能让它重复推。

    不挡住的话，一个人连问 5 次就收到 5 条（正好是节流要防的刷屏）。
    """
    received: list[dict] = []

    def slow_send(url, payload, headers=None):
        time.sleep(0.3)  # 模拟慢网络：让"在路上"这个状态真实存在
        received.append(payload)
        return {"code": 0}

    lark(lark_webhook="http://127.0.0.1:1/hook")
    monkeypatch.setattr(notify, "_post_json", slow_send)

    for _ in range(5):
        notify.notify_missing_metric("付费率", "昨天的付费率")
    notify.flush(timeout=5)

    assert len(received) == 1, "同一指标在路上时不该重复推"


def test_飞书回_200_但业务失败也算失败(lark):
    """**这是飞书最常见的失败形态**：HTTP 200 + body 里 `code != 0`。

    不看 code 的话会把它当成功——于是"标记这一小时推过了"，而维护者什么也没收到；
    下次再有人问同一个指标时被节流跳过，那个缺口就从台账上消失了。
    """
    bad = _Receiver(reply=b'{"code":19001,"msg":"param invalid"}')
    lark(lark_webhook=bad.url)
    try:
        notify.notify_missing_metric("付费率", "昨天的付费率")
        bad.wait(1)
        assert bad.received, "请求应该发出去了"

        # 发送失败**不该**消耗节流窗口：再问一次要还能推
        assert notify.gaps.get_ledger().should_notify("付费率"), (
            "业务失败被当成成功了——这一小时的节流窗口白吃掉，维护者收不到通知"
        )
    finally:
        bad.stop()


@pytest.mark.parametrize(
    "reply,形态",
    [
        (b"<html>502 Bad Gateway</html>", "不是 JSON（网关 / 反代回的 HTML）"),
        (b'{"data":{}}', "是 JSON 但没有 code"),
    ],
)
def test_飞书回的报文体认不出来也算失败(lark, reply, 形态):
    """两种"HTTP 200 但看不出成功"的形态都必须算失败：

    - **非 JSON**：网关 / 反代回 HTML，body 里连 code 都没有；
    - **是 JSON 但没有 code**：返回体不是飞书的格式（版本差异 / 中间层改过）。

    把它们当成功的话：节流窗口记上"这一小时推过了"，而维护者一条都没收到。
    实测过的写法是 `result.get("code") not in (0, None)`——缺 code 即判成功。
    """
    bad = _Receiver(reply=reply)
    lark(lark_webhook=bad.url)
    try:
        notify.notify_missing_metric("付费率", "昨天的付费率")
        bad.wait(1)
        assert bad.received, "请求应该发出去了"
        assert notify.gaps.get_ledger().should_notify("付费率"), (
            f"{形态}被当成成功了——这一小时的节流窗口白吃掉"
        )
    finally:
        bad.stop()


def test_app_通道的令牌失败不阻塞主流程(lark, monkeypatch):
    """换 tenant_access_token 失败时，通知发不出去，但**绝不能让取数跟着挂**。

    **不发真实网络请求**：网络通不通是环境的事，真连的话这条测试要等超时
    （8 秒 ×每次），网络通的环境里还会真的发出去一条。把 `_post_json` 换成抛错，
    测的是同一件事：发送失败只进日志。
    """
    lark(lark_app_id="cli_x", lark_app_secret="secret", lark_notify_to="ou_x", lark_webhook="")

    def boom(*args, **kwargs):
        raise OSError("网络不通")

    monkeypatch.setattr(notify, "_post_json", boom)
    notify.notify_missing_metric("付费率", "昨天的付费率")  # 不抛就是通过
    notify.flush(timeout=5)  # 等守护线程跑完：别让异常在断言之后才打出来
