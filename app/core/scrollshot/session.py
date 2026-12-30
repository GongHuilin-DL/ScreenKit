"""滚动截图会话：滚动-截图-拼接循环，含自适应等待、位置/内容双重到底判定。

A5: 采集每帧对应的累计滚轮格数，交给 Stitcher 标定像素/格并做滚动先验；
A6: 判定到底后不再发送滚轮指令（少一次无谓等待，也不会把页面滚过头）；
A7: "滚动位置 + 内容哈希"双重到底判定，跑满 max_frames 时给出截断提示；
B3: 帧缓存统一为 BGR 三通道常驻，不再保留无用的 alpha 通道；
B4: 滚动后通过判稳回调自适应等待，画面静止即刻抓下一帧。
"""
from __future__ import annotations

import threading
import time

import numpy as np

from app.core.capture.screen_capture import ScreenCapture
from app.core.models import Rect
from app.core.scrollshot import motion
from app.core.scrollshot.scroller import Scroller
from app.core.scrollshot.stitcher import MatchStrategy, Stitcher
from app.infra.logger import get_logger

logger = get_logger("scrollshot.session")

# A4 校准：帧数据由 BGRA 改为 BGR，原阈值 1.5 需除以 0.75
_STATIC_DIFF_THRESHOLD = 2.0
_STATIC_STREAK_TO_STOP = 3
# A7 双重判定阈值
_SETTLE_CHANGED_RATIO = 0.002     # 变化像素占比 0.2%（抗闪烁光标）
_MIN_HASH_LCS = 20                # 哈希候选至少有 20 行连续匹配才算"真的滚动了"
_MIN_STOP_SHIFT = 2               # 估计滚动量 <=2 行视为位置不再变化
_MIN_NEW_HASH_ROWS = 3            # 新增行哈希数 <=3 视为无新内容


class ScrollShotSession:
    def __init__(
        self,
        region: Rect,
        scroller: Scroller = None,
        stitcher: Stitcher = None,
        max_frames: int = 50,
        stable_threshold: float = 2.0,
        strategy=MatchStrategy.BALANCED,
    ) -> None:
        self.region = region
        self.scroller = scroller or Scroller()
        self.stitcher = stitcher or Stitcher(strategy=strategy)
        self.max_frames = max_frames
        self.stable_threshold = stable_threshold

        self._stop_event = threading.Event()
        self._thread = None
        self._result = None
        self._error = None
        self._frames = []
        self._scroll_positions = []      # 每帧的累计滚轮格数（A5）
        self._truncated = False           # 是否跑满 max_frames（A7）
        self._progress_callback = None

    @property
    def truncated(self) -> bool:
        return self._truncated

    def set_progress_callback(self, callback):
        self._progress_callback = callback

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("滚动截图会话已在运行")
        self._stop_event.clear()
        self._result = None
        self._error = None
        self._frames = []
        self._scroll_positions = []
        self._truncated = False
        self._thread = threading.Thread(
            target=self._run, name="scrollshot-session", daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 30.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def wait(self, timeout: float = 90.0):
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        if self._error is not None:
            raise RuntimeError(f"滚动截图失败: {self._error}") from self._error
        return self._result

    def _notify(self, message: str, count: int | None = None) -> None:
        if self._progress_callback:
            self._progress_callback(count if count is not None else len(self._frames), message)

    def _run(self) -> None:
        try:
            self.scroller.scroll_to_top()
            base_notches = self.scroller.notches_sent
            static_streak = 0
            stop_streak = 0
            prev_fp = None
            prev_hash_set: set[int] | None = None
            settled_sample = None

            with ScreenCapture() as cap:
                def settle_callback() -> bool:
                    """B4：抓一次采样小图，用变化像素占比判定渲染是否静止。"""
                    nonlocal settled_sample
                    try:
                        shot = cap.grab(self.region)
                        small = np.ascontiguousarray(shot.image[::4, ::4, :3])
                        if settled_sample is None:
                            settled_sample = small
                            return False
                        ratio = motion.changed_pixel_ratio(settled_sample, small, step=1)
                        settled_sample = small
                        return ratio < _SETTLE_CHANGED_RATIO
                    except Exception:
                        return False

                for i in range(self.max_frames):
                    if self._stop_event.is_set():
                        break

                    frame = cap.grab(self.region)
                    bgr = np.ascontiguousarray(frame.image[:, :, :3])  # B3：三通道常驻
                    self._frames.append(bgr)
                    # 向下滚动为正，序列单调递增，语义即"滚动位置"
                    self._scroll_positions.append(float(base_notches - self.scroller.notches_sent))
                    fp = motion.compute_fingerprint(bgr)
                    self._notify(f"已捕获 {len(self._frames)} 帧")

                    should_stop = False
                    if prev_fp is not None:
                        diff = self._mean_abs_diff(self._frames[-2], bgr)
                        if diff < _STATIC_DIFF_THRESHOLD:
                            static_streak += 1
                        else:
                            static_streak = 0

                        # A7-1 滚动位置：由行哈希候选估计真实滚动量（O(H)，复用拼接器同款算法）
                        cands = motion.estimate_hash_candidates(prev_fp, fp, min_overlap=30)
                        est_shift = cands[0].shift if cands and cands[0].lcs >= _MIN_HASH_LCS else 0
                        # A7-2 内容哈希：本帧新增的、上一帧没见过的行指纹数量
                        curr_hash_set = set(fp.exact.tolist())
                        new_rows = (len(curr_hash_set - prev_hash_set)
                                    if prev_hash_set is not None else len(curr_hash_set))
                        position_stopped = est_shift <= _MIN_STOP_SHIFT
                        content_stopped = (new_rows <= _MIN_NEW_HASH_ROWS
                                           or diff < _STATIC_DIFF_THRESHOLD)

                        if position_stopped and content_stopped:
                            stop_streak += 1
                            logger.debug("到底判定 streak=%d (shift=%d, 新增行=%d, diff=%.2f)",
                                         stop_streak, est_shift, new_rows, diff)
                        else:
                            stop_streak = 0

                        if stop_streak >= _STATIC_STREAK_TO_STOP or static_streak >= _STATIC_STREAK_TO_STOP:
                            logger.info("滚动位置与内容哈希均无新内容，判定已到底 (streak=%d)",
                                        max(stop_streak, static_streak))
                            should_stop = True

                    prev_fp = fp
                    prev_hash_set = set(fp.exact.tolist())

                    # A6：到底判定后不再滚动；跑满最大帧数也不再滚动
                    if should_stop or self._stop_event.is_set():
                        break
                    if i == self.max_frames - 1:
                        self._truncated = True
                        msg = (f"⚠️ 已达到最大帧数 {self.max_frames}，长图可能被截断；"
                               "可调小滚动步长或增大最大帧数后重试")
                        logger.warning(msg)
                        self._notify(msg)
                        break

                    self.scroller.scroll_once(settle_callback=settle_callback)

            if len(self._frames) < 2:
                raise RuntimeError("只捕获到 1 帧，无法拼接。请确认目标窗口可滚动且鼠标位于窗口内。")

            if len(self._frames) <= 2:
                logger.warning(
                    "滚动截图仅捕获 %d 帧。如果这不是一个很短的页面，"
                    "滚动很可能未真正生效。请检查：\n"
                    "  1. 鼠标是否位于目标窗口内容区域\n"
                    "  2. 目标窗口是否已获得焦点\n"
                    "  3. 目标页面是否确实可滚动",
                    len(self._frames),
                )

            self._result = self.stitcher.stitch(self._frames, self._scroll_positions)
            if self._result is not None:
                # 让上层 UI 也能读到"可能被截断"的状态
                try:
                    self._result.info["screenkit_truncated"] = self._truncated
                except Exception:
                    pass
            self._notify(f"拼接完成，共 {len(self._frames)} 帧")
            if self._truncated:
                # 不被"拼接完成"消息覆盖，UI 上始终能看到截断风险提示
                self._notify("⚠️ 已达到最大帧数，长图可能被截断")
            logger.info("滚动截图完成，共 %d 帧，拒绝 %d 帧，截断=%s",
                        len(self._frames), self.stitcher.skipped_frames, self._truncated)
        except BaseException as exc:
            self._error = exc
            logger.exception("滚动截图会话异常退出")
        finally:
            self._stop_event.set()

    @staticmethod
    def _mean_abs_diff(a, b) -> float:
        a = a[:, :, :3]
        b = b[:, :, :3]
        if a.shape != b.shape:
            return 999.0
        return float(np.mean(np.abs(a.astype(np.int16) - b.astype(np.int16))))
