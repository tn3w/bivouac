import argparse
import json
import math
import sqlite3
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plot
import numpy
from matplotlib.colors import LinearSegmentedColormap, LogNorm

from fetch import ROOT, read_sources

WIDTH, COARSER = 720, 3
INK, MUTED, SURFACE = "#1f2328", "#59636e", "#ffffff"
SHADES = LinearSegmentedColormap.from_list("shades", ["#9ec5ee", "#2f6fb5", "#0b2545"])
PAIRS = """
    SELECT category.value, source.value ->> 'source', count(*)
    FROM places, json_each(places.categories) AS category,
         json_each(places.sources) AS source
    GROUP BY 1, 2
"""
BINS = """
    SELECT category.value, CAST((lon - ?) * ? AS INTEGER), CAST((lat - ?) * ? AS INTEGER),
           count(DISTINCT places.id)
    FROM places, json_each(places.categories) AS category
    GROUP BY 1, 2, 3
"""


def count_places(database):
    by_category, by_source, pairs = Counter(), Counter(), {}
    for category, source, count in database.execute(PAIRS):
        pairs[category, source] = count
        by_source[source] += count
    categories = "SELECT value, count(*) FROM places, json_each(categories) GROUP BY 1"
    by_category.update(dict(database.execute(categories)))

    total, merged = database.execute(
        "SELECT count(*), coalesce(sum(json_array_length(sources) > 1), 0) FROM places"
    ).fetchone()
    return {
        "places": total,
        "merged": merged,
        "categories": dict(by_category.most_common()),
        "sources": dict(by_source.most_common()),
        "pairs": pairs,
    }


def read_statuses(raw, sources):
    statuses = {name: {"places": 0, "seconds": 0, "errors": []} for name in sources}
    for path in sorted(raw.glob("*.status.json")):
        status = json.loads(path.read_text())
        merged = statuses.get(status["source"])
        if merged:
            merged["places"] += status["places"]
            merged["seconds"] += status["seconds"]
            merged["errors"] += status["errors"]
    return statuses


def read_density(database):
    south, north, west, east = database.execute(
        "SELECT min(lat), max(lat), min(lon), max(lon) FROM places"
    ).fetchone()
    scale = (WIDTH - 1) / max(east - west, 2 * (north - south), 0.01)
    height = math.ceil(((north - south) * scale + 1) / COARSER) * COARSER
    grids = defaultdict(lambda: numpy.zeros((height, WIDTH)))
    for category, column, row, count in database.execute(
        BINS, (west, scale, south, scale)
    ):
        grids[category][row, column] = count
    return grids, (west, west + WIDTH / scale, south, south + height / scale)


def draw_map(axes, grid, extent, title):
    middle = math.radians((extent[2] + extent[3]) / 2)
    shown = numpy.ma.masked_equal(grid, 0)
    axes.imshow(
        shown,
        extent=extent,
        origin="lower",
        cmap=SHADES,
        norm=LogNorm(1),
        aspect=1 / math.cos(middle),
        interpolation="nearest",
    )
    axes.set_title(title, color=INK, loc="left", fontsize=11)
    axes.tick_params(colors=MUTED, labelsize=7, length=0)
    for spine in axes.spines.values():
        spine.set_visible(False)


def save(figure, path):
    figure.savefig(path, dpi=110, facecolor=SURFACE, bbox_inches="tight")
    plot.close(figure)


def draw_maps(grids, extent, counts, folder):
    figure, axes = plot.subplots(figsize=(13, 6.5))
    title = f"{counts['places']:,} places, all categories"
    draw_map(axes, sum(grids.values()), extent, title)
    save(figure, folder / "map.png")

    names = list(counts["categories"])
    columns = 4
    rows = math.ceil(len(names) / columns)
    figure, panels = plot.subplots(
        rows, columns, figsize=(13, 2.1 * rows), squeeze=False, layout="constrained"
    )
    for panel, name in zip(panels.flat, names + [None] * columns):
        panel.set_axis_off()
        if name:
            blocks = grids[name].reshape(-1, COARSER, WIDTH // COARSER, COARSER)
            title = f"{name}  {counts['categories'][name]:,}"
            draw_map(panel, blocks.sum(axis=(1, 3)), extent, title)
    save(figure, folder / "categories.png")


def draw_counts(counts, folder):
    categories, sources = list(counts["categories"]), list(counts["sources"])
    table = numpy.array(
        [
            [counts["pairs"].get((category, source), 0) for source in sources]
            for category in categories
        ]
    )
    size = (1.6 + 0.85 * len(sources), 1.2 + 0.36 * len(categories))
    figure, axes = plot.subplots(figsize=size)
    axes.imshow(
        numpy.ma.masked_equal(table, 0), cmap=SHADES, norm=LogNorm(1), aspect="auto"
    )

    limit = (table.max() or 1) ** 0.3
    for (row, column), count in numpy.ndenumerate(table):
        if count:
            color = SURFACE if count > limit else INK
            axes.text(
                column,
                row,
                f"{count:,}",
                ha="center",
                va="center",
                color=color,
                fontsize=8,
            )

    axes.set_xticks(range(len(sources)), sources, rotation=40, ha="left", color=INK)
    axes.set_yticks(range(len(categories)), categories, color=INK)
    axes.xaxis.tick_top()
    axes.tick_params(length=0, labelsize=9)
    for spine in axes.spines.values():
        spine.set_visible(False)
    save(figure, folder / "counts.png")


def table(header, rows):
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(map(str, line)) + " |" for line in lines)


def write_markdown(counts, statuses, sources, path):
    category_rows = [[name, f"{count:,}"] for name, count in counts["categories"].items()]
    source_rows = [
        [
            f"[{name}]({source['homepage']})",
            f"{counts['sources'].get(name, 0):,}",
            source["region"],
            source["license"],
            source["attribution"],
            f"{len(statuses[name]['errors'])} errors"
            if statuses[name]["errors"]
            else "ok",
        ]
        for name, source in sources.items()
    ]
    parts = [
        f"# bivouac {date.today().isoformat()}",
        f"{counts['places']:,} places, {counts['merged']:,} of them merged from"
        " several sources.",
        table(["category", "places"], category_rows),
        table(
            ["source", "places", "region", "licence", "attribution", "build"], source_rows
        ),
        "Every place lists its sources and their licences in the `sources` column;"
        " use the data under those licences and keep the attribution."
        " Country borders are made with Natural Earth.",
    ]
    path.write_text("\n\n".join(parts) + "\n")


def main():
    parser = argparse.ArgumentParser(description="Describe and draw the database")
    parser.add_argument(
        "--published", action="store_true", help="skip local-only sources"
    )
    parser.add_argument("--out", type=Path, default=ROOT / "build")
    arguments = parser.parse_args()

    sources = read_sources(arguments.published)
    release = arguments.out / "release"
    database = sqlite3.connect(arguments.out / "bivouac.gpkg")
    counts = count_places(database)
    statuses = read_statuses(arguments.out / "raw", sources)
    write_markdown(counts, statuses, sources, release / "report.md")

    if counts["places"]:
        grids, extent = read_density(database)
        draw_maps(grids, extent, counts, release)
        draw_counts(counts, release)

    counts["pairs"] = [[*pair, count] for pair, count in counts["pairs"].items()]
    report = {"date": date.today().isoformat(), **counts, "statuses": statuses}
    (release / "report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
