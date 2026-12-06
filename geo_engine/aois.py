"""Pilot areas of interest (doc 23 §2). Bounding boxes are (min_lon, min_lat, max_lon, max_lat)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PilotAoi:
    key: str
    name: str
    country: str
    bbox: tuple[float, float, float, float]
    utm_epsg: int
    note: str


PILOT_AOIS: dict[str, PilotAoi] = {
    a.key: a
    for a in [
        PilotAoi(
            key="dubai",
            name="Dubai — Al Qusais / Al Nahda / Al Twar",
            country="AE",
            bbox=(55.360, 25.270, 55.395, 25.300),
            utm_epsg=32640,
            note="Mid-density residential, villas, industrial edge",
        ),
        PilotAoi(
            key="abu-dhabi",
            name="Abu Dhabi — Khalifa City A",
            country="AE",
            bbox=(54.570, 24.410, 54.600, 24.430),
            utm_epsg=32640,
            note="Villa district",
        ),
        PilotAoi(
            key="algiers",
            name="Algiers — Bab El Oued / Casbah edge",
            country="DZ",
            bbox=(3.035, 36.775, 3.070, 36.800),
            utm_epsg=32631,
            note="Dense attached historic fabric; hardest case",
        ),
    ]
}


def bbox_wkt(bbox: tuple[float, float, float, float]) -> str:
    x0, y0, x1, y1 = bbox
    return f"POLYGON(({x0} {y0},{x1} {y0},{x1} {y1},{x0} {y1},{x0} {y0}))"
