import numpy as np
import pytest
from shapely.geometry import Polygon, box

from geo_engine import territories as t


@pytest.mark.parametrize("k", [1, 2, 3, 5, 8, 13])
def test_partition_and_balance(k):
    rng = np.random.default_rng(42)
    aoi = box(0, 0, 4000, 2500)
    pts = rng.uniform([0, 0], [4000, 2500], size=(3000, 2))
    w = np.ones(len(pts))
    parts = t.generate(aoi, pts, w, k)
    assert len(parts) == k
    assert t.is_partition(aoi, parts)
    counts = [sum(p.covers(_pt(x, y)) for x, y in pts) for p in parts]
    assert sum(counts) == len(pts)
    assert t.balance_ratio(counts) <= 0.10


def test_deterministic():
    rng = np.random.default_rng(7)
    aoi = Polygon([(0, 0), (3000, 0), (3500, 2000), (200, 2600)])
    pts = rng.uniform([200, 100], [3000, 2000], size=(800, 2))
    w = rng.uniform(50, 500, size=len(pts))
    a = t.generate(aoi, pts, w, 6)
    b = t.generate(aoi, pts, w, 6)
    assert [p.wkt for p in a] == [p.wkt for p in b]


def test_no_points_splits_by_area():
    aoi = box(0, 0, 1000, 1000)
    parts = t.generate(aoi, np.zeros((0, 2)), np.zeros(0), 4)
    areas = [p.area for p in parts]
    assert t.is_partition(aoi, parts)
    assert t.balance_ratio(areas) < 0.01


@pytest.mark.parametrize("k", [0, 201])
def test_k_bounds(k):
    with pytest.raises(ValueError):
        t.generate(box(0, 0, 1, 1), np.zeros((0, 2)), np.zeros(0), k)


def test_negative_weights_rejected():
    with pytest.raises(ValueError):
        t.generate(box(0, 0, 10, 10), np.array([[1, 1]]), np.array([-1.0]), 2)


def _pt(x, y):
    from shapely.geometry import Point
    return Point(x, y)
