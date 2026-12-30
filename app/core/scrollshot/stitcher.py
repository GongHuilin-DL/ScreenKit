"""滚动截图拼接器：固定元素剥离 + 多策略匹配 + 先验/峰值裁决 + 增量合成。

设计要点（相对初版的结构性升级）：
    - offset 统一为"重叠高度"（curr 的拼接起点），真实滚动量 = h - offset；
    - 固定顶部/右侧区域由多帧一致性投票得到会话常量，并允许逐帧平滑更新（A2）；
    - 右侧裁剪完全由检测结果决定，不再无条件裁掉 20 列（A1）；
    - 内部图像统一 BGR 三通道，alpha 不参与任何差异计算，阈值按此重新校准（A4）；
    - 行签名由 O(H²) 扫描升级为"双级行哈希投票 + LCS + FFT 相位相关"组合（B1/B2/B5）；
    - 峰值唯一性 + 滚动先验 + ECC 相关系数联合裁决，宁可拒绝也不猜（调研结论）；
    - 按"只写未写行"增量合成长图，避免最后一次整图 vstack 复制（B3）。
"""
from __future__ import annotations

import shutil
import tempfile
from enum import Enum
from pathlib import Path

import numpy as np

from app.core.scrollshot import motion
from app.infra.logger import get_logger

logger = get_logger("scrollshot.stitcher")

try:
    import cv2
    _HAS_CV2 = True
except ImportError:
    cv2 = None
    _HAS_CV2 = False

try:
    import scrollweave
    _HAS_SCROLLWEAVE = True
except ImportError:
    scrollweave = None
    _HAS_SCROLLWEAVE = False


class MatchStrategy(str, Enum):
    FAST = "fast"
    BALANCED = "balanced"
    ROBUST = "robust"
    FEATURE = "feature"
    PHASE = "phase"          # 新增：FFT 相位相关预筛选 + 行哈希精修


class MatchResult:
    __slots__ = ("offset", "confidence", "method", "margin")

    def __init__(self, offset, confidence, method, margin=1.0):
        self.offset = offset
        self.confidence = confidence
        self.method = method
        # 最优峰相对次优峰的落差占比；< MIN_PEAK_MARGIN 视为重复结构歧义
        self.margin = margin

    @property
    def accepted(self):
        return self.offset is not None

    def __repr__(self):
        if not self.accepted:
            return f"MatchResult(rejected, method={self.method})"
        return (f"MatchResult(offset={self.offset}, conf={self.confidence:.2f}, "
                f"margin={self.margin:.2f}, method={self.method})")


def _reject(method):
    return MatchResult(None, 0.0, method)


class Stitcher:
    # --- 固定区域 / 裁剪 ---
    MAX_FIXED_TOP_RATIO = 0.15
    MAX_FIXED_TOP_PIXELS = 150
    MAX_FIXED_RIGHT_RATIO = 0.20
    MAX_BOTTOM_CROP = 500
    WHITE_STREAK_THRESHOLD = 10
    VOTE_PAIRS = 6              # 固定区域投票最多使用的相邻帧对数
    RIGHT_DYNAMIC_MAX = 60      # 滚动条动态列最多识别 60 列

    # --- 匹配 ---
    MIN_OVERLAP = 30
    OFFSET_TOLERANCE = 150      # 历史先验容差
    PRIOR_TOLERANCE = 50        # 滚动步长先验的搜索窗口（调研建议 ±50 行）
    TEMPLATE_CONF_THRESHOLD = 0.35
    ROW_SIG_MAE_THRESHOLD = 8.0
    ORB_MAD_THRESHOLD = 10.0
    MIN_PEAK_MARGIN = 0.05      # 峰值落差不足则判歧义
    ECC_MIN_CC = 0.90           # ECC 相关系数验收线
    PHASE_RESPONSE_MIN = 0.30

    # --- 差异阈值（BGR 三通道口径，A4 重新校准：原 BGRA 的 alpha 恒 255 稀释 25%）---
    FIXED_DIFF_THRESHOLD = 4.0      # 原 3.0 / 0.75
    MIN_CONTENT_STD = 2.7           # 原 2.0 / 0.75
    IDENTICAL_DIFF = 1.30           # 原 1.0 / 0.75
    FALLBACK_DIFF = 4.0             # 原 3.0 / 0.75
    DYNAMIC_COL_THRESHOLD = 6.0     # 原 4.5 / 0.75 再放宽，避免误伤内容列

    def __init__(self, strategy=MatchStrategy.BALANCED, prefer_scrollweave=False):
        self.strategy = strategy if isinstance(strategy, MatchStrategy) else MatchStrategy(strategy)
        self.prefer_scrollweave = prefer_scrollweave and _HAS_SCROLLWEAVE
        self._skipped_frames = 0
        self.stats = {"frames": 0, "accepted": 0, "rejected": 0,
                      "match_ms": 0.0, "methods": {}, "reject_reasons": {}}
        logger.info("Stitcher 初始化: strategy=%s", self.strategy.value)

    @property
    def skipped_frames(self):
        return self._skipped_frames

    def _count_reject(self, reason: str) -> None:
        self._skipped_frames += 1
        self.stats["rejected"] += 1
        self.stats["reject_reasons"][reason] = self.stats["reject_reasons"].get(reason, 0) + 1

    def stitch(self, frames, scroll_positions=None):
        """拼接帧序列。

        scroll_positions 为每帧对应的累计滚轮格数（由 ScrollShotSession 采集），
        会在内部标定 px/notch 后用于滚动先验与 scrollweave 的位置入参。
        """
        if len(frames) == 0:
            raise ValueError("没有可拼接的帧")
        if len(frames) == 1:
            return self._to_pil(frames[0])

        if self.prefer_scrollweave:
            try:
                return self._stitch_scrollweave(frames, scroll_positions)
            except Exception:
                logger.exception("scrollweave 拼接失败，回退到 OpenCV")

        if _HAS_CV2:
            return self._stitch_cv2(frames, scroll_positions)

        raise RuntimeError("scrollweave 与 OpenCV 均不可用，无法拼接")

    # --- scrollweave（可选增强分支，位置先验由会话采集后标定传入） ---

    def _stitch_scrollweave(self, frames, scroll_positions):
        tmp_dir = Path(tempfile.mkdtemp(prefix="stitch_sw_"))
        paths = []
        try:
            for i, frame in enumerate(frames):
                pil = self._to_pil(frame)
                path = tmp_dir / f"frame_{i:04d}.png"
                pil.save(path, "PNG")
                paths.append(str(path))

            kwargs = {}
            if scroll_positions is not None and len(scroll_positions) == len(frames):
                scale, _ = self._calibrate_notches(frames, scroll_positions)
                kwargs["scroll"] = [float(p) * scale for p in scroll_positions]
            result = scrollweave.stitch_layered(paths, **kwargs)
            out_path = tmp_dir / "stitched.png"
            result.save(str(out_path))
            from PIL import Image
            with Image.open(out_path) as im:
                return im.copy()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _calibrate_notches(self, frames, scroll_positions):
        """用首两帧的真实滚动量标定"每格滚轮的像素数"。

        返回 (px_per_notch, 是否可信)。标定失败时退化为"每格约 1/8 视口"的弱先验。
        """
        import time
        t0 = time.perf_counter()
        try:
            a = self._to_cv2_bgr(frames[0])
            b = self._to_cv2_bgr(frames[1])
            cands = motion.estimate_hash_candidates(
                motion.compute_fingerprint(a), motion.compute_fingerprint(b),
                min_overlap=self.MIN_OVERLAP,
            )
            delta = float(scroll_positions[1]) - float(scroll_positions[0])
            if cands and cands[0].lcs >= 20 and abs(delta) > 1e-6:
                scale = cands[0].shift / abs(delta)
                if 1.0 <= scale <= 1000.0:
                    logger.debug("滚轮标定: %.2f px/notch (首帧 shift=%d)", scale, cands[0].shift)
                    return scale, True
        except Exception:
            logger.debug("滚轮标定失败，使用弱先验", exc_info=True)
        finally:
            self.stats["match_ms"] += (time.perf_counter() - t0) * 1000
        h = self._to_cv2_bgr(frames[0]).shape[0]
        return max(1.0, h / 8.0 / max(1.0, abs(float(scroll_positions[1]) - float(scroll_positions[0])) or 1)), False

    # --- OpenCV 主流程 ---

    def _stitch_cv2(self, frames, scroll_positions=None):
        import time
        self._skipped_frames = 0
        self.stats = {"frames": len(frames), "accepted": 0, "rejected": 0,
                      "match_ms": 0.0, "methods": {}, "reject_reasons": {}}

        # 1. 统一为 BGR 三通道；输入已是三通道时直接复用，不产生额外副本（B3）
        images = [self._to_cv2_bgr(f) for f in frames]

        # 2. 固定顶部/右侧区域：多帧一致性投票（A2），右侧按检测结果裁剪（A1）
        # 行指纹先算一次，其中的前缀统计同时供固定带检测复用，避免重复遍历像素
        fps = [motion.compute_fingerprint(img) for img in images]
        profiles = [(fp.prefix_sum, fp.prefix_sq) for fp in fps]
        top_fixed_h, right_fixed_w = self._vote_fixed_regions(images, profiles)
        if right_fixed_w > 0:
            logger.info("检测到右侧非内容区域 %d 列，按检测结果剥离", right_fixed_w)
            images = [img[:, :-right_fixed_w] if img.shape[1] > right_fixed_w + 30 else img
                      for img in images]
        else:
            logger.debug("未检测到右侧固定/滚动条区域，保留完整画面宽度")
        if top_fixed_h > 0:
            logger.info("检测到顶部固定元素 %d 行（多帧投票）", top_fixed_h)

        # 3. 滚动先验：由会话采集的滚轮格数标定像素/格，逐帧给出先验滚动量
        priors = [None] * len(images)
        if scroll_positions is not None and len(scroll_positions) == len(images) and len(images) >= 2:
            scale, _ = self._calibrate_notches(images, scroll_positions)
            for i in range(1, len(images)):
                priors[i] = abs(float(scroll_positions[i]) - float(scroll_positions[i - 1])) * scale

        # 4. 若发生右侧裁剪，行指纹需要基于裁剪后的帧重算一次
        if right_fixed_w > 0:
            fps = [motion.compute_fingerprint(img) for img in images]
            profiles = [(fp.prefix_sum, fp.prefix_sq) for fp in fps]

        # 5. 逐帧匹配 + "只写未写行"的增量合成（B3）
        h, w = images[0].shape[:2]
        capacity = h + (len(images) - 1) * max(self.MIN_OVERLAP, h // 3)
        canvas = np.empty((capacity, w, 3), dtype=np.uint8)
        canvas[:h] = images[0]
        cursor = h
        last_valid_offset = None
        last_stitched_idx = 0       # 匹配基准必须是"最后成功拼上的那一帧"
        recent_tops: list[int] = []

        for i in range(1, len(images)):
            prev, curr = images[last_stitched_idx], images[i]
            fp_prev, fp_curr = fps[last_stitched_idx], fps[i]
            t0 = time.perf_counter()
            frame_top = self._detect_fixed_top_pair(prev, curr, profiles[last_stitched_idx])
            recent_tops.append(frame_top)
            if len(recent_tops) > 3:
                recent_tops.pop(0)
            effective_top = int(np.median(recent_tops))  # 允许逐帧平滑更新（A2）

            result = self._estimate_offset(
                prev, curr, last_valid_offset, effective_top,
                prior_shift=priors[i], fp_prev=fp_prev, fp_curr=fp_curr,
            )
            self.stats["match_ms"] += (time.perf_counter() - t0) * 1000

            if not result.accepted:
                self._count_reject(result.method)
                logger.debug("第 %d 帧被拒绝: %s", i, result)
                continue

            offset = result.offset
            if offset >= curr.shape[0]:
                self._count_reject("offset_exceeds_frame")
                continue

            # ECC 后校验：ROBUST 策略用绝对相关系数验收（调研 P2-7）
            if (self.strategy == MatchStrategy.ROBUST
                    and (result.confidence < 0.9 or result.margin < 0.3)):
                cc = motion.ecc_correlation(prev, curr, h - offset,
                                            content_top=max(top_fixed_h, effective_top))
                if cc is not None and cc < self.ECC_MIN_CC:
                    self._count_reject("ecc_low_correlation")
                    logger.debug("第 %d 帧 ECC 相关系数过低: %.3f", i, cc)
                    continue

            last_valid_offset = offset
            start_y = max(offset, effective_top, top_fixed_h)
            if start_y >= curr.shape[0]:
                self._count_reject("no_new_rows")
                continue

            new_rows = curr[start_y:, :]
            n = new_rows.shape[0]
            if cursor + n > canvas.shape[0]:
                grown = np.empty((max(int(canvas.shape[0] * 1.5), cursor + n), w, 3), dtype=np.uint8)
                grown[:cursor] = canvas[:cursor]
                canvas = grown
            canvas[cursor:cursor + n] = new_rows
            cursor += n
            last_stitched_idx = i
            self.stats["accepted"] += 1
            self.stats["methods"][result.method] = self.stats["methods"].get(result.method, 0) + 1
            logger.debug("第 %d 帧拼接: offset=%d, method=%s", i, offset, result.method)

        stitched = canvas[:cursor]

        # 6. 底部白边裁剪
        before_h = stitched.shape[0]
        stitched = self._crop_bottom_white(stitched)
        if stitched.shape[0] < before_h:
            logger.info("裁剪底部白边 %d 行", before_h - stitched.shape[0])

        if self._skipped_frames > 0:
            logger.warning("本次拼接共拒绝 %d 帧，原因: %s",
                           self._skipped_frames, self.stats["reject_reasons"])
        logger.info("拼接完成: %d 帧, 接受 %d 帧, 输出 %d 行, 匹配耗时 %.1fms",
                    self.stats["frames"], self.stats["accepted"], stitched.shape[0],
                    self.stats["match_ms"])

        rgb = cv2.cvtColor(stitched, cv2.COLOR_BGR2RGB)
        return self._pil_from_rgb(rgb)

    # --- 固定元素检测（多帧投票 + 累积和） ---

    def _vote_fixed_regions(self, images, profiles=None):
        """跨多对相邻帧投票：把"同一位置始终不变的行/列段"识别为会话常量。"""
        if len(images) < 2:
            return 0, 0
        if profiles is None:
            profiles = [self._frame_profile(img) for img in images]
        pairs = min(len(images) - 1, self.VOTE_PAIRS)
        tops, rights = [], []
        for i in range(pairs):
            a, b = images[i], images[i + 1]
            tops.append(self._detect_fixed_top_pair(a, b, profiles[i]))
            rights.append(self._detect_right_pair(a, b))
        top = self._consistent_value(tops, tolerance=5)
        right = self._consistent_value(rights, tolerance=5)
        return top, right

    @staticmethod
    def _consistent_value(values, tolerance=5):
        """中位数 + 一致性计数；不到半数一致则返回 0（宁可不剥离，也不误剥内容）。"""
        if not values:
            return 0
        med = float(np.median(values))
        agree = sum(1 for v in values if abs(v - med) <= tolerance)
        if agree < (len(values) + 1) // 2:
            return 0
        return max(0, int(round(med)))

    @staticmethod
    def _frame_profile(img):
        """每帧只算一次的小体积前缀统计量：(逐行像素和, 逐行像素平方和)，shape (h,3)。

        B5：把"每 5 行重算一次前 y 行 std"的重复计算，压缩成 O(H*W) 一次 + O(1) 查询，
        且每帧只占几百字节，可在投票、先验、逐帧更新三处复用。
        """
        h, w = img.shape[:2]
        f = img.astype(np.float32)
        # (h,w,3) 沿 axis=1 归约很慢；转为 (h*3,w) 连续视图再归约
        g = np.ascontiguousarray(f.transpose(0, 2, 1)).reshape(h * 3, w)
        row_sum = g.sum(axis=1).reshape(h, 3)
        row_sq = (g * g).sum(axis=1).reshape(h, 3)
        return np.cumsum(row_sum, axis=0), np.cumsum(row_sq, axis=0)

    def _detect_fixed_top_pair(self, img1, img2, profile=None):
        """相邻帧对顶部固定带检测，前缀统计让每 5 行的检查从 O(y*w) 降到 O(1)（B5）。"""
        h = img1.shape[0]
        w = img1.shape[1]
        limit = min(int(h * self.MAX_FIXED_TOP_RATIO), self.MAX_FIXED_TOP_PIXELS)
        if limit < 5:
            return 0
        row_diff = np.abs(img1.astype(np.int16) - img2.astype(np.int16)).mean(axis=(1, 2))
        cum = np.cumsum(row_diff, dtype=np.float64)
        c1, c2 = profile if profile is not None else self._frame_profile(img1)
        fixed_h = 0
        for y in range(5, limit, 5):
            if cum[y - 1] / y >= self.FIXED_DIFF_THRESHOLD:
                break
            mean = c1[y - 1] / (y * w)
            var = c2[y - 1] / (y * w) - mean * mean
            mean_std = float(np.sqrt(np.maximum(var, 0.0)).mean())
            if mean_std <= self.MIN_CONTENT_STD:
                break
            fixed_h = y
        return fixed_h

    def _detect_right_pair(self, img1, img2):
        """右侧非内容区域宽度 = 固定悬浮栏 与 动态滚动条列 的较大者。"""
        w = img1.shape[1]
        limit = int(w * self.MAX_FIXED_RIGHT_RATIO)
        if limit < 20:
            return 0
        d = np.abs(img1.astype(np.int16) - img2.astype(np.int16))
        col_diff = np.ascontiguousarray(d.transpose(1, 0, 2)).reshape(w, -1).mean(axis=1)

        fixed_w = 0
        for x in range(w - 1, w - limit - 1, -1):
            if col_diff[x] < self.FIXED_DIFF_THRESHOLD:
                fixed_w += 1
            else:
                break

        # 滚动条滑块会动 → 从右边缘向内找连续"明显变化"的列（保守限制在 60 列内）
        baseline = float(np.median(col_diff[:max(1, int(w * 0.8))]))
        dyn_thresh = max(self.DYNAMIC_COL_THRESHOLD, 2.0 * baseline)
        dynamic_w = 0
        for x in range(w - 1, max(w - self.RIGHT_DYNAMIC_MAX, w - limit) - 1, -1):
            if col_diff[x] >= dyn_thresh:
                dynamic_w += 1
            else:
                break
        return max(fixed_w, dynamic_w)

    # --- 策略调度与裁决 ---

    def _estimate_offset(self, prev, curr, last_valid_offset, top_fixed_h,
                         prior_shift=None, fp_prev=None, fp_curr=None):
        h = prev.shape[0]
        if h < 100:
            return _reject("too_small")

        diff = float(np.mean(np.abs(prev.astype(np.int16) - curr.astype(np.int16))))
        if diff < self.IDENTICAL_DIFF:
            return MatchResult(h, 1.0, "identical")

        if fp_prev is None:
            fp_prev = motion.compute_fingerprint(prev)
        if fp_curr is None:
            fp_curr = motion.compute_fingerprint(curr)
        candidates = motion.estimate_hash_candidates(
            fp_prev, fp_curr, min_overlap=self.MIN_OVERLAP,
            prior_shift=prior_shift, tolerance=self.PRIOR_TOLERANCE,
        )
        margin, _ = motion.peak_analysis(candidates)
        # 行哈希粗定位 → 模板匹配局部精修（调研推荐组合）：
        # 没有外部滚动先验时，用最优哈希候选收窄模板搜索窗口，既提速又排除错峰
        center = prior_shift
        if center is None and candidates and candidates[0].lcs >= 20:
            center = float(candidates[0].shift)

        result = _reject("none")
        if self.strategy == MatchStrategy.FAST:
            result = self._match_by_row_signature(candidates, h, margin)
        elif self.strategy == MatchStrategy.BALANCED:
            result = self._match_by_template(prev, curr, last_valid_offset, center)
            if not result.accepted:
                result = self._match_by_row_signature(candidates, h, margin)
        elif self.strategy == MatchStrategy.ROBUST:
            result = self._match_by_template(prev, curr, last_valid_offset, center)
            if not result.accepted:
                result = self._match_by_row_signature(candidates, h, margin)
            if not result.accepted:
                result = self._match_by_orb(prev, curr, last_valid_offset)
        elif self.strategy == MatchStrategy.FEATURE:
            result = self._match_by_orb(prev, curr, last_valid_offset)
            if not result.accepted:
                result = self._match_by_template(prev, curr, last_valid_offset, center)
        elif self.strategy == MatchStrategy.PHASE:
            result = self._match_by_phase(prev, curr, candidates, h, margin)

        # 兜底 1：画面差异大但匹配失败 → 用上次偏移
        if not result.accepted and last_valid_offset is not None and diff > self.FALLBACK_DIFF:
            result = MatchResult(last_valid_offset, 0.3, "fallback_last")

        # 固定元素拒绝（A3）：基于真实滚动量 h - offset，而非重叠高度
        if result.accepted and top_fixed_h > 0 and (h - result.offset) < top_fixed_h:
            return _reject("fixed_element_reject")

        # 重叠太小
        if result.accepted and result.offset < self.MIN_OVERLAP:
            return _reject("overlap_too_small")

        # 峰值唯一性裁决：取"匹配器自身峰落差"与"行哈希候选峰落差"的较小者。
        # 否则模板匹配在哈希粗定位给出的中心上可能给出高 margin，绕过重复卡片的多峰拒绝。
        effective_margin = min(result.margin, margin) if result.accepted else result.margin
        if result.accepted and effective_margin < self.MIN_PEAK_MARGIN:
            shift = h - result.offset
            prior_saves = (prior_shift is not None
                           and abs(shift - prior_shift) <= self.PRIOR_TOLERANCE)
            if not prior_saves:
                return _reject("ambiguous_peak")
            result.confidence = min(result.confidence, 0.5)

        return result

    # --- 匹配器 1：模板匹配（先验窗口 + 局部极小峰，避免遍历全部候选点，B1） ---

    def _match_by_template(self, prev, curr, last_valid_offset, prior_shift=None):
        h = prev.shape[0]
        w = prev.shape[1]
        w_start, w_end = int(w * 0.15), int(w * 0.85)
        if w_end - w_start < 32:
            return _reject("template")

        prev_gray = cv2.GaussianBlur(cv2.cvtColor(prev, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        curr_gray = cv2.GaussianBlur(cv2.cvtColor(curr, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        best_val, best_offset, second_val = 1.0, None, 1.0

        for ratio in (0.85, 0.65, 0.45, 0.25):
            t_start = int(h * ratio)
            t_end = t_start + int(h * 0.15)
            if t_end > h:
                continue
            tmp = prev_gray[t_start:t_end, w_start:w_end]
            if np.std(tmp) < 8.0:
                continue
            tmp_h = tmp.shape[0]

            if prior_shift is not None:
                # 模板在 prev 的 t_start 行，滚动 s 后应出现在 curr 的 t_start - s 行
                center = t_start - prior_shift
                lo = max(0, int(center - self.PRIOR_TOLERANCE))
                hi = min(h, int(center + self.PRIOR_TOLERANCE + tmp_h))
                if hi - lo < tmp_h:
                    lo, hi = 0, min(h, t_start + 200)
            else:
                lo, hi = 0, min(h, t_start + 200)
            search = curr_gray[lo:hi, w_start:w_end]
            if search.shape[0] < tmp_h:
                continue
            res = cv2.matchTemplate(search, tmp, cv2.TM_SQDIFF_NORMED)
            if res.shape[1] == 0:
                continue
            scores = res[:, 0] if res.shape[1] == 1 else res.min(axis=1)
            # 只取响应图上的局部极小峰（最多 4 个），不再遍历 np.where 的全部命中点
            padded = np.pad(scores, (1, 1), constant_values=1.0)
            peaks = np.flatnonzero(
                (scores <= padded[:-2]) & (scores <= padded[2:])
                & (scores <= self.TEMPLATE_CONF_THRESHOLD)
            )
            if len(peaks) == 0:
                continue
            peaks = peaks[np.argsort(scores[peaks])][:4]
            for local_y in peaks:
                pt_y = lo + int(local_y)
                val = float(scores[local_y])
                scroll_delta = t_start - pt_y
                if scroll_delta <= 20:
                    continue
                offset = h - scroll_delta
                if last_valid_offset is not None and abs(offset - last_valid_offset) > self.OFFSET_TOLERANCE:
                    continue
                if prior_shift is not None and abs(scroll_delta - prior_shift) > self.PRIOR_TOLERANCE * 2:
                    continue
                if val < best_val:
                    second_val = min(second_val, best_val) if best_offset is not None else second_val
                    best_val, best_offset = val, offset
                elif val < second_val:
                    second_val = val
            if best_offset is not None and 1.0 - best_val > 0.85:
                break

        if best_offset is None:
            return _reject("template")
        margin = (second_val - best_val) / max(second_val, 1e-6) if second_val < 1.0 else 1.0
        return MatchResult(best_offset, max(0.0, 1.0 - best_val), "template", margin=margin)

    # --- 匹配器 2：行签名（哈希投票 + LCS 精排，O(H) 替代 O(H²)，B2） ---

    def _match_by_row_signature(self, candidates, h, margin):
        # 兼容旧调用形式 _match_by_row_signature(prev, curr, last_valid_offset)
        if isinstance(candidates, np.ndarray) and isinstance(h, np.ndarray):
            prev, curr = candidates, h
            cands = motion.estimate_hash_candidates(
                motion.compute_fingerprint(prev), motion.compute_fingerprint(curr),
                min_overlap=self.MIN_OVERLAP,
            )
            margin, _ = motion.peak_analysis(cands)
            return self._match_by_row_signature(cands, prev.shape[0], margin)
        if not candidates:
            return _reject("row_signature")
        best = candidates[0]
        if best.lcs < 10 or best.mae > self.ROW_SIG_MAE_THRESHOLD:
            return _reject("row_signature")
        offset = h - best.shift
        if offset < self.MIN_OVERLAP or offset >= h:
            return _reject("row_signature")
        confidence = max(0.0, 1.0 - best.mae / self.ROW_SIG_MAE_THRESHOLD)
        return MatchResult(offset, confidence, "row_signature", margin=margin)

    # --- 匹配器 3：ORB 特征点（y 位移中位数，offset 换算为重叠高度） ---

    def _match_by_orb(self, prev, curr, last_valid_offset):
        orb = cv2.ORB_create(nfeatures=2000)
        kp1, des1 = orb.detectAndCompute(prev, None)
        kp2, des2 = orb.detectAndCompute(curr, None)
        if des1 is None or des2 is None or len(kp1) < 10 or len(kp2) < 10:
            return _reject("orb")

        bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
        matches = bf.match(des1, des2)
        if len(matches) < 10:
            return _reject("orb")

        dys = []
        for m in matches:
            y1 = kp1[m.queryIdx].pt[1]
            y2 = kp2[m.trainIdx].pt[1]
            x1 = kp1[m.queryIdx].pt[0]
            x2 = kp2[m.trainIdx].pt[0]
            if abs(x1 - x2) < 5 and y1 > y2:
                dys.append(y1 - y2)
        if len(dys) < 10:
            return _reject("orb")

        dys_arr = np.array(dys, dtype=np.float32)
        median = float(np.median(dys_arr))
        mad = float(np.median(np.abs(dys_arr - median)))
        offset = prev.shape[0] - int(round(median))
        if offset <= 0 or offset >= curr.shape[0]:
            return _reject("orb")
        if last_valid_offset is not None and abs(offset - last_valid_offset) > self.OFFSET_TOLERANCE:
            return _reject("orb_prior_mismatch")
        if mad > self.ORB_MAD_THRESHOLD:
            return _reject("orb")
        confidence = max(0.0, 1.0 - mad / self.ORB_MAD_THRESHOLD)
        return MatchResult(offset, confidence, "orb")

    # --- 匹配器 4：FFT 相位相关（新增 PHASE 策略，仅作粗定位，回卷由行哈希兜底） ---

    def _match_by_phase(self, prev, curr, candidates, h, margin):
        shift, response = motion.phase_shift(prev, curr)
        if shift is not None and response >= self.PHASE_RESPONSE_MIN and 0 < shift < h - self.MIN_OVERLAP:
            s = int(round(shift))
            # 在相位相关中心 ±3 行内用行哈希候选做整数精修，避免 FFT 回卷/周期歧义
            near = [c for c in candidates if abs(c.shift - s) <= 3]
            if near:
                best = max(near, key=lambda c: c.score)
                if best.lcs >= 10 and best.mae <= self.ROW_SIG_MAE_THRESHOLD:
                    return MatchResult(h - best.shift, min(1.0, response), "phase", margin=margin)
            offset = h - s
            if offset >= self.MIN_OVERLAP:
                return MatchResult(offset, response, "phase_fft", margin=margin)
        return self._match_by_row_signature(candidates, h, margin)

    # --- 底部白边裁剪 ---

    def _crop_bottom_white(self, img, white_thresh=250):
        h = img.shape[0]
        if h < 20:
            return img
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        row_means = np.mean(gray, axis=1)
        lower_bound = max(h - self.MAX_BOTTOM_CROP, 0)
        crop_y = h
        for y in range(h - 1, lower_bound - 1, -1):
            if row_means[y] > white_thresh:
                crop_y = y
            else:
                break
        if h - crop_y < self.WHITE_STREAK_THRESHOLD:
            return img
        return img[:crop_y + 1, :]

    # --- 工具 ---

    @staticmethod
    def _pil_from_rgb(rgb):
        from PIL import Image
        return Image.fromarray(rgb)

    @staticmethod
    def _to_pil(frame):
        from PIL import Image
        if isinstance(frame, Image.Image):
            return frame
        arr = np.asarray(frame)
        if arr.ndim == 3 and arr.shape[2] == 4:
            arr = arr[:, :, [2, 1, 0]]
        elif arr.ndim == 3 and arr.shape[2] == 3:
            arr = arr[:, :, ::-1]
        return Image.fromarray(arr.astype(np.uint8))

    @staticmethod
    def _to_cv2_bgr(frame):
        from PIL import Image
        if isinstance(frame, Image.Image):
            return cv2.cvtColor(np.array(frame.convert("RGB")), cv2.COLOR_RGB2BGR)
        arr = np.asarray(frame)
        if arr.ndim == 3 and arr.shape[2] == 4:
            return arr[:, :, :3].copy()
        return arr
