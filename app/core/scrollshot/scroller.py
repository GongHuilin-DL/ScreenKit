"""滚动控制：win32api 直接发送 WM_MOUSEWHEEL，规避 pyautogui 在 Windows 上的已知缺陷。

B4 性能优化：等待时间从"固定 sleep"升级为"自适应判稳"——
滚动后在最长等待窗口内轮询画面变化像素占比，画面静止即刻返回，不再每次等满。
"""
from __future__ import annotations

import time

import win32api
import win32con

from app.infra.logger import get_logger

logger = get_logger("scrollshot.scroller")

WHEEL_DELTA = 120


class Scroller:
    """向鼠标当前所在窗口发送垂直滚动指令。

    step 与 pyautogui.scroll 语义一致：正数向上，负数向下。
    内部把"格数"换算为 WHEEL_DELTA 的倍数。
    notches_sent 累计发送的滚轮格数，供会话采集滚动位置先验。
    """

    def __init__(self, step: int = -5, wait_after_scroll: float = 0.5,
                 settle_poll: float = 0.04, min_wait: float = 0.03) -> None:
        if step == 0:
            raise ValueError("滚动步长不能为 0")
        self.step = step
        self.wait_after_scroll = wait_after_scroll
        self.settle_poll = settle_poll
        self.min_wait = min_wait
        self.notches_sent = 0

    def _wheel(self, notches: int) -> None:
        # 坐标传 (0, 0)：鼠标位置不变，滚动发生在当前位置
        win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, 0, 0, notches * WHEEL_DELTA, 0)
        self.notches_sent += notches

    def scroll_once(self, wait: float | None = None, settle_callback=None) -> None:
        """滚动一格并等待渲染稳定。

        wait 为最长等待秒数（None 用构造参数）；settle_callback 返回 True 表示画面已静止。
        回调不可用时退化为原有的固定等待，行为不变。
        """
        self._wheel(self.step)
        limit = self.wait_after_scroll if wait is None else wait
        if settle_callback is None:
            time.sleep(limit)
            return
        start = time.perf_counter()
        # 保底等待：给浏览器/渲染管线最基本的响应时间
        if self.min_wait > 0:
            time.sleep(min(self.min_wait, limit))
        while time.perf_counter() - start < limit:
            try:
                if settle_callback():
                    logger.debug("画面已稳定，提前结束等待 (%.3fs)", time.perf_counter() - start)
                    return
            except Exception:
                logger.debug("判稳回调异常，退化为固定等待", exc_info=True)
                break
            remaining = limit - (time.perf_counter() - start)
            if remaining <= 0:
                break
            time.sleep(min(self.settle_poll, remaining))
        logger.debug("等待窗口内未判稳，已等待 %.3fs", time.perf_counter() - start)

    def scroll_to_top(self, times: int = 30, interval: float = 0.05) -> None:
        """向上滚动足够多次，尽量回到页面顶部。"""
        for _ in range(times):
            self._wheel(abs(self.step) * 3)
            time.sleep(interval)
        time.sleep(0.4)  # 回顶后给页面一点渲染时间
