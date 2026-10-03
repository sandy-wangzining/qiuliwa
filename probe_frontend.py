"""临时探针：把 index.html 的脚本装进真浏览器，直接调那两个新函数看输出。用完即删。"""

import pathlib
import sys

from playwright.sync_api import sync_playwright

html = pathlib.Path("static/index.html").read_text(encoding="utf-8")
script = html.split("<script>", 1)[-1].rsplit("</script>", 1)[0]

JS = """() => {
  const cols = ['app_name', 'amount', 'note'];
  const rows = [['haven', 1234.5, 'a,b'], ['sugo', null, 'say "hi"'], ['x', 3, 'L1\\nL2']];
  return {csv: csvText(cols, rows), md: markdownTable(cols, rows)};
}"""

with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page()
    page.set_content("<html><body></body></html>")
    page.add_script_tag(content=script)
    out = page.evaluate(JS)
    browser.close()

print("--- CSV ---")
print(out["csv"])
print("--- Markdown ---")
print(out["md"])

ok = (
    out["csv"].splitlines()[0] == "app_name,amount,note"
    and '"a,b"' in out["csv"]
    and '"say ""hi"""' in out["csv"]
    and '"L1' in out["csv"]                       # 含换行的字段要引起来
    and out["md"].splitlines()[1] == "| --- | --- | --- |"
    and "| haven | 1234.5 | a,b |" in out["md"]
    and "| sugo |  |" in out["md"]                # null 渲染成空单元格
)
print("\n规则都对 ✓" if ok else "!! 有不对的地方")
sys.exit(0 if ok else 1)
