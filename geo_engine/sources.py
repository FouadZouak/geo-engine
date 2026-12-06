"""Catalogue of allowed dataset sources and the red list (docs 05 §4, 16 §B.3)."""
from __future__ import annotations

from dataclasses import dataclass

import psycopg


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    provider: str
    licence: str
    licence_domain: str
    url: str
    attribution: str
    release: str | None = None
    ai_processing_allowed: bool = False
    ai_training_allowed: bool = False


OVERTURE_RELEASE = "2026-11-18.0"

# division_area subtypes worth offering as an area to work in (schema: divisions/division_subtype).
# Countries and regions are left out: they are far past service.MAX_AOI_KM2.
DIVISION_SUBTYPES = ("neighborhood", "macrohood", "microhood", "locality", "borough", "localadmin")

SOURCES: dict[str, Source] = {
    s.id: s
    for s in [
        Source(
            id="ms-buildings",
            name="Microsoft Global ML Building Footprints",
            provider="Microsoft",
            licence="CDLA-Permissive-2.0",
            licence_domain="permissive",
            url="https://github.com/microsoft/GlobalMLBuildingFootprints",
            attribution="Microsoft Building Footprints (CDLA-Permissive-2.0)",
            release="2026-02-03",
            ai_processing_allowed=True,
            ai_training_allowed=True,
        ),
        Source(
            id="google-open-buildings-v3",
            name="Google Open Buildings v3 (CC BY 4.0 option)",
            provider="Google",
            licence="CC-BY-4.0",
            licence_domain="permissive",
            url="https://sites.research.google/open-buildings/",
            attribution="Open Buildings © Google (CC BY 4.0)",
            release="v3",
            ai_processing_allowed=True,
            ai_training_allowed=True,
        ),
        Source(
            id="overture-places",
            name="Overture Maps places",
            provider="Overture Maps Foundation",
            licence="CDLA-Permissive-2.0",
            licence_domain="permissive",
            url="https://docs.overturemaps.org/attribution/",
            attribution="© Overture Maps Foundation",
            release=OVERTURE_RELEASE,
            ai_processing_allowed=True,
        ),
        Source(
            id="overture-buildings",
            name="Overture Maps buildings (OSM, Esri, Microsoft, Google conflated)",
            provider="Overture Maps Foundation",
            licence="ODbL-1.0",
            licence_domain="odbl",
            url="https://docs.overturemaps.org/attribution/",
            attribution="© OpenStreetMap contributors, © Overture Maps Foundation (ODbL)",
            release=OVERTURE_RELEASE,
            ai_processing_allowed=True,
        ),
        Source(
            id="overture-osm-buildings",
            name="Overture buildings whose primary source is OpenStreetMap (evaluation reference)",
            provider="Overture Maps Foundation / OpenStreetMap",
            licence="ODbL-1.0",
            licence_domain="odbl",
            url="https://docs.overturemaps.org/attribution/",
            attribution="© OpenStreetMap contributors, © Overture Maps Foundation (ODbL)",
            release=OVERTURE_RELEASE,
            ai_processing_allowed=True,
        ),
        Source(
            id="overture-divisions",
            name="Overture Maps division areas (neighbourhoods, boroughs, localities)",
            provider="Overture Maps Foundation",
            licence="ODbL-1.0",
            licence_domain="odbl",
            url="https://docs.overturemaps.org/attribution/",
            attribution="© OpenStreetMap contributors, © Overture Maps Foundation (ODbL)",
            release=OVERTURE_RELEASE,
        ),
        Source(
            id="overture-roads",
            name="Overture Maps transportation segments",
            provider="Overture Maps Foundation",
            licence="ODbL-1.0",
            licence_domain="odbl",
            url="https://docs.overturemaps.org/attribution/",
            attribution="© OpenStreetMap contributors, © Overture Maps Foundation (ODbL)",
            release=OVERTURE_RELEASE,
        ),
    ]
}

# Sources that must never be configured (doc 05 §4). Matched on lowercase substrings of a URL or name.
RED_LIST: dict[str, str] = {
    "google.com/maps": "Google Maps tiles: scraping, storage and AI training are prohibited",
    "mt0.google": "Google Maps tiles",
    "khms": "Google Earth imagery tiles",
    "virtualearth.net": "Bing Maps tiles: no extraction or training",
    "api.mapbox.com": "Mapbox tiles: no extraction or training",
    "arcgisonline.com": "Esri World Imagery: display-only terms",
    "gadm": "GADM: non-commercial licence",
    "vantor open data": "Vantor Open Data: CC BY-NC",
    "gbauthoritative": "geoBoundaries gbAuthoritative: non-commercial terms",
}


class RedListedSource(ValueError):
    pass


def check_not_red_listed(name_or_url: str) -> None:
    text = name_or_url.lower()
    for needle, reason in RED_LIST.items():
        if needle in text:
            raise RedListedSource(f"refused: {reason}")


def register_sources(conn: psycopg.Connection) -> None:
    for s in SOURCES.values():
        check_not_red_listed(s.url)
        conn.execute(
            """
            INSERT INTO dataset_source (id, name, provider, licence, licence_domain, url, attribution,
                                        release, ai_processing_allowed, ai_training_allowed)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name, provider = EXCLUDED.provider, licence = EXCLUDED.licence,
                licence_domain = EXCLUDED.licence_domain, url = EXCLUDED.url,
                attribution = EXCLUDED.attribution, release = EXCLUDED.release,
                ai_processing_allowed = EXCLUDED.ai_processing_allowed,
                ai_training_allowed = EXCLUDED.ai_training_allowed
            """,
            (s.id, s.name, s.provider, s.licence, s.licence_domain, s.url, s.attribution,
             s.release, s.ai_processing_allowed, s.ai_training_allowed),
        )
