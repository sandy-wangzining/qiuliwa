"""让 pytest 直接找得到 src，不用设 PYTHONPATH；顺带隔离会落盘的副作用。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _isolate_gap_ledger(tmp_path_factory, monkeypatch):
    """任何测试都不许写真实的缺口台账。

    台账落在 `data/gaps.db`，里面是**用户真实的待办**——哪个指标该先补。
    被测试数据污染之后，"付费率被问了 35 次"这种数字就分不清是真实需求
    还是测试噪音了，而这张台账的全部价值就在于这个数字是真的。

    做成 autouse：漏掉一个用例就是一个静默的脏数据，不该指望每个测试作者记得加。
    """
    from src import gaps

    ledger = gaps.GapLedger(tmp_path_factory.mktemp("gaps") / "gaps.db")
    monkeypatch.setattr(gaps, "_LEDGER", ledger)
    yield ledger
    ledger.close()
