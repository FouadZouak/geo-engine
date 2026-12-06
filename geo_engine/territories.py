"""Balanced territory generation by weighted recursive bisection.

Deterministic: the same AOI, points and weights always give the same territories. Each split cuts
the current polygon perpendicular to its longer side at the weighted quantile k1/k, so the k
territories partition the AOI exactly (no gaps, no overlaps) and carry near-equal weight.
Work in a metric CRS (UTM); callers project in and out.
"""
from __future__ import annotations

import numpy as np
from shapely.geometry import Polygon, box
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

MAX_K = 200


def _area_cut(poly: BaseGeometry, axis: int, frac: float) -> float:
    """Coordinate along axis splitting poly's area at frac (bisection search)."""
    minx, miny, maxx, maxy = poly.bounds
    lo, hi = (minx, maxx) if axis == 0 else (miny, maxy)
    total = poly.area
    for _ in range(50):
        mid = (lo + hi) / 2
        part = poly.intersection(box(minx - 1, miny - 1, mid, maxy + 1) if axis == 0
                                 else box(minx - 1, miny - 1, maxx + 1, mid)).area
        if part < frac * total:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _weighted_cut(coords: np.ndarray, weights: np.ndarray, frac: float) -> float:
    order = np.argsort(coords, kind="stable")
    c, w = coords[order], weights[order]
    cum = np.cumsum(w)
    target = frac * cum[-1]
    i = int(np.searchsorted(cum, target))
    i = min(max(i, 0), len(c) - 1)
    # Choose the cut index whose cumulative weight is closest to the target.
    if i > 0 and abs(cum[i - 1] - target) < abs(cum[i] - target):
        i -= 1
    if i + 1 < len(c):
        return float((c[i] + c[i + 1]) / 2)
    return float(c[i])


def _split(poly: BaseGeometry, axis: int, cut: float) -> tuple[BaseGeometry, BaseGeometry]:
    minx, miny, maxx, maxy = poly.bounds
    pad = 1.0
    if axis == 0:
        a = box(minx - pad, miny - pad, cut, maxy + pad)
        b = box(cut, miny - pad, maxx + pad, maxy + pad)
    else:
        a = box(minx - pad, miny - pad, maxx + pad, cut)
        b = box(minx - pad, cut, maxx + pad, maxy + pad)
    return poly.intersection(a), poly.intersection(b)


def generate(aoi: BaseGeometry, points: np.ndarray, weights: np.ndarray, k: int) -> list[BaseGeometry]:
    """Partition `aoi` into k territories balancing the summed weight of `points` (N x 2)."""
    if not 1 <= k <= MAX_K:
        raise ValueError(f"k must be between 1 and {MAX_K}")
    if aoi.is_empty or aoi.area <= 0:
        raise ValueError("AOI is empty")
    points = np.asarray(points, dtype=float).reshape(-1, 2)
    weights = np.asarray(weights, dtype=float).reshape(-1)
    if len(points) != len(weights):
        raise ValueError("points and weights differ in length")
    if np.any(weights < 0):
        raise ValueError("weights must be non-negative")
    return _recurse(aoi, points, weights, k)


def _recurse(poly: BaseGeometry, pts: np.ndarray, w: np.ndarray, k: int) -> list[BaseGeometry]:
    if k == 1:
        return [poly]
    k1 = k // 2
    frac = k1 / k
    minx, miny, maxx, maxy = poly.bounds
    axis = 0 if (maxx - minx) >= (maxy - miny) else 1
    if len(pts) >= 2 and w.sum() > 0:
        cut = _weighted_cut(pts[:, axis], w, frac)
    else:
        cut = _area_cut(poly, axis, frac)
    left, right = _split(poly, axis, cut)
    in_left = pts[:, axis] < cut if len(pts) else np.zeros(0, dtype=bool)
    return (_recurse(left, pts[in_left], w[in_left], k1)
            + _recurse(right, pts[~in_left], w[~in_left], k - k1))


def balance_ratio(values: list[float]) -> float:
    """Max relative deviation from the mean (0.0 = perfect balance)."""
    arr = np.asarray(values, dtype=float)
    mean = arr.mean() if len(arr) else 0.0
    if mean == 0:
        return 0.0
    return float(np.max(np.abs(arr - mean)) / mean)


def is_partition(aoi: BaseGeometry, parts: list[BaseGeometry], tol: float = 1e-6) -> bool:
    union = unary_union(parts)
    overlap = sum(p.area for p in parts) - union.area
    return abs(union.area - aoi.area) <= tol * max(aoi.area, 1) and overlap <= tol * max(aoi.area, 1)


__all__ = ["generate", "balance_ratio", "is_partition", "Polygon"]
