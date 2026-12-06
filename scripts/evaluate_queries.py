"""真实模型问题回放与独立 SQL 对账：fixture 默认离线数据，--source odps 才查真实库。"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import date, timedelta
from numbers import Number
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "tests" / "cases" / "query_acceptance.json"


class _CountingSource:
    """在数据源入口累计**业务 SQL** 执行次数；参考 SQL 单独计。

    拒答的判定不能只看 `ok=False`：结构化链路调用执行器后抛错同样是
    `ok=False` 且无结果，但那是一次真实执行——期望澄清的用例必须同时断言
    澄清状态与业务 SQL 执行 0 次，调用执行器后才失败的要标成执行失败。
    """

    def __init__(self, source):
        self._source = source
        self.business_executions = 0
        self.reference_executions = 0

    def execute(self, sql: str, *args, **kwargs):
        self.business_executions += 1
        return self._source.execute(sql, *args, **kwargs)

    def execute_reference(self, sql: str, *args, **kwargs):
        """参考 SQL 的独立执行：不计入业务 SQL 次数。"""
        self.reference_executions += 1
        return self._source.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._source, name)


def _where_leaf_needles(reference: str) -> list[str]:
    """参考 SQL 里 WHERE 的叶子谓词（含 pt 分区），按 hive 方言渲染成片段。

    成功取数必须真的兑现同一批谓词：只对逐组结果 `compare_result` 还不够，
    SQL 漏掉分区或筛选照样能跑出「看着正常」的数。解析失败返回空列表，
    不因参考 SQL 的写法差异误拦。
    """
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(reference, read="hive")
    except Exception:  # noqa: BLE001 - 参考 SQL 解析失败就不做谓词核对
        return []
    where = tree.args.get("where")
    if where is None:
        return []
    needles = []
    for node in where.walk():
        if not isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
                                 exp.In, exp.Like, exp.Is)):
            continue
        if any(isinstance(descendant, (exp.And, exp.Or)) for descendant in node.walk()):
            continue  # 只认叶子谓词，组合条件拆开逐个核
        needles.append(node.sql(dialect="hive"))
    return needles


def _sql_contains(sql: str, needle: str) -> bool:
    """执行 SQL 是否兑现了参考谓词片段（空白归一后包含）。

    两种归一：先按空白折叠比较；不行再去掉全部空白比较——参考 SQL 与编译
    SQL 对 `IN ('a', 'b')` 与 `IN ('a','b')` 的逗号后空格写法不同，两者
    是同一个谓词。`col = 'v'` 还允许兑现为 `col IN (..., 'v', ...)`：
    卡片声明的枚举过滤（如 order_type）会渲染成 IN 列表，值覆盖即视为兑现。
    """
    flat = " ".join((sql or "").split())
    flat_needle = " ".join(needle.split())
    if flat_needle in flat:
        return True
    stripped = re.sub(r"\s+", "", sql or "")
    stripped_needle = re.sub(r"\s+", "", needle)
    if stripped_needle in stripped:
        return True
    match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*'([^']*)'", flat_needle)
    if match:
        column, value = match.groups()
        for inner in re.finditer(rf"\b{re.escape(column)}\s+IN\s*\((.*?)\)", flat):
            items = [item.strip().strip("'") for item in inner.group(1).split(",")]
            if value in items:
                return True
    return False


def load_cases(day: date, apps: list[str]) -> list[dict]:
    context = {
        "date": day.isoformat(), "pt": day.strftime("%Y%m%d"),
        "start7": (day - timedelta(days=6)).isoformat(),
        "start_pt": (day - timedelta(days=6)).strftime("%Y%m%d"),
        "app1": apps[0], "app2": apps[1],
    }

    def render(value):
        if isinstance(value, str):
            return value.format_map(context)
        if isinstance(value, list):
            return [render(item) for item in value]
        if isinstance(value, dict):
            return {
                key: item.format_map({k: v.replace("'", "''") for k, v in context.items()})
                if key == "reference" else render(item) for key, item in value.items()
            }
        return value

    return render(json.loads(CASES.read_text(encoding="utf-8"))["cases"])


def compare_result(result, expected, metric: str, *, ordered: bool = False) -> bool:
    if result.result is None or result.card is None or result.card.metric != metric:
        return False
    actual = result.result
    if actual.row_count != len(expected):
        return False
    if not len(expected):
        # 预期空结果也检查状态：pipeline 的契约是「空结果是明确的失败，不是 0」
        # ——ok 必须为 False 且带说明，不能把 0 行当成功结果汇报。执行器失败
        # （ok=False 但 result 为 None）在上面已被拦下，与这里不是一回事。
        return not result.ok and bool(result.message)
    if not result.ok or any(column not in actual.columns for column in expected.columns):
        return False
    indexes = [actual.columns.index(column) for column in expected.columns]
    left = [[row[index] for index in indexes] for row in actual.rows]
    clean = expected.astype(object).where(expected.notna(), None)
    right = [list(row) for row in clean.itertuples(index=False, name=None)]
    if not ordered:
        left.sort(key=lambda row: tuple(str(value) for value in row))
        right.sort(key=lambda row: tuple(str(value) for value in row))
    for a, b in zip(left, right, strict=True):
        for x, y in zip(a, b, strict=True):
            if x is None or y is None:
                if x is not y:
                    return False
            elif isinstance(x, Number) and isinstance(y, Number):
                if not math.isclose(float(x), float(y), rel_tol=1e-9, abs_tol=1e-6):
                    return False
            elif str(x) != str(y):
                return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("fixture", "odps"), default="fixture")
    parser.add_argument(
        "--mode", choices=("knowledge", "ossie", "mcs", "all"), default="all",
        help="all 回放全部模式；mcs 只跑已启用指标的用例",
    )
    parser.add_argument("--date", type=date.fromisoformat, default=date(2026, 9, 25))
    parser.add_argument("--apps", nargs=2, default=["haven", "sitin"])
    parser.add_argument("--cases", nargs="*", help="只运行指定 id，省略时跑全部")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    with tempfile.TemporaryDirectory(prefix="qiuliwa-evaluation-") as state, ExitStack() as cleanup:
        os.environ["QIULIWA_DATA_DIR"] = state
        for key in ("QIULIWA_LARK_WEBHOOK", "QIULIWA_LARK_APP_ID", "QIULIWA_LARK_APP_SECRET",
                    "QIULIWA_LARK_NOTIFY_TO"):
            os.environ[key] = ""
        from src import pipeline
        from src.audit import default_log
        from src.conversation import Conversation
        from src.datasource import build_datasource
        from src.kb import KnowledgeBase
        from src.llm import build_llm, public_error_text
        from src.mcs import get_mcs_catalog
        from src.ossie import get_ossie_kb

        cleanup.callback(default_log().close)

        cases = load_cases(args.date, args.apps)
        if args.cases:
            missing = set(args.cases) - {case["id"] for case in cases}
            if missing:
                parser.error("没有这些用例：" + ", ".join(sorted(missing)))
            cases = [case for case in cases if case["id"] in args.cases]
        modes = ("knowledge", "ossie", "mcs") if args.mode == "all" else (args.mode,)
        catalogs = {"knowledge": KnowledgeBase, "ossie": get_ossie_kb, "mcs": get_mcs_catalog}
        raw_source, llm = build_datasource(args.source), build_llm()
        source = _CountingSource(raw_source)
        report = {"source": args.source, "date": args.date.isoformat(), "cases": []}
        target = args.report or ROOT / "output" / f"evaluation-{args.source}-{int(time.time())}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        for mode in modes:
            kb = catalogs[mode]()
            mode_cases = cases
            if mode == "mcs":
                metrics = {card.metric for card in kb.cards}
                mode_cases = [
                    case for case in cases
                    if all(sample["metric"] in metrics for sample in [case, *case.get("followups", [])])
                ]
                skipped = [case["id"] for case in cases if case not in mode_cases]
                if args.mode == "mcs" and (not mode_cases or (args.cases and skipped)):
                    parser.error("mcs 未启用这些用例需要的指标：" + "、".join(skipped))
                if skipped:
                    print("mcs 跳过未启用指标的用例：" + "、".join(skipped), flush=True)
            for case in mode_cases:
                conversation = Conversation()
                for turn, sample in enumerate([case, *case.get("followups", [])]):
                    started = time.monotonic()
                    record = {"id": case["id"], "turn": turn, "mode": mode, "question": sample["question"]}
                    try:
                        before = source.business_executions
                        result = pipeline.run(
                            sample["question"], structured=True, kb=kb, datasource=source, llm=llm,
                            today=args.date + timedelta(days=1), conversation=conversation,
                            output_dir=Path(state) / "charts", source="query-evaluation",
                        )
                        business_executions = source.business_executions - before
                        record["executions"] = business_executions
                        expected = None if sample.get("expect") == "refuse" else source.execute_reference(
                            sample["reference"], deadline=time.monotonic() + 180,
                        )
                        record["reference_executions"] = source.reference_executions
                        if expected is None:
                            # 期望澄清：澄清状态（ok=False、无结果、有说明）+ 业务
                            # SQL 执行 0 次同时成立才算拒答通过。调用执行器后才
                            # 失败（executions > 0）是执行失败，不是拒答。
                            passed = (
                                not result.ok
                                and result.result is None
                                and bool(result.message)
                                and business_executions == 0
                            )
                            outcome = (
                                "refused" if passed
                                else "execution_failure" if business_executions
                                else "unexpected_success"
                            )
                        else:
                            passed = compare_result(
                                result, expected, sample["metric"], ordered=sample.get("ordered", False),
                            )
                            missing_predicates = []
                            if passed and result.sql:
                                missing_predicates = [
                                    needle for needle in _where_leaf_needles(sample["reference"])
                                    if not _sql_contains(result.sql, needle)
                                ]
                                passed = not missing_predicates
                            record["missing_predicates"] = missing_predicates
                            outcome = "empty" if passed and result.result.row_count == 0 else (
                                "correct" if passed else "failed"
                            )
                        record.update(
                            passed=passed, outcome=outcome,
                            sql=result.sql,
                            conditions=result.conditions.model_dump() if result.conditions else None,
                            message=result.message, rows=result.result.rows if result.result else None,
                            reference=sample.get("reference"),
                            expected_rows=expected.to_dict("records") if expected is not None else None,
                        )
                    except Exception as error:  # noqa: BLE001 - 单个用例失败仍要完成其余回放并留档
                        record.update(passed=False, outcome="failed", error=public_error_text(error))
                    record["seconds"] = round(time.monotonic() - started, 2)
                    report["cases"].append(record)
                    target.write_text(
                        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8",
                    )
                    print(json.dumps({key: record[key] for key in (
                        "id", "turn", "mode", "passed", "outcome", "seconds",
                    )}, ensure_ascii=True), flush=True)
        passed = sum(record["passed"] for record in report["cases"])
        print(f"{passed}/{len(report['cases'])} passed; report: {target}", flush=True)
        return 0 if passed == len(report["cases"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
