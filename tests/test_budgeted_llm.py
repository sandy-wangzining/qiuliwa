"""整轮预算约束真实等待时间、模型重试及呈现阶段。"""

import threading
import time
from types import SimpleNamespace

import pytest

from src import agent, pipeline
from src.budgeted_llm import ModelCallCancelled, ModelDeadlineExceeded, with_budget
from src.config import get_settings
from src.datasource import FixtureDataSource
from src.harness.budget import Budget
from src.kb import KnowledgeBase
from src.llm import OpenAICompatibleClient
from tests.test_pipeline import TODAY, StubLLM


def test_a_slow_model_cannot_hold_caller_past_deadline():
    release = threading.Event()

    class Slow:
        def complete(self, *args, **kwargs):
            release.wait(5)
            return "late"

    started = time.monotonic()
    client = with_budget(Slow(), started + 0.08)
    try:
        with pytest.raises(ModelDeadlineExceeded):
            client.complete("", "", model="test")
        assert time.monotonic() - started < 0.5
    finally:
        release.set()


def test_cancel_is_observed_during_model_wait():
    cancel = threading.Event()
    started = threading.Event()
    release = threading.Event()

    class Slow:
        def complete(self, *args, **kwargs):
            started.set()
            release.wait(5)
            return "late"

    def leave():
        assert started.wait(1)
        cancel.set()

    threading.Thread(target=leave, daemon=True).start()
    try:
        with pytest.raises(ModelCallCancelled):
            with_budget(Slow(), time.monotonic() + 5, cancel.is_set).complete("", "", model="test")
    finally:
        release.set()


def test_sdk_timeout_and_retries_share_the_remaining_budget():
    options = []
    calls = []

    class Unavailable(Exception):
        status_code = 503

    class SDK:
        def with_options(self, **kwargs):
            options.append(kwargs)
            return self

        def create(self, **kwargs):
            calls.append(kwargs)
            raise Unavailable("retry later")

    sdk = SDK()
    sdk.chat = SimpleNamespace(completions=sdk)
    client = OpenAICompatibleClient.__new__(OpenAICompatibleClient)
    client._client = sdk
    client._timeout_seconds = 120
    client._max_retries = 2
    with pytest.raises(ModelDeadlineExceeded):
        with_budget(client, time.monotonic() + 0.08).complete("", "", model="test")
    assert len(calls) == 1, "退避已经耗尽预算，不能再重试"
    assert 0 < options[0]["timeout"] < 0.081
    assert options[0]["max_retries"] == 0


def test_sdk_timeout_is_calculated_after_waiting_for_a_slot(monkeypatch):
    from src import execution

    now = [100.0]
    deadline = 100.8
    observed = []
    released = threading.Event()

    class Slots:
        def acquire(self, timeout):
            now[0] = 100.5
            return True

        def release(self):
            released.set()

    class SDK:
        def with_options(self, **options):
            self.timeout = options["timeout"]
            return self

        def create(self, **kwargs):
            observed.append((self.timeout, deadline - now[0]))
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    monkeypatch.setattr(execution, "_IN_FLIGHT", Slots())
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    sdk = SDK()
    sdk.chat = SimpleNamespace(completions=sdk)
    client = OpenAICompatibleClient.__new__(OpenAICompatibleClient)
    client._client, client._timeout_seconds, client._max_retries = sdk, 120, 0
    assert with_budget(client, deadline).complete("", "", model="test") == "ok"
    assert released.wait(1)
    assert len(observed) == 1
    timeout, remaining = observed[0]
    assert 0 < timeout <= remaining
    assert timeout == pytest.approx(0.3)


def test_nested_budget_cannot_extend_existing_deadline():
    source = StubLLM()
    deadline = time.monotonic() - 1
    client = with_budget(with_budget(source, deadline), time.monotonic() + 100)
    with pytest.raises(ModelDeadlineExceeded):
        client.complete("", "", model="test")
    assert source.prompts == []


@pytest.mark.parametrize(
    "headers,error_type",
    [({"retry-after": "0.01"}, None), ({"x-should-retry": "false"}, RuntimeError),
     ({"retry-after": "60"}, ModelDeadlineExceeded)],
)
def test_retry_honors_server_delay_and_no_retry(headers, error_type):
    calls = []

    class Unavailable(RuntimeError):
        status_code = 503
        response = SimpleNamespace(headers=headers)

    class SDK:
        def with_options(self, **kwargs):
            return self

        def create(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise Unavailable("unavailable")
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    sdk = SDK()
    sdk.chat = SimpleNamespace(completions=sdk)
    client = OpenAICompatibleClient.__new__(OpenAICompatibleClient)
    client._client, client._timeout_seconds, client._max_retries = sdk, 120, 2
    bounded = with_budget(client, time.monotonic() + 1)
    if error_type:
        with pytest.raises(error_type):
            bounded.complete("", "", model="test")
        assert len(calls) == 1
    else:
        assert bounded.complete("", "", model="test") == "ok"
        assert len(calls) == 2


def test_fast_path_obeys_budget_during_intent_parsing(tmp_path):
    release = threading.Event()

    class Slow(StubLLM):
        def complete(self, system, user, **kwargs):
            release.wait(5)
            return super().complete(system, user, **kwargs)

    started = time.monotonic()
    try:
        result = agent.ask(
            "昨天的通话收入", llm=Slow(), kb=KnowledgeBase(), datasource=FixtureDataSource(),
            today=TODAY, output_dir=tmp_path, budget=Budget(max_seconds=0.08),
        )
        assert not result.ok
        assert time.monotonic() - started < 0.6
    finally:
        release.set()


def test_presentation_timeout_keeps_successful_query_data(tmp_path, monkeypatch):
    release = threading.Event()

    class SlowPresentation(StubLLM):
        def complete(self, system, user, **kwargs):
            if "数据分析师" in system or "可视化专家" in system:
                release.wait(5)
            return super().complete(system, user, **kwargs)

    monkeypatch.setattr(get_settings(), "max_agent_seconds", 0.15)
    started = time.monotonic()
    try:
        result = pipeline.run(
            "昨天的通话收入", llm=SlowPresentation(), kb=KnowledgeBase(),
            datasource=FixtureDataSource(), today=TODAY, output_dir=tmp_path,
        )
        assert result.ok, result.message
        assert result.result is not None and result.result.row_count == 1
        assert result.option is None
        assert time.monotonic() - started < 0.7
    finally:
        release.set()


@pytest.mark.parametrize("phase", ["partition", "execute"])
def test_data_source_waits_obey_deadline_and_cancel_underlying_query(tmp_path, monkeypatch, phase):
    release = threading.Event()
    stopped = threading.Event()
    calls = []

    class SlowSource(FixtureDataSource):
        def partition_exists(self, *args, **kwargs):
            if phase == "partition":
                release.wait(5)
                return True
            return super().partition_exists(*args, **kwargs)

        def execute(self, sql, *, is_cancelled, deadline):
            calls.append(sql)
            while not is_cancelled():
                release.wait(0.01)
            stopped.set()
            raise TimeoutError("query stopped")

    source, kb = SlowSource(), KnowledgeBase()
    monkeypatch.setattr(get_settings(), "max_agent_seconds", 0.1)
    started = time.monotonic()
    try:
        result = pipeline.run(
            "昨天的通话收入", llm=StubLLM(), kb=kb, datasource=source, today=TODAY, output_dir=tmp_path
        )
        assert not result.ok
        assert time.monotonic() - started < 0.7
        if phase == "partition":
            assert calls == [], "元数据阶段已经超时，不得继续提交 SQL"
        else:
            assert len(calls) == 1
            assert stopped.wait(1), "外层超时必须向底层传递取消信号"
    finally:
        release.set()
