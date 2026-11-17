"""启动前的端口探测：必须探 **uvicorn 真正要绑的那个地址**。

## 踩到的坑（2026-11-16 实测）

服务已经在 `127.0.0.1:18050` 上跑着，再起一个实例：`run.py` 的探测绑的是
`("", port)`（即 `0.0.0.0:18050`），在 Windows 上**照样绑得上**，于是那句
"端口 18050 用不了……换一个 --port"根本没机会打印，用户看到的是 uvicorn 的：

    ERROR: [Errno 10048] error while attempting to bind on address ('127.0.0.1', 18050)

`127.0.0.1` 和 `0.0.0.0` 在 Windows 上是两个不同的绑定——探测地址和监听地址
不一致，探测就只是自我安慰。修法是让 `port_available()` 接收 host，按 host 探。
"""

from __future__ import annotations

import socket
from urllib.parse import urlsplit

import pytest

from run import browse_url, port_available


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "2001:db8::1"])
def test_浏览地址能正确解析主机和端口(host):
    parsed = urlsplit(browse_url(host, 18050))
    assert parsed.hostname == host
    assert parsed.port == 18050


def _listening_socket(host: str = "127.0.0.1") -> tuple[socket.socket, int]:
    """占住一个空闲端口，返回 (socket, 端口)。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((host, 0))
    sock.listen(1)
    return sock, sock.getsockname()[1]


def test_端口已被监听时探测说不可以用():
    """服务正在这个地址上跑——第二个实例必须被挡住并给出人话提示。"""
    sock, port = _listening_socket()
    try:
        assert port_available("127.0.0.1", port) is False
    finally:
        sock.close()


def test_空闲端口探测说可以用():
    """探完就放手的端口，探测不该留下占用（否则下一次启动会莫名失败）。"""
    sock, port = _listening_socket()
    sock.close()
    assert port_available("127.0.0.1", port) is True
    # 连探两次：第一次若没释放，第二次就会说不可用
    assert port_available("127.0.0.1", port) is True


def test_通配地址按全部网卡探():
    """`--host 0.0.0.0` 时探的应是全部网卡：端口空闲就该说可用。"""
    sock, port = _listening_socket()
    sock.close()
    assert port_available("0.0.0.0", port) is True
