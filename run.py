#!/usr/bin/env python3
"""启动网页服务。

启动后会打印**能点开的**地址：绑 0.0.0.0 是为了让局域网能连，
但 0.0.0.0 本身不是任何主机，浏览器打开会失败。照打印出来的那个用。

与 siyu 家族一致的取舍：uvicorn 收到 SIGTERM 后要把在途的 SSE 跑完再退出，
否则前端会看到 `transfer closed with outstanding read data`。
编排层（supervisor / systemd / K8s）请保证 SIGTERM 后的等待时长不小于
timeout_graceful_shutdown，别过早 SIGKILL。
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# 解释器自检。
#
# 在 PyCharm 里点运行最常见的一种失败是：项目解释器指向了系统 Python 或 Anaconda，
# 而依赖（pyodps / pydantic-settings / …）装在项目自带的 .venv 里。
# 那时抛的是 "ModuleNotFoundError: No module named 'pyodps'"，看不出该改哪儿。
#
# 这里把**整条导入链**都包住，直接说清楚"用哪个解释器"和"去哪儿改"。
# 只包 uvicorn 是不够的——Anaconda 里恰好有 uvicorn，会在更后面才炸。
# ---------------------------------------------------------------------------
try:
    import socket

    import uvicorn

    from src.config import load_settings
except ModuleNotFoundError as exc:  # pragma: no cover - 只在解释器选错时走到
    here = Path(__file__).resolve().parent
    good = here / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    sys.exit(
        f"\n跑不起来：当前解释器里缺少 {exc.name}。\n"
        f"  当前解释器  {sys.executable}\n"
        f"  应该用它    {good}\n\n"
        f"PyCharm 里改：Settings → Project: {here.name} → Python Interpreter →\n"
        f"  Add Interpreter → Existing → 选上面那个路径\n"
        f"或者直接跑：{good} {here / 'run.py'}\n"
    )

# 日志走 stdout，不走 stderr。
#
# logging 默认写 stderr，而**编辑器和 IDE 普遍把 stderr 整片标红**——
# 于是一堆正常 INFO 在 PyCharm 里看着像满屏报错。uvicorn 自带的日志也是往
# stderr 写的，所以下面 uvicorn.run 要显式传 log_config 换到 stdout。
class _RedactQueryToken(logging.Filter):
    """把访问日志里的 `?token=…` 抹成 `?token=***`。

    `?token=` 是留给手测的兜底（浏览器里没法手工加请求头），但它会**原样进访问日志**、
    浏览器历史和 Referer 头——被记下来的令牌就不再是秘密了。这里只管日志，
    请求本身照常处理：要拦的话会连正常登录一起拦掉。
    """

    _PATTERN = re.compile(r"(token=)[^&\s\"']+", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                self._PATTERN.sub(r"\1***", item) if isinstance(item, str) else item
                for item in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                key: (self._PATTERN.sub(r"\1***", value) if isinstance(value, str) else value)
                for key, value in record.args.items()
            }
        return True


LOG_CONFIG: dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "redact_token": {"()": _RedactQueryToken},
    },
    "formatters": {
        "default": {
            "()": "uvicorn.logging.DefaultFormatter",
            "fmt": "%(levelname)s:     %(message)s",
            "use_colors": True,
        },
        "app": {
            "format": "%(asctime)s [%(levelname)s] %(name)s %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "default": {
            "formatter": "default",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
        },
        "app": {
            "formatter": "app",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
        },
        # 访问日志单独一个 handler：只有它需要抹掉 `?token=…`（见 `_RedactQueryToken`）
        "access": {
            "formatter": "default",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "filters": ["redact_token"],
        },
    },
    "loggers": {
        "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
        "uvicorn.error": {"level": "INFO"},
        "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
        # 本项目的 logger（src.*）沿用可检索的格式，同样走 stdout
        "src": {"handlers": ["app"], "level": "INFO", "propagate": False},
    },
}


def browse_url(host: str, port: int) -> str:
    """给出一个**能点开**的地址。

    监听地址和访问地址不是一回事：绑 0.0.0.0 是为了让局域网其它机器也能连，
    但 0.0.0.0 本身不是任何一台主机的地址，浏览器打开只会报错。
    """
    if host in ("0.0.0.0", "::", ""):
        return f"http://127.0.0.1:{port}/"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}/"


def port_available(host: str, port: int) -> bool:
    """`host:port` 现在能不能绑上（= 服务能不能起来）。

    **必须探 uvicorn 真正要绑的那个地址。** Windows 上 `0.0.0.0:18050` 和
    `127.0.0.1:18050` 是两个不同的绑定：服务已经在 127.0.0.1 上跑着时，
    探 `("", port)`（= 0.0.0.0）照样绑得上——于是启动前的那段"友好提示"
    形同虚设，用户看到的仍是 uvicorn 的
    `[Errno 10048] error while attempting to bind on address ('127.0.0.1', 18050)`
    （2026-11-16 实测：起第二个实例时探测说没事，随后 bind 失败）。

    不设 `SO_REUSEADDR`：Windows 上它允许绑定已被占用的端口，探测就失效了。
    """
    wildcard = host in ("0.0.0.0", "::", "")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    probe = socket.socket(family, socket.SOCK_STREAM)
    try:
        probe.bind(("" if wildcard else host, port))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def main(argv: list[str] | None = None) -> int:
    settings = load_settings()
    parser = argparse.ArgumentParser(description="启动 qiuliwa 网页服务")
    parser.add_argument("--host", default=settings.host)
    parser.add_argument("--port", type=int, default=settings.port)
    parser.add_argument("--reload", action="store_true", help="开发时热重载")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s %(message)s",
        stream=sys.stdout,
    )

    # 端口先探一次：uvicorn 绑不上时会**先把日志和"浏览器打开这个地址"打出去**，
    # 再报一句 bind 失败退出（码 3）。于是排障表让人搜的 `service_started` 在启动失败时
    # 照样出现，"用这个地址"也已经打给用户了——一次典型的"看起来启动成功"。
    if not port_available(args.host, args.port):
        print(
            f"端口 {args.port} 用不了（{args.host}:{args.port} 已被占用）。"
            f"换一个：--port {args.port + 1}，"
            f"或先停掉占着它的进程（Windows: netstat -ano | findstr :{args.port}）",
            file=sys.stderr,
        )
        return 1

    # 让 web.py 的启动日志能拿到真实端口（get_settings 带缓存，拿不到 --port 的覆盖值）
    os.environ["QIULIWA_ACTUAL_PORT"] = str(args.port)

    print("qiuliwa 启动中…")
    print(f"  数据源    {settings.datasource}")
    print(f"  浏览器打开 {browse_url(args.host, args.port)}    ← 用这个")
    if args.host in ("0.0.0.0", "::"):
        print(f"  （监听 {args.host}:{args.port}，局域网内其它机器用本机 IP 访问）")
    uvicorn.run(
        "src.web:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        timeout_keep_alive=600,
        timeout_graceful_shutdown=600,
        log_config=LOG_CONFIG,
        # **不接受代理转发头改写来源地址。** uvicorn 默认 `proxy_headers=True` 且
        # `forwarded_allow_ips="127.0.0.1,::1"`——直连对端是本机时（同机 nginx 反代
        # 就是这种），它会用请求头里的 `X-Forwarded-For` 重写 `scope["client"]`。
        # 而 `web.require_token` 在**没配令牌**时正是拿 `request.client.host`
        # 判"是不是本机来源"：一条 `X-Forwarded-For: 127.0.0.1` 就能拿到全部数据
        # （历史问答、完整 SQL、经营数字）。关掉它，本机判定就只信 TCP 对端。
        #
        # 真要放在反代后面，正确做法是**配上 `QIULIWA_API_TOKEN`**（鉴权走令牌，
        # 不依赖来源地址），而不是把来源地址交给请求头。
        proxy_headers=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
