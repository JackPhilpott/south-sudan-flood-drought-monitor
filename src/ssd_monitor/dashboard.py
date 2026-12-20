"""Build docs/dashboard.html: a self-contained interactive dashboard of the county indicators.

    python scripts/monitor.py dashboard

No Earth Engine: it reads outputs/county_monthly.csv, outputs/national_monthly.csv, the two
frequency GeoTIFFs and the county boundaries. The first run downloads Leaflet into cache/ and checks
it against pinned hashes (the same as in methane-s5p-explorer). Everything is then inlined into one
HTML file that makes no network requests, so it works offline, opened as a file, or in an iframe.

The data preparation is done here, in plain Python, so it can be tested: every county-month gets a
colour class for each indicator, from the same bins and colours as the static figures, and the page
only maps class numbers to colours. The page follows the reader's light or dark setting
(prefers-color-scheme), unless it is given a theme: theme=light or theme=dark in the address, or,
embedded, a message from the host page, so it can follow the host page's own light/dark switch. Its
dark colours come from the house style of jackphilpott.github.io.
"""

import base64
import hashlib
import io
import json
import math
import urllib.request
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
from matplotlib.colors import to_rgba

from ssd_monitor import plots
from ssd_monitor.rasters import FrequencyRaster

TEMPLATE = Path(__file__).with_name("dashboard_template.html")
REPO = "https://github.com/JackPhilpott/south-sudan-flood-drought-monitor"

LEAFLET_URL = "https://unpkg.com/leaflet@1.9.4/"
DOWNLOADS = {
    "leaflet.js": (
        LEAFLET_URL + "dist/leaflet.js",
        "db49d009c841f5ca34a888c96511ae936fd9f5533e90d8b2c4d57596f4e5641a",
    ),
    "leaflet.css": (
        LEAFLET_URL + "dist/leaflet.css",
        "a7837102824184820dfa198d1ebcd109ff6d0ff9a2672a074b9a1b4d147d04c6",
    ),
    "LEAFLET_LICENSE": (
        LEAFLET_URL + "LICENSE",
        "53e8dc25862014e4324741ca18fbe3611e11d42ef69f59f86ea8c5389647d4cb",
    ),
}

RAIN_PCT_BINS = [0, 50, 75, 90, 110, 125, 150, np.inf]
RAIN_PCT_LABELS = ["below 50%", "50-75%", "75-90%", "90-110%", "110-125%", "125-150%", "150% or more"]
FLAG_COLOURS = [plots.LAND, plots.HIGHLIGHT]  # not flagged, flagged
FLAG_LABELS = ["not flagged", "flagged"]

# Dark mode: the dark theme of the site's house style (jackphilpott.github.io, styles/viz/jp-viz.css),
# matched to the light colours by role. Sequential steps run dark to light, so "less" recedes into the
# dark background. The brown-teal ramp (the house style's rainfall ramp) is used for NDVI as well, as
# BROWN_TEAL is in light mode: the house style's brown-green vegetation ramp loses the difference between
# its two sides with red-green colour blindness.
DARK_WATER = ["#1c303d", "#23485d", "#28647f", "#2d80a0", "#41a1c0", "#6bc1da", "#a5e1f1"]  # --viz-water-1..7
DARK_BLUES = DARK_WATER[1:]  # six steps, as BLUES
# Brown to teal: --viz-rain-1..7
DARK_BROWN_TEAL = ["#e1b671", "#bd853f", "#8a5e36", "#3a3e3f", "#3b708a", "#429fc1", "#77cce6"]
DARK_FADED = "#26353a"  # --viz-faded, for LAND ("not flagged")
DARK_BASELINE = "#3e555c"  # --viz-axis, for BASELINE (permanent water or steep slope)
DARK_HIGHLIGHT = "#d76aa2"  # --viz-cat-3: the same magenta as HIGHLIGHT, lighter for a dark background
DARK_COLOURS = {
    "rain_pct_normal": DARK_BROWN_TEAL,
    "ndvi_anomaly": DARK_BROWN_TEAL,
    "flooded_pct": DARK_BLUES,
    "new_pct": DARK_BLUES,
    "flag_rain_low": [DARK_FADED, DARK_HIGHLIGHT],
    "flag_ndvi_low": [DARK_FADED, DARK_HIGHLIGHT],
    "flag_flood": [DARK_FADED, DARK_HIGHLIGHT],
}

# Notes shown under an indicator's legend.
NOTES = {
    "rain_pct_normal": "Blank in dry months, where the month's 1991-2020 normal is below 20 mm.",
    "ndvi_anomaly": "Standard deviations from the county's own 2001-2020 trend for the month.",
    "flooded_pct": "All open water outside permanent water (JRC) and steep slopes.",
    "new_pct": "Open water that was not there in March and April of the dry season before.",
    "flag_rain_low": "Rainfall below 75% of the 1991-2020 normal; blank in dry months.",
    "flag_ndvi_low": "NDVI more than 1 standard deviation below the county's trend.",
    "flag_flood": "New water above the county's own 80th percentile for the month, and at least 10 km².",
}

# The indicators the picker offers: (column, label, bins, colours, legend labels). Flags are 0/1.
INDICATORS = [
    ("rain_pct_normal", "Rainfall, % of normal", RAIN_PCT_BINS, plots.BROWN_TEAL, RAIN_PCT_LABELS),
    (
        "ndvi_anomaly",
        "NDVI anomaly (SD from trend)",
        plots.ANOMALY_BINS,
        plots.BROWN_TEAL,
        plots.ANOMALY_LABELS,
    ),
    ("flooded_pct", "Open water, % of county", plots.FLOODED_PCT_BINS, plots.BLUES, plots.FLOODED_PCT_LABELS),
    ("new_pct", "New water, % of county", plots.FLOODED_PCT_BINS, plots.BLUES, plots.FLOODED_PCT_LABELS),
    ("flag_rain_low", "Flag: rainfall below 75% of normal", None, FLAG_COLOURS, FLAG_LABELS),
    ("flag_ndvi_low", "Flag: NDVI anomaly below -1", None, FLAG_COLOURS, FLAG_LABELS),
    ("flag_flood", "Flag: new water above the county's usual", None, FLAG_COLOURS, FLAG_LABELS),
]
# Shown on hover, with the number of decimals kept.
HOVER = {
    "rain_mm": 0,
    "rain_pct_normal": 0,
    "ndvi": 3,
    "ndvi_anomaly": 2,
    "flooded_km2": 1,
    "flooded_pct": 2,
    "persistent_km2": 1,
    "new_km2": 1,
    "new_pct": 2,
    "flood_observed_pct": 0,
}
FLAGS = ["flag_rain_low", "flag_ndvi_low", "flag_flood"]
NATIONAL = {"rain_pct_normal": 1, "persistent_km2": 0, "new_km2": 0, "flooded_km2": 0}
COORD_DECIMALS = 3  # about 100 m, finer than the map shows


# --- Pure logic -----------------------------------------------------------------------------


def colour_class(values: pd.Series, bins: list[float] | None) -> list[int | None]:
    """The class of each value: its bin index (bins as in plots.py, left-closed), 0/1 for flags,
    None where the value is missing."""
    if bins is None:
        return [None if pd.isna(v) else int(bool(v)) for v in values]
    index = pd.cut(values.astype(float), bins=bins, labels=False, right=False)
    return [None if pd.isna(i) else int(i) for i in index]


def _rounded(value, decimals: int):
    if value is None or (isinstance(value, float) and math.isnan(value)) or pd.isna(value):
        return None
    out = round(float(value), decimals)
    return int(out) if decimals == 0 else out


def county_grid(
    county_monthly: pd.DataFrame, codes: list[str], months: list[str], column: str
) -> pd.DataFrame:
    """One row per county (in `codes` order), one column per month (in `months` order)."""
    grid = county_monthly.pivot(index="county_code", columns="month", values=column)
    return grid.reindex(index=codes, columns=months)


def county_series(county_monthly: pd.DataFrame, codes: list[str], months: list[str]) -> dict:
    """Per county and month: the colour class of every indicator, the hover values and the flags."""
    classes, values = {}, {}
    for column, _, bins, _, _ in INDICATORS:
        grid = county_grid(county_monthly, codes, months, column)
        classes[column] = [colour_class(grid.loc[c], bins) for c in codes]
    for column, decimals in HOVER.items():
        grid = county_grid(county_monthly, codes, months, column)
        values[column] = [[_rounded(v, decimals) for v in grid.loc[c]] for c in codes]
    for column in FLAGS:
        grid = county_grid(county_monthly, codes, months, column)
        values[column] = [colour_class(grid.loc[c], None) for c in codes]
    return {"classes": classes, "values": values}


def national_series(national: pd.DataFrame, months: list[str]) -> dict:
    """National monthly values for the chart, in `months` order."""
    table = national.set_index("month").reindex(months)
    return {column: [_rounded(v, d) for v in table[column]] for column, d in NATIONAL.items()}


def legends() -> list[dict]:
    """The picker's indicators with their colours (light and dark) and legend labels."""
    return [
        {
            "column": column,
            "label": label,
            "colours": list(colours[: len(labels)]),
            "dark": list(DARK_COLOURS[column][: len(labels)]),
            "labels": list(labels),
            "note": NOTES[column],
        }
        for column, label, _, colours, labels in INDICATORS
    ]


def _round_coords(coords, decimals: int):
    if isinstance(coords[0], (int, float)):
        return [round(c, decimals) for c in coords]
    return [_round_coords(c, decimals) for c in coords]


def county_geojson(counties: gpd.GeoDataFrame, codes: list[str], decimals: int = COORD_DECIMALS) -> dict:
    """The counties as GeoJSON, in `codes` order, with code, name and state, coordinates rounded."""
    table = counties.set_index("county_code").loc[codes]
    features = []
    for i, (code, row) in enumerate(table.iterrows()):
        geometry = json.loads(gpd.GeoSeries([row.geometry]).to_json())["features"][0]["geometry"]
        geometry["coordinates"] = _round_coords(geometry["coordinates"], decimals)
        features.append(
            {
                "type": "Feature",
                "properties": {"i": i, "code": code, "name": row["county_name"], "state": row["state_name"]},
                "geometry": geometry,
            }
        )
    return {"type": "FeatureCollection", "features": features}


def state_geojson(counties: gpd.GeoDataFrame, decimals: int = COORD_DECIMALS) -> dict:
    """State outlines (counties dissolved by state), for context on the map."""
    states = counties.dissolve(by="state_name").reset_index()[["state_name", "geometry"]]
    collection = json.loads(states.to_json(drop_id=True))
    for feature in collection["features"]:
        feature["geometry"]["coordinates"] = _round_coords(feature["geometry"]["coordinates"], decimals)
    return collection


def frequency_rgba(raster: FrequencyRaster) -> np.ndarray:
    """The frequency map as an RGBA image, coloured as the static figure: blue classes from 0.5
    months, grey where most of the cell is permanent water or steep slope, transparent elsewhere."""
    rgba = np.zeros((*raster.months.shape, 4), dtype=np.uint8)
    excluded = raster.excluded >= 0.5
    months = np.where(np.isnan(raster.months) | excluded, np.nan, raster.months)
    bins = plots.FREQUENCY_BINS
    for k, colour in enumerate(plots.BLUES[1:]):
        inside = (months >= bins[k]) & (months < bins[k + 1])
        rgba[inside] = [round(255 * c) for c in to_rgba(colour)]
    rgba[excluded & ~np.isnan(raster.excluded)] = [round(255 * c) for c in to_rgba(plots.BASELINE)]
    return rgba


def png_data_uri(rgba: np.ndarray) -> str:
    """An RGBA image as a base64 PNG data URI."""
    from matplotlib.image import imsave

    buffer = io.BytesIO()
    imsave(buffer, rgba, format="png")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def overlay(raster: FrequencyRaster) -> dict:
    """A frequency map for the page: the PNG and its [[south, west], [north, east]] bounds."""
    west, east, south, north = raster.grid.extent
    return {"png": png_data_uri(frequency_rgba(raster)), "bounds": [[south, west], [north, east]]}


def page_data(
    counties: gpd.GeoDataFrame,
    county_monthly: pd.DataFrame,
    national: pd.DataFrame,
    open_water: FrequencyRaster,
    new_water: FrequencyRaster,
) -> dict:
    """Everything the page needs, as one JSON-ready dictionary."""
    codes = sorted(counties["county_code"])
    months = sorted(county_monthly["month"].unique())
    return {
        "months": months,
        "counties": county_geojson(counties, codes),
        "states": state_geojson(counties),
        "county": county_series(county_monthly, codes, months),
        "national": national_series(national, months),
        "indicators": legends(),
        "frequency": {
            "bins": plots.FREQUENCY_LABELS,
            "colours": plots.BLUES[1:],
            "excluded": plots.BASELINE,
            "dark_colours": DARK_BLUES[1:],
            "dark_excluded": DARK_BASELINE,
            "open": overlay(open_water),
            "new": overlay(new_water),
        },
        "repo": REPO,
    }


def render(template: str, data: dict, leaflet_js: str, leaflet_css: str, leaflet_license: str) -> str:
    """The page: the template with Leaflet and the data inlined. Fails if a placeholder is left."""
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    page = (
        template.replace("/*LEAFLET_CSS*/", leaflet_css)
        .replace("/*LEAFLET_JS*/", leaflet_js.replace("</script", "<\\/script"))
        .replace("<!--LEAFLET_LICENSE-->", leaflet_license.replace("-->", "- ->"))
        .replace("/*DATA*/", payload)
    )
    for placeholder in ("/*LEAFLET_CSS*/", "/*LEAFLET_JS*/", "<!--LEAFLET_LICENSE-->", "/*DATA*/"):
        if placeholder in page:
            raise ValueError(f"placeholder {placeholder} left in the page")
    return page


# --- Files ----------------------------------------------------------------------------------


def leaflet_files(cache: Path) -> dict[str, str]:
    """Leaflet's script, stylesheet and licence, downloaded once into the cache and checked."""
    cache.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, (url, sha256) in DOWNLOADS.items():
        path = cache / name
        if not path.exists():
            request = urllib.request.Request(url, headers={"User-Agent": "ssd-flood-drought-monitor"})
            with urllib.request.urlopen(request, timeout=60) as response:
                path.write_bytes(response.read())
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != sha256:
            path.unlink()
            raise ValueError(f"{name}: unexpected SHA-256; deleted, run again to download it fresh")
        out[name] = data.decode("utf-8")
    return out


def build(
    counties: gpd.GeoDataFrame,
    county_monthly: pd.DataFrame,
    national: pd.DataFrame,
    open_water: FrequencyRaster,
    new_water: FrequencyRaster,
    leaflet: dict[str, str],
    out: Path,
) -> Path:
    """Write the dashboard page."""
    data = page_data(counties, county_monthly, national, open_water, new_water)
    page = render(
        TEMPLATE.read_text(encoding="utf-8"),
        data,
        leaflet["leaflet.js"],
        leaflet["leaflet.css"],
        leaflet["LEAFLET_LICENSE"],
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    return out
