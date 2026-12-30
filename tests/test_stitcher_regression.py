"""拼接语义与运行目录回归测试。运行: python -m unittest tests.test_stitcher_regression -v"""
import unittest

import numpy as np

from app.core.scrollshot.stitcher import MatchStrategy, Stitcher
from app.infra.paths import CONFIG_DIR, ensure_runtime_dirs, resolve_dir


def _structured(total_height: int, width: int = 200, seed: int = 42) -> np.ndarray:
    """白色背景上随机矩形块，保证行签名与模板匹配都有稳定特征。"""
    rng = np.random.default_rng(seed)
    img = np.full((total_height, width, 3), 245, dtype=np.uint8)
    for _ in range(total_height // 4):
        y = int(rng.integers(0, max(1, total_height - 16)))
        h = int(rng.integers(4, 14))
        x = int(rng.integers(0, max(1, width - 40)))
        w = int(rng.integers(20, 60))
        img[y:y + h, x:x + w] = tuple(int(c) for c in rng.integers(20, 200, 3))
    return img


class TestOffsetSemantics(unittest.TestCase):
    """offset 必须统一为"重叠高度"（curr 的拼接起点），而非滚动量。"""

    def setUp(self):
        full = _structured(600)
        self.prev = full[0:200]
        self.curr = full[150:350]  # 重叠 50 行，滚动 150 行

    def test_row_signature_returns_overlap(self):
        st = Stitcher(strategy=MatchStrategy.FAST)
        r = st._match_by_row_signature(self.prev, self.curr, None)
        self.assertTrue(r.accepted)
        self.assertAlmostEqual(r.offset, 50, delta=5)

    def test_template_returns_overlap(self):
        st = Stitcher(strategy=MatchStrategy.BALANCED)
        r = st._match_by_template(self.prev, self.curr, None)
        self.assertTrue(r.accepted)
        self.assertAlmostEqual(r.offset, 50, delta=5)

    def test_all_strategies_produce_full_height(self):
        """两帧视口 200、重叠 50 → 正确长图约 350 行，各策略结果应一致。"""
        for strategy in MatchStrategy:
            with self.subTest(strategy=strategy.value):
                st = Stitcher(strategy=strategy)
                out = np.array(st.stitch([self.prev, self.curr]))
                self.assertAlmostEqual(out.shape[0], 350, delta=6)


class TestCropBottomWhite(unittest.TestCase):
    def setUp(self):
        self.st = Stitcher()

    def test_long_white_streak_is_cropped(self):
        img = _structured(300, 100, seed=3)
        img[250:] = 255  # 底部 50 行纯白
        out = self.st._crop_bottom_white(img)
        self.assertLess(out.shape[0], 255)
        self.assertGreater(out.shape[0], 240)

    def test_short_white_streak_is_kept(self):
        img = _structured(300, 100, seed=4)
        img[295:] = 255
        self.assertEqual(self.st._crop_bottom_white(img).shape[0], 300)


class TestRejectedFrameBaseline(unittest.TestCase):
    def test_no_garbage_after_rejected_frame(self):
        """中间帧被拒后，后续帧不得基于被拒帧的偏移错位拼接。"""
        full = _structured(600)
        f1 = full[0:200]
        noise = np.random.default_rng(0).integers(0, 256, (200, 200, 3), dtype=np.uint8)
        f3 = full[300:500]  # 与 f1 相距 300 行，超过一屏，无法可靠匹配
        st = Stitcher(strategy=MatchStrategy.FAST)
        out = np.array(st.stitch([f1, noise, f3]))
        self.assertEqual(out.shape[0], 200)
        self.assertEqual(st.skipped_frames, 2)


class TestRuntimeDirs(unittest.TestCase):
    def test_config_dir_created(self):
        ensure_runtime_dirs()
        self.assertTrue(CONFIG_DIR.is_dir())

    def test_resolve_dir_is_absolute(self):
        self.assertTrue(resolve_dir("output").is_absolute())


if __name__ == "__main__":
    unittest.main(verbosity=2)
