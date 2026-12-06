"""Grouping road blocks into k connected territories. Pure algorithm: no database, no geometry."""
import itertools

import numpy as np
import pytest

from geo_engine.territories import _connected, balance_ratio, group_blocks


def grid(rows: int, cols: int):
    """A rows x cols chequerboard of blocks, each touching its four neighbours."""
    idx = {(r, c): r * cols + c for r in range(rows) for c in range(cols)}
    centroids = np.array([[c, r] for r in range(rows) for c in range(cols)], dtype=float)
    adjacency: list[set[int]] = [set() for _ in range(rows * cols)]
    for (r, c), i in idx.items():
        for dr, dc in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            if (r + dr, c + dc) in idx:
                adjacency[i].add(idx[(r + dr, c + dc)])
    return centroids, adjacency


def assert_partition(parts, n, adjacency):
    assert sorted(itertools.chain.from_iterable(parts)) == list(range(n)), "blocks lost or shared"
    for p in parts:
        assert p, "a territory came out empty"
        assert _connected(set(p), adjacency), f"territory {p} is in several pieces"


# Thresholds are the measured results, with a little room. Where whole blocks allow a perfect
# split the algorithm finds it; where they do not, it lands on what integers allow:
#   100 over 7  -> 14 and 15, i.e. 5.0%        100 over 12 -> 8 and 9, i.e. 8.0%
@pytest.mark.parametrize("rows, cols, k, max_spread", [
    (10, 10, 5, 0.01),   # measured 0.00%: twenty blocks each
    (10, 10, 7, 0.06),   # measured 5.00%, which is the best integers allow
    (10, 10, 12, 0.09),  # measured 8.00%, likewise
    (6, 6, 6, 0.02),     # measured 0.00%: six blocks each
])
def test_equal_blocks_split_into_connected_balanced_territories(rows, cols, k, max_spread):
    centroids, adjacency = grid(rows, cols)
    n = rows * cols
    parts = group_blocks(centroids, np.ones(n), adjacency, k)
    assert len(parts) == k
    assert_partition(parts, n, adjacency)
    assert balance_ratio([float(len(p)) for p in parts]) <= max_spread


def test_uneven_weights_are_evened_out():
    """The case that matters: many blocks, very different weights, few territories."""
    centroids, adjacency = grid(10, 10)
    weights = np.random.default_rng(0).integers(1, 40, size=100).astype(float)
    parts = group_blocks(centroids, weights, adjacency, 5)
    assert_partition(parts, 100, adjacency)
    totals = [float(weights[p].sum()) for p in parts]
    assert balance_ratio(totals) < 0.02, totals  # measured 0.54%


def test_the_same_blocks_always_give_the_same_territories():
    centroids, adjacency = grid(8, 8)
    weights = np.random.default_rng(1).integers(1, 20, size=64).astype(float)
    assert group_blocks(centroids, weights, adjacency, 6) == group_blocks(centroids, weights, adjacency, 6)


def test_zero_weights_fall_back_to_balancing_the_count():
    """Roads loaded on their own: nothing to weigh, so the territories hold equal numbers."""
    centroids, adjacency = grid(6, 6)
    parts = group_blocks(centroids, np.zeros(36), adjacency, 6)
    assert_partition(parts, 36, adjacency)
    assert balance_ratio([float(len(p)) for p in parts]) <= 0.02  # measured 0.00%


def test_one_territory_takes_everything():
    centroids, adjacency = grid(4, 4)
    assert group_blocks(centroids, np.ones(16), adjacency, 1) == [list(range(16))]


def test_a_block_the_roads_cut_off_still_lands_somewhere():
    centroids, adjacency = grid(4, 4)
    adjacency[15] = set()
    for neighbours in adjacency:
        neighbours.discard(15)
    parts = group_blocks(centroids, np.ones(16), adjacency, 3)
    assert sorted(itertools.chain.from_iterable(parts)) == list(range(16))
    assert all(parts), "a territory came out empty"


@pytest.mark.parametrize("k, message", [
    (0, "between 1 and"),
    (17, "at most 16"),
])
def test_impossible_counts_are_refused(k, message):
    centroids, adjacency = grid(4, 4)
    with pytest.raises(ValueError, match=message):
        group_blocks(centroids, np.ones(16), adjacency, k)


def test_negative_weights_are_refused():
    centroids, adjacency = grid(3, 3)
    w = np.ones(9)
    w[4] = -1
    with pytest.raises(ValueError, match="non-negative"):
        group_blocks(centroids, w, adjacency, 2)
