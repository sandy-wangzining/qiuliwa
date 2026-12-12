"""刷新事件日活/月活卡片里的 app_name 取值快照。

`dau` / `mau` / `dau_global` / `mau_global` 的 app 维度带 `values` 白名单；
新上架 app 不在快照里时，按它筛选会被明确拒绝。这个脚本从生产埋点表
`dwd_byteplus_event_hi` 取最近 30 天出现过的 app_name，去掉 `rangers_1952_`
前缀，重写四张卡片的 `values` 行。

用法：
    .venv/Scripts/python.exe scripts/sync_event_apps.py
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.datasource import build_datasource  # noqa: E402

CARDS = ROOT / "knowledge" / "metrics" / "sitin.md"


def event_apps() -> list[str]:
    today = datetime.now(ZoneInfo("America/New_York")).date()
    end = today - timedelta(days=1)
    start = end - timedelta(days=29)
    sql = (
        "SELECT DISTINCT app_name FROM sitindw.dwd_byteplus_event_hi "
        f"WHERE pt >= '{start:%Y%m%d}00' AND pt <= '{end:%Y%m%d}23' "
        "AND event = 'app_launch'"
    )
    frame = build_datasource().execute(sql)
    names = {
        str(value).strip().removeprefix("rangers_1952_")
        for value in frame.iloc[:, 0]
        if str(value).strip()
    }
    return sorted(names)


def rewrite(path: Path, values: list[str]) -> int:
    lines = path.read_text(encoding="utf-8").splitlines()
    replaced = 0
    cursor = 0
    while cursor < len(lines):
        if lines[cursor].strip() != "- name: app_name":
            cursor += 1
            continue
        # 只改事件卡：后面第 2 行是 regexp_replace(app_name, ...) 的表达式。
        window = lines[cursor:cursor + 6]
        if not any("regexp_replace(app_name" in line for line in window):
            cursor += 1
            continue
        for offset, line in enumerate(window):
            if line.strip().startswith("values: ["):
                indent = line[: len(line) - len(line.lstrip())]
                lines[cursor + offset] = f"{indent}values: [{', '.join(values)}]"
                replaced += 1
                break
        cursor += 1
    if replaced:
        from src.sync_schema import write_text_atomic

        write_text_atomic(path, "\n".join(lines) + "\n")
    return replaced


def main() -> int:
    values = event_apps()
    if not values:
        print("埋点表最近 30 天没有 app_launch，未修改", file=sys.stderr)
        return 1
    count = rewrite(CARDS, values)
    print(f"更新 {count} 张事件卡的 app values，共 {len(values)} 个 app")
    if count == 0:
        print("没有找到带 regexp_replace(app_name) 的 app 维度", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
