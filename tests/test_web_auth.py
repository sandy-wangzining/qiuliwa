"""网页层的鉴权闸 + output/ 清理策略。

鉴权这块以前是缺的：`/api/catalog` / `GET|DELETE /api/conversations` / `/api/ask`
全都无条件对外返回——局域网上任何人都能拿到全部指标口径、读别人的会话、甚至删掉它。
这里钉住"默认安全"的姿态：**没配置令牌 ≠ 不设防**。

测试不碰真实数据：`_conversations` 换成临时库（否则 DELETE 会删到真实历史），
`agent.ask` 换成桩（否则 /api/ask 会真去调 LLM），`get_settings` 用 monkeypatch 覆盖。
"""

from __future__ import annotations

import logging
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import chart, web
from src.harness.loop import AgentResult
from src.history import SqliteConversationStore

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
