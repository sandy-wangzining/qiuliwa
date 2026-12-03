"""网页层的鉴权闸 + output/ 清理策略。

鉴权这块以前是缺的：`/api/catalog` / `GET|DELETE /api/conversations` / `/api/ask`
全都无条件对外返回——局域网上任何人都能拿到全部指标口径、读别人的会话、甚至删掉它。
这里钉住"默认安全"的姿态：**没配置令牌 ≠ 不设防**。

测试不碰真实数据：`_conversations` 换成临时库（否则 DELETE 会删到真实历史），
`agent.ask` 换成桩（否则 /api/ask 会真去调 LLM），`get_settings` 用 monkeypatch 覆盖。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import chart, web
from src.harness.loop import AgentResult
from src.history import SqliteConversationStore

# 自动 fixture 会把 `web.agent.ask` 换成桩；需要真实入口的用例从这里取原函数。
_REAL_AGENT_ASK = web.agent.ask

# 需要鉴权保护的接口：(方法, 路径)。POST 的 body 在 _hit 里补。
PROTECTED = [
    ("GET", "/api/catalog"),
    ("GET", "/api/conversations"),
    ("GET", "/api/conversations/nope"),
    ("DELETE", "/api/conversations/nope"),
    ("POST", "/api/ask"),
]


@pytest.fixture(autouse=True)
def _safe_world(monkeypatch, tmp_path):
    """隔离副作用：会话库指到 tmp，agent.ask 换成桩。

    桩让 `/api/ask` 拿到 200 就够——绝不去真调 LLM（否则一次测试就是一次真的花钱调用）。
    """
    monkeypatch.setattr(web, "_conversations", SqliteConversationStore(tmp_path / "history.db"))
    monkeypatch.setattr(web, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(web.agent, "ask", lambda *a, **k: AgentResult(ok=False, message="stub"))


def _client(monkeypatch, *, host="127.0.0.1", api_token=""):
    """造一个 TestClient，来源 host 可指定（httpx 支持 client=(host, port)）。"""
    monkeypatch.setattr(
        web,
        "get_settings",
        lambda: SimpleNamespace(
            api_token=api_token,
            datasource="fixture",
            port=18050,
            output_keep=0,  # 万一 lifespan 被触发，也别去动真实的 output/
        ),
    )
    return TestClient(web.app, client=(host, 41000))


def _hit(client, method, url, **kw):
    if method == "POST":
        return client.post(url, json={"question": "昨天各产品的通话收入"}, **kw)
    return client.request(method, url, **kw)


# ---------------------------------------------------------------- 未配令牌：只放行本机


def test_未配令牌时本机全放行(monkeypatch):
    client = _client(monkeypatch, host="127.0.0.1")
    for method, url in PROTECTED:
        r = _hit(client, method, url)
        assert r.status_code == 200, (method, url, r.status_code, r.text[:200])


def test_未配令牌时非本机一律拒绝(monkeypatch):
    client = _client(monkeypatch, host="10.1.2.3")
    for method, url in PROTECTED:
        r = _hit(client, method, url)
        assert r.status_code == 403, (method, url, r.status_code)
        assert "QIULIWA_API_TOKEN" in r.json()["detail"], "要告诉对方怎么开放"


def test_测试默认来源不被当成本机(monkeypatch):
    """TestClient 默认来源是 ("testclient", 50000)——它必须被判成外部。

    这条其实是给"非本机"那条测试兜底：如果哪天有人把 host 判定放宽成
    "包含 localhost 子串"之类，这里会先炸。
    """
    monkeypatch.setattr(
        web, "get_settings",
        lambda: SimpleNamespace(api_token="", datasource="fixture", port=18050, output_keep=0),
    )
    client = TestClient(web.app)  # 默认来源 testclient
    assert client.get("/api/catalog").status_code == 403


# ---------------------------------------------------------------- 配了令牌：认头不认人


def test_配了令牌后要带对头(monkeypatch):
    client = _client(monkeypatch, host="10.1.2.3", api_token="s3cret")

    r = _hit(client, "GET", "/api/catalog")
    assert r.status_code == 401
    assert "X-QIULIWA-Token" in r.json()["detail"], "要告诉对方该带哪个头"

    r = _hit(client, "GET", "/api/catalog", headers={"X-QIULIWA-Token": "wrong"})
    assert r.status_code == 401

    r = _hit(client, "GET", "/api/catalog", headers={"X-QIULIWA-Token": "s3cret"})
    assert r.status_code == 200

    # ?token= 是手测兜底
    r = _hit(client, "GET", "/api/catalog?token=s3cret")
    assert r.status_code == 200


def test_令牌让非本机也能访问(monkeypatch):
    """这就是"安全地开放给全公司"：绑 0.0.0.0 + 配令牌后，外部来源带对令牌即可。"""
    client = _client(monkeypatch, host="203.0.113.9", api_token="s3cret")
    for method, url in PROTECTED:
        r = _hit(client, method, url, headers={"X-QIULIWA-Token": "s3cret"})
        assert r.status_code == 200, (method, url, r.status_code, r.text[:200])


# ---------------------------------------------------------------- health 永远免鉴权


def test_health_永远不需要令牌(monkeypatch):
    for host, token in [("127.0.0.1", ""), ("10.1.2.3", ""), ("10.1.2.3", "s3cret")]:
        client = _client(monkeypatch, host=host, api_token=token)
        r = client.get("/api/health")
        assert r.status_code == 200, (host, token, r.status_code)
        assert r.json() == {"ok": True}, "探针只回 ok，别泄露别的"


# ---------------------------------------------------------------- catalog 不再泄露内部信息


def test_catalog_不再吐出_project(monkeypatch):
    """`project`（MC_PROJECT）是内部工程名——和"在算哪些指标"同属不该外泄的基建信息。"""
    monkeypatch.setenv("MC_PROJECT", "sitindw")
    client = _client(monkeypatch, host="127.0.0.1")
    body = client.get("/api/catalog").json()
    assert "project" not in body
    assert "metrics" in body and "tables" in body, "该给的还是要给"


# ---------------------------------------------------------------- output/ 清理


def _make_html(dirpath, name, mtime):
    p = dirpath / name
    p.write_text("x", encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return p


def test_output_清理只删最老的_html(monkeypatch, tmp_path, caplog):
    out = tmp_path / "output"
    out.mkdir()
    for i in range(5):
        _make_html(out, f"chart_{i}.html", 1000 + i)  # chart_4 最新
    keep = out / "notes.txt"
    keep.write_text("别动我", encoding="utf-8")

    monkeypatch.setattr(web, "OUTPUT_DIR", out)
    monkeypatch.setattr(chart, "get_settings", lambda: SimpleNamespace(output_keep=2))
    caplog.set_level(logging.INFO, logger="src.chart")

    web._prune_output()

    assert sorted(p.name for p in out.glob("*.html")) == ["chart_3.html", "chart_4.html"]
    assert keep.exists(), "非 html 文件一个都不能碰"
    assert "output_pruned" in caplog.text, "要有总数日志，排障要看"


def test_output_keep为零时一个不删(monkeypatch, tmp_path):
    out = tmp_path / "output"
    out.mkdir()
    for i in range(3):
        _make_html(out, f"c{i}.html", 1000 + i)

    monkeypatch.setattr(web, "OUTPUT_DIR", out)
    monkeypatch.setattr(chart, "get_settings", lambda: SimpleNamespace(output_keep=0))

    web._prune_output()

    assert len(list(out.glob("*.html"))) == 3


def test_output_不递归子目录(monkeypatch, tmp_path):
    out = tmp_path / "output"
    sub = out / "archive"
    sub.mkdir(parents=True)
    for i in range(3):
        _make_html(out, f"c{i}.html", 1000 + i)
        _make_html(sub, f"s{i}.html", 1000 + i)

    monkeypatch.setattr(web, "OUTPUT_DIR", out)
    monkeypatch.setattr(chart, "get_settings", lambda: SimpleNamespace(output_keep=1))

    web._prune_output()

    assert len(list(out.glob("*.html"))) == 1, "顶层只留最新一个"
    assert len(list(sub.glob("*.html"))) == 3, "子目录绝不能碰"


def test_output_清理失败不拦启动(monkeypatch, caplog):
    """启动路径抛异常 = 整个服务起不来。清理失败必须被吞掉、只告警。"""

    def boom():
        raise RuntimeError("配置读不出来")

    monkeypatch.setattr(chart, "get_settings", boom)
    caplog.set_level(logging.WARNING, logger="src.web")

    web._prune_output()  # 不抛就是通过

    assert "清理 output 产物时出错" in caplog.text, "静默吞异常也不行，要留一条告警"


# ---------------------------------------------------------------- 产物页（/output）也要鉴权


def _artifact(monkeypatch, tmp_path, content="<html>SQL 原文和经营数字</html>"):
    """把 OUTPUT_DIR 指到 tmp，并塞一个产物文件进去。"""
    out = tmp_path / "output"
    out.mkdir(exist_ok=True)
    (out / "chart_ab12cd34.html").write_text(content, encoding="utf-8")
    monkeypatch.setattr(web, "OUTPUT_DIR", out)
    return out


def test_产物页配了令牌后匿名取不到(monkeypatch, tmp_path):
    """这是这一块最要紧的一条：`/output` 里放的是完整 SQL、真实数字和口径说明。

    以前它挂的是 `app.mount(StaticFiles)`——`mount` 不参与 FastAPI 的依赖解析，
    `require_token` 根本挂不上去，于是**配了令牌也照样能匿名下载**，
    `QIULIWA_API_TOKEN` 给的是一份假的安全感。产品设计上这些链接还是拿去分享的。
    """
    _artifact(monkeypatch, tmp_path)
    client = _client(monkeypatch, host="10.1.2.3", api_token="s3cret")

    assert client.get("/output/chart_ab12cd34.html").status_code == 401

    r = client.get("/output/chart_ab12cd34.html", headers={"X-QIULIWA-Token": "s3cret"})
    assert r.status_code == 200
    assert "SQL 原文和经营数字" in r.text


def test_产物页认_cookie(monkeypatch, tmp_path):
    """浏览器点「独立页」是开新标签，带不上自定义请求头——那条路只能靠 Cookie。

    前端在设置令牌时同步写一份（同源、SameSite=Lax）；这里钉住后端认它。
    """
    _artifact(monkeypatch, tmp_path)
    client = _client(monkeypatch, host="10.1.2.3", api_token="s3cret")
    client.cookies.set("qiuliwa_token", "s3cret")

    assert client.get("/output/chart_ab12cd34.html").status_code == 200


def test_产物页认_转义过的_cookie(monkeypatch, tmp_path):
    """前端写 cookie 时做了 `encodeURIComponent`（令牌里可能有 `;` `,` 这类
    会破坏 cookie 语法的字符），而 Starlette 读 cookie 是原样给的、**不解码**。

    服务端不解码的话，含 `+` `/` `=` 的令牌永远对不上——表现是"设了令牌之后
    产物页一直 401"，而首页（走请求头）一切正常，最难查的那种。
    """
    _artifact(monkeypatch, tmp_path)
    client = _client(monkeypatch, host="10.1.2.3", api_token="a+b/c=d")
    client.cookies.set("qiuliwa_token", "a%2Bb%2Fc%3Dd")  # encodeURIComponent 的结果

    assert client.get("/output/chart_ab12cd34.html").status_code == 200


def test_产物页挡住路径穿越(monkeypatch, tmp_path):
    """`..` 带不出去：解析之后必须还在 output/ 里，否则 404。

    **两组形状要分开看——它们挡在不同层上。**

    带斜杠的那组（`..%2F…`）其实走不到 `is_relative_to`：`{name}` 这个路径参数
    本身不匹配 `/`，请求在**路由层**就 404 了。只测这一组的话，把
    `is_relative_to` 删掉测试照样全绿（实测：817 条一条不红），
    而那个判据是真的在挡东西。

    不带斜杠的那组才验得到我们那行代码——`%5C` 是**反斜杠**，Windows 上同样是
    路径分隔符，而它不含 `/`，所以能一路进到处理器。
    """
    _artifact(monkeypatch, tmp_path)
    (tmp_path / "history.db").write_text("别人的历史对话", encoding="utf-8")
    client = _client(monkeypatch, host="127.0.0.1")

    # 带斜杠：路由层挡的
    for name in ("..%2Fhistory.db", "%2e%2e%2fhistory.db", "..%2f..%2fetc%2fpasswd"):
        assert client.get(f"/output/{name}").status_code == 404, name

    # 不带斜杠：`is_relative_to` 挡的。删掉那个判据时这几条会 200，
    # 并把 output/ 外的文件内容原样吐出来（历史对话里全是真实问题与数字）
    for name in ("..%5Chistory.db", r"..\history.db", "..%5C..%5Chistory.db"):
        r = client.get(f"/output/{name}")
        assert r.status_code == 404, (name, r.status_code)
        assert "别人的历史对话" not in r.text, f"{name} 把 output/ 外的文件读出来了"


def test_自动文档已关闭(monkeypatch):
    """`/docs` 把全部接口形状与请求模型无条件公开——这是个查经营数据的服务，
    没有任何理由让未授权的人先拿到这张地图。"""
    client = _client(monkeypatch, host="127.0.0.1")
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path


def test_并发闸_满了就干脆拒绝(monkeypatch):
    """每次提问都是真金白银 + 有限的工作线程，超限要**直接拒绝**。

    先 200 开流再让人排队是不行的：用户对着一个永远不动的页面等下去，
    既不知道自己排在第几，也不知道还要等多久。
    """
    client = _client(monkeypatch, host="127.0.0.1")
    taken = [web._ask_slots.acquire(blocking=False) for _ in range(web._MAX_CONCURRENT_ASKS)]
    assert all(taken), "测试前要先把闸占满"
    try:
        r = client.post("/api/ask", json={"question": "昨天的通话收入"})
        assert r.status_code == 429, r.text[:200]
        assert "再试" in r.json()["detail"], "要告诉对方怎么办"
    finally:
        for _ in taken:
            web._ask_slots.release()


def test_并发闸_用完了会还回去(monkeypatch):
    """跑完一轮要把槽位还回去，否则跑满 8 次之后服务就再也接不了新提问了。"""
    client = _client(monkeypatch, host="127.0.0.1")
    for _ in range(web._MAX_CONCURRENT_ASKS + 2):  # 超过闸门上限若干次
        r = client.post("/api/ask", json={"question": "昨天的通话收入"})
        assert r.status_code == 200, r.text[:200]


def test_会话_id_有长度上限(monkeypatch):
    """它进 SQLite 主键、进会话锁表、原样回灌进 SSE 与前端 DOM——
    和 `question` 是同一类约束，之前只给了 question 一个上限。"""
    client = _client(monkeypatch, host="127.0.0.1")
    r = client.post("/api/ask", json={"question": "昨天的通话收入", "conversation_id": "x" * 500})
    assert r.status_code == 422, r.text[:200]


def test_访问日志里的令牌值被抹掉():
    """`?token=` 是留给手测的兜底，但它会**原样进访问日志**、浏览器历史和 Referer
    ——被记下来的令牌就不再是秘密了。

    这一层只管日志：请求本身照常处理（要拦的话会连正常登录一起拦掉）。
    """
    import logging

    import run

    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:52341", "GET", "/api/catalog?token=super_secret_value", "1.1", 200),
        None,
    )
    assert run._RedactQueryToken().filter(record) is True

    rendered = record.getMessage()
    assert "super_secret_value" not in rendered, "令牌的值进了日志"
    assert "token=***" in rendered
    assert "127.0.0.1:52341" in rendered, "别把别的字段一起抹了"


def test_没有令牌的访问日志原样保留():
    """反向：不能因为加了个过滤器就把正常日志改样。"""
    import logging

    import run

    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("10.1.2.3:52342", "GET", "/output/chart_ab12.html?x=1&y=2", "1.1", 200),
        None,
    )
    run._RedactQueryToken().filter(record)
    assert record.getMessage() == '10.1.2.3:52342 - "GET /output/chart_ab12.html?x=1&y=2 HTTP/1.1" 200'


def test_api_ask_把交付物完整地送出去(tmp_path, monkeypatch):
    """网页的**全部交付载荷**都在 `_result_payload` 里组装：图表 option、数据表、
    口径卡片、SQL、独立页链接。

    这条测试存在的理由很具体：本文件里那个 `agent.ask` 桩返回 `raw=None`，于是
    `_result_payload` 的 metric 分支**从来没有被执行过**——把整段组装删掉，
    700 多个测试照样全绿，而网页上这些东西会一起消失（变异测试证实过：
    删掉 `payload["data"] = …` 那几行，全套件仍绿）。
    """
    import json

    from src import pipeline
    from src.datasource import FixtureDataSource
    from src.harness.loop import AgentResult
    from src.kb import KnowledgeBase
    from tests.test_pipeline import TODAY, StubLLM

    # 先真跑一次取数（fixture 数据源 + 桩 LLM，不碰网络），拿到一个**带完整产物**的
    # PipelineResult——桩返回 `raw=None` 正是这条链此前不被覆盖的原因。
    real = pipeline.run(
        "昨天的通话收入",
        llm=StubLLM(),
        kb=KnowledgeBase(),
        datasource=FixtureDataSource(),
        today=TODAY,
        output_dir=tmp_path,
    )
    assert real.ok, real.message

    monkeypatch.setattr(
        web.agent, "ask", lambda *a, **k: AgentResult(ok=True, message=real.message, raw=real)
    )
    client = _client(monkeypatch, host="127.0.0.1")

    with client.stream("POST", "/api/ask", json={"question": "昨天的通话收入"}) as response:
        assert response.status_code == 200
        body = "".join(response.iter_text())

    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert events, "SSE 里一个事件都没有"
    payload = next((e for e in events if e.get("type") == "result"), None)
    assert payload is not None, f"没有 result 事件：{[e.get('type') for e in events]}"

    assert payload["ok"] is True, payload.get("message")
    assert payload["sql"], "SQL 是「数字的来历」的一部分"
    assert payload.get("metric", {}).get("definition"), "指标口径卡片"
    assert payload.get("data", {}).get("columns"), "数据表"
    assert payload.get("data", {}).get("rows"), "数据表的行"
    assert payload.get("option", {}).get("series"), "图表配置"
    assert payload.get("html_url", "").startswith("/output/"), "独立页链接"


def test_启动时会拉起飞书机器人和清理产物(monkeypatch):
    """`lifespan` 里的两处接线此前没有任何测试。

    这个项目历史上踩过"函数写好了、没人调用"的坑（README 自己记着 `lark.start()`
    那次），而同一个形状又回到了 `lifespan` 上：把 `start_lark_bot()` 从那里删掉，
    几百个测试照样全绿，服务起来却不会拉长连接——文档说"双向问答已经好了"，
    实际是死的。
    """
    calls: list[str] = []
    monkeypatch.setattr(web, "_prune_output", lambda: calls.append("prune"))
    monkeypatch.setattr(web, "start_lark_bot", lambda: calls.append("lark"))

    # `with TestClient(...)` 才会触发 lifespan（直接 post 不会）
    with TestClient(web.app) as client:
        assert client.get("/api/health").status_code == 200

    assert "prune" in calls, "启动时没清理历史产物"
    assert "lark" in calls, "启动时没尝试拉起飞书机器人"


def test_网页的口径卡片和卡片自己的留档是同一份投影(monkeypatch, tmp_path):
    """`_result_payload` 的 `metric` 段必须覆盖 `MetricCard.archive` 的全部键。

    以前这里是**手写第二份投影**，而手写两份必然漂移——实测已经漂了
    （archive 有 `metric` 无 `table`，payload 反过来）。`models.py` 那段注释的
    承诺正是"放在一处，加字段时不会只加到一个通道上"：加字段时漏掉一边的话，
    前端和飞书会看到不同的口径卡片，而这种差异没有任何报错。
    """
    from src.models import MetricCard
    from src.tools.query_metric import PipelineResult

    card = MetricCard(
        metric="ug_spend", domain="sitin", definition="投放花费",
        source_table="sitindw.dws_ug_level_stat_di", layer="DWS",
        compute={"expression": "sum(spend) AS ug_spend"},
        required_filters=["level = 'account'"],
        upstream="ods_ug_ad_detail_di", refresh="每天 08:00", owner="王某某",
        caveats=["只算 account 层"],
    )
    # `_result_payload` 吃的是 agent 的 `AgentResult`（取数产物挂在它的 `raw` 上）
    from src.harness.loop import AgentResult

    raw = PipelineResult(ok=True, question="昨天的投放花费", message="…", card=card)
    result = AgentResult(ok=True, message="…", raw=raw)

    payload = web._result_payload(result)

    missing = set(card.archive) - set(payload["metric"])
    assert not missing, f"payload 少给了这些键：{sorted(missing)}"
    assert payload["metric"]["table"] == "sitindw.dws_ug_level_stat_di", "飞书读的是 table"
    assert payload["metric"]["definition"] == "投放花费"
    assert payload["metric"]["caveats"] == ["只算 account 层"]


def test_不接受代理转发头改写来源地址(monkeypatch):
    """「没配令牌时只放行本机」这条闸，不能被一个请求头绕过去。

    uvicorn 默认 `proxy_headers=True` + `forwarded_allow_ips="127.0.0.1,::1"`：
    直连对端是本机时（同机 nginx 反代就是这种），它会拿 `X-Forwarded-For` 重写
    `scope["client"]`。而 `require_token` 判"是不是本机来源"正是看它——
    一条 `X-Forwarded-For: 127.0.0.1` 就能匿名读走历史问答、完整 SQL 和经营数字。

    这里拦住 `uvicorn.run` 的参数来钉住接线（不是断言源码里有那行字）：
    光写上不够，得真的传下去。
    """
    import run
    import uvicorn

    captured: dict = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: captured.update(kw))
    # `run.main` 会往环境里写 `QIULIWA_ACTUAL_PORT`（给 `web.lifespan` 记日志用），
    # 不隔离的话这个 `"0"` 会漏给同进程后面的用例。
    monkeypatch.setenv("QIULIWA_ACTUAL_PORT", "0")
    monkeypatch.setattr(run, "load_settings", lambda: type("S", (), {
        "host": "127.0.0.1", "port": 18050, "datasource": "fixture",
    })())

    # **端口传 0**（内核挑一个空闲的）：`run.main` 会先探一次端口，探不到就直接
    # `return 1`、走不到 `uvicorn.run`。写死 18050 的话，本机正跑着服务时这条必红——
    # 而它守的是"别拿 X-Forwarded-For 当本机来源"这条安全防线，**长期红等于防线
    # 悄悄消失**（下次真把它删掉，也没人会注意到）。`--port` 覆盖默认值，探测必过。
    run.main(["--port", "0"])

    assert captured, "没走到 uvicorn.run"
    assert captured.get("proxy_headers") is False, (
        "proxy_headers 没关：同机反代下一条 X-Forwarded-For 就能冒充本机来源"
    )


# ---------------------------------------------------------------- R1 Web 导出失败


def test_web_导出失败也要保留最终记录(monkeypatch, tmp_path):
    """CSV 写失败是发布步骤的问题，不能把已经查到的回答从历史里丢掉。"""
    import json

    from src.conversation import Turn
    from src.models import Intent, QueryResult
    from src.tools.query_metric import PipelineResult

    def answer(question, *, conversation, **kwargs):
        conversation.add(
            Turn(
                question=question,
                intent=Intent(metric="payment_amount"),
                metric="payment_amount",
                metric_name="sitin.payment_amount",
                sql="SELECT 1",
                answer="最终答案：42",
                ok=True,
            )
        )
        metric = PipelineResult(
            ok=True,
            question=question,
            message="最终答案：42",
            sql="SELECT 1",
            result=QueryResult(
                sql="SELECT 1", table="t", partition="pt = '20260925'",
                columns=["payment_amount"], rows=[[42]], row_count=1,
            ),
        )
        return AgentResult(ok=True, message="最终答案：42", raw=metric)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(web.agent, "ask", answer)
    monkeypatch.setattr(web, "write_csv", boom)
    client = _client(monkeypatch, host="127.0.0.1")

    response = client.post("/api/ask", json={"question": "昨天支付金额"})
    assert response.status_code == 200

    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    result_events = [event for event in events if event.get("type") == "result"]
    assert result_events and result_events[-1].get("export_error")
    conversation_id = result_events[-1]["conversation_id"]

    messages = web._conversations.messages(conversation_id, owner_id="local")
    assert len(messages) == 1, "导出失败不能少记一轮"
    assert messages[0]["message"] == "最终答案：42"


# ---------------------------------------------------------------- R1 Web 启动失败
# ---------------------------------------------------------------- R6 老库模式持久化


def _sse_result(response) -> dict:
    events = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    results = [event for event in events if event.get("type") == "result"]
    assert results, f"没有 result 事件：{response.text[:400]}"
    return results[-1]


def test_web_启动失败也要留一条与_SSE_一致的最终记录(monkeypatch):
    """缺 LLM key 时用户已经看到失败终局，历史里不能只有空会话。"""
    from src import agent
    from src.llm import LLMError

    def boom():
        raise LLMError("没有配置 LLM key。复制 .env.example 为 .env 并填 QIULIWA_LLM_API_KEY")

    monkeypatch.setattr(agent, "build_llm", boom)
    monkeypatch.setattr(web.agent, "ask", _REAL_AGENT_ASK)
    client = _client(monkeypatch, host="127.0.0.1")

    response = client.post(
        "/api/query", json={"question": "昨天的支付金额", "query_mode": "knowledge"}
    )
    assert response.status_code == 200
    result = _sse_result(response)

    assert result["ok"] is False
    assert "启动取数失败" in result["message"]
    messages = web._conversations.messages(result["conversation_id"], owner_id="local")
    assert len(messages) == 1, "会话不能只有壳、没有轮次"
    assert messages[0]["message"] == result["message"], "历史必须就是用户看到的那条"
    assert messages[0]["ok"] is False


def test_web_目录初始化失败也要记一条并可原模式重试(monkeypatch):
    """R1：MCS 语义包缺失发生在 `agent.ask` 之前，历史不能是 0 条。

    GPT 复验用不存在的本地语义包复现：SSE 有失败终局、会话也有 ID，但 SQLite
    里没有轮次，重开会话看不到失败原因。这里把目录工厂钉成抛出，验证真实
    `/api/query` 的终局、历史正文和会话 ID 三者一致，且原模式重试不被 409 挡。
    """
    from src.catalog import KnowledgeBaseError

    def broken(_mode):
        raise KnowledgeBaseError(
            "MaxCompute 本地语义包 fixture.yaml 无法加载：缺少 fixture.yaml"
        )

    monkeypatch.setattr(web, "_query_kb", broken)
    client = _client(monkeypatch, host="127.0.0.1")

    response = client.post(
        "/api/query", json={"question": "昨天的支付金额", "query_mode": "mcs"}
    )
    assert response.status_code == 200
    result = _sse_result(response)
    assert result["ok"] is False
    assert "fixture.yaml" in result["message"]
    assert result["conversation_id"], "失败终局也要带回会话 ID"

    messages = web._conversations.messages(result["conversation_id"], owner_id="local")
    assert len(messages) == 1, "目录初始化失败也要恰好记一条"
    assert messages[0]["message"] == result["message"], "历史必须就是用户看到的那条"
    assert messages[0]["ok"] is False
    assert messages[0]["query_mode"] == "mcs", "模式要能从必填 intent 读回"

    # 失败轮不构成模式冲突：同一会话按原模式重试仍然能进查询链路
    again = client.post(
        "/api/query",
        json={
            "question": "昨天的支付金额",
            "conversation_id": result["conversation_id"],
            "query_mode": "mcs",
        },
    )
    assert again.status_code == 200, again.text[:300]
    assert _sse_result(again)["ok"] is False


def test_web_启动错误里带符号的假凭证不进_SSE_和历史(monkeypatch):
    """R4：带 `+ / =` 的凭证值不能因为字符白名单而整段漏出去。"""
    from src import agent
    from src.llm import LLMError

    token = "ab+fixture/token=2026"
    host = "fixture-driver.invalid"

    def boom():
        raise LLMError(
            f"client init failed {{'token': '{token}', 'host': '{host}'}}"
        )

    monkeypatch.setattr(agent, "build_llm", boom)
    monkeypatch.setattr(web.agent, "ask", _REAL_AGENT_ASK)
    client = _client(monkeypatch, host="127.0.0.1")

    response = client.post(
        "/api/query", json={"question": "昨天的支付金额", "query_mode": "knowledge"}
    )
    assert response.status_code == 200
    result = _sse_result(response)
    assert result["ok"] is False
    assert token not in result["message"], f"SSE 终局泄露了凭证：{result['message']!r}"
    assert host not in result["message"], f"SSE 终局泄露了内网 host：{result['message']!r}"
    assert "token" in result["message"], "字段名要保留，便于判断是哪一项配置"

    messages = web._conversations.messages(result["conversation_id"], owner_id="local")
    assert len(messages) == 1
    assert token not in messages[0]["message"], "历史落盘泄露了凭证"
    assert host not in messages[0]["message"], "历史落盘泄露了内网 host"


def test_web_json转义引号的假凭证不进_SSE_和历史(monkeypatch):
    """R4：`json.dumps` 生成的 `\\"` 属于值本身，不能当成字符串收尾。

    旧实现按引号收尾，`"fixture\\"-tail-2026"` 只遮住前缀，尾段照旧进 SSE 终局和
    SQLite 历史。`access_key_secret` 是实际驱动/环境变量使用的键名，也要按字段遮蔽。
    """
    from src import agent
    from src.llm import LLMError

    password = 'fixture"-tail-2026'
    access_secret = "fixture-ak-secret-2026"
    payload = json.dumps(
        {"password": password, "access_key_secret": access_secret}, ensure_ascii=False,
    )

    def boom():
        raise LLMError("client init failed " + payload)

    monkeypatch.setattr(agent, "build_llm", boom)
    monkeypatch.setattr(web.agent, "ask", _REAL_AGENT_ASK)
    client = _client(monkeypatch, host="127.0.0.1")

    response = client.post(
        "/api/query", json={"question": "昨天的支付金额", "query_mode": "knowledge"}
    )
    assert response.status_code == 200
    result = _sse_result(response)
    assert result["ok"] is False
    for leaked in (password, access_secret, "tail-2026", "ak-secret"):
        assert leaked not in result["message"], f"SSE 终局泄露了凭证：{result['message']!r}"
    assert "access_key_secret" in result["message"], "字段名要保留，便于判断是哪一项配置"

    messages = web._conversations.messages(result["conversation_id"], owner_id="local")
    assert len(messages) == 1
    for leaked in (password, access_secret, "tail-2026", "ak-secret"):
        assert leaked not in messages[0]["message"], "历史落盘泄露了凭证"


def test_web_认证头与带Bearer的引号值不进_SSE_和历史(monkeypatch):
    """R4：`Authorization` 整个字段（含 ODPS 方案）与被截断/转义的敏感值都要净化。

    第 4 轮复验确认了两个残留：值末尾是 `Bearer <词>` 时，裸 Bearer 替换会先吞掉
    外层收尾引号，敏感字段替换因缺配对引号而放过前缀；PyODPS 的
    `Authorization: ODPS <access_id>:<签名>` 只遮了方案名。这里用本地假值跑真实
    `/api/query` 启动失败路径，断言 SSE 终局与唯一一条历史都不含任何片段。
    """
    from src import agent
    from src.llm import LLMError

    password = 'fixture"Bearer tail-2026'
    access_id = "LTAI-FAKEID"
    signature = "ZmFrZXNpZ25hdHVyZQ=="
    payload = (
        "client init failed " + json.dumps({"password": password}, ensure_ascii=False)
        + f" Authorization: ODPS {access_id}:{signature}"
    )

    def boom():
        raise LLMError("ODPS-0420095: Access Denied " + payload)

    monkeypatch.setattr(agent, "build_llm", boom)
    monkeypatch.setattr(web.agent, "ask", _REAL_AGENT_ASK)
    client = _client(monkeypatch, host="127.0.0.1")

    response = client.post(
        "/api/query", json={"question": "昨天的支付金额", "query_mode": "knowledge"}
    )
    assert response.status_code == 200
    result = _sse_result(response)
    assert result["ok"] is False
    for leaked in (password, "fixture", "tail-2026", access_id, signature):
        assert leaked not in result["message"], f"SSE 终局泄露了凭证：{result['message']!r}"
    assert "ODPS-0420095" in result["message"], "错误码要保留，用户靠它判断失败类型"

    messages = web._conversations.messages(result["conversation_id"], owner_id="local")
    assert len(messages) == 1, "失败终局也要恰好记一条"
    for leaked in (password, "fixture", "tail-2026", access_id, signature):
        assert leaked not in messages[0]["message"], "历史落盘泄露了凭证"


def test_web_敏感值内嵌认证头形状时整段遮蔽(monkeypatch):
    """第 6 轮 R4：`json.dumps` 的密码值里嵌着 `Authorization: Bearer` 形状。

    多趟替换在两种顺序下各有漏洞：先跑认证头会吃掉值里的转义反斜杠，随后密码
    匹配把值内引号当成收尾，尾段 `fixture-tail` 原样进 SSE 终局和 SQLite 历史。
    按原文位置从左到右、先开始的外层字段整体胜出后，两个公开出口都要干净。
    """
    from src import agent
    from src.llm import LLMError

    password = 'Authorization: Bearer fixture"-tail'
    payload = json.dumps({"password": password}, ensure_ascii=False)

    def boom():
        raise LLMError("ODPS-0420095: Access Denied " + payload)

    monkeypatch.setattr(agent, "build_llm", boom)
    monkeypatch.setattr(web.agent, "ask", _REAL_AGENT_ASK)
    client = _client(monkeypatch, host="127.0.0.1")

    response = client.post(
        "/api/query", json={"question": "昨天的支付金额", "query_mode": "knowledge"}
    )
    assert response.status_code == 200
    result = _sse_result(response)
    assert result["ok"] is False
    for leaked in (password, "fixture", "-tail", "Bearer"):
        assert leaked not in result["message"], f"SSE 终局泄露了凭证：{result['message']!r}"
    assert "ODPS-0420095" in result["message"], "错误码要保留，用户靠它判断失败类型"
    assert "password" in result["message"], "字段名要保留，便于判断是哪一项配置"

    messages = web._conversations.messages(result["conversation_id"], owner_id="local")
    assert len(messages) == 1, "失败终局也要恰好记一条"
    assert messages[0]["message"] == result["message"], "历史必须就是用户看到的那条"
    for leaked in (password, "fixture", "-tail", "Bearer"):
        assert leaked not in messages[0]["message"], "历史落盘泄露了凭证"


def _fake_anthropic_client(message: str):
    """真实 Anthropic SDK + 假 HTTP 401 响应，包成项目客户端（不发网络请求）。"""
    import anthropic
    import httpx2

    from src import llm as llm_mod

    body = {"type": "error", "error": {"type": "authentication_error", "message": message}}
    sdk = anthropic.Anthropic(
        api_key="sk-ant-fixture",
        base_url="https://fixture.invalid",
        http_client=httpx2.Client(
            transport=httpx2.MockTransport(lambda request: httpx2.Response(401, json=body))
        ),
        max_retries=0,
    )
    client = llm_mod.AnthropicClient.__new__(llm_mod.AnthropicClient)
    client._client = sdk
    client._timeout_seconds = 30.0
    client._max_retries = 0
    return client


def test_web_SDK类型化401只落受控文案(monkeypatch):
    """第 7 轮 R4：SDK 把解码后的响应体拼进异常字符串，嵌套转义引号曾漏出尾段。

    公开边界只消费受控类名与合法 HTTP 状态码；这里用真实 Anthropic SDK 的假 401
    走实际 `/api/query`，断言 SSE 终局与唯一一条 SQLite 历史同文、都只含固定
    中文说明和 `HTTP 401`，不含响应体里的假密码及其任何尾段。
    """
    from src import agent

    password = 'Authorization: Bearer auditfake"-trace-marker'
    monkeypatch.setattr(
        agent,
        "build_llm",
        lambda: _fake_anthropic_client(json.dumps({"password": password})),
    )
    monkeypatch.setattr(web.agent, "ask", _REAL_AGENT_ASK)
    client = _client(monkeypatch, host="127.0.0.1")

    response = client.post(
        "/api/query", json={"question": "昨天的支付金额", "query_mode": "knowledge"}
    )
    assert response.status_code == 200
    result = _sse_result(response)
    assert result["ok"] is False
    assert "HTTP 401" in result["message"], result["message"]
    assert "AuthenticationError" in result["message"], "受控错误类型要保留"
    for leaked in (password, "auditfake", "trace-marker", "password"):
        assert leaked not in result["message"], f"SSE 终局泄露了响应体内容：{result['message']!r}"
        # 进度事件（note）也走同一个净化出口，整条 SSE 流都不能带响应体片段。
        assert leaked not in response.text, f"SSE 流泄露了响应体内容：{leaked!r}"

    messages = web._conversations.messages(result["conversation_id"], owner_id="local")
    assert len(messages) == 1, "单次失败只存一条"
    assert messages[0]["message"] == result["message"], "历史必须就是用户看到的那条"
    for leaked in (password, "auditfake", "trace-marker", "password"):
        assert leaked not in messages[0]["message"], "历史落盘泄露了响应体内容"


def _legacy_turn_table(path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE conversation (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL DEFAULT 'local',
            title TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE turn (id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL, seq INTEGER NOT NULL,
            question TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',
            sql TEXT NOT NULL DEFAULT '', metric TEXT NOT NULL DEFAULT '',
            metric_name TEXT NOT NULL DEFAULT '', partition_clause TEXT NOT NULL DEFAULT '',
            resolved_time TEXT NOT NULL DEFAULT '', chart_json TEXT NOT NULL DEFAULT '',
            ok INTEGER NOT NULL DEFAULT 0, is_followup INTEGER NOT NULL DEFAULT 0,
            intent_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL,
            UNIQUE (conversation_id, seq));
        """
    )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("query_mode", ["mcs", "ossie"])
def test_web_老库补不上meta时原模式仍能重开复跑(monkeypatch, tmp_path, query_mode):
    """R6：模式必须能从必填列恢复，重开历史不能再被误判成 knowledge。"""
    import src.history as history_mod
    from src.conversation import Turn
    from src.models import Intent

    path = tmp_path / "old.db"
    _legacy_turn_table(path)

    def deny_alter_turn(action, arg1, arg2, dbname, trigger):
        if action == sqlite3.SQLITE_ALTER_TABLE and arg2 == "turn":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        connection.set_authorizer(deny_alter_turn)
        return connection

    monkeypatch.setattr(history_mod.sqlite3, "connect", connect)
    store = SqliteConversationStore(path)
    monkeypatch.setattr(web, "_conversations", store)

    def answer(question, *, conversation, **kwargs):
        conversation.add(
            Turn(
                question=question,
                intent=Intent(metric="payment_amount"),
                metric="payment_amount",
                answer="结构化结果：42",
                ok=True,
            )
        )
        return AgentResult(ok=True, message="结构化结果：42")

    monkeypatch.setattr(web.agent, "ask", answer)
    client = _client(monkeypatch, host="127.0.0.1")

    first = client.post(
        "/api/query", json={"question": "按条件查询", "query_mode": query_mode}
    )
    assert first.status_code == 200
    result = _sse_result(first)
    conversation_id = result["conversation_id"]
    assert result["query_mode"] == query_mode

    # 重开历史：meta 列不存在，但模式要从 intent 里读回来
    reopened = store.messages(conversation_id, owner_id="local")
    assert reopened[-1]["meta"] == {}
    assert reopened[-1]["query_mode"] == query_mode
    assert client.get(f"/api/conversations/{conversation_id}").json()["query_mode"] == query_mode

    # 原模式条件复跑：不能 409；换成 knowledge 才 409
    replay = client.post(
        "/api/query",
        json={
            "question": "按条件查询",
            "conversation_id": conversation_id,
            "query_mode": query_mode,
            "conditions": {"metric": "payment_amount", "time": "昨天"},
        },
    )
    assert replay.status_code == 200, replay.text[:300]
    wrong = client.post(
        "/api/query",
        json={
            "question": "按条件查询",
            "conversation_id": conversation_id,
            "query_mode": "knowledge",
        },
    )
    assert wrong.status_code == 409

    # 权限恢复后重开：可选列补上，模式与复跑照常
    store._conn.close()
    monkeypatch.setattr(history_mod.sqlite3, "connect", real_connect)
    fixed = SqliteConversationStore(path)
    monkeypatch.setattr(web, "_conversations", fixed)
    loaded = fixed.load(conversation_id, owner_id="local")
    assert loaded.last_turn().intent.query_mode == query_mode
    assert fixed.messages(conversation_id, owner_id="local")[-1]["query_mode"] == query_mode
    after = client.post(
        "/api/query",
        json={
            "question": "按条件查询",
            "conversation_id": conversation_id,
            "query_mode": query_mode,
        },
    )
    assert after.status_code == 200, after.text[:300]


def test_web_老库补不上meta时历史仍返回可复跑条件(monkeypatch, tmp_path):
    """R6：`meta_json` 补列被拒时，已确认条件要从必填 intent 还原。

    GPT 复验用真实 MCS/Ossie 查询复现：重开模式对了、`intent.plan.limit=2` 也在，
    但历史响应 `meta={}`、没有 `query_conditions`，界面只能把条件清空，用户没法
    用原条件复跑。这里验证重开接口返回的条件可以直接发起第二次真实查询，
    过滤、排序、LIMIT 和时间口径都还在。
    """
    from src import pipeline
    from src.conversation import Turn
    from src.datasource import FixtureDataSource
    from src.kb import KnowledgeBase
    from src.models import QueryConditions
    from tests.test_pipeline import TODAY
    from tests.test_query_conditions import PresentationOnly

    import src.history as history_mod

    path = tmp_path / "old.db"
    _legacy_turn_table(path)

    def deny_alter_turn(action, arg1, arg2, dbname, trigger):
        if action == sqlite3.SQLITE_ALTER_TABLE and arg2 == "turn":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        connection.set_authorizer(deny_alter_turn)
        return connection

    monkeypatch.setattr(history_mod.sqlite3, "connect", connect)
    store = SqliteConversationStore(path)
    monkeypatch.setattr(web, "_conversations", store)

    conditions = QueryConditions(
        metric="payment_amount",
        time="2026-09-25",
        dimensions=["产品"],
        plan={
            "filters": [{"column": "is_new_user", "op": "=", "value": 1}],
            "order_by": "metric",
            "limit": 2,
        },
    )

    def answer(question, *, conversation, **kwargs):
        # 真实链路里落库的 intent 就是已确认条件编译出来的那一份（必填列）。
        conversation.add(
            Turn(
                question=question,
                intent=conditions.to_intent(),
                metric="payment_amount",
                metric_name="payment_amount",
                answer="结构化结果：42",
                ok=True,
            )
        )
        return AgentResult(ok=True, message="结构化结果：42")

    monkeypatch.setattr(web.agent, "ask", answer)
    client = _client(monkeypatch, host="127.0.0.1")

    first = _sse_result(
        client.post(
            "/api/query",
            json={
                "question": "按条件查询",
                "query_mode": "knowledge",
                "conditions": conditions.model_dump(),
            },
        )
    )
    conversation_id = first["conversation_id"]

    reopened = client.get(f"/api/conversations/{conversation_id}").json()
    last = reopened["messages"][-1]
    assert last["meta"] == {}, "这个老库本来就没有 meta_json"
    assert last["query_conditions"] is not None, "条件必须从必填 intent 还原"
    assert last["conditions_lost"] is False

    derived = QueryConditions.model_validate(last["query_conditions"])
    assert derived.metric == "payment_amount"
    assert derived.time == "2026-09-25"
    assert derived.plan is not None and derived.plan.limit == 2
    assert derived.plan.filters[0].column == "is_new_user"

    # 重开界面拿到的条件原样提交，必须被当作已确认条件（而不是重新解析）。
    seen = {}

    def capture(question, *, conversation, **kwargs):
        seen["conditions"] = kwargs.get("conditions")
        return AgentResult(ok=True, message="结构化结果：42")

    monkeypatch.setattr(web.agent, "ask", capture)
    again = client.post(
        "/api/query",
        json={
            "question": "按条件查询",
            "conversation_id": conversation_id,
            "query_mode": "knowledge",
            "conditions": last["query_conditions"],
        },
    )
    assert again.status_code == 200, again.text[:300]
    assert _sse_result(again)["ok"] is True
    assert seen["conditions"] is not None, "重开接口返回的条件没被带到下一轮"
    assert seen["conditions"].plan.limit == 2

    # **用重开接口返回的条件直接复跑**，不手工补任何字段。
    replay = pipeline.run(
        "按条件查询",
        conditions=derived,
        kb=KnowledgeBase(),
        datasource=FixtureDataSource(),
        llm=PresentationOnly(),
        today=TODAY,
        output_dir=tmp_path,
    )
    assert replay.ok, replay.message
    assert "is_new_user = 1" in replay.sql
    assert "LIMIT 2" in replay.sql
    assert "pt = '20260925'" in replay.sql
