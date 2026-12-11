"""飞书双向机器人：在飞书里提问，机器人回结果 + 图。

用 lark-oapi 的事件订阅。默认走 **WebSocket 长连接**（`lark.ws.Client`），
不需要公网回调地址——这是内网部署最省事的方式。

没配应用凭证时不会注册任何路由，服务照常起得来，只是飞书通道不可用。

设计取舍：飞书通道和网页通道调**同一个 pipeline**，不另写一套逻辑。
差别只在呈现：飞书发文本 + 图片，网页发 SSE。
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unicodedata
from collections import OrderedDict
from pathlib import Path

from src import interpret, notify, pipeline
from src.config import get_settings
from src.datasource import build_datasource
from src.history import SqliteConversationStore
from src.kb import KnowledgeBase
from src.llm import public_error_text
import contextlib

logger = logging.getLogger(__name__)

_kb: KnowledgeBase | None = None
_datasource = None
_lock = threading.Lock()
_conversations: SqliteConversationStore | None = None


def _history_store() -> SqliteConversationStore:
    """飞书会话也落库（和网页共用 `data/history.db`）。

    和 `_resources()` 一样懒建：`python -m src.lark` 与网页服务两条路都会 import
    这个模块，import 期就建连接会拖慢启动、也会在没有 data 目录时炸。
    """
    global _conversations
    with _lock:
        if _conversations is None:
            _conversations = SqliteConversationStore(get_settings().data_dir / "history.db")
    return _conversations


def _chat_conversation_id(chat_id: str) -> str:
    """飞书的会话 id 加前缀，和网页里的会话分开。

    不加的话：用户在网页里随手开的会话 id 可能是个 UUID，而飞书这边是 `oc_…`，
    两边都往同一张 `conversation` 表里写——现在就撞不上，将来改 id 规则就难说。
    """
    return f"lark:{chat_id}"


# 单实例锁占用的本地端口。只绑 127.0.0.1，不对外。
_INSTANCE_LOCK_PORT = 18099
# 锁对象要留个引用，否则被 GC 掉端口就释放了
_INSTANCE_GUARD: list[socket.socket] = []


def _resources():
    global _kb, _datasource
    with _lock:
        if _kb is None:
            _kb = KnowledgeBase()
        if _datasource is None:
            _datasource = build_datasource()
    return _kb, _datasource


def _acquire_single_instance(port: int = _INSTANCE_LOCK_PORT) -> socket.socket | None:
    """用一个只有本机能连的端口当"单实例锁"。

    为什么要它：两个长连接同时跑，事件会推给两边，于是**旧进程用旧代码回一条、
    新进程用新代码回一条**——用户看到的是旧格式，结论是"我改了怎么没用"。
    这个坑真踩过，所以从根上挡掉。

    `port` 只在测试里改（本机真跑着一个机器人时，默认端口当然是被占的）。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
    except OSError:
        sock.close()
        return None
    return sock


def _release_single_instance(sock: socket.socket | None = None) -> None:
    """放掉单实例锁（进程退出时由操作系统回收，这里主要给测试和优雅停机用）。

    给了 `sock` 就**只放这一把**：长连接异常退出时释放的是自己那把锁，
    不能顺手把别人刚抢到的也关掉——两次 `start()` 前后脚发生时就会撞上
    （A 弹出自己那把、B 正好在这一刻抢到并登记，A 的循环就会把 B 的也关掉，
    于是"单实例"在最需要它的重启场景里失效）。
    """
    if sock is not None:
        # 已经不是自己登记的那把了，别动
        with contextlib.suppress(ValueError):
            _INSTANCE_GUARD.remove(sock)
        with contextlib.suppress(OSError):
            sock.close()
        return
    while _INSTANCE_GUARD:
        with contextlib.suppress(OSError):
            _INSTANCE_GUARD.pop().close()


def is_configured() -> bool:
    settings = get_settings()
    return bool(settings.lark_app_id and settings.lark_app_secret)


def bot_enabled() -> bool:
    """双向问答的开关。默认关（理由见 config.py 里那段注释）。

    单独抽出来是为了让"要不要拉长连接"只有一个判据：网页服务起机器人时先问它，
    `start()` 自己也问它。两处各写一遍 `get_settings().lark_bot_enabled`，
    迟早会有一处漏改。
    """
    return bool(get_settings().lark_bot_enabled)


def _build_client():
    import lark_oapi as lark

    settings = get_settings()
    return (
        lark.Client.builder()
        .app_id(settings.lark_app_id)
        .app_secret(settings.lark_app_secret)
        .log_level(lark.LogLevel.INFO)
        .build()
    )


def reply_text(chat_id: str, text: str) -> None:
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    client = _build_client()
    body = (
        CreateMessageRequestBody.builder()
        .receive_id(chat_id)
        .msg_type("text")
        .content(json.dumps({"text": text}, ensure_ascii=False))
        .build()
    )
    request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    response = client.im.v1.message.create(request)
    if not response.success():
        logger.error("飞书发消息失败 code=%s msg=%s", response.code, response.msg)


def reply_card(chat_id: str, card: dict) -> bool:
    """发一张交互卡片。返回是否成功——调用方失败时可以退回纯文本，
    别让用户什么都看不到。"""
    return send_card(chat_id, card) is not None


def send_card(chat_id: str, card: dict) -> str | None:
    """发卡片并返回 message_id（后续要靠它 patch 更新同一张卡片）。"""
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    client = _build_client()
    body = (
        CreateMessageRequestBody.builder()
        .receive_id(chat_id)
        .msg_type("interactive")
        .content(json.dumps(card, ensure_ascii=False))
        .build()
    )
    request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    response = client.im.v1.message.create(request)
    if not response.success():
        logger.error("飞书发卡片失败 code=%s msg=%s", response.code, response.msg)
        return None
    message_id = getattr(response.data, "message_id", "") if response.data else ""
    return message_id or None


def update_card(message_id: str, card: dict) -> bool:
    """更新自己发过的卡片（飞书只允许改自己发的）。

    这条是"先回信、边查边刷新"的关键：一次取数要十几秒，与其让用户干等，
    不如先把一张卡片发出去，然后每次都改它。
    """
    from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

    client = _build_client()
    body = PatchMessageRequestBody.builder().content(json.dumps(card, ensure_ascii=False)).build()
    request = PatchMessageRequest.builder().message_id(message_id).request_body(body).build()
    response = client.im.v1.message.patch(request)
    if not response.success():
        logger.warning("更新飞书卡片失败 code=%s msg=%s", response.code, response.msg)
        return False
    return True


def upload_image(png: bytes) -> str | None:
    """上传图片拿 `img_key`——卡片里的 `img` 元素要用它。

    比"再单发一条图片消息"好：图表和数据在同一张卡上，用户不用来回对着看。
    """
    import io

    from lark_oapi.api.im.v1 import CreateImageRequest, CreateImageRequestBody

    client = _build_client()
    body = CreateImageRequestBody.builder().image_type("message").image(io.BytesIO(png)).build()
    response = client.im.v1.image.create(CreateImageRequest.builder().request_body(body).build())
    if not response.success():
        logger.error("飞书上传图片失败 code=%s msg=%s", response.code, response.msg)
        return None
    return (getattr(response.data, "image_key", "") if response.data else "") or None


def reply_image(chat_id: str, png: bytes) -> None:
    """上传图片到飞书图床再发图片消息。"""
    import io

    from lark_oapi.api.im.v1 import (
        CreateImageRequest,
        CreateImageRequestBody,
        CreateMessageRequest,
        CreateMessageRequestBody,
    )

    client = _build_client()
    image_body = CreateImageRequestBody.builder().image_type("message").image(io.BytesIO(png)).build()
    image_resp = client.im.v1.image.create(CreateImageRequest.builder().request_body(image_body).build())
    if not image_resp.success():
        logger.error("飞书上传图片失败 code=%s msg=%s", image_resp.code, image_resp.msg)
        return

    body = (
        CreateMessageRequestBody.builder()
        .receive_id(chat_id)
        .msg_type("image")
        .content(json.dumps({"image_key": image_resp.data.image_key}))
        .build()
    )
    request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    client.im.v1.message.create(request)


def _cell_text(value: object) -> str:
    """单元格文本。数值走 `interpret.format_number`——直接 `str()` 会把
    `37424.339999999999` 这种浮点尾巴端给用户看（sum() 的浮点误差就是这么来的）。"""
    if value is None:
        return ""
    if interpret.is_number(value):
        return interpret.format_number(value)
    return str(value)


def _display_width(text: str) -> int:
    """显示宽度：中文/全角算 2，其余算 1。等宽字体下靠它对齐。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1 for ch in text)


def _mono_table(
    columns: list[str], rows: list[list], max_rows: int = 20, total: int | None = None
) -> str:
    """把结果排成等宽文本表。

    飞书卡片的 markdown **不支持表格**，但代码块是等宽的——所以用对齐的代码块，
    比 `a | b | c` 那种挤在一行的写法能看。

    `total` 是**真实**的总行数，默认 None 表示 rows 就是全量。为什么需要它：
    网页 payload 里的 rows 被截断到 500 条（`web.py::_result_payload`），
    而同一张卡片上还写着真实的 `row_count`——拿 `len(rows)` 当总数，
    两处对不上，用户会以为数少了。
    """
    header = [str(c) for c in columns]
    body = [[_cell_text(v) for v in row] for row in rows[:max_rows]]
    # 宽度按"表头和所有行里最宽的那一行"算。只看表头的话，某行多出一列
    # （数据源换了、手写的 payload 不一致）就会在 line() 里取到不存在的
    # widths[index]，直接抛 IndexError——整段兜底文本也跟着没了。
    all_rows = [header, *body]
    widths = [
        max(_display_width(row[index] if index < len(row) else "") for row in all_rows)
        for index in range(max(len(row) for row in all_rows))
    ]

    def line(cells: list[str]) -> str:
        padded = [
            cell + " " * max(0, widths[index] - _display_width(cell))
            for index, cell in enumerate(cells)
        ]
        return "  ".join(padded).rstrip()

    text = "\n".join([line(header)] + [line(row) for row in body])
    total_rows = len(rows) if total is None else total
    if total_rows > max_rows:
        # "展示了多少行"也要按**实际给出来的**算：rows 在网页那边就被截过，
        # 可能连 max_rows 行都凑不满，写死"前 20 行"又是一处对不上。
        text += f"\n…（共 {total_rows} 行，这里展示前 {len(body)} 行）"
    return text


def _message_card(title: str, body: str, template: str = "red") -> dict:
    """只有一段文字的卡片（卡片 2.0）——失败信息和异常都走它，比纯文本显眼。"""
    return {
        "schema": "2.0",
        # update_multi 是"这张卡允许被更新"的开关——我们要靠 patch 把"取数中"
        # 一路刷成最终结果，所以必须开
        "config": {"update_multi": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
        },
        "body": {
            "elements": [{"tag": "markdown", "content": body or "（没有内容）"}]
        },
    }


def progress_card(question: str, steps: list[str], note: str = "正在查询…") -> dict:
    """查询进行中的卡片：问题 + 最近几步 + 一句状态。

    一次取数要十几秒（好几次 LLM 调用 + 一次扫描），中间什么都不给，用户会觉得
    "它是不是死了"。所以先把这张卡发出去，然后每走一步就 patch 一下——
    相当于把网页那个「工具调用集合」搬到飞书里。
    """
    lines = [f"**问题**：{question}", "", f"_{note}_"]
    if steps:
        lines += ["", "**过程**"]
        # 只留最近 8 步：卡片不是日志，用户要看的是"现在到哪了"
        lines += [f"- {step[:120]}" for step in steps[-8:]]
    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {"template": "grey", "title": {"tag": "plain_text", "content": "取数中…"}},
        "body": {"elements": [{"tag": "markdown", "content": "\n".join(lines)}]},
    }


def share_card(payload: dict, img_key: str = "") -> dict:
    """把网页上的一条结果转成飞书卡片。

    **目前还没有调用方**：网页上的「转发到飞书」按钮没接（缺前端按钮和一个后端路由，
    见 `web.py`）——所以关掉双向问答之后，把结果推到飞书的出口其实只有手工复制。
    这里先把"结果 → 卡片"的映射定下来。

    和机器人那条路**有意不同**：文字在前、图片在最后。
    卡片里的表格组件虽然整齐，但它的单元格不好选中复制——而"把数字粘到文档或群里"
    恰恰是转发的主要目的。所以数据用**等宽文本块**（能整块选中复制），SQL 也用
    代码块，图表只作为附图放在末尾。
    """
    message = str(payload.get("message") or "")
    if not payload.get("ok", True):
        return _message_card("取数失败", message, template="red")

    metric = payload.get("metric") or {}
    data = payload.get("data") or {}
    sql = str(payload.get("sql") or "")
    name = str(metric.get("name") or "取数结果")
    partition = str(data.get("partition") or "")
    title = f"{name} ｜ {partition}" if partition else name

    elements: list[dict] = [{"tag": "markdown", "content": message}, {"tag": "hr"}]

    facts: list[str] = []
    # 来源表优先认 `tables`（`MetricCard.tables` 的投影：单表指标一张，多表指标是
    # 各分量表去重后的清单）。**多表指标的 `table`（source_table）恒为空串**——
    # 只认它的话，多表指标的卡片会整行来源表都不见，而"这个数从哪来"正是这张卡
    # 要回答的第一件事。回落 `table` 是为了兼容还没有 `tables` 字段的 payload。
    tables = [str(name) for name in (metric.get("tables") or []) if name]
    if not tables and metric.get("table"):
        tables = [str(metric["table"])]
    if tables:
        facts.append(f"**来源表**：{' + '.join(tables)}")
    if partition:
        note = f"（{data.get('partition_note')}）" if data.get("partition_note") else ""
        facts.append(f"**分区**：{partition}{note}")
    if data.get("row_count") is not None:
        facts.append(f"**结果行数**：{data['row_count']}")
    if facts:
        elements.append({"tag": "markdown", "content": "\n".join(facts)})

    if metric.get("definition"):
        elements.append({"tag": "markdown", "content": f"**口径**\n{metric['definition']}"})

    columns = list(data.get("columns") or [])
    rows = list(data.get("rows") or [])
    if columns and rows:
        # 等宽文本块：可以整块选中复制（表格组件做不到这点）
        # `row_count` 才是真实行数——payload 里的 rows 被截断过（见 `_mono_table`）
        elements.append(
            {
                "tag": "markdown",
                "content": f"**数据**\n```\n{_mono_table(columns, rows, total=data.get('row_count'))}\n```",
            }
        )

    if sql:
        elements.append({"tag": "markdown", "content": f"**实际执行的 SQL**\n```sql\n{sql}\n```"})

    if img_key:
        elements.append(
            {
                "tag": "img",
                "img_key": img_key,
                "alt": {"tag": "plain_text", "content": f"{name} 图表"},
            }
        )

    footer = [f"{key}：{metric[key]}" for key in ("upstream", "refresh", "owner") if metric.get(key)]
    if footer:
        elements.append(
            {
                "tag": "markdown",
                "content": "\n".join(f"<font color='grey'>{line}</font>" for line in footer),
            }
        )

    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": title}},
        "body": {"elements": elements},
    }


def _data_table(data, max_rows: int = 20) -> dict:
    """数据做成飞书**原生表格**（卡片 2.0 的 table 组件）。

    以前用的是等宽代码块——能看，但不是表格：没有表头底色、行高、翻页，
    列一多就变形。表格是卡片 2.0 才有的组件。
    """
    columns = [
        {
            "name": f"c{index}",
            "display_name": str(name),
            "data_type": "text",
            "horizontal_align": "left" if index == 0 else "right",
        }
        for index, name in enumerate(data.columns)
    ]
    rows = [
        {f"c{index}": _cell_text(value) for index, value in enumerate(row)}
        for row in data.rows[:max_rows]
    ]
    return {
        "tag": "table",
        "page_size": min(10, len(rows)),
        "row_height": "low",
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "text_color": "default",
            "bold": True,
            "lines": 1,
        },
        "columns": columns,
        "rows": rows,
    }


def answer_card(result: pipeline.PipelineResult, img_key: str = "") -> dict:
    """把一轮取数排成飞书卡片。

    为什么不用纯文本：数字、口径、链路、数据表、SQL 糊在一条消息里，SQL 一长就刷屏，
    而且分不清"这是哪个指标、哪个分区、成没成"。卡片能分块、能按状态标色，
    口径和数据各归各位。

    `img_key` 是已经上传到飞书的图表图片（`upload_image` 的返回值）。有它就嵌进卡片里，
    用户在同一张卡上先看图再看数——和网页上那个布局是一个意思。
    """
    if not result.ok:
        return _message_card("取数失败", result.message, template="red")

    card_meta = result.card
    data = result.result
    name = card_meta.metric if card_meta else "取数结果"
    alias = ""
    if card_meta and card_meta.aliases:
        alias = f"（{card_meta.aliases[0]}）"
    partition = data.partition if data else ""
    title = f"{name}{alias} ｜ {partition}" if partition else f"{name}{alias}"

    elements: list[dict] = [
        {"tag": "markdown", "content": result.message},
        {"tag": "hr"},
    ]

    # 两列字段：卡片 2.0 用 column_set 排（1.0 的 div.fields 在 2.0 里没有了）
    left: list[dict] = []
    right: list[dict] = []
    if card_meta:
        left.append({"tag": "markdown", "content": f"**指标**\n{card_meta.qualified}"})
        right.append({"tag": "markdown", "content": f"**来源表**\n{' + '.join(card_meta.tables)}"})
    if data:
        note = f"（{result.partition_note}）" if result.partition_note else ""
        left.append({"tag": "markdown", "content": f"**分区**\n{data.partition}{note}"})
        right.append({"tag": "markdown", "content": f"**结果行数**\n{data.row_count}"})
    if left or right:
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {"tag": "column", "width": "weighted", "weight": 1, "elements": left},
                    {"tag": "column", "width": "weighted", "weight": 1, "elements": right},
                ],
            }
        )

    if card_meta:
        elements.append(
            {"tag": "markdown", "content": f"**口径**\n{card_meta.definition}"}
        )

    if data and data.row_count >= 1:
        elements.append({"tag": "markdown", "content": "**数据**"})
        elements.append(_data_table(data))

    if img_key:
        elements.append(
            {
                "tag": "img",
                "img_key": img_key,
                "alt": {"tag": "plain_text", "content": f"{name} 图表"},
            }
        )

    if result.sql:
        elements.append(
            {
                # SQL 折起来：不是每次都要看，但要求能追溯到
                "tag": "collapsible_panel",
                "expanded": False,
                "header": {
                    "title": {"tag": "markdown", "content": "**实际执行的 SQL**（点开看）"},
                    "background_color": "grey",
                },
                "elements": [{"tag": "markdown", "content": f"```sql\n{result.sql}\n```"}],
            }
        )

    footer = []
    if card_meta and card_meta.upstream:
        footer.append(f"链路：{card_meta.upstream}")
    if card_meta and card_meta.refresh:
        footer.append(f"产出：{card_meta.refresh}")
    if card_meta and card_meta.owner:
        footer.append(f"口径 owner：{card_meta.owner}")
    if footer:
        grey = "\n".join(f"<font color='grey'>{line}</font>" for line in footer)
        elements.append({"tag": "markdown", "content": grey})

    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": title}},
        "body": {"elements": elements},
    }


def render_reply(result: pipeline.PipelineResult) -> str:
    """兜底的纯文本版本（卡片发不出去时用）。数字、口径、SQL 一起给——
    用户在飞书里看到的数和口径，必须能追溯到 SQL。"""
    if not result.ok:
        return result.message

    lines = [result.message, ""]
    if result.card:
        lines.append(f"口径：{result.card.definition}")
        if result.card.upstream:
            lines.append(f"链路：{result.card.upstream}")
        tables = " + ".join(result.card.tables)
        partition = result.result.partition if result.result else ""
        lines.append(f"来源：{tables}｜分区 {partition}")
    if result.result and result.result.row_count > 1:
        lines.append("")
        lines.append("数据：")
        lines.append(_mono_table(list(result.result.columns), result.result.rows))
    lines.append("")
    lines.append("SQL：")
    lines.append(result.sql)
    return "\n".join(lines)


def _chart_png(result: pipeline.PipelineResult) -> bytes | None:
    """把这一轮的图表 HTML 渲染成 PNG。失败只记日志、返回 None——
    图是加分项，画不出来不该影响给数。"""
    if not (result.ok and result.html_path):
        return None
    try:
        from src import render

        if not render.is_available():
            logger.info(
                "未安装 playwright，跳过出图"
                "（装法：uv pip install playwright && playwright install chromium）"
            )
            return None
        html_path = Path(result.html_path)
        # 落到临时目录再删掉：这张 PNG 只是为了发给飞书，没必要在 output/ 里
        # 和 HTML 成对堆着（用户明确说过图表产物先不清理，那就更该少产生文件）
        tmp_png = Path(tempfile.gettempdir()) / f"qiuliwa_{html_path.stem}.png"
        try:
            return render.html_to_png(html_path, tmp_png)
        finally:
            tmp_png.unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001 — 出图失败不能影响给数
        logger.warning("出图失败：%s", e)
        return None


def handle_question(question: str, chat_id: str) -> None:
    """收消息 → 先回一张"取数中"卡片 → 边走边刷新 → 最后换成结果卡片。

    三段式是刻意的：一次取数要十几秒（好几次 LLM 调用 + 一次扫描），中间什么都不给，
    用户会以为它死了。所以：
      1. 立刻回一张灰色卡片："收到，正在查询…"（这就是"回信"）
      2. `emit` 的每一步都 patch 这张卡片（这就是"thinking 过程"）
      3. 出结果后 patch 成最终卡片（口径 / 数据 / SQL）

    **整段包在 try 里**：这个函数跑在裸线程上，异常没人接。以前一条 LLM 网关
    超时就能让它静默死掉——用户发了消息、永远没有回应，而我们这边只有一段没人看的栈。
    """
    card_id: str | None = None
    steps: list[str] = []
    last_update = 0.0
    try:
        # 1) 先回信。这一步必须在下任何 LLM 调用之前，让用户马上看到"它收到了"
        card_id = send_card(chat_id, progress_card(question, [], note="收到，正在查询…"))
        if card_id is None:
            # 卡片发不出去（结构被拒 / 权限不足）：至少回一条文本，别让用户空等
            reply_text(chat_id, f"收到，正在查询：{question}")

        def emit(step: str, message: str) -> None:
            """流水线的每一步都会调它。做成卡片的实时刷新，但要节流——
            一次取数有十来步，每步都 patch 就是十来次请求。"""
            nonlocal last_update
            steps.append(message)
            now = time.monotonic()
            if card_id and now - last_update >= 1.0:
                last_update = now
                update_card(card_id, progress_card(question, steps))

        kb, datasource = _resources()
        # **带上会话上下文**：飞书里接着问「近7天呢」以前必然得到一句
        # 「没听出你要查哪个指标」——因为这条通道根本没传 `conversation`，
        # 而网页和命令行两条路都传了（模块开头写着"和网页调同一个 pipeline，
        # 差别只在呈现"，这里曾经不是）。
        # 同一会话串行：两条消息几乎同时到，各自读一份、各自整轮写回，
        # 后写的会把先写的盖掉（和网页那条路是同一个理由，`lock_for` 也是同一个）。
        store = _history_store()
        with store.lock_for(_chat_conversation_id(chat_id)):
            conversation = store.get_or_create(
                _chat_conversation_id(chat_id), owner_id=_chat_conversation_id(chat_id)
            )
            result = pipeline.run(
                question,
                kb=kb,
                datasource=datasource,
                emit=emit,
                conversation=conversation,
                # 审计里的"谁"：飞书这边是群/人（`chat_id`），和网页的 IP 一个用途
                source=f"lark:{chat_id}",
                # 默认与网页一样走受限参数编译；`QIULIWA_LEGACY_SQL=1` 回退旧路径。
                structured=not get_settings().legacy_sql,
            )
            try:
                store.save(conversation)
            except Exception as e:  # noqa: BLE001
                logger.warning("飞书会话落库失败（不影响本次结果）：%s", e)

        # 3) 出图 + 出结果：把图表嵌进同一张卡片，再把卡片换成答案
        #    （口径 / 表格 / 图表 / SQL）。换不成再补发一张。
        #
        # **投递这一段自己也要兜底。** 飞书是公网往返，`upload_image` /
        # `update_card` / `send_card` 都可能撞上超时或连接重置；它们抛出去会落到
        # 下面那个 except，而那个分支做的事是**把卡片换成红色「取数出错」**——
        # 用户看到"查询失败"，实际上数已经查到、扫描量已经计过费了。
        # 这与「进度推不到前端是小事、查到的数丢了是大事」是同一条原则
        # （见 `query_metric.py` 里 `note` 的说明），只是这里漏了。
        try:
            png = _chart_png(result)
            img_key = upload_image(png) if png else ""
            final = answer_card(result, img_key=img_key or "")
            if not (card_id and update_card(card_id, final)) and not send_card(chat_id, final):
                # 卡片彻底发不出去才退成纯文本，用户拿到难看的总比什么都没拿到强
                reply_text(chat_id, render_reply(result))
                if png:
                    # 卡片都不行，至少把图单独发出来
                    try:
                        reply_image(chat_id, png)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("飞书单独发图也失败：%s", e)
        except Exception as e:  # noqa: BLE001
            logger.warning("飞书投递失败（数已经查到了，改走纯文本）：%s", e)
            # 落到这里说明**查询是成功的**，所以绝不能再去走下面那条「取数出错」——
            # 那会把已经付费拿到的数说成失败，用户还会因此重问一次（再花一次扫描量）
            try:
                reply_text(chat_id, render_reply(result))
            except Exception as inner:
                logger.exception("纯文本也没发出去：%s", inner)
    except Exception as e:
        logger.exception("处理飞书问题失败")
        try:
            # **要净化**：这句话会发进**群**，而 provider / 驱动的异常常带内网
            # endpoint、key 片段（`web.py` 里那条同样的兜底已经净化过，
            # 这里是漏掉的一处）
            detail = public_error_text(e)
            failed = _message_card("取数出错", f"取数过程中出错：{detail}")
            if not (card_id and update_card(card_id, failed)) and not reply_card(chat_id, failed):
                reply_text(chat_id, f"取数过程中出错：{detail}")
        except Exception:
            logger.exception("连出错提示都发不出去")
    finally:
        # 未录入指标的通知是在守护线程里发的，这一轮线程马上就要结束——
        # 不等它发完，通知就无声无息地丢了
        notify.flush()


def _extract_text(content: str, msg_type: str = "text") -> str:
    """从飞书消息内容里取文本。

    两种结构都要认：
      - 文本消息：`{"text": "@_user_1 昨天各渠道的投放花费"}`
      - **富文本（post）**：`{"title": "...", "content": [[{"tag": "text", "text": "..."}]]}`

    只认 `.get("text")` 的话，富文本消息会得到空字符串，然后被当成"空消息"丢掉——
    用户那边就是"发了没反应"。这个坑真踩过（日志里 `text=''` 就是这么来的）。
    """
    try:
        payload = json.loads(content or "{}")
    except (TypeError, ValueError):
        logger.warning("飞书消息内容不是合法 JSON msg_type=%s content=%r", msg_type, (content or "")[:200])
        return ""
    if not isinstance(payload, dict):
        return ""

    text = str(payload.get("text") or "").strip()
    if text:
        return text

    blocks = payload.get("content")
    if isinstance(blocks, list):
        parts: list[str] = []
        for paragraph in blocks:
            if not isinstance(paragraph, list):
                continue
            for fragment in paragraph:
                # 只取文字片段；@ 人的片段（tag=at）不是问题的一部分，跳过
                if isinstance(fragment, dict) and fragment.get("tag") == "text":
                    parts.append(str(fragment.get("text") or ""))
        return "".join(parts).strip()
    return ""


# 同时处理的飞书提问上限。每条消息都是一轮**完整取数**（4~6 次 LLM 调用 + 至少
# 一次 MaxCompute 扫描，真金白银），而网页那条路有 `_ask_slots` 闸着，这里以前
# 一个都没有：一个人连发 N 条、或者群里几个人同时问，就是 N 路并发——LLM 网关限流、
# 扫描量飙升、线程数暴涨（每个线程 8MB 栈）。
# 超了**直接回一句**，不排队：用户至少知道发生了什么，而不是对着一个永远不动的
# 「正在查询…」等下去。
_MAX_CONCURRENT_QUESTIONS = 4
_question_slots = threading.Semaphore(_MAX_CONCURRENT_QUESTIONS)

# 最近处理过的 message_id。飞书的**事件投递是 at-least-once**：长连接抖动重连时
# 同一条消息会被重新推一遍，而重推不是"多打一行日志"那么便宜——每一轮都是完整
# 取数（好几次 LLM 调用 + 至少一次 MaxCompute 扫描，真金白银），同一张卡片还会
# 回两遍。
# 用**有界**的 OrderedDict 而不是 set：机器人是常驻进程，只增不减的 set 是慢性
# 内存泄漏；而重推只发生在重连前后那一小段时间，记最近几百条就够。
_RECENT_MESSAGE_IDS: OrderedDict[str, None] = OrderedDict()
_RECENT_MESSAGE_IDS_MAX = 512
_recent_ids_lock = threading.Lock()


def _is_duplicate_message(message_id: str) -> bool:
    """这条消息最近处理过吗？没见过就顺手记下（查和记一次做完，
    免得将来有人在中间插一个 return，去重就悄悄失效了）。

    **空 id 一律当成新消息**：没有 id 就没法去重，宁可多跑一轮，也不能把一条
    真实提问当成重推丢掉——用户那边就是"发了没反应"。
    """
    if not message_id:
        return False
    with _recent_ids_lock:
        if message_id in _RECENT_MESSAGE_IDS:
            return True
        _RECENT_MESSAGE_IDS[message_id] = None
        while len(_RECENT_MESSAGE_IDS) > _RECENT_MESSAGE_IDS_MAX:
            _RECENT_MESSAGE_IDS.popitem(last=False)
    return False


def _on_message(data) -> None:
    try:
        # 机器人自己发的消息不要再当问题处理——否则就是自己回答自己，无限套娃
        sender_type = str(getattr(getattr(data.event, "sender", None), "sender_type", "") or "")
        if sender_type in ("app", "bot"):
            logger.debug("忽略机器人自己发的消息 sender_type=%s", sender_type)
            return

        message = data.event.message
        chat_id = message.chat_id
        message_id = str(getattr(message, "message_id", "") or "")
        # **去重放在最前面**：事件是 at-least-once，重推放过去就是再跑一整轮取数
        # （真金白银）并重复回卡片。文本解析、并发槽都排在它后面，重推不该走到那。
        if _is_duplicate_message(message_id):
            logger.debug(
                "这条飞书消息已经处理过，按重推跳过 chat_id=%s msg_id=%s keyword=lark_message_duplicate",
                chat_id,
                message_id,
            )
            return
        raw_content = getattr(message, "content", "") or ""
        msg_type = str(getattr(message, "msg_type", "") or "text")
        text = _extract_text(raw_content, msg_type)
        # 群里 @机器人 时，文本里会留下 `@_user_1` 这样的占位符——它不是问题的一部分，
        # 清掉再交给解析器（"@_user_1 昨天各渠道的投放花费" → "昨天各渠道的投放花费"）
        text = re.sub(r"@_user_\d+\s*", "", text).strip()
        # **收到消息必须留痕。** 以前这里一个字都不打，于是"我在飞书里发了它没反应"
        # 完全没法自查：事件到底有没有到、文本被解析成了什么，都只能靠猜。
        logger.info(
            "收到飞书消息 chat_id=%s msg_type=%s msg_id=%s text=%r keyword=lark_message_received",
            chat_id,
            msg_type,
            message_id,
            text[:200],
        )
        if not text:
            # 空文本以前是静默 return，于是"发了没反应"完全查不出原因。
            # 现在把原始 content 打出来——它是什么类型一眼就知道。
            logger.warning(
                "这条飞书消息取不出文本，已跳过：msg_type=%s chat_id=%s content=%r。"
                "如果这是你发的文字消息，把这段 content 交给维护者，说明解析要补",
                msg_type,
                chat_id,
                raw_content[:300],
            )
            return
        if text.startswith("/"):  # 斜杠命令留给以后
            logger.info("斜杠命令，先忽略 text=%r", text[:60])
            return
        if not _question_slots.acquire(blocking=False):
            logger.warning(
                "飞书提问并发到顶（%d），回绝这条 chat_id=%s keyword=lark_busy",
                _MAX_CONCURRENT_QUESTIONS,
                chat_id,
            )
            send_card(
                chat_id,
                _message_card(
                    "现在有点忙",
                    f"同时在处理的提问已经有 {_MAX_CONCURRENT_QUESTIONS} 个。"
                    f"过一会儿再问一次吧——你刚才那句还没有被处理。",
                ),
            )
            return

        def _run() -> None:
            try:
                handle_question(text, chat_id)
            finally:
                _question_slots.release()

        try:
            threading.Thread(target=_run, daemon=True).start()
        except BaseException:
            # 线程起不来（`can't start new thread`：系统线程数到顶）时**必须把槽位
            # 还回去**。不还的话槽位减到 0 就再也不回升——飞书通道此后对**所有**
            # 提问永久回「现在有点忙」，只能重启服务。
            _question_slots.release()
            raise
    except Exception:
        logger.exception("处理飞书消息失败")


def start(*, force: bool = False, acquired: threading.Event | None = None) -> None:
    """启动飞书长连接。**这个函数会一直阻塞**（长连接），调用方要放到后台线程里。

    三层防御，任何一层不满足都只是"飞书通道不生效"，绝不能让服务起不来：
      1. 没配凭证 → 直接返回
      2. 没装 lark-oapi → 打一条能照着做的日志（`uv pip install -e .`）后返回
      3. 长连接自己抛异常 → 记下来（它跑在后台线程里，没人接这个异常）

    `force=True` 跳过"双向问答开关"（`python -m src.lark` 走这条）：那个开关是给
    网页服务准备的默认值（日常在网页上复制更顺手），而敲下这条命令的人已经明确
    要机器人了。再拿默认值拦一次，用户看到的就是"启动中…"然后进程直接退出。

    `acquired` 是给调用方（网页服务）报信用的：**抢到单实例锁之后**才 set。
    调用方等它再决定打不打"已启动"——不然锁被占时日志会说启动了、其实没有。
    """
    if not is_configured():
        logger.info("未配置飞书应用凭证，跳过机器人启动")
        return

    if not force and not bot_enabled():
        # 默认就是关的：飞书卡片里的数字不方便选中复制，日常还是网页上复制更顺手。
        # 要恢复"在网页里也自动拉起机器人"，设 QIULIWA_LARK_BOT_ENABLED=true。
        logger.info(
            "飞书双向问答已关闭（QIULIWA_LARK_BOT_ENABLED=false）。"
            "要恢复：设成 true 再重启，或直接 `python -m src.lark` 单独跑机器人；"
            "发通知不受这个开关影响 keyword=lark_bot_disabled"
        )
        return

    try:
        import lark_oapi as lark
    except ImportError as e:
        # pyproject 里声明了 lark-oapi，但 venv 里不一定装了——报一句能照着做的，
        # 而不是让后台线程静默死掉（"飞书里问了没人回"是最难排查的一类问题）
        logger.warning(
            "飞书双向机器人未启动：没装 lark-oapi（%s）。"
            "装法：uv pip install -e . 。只发通知不需要它——通知走的是 urllib",
            e,
        )
        return

    # 加锁放在 import 之后：这一层只是"别起第二个"，SDK 都没装就不该占着锁不放
    guard = _acquire_single_instance()
    if guard is None:
        logger.error(
            "已经有一个飞书机器人在跑了（本机 %d 端口被占），这次不再起第二个长连接——"
            "两个连接同时接消息，会让你收到的回复可能来自旧进程（改了代码却像没生效，"
            "就是这么来的），而且事件落到哪一边是不确定的。"
            "要换新版：先停掉那个进程再起这个",
            _INSTANCE_LOCK_PORT,
        )
        return
    _INSTANCE_GUARD.append(guard)

    settings = get_settings()
    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(_on_message)
        # 只订阅"收到消息"一个事件，其它事件（消息已读回执、表情回复、撤回）
        # 会被 SDK 报成 `processor not found` 的 ERROR——那是噪音，不是故障，
        # 但它会刷屏并把真正的问题淹掉。回执我们不需要，注册一个空处理器吃掉它。
        .register_p2_im_message_message_read_v1(lambda _: None)
        .build()
    )

    if settings.lark_mode == "ws":
        client = lark.ws.Client(
            settings.lark_app_id,
            settings.lark_app_secret,
            event_handler=handler,
            log_level=lark.LogLevel.INFO,
        )
        logger.info("飞书机器人以长连接方式启动")
        if acquired is not None:
            # **报信放在这里**（不是拿到锁就报）：调用方拿它决定要不要打"已启动"。
            # 放在分支外面的话，http 模式那条"未实现"的路径也会报成启动成功——
            # 而且它返回时锁还占着，同进程此后任何一次 `start()` 都会被
            # 「已经有一个在跑了」挡住，而那个"它"就是它自己。
            acquired.set()
        try:
            client.start()
        except Exception:
            # 后台线程里的异常必须自己记下来，没人会替它记
            logger.exception("飞书长连接异常退出")
            # **锁要跟着一起放掉。** 不放的话：机器人已经死了（长连接断了、线程
            # 结束了），锁还占着——下次启动会被"已经有一个在跑了……先停掉那个
            # 进程"挡在门外，而那个进程**根本不存在**，用户只会觉得"怎么都起不来"。
            # 只在这个分支放：正常路径里 `client.start()` 不返回（长连接），
            # 锁就该一直占着，这正是它拦住第二个连接的方式。
            _release_single_instance(guard)
    else:
        logger.warning("lark_mode=http 需要自己把事件回调接到 FastAPI 路由上，当前未实现")
        # 这条路**什么都没起**：锁要还回去，否则同进程里再也起不了机器人
        # （下一次 `start()` 会被"已经有一个在跑了"挡住，而那个"它"就是它自己）。
        _release_single_instance(guard)


def main() -> int:
    """只跑机器人，不起网页服务：`python -m src.lark`。

    什么时候用它：只要飞书通道、或者想把机器人单独放进 supervisor / 计划任务里常驻。
    网页服务（`run.py`）启动时也会拉起同一个 `start()`，两条路不冲突——但**别同时起两份**，
    两个长连接会让事件落到哪一边变得不确定。
    """
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s %(message)s",
        stream=sys.stdout,
    )
    if not is_configured():
        print(
            "没有配置飞书应用凭证：需要在 .env 里填 QIULIWA_LARK_APP_ID 和 QIULIWA_LARK_APP_SECRET",
            file=sys.stderr,
        )
        return 1
    print("飞书机器人启动中（Ctrl+C 退出）…")
    # force：命令行显式启动，不该被"默认关"那个开关挡下（见 start 的说明）
    #
    # `acquired` 是"到底起没起来"的唯一判据。锁被占、没装 lark-oapi 时 `start()`
    # 会**立刻返回**，进程随即退出——以前这里照样打了「启动中…」、退出码还是 0，
    # 放进 supervisor 就是"反复起来又秒退、退出码还是成功"，没有一处说明原因，
    # 用户只能猜。网页那边已经这么做了（`web.py::start_lark_bot` 也在等这个事件）。
    acquired = threading.Event()
    start(force=True, acquired=acquired)
    if not acquired.wait(2.0):
        print(
            "飞书机器人没有起来：原因见上面的日志（多半是本机已经有一个在跑，"
            "或者没装 lark-oapi）。这个进程不会再做任何事，现在退出。",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
