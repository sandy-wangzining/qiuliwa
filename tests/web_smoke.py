"""网页端冒烟：用真实浏览器点一遍，把踩过的坑都变成断言。

它**不进 pytest**，因为它需要一个跑着的服务和真实 LLM（和 acceptance_sql.py 同一个理由）。
用法：

    # 起一个本地实例（建议 fixture，零扫描成本）
    set QIULIWA_DATASOURCE=fixture && python run.py --port 18051

    # 另开一个终端
    python tests/web_smoke.py --url http://127.0.0.1:18051

覆盖的是**后端测试看不到的那些**（这条清单本身就是踩坑记录）：

  1. 单表有数据的问答：出现图表 + **直接可见的数据表**，且表里没有浮点尾巴
  2. 连着问第二句：按钮还能点（曾经 `gotResult` 作用域写错，聊一句就永久卡死）
  3. 多表指标按月：能出数（曾经一律拒绝，后来做成外层聚合）
  4. 「2026年每个月的总收入」：不会被路由成净营收（别名契约复核）
  5. 归因（问「为什么跌」）：模型写的 markdown **渲染成真表格**（不是整段等宽文本）、
     有综合结论、没有裸的 markdown 分隔行
  6. 失败路径（指标未录入）：卡片报错之后**仍然能继续提问**
  7. 「新会话」取消在途请求：按钮恢复、能继续提问
  8. 全程零 JS 报错
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    import io

    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

STATE_JS = """() => {
  const g = document.getElementById('go');
  let busyVal = null;
  try { busyVal = eval('busy'); } catch (e) { busyVal = 'n/a'; }
  // `.report` 是 markdown 报告（归因那种）；`.md-table` 是它渲染出来的表格。
  // 普通回答仍然是 `p.answer`，所以三个都要算进来。
  const answers = document.querySelectorAll(
    '.content p.answer, .content pre.plain, .content .report');
  const errs = document.querySelectorAll('.msg.err');
  return {
    go_disabled: g.disabled,
    input_enabled: !document.getElementById('q').disabled && !document.getElementById('q').readOnly,
    busy: busyVal,
    answers: answers.length,
    errors_on_page: errs.length,
    tables: document.querySelectorAll('div.datatable table').length,
    rows: document.querySelectorAll('div.datatable table tbody tr').length,
    report_tables: document.querySelectorAll('.content .md-table table').length,
    report_rows: document.querySelectorAll('.content .md-table table tbody tr').length,
    canvases: document.querySelectorAll('.chart-pane canvas').length,
  };
}"""


class Smoke:
    def __init__(self, page) -> None:
        self.page = page
        self.js_errors: list[str] = []
        self.failures: list[str] = []
        self.checks = 0

    # ---- 断言工具：失败不中断，最后统一报 ----
    def check(self, ok: bool, what: str, detail: str = "") -> None:
        self.checks += 1
        mark = "✓" if ok else "✗"
        print(f"    {mark} {what}" + (f"  —— {detail}" if detail and not ok else ""))
        if not ok:
            self.failures.append(f"{what}{('：' + detail) if detail else ''}")

    def state(self) -> dict:
        return self.page.evaluate(STATE_JS)

    def ask(self, question: str, expect_answers: int, timeout: int = 120_000) -> dict:
        self.page.fill("#q", question)
        self.page.click("#go", timeout=15_000)
        self.page.wait_for_function(
            "document.querySelectorAll('.content p.answer, .content pre.plain,"
            f" .content .report').length >= {expect_answers}",
            timeout=timeout,
        )
        self.page.wait_for_timeout(1200)
        return self.state()

    def table_text(self) -> str:
        return self.page.eval_on_selector_all(
            "div.datatable table tbody tr", "rows => rows.map(r => r.textContent).join('\\n')"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="网页端冒烟")
    parser.add_argument("--url", default="http://127.0.0.1:18051", help="服务地址")
    args = parser.parse_args(argv)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("需要 playwright：uv pip install playwright && playwright install chromium")
        return 2

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1000, "height": 1200})
        smoke = Smoke(page)
        page.on("pageerror", lambda e: smoke.js_errors.append(str(e)))
        page.on(
            "console",
            lambda m: smoke.js_errors.append(f"console.error: {m.text}") if m.type == "error" else None,
        )

        page.goto(args.url, wait_until="networkidle")
        print("1) 单表有数据的问答")
        st = smoke.ask("昨天各产品的通话收入", expect_answers=1)
        smoke.check(st["canvases"] >= 1, "出了图表", str(st))
        smoke.check(st["tables"] >= 1 and st["rows"] > 1, "数据表直接可见", str(st))
        body = smoke.table_text()
        smoke.check(
            not re.search(r"\d\.\d{6,}", body),
            "表里没有浮点尾巴（如 479.23859999999996）",
            body[:120],
        )
        smoke.check(st["input_enabled"] and st["busy"] is False, "输入框可用、busy 已复位", str(st))

        print("2) 连着问第二句")
        st = smoke.ask("近7天各产品的通话收入", expect_answers=2)
        smoke.check(st["answers"] == 2 and st["tables"] == 2, "第二轮正常出结果", str(st))
        smoke.check(st["input_enabled"] and st["busy"] is False, "问了第二句之后输入框仍然可用", str(st))

        print("3) 多表指标按月")
        st = smoke.ask("2026年每月的退款率", expect_answers=3)
        smoke.check(st["answers"] == 3 and st["input_enabled"], "月度退款率能出数（不再被拦）", str(st))

        print("4) 你原话那句（总收入 / 按月）")
        before = st["answers"]
        st = smoke.ask("查一下2026年每个月的总收入，不分app，按月汇总就行", expect_answers=before + 1)
        text = page.inner_text("body")
        smoke.check(st["answers"] == before + 1, "出结果了", str(st))
        # 支付金额的口径写的是"支付成功"，净营收写的是"减去退款"——用它区分有没有被误路由
        smoke.check("支付成功" in text, "命中的是支付金额（不是净营收）", text[-300:])

        print("5) 归因：问「为什么跌」，报告要渲染成真表格")
        before = st["answers"]
        st = smoke.ask("2026-09-20到2026-09-25的通话订单为什么跌", expect_answers=before + 1)
        smoke.check(st["answers"] == before + 1, "出结果了", str(st))
        # **这条是这次改动的主目的**：模型写的 markdown 必须渲染成真表格。
        # 以前是把整段塞进 <pre>，表格线是竖线、列对不齐，而思语那边是真表格。
        smoke.check(st["report_tables"] >= 1, "报告里的表格渲染成了真表格", str(st))
        smoke.check(st["report_rows"] >= 2, "报告表格里有数据行", str(st))
        report = page.inner_text(".content .report")
        # 报告走的是思语 data-insight 那份五段模板（它的「必须严格遵守」写在
        # SKILL.md 里）——后两段是「洞察发现」与「建议措施」。
        # 注意别照某一张截图的措辞写断言（「✅ 综合结论」是模型临场加的小标题，
        # 不是模板的一部分），那样模板一换测试就会误报。
        smoke.check(
            "建议措施" in report or "洞察发现" in report, "有模板要求的后半段", report[-200:]
        )
        # 报告里不该再有裸的 markdown 表头（渲染没生效时它会原样显示）
        smoke.check("| --- |" not in report and "| --- |" not in page.inner_text("body"),
                    "没有裸的 markdown 分隔行")
        smoke.check(not re.search(r"\d\.\d{6,}", report), "报告里没有浮点尾巴", report[:200])
        smoke.check(st["input_enabled"] and st["busy"] is False, "输入框可用、busy 已复位", str(st))

        print("6) 失败路径之后还能继续提问")
        before = st["answers"]
        st = smoke.ask("昨天的测试用不存在指标是多少", expect_answers=before + 1)
        smoke.check(st["errors_on_page"] >= 1, "未录入指标时页面按错误样式显示", str(st))
        smoke.check(st["input_enabled"] and st["busy"] is False, "失败之后输入框仍然可用", str(st))
        before = st["answers"]
        st = smoke.ask("有哪些指标可以用", expect_answers=before + 1)
        smoke.check(st["answers"] == before + 1, "失败之后还能继续提问", str(st))

        print("7) 「新会话」取消在途请求")
        page.fill("#q", "2026年每个月的总收入，不分app，按月汇总就行")
        page.click("#go", timeout=15_000)
        page.wait_for_timeout(600)
        page.click("#new", timeout=10_000)
        page.wait_for_timeout(4000)
        st = smoke.state()
        smoke.check(st["input_enabled"] and st["busy"] is False, "取消后输入框恢复", str(st))
        st = smoke.ask("有哪些表", expect_answers=1)
        smoke.check(st["answers"] >= 1 and st["input_enabled"], "取消之后还能继续提问", str(st))

        print("8) JS 报错")
        smoke.check(not smoke.js_errors, "全程零 JS 报错", str(smoke.js_errors[:3]))
        browser.close()

    print()
    if smoke.failures:
        print(f"✗ {len(smoke.failures)}/{smoke.checks} 项没过：")
        for item in smoke.failures:
            print(f"  · {item}")
        return 1
    print(f"✓ {smoke.checks} 项全过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
