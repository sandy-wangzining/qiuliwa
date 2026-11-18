"""配置校验：错值要在**加载配置时就**挡住，并给出人话。

以前 `datasource` 是裸 str：`.env` 里写 `QIULIWA_DATASOURCE=odps2` 能一路加载成功，
错误推迟到 `build_datasource()` 才抛——那已经是流程/服务跑到中途了。这里钉住"错值在
配置阶段就失败"，以及几个安全相关的默认值。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src import config
from src.config import Settings


def test_datasource_写错在加载配置时就报错(monkeypatch):
    """`odps2` 这种拼错，必须在 `Settings()` 构造时就炸，而不是拖到 build_datasource()。"""
    monkeypatch.setenv("QIULIWA_DATASOURCE", "odps2")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_datasource_合法值放行(monkeypatch):
    for value in ("fixture", "odps"):
        monkeypatch.setenv("QIULIWA_DATASOURCE", value)
        assert Settings(_env_file=None).datasource == value


def test_ossie_model_path_留空时用默认模型(monkeypatch):
    monkeypatch.setenv("QIULIWA_OSSIE_MODEL_PATH", "")
    assert Settings(_env_file=None).ossie_model_path == config.OSSIE_MODEL_PATH


def test_load_settings_把_datasource_错误翻成人话(monkeypatch):
    """入口用的是 load_settings()：它要报**字段名**（QIULIWA_DATASOURCE），不是甩栈。"""
    monkeypatch.setenv("QIULIWA_DATASOURCE", "odps2")
    config.get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as exc:
            config.load_settings()
    finally:
        config.get_settings.cache_clear()
    message = str(exc.value)
    assert "QIULIWA_DATASOURCE" in message, message
    assert "起不来" in message, "要是一句能读懂的话"


def test_host_默认只绑本机(monkeypatch):
    """安全默认：默认只监听 127.0.0.1，不把"全公司可访问"当默认值。"""
    monkeypatch.delenv("QIULIWA_HOST", raising=False)
    assert Settings(_env_file=None).host == "127.0.0.1"


def test_api_token_默认空(monkeypatch):
    """默认不配令牌——此时只放行本机来源（见 test_web_auth.py）。"""
    monkeypatch.delenv("QIULIWA_API_TOKEN", raising=False)
    assert Settings(_env_file=None).api_token == ""


def test_output_keep_默认_500(monkeypatch):
    monkeypatch.delenv("QIULIWA_OUTPUT_KEEP", raising=False)
    assert Settings(_env_file=None).output_keep == 500
