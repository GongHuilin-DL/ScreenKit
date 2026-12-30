"""滚动截图 v2 回归测试：A/B/C 组改动与新算法。

运行: python -m unittest tests.test_scrollshot_v2 -v
说明: 沙盒是 Linux，测试里通过 sys.modules 注入轻量 win32 桩，避免依赖真实 Windows API。
"""
from __future__ import annotations

import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

# --- Windows/平台依赖桩：仅用于让 scroller/session 模块在 Linux 上可导入 ---
_fake_api = types.ModuleType("win32api")
_fake_api.mouse_event = lambda *a, **k: None
_fake_con = types.ModuleType("win32con")
_fake_con.MOUSEEVENTF_WHEEL = 0x0800
_fake_mss = types.ModuleType("mss")
_fake_mss.mss = lambda: None
_stubs = {"win32api": _fake_api, "win32con": _fake_con, "mss": _fake_mss}
# 桩只在测试进程内生效，产品代码不受影响
for _name, _mod in _stubs.items():
    sys.modules.setdefault(_name, _mod)

from PIL import Image  # noqa: E402

from app.core.scrollshot import motion  # noqa: E402
from app.core.scrollshot.stitcher import MatchResult, MatchStrategy, Stitcher  # noqa: E402

from app.core.scrollshot.session import ScrollShotSession  # noqa: E402


def structured(total: int, width: int = 200, seed: int = 42) -> np.ndarray:
    rng = np.random.default_rng(seed)
    img = np.full((total, width, 3), 245, np.uint8)
    for _ in range(total // 4):
        y = int(rng.integers(0, max(1, total - 16)))
        h = int(rng.integers(4, 14))
        x = int(rng.integers(0, max(1, width - 40)))
        w = int(rng.integers(20, 60))
        img[y:y + h, x:x + w] = tuple(int(c) for c in rng.integers(20, 200, 3))
    return img


def frames_from_page(page, viewport=200, step=50, fixed_top=0, fixed_right=0):
    out = []
    for i in range((page.shape[0] - viewport) // step + 1):
        f = page[i * step:i * step + viewport].copy()
        if fixed_top:
            f[:fixed_top] = structured(fixed_top, f.shape[1], seed=9)[:fixed_top]
        if fixed_right:
            f[:, -fixed_right:] = 120
        out.append(f)
    return out


class TestMotionPrimitives(unittest.TestCase):
    """B1/B2/B5：哈希投票 + LCS、相位相关、变化像素占比、ECC。"""

    def setUp(self):
        self.full = structured(900, 320, seed=7)

    def test_hash_candidates_find_exact_shift(self):
        for s in (50, 150, 300):
            with self.subTest(shift=s):
                prev, curr = self.full[0:600], self.full[s:s + 600]
                cands = motion.estimate_hash_candidates(
                    motion.compute_fingerprint(prev), motion.compute_fingerprint(curr),
                    min_overlap=30)
                self.assertTrue(cands)
                self.assertEqual(cands[0].shift, s)
                self.assertGreater(cands[0].lcs, 100)

    def test_repeated_cards_peak_is_ambiguous(self):
        period = structured(80, 320, seed=3)
        rep = np.concatenate([period] * 10)
        cands = motion.estimate_hash_candidates(
            motion.compute_fingerprint(rep[0:600]),
            motion.compute_fingerprint(rep[80:680]), min_overlap=30)
        margin, gap = motion.peak_analysis(cands)
        self.assertLess(margin, Stitcher.MIN_PEAK_MARGIN)
        self.assertEqual(gap, 80)

    def test_phase_shift_small_displacement(self):
        prev, curr = self.full[0:600], self.full[50:650]
        shift, resp = motion.phase_shift(prev, curr)
        self.assertIsNotNone(shift)
        self.assertAlmostEqual(shift, 50, delta=3)
        self.assertGreater(resp, 0.3)

    def test_changed_pixel_ratio_ignores_blinking_cursor(self):
        a = structured(200, 320, seed=1)
        b = a.copy()
        b[100:104, 100:104] = 0  # 闪烁光标：16 个像素
        self.assertLess(motion.changed_pixel_ratio(a, b), 0.002)
        self.assertGreater(motion.changed_pixel_ratio(a, self.full[0:200]), 0.05)

    def test_ecc_correlation_high_for_correct_shift(self):
        prev, curr = self.full[0:600], self.full[150:750]
        cc = motion.ecc_correlation(prev, curr, 150)
        self.assertIsNotNone(cc)
        self.assertGreater(cc, 0.95)


class TestFixedRegions(unittest.TestCase):
    """A1/A2/B5：右侧按检测结果裁剪、多帧投票、逐帧更新、累积和正确性。"""

    def test_a1_no_right_region_keeps_full_width(self):
        page = structured(700, 200, seed=11)
        frames = frames_from_page(page)
        out = np.array(Stitcher(strategy=MatchStrategy.BALANCED).stitch(frames))
        self.assertEqual(out.shape[1], 200)  # 不再无条件裁掉 20 列

    def test_a1_detected_right_region_is_cropped(self):
        page = structured(700, 200, seed=12)
        frames = frames_from_page(page, fixed_right=30)
        st = Stitcher()
        top, right = st._vote_fixed_regions(frames)
        self.assertGreater(right, 20)
        out = np.array(st.stitch(frames))
        self.assertEqual(out.shape[1], 200 - right)

    def test_a2_multiframe_vote_detects_fixed_top(self):
        # 视口 600 行时 15% 上限为 90 行，可覆盖 60 行吸顶栏
        page = structured(1400, 200, seed=13)
        frames = frames_from_page(page, viewport=600, step=50, fixed_top=60)
        st = Stitcher()
        top, _ = st._vote_fixed_regions(frames)
        self.assertAlmostEqual(top, 60, delta=6)

    def test_b5_prefix_sum_matches_naive_implementation(self):
        a = structured(600, 160, seed=21)
        b = a.copy()
        b[:60] = a[:60]
        b[60:] = np.roll(a[60:], 40, axis=0)
        st = Stitcher()
        fast = st._detect_fixed_top_pair(a, b)
        # 朴素逐行前缀实现
        slow = 0
        for y in range(5, st.MAX_FIXED_TOP_PIXELS, 5):
            d = np.mean(np.abs(a[:y].astype(np.int16) - b[:y].astype(np.int16)))
            std = np.mean(np.std(a[:y].astype(np.float32), axis=(0, 1)))
            if d < st.FIXED_DIFF_THRESHOLD and std > st.MIN_CONTENT_STD:
                slow = y
            else:
                break
        self.assertEqual(fast, slow)


class TestAdjudication(unittest.TestCase):
    """A3/A4 与峰值裁决。"""

    def test_a4_bgr_vs_bgra_threshold_calibration(self):
        a = structured(120, 80, seed=31)
        b = np.roll(a, 20, axis=0)
        d_bgr = float(np.mean(np.abs(a.astype(np.int16) - b.astype(np.int16))))
        rgba_a = np.dstack([a, np.full(a.shape[:2], 255, np.uint8)])
        rgba_b = np.dstack([b, np.full(b.shape[:2], 255, np.uint8)])
        d_bgra = float(np.mean(np.abs(rgba_a.astype(np.int16) - rgba_b.astype(np.int16))))
        self.assertAlmostEqual(d_bgr, d_bgra * 4 / 3, delta=0.01)
        # 阈值按同一比例校准
        self.assertAlmostEqual(Stitcher.FIXED_DIFF_THRESHOLD, 3.0 * 4 / 3, delta=0.01)

    def test_a3_reject_based_on_real_scroll_amount(self):
        page = structured(800, 200, seed=32)
        frames = frames_from_page(page, step=30, fixed_top=60)
        st = Stitcher(strategy=MatchStrategy.BALANCED)
        r = st._estimate_offset(frames[0], frames[1], None, top_fixed_h=60)
        # 真实滚动量 30 < 固定带 60 → 拒绝（新判据）；旧判据会用重叠高度而漏判
        self.assertEqual(r.method, "fixed_element_reject")
        self.assertFalse(r.accepted)

    def test_ambiguous_peak_rejected_without_prior(self):
        # 直接构造"低峰值落差"的匹配结果，验证裁决层拒绝而不是硬拼
        page = structured(600, 200, seed=33)
        prev, curr = page, np.roll(page, 80, axis=0)
        fake = MatchResult(520, 0.9, "row_signature", margin=0.01)
        st = Stitcher(strategy=MatchStrategy.FAST)
        with patch.object(st, "_match_by_row_signature", return_value=fake):
            r = st._estimate_offset(prev, curr, None, 0)
        self.assertFalse(r.accepted)
        self.assertEqual(r.method, "ambiguous_peak")

    def test_ambiguous_peak_saved_by_matching_prior(self):
        page = structured(600, 200, seed=34)
        prev, curr = page, np.roll(page, 80, axis=0)
        fake = MatchResult(520, 0.9, "row_signature", margin=0.01)
        st = Stitcher(strategy=MatchStrategy.FAST)
        with patch.object(st, "_match_by_row_signature", return_value=fake):
            r = st._estimate_offset(prev, curr, None, 0, prior_shift=80)
        self.assertTrue(r.accepted)
        self.assertLessEqual(r.confidence, 0.5)


class TestPriorAndIncrementalStitch(unittest.TestCase):
    """A5/B3：滚动位置先验标定与增量合成结果一致性。"""

    def test_a5_calibrate_notches(self):
        page = structured(900, 200, seed=41)
        frames = [page[0:600], page[150:750]]
        st = Stitcher()
        scale, ok = st._calibrate_notches(frames, [0.0, 5.0])
        self.assertTrue(ok)
        self.assertAlmostEqual(scale, 30.0, delta=1.0)  # 150px / 5 格

    def test_a5_stitch_with_prior_matches_without(self):
        page = structured(1000, 200, seed=42)
        frames = frames_from_page(page, step=150)
        a = np.array(Stitcher(strategy=MatchStrategy.BALANCED).stitch(frames))
        positions = [float(i * 5) for i in range(len(frames))]
        b = np.array(Stitcher(strategy=MatchStrategy.BALANCED).stitch(frames, positions))
        self.assertEqual(a.shape, b.shape)
        self.assertLess(float(np.mean(np.abs(a.astype(int) - b.astype(int)))), 1.0)

    def test_b3_incremental_canvas_equals_naive_vstack(self):
        page = structured(1000, 200, seed=43)
        frames = frames_from_page(page, step=150)
        st = Stitcher(strategy=MatchStrategy.BALANCED)
        out = np.array(st.stitch(frames))[:, :, ::-1]  # RGB → BGR
        # 朴素真值：每帧重叠 50 行
        expected = np.vstack([frames[0]] + [f[50:] for f in frames[1:]])
        ch = min(out.shape[0], expected.shape[0])
        cw = min(out.shape[1], expected.shape[1])
        self.assertAlmostEqual(out.shape[0], expected.shape[0], delta=12)
        self.assertLess(float(np.mean(np.abs(out[:ch, :cw].astype(int)
                                            - expected[:ch, :cw].astype(int)))), 3.0)


class FakeCapture:
    """按序返回预设 BGRA 帧的抓屏桩。"""

    def __init__(self, frames):
        self.frames = frames
        self.idx = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def grab(self, region):
        f = self.frames[min(self.idx, len(self.frames) - 1)]
        self.idx += 1
        return types.SimpleNamespace(image=np.dstack([f, np.full(f.shape[:2], 255, np.uint8)]))


class FakeScroller:
    def __init__(self):
        self.notches_sent = 0
        self.scroll_calls = 0

    def scroll_to_top(self):
        self.notches_sent += 300

    def scroll_once(self, wait=None, settle_callback=None):
        self.scroll_calls += 1
        self.notches_sent -= 5


class FakeStitcher:
    skipped_frames = 0

    def stitch(self, frames, scroll_positions=None):
        return Image.new("RGB", (10, 10))


class TestSessionLogic(unittest.TestCase):
    """A6/A7/B4：到底后不再滚动、截断提示、自适应等待。"""

    def setUp(self):
        from app.core.models import Rect
        self.region = Rect(0, 0, 200, 200)
        self.page = structured(1200, 200, seed=51)

    def _session(self, frames, max_frames):
        notes = []
        s = ScrollShotSession(self.region, scroller=FakeScroller(),
                              stitcher=FakeStitcher(), max_frames=max_frames)
        s.set_progress_callback(lambda n, msg: notes.append(msg))
        return s, notes

    def test_a6_no_scroll_after_bottom_detected(self):
        # 前 3 帧正常滚动，之后全部静止 → 应在静止若干帧后停止且不再滚动
        moving = frames_from_page(self.page, viewport=200, step=50)[:3]
        frames = moving + [moving[-1].copy()] * 8
        s, _ = self._session(frames, max_frames=12)
        with patch("app.core.scrollshot.session.ScreenCapture", return_value=FakeCapture(frames)):
            s.start()
            s.wait(timeout=10)
        self.assertIsNone(s._error)
        self.assertLess(s.scroller.scroll_calls, 11)
        self.assertEqual(len(s._scroll_positions), len(s._frames))
        self.assertTrue(all(s._scroll_positions[i] <= s._scroll_positions[i + 1]
                            for i in range(len(s._scroll_positions) - 1)))

    def test_a7_max_frames_truncation_notice(self):
        frames = frames_from_page(self.page, viewport=200, step=50)[:12]
        s, notes = self._session(frames, max_frames=6)
        with patch("app.core.scrollshot.session.ScreenCapture", return_value=FakeCapture(frames)):
            s.start()
            s.wait(timeout=10)
        self.assertTrue(s.truncated)
        self.assertTrue(any("最大帧数" in n for n in notes))
        self.assertEqual(s.scroller.scroll_calls, 5)  # 跑满后也不再滚动

    def test_b3_session_frames_are_three_channel(self):
        frames = frames_from_page(self.page, viewport=200, step=50)[:4]
        s, _ = self._session(frames, max_frames=4)
        with patch("app.core.scrollshot.session.ScreenCapture", return_value=FakeCapture(frames)):
            s.start()
            s.wait(timeout=10)
        self.assertTrue(all(f.shape[2] == 3 for f in s._frames))

    def test_b4_adaptive_wait_returns_early(self):
        from app.core.scrollshot.scroller import Scroller
        sc = Scroller(step=-5, wait_after_scroll=0.5, settle_poll=0.01, min_wait=0.01)
        t0 = time.perf_counter()
        sc.scroll_once(settle_callback=lambda: True)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.3)  # 明显早于固定 0.5s
        self.assertEqual(sc.notches_sent, -5)


class TestConsistencyFixes(unittest.TestCase):
    """C1/C5/C7 等交互一致性修复。"""

    def test_c1_default_prefs_contain_new_keys(self):
        from app.infra.user_config import DEFAULT_USER_PREFS
        for key in ("countdown", "highlight_mouse", "match_strategy"):
            self.assertIn(key, DEFAULT_USER_PREFS)

    def test_c1_save_keeps_new_prefs(self):
        import app.infra.user_config as uc
        with tempfile.TemporaryDirectory() as d:
            with patch.object(uc, "USER_CONFIG_FILE", Path(d) / "user.yaml"):
                uc.save_user_config({"countdown": "5", "highlight_mouse": False,
                                     "match_strategy": "相位相关", "fps": "60"})
                saved = uc.load_user_config()
        self.assertEqual(saved["countdown"], "5")
        self.assertEqual(saved["match_strategy"], "相位相关")
        self.assertFalse(saved["highlight_mouse"])

    def test_c5_mtime_validation(self):
        from app.infra.history import MTIME_TOLERANCE, is_record_valid
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f.png"
            p.write_bytes(b"12345")
            stat = p.stat()
            rec = {"path": str(p), "size": stat.st_size, "mtime": stat.st_mtime}
            self.assertTrue(is_record_valid(rec))
            rec2 = dict(rec, mtime=stat.st_mtime - 3600)
            self.assertFalse(is_record_valid(rec2))  # 同名替换
            rec3 = dict(rec, size=999)
            self.assertFalse(is_record_valid(rec3))
            self.assertGreaterEqual(MTIME_TOLERANCE, 1.0)

    def test_c7_no_audio_stream_omits_audio_codec(self):
        from app.core.export.transcoder import Transcoder
        runner = MagicMock()
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "v.mp4"
            src.write_bytes(b"fake")
            with patch("app.core.export.transcoder._has_audio_stream", return_value=False):
                Transcoder(runner=runner).transcode(src, "avi")
        args = runner.run.call_args[0][0]
        self.assertNotIn("-c:a", args)
        self.assertIn("mpeg4", args)

    def test_c7_unknown_probe_keeps_audio_codec(self):
        from app.core.export.transcoder import Transcoder
        runner = MagicMock()
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "v.mp4"
            src.write_bytes(b"fake")
            with patch("app.core.export.transcoder._has_audio_stream", return_value=None):
                Transcoder(runner=runner).transcode(src, "avi")
        args = runner.run.call_args[0][0]
        self.assertIn("-c:a", args)


if __name__ == "__main__":
    unittest.main(verbosity=2)
