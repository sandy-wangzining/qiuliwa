"""离线回放真实模型输出：CI 不联网，也不依赖密钥。

录制由 `scripts/record_replay.py` 完成；这里只按 `(model, sha256(system),
sha256(user))` 查表。查不到就是 `ReplayMiss`——测试失败并提示重新录制，
**不能退回 stub 或让模型现编**。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


class ReplayMiss(RuntimeError):
    """录制的 prompt 与当前代码不一致（卡片/提示词改了，需要重新录制）。"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RecordedLLM:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.responses: dict[tuple[str, str, str], str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            key = (item["model"], item["system_sha256"], item["user_sha256"])
            response = item["response"]
            if key in self.responses and self.responses[key] != response:
                raise ReplayMiss(
                    f"{path.name} 里同一个 prompt 有两条不同输出：{item.get('case', '?')}"
                )
            self.responses[key] = response

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        key = (model, _sha(system), _sha(user))
        if key not in self.responses:
            head = (user or "").strip().replace("\n", " ")[:80]
            raise ReplayMiss(
                f"回放集没有这条 prompt（model={model}，user={head!r}）。"
                "卡片或提示词改过了？运行 python scripts/record_replay.py 重新录制。"
            )
        return self.responses[key]

    def complete_with_tools(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model: str,
        max_tokens: int = 2000,
    ) -> str:
        raise ReplayMiss("首版回放只覆盖 complete；parse.understand 不应走工具调用")


class RecordingLLM:
    """包住真实模型，按 prompt 记录输出；只用于录制脚本。"""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.records: list[dict[str, str]] = []

    def complete(self, system: str, user: str, *, model: str, max_tokens: int = 2000) -> str:
        response = self.inner.complete(
            system, user, model=model, max_tokens=max_tokens
        )
        self.records.append({
            "v": "1",
            "model": model,
            "system_sha256": _sha(system),
            "user_sha256": _sha(user),
            "system_head": (system or "").strip().replace("\n", " ")[:80],
            "user_head": (user or "").strip().replace("\n", " ")[:80],
            "response": response,
        })
        return response

    def complete_with_tools(self, *args, **kwargs):
        return self.inner.complete_with_tools(*args, **kwargs)
