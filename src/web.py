"""网页入口：FastAPI + SSE。

SSE 事件用到底，是为了让用户**看到系统在做什么**：解析中 → 命中哪张卡片 → 分区是多少 →
生成第几版 SQL → 护栏拦了什么 → 出图。这把黑盒变成了透明盒，也是用户建立信任的方式。

取数在主线程外跑（LLM 调用是阻塞的），事件通过队列回灌给 SSE 生成器。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from queue import Empty, Queue

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src import agent, chart, multitable, pipeline
from src.catalog import KnowledgeBaseError, MetricCatalog, QueryMode
from src.config import OUTPUT_DIR, STATIC_DIR, get_settings
from src.conversation import Conversation
from src.datasource import FixtureDataSource, build_datasource
from src.export import write_csv
from src.history import SqliteConversationStore
from src.kb import KnowledgeBase
from src.llm import public_error_text
from src.models import QueryConditions
from src.query_compile import filter_columns

logger = logging.getLogger(__name__)


def start_lark_bot() -> threading.Thread | None:
    """把飞书双向机器人放到后台线程里起。

    为什么是后台线程：长连接是阻塞的（`client.start()` 不返回），而它必须和网页
    服务共处一个进程——分两个进程部署就多一套配置和一套依赖。

    起不来不算错：没配凭证、没装 lark-oapi、连不上，都只影响飞书通道本身，
    HTTP 照常服务。这也是以前这里最大的问题——**没人调用它**，于是"双向通道
    已经好了"只存在于文档里。
    """
    from src import lark

    if not lark.is_configured():
        logger.info("未配置飞书应用凭证，跳过双向机器人 keyword=lark_bot_skipped")
        return None
    if not lark.bot_enabled():
        # 判据要在这里问一遍，不能只让线程里的 start() 自己退出：那样这句话会先打出去
        # （"已交给后台线程"），而线程立刻就结束了——排障表恰恰让人看这个关键字，
        # 日志说启动了、其实没有，是最坏的一种误导。
        logger.info(
            "飞书双向问答已关闭（QIULIWA_LARK_BOT_ENABLED=false），不拉长连接。"
            "要恢复：设成 true 再重启 keyword=lark_bot_disabled"
        )
        return None
    acquired = threading.Event()
    thread = threading.Thread(
        target=lark.start, kwargs={"acquired": acquired}, name="lark-bot", daemon=True
    )
    thread.start()
    # 等它真的抢到单实例锁再报"已启动"。锁被占（发新版时先起新进程、再停老进程，
    # 这个场景很常见）时线程会立刻退出——那时候还打 lark_bot_started 就是在说谎，
    # 而排障表恰恰让人看这个关键字：查的人会去查凭证和 lark-oapi，方向全错。
    if not acquired.wait(2.0):
        logger.info(
            "飞书双向机器人没起来（多半是本机已有一个在跑，看上一行的 error）"
            " keyword=lark_bot_locked"
        )
        return thread
    logger.info("飞书双向机器人已交给后台线程 keyword=lark_bot_started")
    return thread


def _prune_output() -> None:
    """启动时清一次 `output/` 里的历史 HTML 产物（判据与上限见 `chart.prune_artifacts`）。

    **热的那次清理在 `chart.render_html` 里**（每次写产物后顺手清）：只在启动时扫
    一遍的话，长驻进程两次重启之间 `output_keep` 完全不生效。这里再扫一次是为了
    让"重启之后立刻是干净的"，也兜住"产物是别的进程写的"这种情况。

    任何异常都只告警、绝不抛出：这是服务启动路径，抛出去整个服务就起不来，
    而"清不掉垃圾"远没有"起不来"严重。
    """
    try:
        chart.prune_artifacts(OUTPUT_DIR)
        chart.prune_artifacts(OUTPUT_DIR, suffix=".csv")
    except Exception as e:  # noqa: BLE001 - 启动路径绝不能因清理失败而起不来
        logger.warning("清理 output 产物时出错（已忽略，不影响启动）：%s", e)


@asynccontextmanager
async def lifespan(_: FastAPI):
    """启动时把**能点开**的地址写进日志。

    uvicorn 自己那行 "Uvicorn running on http://0.0.0.0:18050" 里的 0.0.0.0
    是监听地址，不是访问地址——照它去浏览器会打不开（真踩过）。
    """
    settings = get_settings()
    # 端口以实际监听为准：run.py --port 会覆盖配置，而 get_settings 是带缓存的，
    # 这里读它拿到的还是 .env 里的默认值，日志就会指错端口
    port = int(os.environ.get("QIULIWA_ACTUAL_PORT") or settings.port)
    url = f"http://127.0.0.1:{port}/"
    # 只记日志、不再 print——run.py 已经打过一行更好看的地址了，
    # 这里再来一次会变成两条一模一样的"浏览器打开"。这行留着是因为
    # 直接 `uvicorn src.web:app` 起服务时它才是唯一的地址来源。
    logger.info(
        "qiuliwa 已启动 url=%s 数据源=%s keyword=service_started",
        url,
        settings.datasource,
    )
    # 顺手清一次历史产物；失败只告警，不影响启动（见 _prune_output 的说明）
    _prune_output()
    # 飞书双向问答：配了凭证就跟着服务一起起（后台线程，阻塞的是它自己）
    start_lark_bot()
    yield


app = FastAPI(
    title="qiuliwa",
    description="自助取数：自然语言 → SQL → 图表",
    lifespan=lifespan,
    # 关掉自动文档。它把全部接口形状、请求模型、字段约束无条件公开，
    # 而这是个查经营数据的内网服务——没有任何理由让未授权的人先拿到这张地图。
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

_kb: KnowledgeBase | None = None
_kb_lock = threading.Lock()
_datasource = build_datasource()
# 历史落 SQLite：重启不丢，且用户能自己拿 SQL 去看
_conversations = SqliteConversationStore(get_settings().data_dir / "history.db")

STATIC_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
# `/output` **不能用 mount**：`app.mount` 不参与 FastAPI 的依赖解析，`require_token`
# 挂不到它上面——于是配了令牌也照样能匿名取回，而这里放的正是完整 SQL 原文、
# 真实经营数字和口径说明（产品设计上这些链接还就是拿去分享的）。
# 改成带鉴权的路由，见文件末尾的 `output_artifact`。


# 本机来源。未配置令牌时只放行这些 host——服务默认绑 127.0.0.1，但如果有人手动
# 绑了 0.0.0.0 又忘了配令牌，这个判断就是最后一道闸。
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}

# 同时在跑的提问上限。每次提问都是**真金白银**（LLM 调用 + MaxCompute 扫描量，
# 单轮预算 300 秒），而工作线程是有限的（默认线程池 min(32, cpu+4)）。
# 没有这道闸时，一个持令牌的人脚本化并发打进来，后面的人只会看到流开在那里、
# 一直转圈——既不知道自己排在第几，也不知道还要等多久。
#
# 超限**直接拒绝**（429）而不是排队：排队意味着"用户以为在跑"，而它其实还没开始。
# **要跟着线程池走。** 默认 executor 是 `min(32, cpu+4)`，而写死的 8 只在 cpu=4
# 的机器上恰好相等——cpu=1/2/3 的容器上 executor 只有 5/6/7，第 6~8 个请求会
# **先拿到槽位（HTTP 200、SSE 已经开流）再在 executor 队列里排队**：用户看到的是
# "页面在转、一条进度都没有"，正是这道闸想避免的那种体验。
#
# 上限仍是 8（那是**成本**约束，不随大机器放开），下限 2（至少能同时跑两个）。
# `or 4` 与 asyncio 默认 executor 的 `or 1` 对不齐：cpu_count() 返回 None 时
# 两边算出来是 4 和 1，闸放到 8 而 executor 只有 5，第 6~8 个请求会"先 200 开流、
# 再在 executor 排队"——正是这段注释想消除的那种体验。跟 executor 用同一个基数。
_MAX_CONCURRENT_ASKS = max(2, min(8, (os.cpu_count() or 1) + 4))
_ask_slots = threading.Semaphore(_MAX_CONCURRENT_ASKS)
_owner_slots: dict[str, int] = {}
_owner_slots_lock = threading.Lock()
_MAX_CONCURRENT_PER_OWNER = 2


def _release_ask(owner_id: str) -> None:
    with _owner_slots_lock:
        left = _owner_slots[owner_id] - 1
        if left:
            _owner_slots[owner_id] = left
        else:
            del _owner_slots[owner_id]
    _ask_slots.release()


def require_token(request: Request, response: Response) -> str:
    """统一鉴权闸：凡是会泄露数据或产生副作用的接口都挂它。

    默认安全——**没配置令牌 ≠ 不设防**：
      - `QIULIWA_API_TOKEN` 非空：要求请求头 `X-QIULIWA-Token` 与之相等
        （`?token=` 查询参数作为手测兜底）。比密钥用 `hmac.compare_digest`，
        不用 `==`，避免短路比较的时序差。不等 → 401。
      - `QIULIWA_API_TOKEN` 为空：只放行本机来源（`request.client.host`）；
        其它来源 → 403，并告诉对方"要开放先把令牌设上"。

    用 `dependencies=[Depends(require_token)]` 挂在路由上——它在**进入**处理函数
    之前就跑完，所以 `/api/ask` 的 SSE 生成器不会因为鉴权失败而被污染半截。
    """
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Cookie, X-QIULIWA-Token"
    settings = get_settings()
    token = settings.api_token
    personal_tokens = getattr(settings, "api_tokens", {})
    if token or personal_tokens:
        supplied = (
            request.headers.get("X-QIULIWA-Token")
            # Cookie 是给**浏览器直接打开产物页**用的：`<a href="/output/x.html">`
            # 开新标签不会带自定义请求头，只认头的话那个页面必然 401。
            # 前端在设置令牌时同步写一份（同源、SameSite=Lax）。
            # **要 percent-decode**：前端写 cookie 时做了 `encodeURIComponent`
            # （令牌里可能有 `;` / `,` 这类会破坏 cookie 语法的字符），而 Starlette
            # 读 cookie 是原样给的，不解码的话含 `+` `/` `=` 的令牌永远对不上——
            # 表现是"设了令牌之后产物页一直 401"，而首页正常。对不含转义的令牌，
            # `unquote` 是恒等，两种写法都认。
            or urllib.parse.unquote(request.cookies.get("qiuliwa_token") or "")
            or request.query_params.get("token")
            or ""
        )
        # 先编码成 bytes 再比：`compare_digest` 对 str 只接受 ASCII，令牌含非 ASCII
        # 时会抛 TypeError——那会在请求里炸，而不是干脆地回 401。
        identities = [("local", token)] if token else []
        identities += [(f"user:{name}", value) for name, value in personal_tokens.items()]
        for owner_id, expected in identities:
            if hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
                return owner_id
        raise HTTPException(
            status_code=401,
            detail=(
                "无访问权限：请带上请求头 X-QIULIWA-Token 再试"
                "（手工测试也可用 URL 查询参数 ?token=…）。"
                "请使用管理员分配的个人访问令牌。"
            ),
        )
    host = request.client.host if request.client else None
    if host not in _LOCAL_HOSTS:
        raise HTTPException(
            status_code=403,
            detail=(
                "本服务未配置访问令牌（QIULIWA_API_TOKEN），当前只接受本机访问。"
                "要把服务开放给他人，请先设置 QIULIWA_API_TOKEN 后重启。"
            ),
        )
    return "local"


def _output_scope(owner_id: str) -> str:
    return "" if owner_id == "local" else hashlib.sha256(owner_id.encode("utf-8")).hexdigest()[:32]


class AskRequest(BaseModel):
    # 长度上限：问题会进 LLM 上下文、进会话库、进侧边栏标题、进飞书通知卡片。
    # 不设上限时，200 万字符的问题会被原样受理（实测），一次就能把通知卡片撑爆。
    question: str = Field(min_length=1, max_length=2000)
    # 带上它就能接着上一轮问（"近7天呢"）；不带就是新会话。
    # 长度上限：它进 SQLite 主键、进会话锁表、原样回灌进 SSE 和前端 DOM——
    # 与 `question` 是同一类约束，之前只给了 question。
    conversation_id: str | None = Field(default=None, max_length=64)
    query_mode: QueryMode = "knowledge"
    conditions: QueryConditions | None = None


def _query_kb(query_mode: QueryMode) -> MetricCatalog:
    if query_mode == "ossie":
        from src.ossie import get_ossie_kb

        return get_ossie_kb()
    if query_mode == "mcs":
        from src.mcs import get_mcs_catalog

        return get_mcs_catalog()
    global _kb
    with _kb_lock:
        if _kb is None:
            _kb = KnowledgeBase()
        return _kb


def _stored_query_mode(meta: dict | None, intent_mode: str = "") -> QueryMode:
    """从历史记录判断会话模式。

    模式优先看 `meta.query_mode`；`meta_json` 是可选的补列，老库补列被拒时
    整列不存在，模式会丢——所以写入时同时存进必填的 `intent_json`，这里兜底。
    两边都没有（模式功能之前的旧会话）才是 knowledge。
    """
    mode = (meta or {}).get("query_mode") or intent_mode
    return mode if mode in ("ossie", "mcs") else "knowledge"


def _turn_query_mode(turn) -> QueryMode:
    """进程内已加载轮次的模式（`Turn.meta` 或 `Intent.query_mode`）。"""
    intent_mode = getattr(getattr(turn, "intent", None), "query_mode", "")
    return _stored_query_mode(getattr(turn, "meta", None), intent_mode)


def _history_query_mode(messages: list[dict]) -> QueryMode:
    """从历史接口的扁平消息里取最后一轮的模式。"""
    if not messages:
        return "knowledge"
    last = messages[-1]
    return _stored_query_mode(last.get("meta"), last.get("query_mode") or "")


_MODE_CONFLICT = "查询模式与历史会话不同，请新建查询后切换模式。"


def _result_payload(
    result: agent.loop.AgentResult, conversation_id: str = "", *, output_scope: str = ""
) -> dict:
    """agent 的结果。取数那条路会在 raw 里带上 PipelineResult，图表和口径都从它取。

    `conversation_id` 由调用方传进来：查知识库那条路（raw 不是 PipelineResult）没有
    取数结果可依，以前这里给的是空串，于是前端**串不起会话**——用户接着问"近7天呢"
    会开一个新会话，历史里留一堆孤儿。多轮追问是这工具的卖点，这条路径每次都会踩。
    """
    metric = result.raw if isinstance(result.raw, pipeline.PipelineResult) else None
    # 归因轮次没有"这一条回答的那条 SQL"——那几条都在 `queries` 对账区里。
    # 这里给最后一条切片的 SQL 会被读成"整份报告的依据就是它"，而落库那份
    # （`agent.py`）已经不给了；同一份东西两处不一样比两处都不给更糟。
    # 用 `attribution`（"这一条出自归因分支"）而不是 `data_only`：后者只在成功的
    # 切片上为真，失败的切片也是归因轮的一部分——拿它判的话，一条**被拒的试探 SQL**
    # 会被当成"实际执行的 SQL"展示（准确的那条在对账区里）。
    single_sql = metric.sql if metric and not metric.attribution else ""
    payload: dict = {
        "type": "result",
        "ok": result.ok,
        "message": result.message,
        "sql": single_sql,
        "conversation_id": (metric.conversation_id if metric else "") or conversation_id,
        "is_followup": metric.is_followup if metric else False,
        "tools_used": result.tool_calls,
        # 每一步的中间产物。前端拿它渲染「工具调用集合」那个可折叠区块——
        # 用户能看到系统在做什么，这是把黑盒变透明盒的地方
        "steps": result.steps,
    }
    if metric is None:
        # 查知识库这类回答：只有文本，没有图表和数据集
        return payload
    result = metric
    if result.conditions is not None:
        payload["query_conditions"] = result.conditions.model_dump()
    if result.card:
        # **用 `MetricCard.archive` 那一份投影，不再手写一遍。**
        # 手写两份必然漂移——实测已经漂了（archive 有 `metric` 无 `table`，
        # 这里反过来有 `table` 无 `metric`），而 `models.py` 那段注释的承诺
        # 正是"放在一处，加字段时不会只加到一个通道上"。
        #
        # 多带一个 `table`：飞书的分享卡片读的是它（`MetricCard.archive` 里只有
        # 表名清单 `tables`，而多表指标的 `source_table` 恒为空串——只给 tables
        # 的话那份代码要改；给 table 是零成本的兼容）。
        payload["metric"] = {
            **result.card.archive,
            "table": result.card.source_table,
            # 口径版本：与历史轮次一起留档，前端「按原日期重查」时核对
            # 口径有没有变过。
            "caliber": result.card.caliber,
        }
    if result.resolved_time:
        # 实际统计日期（「昨天」被解析成的具体日期；区间轮是完整区间）：
        # 历史重查的两个动作「按原日期重查 / 按今天更新」都靠它。
        payload["resolved_time"] = result.resolved_time
    if result.result and not result.attribution:
        # 归因轮次不给数据表：那只是**最后一条切片**的行，标题却写着「数据（N 行）」，
        # 看着像这份报告的依据。凭据在 `queries` 对账区（每条都有 SQL + 类型）。
        # 落库那份也没有数据表，两处保持一致。
        payload["data"] = {
            "columns": result.result.columns,
            "rows": result.result.rows[:500],
            "row_count": result.result.row_count,
            "table": result.result.table,
            "partition": result.result.partition,
            "partition_note": result.partition_note,
        }
    if result.queries:
        # 归因时每次真实执行的查询（类型 | 内容 | 影响）。
        # 数值本身由模型写在正文里，这一块是**凭据**：用户要能看清每条查的是什么、
        # SQL 有没有被改动过口径。以前这些信息只以纯文本进 SSE，类型在前端被丢掉，
        # 而「影响」这一列全仓没有来源。
        payload["queries"] = [record.model_dump() for record in result.queries]
    if result.option:
        payload["option"] = result.option
    if result.html_path:
        prefix = f"/output/{output_scope}" if output_scope else "/output"
        payload["html_url"] = f"{prefix}/{result.html_path.name}"
    return payload


@app.get("/api/health")
async def health() -> dict:
    """存活探针。

    **只回 ok**：以前连指标名清单和表数量一起回，而这个接口不需要认证——
    局域网上任何人都能拿到"这家公司在算哪些经营指标"。诊断信息走日志。
    """
    return {"ok": True}


@app.post("/api/ask", dependencies=[Depends(require_token)])
async def ask(req: AskRequest, request: Request, owner_id: str = Depends(require_token)) -> StreamingResponse:
    """旧入口：默认也走受限参数编译；`QIULIWA_LEGACY_SQL=1` 回退一个 release。

    `getattr` 是给测试替身的：大量测试把 `web.get_settings` 换成没有这个字段的
    `SimpleNamespace`，缺少它时按"不启用旧路径"处理。
    """
    return await _ask(
        req, request, owner_id=owner_id,
        structured=not getattr(get_settings(), "legacy_sql", False),
    )


@app.post("/api/query", dependencies=[Depends(require_token)])
async def query(
    req: AskRequest, request: Request, owner_id: str = Depends(require_token),
) -> StreamingResponse:
    """页面主入口：各模式共用受限参数编译，**不受** `QIULIWA_LEGACY_SQL` 影响。"""
    return await _ask(req, request, owner_id=owner_id, structured=True)


async def _ask(
    req: AskRequest, request: Request, *, owner_id: str, structured: bool = False,
) -> StreamingResponse:
    if req.conversation_id:
        meta = await asyncio.to_thread(_conversations.meta, req.conversation_id, owner_id=owner_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="会话不存在或无访问权限")
        latest = await asyncio.to_thread(
            _conversations.messages, req.conversation_id, 1, owner_id=owner_id,
        )
        # 还没有任何一轮的会话不锁定模式：首轮失败（如模型配置缺失）也会落一条空会话，
        # 若按默认 knowledge 判，Ossie 模式下重试会被自己的 409 挡住。
        if latest and _history_query_mode(latest) != req.query_mode:
            raise HTTPException(status_code=409, detail=_MODE_CONFLICT)
    # 并发闸放在**开流之前**：超限时给一个干脆的 429，而不是先 200 开流、
    # 再让用户对着一个永远不动的页面等下去。
    if not _ask_slots.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail=f"同时进行的取数已经有 {_MAX_CONCURRENT_ASKS} 个，请过一会儿再试",
            headers={"Retry-After": "5"},
        )
    with _owner_slots_lock:
        if _owner_slots.get(owner_id, 0) >= _MAX_CONCURRENT_PER_OWNER:
            _ask_slots.release()
            raise HTTPException(
                status_code=429, detail="你的账号已有两个问题正在查询，请完成后再试。",
                headers={"Retry-After": "5"},
            )
        _owner_slots[owner_id] = _owner_slots.get(owner_id, 0) + 1
    # **槽位拿到之后的所有事都在 try 里**：这几行现在都不会抛，但将来谁把
    # `get_or_create` 之类挪上来，一次异常就永久少一个槽位——攒够 8 次之后
    # 服务对新请求全部 429，只能重启。
    try:
        return _start_ask(
            req, request, conversation_id=req.conversation_id or Conversation().id, owner_id=owner_id,
            **({"structured": True} if structured else {}),
        )
    except BaseException:
        _release_ask(owner_id)
        raise


def _start_ask(
    req: AskRequest, request: Request, *, conversation_id: str, owner_id: str = "local",
    structured: bool = False,
) -> StreamingResponse:
    loop = asyncio.get_running_loop()
    queue: Queue = Queue()
    # 客户端断开时置位：后台线程不再继续花钱（LLM 调用 + MaxCompute 扫描量）
    cancel = threading.Event()

    def emit(step: str, message: str) -> None:
        loop.call_soon_threadsafe(
            queue.put_nowait, {"type": "step", "step": step, "message": message}
        )

    def fail(message: str, conversation_id: str = "", history_error: str = "") -> None:
        event = {
            "type": "result", "ok": False, "query_mode": req.query_mode, "message": message,
        }
        # 目录初始化失败发生在 `agent.ask` 之前，那条路没有 PipelineResult 可带
        # conversation_id；补在这里，前端才能把失败终局串回会话、原模式重试。
        if conversation_id:
            event["conversation_id"] = conversation_id
        if history_error:
            event["history_error"] = history_error
        loop.call_soon_threadsafe(queue.put_nowait, event)

    def work() -> None:
        try:
            # 同一个会话串行：并发请求各自读一份、各自写回，后写的会盖掉先写的
            with _conversations.lock_for(conversation_id):
                conversation = _conversations.get_or_create(conversation_id, owner_id=owner_id)
                last = conversation.last_turn()
                if last is not None and _turn_query_mode(last) != req.query_mode:
                    fail(_MODE_CONFLICT, conversation_id)
                    return
                before = len(conversation.turns)
                try:
                    kb = _query_kb(req.query_mode)
                except KnowledgeBaseError as error:
                    # **目录初始化也属于"用户看到的最终答复"**：MCS/Ossie 的本地
                    # 语义包缺失时，它在 `agent.ask` 之前就抛，那一层的统一记轮
                    # 出口根本走不到——会话建了、轮次却是 0，重开历史看不到
                    # "上次为什么没成"。这里补一条与 SSE 终局完全一致的失败轮次，
                    # 并把模式写进必填的 intent，原模式重试不会被 409 挡住。
                    logger.warning("%s 模式无法加载指标：%s", req.query_mode, error)
                    message = public_error_text(error)
                    turn = pipeline.record_turn(
                        conversation,
                        req.question,
                        answer=message,
                        ok=False,
                        metric=None,
                        attribution_turn=False,
                    )
                    if turn is not None:
                        turn.intent.query_mode = req.query_mode
                        turn.meta = {**turn.meta, "query_mode": req.query_mode}
                    save_error_text = ""
                    try:
                        _conversations.save(conversation)
                    except Exception as save_error:  # noqa: BLE001 - 保存失败不吞掉终局
                        logger.warning("会话落库失败（不影响本次结果）：%s", save_error)
                        save_error_text = (
                            "本次结果没能写入历史（会话库不可写），重开会话看不到这一轮。"
                        )
                    fail(message, conversation_id, save_error_text)
                    return
                result = agent.ask(
                    req.question,
                    kb=kb,
                    datasource=_datasource,
                    emit=emit,
                    conversation=conversation,
                    cancel=cancel,
                    output_dir=OUTPUT_DIR / _output_scope(owner_id),
                    # 审计同时记录认证身份和来源地址，便于追溯个人令牌对应的请求。
                    source=f"{owner_id}@{request.client.host if request.client else ''}",
                    **({"conditions": req.conditions} if req.conditions is not None else {}),
                    **({"structured": True} if structured else {}),
                )
                payload = _result_payload(
                    result, conversation_id=conversation_id, output_scope=_output_scope(owner_id)
                )
                payload["query_mode"] = req.query_mode
                if len(conversation.turns) > before:
                    turn = conversation.turns[-1]
                    turn.meta = {**turn.meta, "query_mode": req.query_mode}
                    # **同时写进必填的 intent**：`meta_json` 在老库里可能补不上，
                    # 只写 meta 会让重开的会话被误判成 knowledge，原模式条件复跑
                    # 直接被 409 挡住。intent_json 建表就有，任何可写库都存得下。
                    turn.intent.query_mode = req.query_mode
                metric = result.raw if isinstance(result.raw, pipeline.PipelineResult) else None
                if metric is not None and metric.result is not None and not metric.attribution:
                    try:
                        scope = _output_scope(owner_id)
                        path = write_csv(metric.result, OUTPUT_DIR / scope)
                        prefix = f"/output/{scope}/" if scope else "/output/"
                        export = {
                            "url": prefix + path.name, "row_count": metric.result.row_count,
                            "truncated": metric.result.truncated,
                        }
                        payload["export"] = export
                        if len(conversation.turns) > before:
                            conversation.turns[-1].meta = {**conversation.turns[-1].meta, "export": export}
                    except Exception as error:  # noqa: BLE001 - 导出失败不丢弃取数结果
                        logger.warning("本次 CSV 导出失败：%s", error)
                        payload["export_error"] = "导出文件准备失败，请稍后重试。"
                # 存历史。失败的轮次也存——用户回来能看到"上次为什么没成"
                try:
                    _conversations.save(conversation)
                except Exception as e:  # noqa: BLE001
                    logger.warning("会话落库失败（不影响本次结果）：%s", e)
                    # **明确降级**：这一轮没进历史，重开会话看不到它。不标记的话
                    # 用户以为历史里还在，下次追问还会以为接得上。
                    payload["history_error"] = (
                        "本次结果没能写入历史（会话库不可写），重开会话看不到这一轮。"
                    )
            loop.call_soon_threadsafe(
                queue.put_nowait, payload
            )
        except KnowledgeBaseError as error:
            logger.warning("%s 模式无法加载指标：%s", req.query_mode, error)
            fail(public_error_text(error))
        except Exception as e:
            logger.exception("取数失败")
            # **这句话也要过一遍净化**：链路上其它地方都做了（`loop` / 取数工具），
            # 唯独这层兜底没有——而它捕的是漏网异常，可能是 pyodps/驱动抛的，
            # 正文里带内网 endpoint、project、SQL 片段。完整堆栈进服务端日志，
            # 给用户的那句只留净化后的摘要。
            fail(f"系统出错：{public_error_text(e)}")
        finally:
            # 槽位在这里还（不是 ask 里）：提问真正结束才释放，否则"线程池里排着队"
            # 的那几个请求会一起挤进闸门，闸就没意义了
            _release_ask(owner_id)
            loop.call_soon_threadsafe(queue.put_nowait, None)

    # 提交给线程池。**这里不再自己释放槽位**：`work` 的 finally 会释放，
    # 而"提交之前就抛"的那些路径由调用方（`ask` 的 try）兜——两处都释放会多还一个，
    # 闸门越跑越松。
    asyncio.get_running_loop().run_in_executor(None, work)

    async def events():
        last_beat = time.monotonic()
        try:
            while True:
                # 用户关了标签页就停下——不然一次已经没人看的查询还会把
                # LLM 调用和扫描量跑完
                if await request.is_disconnected():
                    cancel.set()
                    break
                try:
                    item = queue.get_nowait()
                except Empty:
                    # 心跳：一次取数几十秒到几分钟，中间可能一句话都没有，
                    # 而 nginx 默认 proxy_read_timeout 60s——没有心跳的话，
                    # 长查询会被中间层掐断，用户看到半截回复、还以为查完了。
                    # SSE 注释行（`: ` 开头）不会被前端当事件，只是保活。
                    if time.monotonic() - last_beat >= 15:
                        last_beat = time.monotonic()
                        yield ": keep-alive\n\n"
                    await asyncio.sleep(0.05)
                    continue
                if item is None:
                    break
                yield f"data: {json.dumps(item, ensure_ascii=False, default=str)}\n\n"
        finally:
            # 客户端断开时 Starlette 会直接取消这个生成器，`is_disconnected()`
            # 不一定轮得到执行——所以退出路径上统一置位一次，两种情况都覆盖。
            # 正常结束时后台线程也已经收工，置位是无害的。
            cancel.set()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/api/catalog", dependencies=[Depends(require_token)])
async def catalog(query_mode: QueryMode = "knowledge") -> dict:
    """首页要用的东西：有什么指标、有哪些表。

    空状态首页最忌讳一片白——把"这里能干什么"直接摆出来，用户点一下就问了。

    这是**鉴权后才能看**的内容：它会一次性抖出全部指标名 + 口径 + 来源表 + 全表
    清单，正是 `/api/health` 当初因为"泄露指标名"被收紧掉的那类信息、而且更全。
    所以它必须挂在 `require_token` 后面，不能像以前那样无条件返回。

    这里不再返回 `project`（`MC_PROJECT`）：那是内部工程名，对首页渲染没有用处，
    却和"这家公司在算哪些经营指标"一样属于不该无条件外泄的基建信息。前端
    `loadCatalog()` 只读 `metrics`，删掉它不影响页面。
    """
    try:
        knowledge = await asyncio.to_thread(lambda: _query_kb(query_mode).snapshot())
    except (KnowledgeBaseError, OSError) as error:
        raise HTTPException(status_code=503, detail=public_error_text(error)) from error
    metrics = []
    for card in knowledge.cards:
        label = card.aliases[0] if card.aliases else card.metric
        product = multitable.product_capability(card, knowledge)
        filter_options = [] if card.is_multi_table else [
            {"name": column.name, "label": column.comment or column.name, "type": column.type}
            for column in filter_columns(card, knowledge.table(card.source_table)).values()
        ]
        if product.enabled:
            label_text = next(
                (column.desc or column.name for column in card.entity_columns
                 if column.name == multitable.PRODUCT_DIMENSION),
                multitable.PRODUCT_DIMENSION,
            )
            filter_options = [
                {
                    "name": multitable.PRODUCT_DIMENSION,
                    "label": label_text,
                    "type": "string",
                }
            ]
        metrics.append(
            {
                "name": card.qualified,
                "label": label,
                "metric": card.metric,
                "definition": card.definition,
                "source_table": card.source_table,
                "dimensions": [column.desc or column.name for column in card.entity_columns],
                # 目录与实际查询共用同一份能力判定：多表只把**分组路径可用**的
                # 产品维度列进维度控件，明细关联卡（分组被限）不露出不可用的选项。
                "dimension_options": (
                    [
                        {"name": column.name, "label": column.desc or column.name}
                        for column in card.entity_columns
                    ]
                    if not card.is_multi_table or product.group_enabled
                    else []
                ),
                "multi_table": card.is_multi_table,
                "filter_options": filter_options,
                # 编辑器按能力限制粒度与操作符：粒度按卡片真实支持能力收窄
                # （只支持逐日就只给天，产品卡分组不可用时也不展示周/月），
                # 汇总筛选/排序/Top N 不支持，产品筛选只接受等值与 in。
                "time_grains": multitable.catalog_time_grains(card, knowledge),
                "filter_ops": ["=", "in"] if product.enabled else None,
                "allow_having": not card.is_multi_table,
                "refresh": card.refresh,
                "owner": card.owner,
                "example_date": _datasource.sample_date(card.tables) if isinstance(
                    _datasource, FixtureDataSource
                ) else "昨天",
            }
        )
    tables = [
        {"name": schema.bare_name, "comment": schema.comment, "columns": len(schema.columns)}
        for schema in sorted(knowledge.schema.values(), key=lambda s: s.bare_name)
    ]
    settings = get_settings()
    return {
        "query_mode": query_mode,
        "datasource": settings.datasource,
        "metrics": metrics,
        "tables": tables,
        "table_count": len(tables),
        "query_ready": bool(
            getattr(settings, "llm_api_key", "") and getattr(settings, "model_sql", "")
        ),
    }


@app.get("/api/me")
def current_identity(owner_id: str = Depends(require_token)) -> dict:
    return {"id": owner_id}


# 定义成**同步**函数：这三个都要拿 SQLite 的锁，而 `save()` 可能正持有它
# （它内部还要等 SQLite 写锁）。写成 `async def` 的话这段同步等待会**阻塞事件
# 循环**——所有 SSE 心跳停摆、所有请求排队，最长能到 30 秒（connect 的 timeout），
# 而中间层的 proxy_read_timeout 默认 60 秒，心跳一停就有被掐断的危险。
# FastAPI 会把同步路由自动丢进线程池，这里什么都不用做。
@app.get("/api/conversations", dependencies=[Depends(require_token)])
def list_conversations(
    limit: int = Query(50, ge=1, le=200), owner_id: str = Depends(require_token)
) -> dict:
    """左侧历史列表。

    `limit` 有上下界：以前传负数等于不限量（SQLite 的 `LIMIT -1`），
    一次请求就能把整库会话拉回去。
    """
    return {
        "items": [
            {
                "id": m.id,
                "title": m.title,
                "updated_at": m.updated_at,
                "updated_at_text": m.updated_at_text,
                "turn_count": m.turn_count,
            }
            for m in _conversations.list_recent(limit, owner_id=owner_id)
        ]
    }


@app.get("/api/conversations/{conversation_id}", dependencies=[Depends(require_token)])
def get_conversation(conversation_id: str, owner_id: str = Depends(require_token)) -> dict:
    """打开一个旧对话：返回它的全部轮次，前端直接渲染。

    意图槽位也在库里，所以接着这个会话继续问时，多轮继承照常工作。
    """
    # 直接按 id 查，不要"从最近 200 条里找"：更早的会话会被判成不存在，
    # 而它的数据还在库里——前端点旧会话什么都不发生，用户以为数据丢了
    meta = _conversations.meta(conversation_id, owner_id=owner_id)
    if meta is None:
        return {"found": False, "id": conversation_id, "title": "", "messages": []}
    messages = _conversations.messages(conversation_id, owner_id=owner_id)
    return {
        "found": True,
        "id": conversation_id,
        "title": meta.title,
        "query_mode": _history_query_mode(messages),
        "messages": messages,
    }


@app.delete("/api/conversations/{conversation_id}", dependencies=[Depends(require_token)])
def delete_conversation(conversation_id: str, owner_id: str = Depends(require_token)) -> dict:
    """删除一个会话。

    这是**破坏性**操作：以前它无鉴权，局域网上任何人能删任何人的历史。现在挂在
    `require_token` 后面——未配令牌时至少只对本机开放。
    """
    deleted = _conversations.delete(conversation_id, owner_id=owner_id)
    return {"deleted": deleted, "id": conversation_id}


@app.get("/output/{name}", dependencies=[Depends(require_token)])
@app.get("/output/{scope}/{name}", dependencies=[Depends(require_token)])
async def output_artifact(
    name: str, scope: str = "", owner_id: str = Depends(require_token)
) -> FileResponse:
    """取数产物的独立页（图表 HTML）。

    **这里装的是最该保护的东西**：完整 SQL 原文（含工程名、表名、过滤条件）、
    数据表、口径与来源说明。以前它挂在 `StaticFiles` 上是裸的——配没配令牌都能
    匿名取回，而产品设计上这些链接本来就是拿去分享的（前端那个「独立页」按钮）。
    """
    if scope != _output_scope(owner_id):
        raise HTTPException(status_code=404, detail="产物不存在或无访问权限")
    directory = (OUTPUT_DIR / scope).resolve()
    target = (directory / name).resolve()
    # 路径穿越（`%2e%2e%2f` 之类）用 resolve 之后判前缀挡掉，符号链接一并覆盖——
    # `StaticFiles` 内部也是这么做的。另外 `{name}` 这个路径参数本身不匹配 `/`，
    # 带斜杠的请求根本到不了这里，两层是叠加的。
    if (
        not directory.is_relative_to(OUTPUT_DIR.resolve())
        or not target.is_relative_to(directory)
        or not target.is_file()
        or target.suffix not in {".html", ".csv"}
    ):
        raise HTTPException(status_code=404, detail="产物不存在，或已被保留策略清理")
    return FileResponse(
        target, media_type="text/csv; charset=utf-8" if target.suffix == ".csv" else "text/html",
        filename=target.name if target.suffix == ".csv" else None,
        headers={"Cache-Control": "private, no-store", "Vary": "Cookie, X-QIULIWA-Token"},
    )


@app.get("/")
async def index():
    """首页。

    `FileResponse` 对不存在的文件是抛异常 → 用户看到 500 加一行英文，
    真因（部署包漏了 static/）只在服务端日志里。这里提前判一下，给一句人话。
    """
    page = STATIC_DIR / "index.html"
    if not page.exists():
        logger.error("static/index.html 不存在（%s），部署包是不是漏了 static/？", STATIC_DIR)
        return PlainTextResponse(
            "前端文件缺失：static/index.html 不在部署包里，请联系维护者", status_code=500
        )
    return FileResponse(page)
