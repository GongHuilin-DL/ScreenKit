"""滚动截图位移估计的底层算法工具集。

本模块只依赖 numpy / OpenCV，负责把"二维图像配准"降维成"一维行序列配准"，
并提供若干独立的校验信号。stitcher.py 通过这些工具组合出各匹配策略。

提供的能力（对应调研报告里的 P0/P1 建议）：
    1. 双级行指纹：64 位随机投影精确哈希 + 量化平均色粗哈希 + 灰度/梯度投影；
    2. 哈希投票 + 最长公共子串（LCS）：O(H) 粗定位，天然抗局部动态污染；
    3. 相位相关（FFT）：O(H log H) 廉价判稳与交叉校验；
    4. 变化像素占比：抗闪烁光标的"到底/判稳"信号；
    5. 峰值唯一性：最优与次优的落差与间隔，识别重复卡片多峰歧义；
    6. ECC 平移精修相关系数：重叠区的绝对质量分数（后校验）。

约定：所有函数中的 shift 都指"真实滚动量"（内容在画面中上移的行数），
等价于 stitcher 里的 h - offset。位移最终必须取整到整数行。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

try:
    import cv2
    _HAS_CV2 = True
except ImportError:
    cv2 = None
    _HAS_CV2 = False

_MASK64 = np.uint64(0xFFFFFFFFFFFFFFFF)
_HASH_COL_STEP = 16  # 每 16 列采样一次；64 位加权和下碰撞率仍极低
_HASH_WEIGHTS = np.random.default_rng(20240617).integers(
    1, 1 << 32, size=8192, dtype=np.uint64
)


@dataclass
class RowFingerprint:
    """一帧图像的行级指纹。所有数组长度均为图像高度 h。"""

    exact: np.ndarray   # uint64, 精确哈希（一个像素不同即不等）
    coarse: np.ndarray  # int32, 量化平均色粗哈希（容忍抗锯齿/轻微色差）
    gray: np.ndarray    # float32, 行灰度均值
    grad: np.ndarray    # float32, 行内梯度投影（抗整体亮度漂移）
    prefix_sum: np.ndarray   # float64 (h,3), 逐行像素和的前缀和（固定带检测复用）
    prefix_sq: np.ndarray    # float64 (h,3), 逐行像素平方和的前缀和
    height: int


@dataclass
class ShiftCandidate:
    """一个候选滚动量及其证据强度。"""

    shift: int
    score: float
    lcs: int
    votes: int
    mae: float


def compute_fingerprint(bgr: np.ndarray) -> RowFingerprint:
    """由 BGR 三通道帧计算行指纹，O(H*W/8)，全程 numpy 向量化。"""
    if bgr.ndim != 3 or bgr.shape[2] < 3:
        raise ValueError(f"期望 BGR 三/四通道图像，收到 shape={bgr.shape}")
    img = bgr[:, :, :3]
    h, w = img.shape[:2]

    # 精确哈希：固定随机权重的整行采样像素加权和（uint64 自然溢出即 rolling hash）
    sub = img[:, ::_HASH_COL_STEP, :].reshape(h, -1).astype(np.uint64)
    k = sub.shape[1]
    exact = np.bitwise_xor.reduce(sub * _HASH_WEIGHTS[:k][None, :], axis=1)

    # 沿 axis=1 的 reduce 在 (h,w,3) 上内存不连续、极慢；
    # 转成 (h*3, w) 的连续视图后 reduce 可走 SIMD 快路径（实测快约 10 倍）
    f = img.astype(np.float32)
    g = np.ascontiguousarray(f.transpose(0, 2, 1)).reshape(h * 3, w)
    row_sum = g.sum(axis=1).reshape(h, 3)
    means = row_sum / w  # (h,3) 每通道行均值

    # 粗哈希：RGB 均值各量化到 4bit 打包成 12bit
    np.square(g, out=g)  # 原地复用，避免再分配一份 3.4MB 临时数组
    row_sq = g.sum(axis=1).reshape(h, 3)
    prefix_sum = np.cumsum(row_sum.astype(np.float64), axis=0)
    prefix_sq = np.cumsum(row_sq.astype(np.float64), axis=0)

    q = np.clip(means // 16, 0, 15).astype(np.int32)
    coarse = (q[:, 0] << 8) | (q[:, 1] << 4) | q[:, 2]
    gray = (means[:, 0] * 0.114 + means[:, 1] * 0.587 + means[:, 2] * 0.299).astype(np.float32)

    # 行内相邻像素差绝对值之和 / 宽度：亮度漂移不改变梯度投影
    d = np.abs(np.diff(img.astype(np.int16), axis=1))
    dg = np.ascontiguousarray(d.transpose(0, 2, 1)).reshape(h * 3, w - 1)
    grad = (dg.sum(axis=1).reshape(h, 3).mean(axis=1) / max(1, w - 1)).astype(np.float32)
    return RowFingerprint(exact=exact, coarse=coarse, gray=gray, grad=grad,
                          prefix_sum=prefix_sum, prefix_sq=prefix_sq, height=h)


def _pair_slices(prev: RowFingerprint, curr: RowFingerprint, shift: int):
    """重叠区在 prev / curr 中的对应行切片（防御两帧高度不一致）。"""
    h = min(prev.height, curr.height)
    return slice(shift, h), slice(0, h - shift)


def _row_mae(prev: RowFingerprint, curr: RowFingerprint, shift: int,
             use_valid_only: bool = True) -> float:
    """给定滚动量 shift，重叠区行签名（灰度+梯度）的平均绝对误差。"""
    a, b = _pair_slices(prev, curr, shift)
    da = np.abs(prev.gray[a] - curr.gray[b])
    dg = np.abs(prev.grad[a] - curr.grad[b])
    if use_valid_only:
        # 只统计有纹理的行（梯度投影过低说明是纯色空白行，无定位价值）
        valid = (prev.grad[a] > 1.0) & (curr.grad[b] > 1.0)
        if valid.sum() >= 10:
            return float(0.7 * da[valid].mean() + 0.3 * dg[valid].mean())
    return float(0.7 * da.mean() + 0.3 * dg.mean())


def _lcs_length(prev: RowFingerprint, curr: RowFingerprint, shift: int) -> int:
    """重叠区"连续行匹配"的最长段长度；精确哈希为主，粗哈希容忍轻微渲染差异。"""
    a, b = _pair_slices(prev, curr, shift)
    exact_match = prev.exact[a] == curr.exact[b]
    coarse_match = (
        (prev.coarse[a] == curr.coarse[b])
        & (np.abs(prev.gray[a] - curr.gray[b]) < 3.0)
    )
    match = exact_match | coarse_match
    if len(match) == 0:
        return 0
    breaks = np.flatnonzero(~match)
    bounds = np.concatenate(([-1], breaks, [len(match)]))
    return int(np.max(np.diff(bounds) - 1))


def estimate_hash_candidates(
    prev: RowFingerprint,
    curr: RowFingerprint,
    min_overlap: int = 30,
    prior_shift: float | None = None,
    tolerance: float = 150.0,
    max_candidates: int = 8,
) -> list[ShiftCandidate]:
    """哈希投票 + LCS 精排，返回按 score 降序的候选列表。复杂度 O(H*k + C*H)。

    投票：prev 第 y_p 行与 curr 第 y_c 行精确哈希相同 → 滚动量 y_p - y_c 得一票。
    粗哈希一致但精确哈希不同的行给半票（容忍抗锯齿）。最终用最长连续匹配段
    （LCS）与行签名 MAE 精排，LCS 对局部动态污染天然免疫。
    """
    h = min(prev.height, curr.height)
    max_shift = h - min_overlap
    if max_shift < 1:
        return []

    def _vote(pvals: np.ndarray, cvals: np.ndarray, weight: float) -> np.ndarray:
        """向量化：对每行找 curr 中相同哈希的所有行号，得到 (y_p - y_c) 票型直方图。"""
        order = np.argsort(cvals)
        sorted_vals = cvals[order]
        lo = np.searchsorted(sorted_vals, pvals, side="left")
        hi = np.searchsorted(sorted_vals, pvals, side="right")
        counts = hi - lo
        total = int(counts.sum())
        if total == 0:
            return np.zeros(h + 1, dtype=np.float32)
        starts = np.cumsum(counts) - counts
        flat = (np.arange(total, dtype=np.int64)
                - np.repeat(starts, counts) + np.repeat(lo, counts))
        y_p = np.repeat(np.arange(h, dtype=np.int64), counts)
        shifts = y_p - order[flat]
        valid = (shifts >= 1) & (shifts <= max_shift)
        return np.bincount(shifts[valid], weights=np.full(int(valid.sum()), weight),
                           minlength=h + 1).astype(np.float32)

    # 精确哈希 1 票；粗哈希 0.25 票（容忍抗锯齿与轻微渲染差异）
    votes = _vote(prev.exact[:h], curr.exact[:h], 1.0)
    votes += _vote(prev.coarse[:h], curr.coarse[:h], 0.25)

    if prior_shift is not None:
        # 滚动先验定中心：先验窗口外只保留窗口内最高分的一个"逃生候选"
        center = int(round(prior_shift))
        window = (np.abs(np.arange(h + 1) - center) <= tolerance).astype(np.float32)
        votes *= (0.15 + 0.85 * window)
        votes[0] = 0.0

    order = np.argsort(-votes)
    # 先取票数最高的若干互不相邻峰，再补充先验中心附近的峰
    picked: list[int] = []
    for s in order.tolist():
        if s < 1 or s > max_shift or votes[s] <= 0:
            continue
        if all(abs(s - p) > 3 for p in picked):
            picked.append(int(s))
        if len(picked) >= max_candidates:
            break
    if prior_shift is not None:
        center = int(round(prior_shift))
        if 1 <= center <= max_shift and all(abs(center - p) > 3 for p in picked):
            picked.append(center)

    out: list[ShiftCandidate] = []
    for s in picked:
        lcs = _lcs_length(prev, curr, s)
        mae = _row_mae(prev, curr, s)
        # 长度优先、靠近先验优先；MAE 作为轻度惩罚项
        score = float(lcs) + 0.30 * float(votes[s]) - 0.20 * mae
        if prior_shift is not None:
            score -= 0.02 * abs(s - prior_shift)
        out.append(ShiftCandidate(shift=s, score=score, lcs=lcs,
                                  votes=int(votes[s]), mae=mae))
    out.sort(key=lambda c: -c.score)
    return out


def peak_analysis(candidates: list[ShiftCandidate], min_gap: int = 5) -> tuple[float, int]:
    """返回 (最优相对次优的落差占比, 峰间距)。候选不足 2 个时视为无歧义。

    落差占比 < 0.05 且两峰间距接近行距/卡片高度整数倍时，说明是重复结构多峰歧义，
    必须拒绝而不是"取最优"。
    """
    if len(candidates) < 2:
        return 1.0, 0
    best, second = candidates[0], candidates[1]
    gap = abs(best.shift - second.shift)
    if gap < min_gap:
        # 相邻整数位移属于同一峰的量化抖动，不算独立次峰
        return 1.0, gap
    denom = max(abs(best.score), 1e-6)
    margin = float((best.score - second.score) / denom)
    # 次优峰也有可观连续匹配段时，即便分数落差大也应判为重复卡片多峰歧义
    if best.lcs > 0 and second.lcs >= 0.5 * best.lcs:
        margin = min(margin, 0.04)
    return margin, gap


def phase_shift(prev_bgr: np.ndarray, curr_bgr: np.ndarray,
                max_width: int = 256) -> tuple[float | None, float]:
    """FFT 相位相关，返回 (内容上移行数, 响应值)。仅用于廉价判稳/交叉校验。

    注意：相位相关估计的是周期平移，大位移（> H/2）会回卷，所以绝不直接当答案。
    """
    if not _HAS_CV2:
        return None, 0.0
    try:
        h = min(prev_bgr.shape[0], curr_bgr.shape[0])
        scale = min(1.0, max_width / max(1, prev_bgr.shape[1]))
        size = (max(8, int(prev_bgr.shape[1] * scale)), max(8, int(h * scale)))
        a = cv2.resize(prev_bgr[:h, :, :3], size, interpolation=cv2.INTER_AREA)
        b = cv2.resize(curr_bgr[:h, :, :3], size, interpolation=cv2.INTER_AREA)
        ga = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
        gb = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
        win = cv2.createHanningWindow((gb.shape[1], gb.shape[0]), cv2.CV_32F)
        (_, dy), response = cv2.phaseCorrelate(ga, gb, win)
        # curr 内容相对 prev 上移 s 时 phaseCorrelate 的 dy 为 -s（见模块测试）
        return float(-dy / scale), float(response)
    except Exception:
        return None, 0.0


def changed_pixel_ratio(a: np.ndarray, b: np.ndarray, step: int = 4,
                        thresh: float = 8.0) -> float:
    """隔行隔列采样后的变化像素占比（0..1），用于判稳与"到底"判定。

    比整帧哈希更抗闪烁光标/时间戳：只问"内容有没有整体移动"。
    """
    if a.shape != b.shape:
        return 1.0
    x = a[::step, ::step, :3].astype(np.int16)
    y = b[::step, ::step, :3].astype(np.int16)
    return float(np.mean(np.max(np.abs(x - y), axis=2) > thresh))


def ecc_correlation(prev_bgr: np.ndarray, curr_bgr: np.ndarray, shift: int,
                    max_width: int = 480, content_top: int = 0) -> float | None:
    """对给定滚动量做 MOTION_TRANSLATION 的 ECC 精修，返回相关系数作为验收分数。

    ECC 每次迭代都要重算 warp 与梯度，成本远高于相关法，因此只在 ROBUST 策略下
    对"已经接受的答案"做后校验，且必须容忍不收敛（返回 None）。
    content_top 用于跳过顶部固定带：固定层与内容层的运动模型不同，把它算进去
    会把相关系数系统性拉低，导致正确位移被误拒。
    """
    if not _HAS_CV2:
        return None
    h = min(prev_bgr.shape[0], curr_bgr.shape[0])
    ct = min(max(0, content_top), max(0, h - shift - 16))
    if shift <= 0 or shift >= h or h - shift - ct < 16:
        return None
    try:
        scale = min(1.0, max_width / max(1, prev_bgr.shape[1]))
        size = (max(16, int(prev_bgr.shape[1] * scale)), max(16, int((h - shift - ct) * scale)))
        a = prev_bgr[shift + ct:h, :, :3]
        b = curr_bgr[ct:h - shift, :, :3]
        ga = cv2.cvtColor(cv2.resize(a, size, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        gb = cv2.cvtColor(cv2.resize(b, size, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        ga = ga.astype(np.float32) / 255.0
        gb = gb.astype(np.float32) / 255.0
        warp = np.eye(2, 3, dtype=np.float32)
        criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 20, 1e-4)
        cc, _ = cv2.findTransformECC(ga, gb, warp, cv2.MOTION_TRANSLATION, criteria)
        return float(cc)
    except Exception:
        return None
