import pytest

from geo_engine.sources import SOURCES, RedListedSource, check_not_red_listed


@pytest.mark.parametrize("url", [
    "https://mt0.google.com/vt/lyrs=s&x=1&y=2&z=3",
    "https://ecn.t3.tiles.virtualearth.net/tiles/a1.jpeg",
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer",
    "https://api.mapbox.com/v4/mapbox.satellite/1/2/3.png",
    "https://geodata.ucdavis.edu/gadm/gadm4.1/",
])
def test_red_list_refuses(url):
    with pytest.raises(RedListedSource):
        check_not_red_listed(url)


def test_catalogue_is_clean():
    for s in SOURCES.values():
        check_not_red_listed(s.url)
        assert s.licence_domain in ("permissive", "odbl", "tenant_private")


def test_building_core_is_permissive_and_overture_buildings_odbl():
    assert SOURCES["ms-buildings"].licence == "CDLA-Permissive-2.0"
    assert SOURCES["ms-buildings"].licence_domain == "permissive"
    assert SOURCES["google-open-buildings-v3"].licence_domain == "permissive"
    assert SOURCES["overture-buildings"].licence_domain == "odbl"
    assert SOURCES["overture-roads"].licence_domain == "odbl"
