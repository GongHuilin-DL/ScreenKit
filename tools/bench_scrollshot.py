"""滚动截图拼接基准：合成难例页面，对比各策略的耗时、拼接高度误差与内容误差。

运行:
    python tools/bench_scrollshot.py
    python tools/bench_scrollshot.py --height 900 --width 640 --frames 12 --repeat 3

输出每张表的均值，便于算法改动前后做消融对比。评估口径：
    - 主指标：拼接高度误差（相对真值）、错帧（拒绝）数
    - 诊断指标：重叠区/内容 MAE、匹配耗时 P50/P95
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.scrollshot.stitcher import MatchStrategy, Stitcher  # noqa: E402


def _structured(total: int, width: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    img = np.full((total, width, 3), 245, np.uint8)
    for _ in range(total // 4):
        y = int(rng.integers(0, max(1, total - 16)))
        h = int(rng.integers(4, 14))
        x = int(rng.integers(0, max(1, width - 40)))
        w = int(rng.integers(20, 80))
        img[y:y + h, x:x + w] = tuple(int(c) for c in rng.integers(20, 200, 3))
    return img


def make_page(kind: str, total: int, width: int, seed: int) -> np.ndarray:
    """kind: clean / cards / fixed / dynamic"""
    if kind == "cards":
        period = _structured(80, width, seed)
        return np.concatenate([period] * (total // 80 + 1), axis=0)[:total]
    return _structured(total, width, seed)


def make_frames(page: np.ndarray, viewport_h: int, step: int,
                fixed_top: int = 0, fixed_right: int = 0,
                dynamic: bool = False, seed: int = 0):
    """按固定步长切视口帧；可选叠加吸顶栏、右侧悬浮栏与局部动态区域。"""
    total, width = page.shape[:2]
    rng = np.random.default_rng(seed + 999)
    header = _structured(fixed_top or 1, width, seed + 11)
    side = _structured(total, max(1, fixed_right or 1), seed + 12)
    n = (total - viewport_h) // step + 1
    frames, truth = [], []
    for i in range(n):
        f = page[i * step:i * step + viewport_h].copy()
        if fixed_top:
            f[:fixed_top] = header[:fixed_top]
        if fixed_right:
            f[:, -fixed_right:] = side[:viewport_h, :fixed_right]
        if dynamic:
            # 局部动态广告：每帧变化一个 60x80 的块（模拟动画/轮播）
            block = rng.integers(0, 256, (60, 80, 3), dtype=np.uint8)
            f[viewport_h - 100:viewport_h - 40, 20:100] = block
        frames.append(f.copy())
        if i == 0:
            truth.append(f)
        else:
            # 真值长图：固定带只保留一份，每帧只追加"新滚进视口"的尾部 step 行
            truth.append(f[viewport_h - step:])
    return frames, np.vstack(truth)


def run_one(kind: str, strategy: MatchStrategy, height: int, width: int,
            viewport_h: int, step: int, n_frames: int, with_prior: bool, seed: int):
    total = max(viewport_h + (n_frames - 1) * step, height)
    page = make_page(kind, total, width, seed)
    fixed_top = 60 if kind == "fixed" else 0
    fixed_right = 40 if kind == "fixed" else 0
    frames, truth = make_frames(page, viewport_h, step, fixed_top, fixed_right,
                                dynamic=(kind == "dynamic"), seed=seed)
    positions = [float(i * abs(step)) for i in range(len(frames))] if with_prior else None

    st = Stitcher(strategy=strategy)
    t0 = time.perf_counter()
    out = np.array(st.stitch(frames, positions))
    wall_ms = (time.perf_counter() - t0) * 1000

    # 输出已从 BGR 转成 RGB；转回 BGR 再与真值比较
    out_bgr = out[:, :, ::-1]
    h_err = abs(out_bgr.shape[0] - truth.shape[0]) / truth.shape[0]
    # 内容 MAE：仅在两者共同高度与最小宽度上比较
    ch = min(out_bgr.shape[0], truth.shape[0])
    cw = min(out_bgr.shape[1], truth.shape[1])
    mae = float(np.mean(np.abs(out_bgr[:ch, :cw].astype(np.int16)
                               - truth[:ch, :cw].astype(np.int16))))
    return {
        "kind": kind, "strategy": strategy.value, "prior": with_prior,
        "height_error": round(h_err, 4), "content_mae": round(mae, 2),
        "wall_ms": round(wall_ms, 1), "match_ms": round(st.stats["match_ms"], 1),
        "accepted": st.stats["accepted"], "rejected": st.stats["rejected"],
        "reasons": st.stats["reject_reasons"],
        "out_h": int(out_bgr.shape[0]), "truth_h": int(truth.shape[0]),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="ScreenKit 滚动截图拼接基准")
    ap.add_argument("--height", type=int, default=2400)
    ap.add_argument("--width", type=int, default=480)
    ap.add_argument("--viewport", type=int, default=600)
    ap.add_argument("--step", type=int, default=150)
    ap.add_argument("--frames", type=int, default=12)
    ap.add_argument("--repeat", type=int, default=2)
    args = ap.parse_args()

    rows = []
    for kind in ("clean", "cards", "fixed", "dynamic"):
        for strategy in MatchStrategy:
            for prior in (False, True):
                samples = [run_one(kind, strategy, args.height, args.width,
                                   args.viewport, args.step, args.frames, prior,
                                   seed=42 + r) for r in range(args.repeat)]
                agg = {
                    "kind": kind, "strategy": strategy.value, "prior": prior,
                    "height_error": round(statistics.mean(s["height_error"] for s in samples), 4),
                    "content_mae": round(statistics.mean(s["content_mae"] for s in samples), 2),
                    "wall_ms": round(statistics.mean(s["wall_ms"] for s in samples), 1),
                    "match_ms": round(statistics.mean(s["match_ms"] for s in samples), 1),
                    "accepted": round(statistics.mean(s["accepted"] for s in samples), 1),
                    "rejected": round(statistics.mean(s["rejected"] for s in samples), 1),
                }
                rows.append(agg)
                print(f"{kind:8s} {strategy.value:9s} prior={str(prior):5s} "
                      f"高度误差={agg['height_error']:.4f} 内容MAE={agg['content_mae']:6.2f} "
                      f"总耗时={agg['wall_ms']:7.1f}ms 匹配={agg['match_ms']:6.1f}ms "
                      f"接受={agg['accepted']:.1f} 拒绝={agg['rejected']:.1f}")
    print("\nJSON_RESULTS=" + json.dumps(rows, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
