"""让 pytest 直接找得到 src，不用设 PYTHONPATH；顺带隔离会落盘的副作用。"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# **在任何测试模块 import `src.*` 之前**把数据目录拨到临时目录。必须是模块级、
# 不能做成 fixture——`tests/test_web_auth.py` 是在**导入期**就 `from src import web`，
# 而 `src/web.py` 的模块级代码会构造 `SqliteConversationStore(data_dir/history.db)`
# 并对它跑建表 + 补列。
#
# 后果很具体：服务正跑着的时候跑 pytest，两个进程会同时改**同一个真实的库**——
# 轻则测试进程被 `database is locked` 挡在导入期（整个套件起不来，看着像代码坏了），
# 重则替用户做了一次 schema 变更。
#
# 用环境变量而不是改配置：`src.config` 的 `load_dotenv` 默认**不覆盖**已存在的
# 环境变量，所以这里设的值不会被用户的 .env 顶掉。
_TEST_DATA_DIR = Path(tempfile.mkdtemp(prefix="qiuliwa-tests-"))
os.environ["QIULIWA_DATA_DIR"] = str(_TEST_DATA_DIR)
# 本机可能有真实 .env；测试不继承生产数据源、凭证或通知收件人。
os.environ["QIULIWA_DATASOURCE"] = "fixture"
os.environ["QIULIWA_OSSIE_MODEL_PATH"] = str(ROOT / "ossie" / "sitin.yaml")
os.environ["QIULIWA_MCS_MODEL_PATH"] = str(ROOT / "mcs" / "sitin.osi.yaml")
os.environ["QIULIWA_API_TOKENS"] = "{}"
for _test_key in (
    "QIULIWA_API_TOKEN", "QIULIWA_LLM_API_KEY", "QIULIWA_LARK_APP_ID", "QIULIWA_LARK_APP_SECRET",
    "QIULIWA_LARK_WEBHOOK", "QIULIWA_LARK_NOTIFY_TO", "ALIYUN_AK_ID", "ALIYUN_AK_SECRET",
):
    os.environ[_test_key] = ""
atexit.register(shutil.rmtree, _TEST_DATA_DIR, ignore_errors=True)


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
