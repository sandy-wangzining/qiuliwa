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

from src import web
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
    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(output_keep=2))
    caplog.set_level(logging.INFO, logger="src.web")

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
    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(output_keep=0))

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
    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(output_keep=1))

    web._prune_output()

    assert len(list(out.glob("*.html"))) == 1, "顶层只留最新一个"
    assert len(list(sub.glob("*.html"))) == 3, "子目录绝不能碰"


def test_output_清理失败不拦启动(monkeypatch, caplog):
    """启动路径抛异常 = 整个服务起不来。清理失败必须被吞掉、只告警。"""

    def boom():
        raise RuntimeError("配置读不出来")

    monkeypatch.setattr(web, "get_settings", boom)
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


def test_产物页挡住路径穿越(monkeypatch, tmp_path):
    """`..` 带不出去：解析之后必须还在 output/ 里，否则 404。"""
    _artifact(monkeypatch, tmp_path)
    (tmp_path / "history.db").write_text("别人的历史对话", encoding="utf-8")
    client = _client(monkeypatch, host="127.0.0.1")

    for name in ("..%2Fhistory.db", "%2e%2e%2fhistory.db", "..%2f..%2fetc%2fpasswd"):
        assert client.get(f"/output/{name}").status_code == 404, name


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
