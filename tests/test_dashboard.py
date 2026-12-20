"""Tests for the dashboard's data preparation and page builder. Invented data, no network."""

import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ssd_monitor import boundaries, dashboard, plots, rasters, stats

ROOT = Path(__file__).resolve().parents[1]
FAKE_LEAFLET = {
    "leaflet.js": "/* leaflet */ var L = {};",
    "leaflet.css": ".leaflet {}",
    "LEAFLET_LICENSE": "BSD-2",
}


@pytest.fixture(scope="module")
def tables(counties, raw, cfg):
    county_monthly = stats.build_county_monthly(counties, raw["rainfall"], raw["ndvi"], raw["flood"], cfg)
    return county_monthly, stats.national_monthly(county_monthly, cfg.rainfall.min_normal_mm)


# --- Colour classes -----------------------------------------------------------------------


def test_colour_class_uses_left_closed_bins_and_keeps_gaps():
    values = pd.Series([0.0, 0.99, 1.0, 49.9, 50.0, 100.0, np.nan])
    assert dashboard.colour_class(values, plots.FLOODED_PCT_BINS) == [0, 0, 1, 4, 5, 5, None]


def test_colour_class_open_ended_bins():
    values = pd.Series([-5.0, -2.0, -0.2, 3.0])
    assert dashboard.colour_class(values, plots.ANOMALY_BINS) == [0, 1, 3, 6]
    assert dashboard.colour_class(pd.Series([10.0, 75.0, 400.0]), dashboard.RAIN_PCT_BINS) == [0, 2, 6]


def test_colour_class_flags():
    flags = pd.Series([True, False, pd.NA], dtype="boolean")
    assert dashboard.colour_class(flags, None) == [1, 0, None]


def test_every_indicator_has_a_colour_and_note_per_class():
    for legend, (_, _, bins, _, _) in zip(dashboard.legends(), dashboard.INDICATORS, strict=True):
        assert len(legend["colours"]) == len(legend["labels"])
        assert len(legend["dark"]) == len(legend["labels"])  # dark mode
        assert all(re.fullmatch(r"#[0-9a-f]{6}", c) for c in legend["dark"])
        assert len(legend["labels"]) == (2 if bins is None else len(bins) - 1)
        assert legend["note"]


# --- County and national series ----------------------------------------------------------


def test_county_series_is_county_by_month_in_order(tables, counties_gdf):
    county_monthly, _ = tables
    codes = sorted(counties_gdf["county_code"])
    months = sorted(county_monthly["month"].unique())
    series = dashboard.county_series(county_monthly, codes, months)
    for grid in [*series["classes"].values(), *series["values"].values()]:
        assert len(grid) == len(codes) and all(len(row) == len(months) for row in grid)
    i, m = codes.index("SS9902"), months.index("2020-10")
    assert series["values"]["flooded_pct"][i][m] == pytest.approx(40, abs=0.01)  # the invented flood
    assert series["values"]["flag_flood"][i][m] == 1
    assert series["classes"]["flooded_pct"][i][m] == 4  # 25-50%
    unseen = codes.index("SS9901"), months.index("2019-07")  # nothing observed: blank, not zero
    assert series["values"]["new_km2"][unseen[0]][unseen[1]] is None
    assert series["classes"]["new_pct"][unseen[0]][unseen[1]] is None


def test_county_series_rounds_for_display(tables, counties_gdf):
    county_monthly, _ = tables
    codes = sorted(counties_gdf["county_code"])
    months = sorted(county_monthly["month"].unique())
    values = dashboard.county_series(county_monthly, codes, months)["values"]
    rain = [v for row in values["rain_mm"] for v in row if v is not None]
    assert all(isinstance(v, int) for v in rain)  # whole mm
    ndvi = [v for row in values["ndvi"] for v in row if v is not None]
    assert all(round(v, 3) == v for v in ndvi)


def test_national_series_follows_the_months(tables):
    _, national = tables
    months = ["2018-12", *sorted(national["month"])]
    series = dashboard.national_series(national, months)
    assert series["new_km2"][0] is None  # a month the table doesn't have
    assert len(series["rain_pct_normal"]) == len(months)


# --- Geometry and overlays ------------------------------------------------------------------


def test_county_geojson_keeps_order_names_and_rounds(counties_gdf):
    codes = sorted(counties_gdf["county_code"])
    collection = dashboard.county_geojson(counties_gdf, codes, decimals=3)
    props = [f["properties"] for f in collection["features"]]
    assert [p["code"] for p in props] == codes and [p["i"] for p in props] == list(range(len(codes)))
    assert props[0]["state"] == "South"
    coords = json.dumps([f["geometry"]["coordinates"] for f in collection["features"]])
    assert not re.search(r"\.\d{4,}", coords)


def test_state_geojson_has_one_outline_per_state(counties_gdf):
    states = dashboard.state_geojson(counties_gdf)
    assert sorted(f["properties"]["state_name"] for f in states["features"]) == ["North", "South"]


def test_frequency_rgba_matches_the_figure_colours():
    grid = rasters.Grid(west=30.0, north=8.0, cell=0.1, width=4, height=1)
    raster = rasters.FrequencyRaster(
        months=np.array([[0.2, 4.0, 30.0, np.nan]]), excluded=np.array([[0.0, 0.0, 0.0, np.nan]]), grid=grid
    )
    rgba = dashboard.frequency_rgba(raster)
    assert rgba[0, 0, 3] == 0 and rgba[0, 3, 3] == 0  # under 0.5 months, and outside the country
    assert "#{:02x}{:02x}{:02x}".format(*rgba[0, 1, :3]) == plots.BLUES[2]  # 3-6 months
    assert "#{:02x}{:02x}{:02x}".format(*rgba[0, 2, :3]) == plots.BLUES[5]  # 24 or more
    excluded = rasters.FrequencyRaster(months=np.array([[9.0]]), excluded=np.array([[0.8]]), grid=grid)
    assert "#{:02x}{:02x}{:02x}".format(*dashboard.frequency_rgba(excluded)[0, 0, :3]) == plots.BASELINE


def test_overlay_bounds_are_south_west_north_east(frequency):
    west, east, south, north = frequency.grid.extent
    out = dashboard.overlay(frequency)
    assert out["bounds"] == [[south, west], [north, east]]
    assert out["png"].startswith("data:image/png;base64,")


# --- The page ---------------------------------------------------------------------------------


def test_render_inlines_everything_and_escapes_closing_tags():
    template = "<style>/*LEAFLET_CSS*/</style><!--<!--LEAFLET_LICENSE-->--><script>/*LEAFLET_JS*/</script>"
    template += '<script id="data" type="application/json">/*DATA*/</script>'
    page = dashboard.render(template, {"x": "</script>"}, "a('</script>')", ".c{}", "licence -->")
    assert "/*DATA*/" not in page
    assert '{"x":"<\\/script>"}' in page  # the data can't close its script tag early
    assert "a('<\\/script>')" in page  # nor can the inlined library
    assert "licence - ->" in page


def test_render_fails_if_a_placeholder_survives():
    with pytest.raises(ValueError, match="DATA"):
        dashboard.render("/*DATA*/", {"x": "/*DATA*/"}, "", "", "")


def test_real_page_is_offline_small_and_complete(tmp_path, cfg):
    """Built from the committed outputs with a stand-in for Leaflet: every county and month, no network."""
    if not (cfg.outputs / "county_monthly.csv").exists():
        pytest.skip("the outputs aren't here (the Docker image leaves them out)")
    counties = boundaries.load_counties(cfg.boundaries)
    county_monthly = pd.read_csv(cfg.outputs / "county_monthly.csv", dtype={"county_code": str, "month": str})
    national = pd.read_csv(cfg.outputs / "national_monthly.csv", dtype={"month": str})
    period = f"{cfg.start_year}_{cfg.end_year}"
    open_water = rasters.read_frequency(cfg.outputs / f"flood_frequency_{period}.tif")
    new_water = rasters.read_frequency(cfg.outputs / f"new_water_frequency_{period}.tif")
    path = dashboard.build(
        counties, county_monthly, national, open_water, new_water, FAKE_LEAFLET, tmp_path / "d.html"
    )
    page = path.read_text(encoding="utf-8")
    assert path.stat().st_size < 15e6
    assert not re.search(r"<(script|img|iframe)[^>]+src=[\"']?https?:", page, re.I)
    assert not re.search(r"<link[^>]+href=[\"']?https?:", page, re.I)
    assert "fetch(" not in page and "XMLHttpRequest" not in page
    data = json.loads(
        re.search(r'<script id="data" type="application/json">(.*?)</script>', page, re.S).group(1)
    )
    assert len(data["months"]) == 84 and len(data["counties"]["features"]) == 79
    assert len(data["county"]["classes"]["flag_flood"]) == 79
    assert len(data["frequency"]["dark_colours"]) == len(data["frequency"]["colours"])
    assert "do not imply official endorsement" in page


def test_template_keeps_the_landmarks_and_both_themes():
    """What the accessibility pass fixed: a main landmark, a map that isn't an image (it has controls
    inside), a county list for keyboard users, and a dark theme."""
    template = dashboard.TEMPLATE.read_text(encoding="utf-8")
    assert template.count("<main") == 1 and "</main>" in template
    assert re.search(r'<div id="map" role="region" aria-label="[^"]+"', template)
    assert '<select id="county">' in template and '<label for="county">' in template
    assert ':root[data-theme="dark"] {' in template


def test_template_has_one_theme_switch_set_before_the_first_paint():
    """Light or dark is one attribute, <html data-theme>, set by a script in <head> (so before the first
    paint) from theme= in the address, or else the reader's prefers-color-scheme. No rule hangs on the
    media query itself, or an explicit theme would miss it, and the script's own colours read the same
    attribute. A theme given in a link is kept when the page rewrites the address."""
    template = dashboard.TEMPLATE.read_text(encoding="utf-8")
    head, body = template.split("</head>", 1)
    assert re.search(r'<script>.*function themeFor\(.*setAttribute\("data-theme", themeFor\(', head, re.S)
    assert "@media (prefers-color-scheme" not in template
    assert 'T.dark = root.getAttribute("data-theme") === "dark";' in body
    assert 'params.set("theme", state.theme)' in body


def test_template_takes_the_theme_only_from_the_page_it_is_embedded_in():
    """The host page's messages set the theme; messages from anything else, or with another value, don't."""
    template = dashboard.TEMPLATE.read_text(encoding="utf-8")
    handler = re.search(r'addEventListener\("message", function \(e\) \{\n(.*?)\n  \}\);', template, re.S)
    assert handler, "no message listener"
    handler = handler.group(1)
    assert "window.parent === window || e.source !== window.parent" in handler  # framed, by that frame
    assert 'e.origin !== SITE && (e.origin !== location.origin || e.origin === "null")' in handler
    assert 'msg.type !== "jp-theme"' in handler and 'msg.theme !== "light" && msg.theme !== "dark"' in handler
    assert 'var SITE = "https://jackphilpott.github.io";' in template
