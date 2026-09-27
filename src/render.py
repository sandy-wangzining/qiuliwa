"""服务端出图：把 chart.py 生成的 HTML 截成 PNG，供飞书等没法渲染 ECharts 的通道使用。

关键点：**输入是同一个 HTML 模板**。网页和飞书用同一份 option、同一份模板渲染，
两边的图必然一致——不会出现"网页上是一个样、飞书里是另一个样"。

Playwright 是可选依赖（`pip install playwright && playwright install chromium`）。
装不上就降级成纯文本回复，不影响给数。
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

VIEWPORT = {"width": 1280, "height": 900}


def is_available() -> bool:
    try:
        import playwright  # noqa: F401

        return True
    except ImportError:
        return False


def html_to_png(html_path: Path, png_path: Path | None = None) -> bytes:
    """把图表 HTML 渲染成 PNG 字节。失败抛异常，由调用方决定降级。"""
    from playwright.sync_api import sync_playwright

    if not html_path.exists():
        raise FileNotFoundError(f"图表 HTML 不存在：{html_path}")

    if png_path is None:
        png_path = html_path.with_suffix(".png")

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport=VIEWPORT, device_scale_factor=2)
            # 本地文件要用 file:// URL，且模板里的 echarts.min.js 是相对路径，能正常加载
            page.goto(html_path.resolve().as_uri())
            page.wait_for_timeout(700)  # 等 ECharts 绘制完成
            page.screenshot(path=str(png_path), full_page=True)
        finally:
            browser.close()

    logger.info("图表已渲染为 PNG：%s", png_path)
    return png_path.read_bytes()
