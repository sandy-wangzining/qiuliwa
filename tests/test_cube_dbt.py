"""Cube / dbt 两个语义层模式：格式转换、加载校验、四个模式的接口行为。

三个语义层模式（Ossie / Cube / dbt）走的是同一套编译与护栏，差别只在定义文件：
- Ossie 读 `knowledge/ossie/sitin.yaml`（原生结构≈内部文档）
- Cube 读 `knowledge/cube/cubes.yml`（cubes / dimensions / measures）
- dbt 读 `knowledge/dbt/semantic_models.yml`（semantic_models + metrics）

这里钉三件事：
1. 两种格式转出来的**指标集合与口径**必须与 Ossie 一致（多表指标除外，见下）；
2. 文件写坏时在加载期就报"语义模型无法加载"，不能漏成一条乱跑的 SQL；
3. 四个模式在接口层各自路由到自己的知识库，未知模式直接 422。
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from src import web
from src.conversation import Turn
from src.cube import CUBE_PATH, CubeKnowledgeBase, export_cube
from src.dbt import DBT_PATH, DbtKnowledgeBase, export_dbt
from src.harness.loop import AgentResult
from src.history import SqliteConversationStore
from src.kb import KnowledgeBaseError
from src.models import Intent
from src.ossie import OssieKnowledgeBase


def _bare(sql: str) -> str:
    import re

    text = re.sub(r"\s+as\s+[a-z_]\w*\s*$", "", " ".join(str(sql).lower().split()))
    return re.sub(r"\s+", "", text.replace("`", ""))


@pytest.fixture(scope="module")
def ossie() -> OssieKnowledgeBase:
    return OssieKnowledgeBase()


@pytest.fixture(scope="module")
def cube() -> CubeKnowledgeBase:
    return CubeKnowledgeBase()


@pytest.fixture(scope="module")
def dbt() -> DbtKnowledgeBase:
    return DbtKnowledgeBase()


def test_两种格式覆盖同一批单表指标(ossie, cube, dbt):
    """多表指标在 Cube/dbt 里要额外建 join / 派生度量，本版不覆盖，其余必须齐。"""
    multi = {card.metric for card in ossie.cards if card.is_multi_table}
    expected = {card.metric for card in ossie.cards} - multi
    assert {card.metric for card in cube.cards} == expected
    assert {card.metric for card in dbt.cards} == expected
    assert multi == {"net_revenue", "refund_rate", "refund_user_rate"}


def test_两种格式的表达式与口径和_ossie_一致(ossie, cube, dbt):
    """同一句话在三个语义层模式下必须算出同一个数——表达式漂了就是静默错数。"""
    origin = {card.metric: card for card in ossie.cards}
    for other in (cube, dbt):
        for card in other.cards:
            source = origin[card.metric]
            assert _bare(card.compute.expression) == _bare(source.compute.expression), card.metric
            assert card.required_filters == source.required_filters, card.metric
            assert card.partition.key == source.partition.key, card.metric
            # Cube/dbt 会**无条件**补上分区维度（dbt 的 agg_time_dimension 必须有实体），
            # 所以比的是"除分区键外"的维度集合。
            def dims(item):
                return sorted(c.name for c in item.entity_columns if c.name != item.partition.key)

            assert dims(card) == dims(source), card.metric


def test_导出是可重复的(tmp_path, cube, dbt):
    """导出两次结果一样：文件是产物，不能带着随机顺序或时间戳。"""
    source = OssieKnowledgeBase()._load_document()
    first, second = tmp_path / "a.yml", tmp_path / "b.yml"
    assert export_cube(source, first) == export_cube(source, second) == 52
    assert first.read_text(encoding="utf-8") == second.read_text(encoding="utf-8")

    first, second = tmp_path / "c.yml", tmp_path / "d.yml"
    assert export_dbt(source, first) == export_dbt(source, second) == 52
    assert first.read_text(encoding="utf-8") == second.read_text(encoding="utf-8")


def test_仓库里的文件与导出结果一致():
    """`knowledge/cube|cube.yml` 是生成物，必须等于当前导出的结果。

    手改这两个文件、或者改了卡片忘了重导出，都会让这个模式与知识库悄悄分叉。
    """
    source = OssieKnowledgeBase()._load_document()
    for export, path in ((export_cube, CUBE_PATH), (export_dbt, DBT_PATH)):
        tmp = path.with_suffix(".expected.yml")
        try:
            export(source, tmp)
            assert tmp.read_text(encoding="utf-8") == path.read_text(encoding="utf-8"), (
                f"{path.name} 与导出结果不一致，跑一遍 `python -m src.{path.parent.name}` 重新生成"
            )
        finally:
            tmp.unlink(missing_ok=True)


def test_cube_文件缺列清单时加载期就报错(tmp_path):
    """没有 meta.qiuliwa.columns 就无法校验表达式引用的字段，必须拒绝加载。"""
    path = tmp_path / "cubes.yml"
    path.write_text(
        yaml.safe_dump({"cubes": [{"name": "t", "sql_table": "sitindw.t", "measures": []}]}),
        encoding="utf-8",
    )
    with pytest.raises(KnowledgeBaseError, match="columns"):
        CubeKnowledgeBase(path)


def test_dbt_文件缺口径表达式时加载期就报错(tmp_path):
    """dbt 的 measures 只是镜像，权威口径在 metrics[].meta.qiuliwa.expression。"""
    path = tmp_path / "semantic_models.yml"
    path.write_text(
        yaml.safe_dump({
            "semantic_models": [{
                "name": "t",
                "meta": {"qiuliwa": {"source": "sitindw.t", "columns": [
                    {"name": "pt", "type": "STRING"},
                ]}},
            }],
            "metrics": [{"name": "m", "type": "simple", "type_params": {"measure": "m"}}],
        }, allow_unicode=True),
        encoding="utf-8",
    )
    with pytest.raises(KnowledgeBaseError, match="expression"):
        DbtKnowledgeBase(path)


def test_四个模式各自路由到自己的知识库():
    assert web._query_kb("knowledge") is web._kb
    assert isinstance(web._query_kb("ossie"), OssieKnowledgeBase)
    assert isinstance(web._query_kb("cube"), CubeKnowledgeBase)
    assert isinstance(web._query_kb("dbt"), DbtKnowledgeBase)


@pytest.fixture
def service(tmp_path, monkeypatch):
    store = SqliteConversationStore(tmp_path / "history.db")
    monkeypatch.setattr(web, "_conversations", store)
    monkeypatch.setattr(web, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(web, "_owner_slots", {})
    monkeypatch.setattr(web, "_ask_slots", threading.Semaphore(8))
    monkeypatch.setattr(web, "get_settings", lambda: SimpleNamespace(
        api_token="", api_tokens={"alice": "alice"}, datasource="fixture", llm_api_key="",
        model_sql="",
    ))
    calls = []

    def answer(question, *, kb, conversation, **kwargs):
        calls.append(kb)
        conversation.add(Turn(
            question=question, metric="payment_amount", intent=Intent(metric="payment_amount"),
        ))
        return AgentResult(ok=True, message="查询完成")

    monkeypatch.setattr(web.agent, "ask", answer)
    return TestClient(web.app, headers={"X-QIULIWA-Token": "alice"}), calls


def test_目录接口四种模式(service):
    client, _ = service
    for mode, count in (("knowledge", 45), ("ossie", 55), ("cube", 52), ("dbt", 52)):
        catalog = client.get(f"/api/catalog?query_mode={mode}").json()
        assert catalog["query_mode"] == mode
        assert len(catalog["metrics"]) == count, mode
    assert client.get("/api/catalog?query_mode=duckdb").status_code == 422


def test_提问按模式路由_and_会话锁定模式(service):
    client, calls = service
    for mode, kind in (("cube", CubeKnowledgeBase), ("dbt", DbtKnowledgeBase)):
        response = client.post("/api/ask", json={"question": "昨天支付金额", "query_mode": mode})
        assert response.status_code == 200, response.text
        assert isinstance(calls[-1], kind), mode

    first = client.post("/api/ask", json={"question": "昨天支付金额", "query_mode": "cube"}).text
    conversation = next(
        json.loads(line[6:])["conversation_id"] for line in first.splitlines()
        if line.startswith("data: ") and json.loads(line[6:]).get("conversation_id")
    )
    mixed = client.post("/api/ask", json={
        "question": "那前天呢", "query_mode": "dbt", "conversation_id": conversation,
    })
    assert mixed.status_code == 409
