"""阻塞调用的整轮截止时间、取消信号与实际在途上限。"""

import threading
import time
from queue import Empty, Queue


class DeadlineExceeded(TimeoutError):
    pass


class CallCancelled(RuntimeError):
    pass


_IN_FLIGHT = threading.BoundedSemaphore(16)
_POLL_SECONDS = 0.05


def remaining(deadline, cancelled) -> float:
    value = deadline - time.monotonic()
    if value <= 0:
        raise DeadlineExceeded("本轮处理时间已达上限，不再发起新调用。")
    if cancelled():
        raise CallCancelled("已取消（客户端断开连接）。")
    return value


def run_bounded(call, deadline, cancelled):
    # 同步 SDK 不能被强制终止，在途调用保留槽位直到真正结束，避免超时后线程无限增长。
    while not _IN_FLIGHT.acquire(timeout=min(_POLL_SECONDS, remaining(deadline, cancelled))):
        pass
    queue: Queue = Queue(maxsize=1)

    def work():
        try:
            remaining(deadline, cancelled)
            queue.put((True, call()))
        except BaseException as error:  # noqa: BLE001 - 将工作线程的异常交还调用方
            queue.put((False, error))
        finally:
            _IN_FLIGHT.release()

    try:
        threading.Thread(target=work, name="bounded-request", daemon=True).start()
    except BaseException:
        _IN_FLIGHT.release()
        raise
    while True:
        try:
            ok, value = queue.get(timeout=min(_POLL_SECONDS, remaining(deadline, cancelled)))
        except Empty:
            continue
        remaining(deadline, cancelled)
        if ok:
            return value
        raise value
