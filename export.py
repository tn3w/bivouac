import argparse
import gzip
import json
import shutil
import sqlite3
import zipfile
from collections import defaultdict
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from fetch import ROOT

FREE = {None: "unknown", 0: "no", 1: "yes"}
UNPRINTABLE = dict.fromkeys(set(range(32)) - {9, 10, 13})
PLACES = """
    SELECT id, name, lat, lon, categories, free, water, shelter, sources FROM places
"""
GPX_START = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<gpx version="1.1" creator="bivouac" xmlns="http://www.topografix.com/GPX/1/1">\n'
)


def write_geojson(database, folder):
    files = {}
    for row in database.execute(PLACES):
        place, name, lat, lon, categories, free, water, shelter, sources = row
        properties = {
            "id": place,
            "name": name,
            "free": None if free is None else bool(free),
            "water": water,
            "shelter": shelter,
            "categories": json.loads(categories),
            "sources": json.loads(sources),
        }
        point = {"type": "Point", "coordinates": [lon, lat]}
        feature = {"type": "Feature", "geometry": point, "properties": properties}
        for category in properties["categories"]:
            if category not in files:
                path = folder / f"{category}.geojson.gz"
                files[category] = gzip.open(path, "wt", encoding="utf-8")
                files[category].write('{"type":"FeatureCollection","features":[\n')
            else:
                files[category].write(",\n")
            files[category].write(json.dumps(feature, ensure_ascii=False))

    for file in files.values():
        file.write("\n]}\n")
        file.close()


def waypoint(row, category, symbols):
    _, name, lat, lon, categories, free, water, shelter, sources = row
    kind = {"water": water, "shelter": shelter}.get(category)
    sources = json.loads(sources)
    names = ", ".join(source["source"] for source in sources)
    kinds = ", ".join(json.loads(categories))
    description = f"free: {FREE[free]}; {kinds}; {names}"
    links = [source["url"] for source in sources if source["url"]]
    link = f"<link href={quoteattr(links[0])}/>" if links else ""
    title = (name or category).translate(UNPRINTABLE) + (f" ({kind})" if kind else "")
    return (
        f'<wpt lat="{lat}" lon="{lon}"><name>{escape(title)}</name>'
        f"<desc>{escape(description)}</desc>{link}"
        f"<sym>{escape(symbols.get(category, symbols['other']))}</sym>"
        f"<type>{escape(category)}</type></wpt>\n"
    )


def write_gpx(database, symbols, folder):
    countries = database.execute("SELECT DISTINCT country FROM places").fetchall()
    for (country,) in countries:
        files = defaultdict(list)
        for row in database.execute(PLACES + " WHERE country = ?", (country,)):
            for category in json.loads(row[4]):
                files[category].append(waypoint(row, category, symbols))

        path = folder / f"{country}.gpx.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for category, waypoints in sorted(files.items()):
                archive.writestr(
                    f"{category}.gpx", GPX_START + "".join(waypoints) + "</gpx>\n"
                )


def main():
    parser = argparse.ArgumentParser(
        description="Write GPX, GeoJSON and the zipped GeoPackage"
    )
    parser.add_argument("--out", type=Path, default=ROOT / "build")
    arguments = parser.parse_args()

    release = arguments.out / "release"
    shutil.rmtree(release, ignore_errors=True)
    release.mkdir(parents=True)
    package = arguments.out / "bivouac.gpkg"
    database = sqlite3.connect(package)
    symbols = json.loads((ROOT / "export.json").read_text())["symbols"]

    write_gpx(database, symbols, release)
    write_geojson(database, release)
    with zipfile.ZipFile(
        release / "bivouac.gpkg.zip", "w", zipfile.ZIP_DEFLATED
    ) as archive:
        archive.write(package, package.name)


if __name__ == "__main__":
    main()
