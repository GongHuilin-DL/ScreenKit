"""状态栏：带分隔线，左侧状态文字，右侧录制计时（与悬浮条同步感知暂停）。"""
import time
import tkinter as tk
from tkinter import ttk


class StatusBar(ttk.Frame):
    def __init__(self, master):
        super().__init__(master, padding=(0, 0, 0, 0))

        # 顶部装饰线
        ttk.Separator(self, orient="horizontal").pack(fill="x")

        inner = ttk.Frame(self, padding=(28, 14, 28, 16))
        inner.pack(fill="x")

        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(
            inner, textvariable=self.status_var,
            foreground="#aaa", font=("Microsoft YaHei UI", 11),
        ).pack(side="left")

        self.timer_var = tk.StringVar(value="")
        self._timer_label = ttk.Label(
            inner, textvariable=self.timer_var,
            foreground="#ff5252", font=("Microsoft YaHei UI", 14, "bold"),
        )
        self._timer_label.pack(side="right")

        self._start_time = None
        self._after_id = None
        self._accumulated_time = 0.0   # 累计暂停时长
        self._pause_start = 0.0
        self._is_paused = False

    def set_status(self, text):
        self.status_var.set(text)

    def start_timer(self):
        self._start_time = time.perf_counter()
        self._accumulated_time = 0.0
        self._is_paused = False
        self._tick()

    def pause_timer(self):
        """C2：暂停时冻结计时，与 FloatingBar 的暂停语义保持一致。"""
        if self._start_time is None or self._is_paused:
            return
        self._is_paused = True
        self._pause_start = time.perf_counter()

    def resume_timer(self):
        if self._start_time is None or not self._is_paused:
            return
        self._accumulated_time += time.perf_counter() - self._pause_start
        self._is_paused = False

    def stop_timer(self):
        if self._after_id is not None:
            self.after_cancel(self._after_id)
            self._after_id = None
        self._start_time = None
        self._is_paused = False
        self._accumulated_time = 0.0
        self.timer_var.set("")

    def _tick(self):
        if self._start_time is None:
            return
        if not self._is_paused:
            elapsed = time.perf_counter() - self._start_time - self._accumulated_time
            minutes, seconds = divmod(int(elapsed), 60)
            self.timer_var.set(f"● {minutes:02d}:{seconds:02d}")
        self._after_id = self.after(200, self._tick)
