"""飞书通知：把"没录入的指标"推给维护者。

知识库里该有哪些指标，**是用户问出来的**——不推的话你只能坐在那儿猜。
所以每次命中"未录入"就推一条，谁问的、问的什么、现在有哪些，一目了然，
按需求频次补卡片比拍脑袋写一版强得多。

实现上的三个取舍：
  **走自定义机器人 webhook**，不依赖 lark-oapi——一个 JSON POST 的事，不值得引 SDK
  **不阻塞、不抛错**：通知失败绝不能影响用户拿到回答
  **同一指标一小时内只推一次**，但**每一次都会记账**（见 src/gaps.py）——
    节流管的是别刷屏，计数管的是优先级，两件事
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from src import gaps
from src.config import get_settings

logger = logging.getLogger(__name__)


_FEISHU = "https://open.feishu.cn/open-apis"
# tenant_access_token 有效期两小时，进程内缓存一下——每次通知都去换一遍没必要
_TOKEN: dict[str, Any] = {"value": "", "expires_at": 0.0}
_TOKEN_LOCK = threading.Lock()


def _app_target() -> tuple[str, str] | None:
    """走机器人应用主动发时的（收件人, ID 类型）。没配全就返回 None。"""
    settings = get_settings()
    if settings.lark_app_id and settings.lark_app_secret and settings.lark_notify_to.strip():
        return (
            settings.lark_notify_to.strip(),
            settings.lark_notify_id_type.strip() or "open_id",
        )
    return None


def enabled() -> bool:
    """两种推送方式配了任一种就能用。

    **它们是两回事**：自定义机器人 webhook 只出不进、一个 URL 搞定；
    机器人应用要 App ID/Secret、能双向，但主动发消息得知道收件人是谁。
    配了哪个走哪个，都配了优先 webhook（少一次换 token 的往返）。
    """
    return bool(get_settings().lark_webhook.strip()) or _app_target() is not None


def _day(stamp: float) -> str:
    return time.strftime("%m-%d", time.localtime(stamp))


def _backlog_lines(entries: list[gaps.GapEntry], current: str) -> str:
    """未补缺口按被问次数排行。

    这一块是这张卡片真正的价值：单看一条通知只知道"有人问了付费率"，
    看到排行才知道**先补哪个**。当前这条用 ▸ 标出来，方便对上号。
    """
    if not entries:
        return ""
    lines = []
    for index, entry in enumerate(entries, start=1):
        mark = "▸ " if entry.metric == current else "  "
        repeat = f"，首次 {_day(entry.first_seen)}" if entry.is_repeat else ""
        lines.append(f"{mark}{index}. {entry.metric} — 被问 {entry.hits} 次{repeat}")
    return "**未录入指标排行**（按被问次数）：\n" + "\n".join(lines)


def _card(
    metric: str,
    question: str,
    hits: int,
    entry: gaps.GapEntry | None,
    backlog: list[gaps.GapEntry],
) -> dict:
    """用卡片而不是纯文本——飞书里卡片能分块、能标色，一眼看出是要补的活。"""
    times = f"**第 {hits} 次被问到**" if hits > 1 else "**第一次被问到**"
    if entry and entry.is_repeat:
        times += f"（首次 {_day(entry.first_seen)}，最近 {_day(entry.last_seen)}）"
    # 问题原文要截断：卡片 JSON 有长度上限，而问题本身没有（界面上的上限是后加的）。
    # 超限被飞书拒掉的话，这条"该补哪张卡片"的通知就整条丢了。
    shown = " ".join((question or "").split())
    if len(shown) > 200:
        shown = shown[:200] + "…"

    elements: list[dict] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"**用户问的指标**：{metric}\n"
                    f"**原始问题**：{shown}\n"
                    f"**时间**：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"{times}"
                ),
            },
        },
        {"tag": "hr"},
    ]

    ranking = _backlog_lines(backlog, metric)
    if ranking:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": ranking}})
        elements.append({"tag": "hr"})

    # 不再罗列"已录入的指标有哪些"：这张卡片要回答的是**缺什么**，不是**有什么**。
    # 排行已经把待办说清楚了，再糊一屏已知指标只是噪音；
    # 而且提问的人当场收到的报错里已经列过一遍，维护者不需要再看一次。
    elements.append(
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    "要支持这个指标，在 `knowledge/metrics/sitin.md` 里追加一节——"
                    "先写「口径」和「参考 SQL」，再跑 "
                    "`python -m src.card_draft knowledge/metrics/sitin.md --write` "
                    "把字段块起草出来。**加完不用重启**"
                ),
            },
        }
    )
    # 只返回卡片本身，不套发送信封——webhook 和应用两条路的信封格式不一样，
    # 由各自的发送函数负责包（见 _send_via_webhook / _send_via_app）
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "orange",
            "title": {"tag": "plain_text", "content": "取数：有指标没录入知识库"},
        },
        "elements": elements,
    }


def _post_json(url: str, payload: dict, headers: dict[str, str] | None = None) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8", **(headers or {})},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        text = response.read().decode("utf-8", "replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # **不能静默返回空 dict**：`_check` 拿不到 `code` 就没法判成没成功，
        # 而"判成成功"的后果是——节流窗口记上"这一小时推过了"，
        # 维护者一条都没收到。网关 / 反代回 HTML 就是这个形态（HTTP 200 + 非 JSON）。
        raise RuntimeError(f"飞书接口返回的不是 JSON：{text[:200]!r}") from None


def _check(result: dict, what: str) -> None:
    """飞书即使业务失败也返回 200，所以要看 body 里的 code。

    **必须显式 `code == 0` 才算成功**：缺 code（返回体不是飞书的格式）按失败处理。
    反过来写（`code not in (0, None)` 把缺失当成功）的话，网关一变脸就静默丢通知。
    """
    if result.get("code") != 0:
        raise RuntimeError(f"{what}失败 code={result.get('code')} msg={result.get('msg')}")


def _tenant_token() -> str:
    """用应用凭证换 tenant_access_token。"""
    with _TOKEN_LOCK:
        if _TOKEN["value"] and time.time() < _TOKEN["expires_at"]:
            return _TOKEN["value"]
        settings = get_settings()
        result = _post_json(
            f"{_FEISHU}/auth/v3/tenant_access_token/internal",
            {"app_id": settings.lark_app_id, "app_secret": settings.lark_app_secret},
        )
        _check(result, "换取 tenant_access_token")
        _TOKEN["value"] = result["tenant_access_token"]
        # 提前 5 分钟过期，免得边界上正好用到一个刚失效的 token
        _TOKEN["expires_at"] = time.time() + int(result.get("expire", 7200)) - 300
        return _TOKEN["value"]


def _send_via_webhook(card: dict) -> None:
    """自定义机器人：卡片套一层 {"msg_type", "card"} 的信封。"""
    _check(
        _post_json(
            get_settings().lark_webhook.strip(),
            {"msg_type": "interactive", "card": card},
        ),
        "webhook 推送",
    )


def _send_via_app(card: dict, to: str, id_type: str) -> None:
    """机器人应用主动发。

    注意两处和 webhook 不一样：要带 Authorization，且卡片 JSON 是**序列化成
    字符串**放进 content 的（不是套信封）——这是飞书消息接口的格式。
    """
    _check(
        _post_json(
            f"{_FEISHU}/im/v1/messages?receive_id_type={id_type}",
            {
                "receive_id": to,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
            headers={"Authorization": f"Bearer {_tenant_token()}"},
        ),
        "应用推送",
    )


_pending: list[threading.Thread] = []
_pending_lock = threading.Lock()

# 正在推送中的指标（小写）。节流窗口靠它兜住"判断已推"和"标记已推"之间的空档
_in_flight: set[str] = set()
_in_flight_lock = threading.Lock()


def flush(timeout: float = 15.0) -> None:
    """等还没发完的通知发完。**进程要退出时调一次。**

    为什么要它：通知在守护线程里发，而**进程一退守护线程就被杀**。
    网页和服务端是长驻进程，无所谓；但命令行跑完一条就退出，
    这时候 POST 可能还没发出去——失败得悄无声息，你只会觉得"怎么没收到"。

    超时是兜底：发不出去也不能卡住退出。
    """
    deadline = time.time() + timeout
    with _pending_lock:
        threads = list(_pending)
    for thread in threads:
        remaining = deadline - time.time()
        if remaining <= 0:
            logger.warning("还有 %d 条通知没发完就先退出了", sum(t.is_alive() for t in threads))
            return
        try:
            thread.join(remaining)
        except RuntimeError:
            # 线程还没 start（快照与启动的竞态）。这是收尾路径，不值得把
            # 调用方的退出码和输出盖掉，记一笔就算了
            logger.debug("有个通知线程还没启动，跳过等待")


def _send_async(
    card: dict,
    *,
    keyword: str = "notify_missing_metric",
    on_done: Callable[[bool], None] | None = None,
) -> None:
    """把卡片丢给后台线程发。

    `keyword` 只进日志——以前这里写死了"未录入指标通知"，复用这个函数发别的
    卡片（比如通道自检）时，日志会撒谎。

    `on_done(sent)` 在**发完之后**调，带上"到底发出去没有"：调用方（未录入指标）
    要靠它标记"这一小时推过了"。先标记再发的话，一次网络抖动就白吃掉一小时的
    节流窗口，维护者收不到通知、还以为没人问。
    """
    settings = get_settings()
    webhook = settings.lark_webhook.strip()
    target = _app_target()

    def worker() -> None:
        sent = False
        try:
            if webhook:
                _send_via_webhook(card)
                sent = True
                logger.info("已推送通知 via=webhook keyword=%s", keyword)
            elif target:
                _send_via_app(card, target[0], target[1])
                sent = True
                logger.info("已推送通知 via=app keyword=%s", keyword)
            else:
                logger.warning("没有可用的通知通道，这条通知没发出去 keyword=%s", keyword)
        except urllib.error.HTTPError as e:
            detail = e.read()[:200].decode("utf-8", "replace")
            logger.warning("通知推送失败 http=%s %s", e.code, detail)
        except Exception as e:  # noqa: BLE001
            # 通知只是辅助手段，失败绝不能影响用户拿到回答
            logger.warning("通知推送失败 %s", str(e)[:200])
        if on_done is not None:
            try:
                on_done(sent)
            except Exception as e:  # noqa: BLE001
                logger.warning("通知发出后的回调失败：%s", e)

    thread = threading.Thread(target=worker, daemon=True)
    # start() 必须在**加锁之前**：以前是先 append 再 start，flush 正好在这个窗口里
    # 拿到快照就会 join 一个还没启动的线程 —— RuntimeError: cannot join thread before it is started。
    # 命令行那条路最后是 finally: notify.flush()，这个异常会把真正的退出码和输出盖掉。
    try:
        thread.start()
    except BaseException as e:  # noqa: BLE001
        # 线程起不来（`can't start new thread`：进程的线程数到顶了）。**必须把
        # `on_done` 补上**：调用方靠它把指标从 `_in_flight` 里摘出来，不调的话
        # 那个指标在进程剩下的生命里再也不会推任何通知——而日志里只有一条 warning，
        # 看不出少了什么。
        logger.warning("通知线程起不来（线程数到顶了？），本次不推 keyword=%s err=%s", keyword, e)
        if on_done is not None:
            try:
                on_done(False)
            except Exception as inner:  # noqa: BLE001
                logger.warning("通知发出后的回调失败：%s", inner)
        return
    with _pending_lock:
        # 顺手清掉已经发完的，别让这个列表随进程运行一直涨
        _pending[:] = [item for item in _pending if item.is_alive()]
        _pending.append(thread)


def notify_missing_metric(
    metric: str, question: str, resolved: set[str] | None = None
) -> None:
    """指标没录入时记一笔，必要时推一条给维护者。

    **记账和推送分开**：每次未录入都计数（决定先补哪个），但一小时内只推一次
    （别刷屏）。没配 webhook 就只记账不推。
    """
    ledger = gaps.get_ledger()
    hits = 0
    entry: gaps.GapEntry | None = None
    backlog: list[gaps.GapEntry] = []
    if ledger is not None:
        try:
            hits = ledger.record(metric, question)
            entry = ledger.entry(metric)
        except Exception as e:  # noqa: BLE001
            logger.warning("记账失败：%s", e)

    if not enabled():
        logger.info(
            "指标未录入 metric=%s hits=%s（没配推送通道，只记账："
            "QIULIWA_LARK_WEBHOOK 或 QIULIWA_LARK_NOTIFY_TO 二选一）keyword=missing_metric",
            metric,
            hits,
        )
        return

    # "正在推"也要算作已推：节流判断是同步的，而"标记已推"要等发送结果（异步）。
    # 中间这段窗口里再来几个同样的请求，会全都判成"可以推"——
    # 一个人连问 5 次就收到 5 条，正好是节流要防的事。
    key = metric.strip().lower()
    with _in_flight_lock:
        if key in _in_flight:
            logger.info("指标未录入 metric=%s hits=%s（同一指标的推送还在路上，不重复推）", metric, hits)
            return

    if ledger is not None:
        try:
            if not ledger.should_notify(metric):
                logger.info("指标未录入 metric=%s hits=%s（一小时内推过，跳过）", metric, hits)
                return
            # 排行要在标记已推之前取，否则当前这条的状态会影响它自己那行
            backlog = ledger.backlog(resolved=resolved)
        except Exception as e:  # noqa: BLE001
            logger.warning("节流判断失败，仍然推送：%s", e)

    with _in_flight_lock:
        # 权威判定放这儿：上面两步之间可能有别的线程也走到了这里
        if key in _in_flight:
            return
        _in_flight.add(key)

    def _on_done(sent: bool) -> None:
        """发完之后收尾：**成功了才**标记"这一小时推过了"。

        以前是先标记再发，发送失败只在 worker 里记一条 warning——一次网络抖动
        就白吃掉一小时的节流窗口，维护者收不到"该补这张卡片"的通知。
        失败时不标记，下次有人再问还会重试。
        """
        if sent and ledger is not None:
            try:
                ledger.mark_notified(metric)
            except Exception as e:  # noqa: BLE001
                logger.warning("标记已推送失败：%s", e)
        with _in_flight_lock:
            _in_flight.discard(key)

    _send_async(_card(metric, question, hits, entry, backlog), on_done=_on_done)
