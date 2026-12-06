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


__all__ = ["generate", "group_blocks", "balance_ratio", "is_partition", "Polygon"]


# ------------------------------------------------- grouping road blocks into k territories
#
# generate() above cuts the AOI with straight lines: perfectly balanced, but a territory's edge
# can run through the middle of a street. Here the pieces are given: the blocks the road network
# already draws. They are grouped instead of cut, so every edge stays a real road, and the groups
# are grown and then traded to even out their weight.

def _connected(members: set[int], adjacency: list[set[int]]) -> bool:
    if len(members) <= 1:
        return True
    start = min(members)
    seen, stack = {start}, [start]
    while stack:
        for nxt in sorted(adjacency[stack.pop()] & members):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen == members


def _seeds(centroids: np.ndarray, k: int) -> list[int]:
    """k blocks spread as far apart as possible (farthest-point sampling, deterministic)."""
    middle = centroids.mean(axis=0)
    chosen = [int(np.argmax(((centroids - middle) ** 2).sum(axis=1)))]
    while len(chosen) < k:
        d = np.min(((centroids[:, None, :] - centroids[chosen][None, :, :]) ** 2).sum(axis=2), axis=1)
        d[chosen] = -1.0
        chosen.append(int(np.argmax(d)))
    return chosen


def group_blocks(centroids: np.ndarray, weights: np.ndarray, adjacency: list[set[int]],
                 k: int, passes: int = 400) -> list[list[int]]:
    """Group n blocks into k territories, each connected and carrying a near-equal weight.

    Deterministic: the same blocks always give the same territories. Raises if k exceeds the
    number of blocks, because a territory is made of whole blocks and is never empty.
    """
    n = len(centroids)
    if not 1 <= k <= MAX_K:
        raise ValueError(f"k must be between 1 and {MAX_K}")
    if k > n:
        raise ValueError(f"this area holds {n} blocks; ask for at most {n} territories")
    if len(weights) != n or len(adjacency) != n:
        raise ValueError("centroids, weights and adjacency must describe the same blocks")
    if k == 1:
        return [list(range(n))]
    w = np.asarray(weights, dtype=float)
    if np.any(w < 0):
        raise ValueError("weights must be non-negative")
    if w.sum() <= 0:  # nothing to balance (roads only, zero-weight choice): balance the count
        w = np.ones(n, dtype=float)

    owner = np.full(n, -1, dtype=int)
    groups: list[set[int]] = [set() for _ in range(k)]
    totals = np.zeros(k)
    for g, seed in enumerate(_seeds(np.asarray(centroids, dtype=float), k)):
        owner[seed], totals[g] = g, w[seed]
        groups[g].add(seed)

    # Grow the lightest territory first, so they finish close in weight.
    while (owner < 0).any():
        options = [(totals[g], g) for g in range(k)
                   if any(owner[j] < 0 for i in groups[g] for j in adjacency[i])]
        if not options:
            # What is left touches no territory: a part of the AOI the roads cut off entirely.
            # It goes to the lightest territory, which leaves that one in two pieces.
            for i in np.flatnonzero(owner < 0):
                g = int(np.argmin(totals))
                owner[i], totals[g] = g, totals[g] + w[i]
                groups[g].add(int(i))
            break
        g = min(options)[1]
        free = sorted({j for i in groups[g] for j in adjacency[i] if owner[j] < 0})
        pick = min(free, key=lambda j: (float(((centroids[j] - centroids[list(groups[g])].mean(axis=0)) ** 2).sum()), j))
        owner[pick], totals[g] = g, totals[g] + w[pick]
        groups[g].add(pick)

    # Even out the weights. The score is the squared distance from the ideal share, not the gap
    # between heaviest and lightest: moving weight between two middling territories leaves that
    # gap untouched, and a rule that only watches it stops far too early.
    target = w.sum() / k

    def cost(t: np.ndarray) -> float:
        return float(((t - target) ** 2).sum())

    def apply(i: int, src: int, dst: int) -> None:
        groups[src].discard(i); groups[dst].add(i)
        owner[i] = dst
        totals[src] -= w[i]; totals[dst] += w[i]

    def movable(src: int, dst: int) -> int | None:
        """A block of src that touches dst and whose departure leaves src in one piece."""
        if len(groups[src]) <= 1:  # never empty a territory
            return None
        for i in sorted(groups[src]):
            if any(int(owner[j]) == dst for j in adjacency[i]) and _connected(groups[src] - {i}, adjacency):
                return i
        return None

    def single_move() -> bool:
        now = cost(totals)
        offers = []
        for i in range(n):
            src = int(owner[i])
            if len(groups[src]) == 1:
                continue
            for dst in sorted({int(owner[j]) for j in adjacency[i]} - {src}):
                after = totals.copy()
                after[src] -= w[i]
                after[dst] += w[i]
                gain = now - cost(after)
                if gain > 1e-9:
                    offers.append((-gain, i, src, dst))
        offers.sort()  # best first; the connectivity check is the costly part, so leave it last
        for _, i, src, dst in offers:
            if _connected(groups[src] - {i}, adjacency):
                apply(i, src, dst)
                return True
        return False

    def territory_graph() -> list[set[int]]:
        graph: list[set[int]] = [set() for _ in range(k)]
        for i in range(n):
            for j in adjacency[i]:
                if owner[i] != owner[j]:
                    graph[int(owner[i])].add(int(owner[j]))
        return graph

    def path_between(graph: list[set[int]], a: int, b: int) -> list[int] | None:
        came: dict[int, int] = {a: -1}
        queue = [a]
        while queue:
            cur = queue.pop(0)
            if cur == b:
                break
            for nxt in sorted(graph[cur]):
                if nxt not in came:
                    came[nxt] = cur
                    queue.append(nxt)
        if b not in came:
            return None
        out = [b]
        while out[-1] != a:
            out.append(came[out[-1]])
        return out[::-1]

    def chain_move() -> bool:
        """Push one block along a path from the heaviest territory to the lightest.

        Without this, a single move can only help when those two touch; they often do not, and
        the whole thing stalls far from balanced. Rolled back unless the score really improves.
        """
        start = cost(totals)
        kept = (owner.copy(), [set(g) for g in groups], totals.copy())

        def undo() -> bool:
            owner[:] = kept[0]
            for g in range(k):
                groups[g] = kept[1][g]
            totals[:] = kept[2]
            return False

        hi, lo = int(np.argmax(totals)), int(np.argmin(totals))
        if hi == lo:
            return False
        path = path_between(territory_graph(), hi, lo)
        if not path or len(path) < 2:
            return False
        for src, dst in zip(path, path[1:]):
            i = movable(src, dst)
            if i is None:
                return undo()
            apply(i, src, dst)
        return True if cost(totals) < start - 1e-9 else undo()

    for _ in range(passes):
        if not (single_move() or chain_move()):
            break

    return [sorted(g) for g in groups]
